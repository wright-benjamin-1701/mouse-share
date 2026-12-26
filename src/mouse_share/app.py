"""Application orchestrator — wires capture, network, emulation, and edge detection.

State machine:
  IDLE → CONNECTING → ACTIVE_LOCAL → ACTIVE_REMOTE

A peer that accepts a connection is driven by the peer that connected: on
SWITCH_FOCUS it enters CONTROLLED, injecting the controller's input, and
hands focus back when the injected cursor is pushed off the edge facing
the controller.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import time
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING, Any, cast

from mouse_share.config import PeerConfig, PlacementConfig, load_config, save_config
from mouse_share.edge.detector import EdgeDetector
from mouse_share.edge.layout import Edge, ScreenInfo, ScreenLayout, default_offset
from mouse_share.event.held import HeldInput
from mouse_share.event.types import InputEvent, MouseMove
from mouse_share.net.auth import DatagramSigner, DatagramVerifier, PairingError
from mouse_share.net.control import (
    ControlConnection,
    ControlServer,
    connect_to_peer,
)
from mouse_share.net.link_selector import run_probe_responder, select_best_link
from mouse_share.net.local_api import LocalApiServer
from mouse_share.net.protocol import (
    DEFAULT_TCP_PORT,
    MAX_CONTROL_MESSAGE_SIZE,
    ControlMessageType,
)
from mouse_share.net.transport import UDPTransport, create_udp_transport
from mouse_share.screen import MonitorInfo, detect_monitors

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from mouse_share.capture.base import CaptureBackend
    from mouse_share.clipboard.base import ClipboardBackend
    from mouse_share.config import AppConfig
    from mouse_share.emulate.base import EmulateBackend

log = logging.getLogger(__name__)

# Reconnect backoff for saved peers (seconds)
RECONNECT_MIN = 2
RECONNECT_MAX = 30
CONNECT_TIMEOUT = 20


@dataclass(frozen=True, slots=True)
class PeerLayout:
    """A connected peer's native monitors and where they sit in our layout."""

    peer_id: str
    monitors: tuple[MonitorInfo, ...]
    offset_x: int
    offset_y: int


@dataclass(frozen=True, slots=True)
class LayoutSnapshot:
    """Immutable view of the arrangement, safe to read from any thread."""

    local: tuple[MonitorInfo, ...] = ()
    peers: tuple[PeerLayout, ...] = ()


class AppState(Enum):
    IDLE = auto()
    CONNECTING = auto()
    ACTIVE_LOCAL = auto()
    ACTIVE_REMOTE = auto()
    CONTROLLED = auto()


