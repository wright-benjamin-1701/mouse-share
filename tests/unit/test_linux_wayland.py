"""Tests for the Wayland backends, with mocked evdev devices and uinput."""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("evdev")

from evdev import InputEvent as RawEvent
from evdev import UInputError
from evdev import ecodes as e

from mouse_share.capture import linux_wayland as cap
from mouse_share.capture.base import CaptureBackend
from mouse_share.emulate import linux_wayland as emu
from mouse_share.emulate.base import EmulateBackend
from mouse_share.event.scancode import HID_A, HID_LCTRL, HID_LSHIFT
from mouse_share.event.types import (
    KeyPress,
    KeyRelease,
    MouseButton,
    MouseButtonCode,
    MouseMove,
    MouseScroll,
)
from mouse_share.screen import MonitorInfo

if TYPE_CHECKING:
    from collections.abc import Iterator

KEYBOARD = {e.EV_KEY: [e.KEY_A, e.KEY_ENTER, e.KEY_LEFTSHIFT]}
MOUSE = {e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT], e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL]}
TOUCHPAD = {e.EV_KEY: [e.BTN_LEFT, e.BTN_TOUCH], e.EV_ABS: [e.ABS_X, e.ABS_Y]}


def _device(name: str, capabilities: dict[int, list[int]]) -> MagicMock:
    device = MagicMock()
    device.name = name
    device.capabilities.return_value = capabilities
    device.active_keys.return_value = []
    return device


class FakeInputs:
    def __init__(self) -> None:
        self.devices = {
            "/dev/input/event0": _device("Keyboard", KEYBOARD),
            "/dev/input/event1": _device("Mouse", MOUSE),
            "/dev/input/event2": _device("Touchpad", TOUCHPAD),
            "/dev/input/event3": _device("mouse-share virtual input", {**KEYBOARD, **MOUSE}),
        }

    @property
    def keyboard(self) -> MagicMock:
        return self.devices["/dev/input/event0"]

    @property
    def mouse(self) -> MagicMock:
        return self.devices["/dev/input/event1"]


@pytest.fixture
def inputs() -> Iterator[FakeInputs]:
    fake = FakeInputs()
    with (
        patch.object(cap.evdev, "list_devices", lambda: list(fake.devices)),
        patch.object(cap.evdev, "InputDevice", lambda path: fake.devices[path]),
    ):
        yield fake


@pytest.fixture
def capture(inputs: FakeInputs) -> Any:
    item = cap.WaylandCapture()
    item.received = []  # type: ignore[attr-defined]
    item._on_event = item.received.append  # type: ignore[attr-defined]
    return item


def _feed(capture: Any, path: str, *events: tuple[int, int, int]) -> None:
    for event in events:
        capture._handle(capture._devices[path], RawEvent(0, 0, *event))


KB = "/dev/input/event0"
MS = "/dev/input/event1"
SYN = (e.EV_SYN, e.SYN_REPORT, 0)


