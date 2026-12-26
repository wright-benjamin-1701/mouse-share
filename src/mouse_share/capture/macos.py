"""macOS input capture using a Quartz event tap.

The tap runs on a dedicated thread's run loop. While suppressing, events are
swallowed and the cursor is detached from the mouse, so it stays put but
deltas keep arriving. Needs the Accessibility permission.
"""

from __future__ import annotations

import logging
import math
import threading
from typing import TYPE_CHECKING, Any

import Quartz

from mouse_share.event.scancode import HID_CAPSLOCK, macos_to_hid
from mouse_share.event.types import (
    KeyPress,
    KeyRelease,
    MouseButton,
    MouseButtonCode,
    MouseMove,
    MouseScroll,
)
from mouse_share.hotkey import HotkeyDetector

if TYPE_CHECKING:
    from collections.abc import Callable

    from mouse_share.event.types import InputEvent

log = logging.getLogger(__name__)

# Stamped on events we post, so the tap can tell them from physical input
INJECTED_MARKER = 0x4D534852  # "MSHR"

# One wheel notch, in the units MouseScroll uses
_NOTCH = 120

# Which bit of the event flags tells whether each modifier key is down
# (NX_DEVICE*KEYMASK in IOKit/hidsystem/IOLLEvent.h), by virtual keycode
_MODIFIER_MASKS: dict[int, int] = {
    0x3B: 0x0001,  # left control
    0x38: 0x0002,  # left shift
    0x3C: 0x0004,  # right shift
    0x37: 0x0008,  # left command
    0x36: 0x0010,  # right command
    0x3A: 0x0020,  # left option
    0x3D: 0x0040,  # right option
    0x3E: 0x2000,  # right control
}

_BUTTON_EVENTS: dict[int, tuple[MouseButtonCode, bool]] = {
    Quartz.kCGEventLeftMouseDown: (MouseButtonCode.LEFT, True),
    Quartz.kCGEventLeftMouseUp: (MouseButtonCode.LEFT, False),
    Quartz.kCGEventRightMouseDown: (MouseButtonCode.RIGHT, True),
    Quartz.kCGEventRightMouseUp: (MouseButtonCode.RIGHT, False),
}

_OTHER_BUTTONS: dict[int, MouseButtonCode] = {
    2: MouseButtonCode.MIDDLE,
    3: MouseButtonCode.BACK,
    4: MouseButtonCode.FORWARD,
}

_MOVE_EVENTS: tuple[int, ...] = (
    Quartz.kCGEventMouseMoved,
    Quartz.kCGEventLeftMouseDragged,
    Quartz.kCGEventRightMouseDragged,
    Quartz.kCGEventOtherMouseDragged,
)

_TAPPED_EVENTS: tuple[int, ...] = (
    *_MOVE_EVENTS,
    *_BUTTON_EVENTS,
    Quartz.kCGEventOtherMouseDown,
    Quartz.kCGEventOtherMouseUp,
    Quartz.kCGEventScrollWheel,
    Quartz.kCGEventKeyDown,
    Quartz.kCGEventKeyUp,
    Quartz.kCGEventFlagsChanged,
)


