"""Tests for net/local_api.py — loopback request/response server."""

from __future__ import annotations

import asyncio
import json
import struct
from typing import Any

import pytest

from mouse_share.net.local_api import LocalApiServer, encode_message


async def _request(port: int, message: dict[str, Any] | bytes) -> dict[str, Any]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        if isinstance(message, bytes):
            writer.write(struct.pack("<I", len(message)) + message)
        else:
            writer.write(encode_message(message))
        await writer.drain()
        (length,) = struct.unpack("<I", await reader.readexactly(4))
        return json.loads(await reader.readexactly(length))
    finally:
        writer.close()


@pytest.fixture
async def server():
    seen: list[dict[str, Any]] = []

    async def handler(req: dict[str, Any]) -> dict[str, Any]:
        seen.append(req)
        if req["type"] == "boom":
            raise RuntimeError("boom")
        return {"ok": True, "echo": req["type"]}

    srv = LocalApiServer(handler)
    await srv.start(port=0)
    srv.seen = seen  # type: ignore[attr-defined]
    yield srv
    await srv.stop()


async def test_round_trip(server: LocalApiServer) -> None:
    assert await _request(server.port, {"type": "status"}) == {"ok": True, "echo": "status"}


async def test_multiple_requests_on_one_connection(server: LocalApiServer) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", server.port)
    for kind in ("a", "b"):
        writer.write(encode_message({"type": kind}))
        await writer.drain()
        (length,) = struct.unpack("<I", await reader.readexactly(4))
        assert json.loads(await reader.readexactly(length))["echo"] == kind
    writer.close()


async def test_invalid_json(server: LocalApiServer) -> None:
    resp = await _request(server.port, b"{nope")
    assert resp == {"ok": False, "error": "invalid JSON"}


async def test_missing_type(server: LocalApiServer) -> None:
    resp = await _request(server.port, {"x": 1})
    assert resp["ok"] is False
    assert server.seen == []  # type: ignore[attr-defined]


async def test_handler_error_is_reported(server: LocalApiServer) -> None:
    resp = await _request(server.port, {"type": "boom"})
    assert resp == {"ok": False, "error": "internal error"}


async def test_binds_loopback_only(server: LocalApiServer) -> None:
    host = server._server.sockets[0].getsockname()[0]  # type: ignore[union-attr]
    assert host == "127.0.0.1"