class TestCapture:
    def test_implements_protocol(self, capture: Any) -> None:
        assert isinstance(capture, CaptureBackend)

    def test_only_physical_keyboards_and_mice_are_used(self, capture: Any) -> None:
        assert {p for p, d in capture._devices.items() if d is not None} == {KB, MS}

    def test_no_access_is_explained(self) -> None:
        with (
            patch.object(cap.evdev, "list_devices", lambda: []),
            pytest.raises(RuntimeError, match="runbook"),
        ):
            cap.WaylandCapture()

    def test_both_axes_become_one_move(self, capture: Any) -> None:
        _feed(capture, MS, (e.EV_REL, e.REL_X, 3), (e.EV_REL, e.REL_Y, -2), SYN, SYN)
        assert capture.received == [MouseMove(3, -2)]

    def test_buttons_wheel_and_keys(self, capture: Any) -> None:
        _feed(
            capture, MS,
            (e.EV_KEY, e.BTN_SIDE, 1), (e.EV_REL, e.REL_WHEEL, -1), (e.EV_REL, e.REL_HWHEEL, 2),
        )
        _feed(capture, KB, (e.EV_KEY, e.KEY_A, 1), (e.EV_KEY, e.KEY_A, 2), (e.EV_KEY, e.KEY_A, 0))
        assert capture.received == [
            MouseButton(MouseButtonCode.BACK, True), MouseScroll(0, -120), MouseScroll(240, 0),
            KeyPress(HID_A), KeyPress(HID_A), KeyRelease(HID_A),
        ]

    def test_suppressing_grabs_and_releases_devices(self, capture: Any, inputs: FakeInputs) -> None:
        capture.set_suppressing(True)
        inputs.keyboard.grab.assert_called_once()
        inputs.mouse.grab.assert_called_once()
        capture.set_suppressing(False)
        inputs.keyboard.ungrab.assert_called_once()
        inputs.mouse.ungrab.assert_called_once()

    def test_grab_waits_until_held_keys_are_released(self, capture: Any, inputs: FakeInputs) -> None:
        inputs.keyboard.active_keys.return_value = [e.KEY_LEFTSHIFT]
        capture.set_suppressing(True)
        inputs.keyboard.grab.assert_not_called()
        inputs.mouse.grab.assert_called_once()
        inputs.keyboard.active_keys.return_value = []
        _feed(capture, KB, (e.EV_KEY, e.KEY_LEFTSHIFT, 0))
        inputs.keyboard.grab.assert_called_once()
        assert capture.received == [KeyRelease(HID_LSHIFT)]

    def test_plugged_in_device_is_picked_up_and_grabbed(self, capture: Any, inputs: FakeInputs) -> None:
        capture.set_suppressing(True)
        new = inputs.devices["/dev/input/event9"] = _device("New mouse", MOUSE)
        capture._scan()
        new.grab.assert_called_once()

    def test_unplugged_device_is_forgotten(self, capture: Any, inputs: FakeInputs) -> None:
        mouse = inputs.devices.pop(MS)
        capture._scan()
        assert MS not in capture._devices
        mouse.close.assert_called_once()

    def test_ignoring_still_allows_the_escape_hotkey(self, capture: Any) -> None:
        fired: list[bool] = []
        capture.set_escape_callback(lambda: fired.append(True))
        capture.set_ignoring(True)
        _feed(
            capture, KB,
            (e.EV_KEY, e.KEY_LEFTCTRL, 1), (e.EV_KEY, e.KEY_LEFTALT, 1), (e.EV_KEY, e.KEY_ESC, 1),
        )
        assert fired == [True]
        assert capture.received == []

    def test_read_loop_delivers_events_and_survives_unplugging(self, inputs: FakeInputs) -> None:
        """Run the real thread, with pipes standing in for device files."""
        pipes = {path: os.pipe() for path in (KB, MS)}
        for path, (read_end, _) in pipes.items():
            inputs.devices[path].fd = read_end
        received: list[object] = []

        def read_key() -> list[RawEvent]:
            os.read(pipes[KB][0], 1)
            return [RawEvent(0, 0, e.EV_KEY, e.KEY_LEFTCTRL, 1)]

        inputs.keyboard.read.side_effect = read_key
        inputs.mouse.read.side_effect = OSError(19, "No such device")
        item = cap.WaylandCapture()
        item.start(received.append)
        try:
            os.write(pipes[MS][1], b"x")
            os.write(pipes[KB][1], b"x")
            deadline = time.monotonic() + 3
            while (not received or MS in item._devices) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert received == [KeyPress(HID_LCTRL)]
            assert MS not in item._devices
        finally:
            item.stop()
            for ends in pipes.values():
                for end in ends:
                    os.close(end)


MONITORS = [MonitorInfo("L", -1920, 0, 1920, 1080, False), MonitorInfo("R", 0, 0, 2560, 1440, True)]