class MacOSCapture:
    """Low-level mouse and keyboard capture on macOS."""

    def __init__(self) -> None:
        self._on_event: Callable[[InputEvent], None] | None = None
        self._suppressing = False
        self._ignoring = False
        self._tap: Any = None
        self._run_loop: Any = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._hotkey = HotkeyDetector()
        self._escape_cb: Callable[[], None] | None = None
        # Trackpads scroll by fractions of a notch; whole notches are sent
        self._scroll_x = 0.0
        self._scroll_y = 0.0

    def start(self, on_event: Callable[[InputEvent], None]) -> None:
        self._on_event = on_event
        mask = 0
        for event_type in _TAPPED_EVENTS:
            mask |= Quartz.CGEventMaskBit(event_type)
        self._tap = Quartz.CGEventTapCreate(
            Quartz.kCGSessionEventTap,
            Quartz.kCGHeadInsertEventTap,
            Quartz.kCGEventTapOptionDefault,
            mask,
            self._tap_callback,
            None,
        )
        if self._tap is None:
            raise RuntimeError(
                "macOS refused input capture. Enable mouse-share (or your terminal) in System Settings > "
                "Privacy & Security > Accessibility, then start it again."
            )
        self._ready.clear()
        self._thread = threading.Thread(target=self._run_tap, name="mouse-share-capture", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=2.0)

    def stop(self) -> None:
        self.set_suppressing(False)
        if self._tap is not None:
            Quartz.CGEventTapEnable(self._tap, False)
        if self._run_loop is not None:
            Quartz.CFRunLoopStop(self._run_loop)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._run_loop = None
        self._tap = None

    def set_suppressing(self, suppressing: bool) -> None:
        if suppressing == self._suppressing:
            return
        self._suppressing = suppressing
        self._scroll_x = self._scroll_y = 0.0
        Quartz.CGAssociateMouseAndMouseCursorPosition(not suppressing)

    def set_ignoring(self, ignoring: bool) -> None:
        """Drop captured input while this machine is being driven remotely."""
        self._ignoring = ignoring

    def set_escape_callback(self, callback: Callable[[], None]) -> None:
        self._escape_cb = callback

    def cursor_position(self) -> tuple[int, int] | None:
        return os_cursor_position()

    def _run_tap(self) -> None:
        source = Quartz.CFMachPortCreateRunLoopSource(None, self._tap, 0)
        self._run_loop = Quartz.CFRunLoopGetCurrent()
        Quartz.CFRunLoopAddSource(self._run_loop, source, Quartz.kCFRunLoopCommonModes)
        Quartz.CGEventTapEnable(self._tap, True)
        self._ready.set()
        Quartz.CFRunLoopRun()

    def _tap_callback(self, _proxy: Any, event_type: int, event: Any, _refcon: Any) -> Any:
        """Return the event to let it through, or None to swallow it."""
        if event_type in (Quartz.kCGEventTapDisabledByTimeout, Quartz.kCGEventTapDisabledByUserInput):
            # macOS switches off a tap that responds slowly, e.g. under heavy load
            log.warning("macOS disabled input capture; enabling it again")
            if self._tap is not None:
                Quartz.CGEventTapEnable(self._tap, True)
            return event
        if Quartz.CGEventGetIntegerValueField(event, Quartz.kCGEventSourceUserData) == INJECTED_MARKER:
            return event

        try:
            for captured in self._parse(event_type, event):
                self._deliver(captured)
        except Exception:
            log.exception("Could not handle a captured event")  # must not escape into Quartz
        return None if self._suppressing else event

    def _deliver(self, event: InputEvent) -> None:
        if (
            isinstance(event, KeyPress | KeyRelease)
            and self._hotkey.key_event(event.scancode, isinstance(event, KeyPress))
            and self._escape_cb is not None
        ):
            self._escape_cb()
            return
        if not self._ignoring and self._on_event is not None:
            self._on_event(event)

    def _parse(self, event_type: int, event: Any) -> list[InputEvent]:
        def field(name: int) -> int:
            return int(Quartz.CGEventGetIntegerValueField(event, name))

        if event_type in _MOVE_EVENTS:
            dx, dy = field(Quartz.kCGMouseEventDeltaX), field(Quartz.kCGMouseEventDeltaY)
            return [MouseMove(dx=dx, dy=dy)] if dx or dy else []

        if event_type in _BUTTON_EVENTS:
            button, pressed = _BUTTON_EVENTS[event_type]
            return [MouseButton(button=button, pressed=pressed)]

        if event_type in (Quartz.kCGEventOtherMouseDown, Quartz.kCGEventOtherMouseUp):
            other = _OTHER_BUTTONS.get(field(Quartz.kCGMouseEventButtonNumber))
            if other is None:
                return []
            return [MouseButton(button=other, pressed=event_type == Quartz.kCGEventOtherMouseDown)]

        if event_type == Quartz.kCGEventScrollWheel:
            return self._parse_scroll(event)

        keycode = field(Quartz.kCGKeyboardEventKeycode)
        hid = macos_to_hid(keycode)
        if hid is None:
            return []
        if event_type == Quartz.kCGEventFlagsChanged:
            if hid == HID_CAPSLOCK:
                # Reported once per toggle, not as a press and a release
                return [KeyPress(scancode=hid), KeyRelease(scancode=hid)]
            down = bool(Quartz.CGEventGetFlags(event) & _MODIFIER_MASKS.get(keycode, 0))
            return [KeyPress(scancode=hid) if down else KeyRelease(scancode=hid)]
        return [KeyPress(scancode=hid) if event_type == Quartz.kCGEventKeyDown else KeyRelease(scancode=hid)]

    def _parse_scroll(self, event: Any) -> list[InputEvent]:
        # Axis 1 is vertical (positive up); axis 2 is horizontal (positive
        # left, the opposite of MouseScroll)
        self._scroll_y += Quartz.CGEventGetDoubleValueField(event, Quartz.kCGScrollWheelEventFixedPtDeltaAxis1)
        self._scroll_x -= Quartz.CGEventGetDoubleValueField(event, Quartz.kCGScrollWheelEventFixedPtDeltaAxis2)
        notches_x, notches_y = math.trunc(self._scroll_x), math.trunc(self._scroll_y)
        self._scroll_x -= notches_x
        self._scroll_y -= notches_y
        if not notches_x and not notches_y:
            return []
        return [MouseScroll(dx=notches_x * _NOTCH, dy=notches_y * _NOTCH)]


def os_cursor_position() -> tuple[int, int] | None:
    """The cursor position in desktop points, or None if unavailable."""
    event = Quartz.CGEventCreate(None)
    if event is None:
        return None
    location = Quartz.CGEventGetLocation(event)
    return math.floor(location.x), math.floor(location.y)
