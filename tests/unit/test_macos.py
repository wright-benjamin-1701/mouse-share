"""Tests for the macOS backends, against a fake Quartz module."""

from __future__ import annotations

import importlib
import sys
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from mouse_share import screen
from mouse_share.capture.base import CaptureBackend
from mouse_share.emulate.base import EmulateBackend
from mouse_share.event.scancode import (
    HID_A,
    HID_CAPSLOCK,
    HID_ESCAPE,
    HID_KP_ENTER,
    HID_LALT,
    HID_LCTRL,
    HID_LMETA,
    HID_RSHIFT,
    hid_to_macos,
)
from mouse_share.event.types import (
    InputEvent,
    KeyPress,
    KeyRelease,
    MouseButton,
    MouseButtonCode,
    MouseMove,
    MouseScroll,
)
from tests.unit.fake_quartz import FakeEvent, make_quartz

if TYPE_CHECKING:
    from collections.abc import Iterator

_MODULES = ("mouse_share.capture.macos", "mouse_share.emulate.macos")


@pytest.fixture
def quartz() -> Iterator[Any]:
    fake = make_quartz()
    with patch.dict(sys.modules, {"Quartz": fake}):
        for name in _MODULES:
            sys.modules.pop(name, None)
        yield fake
        for name in _MODULES:
            sys.modules.pop(name, None)


@pytest.fixture
def capture(quartz: Any) -> Any:
    item = importlib.import_module("mouse_share.capture.macos").MacOSCapture()
    item.received = []
    item.start(item.received.append)
    return item


@pytest.fixture
def emulate(quartz: Any) -> Any:
    item = importlib.import_module("mouse_share.emulate.macos").MacOSEmulate()
    with patch.object(screen.sys, "platform", "darwin"):
        item.start()
    return item


def _tap(capture: Any, event_type: int, fields: dict[int, float] | None = None, flags: int = 0) -> Any:
    event = FakeEvent(event_type, flags=flags)
    event.fields.update(fields or {})
    return capture._tap_callback(None, event_type, event, None)


def _key(capture: Any, hid: int, down: bool) -> Any:
    return _tap(capture, 10 if down else 11, {9: hid_to_macos(hid)})


class TestCapture:
    def test_implements_protocol(self, capture: Any) -> None:
        assert isinstance(capture, CaptureBackend)

    def test_move_and_drag_report_deltas(self, capture: Any) -> None:
        for event_type in (5, 6, 7, 27):
            _tap(capture, event_type, {4: 3, 5: -2})
        assert capture.received == [MouseMove(3, -2)] * 4

    @pytest.mark.parametrize(("event_type", "number", "expected"), [
        (1, 0, MouseButton(MouseButtonCode.LEFT, True)),
        (4, 1, MouseButton(MouseButtonCode.RIGHT, False)),
        (25, 2, MouseButton(MouseButtonCode.MIDDLE, True)),
        (26, 3, MouseButton(MouseButtonCode.BACK, False)),
        (25, 4, MouseButton(MouseButtonCode.FORWARD, True)),
    ])
    def test_buttons(self, capture: Any, event_type: int, number: int, expected: InputEvent) -> None:
        _tap(capture, event_type, {3: number})
        assert capture.received == [expected]

    def test_scroll_fractions_add_up_to_notches(self, capture: Any) -> None:
        for _ in range(4):
            _tap(capture, 22, {93: 0.5, 94: 0.25})
        assert capture.received == [MouseScroll(0, 120), MouseScroll(-120, 120)]

    def test_modifiers_come_from_device_flags(self, capture: Any) -> None:
        shift = {9: hid_to_macos(HID_RSHIFT)}
        _tap(capture, 12, shift, flags=0x20004)
        _tap(capture, 12, shift, flags=0x20002)  # left shift is still down
        assert capture.received == [KeyPress(HID_RSHIFT), KeyRelease(HID_RSHIFT)]

    def test_caps_lock_toggle_is_a_full_key_stroke(self, capture: Any) -> None:
        _tap(capture, 12, {9: hid_to_macos(HID_CAPSLOCK)}, flags=0x10000)
        assert capture.received == [KeyPress(HID_CAPSLOCK), KeyRelease(HID_CAPSLOCK)]

    def test_suppressing_swallows_events_and_freezes_cursor(self, capture: Any, quartz: Any) -> None:
        assert _key(capture, HID_A, True) is not None
        capture.set_suppressing(True)
        assert not quartz.associated
        assert _key(capture, HID_A, False) is None
        capture.set_suppressing(False)
        assert quartz.associated
        assert capture.received == [KeyPress(HID_A), KeyRelease(HID_A)]

    def test_injected_events_pass_through_uncaptured(self, capture: Any) -> None:
        capture.set_suppressing(True)
        marker = sys.modules["mouse_share.capture.macos"].INJECTED_MARKER
        assert _tap(capture, 5, {4: 3, 42: marker}) is not None
        assert capture.received == []

    def test_escape_hotkey_fires_even_while_ignoring(self, capture: Any) -> None:
        fired: list[bool] = []
        capture.set_escape_callback(lambda: fired.append(True))
        capture.set_ignoring(True)
        _tap(capture, 12, {9: hid_to_macos(HID_LCTRL)}, flags=0x1)
        _tap(capture, 12, {9: hid_to_macos(HID_LALT)}, flags=0x21)
        _key(capture, HID_ESCAPE, True)
        assert fired == [True]
        assert capture.received == []

    def test_disabled_tap_is_enabled_again(self, capture: Any, quartz: Any) -> None:
        quartz.tap_enabled.clear()
        _tap(capture, 0xFFFFFFFE)
        assert quartz.tap_enabled == [True]

    def test_failing_consumer_does_not_break_the_tap(self, capture: Any) -> None:
        def fail(_: InputEvent) -> None:
            raise ValueError("boom")

        capture._on_event = fail
        assert _key(capture, HID_A, True) is not None

    def test_missing_permission_is_explained(self, quartz: Any) -> None:
        quartz.tap = None
        item = importlib.import_module("mouse_share.capture.macos").MacOSCapture()
        with pytest.raises(RuntimeError, match="Accessibility"):
            item.start(lambda _: None)

    def test_stop_gives_the_cursor_back(self, capture: Any, quartz: Any) -> None:
        capture.set_suppressing(True)
        capture.stop()
        assert quartz.associated


