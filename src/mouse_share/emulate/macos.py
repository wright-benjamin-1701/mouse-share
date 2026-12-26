"""macOS input emulation by posting Quartz events.

macOS takes posted events literally: click counts, drags and modifier flags
that hardware input would get from the system have to be filled in here.
"""

from __future__ import annotations

import math
import time
from typing import TYPE_CHECKING, Any

import Quartz

from mouse_share.capture.macos import INJECTED_MARKER, os_cursor_position
from mouse_share.event.scancode import (
    HID_LALT,
    HID_LCTRL,
    HID_LMETA,
    HID_LSHIFT,
    HID_RALT,
    HID_RCTRL,
    HID_RMETA,
    HID_RSHIFT,
    hid_to_macos,
)
from mouse_share.event.types import (
    KeyPress,
    KeyRelease,
    MouseButton,
    MouseButtonCode,
    MouseMove,
    MouseScroll,
)
from mouse_share.screen import MonitorInfo, clamp_move, detect_monitors

if TYPE_CHECKING:
    from mouse_share.event.types import InputEvent

_NOTCH = 120

# How long our own idea of the cursor position is trusted. Posted events are
# applied asynchronously, so asking the OS mid-stream would lose movement.
_POSITION_TTL = 0.5

# A second click counts as a double click within this time and distance
_CLICK_INTERVAL = 0.5
_CLICK_DISTANCE = 4

_MODIFIER_FLAGS: dict[int, int] = {
    HID_LCTRL: Quartz.kCGEventFlagMaskControl,
    HID_RCTRL: Quartz.kCGEventFlagMaskControl,
    HID_LSHIFT: Quartz.kCGEventFlagMaskShift,
    HID_RSHIFT: Quartz.kCGEventFlagMaskShift,
    HID_LALT: Quartz.kCGEventFlagMaskAlternate,
    HID_RALT: Quartz.kCGEventFlagMaskAlternate,
    HID_LMETA: Quartz.kCGEventFlagMaskCommand,
    HID_RMETA: Quartz.kCGEventFlagMaskCommand,
}
_ALL_MODIFIERS: int = (
    Quartz.kCGEventFlagMaskControl
    | Quartz.kCGEventFlagMaskShift
    | Quartz.kCGEventFlagMaskAlternate
    | Quartz.kCGEventFlagMaskCommand
)

# Button -> (Quartz button number, down, up, dragged)
_BUTTONS: dict[MouseButtonCode, tuple[int, int, int, int]] = {
    MouseButtonCode.LEFT: (
        0, Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp, Quartz.kCGEventLeftMouseDragged,
    ),
    MouseButtonCode.RIGHT: (
        1, Quartz.kCGEventRightMouseDown, Quartz.kCGEventRightMouseUp, Quartz.kCGEventRightMouseDragged,
    ),
    MouseButtonCode.MIDDLE: (
        2, Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGEventOtherMouseDragged,
    ),
    MouseButtonCode.BACK: (
        3, Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGEventOtherMouseDragged,
    ),
    MouseButtonCode.FORWARD: (
        4, Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp, Quartz.kCGEventOtherMouseDragged,
    ),
}


class MacOSEmulate:
    """Inject input events on macOS."""

    def __init__(self) -> None:
        self._source: Any = None
        self._monitors: list[MonitorInfo] = []
        self._position: tuple[int, int] | None = None
        self._position_time = 0.0
        self._modifiers: set[int] = set()
        self._buttons: list[MouseButtonCode] = []
        self._last_click: tuple[MouseButtonCode, float, tuple[int, int]] | None = None
        self._click_count = 1
        self._scroll_x = 0
        self._scroll_y = 0

    def start(self) -> None:
        self._source = Quartz.CGEventSourceCreate(Quartz.kCGEventSourceStateHIDSystemState)
        self._monitors = detect_monitors()

    def stop(self) -> None:
        self._source = None

    def inject(self, event: InputEvent) -> None:
        if self._source is None:
            return
        if isinstance(event, MouseMove):
            self._move(event.dx, event.dy)
        elif isinstance(event, MouseButton):
            self._button(event.button, event.pressed)
        elif isinstance(event, MouseScroll):
            self._scroll(event.dx, event.dy)
        elif isinstance(event, KeyPress | KeyRelease):
            self._key(event.scancode, isinstance(event, KeyPress))

    def warp(self, x: int, y: int) -> None:
        Quartz.CGWarpMouseCursorPosition((x, y))
        # Without this macOS ignores the mouse for a moment after a warp
        Quartz.CGAssociateMouseAndMouseCursorPosition(True)
        self._set_position((x, y))

    def cursor_position(self) -> tuple[int, int] | None:
        if self._position is not None and time.monotonic() - self._position_time < _POSITION_TTL:
            return self._position
        return os_cursor_position()

    def _set_position(self, position: tuple[int, int]) -> None:
        self._position = position
        self._position_time = time.monotonic()

    def _post(self, event: Any) -> None:
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGEventSourceUserData, INJECTED_MARKER)
        flags = Quartz.CGEventGetFlags(event) & ~_ALL_MODIFIERS
        for hid in self._modifiers:
            flags |= _MODIFIER_FLAGS[hid]
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    def _move(self, dx: int, dy: int) -> None:
        position = clamp_move(self._monitors, self.cursor_position() or (0, 0), dx, dy)
        if self._buttons:
            number, _, _, event_type = _BUTTONS[self._buttons[-1]]
        else:
            number, event_type = 0, Quartz.kCGEventMouseMoved
        event = Quartz.CGEventCreateMouseEvent(self._source, event_type, position, number)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventDeltaX, dx)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventDeltaY, dy)
        self._post(event)
        self._set_position(position)

    def _button(self, button: MouseButtonCode, pressed: bool) -> None:
        number, down, up, _ = _BUTTONS[button]
        position = self.cursor_position() or (0, 0)
        if button in self._buttons:
            self._buttons.remove(button)
        if pressed:
            self._buttons.append(button)
            self._count_click(button, position)
        event = Quartz.CGEventCreateMouseEvent(self._source, down if pressed else up, position, number)
        Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, self._click_count)
        self._post(event)

    def _count_click(self, button: MouseButtonCode, position: tuple[int, int]) -> None:
        now = time.monotonic()
        repeated = False
        if self._last_click is not None:
            last_button, last_time, last_position = self._last_click
            repeated = (
                button == last_button
                and now - last_time <= _CLICK_INTERVAL
                and math.dist(position, last_position) <= _CLICK_DISTANCE
            )
        self._click_count = self._click_count + 1 if repeated else 1
        self._last_click = (button, now, position)

    def _scroll(self, dx: int, dy: int) -> None:
        # High-resolution wheels send fractions of a notch
        self._scroll_x += dx
        self._scroll_y += dy
        lines_x, lines_y = int(self._scroll_x / _NOTCH), int(self._scroll_y / _NOTCH)
        self._scroll_x -= lines_x * _NOTCH
        self._scroll_y -= lines_y * _NOTCH
        if lines_x or lines_y:
            # The horizontal axis is positive to the left
            self._post(Quartz.CGEventCreateScrollWheelEvent(
                self._source, Quartz.kCGScrollEventUnitLine, 2, lines_y, -lines_x,
            ))

    def _key(self, hid: int, pressed: bool) -> None:
        keycode = hid_to_macos(hid)
        if keycode is None:
            return
        if hid in _MODIFIER_FLAGS:
            if pressed:
                self._modifiers.add(hid)
            else:
                self._modifiers.discard(hid)
        self._post(Quartz.CGEventCreateKeyboardEvent(self._source, keycode, pressed))