@pytest.fixture
def uinput() -> Iterator[MagicMock]:
    with (
        patch.object(emu.os, "access", return_value=True),
        patch.object(emu, "detect_monitors", return_value=MONITORS),
        patch.object(emu, "UInput", side_effect=lambda *_, **__: MagicMock()) as mock,
    ):
        yield mock


@pytest.fixture
def emulate(uinput: MagicMock) -> Any:
    item = emu.WaylandEmulate()
    item.start()
    return item


def _absolute(emulate: Any) -> list[tuple[int, int]]:
    values = [call.args[2] for call in emulate._pointer.write.call_args_list]
    return list(zip(values[::2], values[1::2], strict=True))


class TestEmulate:
    def test_implements_protocol(self, emulate: Any) -> None:
        assert isinstance(emulate, EmulateBackend)

    def test_pointer_spans_all_monitors(self, emulate: Any, uinput: MagicMock) -> None:
        axes = dict(uinput.call_args_list[1].args[0][e.EV_ABS])
        assert (axes[e.ABS_X].max, axes[e.ABS_Y].max) == (4479, 1439)

    def test_our_devices_are_skipped_by_capture(self, emulate: Any, uinput: MagicMock) -> None:
        for call in uinput.call_args_list:
            assert not cap._is_wanted(_device(call.kwargs["name"], {**KEYBOARD, **MOUSE}))

    def test_moves_are_absolute_and_clamped(self, emulate: Any) -> None:
        emulate.warp(100, 100)
        emulate.inject(MouseMove(-150, 0))  # onto the left monitor
        assert emulate.cursor_position() == (-50, 100)
        assert _absolute(emulate)[-1] == (1870, 100)
        emulate.inject(MouseMove(-5000, 0))
        assert emulate.cursor_position() == (-1920, 100)

    def test_repeated_warp_is_not_dropped_by_the_kernel(self, emulate: Any) -> None:
        emulate.warp(100, 100)
        emulate.warp(100, 100)
        sent = _absolute(emulate)
        assert sent[-1] == (2020, 100)
        assert sent[-2] != sent[-1]

    def test_old_position_is_not_trusted(self, emulate: Any) -> None:
        emulate.warp(100, 100)
        emulate._position_time -= 10
        assert emulate.cursor_position() is None

    def test_keys_buttons_and_scroll(self, emulate: Any) -> None:
        emulate.inject(KeyPress(HID_A))
        emulate.inject(MouseButton(MouseButtonCode.FORWARD, False))
        emulate.inject(MouseScroll(-120, 60))
        emulate.inject(MouseScroll(0, 60))
        emulate.inject(KeyPress(0xFFFF))
        assert [call.args for call in emulate._input.write.call_args_list] == [
            (e.EV_KEY, e.KEY_A, 1), (e.EV_KEY, e.BTN_EXTRA, 0),
            (e.EV_REL, e.REL_HWHEEL, -1), (e.EV_REL, e.REL_WHEEL, 1),
        ]

    def test_unknown_monitors_fall_back_to_relative_moves(self, uinput: MagicMock) -> None:
        with patch.object(emu, "detect_monitors", return_value=[]):
            item: Any = emu.WaylandEmulate()
            item.start()
        item.inject(MouseMove(3, 4))
        item.warp(1, 1)
        assert [call.args for call in item._input.write.call_args_list] == [
            (e.EV_REL, e.REL_X, 3), (e.EV_REL, e.REL_Y, 4),
        ]
        assert item.cursor_position() is None

    def test_no_access_is_explained(self) -> None:
        with patch.object(emu.os, "access", return_value=False), pytest.raises(RuntimeError, match="runbook"):
            emu.WaylandEmulate()

    def test_failure_to_create_a_device_is_explained(self, uinput: MagicMock) -> None:
        uinput.side_effect = UInputError("nope")
        with pytest.raises(RuntimeError, match="runbook"):
            emu.WaylandEmulate().start()