class App:
    """Top-level orchestrator that ties all subsystems together."""

    def __init__(
        self,
        config: AppConfig,
        capture: CaptureBackend,
        emulate: EmulateBackend,
        *,
        no_detect: bool = False,
        config_path: Path | None = None,
        clipboard: ClipboardBackend | None = None,
        reconnect: bool = True,
    ) -> None:
        self._config = config
        self._reconnect = reconnect
        self._connect_tasks: list[asyncio.Task[None]] = []
        self._config_path = config_path
        self._clipboard = clipboard
        self._capture = capture
        self._emulate = emulate
        self._no_detect = no_detect
        self._state = AppState.IDLE
        self._loop: asyncio.AbstractEventLoop | None = None
        self._run_task: asyncio.Task[Any] | None = None

        # Networking
        self._control_server: ControlServer | None = None
        self._peer_connections: dict[str, ControlConnection] = {}
        self._inbound_connections: dict[str, ControlConnection] = {}
        self._udp_transport: UDPTransport | None = None
        self._udp_verifier = DatagramVerifier()
        # Where to send input for each peer we drive, and the signer for it
        self._udp_routes: dict[str, tuple[str, DatagramSigner]] = {}
        self._udp_asyncio_transport: asyncio.DatagramTransport | None = None
        self._probe_transport: asyncio.DatagramTransport | None = None

        # Edge detection
        self._layout = ScreenLayout()
        self._edge_detector: EdgeDetector | None = None

        # Local monitors (detected or from config)
        self._local_monitors: list[MonitorInfo] = []

        # Peer arrangement: native monitors and offset into our layout space
        self._peer_monitors: dict[str, list[MonitorInfo]] = {}
        self._peer_offsets: dict[str, tuple[int, int]] = {}  # offsets in use
        self._placements: dict[str, tuple[int, int]] = {
            p.peer_id: (p.offset_x, p.offset_y) for p in config.placements
        }
        self._layout_listeners: list[Callable[[LayoutSnapshot], None]] = []
        self._snapshot = LayoutSnapshot()

        # Track which peer currently has focus
        self._remote_peer_id: str | None = None
        self._seen_mouse_move = False
        # Events captured before a focus transition are stale once the cursor
        # has been warped; dropping them keeps the edge detector in sync.
        self._capture_epoch = 0
        # UDP batches are tagged with the focus session they belong to. Old
        # sessions are discarded even if they arrive after a state change.
        self._outgoing_session = 0
        self._incoming_session = 0
        self._last_edge_reason: tuple[str, str, str] | None = None
        # While driven by a peer, injected events are re-captured as local
        # input on X11. Ignore them until shortly after focus leaves again.
        self._capture_ignore_gen = 0
        self._capture_ignore_timer: asyncio.Handle | None = None
        self._capture_grace = 0.15

        # The peer currently driving us (CONTROLLED state), if any
        self._controller_id: str | None = None
        self._controller_conn: ControlConnection | None = None

        # Held keys/buttons, so whichever side loses focus can release them:
        # physical input reaching our OS, input sent to the remote peer, and
        # input injected here by a controller.
        self._local_held = HeldInput()
        self._sent_held = HeldInput()
        self._injected_held = HeldInput()

        # Last clipboard text sent or received, to stop relay loops
        self._last_clipboard: str | None = None

        # Companion-app API (mouse-jiggler) and keep-awake tours
        self._local_api: LocalApiServer | None = None
        self._last_real_input: float | None = None  # monotonic, physical input only
        self._tour_abort: asyncio.Event | None = None  # set while a tour runs
        self._tour_restore_pos: tuple[int, int] | None = None  # controlled side

    @property
    def state(self) -> AppState:
        return self._state

    # -- Arrangement API (safe to call from the GUI thread) ------------------

    def layout_snapshot(self) -> LayoutSnapshot:
        """The current arrangement; replaced atomically on every change."""
        return self._snapshot

    def add_layout_listener(self, callback: Callable[[LayoutSnapshot], None]) -> None:
        """Register *callback*, invoked on the event loop thread after each change."""
        self._layout_listeners.append(callback)

    def request_placement(self, peer_id: str, offset_x: int, offset_y: int) -> None:
        """Move *peer_id* to the given offset, persist it, and tell the peer."""
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._apply_placement, peer_id, offset_x, offset_y)

    def request_stop(self) -> None:
        """Cancel :meth:`run` from another thread."""
        if self._loop is not None and self._run_task is not None:
            self._loop.call_soon_threadsafe(self._run_task.cancel)

    def _detect_local_monitors(self) -> list[MonitorInfo]:
        """Detect local monitors, falling back to config defaults."""
        if not self._no_detect:
            monitors = detect_monitors()
            if monitors:
                log.info(
                    "Detected %d monitor(s): %s",
                    len(monitors),
                    ", ".join(f"{m.name} {m.width}x{m.height}+{m.x}+{m.y}" for m in monitors),
                )
                return monitors

        # Fall back to config monitors list
        if self._config.monitors:
            return [
                MonitorInfo(
                    name=m.peer_id,
                    x=m.x,
                    y=m.y,
                    width=m.width,
                    height=m.height,
                    is_primary=(i == 0),
                )
                for i, m in enumerate(self._config.monitors)
            ]

        # Final fallback: single monitor from screen_width/screen_height
        log.info(
            "Using default screen size %dx%d",
            self._config.screen_width,
            self._config.screen_height,
        )
        return [
            MonitorInfo(
                name="default",
                x=0,
                y=0,
                width=self._config.screen_width,
                height=self._config.screen_height,
                is_primary=True,
            ),
        ]

    async def run(self, connect_host: str | None = None) -> None:
        """Start the app and run until cancelled."""
        self._loop = asyncio.get_running_loop()
        self._run_task = asyncio.current_task()

        # Detect local monitors
        self._local_monitors = self._detect_local_monitors()

        # Build screen layout from detected monitors
        self._setup_layout()

        self._rebuild_edge_detector()
        self._notify_layout()

        # Start emulation backend
        self._emulate.start()

        # Start capture in pass-through mode (not suppressing)
        self._capture.set_suppressing(False)
        self._capture.set_escape_callback(self._on_escape_hotkey)
        self._capture.start(self._on_capture_event)
        self._sync_cursor()

        if self._clipboard is not None:
            self._clipboard.start(self._on_local_clipboard)

        # Start networking
        tcp_port = self._config.tcp_port
        udp_port = self._config.udp_port

        self._control_server = ControlServer(self._on_inbound_connection, self._config.pairing_key)
        await self._control_server.start(port=tcp_port)
        log.info("Control server listening on port %d", tcp_port)

        # Start probe responder
        self._probe_transport, _ = await run_probe_responder()

        # Start UDP transport
        self._udp_asyncio_transport, self._udp_transport = await create_udp_transport(
            on_events=self._on_remote_events,
            bind_port=udp_port,
            verifier=self._udp_verifier,
        )

        if self._config.local_api_port:
            self._local_api = LocalApiServer(self._on_local_request)
            try:
                await self._local_api.start(port=self._config.local_api_port)
                log.info("Local API listening on 127.0.0.1:%d", self._config.local_api_port)
            except OSError as e:
                log.warning("Local API disabled: port %d unavailable (%s)", self._config.local_api_port, e)
                self._local_api = None

        self._state = AppState.ACTIVE_LOCAL
        log.info("Ready — local focus active (%s)", self._config.local_peer_id)

        # Connect to the CLI host and every saved peer, retrying in the
        # background so a peer that's down (or rebooting) is picked up later
        if connect_host is not None and self._reconnect:
            self._remember_peer(connect_host)
        for host, port in self._hosts_to_connect(connect_host):
            if self._reconnect:
                self._connect_tasks.append(asyncio.create_task(self._maintain_connection(host, port)))
            else:
                try:
                    await self._connect_to_peer(host, port)
                except OSError as e:
                    log.error("Can't connect to %s:%d: %s", host, port, e)

        # Run until cancelled
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    async def shutdown(self) -> None:
        """Cleanly shut down all subsystems."""
        self._state = AppState.IDLE
        for task in self._connect_tasks:
            task.cancel()
        self._connect_tasks.clear()
        self._capture.stop()
        self._emulate.stop()

        for conn in list(self._peer_connections.values()):
            await conn.close()
        self._peer_connections.clear()

        if self._control_server is not None:
            await self._control_server.stop()
        if self._local_api is not None:
            await self._local_api.stop()
        if self._udp_transport is not None:
            await self._udp_transport.stop()
        if self._probe_transport is not None:
            self._probe_transport.close()

    def _setup_layout(self) -> None:
        """Build the ScreenLayout from detected monitors and config."""
        # Add local monitors
        self._layout.add_peer_monitors(
            self._config.local_peer_id,
            self._local_monitors,
        )

        # Add configured screens (backward compat)
        for sc in self._config.screens:
            self._layout.add_screen(ScreenInfo(
                peer_id=sc.peer_id,
                width=sc.width,
                height=sc.height,
                x=sc.x,
                y=sc.y,
            ))

    async def _connect_to_peer(
        self, host: str, port: int = DEFAULT_TCP_PORT,
    ) -> asyncio.Task[None] | None:
        """Establish a TCP control connection to a peer.

        Returns the connection's reader task (done when it closes), or
        ``None`` if the peer never completed the handshake. Raises
        ``OSError`` if the peer can't be reached.
        """
        log.info("Connecting to %s:%d...", host, port)
        conn = await connect_to_peer(host, port, pairing_key=self._config.pairing_key)

        # Exchange hellos with monitor info
        await conn.send_hello(self._local_monitors)

        # Dispatch on the message's intent, not on which TCP connection it
        # arrived on: both machines may have connected to each other.
        conn.on(
            ControlMessageType.SWITCH_FOCUS,
            lambda payload: self._on_switch_from_peer(conn, payload),
        )
        self._handle_clipboard(conn, host)

        async def on_screen_config(payload: dict[str, Any]) -> None:
            self._on_screen_config(
                _hostname_of(conn, host), payload, _monitors_from_hello(conn), persist=True,
            )

        conn.on(ControlMessageType.SCREEN_CONFIG, on_screen_config)

        # Start reading messages in background
        run_task = asyncio.create_task(conn.run())

        if not await _await_hello(conn):
            log.warning("Peer at %s did not send hello in time", host)
            await conn.close()
            return None

        peer_id = _hostname_of(conn, host)
        log.info("Connected to peer: %s", peer_id)

        # Run link probing to find the fastest path
        udp_host = host
        peer_nics = conn.peer_nics
        if peer_nics:
            link = await select_best_link(peer_nics)
            if link is not None:
                log.info(
                    "Best link: %s → %s (%.0f μs median RTT)",
                    link.local_ip, link.remote_ip, link.median_rtt_us,
                )
                udp_host = link.remote_ip
            else:
                log.warning("No reachable link to peer; using TCP host for UDP")
        if conn.session_keys is not None:
            self._udp_routes[peer_id] = (udp_host, DatagramSigner(conn.session_keys))

        self._peer_connections[peer_id] = conn
        run_task.add_done_callback(lambda _: self._on_outbound_closed(peer_id, conn))

        # Place the peer (saved placement, else to our right) and tell it
        # where it sits, so its mirrored layout matches ours exactly.
        offset = self._place_peer(peer_id, _monitors_from_hello(conn), Edge.RIGHT)
        if offset is not None:
            await conn.send_screen_config(*offset)
        self._sync_cursor()
        return run_task

    async def _maintain_connection(self, host: str, port: int) -> None:
        """Keep a connection to *host* up: connect, wait for it to drop, retry.

        Retries back off from RECONNECT_MIN to RECONNECT_MAX seconds while
        the peer is unreachable, and start over quickly after a connection
        that worked closes.
        """
        delay = RECONNECT_MIN
        while True:
            run_task = None
            try:
                run_task = await asyncio.wait_for(self._connect_to_peer(host, port), CONNECT_TIMEOUT)
            except PairingError as e:
                log.warning("Pairing with %s:%d failed: %s; retrying in %ds", host, port, e, delay)
            except (OSError, TimeoutError) as e:
                log.info("Can't reach %s:%d (%s); retrying in %ds", host, port, e or type(e).__name__, delay)
            if run_task is not None:
                with contextlib.suppress(Exception):
                    await run_task  # returns when the connection closes
                delay = RECONNECT_MIN
                log.info("Lost connection to %s; reconnecting in %ds", host, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX)

    def _hosts_to_connect(self, connect_host: str | None) -> list[tuple[str, int]]:
        """The CLI host (first) plus every saved peer, without duplicates."""
        hosts: list[tuple[str, int]] = []
        if connect_host is not None:
            hosts.append((connect_host, self._config.tcp_port))
        if self._reconnect:
            for peer in self._config.peers:
                if peer.hostname not in (h for h, _ in hosts):
                    hosts.append((peer.hostname, peer.tcp_port))
        return hosts

    def _remember_peer(self, host: str) -> None:
        """Save *host* so later runs reconnect to it without --connect."""
        if any(p.hostname == host for p in self._config.peers):
            return
        peers = [*self._config.peers, PeerConfig(peer_id=host, hostname=host, tcp_port=self._config.tcp_port)]
        self._config = dataclasses.replace(self._config, peers=peers)
        try:
            on_disk = load_config(self._config_path)
            save_config(dataclasses.replace(on_disk, peers=peers), self._config_path)
            log.info("Saved %s; it will be reconnected automatically on startup", host)
        except (OSError, ValueError, TypeError):
            log.warning("Could not save peer %s to config", host, exc_info=True)

    def _on_outbound_closed(self, peer_id: str, conn: ControlConnection) -> None:
        """A peer we connected to went away: drop its screens."""
        if self._peer_connections.get(peer_id) is not conn:
            return
        log.info("Connection to %s closed", peer_id)
        del self._peer_connections[peer_id]
        self._udp_routes.pop(peer_id, None)
        if self._remote_peer_id == peer_id:
            self._advance_capture_epoch()
            self._state = AppState.ACTIVE_LOCAL
            self._remote_peer_id = None
            self._capture.set_suppressing(False)
            self._sent_held.clear()
        self._unplace_peer(peer_id)
        self._sync_cursor()

    def _place_peer(
        self, peer_id: str, monitors: list[MonitorInfo], default_side: Edge,
    ) -> tuple[int, int] | None:
        """(Re)add *peer_id*'s monitors to the layout at its placement.

        Uses the saved placement if there is one, otherwise puts the peer's
        bounding box on *default_side* of ours. Returns the offset used, or
        ``None`` if the peer reported no monitors.
        """
        if not monitors:
            return None
        offset = self._placements.get(peer_id)
        if offset is None:
            offset = default_offset(self._local_monitors, monitors, default_side)
        self._peer_monitors[peer_id] = list(monitors)
        self._peer_offsets[peer_id] = offset
        self._layout.remove_peer(peer_id)
        self._layout.add_peer_monitors(peer_id, monitors, offset_x=offset[0], offset_y=offset[1])
        self._rebuild_edge_detector()
        log.info(
            "Placed %s: %d monitor(s) at offset (%d, %d)",
            peer_id, len(monitors), offset[0], offset[1],
        )
        self._log_layout()
        self._notify_layout()
        return offset

    def _unplace_peer(self, peer_id: str) -> None:
        self._peer_monitors.pop(peer_id, None)
        self._peer_offsets.pop(peer_id, None)
        self._layout.remove_peer(peer_id)
        self._rebuild_edge_detector()
        self._notify_layout()

    def _apply_placement(self, peer_id: str, offset_x: int, offset_y: int) -> None:
        """A local placement change (from the GUI): apply, persist, and sync."""
        self._placements[peer_id] = (offset_x, offset_y)
        self._persist_placements()
        monitors = self._peer_monitors.get(peer_id)
        if monitors:
            self._place_peer(peer_id, monitors, Edge.RIGHT)
            self._sync_cursor()
        conn = self._peer_connections.get(peer_id) or self._inbound_connections.get(peer_id)
        if conn is not None and not conn.closed and self._loop is not None:
            self._loop.create_task(conn.send_screen_config(offset_x, offset_y))

    def _on_screen_config(
        self,
        peer_id: str,
        payload: dict[str, Any],
        monitors: list[MonitorInfo],
        *,
        persist: bool,
    ) -> None:
        """The peer told us where *our* monitors sit in its space; mirror it.

        Only the connecting side's saved placement is used at connect time
        (it always sends it), so only that side needs to persist.
        """
        try:
            offset = (-int(payload["offset_x"]), -int(payload["offset_y"]))
        except (KeyError, TypeError, ValueError):
            log.warning("Ignoring malformed screen_config from %s: %s", peer_id, payload)
            return
        log.info("Peer %s set our placement; mirroring at (%d, %d)", peer_id, *offset)
        changed = self._placements.get(peer_id) != offset
        self._placements[peer_id] = offset
        if persist and changed:
            self._persist_placements()
        self._place_peer(peer_id, monitors, Edge.RIGHT)

    def _persist_placements(self) -> None:
        """Write placements to the config file, leaving its other keys alone."""
        placements = [PlacementConfig(p, x, y) for p, (x, y) in sorted(self._placements.items())]
        self._config = dataclasses.replace(self._config, placements=placements)
        try:
            on_disk = load_config(self._config_path)
            save_config(dataclasses.replace(on_disk, placements=placements), self._config_path)
        except (OSError, ValueError, TypeError):
            log.warning("Could not save placements to config", exc_info=True)

    def _notify_layout(self) -> None:
        self._snapshot = LayoutSnapshot(
            local=tuple(self._local_monitors),
            peers=tuple(
                PeerLayout(pid, tuple(self._peer_monitors[pid]), ox, oy)
                for pid, (ox, oy) in self._peer_offsets.items()
            ),
        )
        for callback in self._layout_listeners:
            try:
                callback(self._snapshot)
            except Exception:
                log.exception("Layout listener failed")

    # -- Clipboard sharing ----------------------------------------------------

    def _handle_clipboard(self, conn: ControlConnection, fallback_id: object) -> None:
        async def on_clipboard(payload: dict[str, Any]) -> None:
            self._on_remote_clipboard(conn, _hostname_of(conn, fallback_id), payload)

        conn.on(ControlMessageType.CLIPBOARD_UPDATE, on_clipboard)

    def _on_local_clipboard(self, text: str) -> None:
        """Clipboard backend callback (any thread): text was copied here."""
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._broadcast_clipboard, text, None)

    def _broadcast_clipboard(self, text: str, source: ControlConnection | None) -> None:
        """Send *text* to every connected peer except *source*."""
        self._last_clipboard = text
        # JSON-escaped size, so the peer's message size limit can't drop the
        # connection on a huge copy
        if len(json.dumps(text)) > MAX_CONTROL_MESSAGE_SIZE - 1024:
            log.info("Clipboard too large to share (%d chars); not sent", len(text))
            return
        conns = {*self._peer_connections.values(), *self._inbound_connections.values()}
        for conn in conns:
            if conn is not source and not conn.closed and self._loop is not None:
                self._loop.create_task(_send_clipboard(conn, text))

    def _on_remote_clipboard(
        self, conn: ControlConnection, peer_id: str, payload: dict[str, Any],
    ) -> None:
        """A peer copied text: put it on our clipboard and pass it on."""
        text = payload.get("content")
        if not isinstance(text, str) or payload.get("content_type", "text/plain") != "text/plain":
            return
        if text == self._last_clipboard:
            return  # already have it; relaying again could loop around peers
        log.debug("Clipboard from %s (%d chars)", peer_id, len(text))
        if self._clipboard is not None:
            self._clipboard.set_text(text)
        # Peers that aren't connected to the source directly still get it
        self._broadcast_clipboard(text, conn)

    def _log_layout(self) -> None:
        for key, s in self._layout.screens.items():
            log.debug("Layout: %s %dx%d at (%d, %d)", key, s.width, s.height, s.x, s.y)

    def _rebuild_edge_detector(self) -> None:
        """Recreate the edge detector from the local screens in the layout."""
        self._edge_detector = EdgeDetector.from_layout(
            self._layout, self._config.local_peer_id,
        )

    def _sync_cursor(self) -> None:
        """Align the edge detector with the real OS cursor position."""
        pos = self._capture.cursor_position()
        log.debug("OS cursor position: %s", pos)
        if pos is not None and self._edge_detector is not None:
            self._edge_detector.reset(*pos)

    async def _on_inbound_connection(self, conn: ControlConnection) -> None:
        """Handle an incoming TCP control connection."""
        peer = conn.peername
        log.info("Inbound control connection from %s", peer)
        await conn.send_hello(self._local_monitors)

        conn.on(
            ControlMessageType.SWITCH_FOCUS,
            lambda payload: self._on_switch_from_peer(conn, payload),
        )
        self._handle_clipboard(conn, peer)

        async def on_screen_config(payload: dict[str, Any]) -> None:
            # May arrive before our hello wait below finishes; the hello
            # precedes it on the stream, so the monitors are already known.
            self._on_screen_config(
                _hostname_of(conn, peer), payload, _monitors_from_hello(conn), persist=False,
            )

        conn.on(ControlMessageType.SCREEN_CONFIG, on_screen_config)
        session_keys = conn.session_keys
        if session_keys is not None:
            self._udp_verifier.add(session_keys)
        run_task = asyncio.create_task(conn.run())

        peer_id: str | None = None
        if await _await_hello(conn):
            peer_id = _hostname_of(conn, peer)
            self._inbound_connections[peer_id] = conn
            # Placed to our left by default, mirroring the connector's
            # default; the connector's screen_config then confirms it.
            self._place_peer(peer_id, _monitors_from_hello(conn), Edge.LEFT)

        try:
            await run_task
        finally:
            log.info("Control connection from %s closed", peer)
            if session_keys is not None:
                self._udp_verifier.remove(session_keys)
            if peer_id is not None:
                if self._inbound_connections.get(peer_id) is conn:
                    del self._inbound_connections[peer_id]
                self._unplace_peer(peer_id)
            if self._controller_conn is conn:
                self._advance_capture_epoch()
                self._release_capture_ignore()
                self._incoming_session = 0
                self._release_injected()  # its releases will never arrive now
                self._state = AppState.ACTIVE_LOCAL
                self._controller_id = None
                self._controller_conn = None

    def _advance_capture_epoch(self) -> None:
        """Invalidate captured events queued before a focus/suppression change."""
        self._capture_epoch += 1

    def _ignore_capture(self) -> None:
        """Stop treating local input as ours while a peer drives this machine."""
        self._capture_ignore_gen += 1
        self._cancel_capture_ignore_timer()
        self._capture.set_ignoring(True)

    def _release_capture_ignore(self, grace: float | None = None) -> None:
        """Resume local capture, after a grace period for injected events."""
        self._capture_ignore_gen += 1
        gen = self._capture_ignore_gen
        self._cancel_capture_ignore_timer()
        delay = self._capture_grace if grace is None else grace
        if self._loop is None or delay <= 0:
            self._finish_capture_ignore(gen)
            return
        self._capture_ignore_timer = self._loop.call_later(
            delay, lambda: self._finish_capture_ignore(gen),
        )

    def _cancel_capture_ignore_timer(self) -> None:
        if self._capture_ignore_timer is not None:
            self._capture_ignore_timer.cancel()
            self._capture_ignore_timer = None

    def _finish_capture_ignore(self, gen: int) -> None:
        self._capture_ignore_timer = None
        if gen == self._capture_ignore_gen:
            self._capture.set_ignoring(False)

    def _on_escape_hotkey(self) -> None:
        """Called from capture thread when Ctrl+Alt+Escape is detected."""
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self._force_local_focus)

    def _force_local_focus(self) -> None:
        """Force focus back to local — escape hatch for stuck remote state."""
        if self._state != AppState.ACTIVE_REMOTE:
            return
        log.warning("Escape hotkey pressed — forcing local focus")
        self._advance_capture_epoch()
        self._release_capture_ignore(grace=0)
        session = self._outgoing_session
        # The hotkey's own Ctrl+Alt already went to the peer; release them
        # (and anything else held) there before we stop sending.
        releases = self._sent_held.release_events()
        if self._udp_transport is not None:
            self._udp_transport.set_focus_session(session)
            for release in releases:
                self._udp_transport.queue_event(release)
            self._udp_transport.flush_now()
            self._udp_transport.set_focus_session(0)
        conn = self._peer_connections.get(self._remote_peer_id or "") if self._remote_peer_id else None
        if conn is not None and not conn.closed and self._loop is not None:
            target = f"{self._config.local_peer_id}:0"
            self._loop.create_task(_send_release(conn, target, session))
        self._outgoing_session = 0
        self._state = AppState.ACTIVE_LOCAL
        self._remote_peer_id = None
        self._capture.set_suppressing(False)
        self._sync_cursor()

    def _on_capture_event(self, event: InputEvent) -> None:
        """Callback from the capture thread — marshals to the event loop."""
        if self._loop is None:
            return
        epoch = self._capture_epoch
        self._loop.call_soon_threadsafe(self._handle_captured_event, event, epoch)

    def _handle_captured_event(self, event: InputEvent, epoch: int | None = None) -> None:
        """Process a captured event on the event loop."""
        if epoch is not None and epoch != self._capture_epoch:
            log.debug("Dropping stale captured event from epoch %d", epoch)
            return
        # Capture only reports physical input (injected events are skipped)
        self._last_real_input = time.monotonic()
        if isinstance(event, MouseMove) and not self._seen_mouse_move:
            self._seen_mouse_move = True
            log.debug("Capture is delivering mouse moves (first: %s)", event)

        if self._tour_abort is not None:
            # The user touched the mouse/keyboard mid-tour: they're at this
            # machine, so stop touring, come straight home, and don't
            # forward the event.
            self._tour_abort.set()
            if self._state == AppState.ACTIVE_REMOTE:
                log.info("Real input during keep-awake tour; returning focus")
                self._return_focus_local(notify_peer=True)
                return

        if self._state == AppState.ACTIVE_LOCAL:
            # In ACTIVE_LOCAL, events pass through to local OS (not suppressed)
            self._local_held.update(event)
            # Edge detection: only mouse moves can trigger crossings
            if isinstance(event, MouseMove) and self._edge_detector is not None:
                pos = self._capture.cursor_position()
                if pos is not None:
                    # Injected warps, OS clamping and DPI scaling can all leave
                    # accumulated deltas out of step with the real cursor.
                    crossing = self._edge_detector.observe(pos[0], pos[1], event.dx, event.dy)
                else:
                    crossing = self._edge_detector.update(event.dx, event.dy)
                if crossing is not None and self._local_held.buttons:
                    self._explain_no_jump(
                        f"mouse button(s) {sorted(self._local_held.buttons)} are held; "
                        "the drag must finish here",
                        crossing.target_peer_id,
                    )
                elif crossing is not None:
                    self._initiate_focus_switch(
                        crossing.target_peer_id, crossing.entry_x, crossing.entry_y,
                    )
                else:
                    self._explain_no_jump()

        elif self._state == AppState.ACTIVE_REMOTE and self._udp_transport is not None:
            self._sent_held.update(event)
            self._udp_transport.queue_event(event)

    def _explain_no_jump(
        self, why: str | None = None, target_peer_id: str | None = None,
    ) -> None:
        """Log once per edge/reason why an outward push stayed on this machine."""
        detector = self._edge_detector
        if detector is None or detector.last_edge is None:
            self._last_edge_reason = None
            return
        screen_id, edge, x, y = detector.last_edge
        if why is None:
            screen = self._layout.get_screen(screen_id)
            adjacent = self._layout.get_adjacent(screen_id, edge) if screen else None
            if screen is None:
                why = f"{screen_id} is not in the current layout"
            elif adjacent is None:
                why = f"no monitor touches the {edge.value} edge of {screen_id} in the arrangement"
            elif _peer_of(adjacent.peer_id) == self._config.local_peer_id:
                why = f"the neighbour {adjacent.peer_id} is another local monitor"
            elif (
                _peer_of(adjacent.peer_id) != self._controller_id
                and _peer_of(adjacent.peer_id) not in self._peer_connections
            ):
                why = f"no active connection to peer {_peer_of(adjacent.peer_id)}"
            else:
                why = "the cursor did not reach the shared edge pixel"
        elif target_peer_id is not None:
            why = f"would jump to {target_peer_id}, but {why}"
        key = (screen_id, edge.value, why)
        if key == self._last_edge_reason:
            return
        self._last_edge_reason = key
        log.info(
            "Edge did not jump: pushed %s edge of %s at (%d,%d) — %s",
            edge.value, screen_id, x, y, why,
        )

    def _initiate_focus_switch(
        self, target_screen_id: str, entry_x: int, entry_y: int, *, tour: bool = False,
    ) -> None:
        """Switch focus to a remote peer.

        *target_screen_id* is a layout key (``"peer:N"``); *entry_x*/*entry_y*
        are relative to that monitor's origin. *tour* marks a keep-awake visit.
        """
        peer_id = _peer_of(target_screen_id)
        conn = self._peer_connections.get(peer_id)
        if conn is None:
            # e.g. our own mouse pushing toward a controller we don't drive
            log.info("Edge did not jump: no active connection to peer %s", peer_id)
            return

        session = conn.begin_focus()
        self._outgoing_session = session
        if self._udp_transport is not None:
            route = self._udp_routes.get(peer_id)
            if route is not None:
                self._udp_transport.set_target(route[0], self._config.udp_port, signer=route[1])
            self._udp_transport.set_focus_session(session)
        self._release_capture_ignore(grace=0)
        self._advance_capture_epoch()
        self._state = AppState.ACTIVE_REMOTE
        self._remote_peer_id = peer_id
        self._capture.set_suppressing(True)
        # Keys still held (e.g. a modifier) would otherwise stay down here:
        # their physical release is about to be swallowed and sent away.
        for release in self._local_held.release_events():
            self._emulate.inject(release)
        self._sent_held.clear()
        log.info("Focus → %s (entry: %d, %d)", target_screen_id, entry_x, entry_y)

        # Send SWITCH_FOCUS over TCP (fire-and-forget from sync context)
        if self._loop is not None:
            if tour:
                self._loop.create_task(conn.send_switch_focus(
                    target_screen_id, entry_x, entry_y, tour=True, session=session,
                ))
            else:
                self._loop.create_task(conn.send_switch_focus(
                    target_screen_id, entry_x, entry_y, session=session,
                ))

    def _return_focus_local(self, *, notify_peer: bool) -> None:
        """Take focus back from the peer we're driving, without an edge crossing."""
        self._advance_capture_epoch()
        peer_id = self._remote_peer_id
        session = self._outgoing_session
        releases = self._sent_held.release_events()
        if self._udp_transport is not None:
            self._udp_transport.set_focus_session(session)
            for release in releases:
                self._udp_transport.queue_event(release)
            self._udp_transport.flush_now()
            self._udp_transport.set_focus_session(0)
        self._outgoing_session = 0
        self._state = AppState.ACTIVE_LOCAL
        self._remote_peer_id = None
        self._capture.set_suppressing(False)
        conn = self._peer_connections.get(peer_id) if peer_id is not None else None
        if notify_peer and conn is not None and not conn.closed and self._loop is not None:
            target = f"{self._config.local_peer_id}:0"
            self._loop.create_task(_send_release(conn, target, session))
        self._sync_cursor()

    # -- Keep-awake tours (driven by the local API) ---------------------------

    def status(self) -> dict[str, Any]:
        """A JSON-safe summary for companion apps."""
        idle_ms = None
        if self._last_real_input is not None:
            idle_ms = int((time.monotonic() - self._last_real_input) * 1000)
        return {
            "state": self._state.name,
            "local_peer_id": self._config.local_peer_id,
            "peers": sorted(self._peer_connections),
            "controller": self._controller_id,
            "last_real_input_ms_ago": idle_ms,
            "touring": self._tour_abort is not None,
        }

    def _tour_blocker(self) -> str | None:
        if self._tour_abort is not None:
            return "tour in progress"
        if self._state != AppState.ACTIVE_LOCAL:
            return f"not local ({self._state.name})"
        if self._local_held.buttons or self._local_held.keys:
            return "input held"
        return None

    def _tour_target(self, peer_id: str) -> tuple[str, int, int] | None:
        """Layout key and entry point at the centre of *peer_id*'s primary monitor."""
        monitors = self._peer_monitors.get(peer_id)
        if not monitors:
            return None
        idx = next((i for i, m in enumerate(monitors) if m.is_primary), 0)
        mon = monitors[idx]
        return f"{peer_id}:{idx}", mon.width // 2, mon.height // 2

    async def tour(
        self,
        dwell_ms: int = 600,
        nudge_px: int = 4,
        *,
        pattern: str = "nudge",
        radius_px: int = 30,
    ) -> dict[str, Any]:
        """Visit every peer we drive, move its cursor, and come home.

        *pattern* ``"nudge"`` moves out by *nudge_px* and back; ``"circle"``
        traces a visible circle of *radius_px*. The moves are injected on the
        peer as real input, which resets its idle timer. Any physical input
        here aborts the tour immediately.
        """
        visited: list[str] = []
        reason = self._tour_blocker()
        if reason is not None:
            return {"visited": visited, "skipped_reason": reason}

        dwell = max(50, min(int(dwell_ms), 5000)) / 1000
        if pattern == "circle":
            moves = circle_deltas(max(2, min(int(radius_px), 400)))
        else:
            nudge = max(1, min(int(nudge_px), 50))
            moves = [(nudge, 0), (-nudge, 0)]
        home = self._capture.cursor_position()
        abort = self._tour_abort = asyncio.Event()
        try:
            for peer_id in list(self._peer_connections):
                if abort.is_set() or self._state != AppState.ACTIVE_LOCAL:
                    break
                target = self._tour_target(peer_id)
                if target is None:
                    continue
                self._initiate_focus_switch(*target, tour=True)
                if cast("AppState", self._state) != AppState.ACTIVE_REMOTE:
                    continue
                visited.append(peer_id)
                await self._tour_moves(abort, moves, dwell)
                if cast("AppState", self._state) == AppState.ACTIVE_REMOTE and self._remote_peer_id == peer_id:
                    self._return_focus_local(notify_peer=True)
        finally:
            if self._state == AppState.ACTIVE_REMOTE:
                self._return_focus_local(notify_peer=True)  # cancelled mid-visit
            self._tour_abort = None
            if home is not None and self._state == AppState.ACTIVE_LOCAL:
                # Suppression parks the cursor at the screen centre; put it back
                if self._capture.cursor_position() != home:
                    self._emulate.warp(*home)
                self._sync_cursor()

        aborted = abort.is_set()
        if visited:
            log.info("Keep-awake tour visited %s%s", ", ".join(visited), " (aborted)" if aborted else "")
        return {"visited": visited, "skipped_reason": "user input" if aborted else None}

    async def _tour_moves(self, abort: asyncio.Event, moves: list[tuple[int, int]], dwell: float) -> None:
        """Send *moves* to the peer one at a time, spread across *dwell* seconds."""
        # SWITCH_FOCUS goes over TCP and the moves over UDP: give the switch
        # (and the peer's entry warp) a moment to land first.
        if await _wait_event(abort, min(0.1, dwell / 3)):
            return
        step = dwell / len(moves)
        for dx, dy in moves:
            if self._udp_transport is None or self._state != AppState.ACTIVE_REMOTE:
                return
            # Flushed one at a time: queued together they'd coalesce
            self._udp_transport.queue_event(MouseMove(dx=dx, dy=dy))
            self._udp_transport.flush_now()
            if await _wait_event(abort, step):
                return

    async def _on_local_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Handle one local API request (see net/local_api.py)."""
        kind = request.get("type")
        if kind == "status":
            return {"ok": True, **self.status()}
        if kind == "tour":
            pattern = request.get("pattern", "nudge")
            if pattern not in ("nudge", "circle"):
                return {"ok": False, "error": "pattern must be 'nudge' or 'circle'"}
            try:
                dwell_ms = int(request.get("dwell_ms", 600))
                nudge_px = int(request.get("nudge_px", 4))
                radius_px = int(request.get("radius_px", 30))
            except (TypeError, ValueError):
                return {"ok": False, "error": "dwell_ms, nudge_px and radius_px must be integers"}
            return {"ok": True, **await self.tour(dwell_ms, nudge_px, pattern=pattern, radius_px=radius_px)}
        if kind == "sync":
            # A companion app moved the cursor with injected input, which
            # our hook ignores: re-read the real position
            if self._state == AppState.ACTIVE_LOCAL:
                self._sync_cursor()
            return {"ok": True}
        return {"ok": False, "error": f"unknown request type: {kind}"}

    async def _on_switch_from_peer(self, conn: ControlConnection, payload: dict[str, Any]) -> None:
        """Apply a SWITCH_FOCUS message by its intent, not its connection."""
        if payload.get("return_focus"):
            await self._on_switch_focus(payload)
            return
        if payload.get("release"):
            if self._state == AppState.CONTROLLED:
                self._on_release_from_controller(conn)
            else:
                log.debug("Ignoring focus release while %s", self._state.name)
            return
        self._on_focus_from_controller(conn, _hostname_of(conn, conn.peername), payload)

    async def _on_switch_focus(self, payload: dict[str, Any]) -> None:
        """Focus handed back to us by a peer we were driving."""
        session = _session_of(payload)
        if self._outgoing_session and session and session != self._outgoing_session:
            log.warning(
                "Ignoring stale focus return (session %d, expected %d)",
                session, self._outgoing_session,
            )
            return
        log.info("Focus returned on %s", payload.get("target"))
        self._release_capture_ignore(grace=0)
        self._outgoing_session = 0
        if self._udp_transport is not None:
            self._udp_transport.set_focus_session(0)
        self._state = AppState.ACTIVE_LOCAL
        self._remote_peer_id = None
        self._capture.set_suppressing(False)
        self._sent_held.clear()  # the peer released them when handing back
        self._enter_at(payload)
        self._advance_capture_epoch()

    def _on_focus_from_controller(
        self, conn: ControlConnection, peer_id: str, payload: dict[str, Any],
    ) -> None:
        """A connecting peer moved its cursor onto our screen."""
        log.info(
            "Received focus from %s on %s (session %s)",
            peer_id, payload.get("target"), payload.get("session", 0),
        )
        self._incoming_session = _session_of(payload)
        self._ignore_capture()
        if self._udp_transport is not None:
            self._udp_transport.set_focus_session(0)
        self._release_injected()  # anything left from a previous visit
        # A keep-awake tour is a brief visit: put the cursor back afterwards
        self._tour_restore_pos = self._emulate.cursor_position() if payload.get("tour") else None
        self._state = AppState.CONTROLLED
        self._controller_id = peer_id
        self._controller_conn = conn
        self._enter_at(payload)
        self._advance_capture_epoch()

    def _on_release_from_controller(self, conn: ControlConnection) -> None:
        """The controller took focus back without crossing our edge (e.g. a tour ended)."""
        if self._controller_conn is not conn:
            log.info(
                "Focus release arrived on a different connection; clearing controller %s",
                self._controller_id,
            )
        log.info("Focus released by %s", self._controller_id)
        self._release_capture_ignore()
        self._incoming_session = 0
        self._release_injected()
        self._state = AppState.ACTIVE_LOCAL
        self._controller_id = None
        self._controller_conn = None
        pos, self._tour_restore_pos = self._tour_restore_pos, None
        if pos is not None:
            self._emulate.warp(*pos)
        self._sync_cursor()
        self._advance_capture_epoch()

    def _enter_at(self, payload: dict[str, Any]) -> None:
        """Warp the cursor to a SWITCH_FOCUS entry point."""
        entry_x = payload.get("entry_x", 0)
        entry_y = payload.get("entry_y", 0)

        # Entry is relative to the target monitor; convert to desktop coords
        monitor = self._target_monitor(payload.get("target"))
        if monitor is not None:
            entry_x += monitor.x
            entry_y += monitor.y
        self._emulate.warp(entry_x, entry_y)

        if self._edge_detector is not None:
            self._edge_detector.reset(entry_x, entry_y)

    def _target_monitor(self, target: object) -> MonitorInfo | None:
        """Resolve a ``"peer:N"`` target to local monitor N."""
        if not isinstance(target, str) or ":" not in target:
            return None
        idx = target.rsplit(":", 1)[1]
        if not idx.isdigit() or int(idx) >= len(self._local_monitors):
            return None
        return self._local_monitors[int(idx)]

    def _on_remote_events(self, events: list[InputEvent], session: int | None = None) -> None:
        """Handle events received from the remote peer via UDP."""
        if session is None:
            session = self._udp_transport.received_session if self._udp_transport is not None else 0
        if self._state != AppState.CONTROLLED:
            # Injecting late packets after a hand-back makes them reappear as
            # local input, which can immediately bounce focus back.
            log.debug("Dropping %d remote event(s) while %s", len(events), self._state.name)
            return
        if self._incoming_session and session != self._incoming_session:
            log.debug(
                "Dropping %d remote event(s) from stale focus session %d (expected %d)",
                len(events), session, self._incoming_session,
            )
            return
        for index, event in enumerate(events):
            if self._state != AppState.CONTROLLED or (
                self._incoming_session and session != self._incoming_session
            ):
                log.debug(
                    "Dropping %d remaining event(s) from focus batch",
                    len(events) - index,
                )
                break
            self._emulate.inject(event)
            self._injected_held.update(event)
            if isinstance(event, MouseMove):
                self._check_return_to_controller(event)

    def _release_injected(self) -> None:
        """Release keys/buttons the controller left held on this machine."""
        for release in self._injected_held.release_events():
            self._emulate.inject(release)

    def _check_return_to_controller(self, move: MouseMove) -> None:
        """Hand focus back if the injected cursor crossed toward the controller."""
        if self._edge_detector is None or self._controller_conn is None:
            return
        if self._injected_held.buttons:
            self._explain_no_jump(
                f"mouse button(s) {sorted(self._injected_held.buttons)} are held; "
                "the drag must finish here",
            )
            return  # mid-drag: keep the drag (and its release) on this machine
        # Ask the OS where the cursor really is: injected moves are subject
        # to acceleration and clamping, so summing deltas would drift.
        pos = self._emulate.cursor_position()
        if pos is not None:
            crossing = self._edge_detector.observe(pos[0], pos[1], move.dx, move.dy)
        else:
            crossing = self._edge_detector.update(move.dx, move.dy)
        if crossing is None:
            self._explain_no_jump()
            return
        if _peer_of(crossing.target_peer_id) != self._controller_id:
            self._explain_no_jump(
                f"this edge leads to {crossing.target_peer_id}, not the controller "
                f"{self._controller_id}",
            )
            return

        log.info(
            "Focus ← %s (entry: %d, %d)",
            crossing.target_peer_id, crossing.entry_x, crossing.entry_y,
        )
        conn = self._controller_conn
        session = self._incoming_session
        self._advance_capture_epoch()
        self._release_capture_ignore()
        self._incoming_session = 0
        self._state = AppState.ACTIVE_LOCAL
        self._controller_id = None
        self._controller_conn = None
        # Held modifiers would stay down here; the controller's physical
        # release now goes to its own OS.
        self._release_injected()
        if self._loop is not None:
            self._loop.create_task(conn.send_switch_focus(
                crossing.target_peer_id, crossing.entry_x, crossing.entry_y,
                return_focus=True, session=session,
            ))


async def _await_hello(conn: ControlConnection, timeout: float = 5.0) -> bool:
    """Wait until the peer's hello has been received."""
    for _ in range(int(timeout / 0.1)):
        if conn.peer_info:
            return True
        await asyncio.sleep(0.1)
    return bool(conn.peer_info)


