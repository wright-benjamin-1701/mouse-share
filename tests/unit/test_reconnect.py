"""Tests for saved peers and automatic reconnection."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from mouse_share import app as app_module
from mouse_share.config import AppConfig, PeerConfig, load_config, save_config
from tests.unit.test_app import MockCapture, MockEmulate

if TYPE_CHECKING:
    from pathlib import Path


def _app(tmp_path: Path, *, peers: list[PeerConfig] | None = None, reconnect: bool = True) -> app_module.App:
    path = tmp_path / "config.json"
    config = AppConfig(local_peer_id="me", peers=peers or [])
    save_config(config, path)
    return app_module.App(
        config=config, capture=MockCapture(), emulate=MockEmulate(),
        no_detect=True, config_path=path, reconnect=reconnect,
    )


@pytest.fixture
def fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "RECONNECT_MIN", 0.01)
    monkeypatch.setattr(app_module, "RECONNECT_MAX", 0.02)


def test_connect_host_is_remembered(tmp_path: Path) -> None:
    app = _app(tmp_path)
    app._remember_peer("pop-os")
    app._remember_peer("pop-os")  # no duplicates
    saved = load_config(tmp_path / "config.json").peers
    assert [p.hostname for p in saved] == ["pop-os"]


def test_hosts_include_saved_peers_once(tmp_path: Path) -> None:
    app = _app(tmp_path, peers=[PeerConfig("a", "pop-os"), PeerConfig("b", "nas", tcp_port=1234)])
    assert app._hosts_to_connect("pop-os") == [("pop-os", 24800), ("nas", 1234)]
    assert app._hosts_to_connect(None) == [("pop-os", 24800), ("nas", 1234)]


def test_no_reconnect_ignores_saved_peers(tmp_path: Path) -> None:
    app = _app(tmp_path, peers=[PeerConfig("a", "pop-os")], reconnect=False)
    assert app._hosts_to_connect(None) == []
    assert app._hosts_to_connect("x") == [("x", 24800)]


async def test_retries_until_reachable_then_after_close(tmp_path: Path, fast_backoff: None) -> None:
    app = _app(tmp_path)
    attempts: list[str] = []
    closed = [asyncio.Event(), asyncio.Event()]

    async def fake_connect(host: str, port: int):
        attempts.append(host)
        n = len(attempts)
        if n <= 2:
            raise ConnectionRefusedError("refused")
        if n <= 4:
            async def connection() -> None:
                await asyncio.sleep(0.01)  # connected briefly, then dropped
                closed[n - 3].set()
            return asyncio.create_task(connection())
        await asyncio.Event().wait()  # stay "connecting" so the loop parks
        return None

    app._connect_to_peer = fake_connect  # type: ignore[method-assign]
    task = asyncio.create_task(app._maintain_connection("pop-os", 24800))
    await asyncio.wait_for(closed[1].wait(), 2)
    await asyncio.sleep(0.05)
    task.cancel()
    assert len(attempts) == 5  # 2 failures, 2 short-lived connections, 1 pending
