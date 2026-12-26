"""Peer authentication with a pre-shared pairing key.

TCP: before anything else is exchanged, both ends prove they hold the pairing
key (the connector is the client):

  client -> server: auth_challenge {nonce: Nc}
  server -> client: auth_challenge {nonce: Ns, mac: HMAC(key, "server" | Nc | Ns)}
  client -> server: auth_response  {mac: HMAC(key, "client" | Nc | Ns)}

UDP: each control connection derives its own key from the nonces, and every
datagram is wrapped as:

  key_id (8 bytes) | counter:u64 (LE) | payload | HMAC tag (16 bytes)

Input only ever flows from the connector to the listener, so one key per
connection is enough. This authenticates peers; it does not encrypt traffic.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import secrets
import struct
from dataclasses import dataclass, field

from mouse_share.net.protocol import (
    ControlMessageType,
    decode_control_message,
    encode_control_message,
    read_length_prefixed,
)

HANDSHAKE_TIMEOUT = 5.0
MIN_KEY_LENGTH = 16

_NONCE_SIZE = 32
_MAX_HANDSHAKE_MESSAGE = 1024  # unauthenticated peers don't get to send more
_KEY_ID_SIZE = 8
_TAG_SIZE = 16
_COUNTER = struct.Struct("<Q")
_OVERHEAD = _KEY_ID_SIZE + _COUNTER.size + _TAG_SIZE
_REPLAY_WINDOW = 64


class PairingError(ConnectionError):
    """The peer could not prove that it holds our pairing key."""


@dataclass(frozen=True, slots=True)
class SessionKeys:
    """UDP key material for one authenticated control connection."""

    key_id: bytes
    key: bytes = field(repr=False)


def generate_pairing_key() -> str:
    """A random 160-bit key, grouped so it can be typed on another machine."""
    raw = base64.b32encode(secrets.token_bytes(20)).decode("ascii")
    return "-".join(raw[i:i + 4] for i in range(0, len(raw), 4))


def normalize_pairing_key(text: str) -> str:
    """Canonical form of a typed key: case, spaces and dashes don't matter.

    Raises ValueError if it is too short to resist guessing.
    """
    key = "".join(text.split()).replace("-", "").upper()
    if len(key) < MIN_KEY_LENGTH:
        raise ValueError(f"Pairing key must have at least {MIN_KEY_LENGTH} characters")
    return key


def _mac(key: bytes, label: bytes, *parts: bytes) -> bytes:
    return hmac.digest(key, label + b"\0" + b"".join(parts), "sha256")


def _session_keys(key: bytes, client_nonce: bytes, server_nonce: bytes) -> SessionKeys:
    return SessionKeys(
        key_id=_mac(key, b"udp-id", client_nonce, server_nonce)[:_KEY_ID_SIZE],
        key=_mac(key, b"udp-key", client_nonce, server_nonce),
    )


def _key_bytes(pairing_key: str) -> bytes:
    try:
        return normalize_pairing_key(pairing_key).encode("utf-8")
    except ValueError as e:
        raise PairingError(str(e)) from e


async def authenticate_client(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, pairing_key: str,
) -> SessionKeys:
    """Run the connecting side of the handshake. Raises PairingError."""
    key = _key_bytes(pairing_key)
    client_nonce = secrets.token_bytes(_NONCE_SIZE)
    writer.write(encode_control_message(ControlMessageType.AUTH_CHALLENGE, {"nonce": client_nonce.hex()}))
    message = await _read(reader, ControlMessageType.AUTH_CHALLENGE)
    server_nonce = _hex_field(message, "nonce", _NONCE_SIZE)
    if not hmac.compare_digest(_hex_field(message, "mac", 32), _mac(key, b"server", client_nonce, server_nonce)):
        raise PairingError("pairing key mismatch")
    proof = _mac(key, b"client", client_nonce, server_nonce)
    writer.write(encode_control_message(ControlMessageType.AUTH_RESPONSE, {"mac": proof.hex()}))
    return _session_keys(key, client_nonce, server_nonce)


async def authenticate_server(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, pairing_key: str,
) -> SessionKeys:
    """Run the listening side of the handshake. Raises PairingError."""
    key = _key_bytes(pairing_key)
    message = await _read(reader, ControlMessageType.AUTH_CHALLENGE)
    client_nonce = _hex_field(message, "nonce", _NONCE_SIZE)
    server_nonce = secrets.token_bytes(_NONCE_SIZE)
    writer.write(encode_control_message(ControlMessageType.AUTH_CHALLENGE, {
        "nonce": server_nonce.hex(),
        "mac": _mac(key, b"server", client_nonce, server_nonce).hex(),
    }))
    message = await _read(reader, ControlMessageType.AUTH_RESPONSE)
    if not hmac.compare_digest(_hex_field(message, "mac", 32), _mac(key, b"client", client_nonce, server_nonce)):
        raise PairingError("pairing key mismatch")
    return _session_keys(key, client_nonce, server_nonce)


async def _read(reader: asyncio.StreamReader, expected: ControlMessageType) -> dict[str, object]:
    try:
        data = await asyncio.wait_for(read_length_prefixed(reader, _MAX_HANDSHAKE_MESSAGE), HANDSHAKE_TIMEOUT)
        msg_type, payload = decode_control_message(data)
    except TimeoutError as e:
        raise PairingError("no answer to the pairing handshake (is it running an older version?)") from e
    except asyncio.IncompleteReadError as e:
        raise PairingError("connection closed during pairing (the pairing keys probably differ)") from e
    except ValueError as e:
        raise PairingError(f"invalid pairing handshake: {e}") from e
    if msg_type != expected:
        raise PairingError(f"expected {expected.value} but got {msg_type.value} (is it running an older version?)")
    return payload


def _hex_field(message: dict[str, object], name: str, size: int) -> bytes:
    value = message.get(name)
    try:
        raw = bytes.fromhex(value) if isinstance(value, str) else b""
    except ValueError:
        raw = b""
    if len(raw) != size:
        raise PairingError(f"invalid pairing handshake: bad {name}")
    return raw


class DatagramSigner:
    """Wraps outgoing datagrams for one connection."""

    def __init__(self, keys: SessionKeys) -> None:
        self._keys = keys
        self._counter = 0

    def seal(self, payload: bytes) -> bytes:
        """Add the key id, a fresh counter and the MAC."""
        self._counter += 1
        signed = self._keys.key_id + _COUNTER.pack(self._counter) + payload
        return signed + hmac.digest(self._keys.key, signed, "sha256")[:_TAG_SIZE]


@dataclass(slots=True)
class _ReceiveState:
    key: bytes
    highest: int = 0
    seen: int = 0  # bit n set: counter (highest - n) was received


class DatagramVerifier:
    """Checks incoming datagrams against every currently connected peer."""

    def __init__(self) -> None:
        self._peers: dict[bytes, _ReceiveState] = {}

    def add(self, keys: SessionKeys) -> None:
        """Accept datagrams signed with *keys*."""
        self._peers[keys.key_id] = _ReceiveState(keys.key)

    def remove(self, keys: SessionKeys) -> None:
        """Stop accepting datagrams signed with *keys*."""
        self._peers.pop(keys.key_id, None)

    def open(self, data: bytes) -> bytes:
        """Return the payload. Raises PairingError if forged or replayed."""
        if len(data) < _OVERHEAD:
            raise PairingError("datagram is not authenticated")
        state = self._peers.get(data[:_KEY_ID_SIZE])
        if state is None:
            raise PairingError("datagram is not from a paired connection")
        signed, tag = data[:-_TAG_SIZE], data[-_TAG_SIZE:]
        if not hmac.compare_digest(hmac.digest(state.key, signed, "sha256")[:_TAG_SIZE], tag):
            raise PairingError("datagram has an invalid MAC")

        # Only look at the counter once the MAC has vouched for it
        (counter,) = _COUNTER.unpack_from(data, _KEY_ID_SIZE)
        if counter > state.highest:
            shift = min(counter - state.highest, _REPLAY_WINDOW)
            state.seen = ((state.seen << shift) | 1) & ((1 << _REPLAY_WINDOW) - 1)
            state.highest = counter
        else:
            age = state.highest - counter
            if age >= _REPLAY_WINDOW or state.seen & (1 << age):
                raise PairingError("datagram was replayed")
            state.seen |= 1 << age
        return data[_KEY_ID_SIZE + _COUNTER.size:-_TAG_SIZE]
