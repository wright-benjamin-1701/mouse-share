"""Tests for keep-awake tours and the controller-initiated focus release."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

from mouse_share.app import AppState
from mouse_share.edge.layout import Edge
from mouse_share.event.types import KeyPress, MouseMove
from mouse_share.screen import MonitorInfo
from tests.unit.test_app import _make_app

PEER_MONITORS = [
    MonitorInfo("S", -1920, 0, 1920, 1080, False),
    MonitorInfo("P", 0, 0, 2560, 1440, True),
]


def _udp_moves(udp: MagicMock) -> list[MouseMove]:
    return [c.args[0] for c in udp.queue_event.call_args_list if isinstance(c.args[0], MouseMove)]


def _controller():
    app, capture, emulate = _make_app()
    app._loop = asyncio.get_running_loop()
    app._state = AppState.ACTIVE_LOCAL
    app._local_monitors = app._detect_local_monitors()
    app._setup_layout()
    app._place_peer("remote", PEER_MONITORS, Edge.RIGHT)
    conn = MagicMock()
    conn.closed = False
    conn.send_switch_focus = AsyncMock()
    app._peer_connections["remote"] = conn
    app._udp_transport = MagicMock()
    capture.position = (100, 100)
    return app, capture, emulate, conn


class TestTour:
    async def test_visits_peer_primary_centre_and_returns(self) -> None:
        app, capture, emulate, conn = _controller()

        result = await app.tour(dwell_ms=60, nudge_px=3)
        await asyncio.sleep(0)

        assert result == {"visited": ["remote"], "skipped_reason": None}
        assert app.state == AppState.ACTIVE_LOCAL
        assert not capture.suppressing
        calls = conn.send_switch_focus.await_args_list
        assert calls[0].args == ("remote:1", 1280, 720)
        assert calls[0].kwargs["tour"] is True
        assert calls[0].kwargs["session"] is not None
        assert calls[-1].kwargs["release"] is True
        assert _udp_moves(app._udp_transport) == [MouseMove(3, 0), MouseMove(-3, 0)]
        assert app.status()["touring"] is False

    async def test_restores_cursor_if_parked(self) -> None:
        app, capture, emulate, conn = _controller()

        async def park() -> None:
            await asyncio.sleep(0.01)
            capture.position = (960, 540)  # suppression parked it

        asyncio.create_task(park())
        await app.tour(dwell_ms=60)
        assert emulate.warped == (100, 100)

    async def test_skipped_when_not_local(self) -> None:
        app, capture, emulate, conn = _controller()
        app._state = AppState.ACTIVE_REMOTE
        result = await app.tour()
        assert result["visited"] == []
        assert result["skipped_reason"].startswith("not local")
        conn.send_switch_focus.assert_not_awaited()

    async def test_skipped_while_key_held(self) -> None:
        app, capture, emulate, conn = _controller()
        app._local_held.update(KeyPress(scancode=0x04))
        assert (await app.tour())["skipped_reason"] == "input held"

    async def test_no_peers_is_a_noop(self) -> None:
        app, capture, emulate, conn = _controller()
        app._peer_connections.clear()
        assert await app.tour() == {"visited": [], "skipped_reason": None}

    async def test_real_input_aborts_and_is_not_forwarded(self) -> None:
        app, capture, emulate, conn = _controller()

        async def user_moves() -> None:
            await asyncio.sleep(0.02)
            app._handle_captured_event(MouseMove(dx=5, dy=0))

        asyncio.create_task(user_moves())
        result = await app.tour(dwell_ms=2000)
        await asyncio.sleep(0)

        assert result["skipped_reason"] == "user input"
        assert app.state == AppState.ACTIVE_LOCAL
        assert MouseMove(5, 0) not in _udp_moves(app._udp_transport)
        assert conn.send_switch_focus.await_args_list[-1].kwargs["release"] is True

    async def test_concurrent_tour_refused(self) -> None:
        app, capture, emulate, conn = _controller()
        first = asyncio.create_task(app.tour(dwell_ms=100))
        await asyncio.sleep(0.01)
        assert (await app.tour())["skipped_reason"] == "tour in progress"
        await first


class TestStatusAndRequests:
    async def test_status_reports_idle_time(self) -> None:
        app, capture, emulate, conn = _controller()
        assert app.status()["last_real_input_ms_ago"] is None
        app._handle_captured_event(MouseMove(dx=1, dy=0))
        status = app.status()
        assert status["peers"] == ["remote"]
        assert status["state"] == "ACTIVE_LOCAL"
        assert 0 <= status["last_real_input_ms_ago"] < 1000

    async def test_request_dispatch(self) -> None:
        app, capture, emulate, conn = _controller()
        assert (await app._on_local_request({"type": "status"}))["ok"] is True
        assert (await app._on_local_request({"type": "nope"}))["ok"] is False
        bad = await app._on_local_request({"type": "tour", "dwell_ms": "x"})
        assert bad["ok"] is False
        ok = await app._on_local_request({"type": "tour", "dwell_ms": 50})
        assert ok["ok"] is True and ok["visited"] == ["remote"]


class TestControlledRelease:
    def _peer(self):
        app, capture, emulate = _make_app(peer_id="remote")
        app._local_monitors = app._detect_local_monitors()
        app._setup_layout()
        app._rebuild_edge_detector()
        return app, capture, emulate

    def test_release_restores_cursor_after_tour_visit(self) -> None:
        app, capture, emulate = self._peer()
        conn = MagicMock()
        emulate.position = (300, 400)
        app._on_focus_from_controller(conn, "pc", {"target": "remote:0", "entry_x": 960, "entry_y": 540, "tour": True})
        assert app.state == AppState.CONTROLLED
        assert emulate.warped == (960, 540)

        app._on_release_from_controller(conn)
        assert app.state == AppState.ACTIVE_LOCAL
        assert app._controller_conn is None
        assert emulate.warped == (300, 400)

    def test_release_after_normal_entry_leaves_cursor(self) -> None:
        app, capture, emulate = self._peer()
        conn = MagicMock()
        emulate.position = (300, 400)
        app._on_focus_from_controller(conn, "pc", {"target": "remote:0", "entry_x": 0, "entry_y": 10})
        app._on_release_from_controller(conn)
        assert app.state == AppState.ACTIVE_LOCAL
        assert emulate.warped == (0, 10)

    def test_release_from_other_connection_still_clears_controller(self) -> None:
        app, capture, emulate = self._peer()
        conn = MagicMock()
        app._on_focus_from_controller(conn, "pc", {"target": "remote:0"})
        app._on_release_from_controller(MagicMock())
        assert app.state == AppState.ACTIVE_LOCAL
        assert app._controller_conn is None


class TestCirclePattern:
    def test_circle_deltas_close_exactly(self) -> None:
        from mouse_share.app import circle_deltas

        moves = circle_deltas(30)
        assert sum(dx for dx, _ in moves) == 0
        assert sum(dy for _, dy in moves) == 0
        xs = [0]
        for dx, _ in moves:
            xs.append(xs[-1] + dx)
        assert max(xs) == 30 and min(xs) == -30  # visibly large

    async def test_tour_sends_circle_to_peer(self) -> None:
        app, capture, emulate, conn = _controller()
        result = await app.tour(dwell_ms=100, pattern="circle", radius_px=20)
        moves = _udp_moves(app._udp_transport)
        assert result["visited"] == ["remote"]
        assert len(moves) > 10
        assert sum(m.dx for m in moves) == 0 and sum(m.dy for m in moves) == 0

    async def test_circle_aborts_mid_way(self) -> None:
        app, capture, emulate, conn = _controller()

        async def user_moves() -> None:
            await asyncio.sleep(0.3)
            app._handle_captured_event(MouseMove(dx=5, dy=0))

        asyncio.create_task(user_moves())
        result = await app.tour(dwell_ms=2000, pattern="circle")
        assert result["skipped_reason"] == "user input"
        assert 0 < len(_udp_moves(app._udp_transport)) < 18

    async def test_request_validation_and_sync(self) -> None:
        app, capture, emulate, conn = _controller()
        bad = await app._on_local_request({"type": "tour", "pattern": "zigzag"})
        assert bad["ok"] is False
        capture.position = (500, 600)
        assert await app._on_local_request({"type": "sync"}) == {"ok": True}
        assert (app._edge_detector.x, app._edge_detector.y) == (500, 600)
