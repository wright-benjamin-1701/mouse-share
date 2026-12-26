"""Async UDP transport with event batching.

Coalesces mouse events at ~125Hz flush rate to reduce syscall overhead
while keeping latency under 8ms. Uses asyncio DatagramProtocol.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import TYPE_CHECKING

from mouse_share.event.codec import MAX_EVENTS_PER_BATCH, decode_datagram, encode_batch
from mouse_share.event.types import InputEvent, MouseMove
from mouse_share.net.auth import DatagramSigner, DatagramVerifier, PairingError
from mouse_share.net.protocol import DEFAULT_UDP_PORT
from mouse_share.net.sockopt import SocketOptions, apply_udp_opts

if TYPE_CHECKING:
    from collections.abc import Callable

log = logging.getLogger(__name__)

# Flush interval in seconds (~125Hz)
FLUSH_INTERVAL = 0.008

# Seconds between log lines about rejected datagrams, so a flood can't fill the log
REJECT_LOG_INTERVAL = 10.0


class UDPTransport(asyncio.DatagramProtocol):
    """Async UDP transport for batched input events.

    Outbound: events are queued and flushed at FLUSH_INTERVAL.
    Mouse moves are coalesced (deltas accumulated) to reduce packet count.

    Inbound: datagrams are authenticated, decoded and passed to a callback.

    Nothing is sent without a signer, and nothing is accepted that
    *verifier* doesn't vouch for.
    """

    def __init__(
        self,
        on_events: Callable[[list[InputEvent]], None],
        on_error: Callable[[Exception], None] | None = None,
        verifier: DatagramVerifier | None = None,
    ) -> None:
        self._verifier = verifier or DatagramVerifier()
        self._signer: DatagramSigner | None = None
        self._last_reject_log: float | None = None
        self._on_events = on_events
        self._on_error = on_error
        self._transport: asyncio.DatagramTransport | None = None
        self._send_queue: list[InputEvent] = []
        self._flush_task: asyncio.Task[None] | None = None
        self._target: tuple[str, int] | None = None
        self._coalesce_dx: int = 0
        self._coalesce_dy: int = 0
        self._has_coalesced_move: bool = False
        self._focus_session: int = 0
        self.received_session: int = 0

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self._transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple[str, int]) -> None:
        try:
            data = self._verifier.open(data)
        except PairingError as e:
            now = time.monotonic()
            if self._last_reject_log is None or now - self._last_reject_log >= REJECT_LOG_INTERVAL:
                self._last_reject_log = now
                log.warning("Rejected input from %s: %s", addr[0], e)
            return
        try:
            _version, _flags, session, events = decode_datagram(data)
            self.received_session = session
            self._on_events(events)
        except ValueError as e:
            if self._on_error:
                self._on_error(e)

    def error_received(self, exc: Exception) -> None:
        if self._on_error:
            self._on_error(exc)

    def connection_lost(self, exc: Exception | None) -> None:
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()

    def set_target(self, host: str, port: int = DEFAULT_UDP_PORT, *, signer: DatagramSigner) -> None:
        """Set the peer to send events to, and the signer for its connection."""
        self._target = (host, port)
        self._signer = signer

    def set_focus_session(self, session: int) -> None:
        """Tag outgoing events with the current focus session."""
        self._focus_session = session

    def queue_event(self, event: InputEvent) -> None:
        """Queue an event for batched sending.

        Consecutive MouseMove events are coalesced: their deltas are
        accumulated into one move. Any other event first closes the pending
        move, so order is kept: a press then a drag must not arrive as a
        drag then a press.
        """
        if isinstance(event, MouseMove):
            self._coalesce_dx += event.dx
            self._coalesce_dy += event.dy
            self._has_coalesced_move = True
        else:
            self._close_coalesced_move()
            self._send_queue.append(event)

    def _close_coalesced_move(self) -> None:
        if self._has_coalesced_move:
            self._send_queue.append(MouseMove(dx=self._coalesce_dx, dy=self._coalesce_dy))
            self._coalesce_dx = 0
            self._coalesce_dy = 0
            self._has_coalesced_move = False

    def start_flush_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Start the periodic flush task."""
        self._flush_task = loop.create_task(self._flush_loop())

    async def _flush_loop(self) -> None:
        """Periodically flush queued events."""
        try:
            while True:
                await asyncio.sleep(FLUSH_INTERVAL)
                self._flush()
        except asyncio.CancelledError:
            self._flush()  # Final flush on shutdown

    def flush_now(self) -> None:
        """Send queued events immediately, e.g. before the target changes."""
        self._flush()

    def _flush(self) -> None:
        """Encode and send all queued events."""
        if self._transport is None or self._target is None or self._signer is None:
            return

        self._close_coalesced_move()

        if not self._send_queue:
            return

        # Split into batches if needed (unlikely at 125Hz)
        while self._send_queue:
            batch = self._send_queue[:MAX_EVENTS_PER_BATCH]
            self._send_queue = self._send_queue[MAX_EVENTS_PER_BATCH:]
            try:
                data = encode_batch(batch, session=self._focus_session)
                self._transport.sendto(self._signer.seal(data), self._target)
            except (ValueError, OSError):
                pass  # Drop on encode/send failure; fire-and-forget

    async def stop(self) -> None:
        """Stop the flush loop and close the transport."""
        if self._flush_task and not self._flush_task.done():
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
        if self._transport:
            self._transport.close()


async def create_udp_transport(
    on_events: Callable[[list[InputEvent]], None],
    bind_host: str = "0.0.0.0",
    bind_port: int = DEFAULT_UDP_PORT,
    on_error: Callable[[Exception], None] | None = None,
    sock_opts: SocketOptions | None = None,
    verifier: DatagramVerifier | None = None,
) -> tuple[asyncio.DatagramTransport, UDPTransport]:
    """Create and bind a UDP transport with LAN-optimized socket options.

    Returns (asyncio_transport, protocol) tuple.
    Call protocol.start_flush_loop(loop) to begin batched sending.
    """
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.create_datagram_endpoint(
        lambda: UDPTransport(on_events=on_events, on_error=on_error, verifier=verifier),
        local_addr=(bind_host, bind_port),
    )
    # Apply low-latency socket options to the underlying socket
    sock = transport.get_extra_info("socket")
    if sock is not None:
        apply_udp_opts(sock, sock_opts)
    protocol.start_flush_loop(loop)
    return transport, protocol
