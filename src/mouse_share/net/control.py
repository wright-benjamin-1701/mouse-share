"""TCP control channel for handshake, configuration, clipboard, and latency measurement.

Uses length-prefixed JSON messages (see net.protocol).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import platform
import time
from typing import Any

from mouse_share.net.auth import SessionKeys, authenticate_client, authenticate_server
from mouse_share.net.protocol import (
    DEFAULT_TCP_PORT,
    PROTOCOL_VERSION,
    ControlMessageType,
    decode_control_message,
    encode_control_message,
    read_length_prefixed,
)
from mouse_share.net.sockopt import NICInfo, SocketOptions, apply_tcp_opts, list_nics
from mouse_share.screen import MonitorInfo

log = logging.getLogger(__name__)


class ControlConnection:
    """A single TCP control channel to a peer.

    Handles sending/receiving control messages and tracks latency.
    """

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        session_keys: SessionKeys | None = None,
    ) -> None:
        self.session_keys = session_keys
        self._reader = reader
        self._writer = writer
        self._peer_info: dict[str, Any] = {}
        self._latency_ms: float | None = None
        self._ping_sent_at: float | None = None
        self._handlers: dict[ControlMessageType, list[Any]] = {}
        self._closed = False
        self._focus_seq = 0
        self._pending_focus_session = 0

    @property
    def peer_info(self) -> dict[str, Any]:
        return self._peer_info

    @property
    def latency_ms(self) -> float | None:
        return self._latency_ms

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def peername(self) -> Any:
        """Remote socket address, as reported by the transport."""
        return self._writer.get_extra_info("peername")

    def on(self, msg_type: ControlMessageType, handler: Any) -> None:
        """Register a handler for a message type. Handler signature: async (payload) -> None."""
        self._handlers.setdefault(msg_type, []).append(handler)

    async def send(self, msg_type: ControlMessageType, payload: dict[str, Any] | None = None) -> None:
        """Send a control message to the peer."""
        if self._closed:
            raise ConnectionError("Connection is closed")
        data = encode_control_message(msg_type, payload or {})
        self._writer.write(data)
        await self._writer.drain()

    async def send_hello(self, monitors: list[MonitorInfo]) -> None:
        """Send a hello handshake message including local NIC addresses and monitors."""
        nics = list_nics()

        monitors_payload = [
            {
                "name": m.name,
                "x": m.x,
                "y": m.y,
                "width": m.width,
                "height": m.height,
                "primary": m.is_primary,
            }
            for m in monitors
        ]

        # Compute bounding box for backward-compat "screen" key
        if monitors:
            max_right = max(m.x + m.width for m in monitors)
            max_bottom = max(m.y + m.height for m in monitors)
            min_x = min(m.x for m in monitors)
            min_y = min(m.y for m in monitors)
            bbox_w = max_right - min_x
            bbox_h = max_bottom - min_y
        else:
            bbox_w, bbox_h = 1920, 1080

        await self.send(ControlMessageType.HELLO, {
            "version": PROTOCOL_VERSION,
            "hostname": platform.node(),
            "platform": platform.system().lower(),
            "screen": {"width": bbox_w, "height": bbox_h},
            "monitors": monitors_payload,
            "nics": [{"name": n.name, "ipv4": n.ipv4} for n in nics],
        })

    @property
    def peer_nics(self) -> list[NICInfo]:
        """Extract the peer's NIC list from the hello handshake."""
        raw = self._peer_info.get("nics", [])
        return [NICInfo(name=n["name"], ipv4=n["ipv4"]) for n in raw if "name" in n and "ipv4" in n]

    @property
    def peer_monitors(self) -> list[MonitorInfo]:
        """Extract the peer's monitor list from the hello handshake."""
        raw = self._peer_info.get("monitors", [])
        return [
            MonitorInfo(
                name=m.get("name", "unknown"),
                x=m.get("x", 0),
                y=m.get("y", 0),
                width=m.get("width", 1920),
                height=m.get("height", 1080),
                is_primary=m.get("primary", False),
            )
            for m in raw
        ]

    async def send_ping(self) -> None:
        """Send a ping for latency measurement."""
        self._ping_sent_at = time.monotonic()
        await self.send(ControlMessageType.PING, {"timestamp": self._ping_sent_at})

    def begin_focus(self) -> int:
        """Allocate a session id for the focus switch/about to be sent."""
        self._focus_seq += 1
        self._pending_focus_session = self._focus_seq
        return self._focus_seq

    async def send_switch_focus(
        self,
        target_peer: str,
        entry_x: int,
        entry_y: int,
        *,
        tour: bool = False,
        release: bool = False,
        return_focus: bool = False,
        session: int | None = None,
    ) -> None:
        """Notify peer of a focus change.

        ``return_focus`` distinguishes a handback from a takeover, so both
        ends interpret the message the same way regardless of which TCP
        connection carried it. ``session`` lets stale messages be ignored.
        """
        if session is None:
            session = self._pending_focus_session or self.begin_focus()
        self._pending_focus_session = 0
        payload: dict[str, Any] = {
            "target": target_peer,
            "entry_x": entry_x,
            "entry_y": entry_y,
            "session": session,
        }
        if tour:
            payload["tour"] = True
        if release:
            payload["release"] = True
        if return_focus:
            payload["return_focus"] = True
        await self.send(ControlMessageType.SWITCH_FOCUS, payload)

    async def send_screen_config(self, offset_x: int, offset_y: int) -> None:
        """Tell the peer where its monitors sit in our layout space.

        The peer mirrors this, placing our monitors at the negated offset.
        """
        await self.send(ControlMessageType.SCREEN_CONFIG, {
            "offset_x": offset_x,
            "offset_y": offset_y,
        })

    async def send_clipboard(self, content: str, content_type: str = "text/plain") -> None:
        """Send clipboard content to the peer."""
        await self.send(ControlMessageType.CLIPBOARD_UPDATE, {
            "content": content,
            "content_type": content_type,
        })

    async def run(self) -> None:
        """Read and dispatch messages until the connection is closed."""
        try:
            while not self._closed:
                data = await read_length_prefixed(self._reader)
                msg_type, payload = decode_control_message(data)

                # Built-in handling for hello and ping/pong
                if msg_type == ControlMessageType.HELLO:
                    self._peer_info = payload
                elif msg_type == ControlMessageType.PONG:
                    if self._ping_sent_at is not None:
                        self._latency_ms = (time.monotonic() - self._ping_sent_at) * 1000
                        self._ping_sent_at = None
                elif msg_type == ControlMessageType.PING:
                    await self.send(ControlMessageType.PONG, payload)

                # Dispatch to registered handlers
                for handler in self._handlers.get(msg_type, []):
                    await handler(payload)

        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # Peer disconnected
        finally:
            self._closed = True

    async def close(self) -> None:
        """Close the connection."""
        self._closed = True
        self._writer.close()
        with contextlib.suppress(ConnectionError, OSError):
            await self._writer.wait_closed()


