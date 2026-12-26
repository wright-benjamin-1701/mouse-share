"""Tests for net/auth.py — pairing handshake and datagram authentication."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from mouse_share.app import App
from mouse_share.config import AppConfig
from mouse_share.net import auth
from mouse_share.net.auth import (
    DatagramSigner,
    DatagramVerifier,
    PairingError,
    SessionKeys,
    generate_pairing_key,
    normalize_pairing_key,
)
from mouse_share.net.control import ControlConnection, ControlServer, connect_to_peer
from mouse_share.net.protocol import ControlMessageType, encode_control_message
from tests.unit.test_app import MockCapture, MockEmulate

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

KEY = generate_pairing_key()
KEYS = SessionKeys(key_id=b"k" * 8, key=b"s" * 32)


class Listener:
    """A ControlServer on a free loopback port, recording accepted peers."""

    def __init__(self) -> None:
        self.accepted: asyncio.Queue[ControlConnection] = asyncio.Queue()
        self.server = ControlServer(self.accepted.put, KEY)
        self.port = 0

    async def start(self) -> None:
        await self.server.start("127.0.0.1", 0)
        assert self.server._server is not None
        self.port = self.server._server.sockets[0].getsockname()[1]


@pytest.fixture
async def listener() -> AsyncIterator[Listener]:
    item = Listener()
    await item.start()
    yield item
    assert item.server._server is not None
    item.server._server.close()


class TestPairingKey:
    def test_generated_keys_are_unique_and_valid(self) -> None:
        a, b = generate_pairing_key(), generate_pairing_key()
        assert a != b
        assert len(normalize_pairing_key(a)) == 32

    def test_typing_differences_do_not_matter(self) -> None:
        assert normalize_pairing_key(f" {KEY.lower().replace('-', ' ')}\n") == normalize_pairing_key(KEY)

    @pytest.mark.parametrize("key", ["", "short", "----------------------"])
    def test_weak_keys_are_refused(self, key: str) -> None:
        with pytest.raises(ValueError, match="at least"):
            normalize_pairing_key(key)


class TestHandshake:
    async def test_same_key_connects_with_matching_udp_keys(self, listener: Listener) -> None:
        conn = await connect_to_peer("127.0.0.1", listener.port, pairing_key=KEY)
        accepted = await asyncio.wait_for(listener.accepted.get(), 2)
        assert conn.session_keys is not None
        assert conn.session_keys == accepted.session_keys
        await conn.close()
        await accepted.close()

    async def test_each_connection_gets_its_own_udp_key(self, listener: Listener) -> None:
        a = await connect_to_peer("127.0.0.1", listener.port, pairing_key=KEY)
        b = await connect_to_peer("127.0.0.1", listener.port, pairing_key=KEY)
        assert a.session_keys != b.session_keys
        await a.close()
        await b.close()

    async def test_different_key_is_rejected_on_both_ends(
        self, listener: Listener, caplog: pytest.LogCaptureFixture,
    ) -> None:
        with pytest.raises(PairingError, match="mismatch"):
            await connect_to_peer("127.0.0.1", listener.port, pairing_key=generate_pairing_key())
        await asyncio.sleep(0.05)
        assert listener.accepted.empty()
        assert "Rejected unauthenticated peer" in caplog.text

    async def test_client_that_skips_its_proof_is_rejected(self, listener: Listener) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
        writer.write(encode_control_message(ControlMessageType.AUTH_CHALLENGE, {"nonce": "00" * 32}))
        writer.write(encode_control_message(ControlMessageType.AUTH_RESPONSE, {"mac": "00" * 32}))
        writer.write(encode_control_message(ControlMessageType.SWITCH_FOCUS, {"target": "x:0"}))
        await asyncio.wait_for(reader.read(), 2)  # closed by the server
        assert listener.accepted.empty()
        writer.close()

    async def test_older_version_is_rejected(
        self, listener: Listener, caplog: pytest.LogCaptureFixture,
    ) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
        writer.write(encode_control_message(ControlMessageType.HELLO, {"hostname": "old"}))
        await asyncio.wait_for(reader.read(), 2)
        assert listener.accepted.empty()
        assert "older version" in caplog.text
        writer.close()

    async def test_silent_peer_times_out(
        self, listener: Listener, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setattr(auth, "HANDSHAKE_TIMEOUT", 0.05)
        reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
        assert await asyncio.wait_for(reader.read(), 2) == b""
        assert "no answer" in caplog.text
        writer.close()

    async def test_oversized_message_is_rejected(self, listener: Listener) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", listener.port)
        writer.write(b"\xff\xff\x0f\x00")
        assert await asyncio.wait_for(reader.read(), 2) == b""
        assert listener.accepted.empty()
        writer.close()


class TestDatagrams:
    def _pair(self) -> tuple[DatagramSigner, DatagramVerifier]:
        verifier = DatagramVerifier()
        verifier.add(KEYS)
        return DatagramSigner(KEYS), verifier

    def test_round_trip(self) -> None:
        signer, verifier = self._pair()
        assert verifier.open(signer.seal(b"payload")) == b"payload"

    def test_every_byte_is_protected(self) -> None:
        signer, verifier = self._pair()
        sealed = signer.seal(b"payload")
        for i in range(len(sealed)):
            tampered = bytearray(sealed)
            tampered[i] ^= 1
            with pytest.raises(PairingError):
                verifier.open(bytes(tampered))
        assert verifier.open(sealed) == b"payload"  # forgeries didn't burn the counter

    def test_replay_is_rejected(self) -> None:
        signer, verifier = self._pair()
        sealed = signer.seal(b"x")
        verifier.open(sealed)
        with pytest.raises(PairingError, match="replayed"):
            verifier.open(sealed)

    def test_reordered_datagrams_are_accepted_once(self) -> None:
        signer, verifier = self._pair()
        first, second, third = (signer.seal(p) for p in (b"1", b"2", b"3"))
        assert [verifier.open(d) for d in (third, first, second)] == [b"3", b"1", b"2"]
        with pytest.raises(PairingError, match="replayed"):
            verifier.open(first)

    def test_datagram_older_than_the_window_is_rejected(self) -> None:
        signer, verifier = self._pair()
        old = signer.seal(b"old")
        for _ in range(64):
            verifier.open(signer.seal(b"x"))
        with pytest.raises(PairingError, match="replayed"):
            verifier.open(old)

    def test_closed_connection_is_no_longer_accepted(self) -> None:
        signer, verifier = self._pair()
        verifier.remove(KEYS)
        with pytest.raises(PairingError, match="not from a paired"):
            verifier.open(signer.seal(b"x"))

    @pytest.mark.parametrize("data", [b"", b"k" * 8, b"k" * 31])
    def test_short_datagrams_are_rejected(self, data: bytes) -> None:
        with pytest.raises(PairingError):
            self._pair()[1].open(data)


async def test_input_goes_to_the_focused_peer_with_its_own_key() -> None:
    """With two peers connected, focus decides the UDP target and signer."""
    from unittest.mock import AsyncMock, MagicMock

    app = App(
        config=AppConfig(local_peer_id="me"), capture=MockCapture(), emulate=MockEmulate(), no_detect=True,
    )
    app._loop = asyncio.get_running_loop()
    app._udp_transport = MagicMock()
    routes = {}
    for name in ("a", "b"):
        conn = MagicMock()
        conn.begin_focus.return_value = 1
        conn.send_switch_focus = AsyncMock()
        app._peer_connections[name] = conn
        routes[name] = app._udp_routes[name] = (f"host-{name}", DatagramSigner(KEYS))
    app._initiate_focus_switch("a:0", 0, 0)
    app._udp_transport.set_target.assert_called_once_with("host-a", 24801, signer=routes["a"][1])
    await asyncio.sleep(0)
