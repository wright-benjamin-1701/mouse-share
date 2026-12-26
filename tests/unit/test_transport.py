"""Tests for UDP event batching order."""

from unittest.mock import MagicMock

from mouse_share.event.codec import decode_batch, encode_batch
from mouse_share.event.types import MouseButton, MouseButtonCode, MouseMove
from mouse_share.net.auth import DatagramSigner, DatagramVerifier, SessionKeys
from mouse_share.net.transport import UDPTransport

PRESS = MouseButton(MouseButtonCode.LEFT, pressed=True)
RELEASE = MouseButton(MouseButtonCode.LEFT, pressed=False)
KEYS = SessionKeys(key_id=b"k" * 8, key=b"s" * 32)


def _sent(events):
    transport = UDPTransport(on_events=lambda _: None)
    sock = MagicMock()
    transport.connection_made(sock)
    transport.set_target("127.0.0.1", 9, signer=DatagramSigner(KEYS))
    for event in events:
        transport.queue_event(event)
    transport.flush_now()
    verifier = DatagramVerifier()
    verifier.add(KEYS)
    out = []
    for call in sock.sendto.call_args_list:
        out += decode_batch(verifier.open(call.args[0]))[2]
    return out


def test_press_drag_release_keeps_order() -> None:
    sent = _sent([
        PRESS, MouseMove(3, 0), MouseMove(4, 1), RELEASE,
    ])
    assert sent == [PRESS, MouseMove(7, 1), RELEASE]


def test_move_then_click_keeps_move_first() -> None:
    sent = _sent([MouseMove(2, 2), PRESS, RELEASE, MouseMove(1, 0)])
    assert sent == [MouseMove(2, 2), PRESS, RELEASE, MouseMove(1, 0)]


def test_consecutive_moves_coalesce() -> None:
    assert _sent([MouseMove(1, 1), MouseMove(2, -1)]) == [MouseMove(3, 0)]


def test_nothing_is_sent_without_a_signer() -> None:
    transport = UDPTransport(on_events=lambda _: None)
    sock = MagicMock()
    transport.connection_made(sock)
    transport.queue_event(PRESS)
    transport.flush_now()
    sock.sendto.assert_not_called()


def test_unauthenticated_input_is_dropped_and_logged_once(caplog) -> None:
    received = []
    transport = UDPTransport(on_events=received.append)
    raw = encode_batch([PRESS])
    for _ in range(5):
        transport.datagram_received(raw, ("10.0.0.9", 1234))
    assert received == []
    assert caplog.text.count("Rejected input from 10.0.0.9") == 1


def test_authenticated_input_is_delivered_once() -> None:
    received = []
    verifier = DatagramVerifier()
    verifier.add(KEYS)
    transport = UDPTransport(on_events=received.append, verifier=verifier)
    sealed = DatagramSigner(KEYS).seal(encode_batch([PRESS], session=3))
    transport.datagram_received(sealed, ("10.0.0.2", 1234))
    transport.datagram_received(sealed, ("10.0.0.2", 1234))
    assert received == [[PRESS]]
    assert transport.received_session == 3