class ControlServer:
    """TCP server accepting control connections from peers that hold the pairing key."""

    def __init__(self, on_connection: Any, pairing_key: str, sock_opts: SocketOptions | None = None) -> None:
        self._on_connection = on_connection
        self._pairing_key = pairing_key
        self._sock_opts = sock_opts
        self._server: asyncio.Server | None = None

    async def start(self, host: str = "0.0.0.0", port: int = DEFAULT_TCP_PORT) -> None:
        self._server = await asyncio.start_server(self._handle_client, host, port)

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            apply_tcp_opts(sock, self._sock_opts)
        try:
            session_keys = await authenticate_server(reader, writer, self._pairing_key)
        except OSError as e:
            log.warning("Rejected unauthenticated peer %s: %s", writer.get_extra_info("peername"), e)
            writer.close()
            return
        await self._on_connection(ControlConnection(reader, writer, session_keys))

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()


async def connect_to_peer(
    host: str,
    port: int = DEFAULT_TCP_PORT,
    *,
    pairing_key: str,
    sock_opts: SocketOptions | None = None,
) -> ControlConnection:
    """Connect to a peer with LAN-optimized socket options and authenticate it.

    Raises PairingError if the peer doesn't hold the same pairing key.
    """
    reader, writer = await asyncio.open_connection(host, port)
    sock = writer.get_extra_info("socket")
    if sock is not None:
        apply_tcp_opts(sock, sock_opts)
    try:
        session_keys = await authenticate_client(reader, writer, pairing_key)
    except BaseException:  # including cancellation by the caller's timeout
        writer.close()
        raise
    return ControlConnection(reader, writer, session_keys)