def circle_deltas(radius: int, steps: int = 16) -> list[tuple[int, int]]:
    """Relative moves: out to *radius*, once around a circle, back to the start.

    Built from integer points on the circle, so the moves sum to exactly zero.
    """
    points = [
        (round(radius * math.cos(2 * math.pi * k / steps)), round(radius * math.sin(2 * math.pi * k / steps)))
        for k in range(steps + 1)
    ]
    path = [(0, 0), *points, (0, 0)]
    return [(x1 - x0, y1 - y0) for (x0, y0), (x1, y1) in zip(path, path[1:], strict=False)]


async def _wait_event(event: asyncio.Event, timeout: float) -> bool:
    """Wait up to *timeout* seconds for *event*; True if it was set."""
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except TimeoutError:
        return False
    return True


async def _send_release(conn: ControlConnection, target: str, session: int = 0) -> None:
    try:
        await conn.send_switch_focus(target, 0, 0, release=True, session=session)
    except (ConnectionError, OSError):
        log.debug("Could not send focus release; connection closed")


async def _send_clipboard(conn: ControlConnection, text: str) -> None:
    try:
        await conn.send_clipboard(text)
    except (ConnectionError, OSError):
        log.debug("Could not send clipboard; connection closed")


def _hostname_of(conn: ControlConnection, fallback: object) -> str:
    """The peer id a connection's hello announced."""
    return str(conn.peer_info.get("hostname", fallback))


def _monitors_from_hello(conn: ControlConnection) -> list[MonitorInfo]:
    """The peer's monitors, falling back to the legacy single ``screen`` key."""
    monitors = conn.peer_monitors
    if monitors:
        return monitors
    screen = conn.peer_info.get("screen")
    if not screen:
        return []
    return [MonitorInfo(
        name="screen",
        x=0,
        y=0,
        width=screen.get("width", 1920),
        height=screen.get("height", 1080),
        is_primary=True,
    )]


def _peer_of(screen_id: str) -> str:
    """Strip the ``:N`` monitor suffix from a layout key."""
    return screen_id.rsplit(":", 1)[0] if ":" in screen_id else screen_id


def _session_of(payload: dict[str, Any]) -> int:
    """Read a focus session, treating legacy/absent values as zero."""
    try:
        return max(0, int(payload.get("session", 0) or 0))
    except (TypeError, ValueError):
        return 0
