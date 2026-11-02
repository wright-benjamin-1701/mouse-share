"""Localhost-only control API for companion apps (e.g. mouse-jiggler).

Same framing as the control channel — u32 (LE) length | UTF-8 JSON — but a
separate request/response protocol, bound to 127.0.0.1 only so nothing on
the network can reach it. Each request is a JSON object with a ``type``;
each gets exactly one JSON object back.

Requests:
  {"type": "status"}
      -> {"ok": true, "state": "ACTIVE_LOCAL", "peers": [...],
          "controller": str | null, "last_real_input_ms_ago": int | null}
  {"type": "tour", "dwell_ms": 600, "nudge_px": 4}
      -> {"ok": true, "visited": [...], "skipped_reason": str | null}
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import struct
from typing import TYPE_CHECKING, Any

from mouse_share.net.protocol import read_length_prefixed, write_length_prefixed

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)

DEFAULT_LOCAL_API_PORT = 24850
LOCAL_API_HOST = "127.0.0.1"


def encode_message(message: dict[str, Any]) -> bytes:
    """Encode *message* as a length-prefixed JSON frame."""
    data = json.dumps(message, separators=(",", ":")).encode("utf-8")
    return struct.pack("<I", len(data)) + data


class LocalApiServer:
    """Serves request/response JSON on a loopback TCP port."""

    def __init__(self, handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]) -> None:
        self._handler = handler
        self._server: asyncio.Server | None = None

    @property
    def port(self) -> int | None:
        """The bound port (useful when started on port 0 in tests)."""
        if self._server is None or not self._server.sockets:
            return None
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self, port: int = DEFAULT_LOCAL_API_PORT, host: str = LOCAL_API_HOST) -> None:
        self._server = await asyncio.start_server(self._handle_client, host, port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
            self._server = None

    async def _handle_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                data = await read_length_prefixed(reader)
                response = await self._dispatch(data)
                await write_length_prefixed(writer, json.dumps(response, separators=(",", ":")).encode())
        except (asyncio.IncompleteReadError, ConnectionError):
            pass  # client went away
        except ValueError as e:
            log.debug("Local API client sent an oversized frame: %s", e)
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    async def _dispatch(self, data: bytes) -> dict[str, Any]:
        try:
            request = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {"ok": False, "error": "invalid JSON"}
        if not isinstance(request, dict) or not isinstance(request.get("type"), str):
            return {"ok": False, "error": "missing 'type'"}
        try:
            return await self._handler(request)
        except Exception:
            log.exception("Local API request failed: %s", request.get("type"))
            return {"ok": False, "error": "internal error"}
