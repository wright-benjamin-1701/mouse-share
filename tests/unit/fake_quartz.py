"""A stand-in for pyobjc's Quartz module, recording posted events."""

from __future__ import annotations

from types import ModuleType, SimpleNamespace
from typing import Any

_CONSTANTS = {
    # Real values from CGEventTypes.h
    "kCGEventLeftMouseDown": 1, "kCGEventLeftMouseUp": 2,
    "kCGEventRightMouseDown": 3, "kCGEventRightMouseUp": 4,
    "kCGEventMouseMoved": 5, "kCGEventLeftMouseDragged": 6, "kCGEventRightMouseDragged": 7,
    "kCGEventKeyDown": 10, "kCGEventKeyUp": 11, "kCGEventFlagsChanged": 12,
    "kCGEventScrollWheel": 22,
    "kCGEventOtherMouseDown": 25, "kCGEventOtherMouseUp": 26, "kCGEventOtherMouseDragged": 27,
    "kCGEventTapDisabledByTimeout": 0xFFFFFFFE, "kCGEventTapDisabledByUserInput": 0xFFFFFFFF,
    "kCGMouseEventClickState": 1, "kCGMouseEventButtonNumber": 3,
    "kCGMouseEventDeltaX": 4, "kCGMouseEventDeltaY": 5,
    "kCGKeyboardEventKeycode": 9, "kCGEventSourceUserData": 42,
    "kCGScrollWheelEventFixedPtDeltaAxis1": 93, "kCGScrollWheelEventFixedPtDeltaAxis2": 94,
    "kCGEventFlagMaskShift": 0x20000, "kCGEventFlagMaskControl": 0x40000,
    "kCGEventFlagMaskAlternate": 0x80000, "kCGEventFlagMaskCommand": 0x100000,
    "kCGHIDEventTap": 0, "kCGSessionEventTap": 1, "kCGHeadInsertEventTap": 0,
    "kCGEventTapOptionDefault": 0, "kCGEventSourceStateHIDSystemState": 1,
    "kCGScrollEventUnitLine": 1, "kCFRunLoopCommonModes": "common",
}


class FakeEvent:
    def __init__(self, event_type: int = 0, *, flags: int = 0, **extra: Any) -> None:
        self.type = event_type
        self.flags = flags
        self.fields: dict[int, float] = {}
        self.extra = extra


def make_quartz() -> Any:
    """A fresh fake module; ``posted`` lists events, ``cursor`` is the OS cursor."""
    q: Any = ModuleType("Quartz")
    for name, value in _CONSTANTS.items():
        setattr(q, name, value)
    q.posted = []
    q.cursor = (100, 100)
    q.associated = True
    q.tap_enabled = []
    q.tap = object()

    q.CGEventMaskBit = lambda t: 1 << t
    q.CGEventTapCreate = lambda *_: q.tap
    q.CGEventTapEnable = lambda _tap, on: q.tap_enabled.append(on)
    q.CGEventCreate = lambda _: FakeEvent()
    q.CGEventGetLocation = lambda _: SimpleNamespace(x=q.cursor[0] + 0.5, y=q.cursor[1] + 0.5)
    q.CGEventGetIntegerValueField = lambda ev, f: int(ev.fields.get(f, 0))
    q.CGEventGetDoubleValueField = lambda ev, f: float(ev.fields.get(f, 0))
    q.CGEventSetIntegerValueField = lambda ev, f, v: ev.fields.__setitem__(f, v)
    q.CGEventGetFlags = lambda ev: ev.flags
    q.CGEventSetFlags = lambda ev, flags: setattr(ev, "flags", flags)
    q.CGEventPost = lambda _tap, ev: q.posted.append(ev)
    q.CGEventSourceCreate = lambda _: object()
    q.CGEventCreateMouseEvent = lambda _s, t, pos, button: FakeEvent(t, position=pos, button=button)
    q.CGEventCreateKeyboardEvent = lambda _s, code, down: FakeEvent(10 if down else 11, keycode=code)
    q.CGEventCreateScrollWheelEvent = lambda _s, _u, _n, y, x: FakeEvent(22, y=y, x=x)

    def warp(position: tuple[int, int]) -> None:
        q.cursor = position

    q.CGWarpMouseCursorPosition = warp
    q.CGAssociateMouseAndMouseCursorPosition = lambda on: setattr(q, "associated", on)

    def display(x: int, y: int, width: int, height: int) -> SimpleNamespace:
        return SimpleNamespace(
            origin=SimpleNamespace(x=float(x), y=float(y)),
            size=SimpleNamespace(width=float(width), height=float(height)),
        )

    q.displays = {7: display(0, 0, 1440, 900), 9: display(1440, 0, 1920, 1080)}
    q.CGGetActiveDisplayList = lambda *_: (0, tuple(q.displays), len(q.displays))
    q.CGMainDisplayID = lambda: 7
    q.CGDisplayBounds = lambda i: q.displays[i]

    q.CFMachPortCreateRunLoopSource = lambda *_: object()
    q.CFRunLoopGetCurrent = lambda: "loop"
    q.CFRunLoopAddSource = lambda *_: None
    q.CFRunLoopRun = lambda: None
    q.CFRunLoopStop = lambda _: None
    return q