class TestEmulate:
    def test_implements_protocol(self, emulate: Any) -> None:
        assert isinstance(emulate, EmulateBackend)

    def test_moves_accumulate_without_asking_the_os(self, emulate: Any, quartz: Any) -> None:
        emulate.warp(10, 20)
        quartz.cursor = (0, 0)  # the OS lags behind posted events
        emulate.inject(MouseMove(5, 5))
        emulate.inject(MouseMove(5, 5))
        assert emulate.cursor_position() == (20, 30)
        assert [ev.extra["position"] for ev in quartz.posted] == [(15, 25), (20, 30)]

    def test_moves_cross_monitors_but_stop_at_outer_edges(self, emulate: Any) -> None:
        emulate.warp(1430, 500)
        emulate.inject(MouseMove(20, 0))
        assert emulate.cursor_position() == (1450, 500)
        emulate.inject(MouseMove(9999, 0))
        assert emulate.cursor_position() == (3359, 500)

    def test_idle_position_comes_from_the_os(self, emulate: Any, quartz: Any) -> None:
        emulate.warp(10, 20)
        quartz.cursor = (300, 400)
        emulate._position_time -= 10
        assert emulate.cursor_position() == (300, 400)

    def test_everything_posted_is_marked_as_ours(self, emulate: Any, quartz: Any) -> None:
        for event in (
            MouseMove(1, 1), MouseButton(MouseButtonCode.LEFT, True), MouseScroll(0, 120), KeyPress(HID_A),
        ):
            emulate.inject(event)
        marker = sys.modules["mouse_share.capture.macos"].INJECTED_MARKER
        assert [ev.fields[42] for ev in quartz.posted] == [marker] * 4

    def test_moving_with_a_button_down_drags(self, emulate: Any, quartz: Any) -> None:
        emulate.inject(MouseButton(MouseButtonCode.LEFT, True))
        emulate.inject(MouseMove(5, 0))
        emulate.inject(MouseButton(MouseButtonCode.LEFT, False))
        emulate.inject(MouseMove(5, 0))
        assert [ev.type for ev in quartz.posted] == [1, 6, 2, 5]

    def test_quick_second_click_is_a_double_click(self, emulate: Any, quartz: Any) -> None:
        emulate.warp(50, 50)
        for _ in range(2):
            emulate.inject(MouseButton(MouseButtonCode.LEFT, True))
            emulate.inject(MouseButton(MouseButtonCode.LEFT, False))
        assert [ev.fields[1] for ev in quartz.posted] == [1, 1, 2, 2]
        emulate.warp(500, 500)
        emulate.inject(MouseButton(MouseButtonCode.LEFT, True))
        assert quartz.posted[-1].fields[1] == 1

    def test_held_modifiers_apply_to_keys_and_clicks(self, emulate: Any, quartz: Any) -> None:
        command = quartz.kCGEventFlagMaskCommand
        emulate.inject(KeyPress(HID_LMETA))
        emulate.inject(KeyPress(HID_A))
        emulate.inject(MouseButton(MouseButtonCode.LEFT, True))
        emulate.inject(KeyRelease(HID_LMETA))
        emulate.inject(KeyPress(HID_A))
        assert [bool(ev.flags & command) for ev in quartz.posted] == [True, True, True, False, False]

    def test_scroll_direction_and_fractions(self, emulate: Any, quartz: Any) -> None:
        emulate.inject(MouseScroll(120, -240))
        emulate.inject(MouseScroll(0, 60))
        emulate.inject(MouseScroll(0, 60))
        assert [(ev.extra["x"], ev.extra["y"]) for ev in quartz.posted] == [(-1, -2), (0, 1)]

    def test_unknown_key_is_ignored(self, emulate: Any, quartz: Any) -> None:
        emulate.inject(KeyPress(0xFFFF))
        assert quartz.posted == []


def test_monitor_detection(quartz: Any) -> None:
    with patch.object(screen.sys, "platform", "darwin"):
        monitors = screen.detect_monitors()
    assert [(m.x, m.width, m.is_primary) for m in monitors] == [(0, 1440, True), (1440, 1920, False)]


def test_keypad_enter_is_not_typed_as_keypad_equals() -> None:
    assert hid_to_macos(HID_KP_ENTER) == 0x4C
