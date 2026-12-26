"""Input emulation for Linux Wayland sessions using uinput.

Two virtual devices are created: a keyboard/mouse, and an absolute pointer
spanning the desktop. Moving the cursor through the absolute pointer skips
the compositor's acceleration, so the position is always known.
"""

from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING, cast

from evdev import AbsInfo, UInput, UInputError
from evdev import ecodes as e

from mouse_share.event.scancode import hid_to_evdev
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

# Lets our capture recognise (and skip) these devices
VIRTUAL_DEVICE_PREFIX = "mouse-share virtual"

_NOTCH = 120
_UINPUT_PATH = "/dev/uinput"
_NO_ACCESS = (
    f"Can't write to {_UINPUT_PATH}, which is needed to control this machine under Wayland. "
    "See 'Permissions' in docs/runbook.md."
)

# How long the injected position is trusted: the user may move the real mouse
_POSITION_TTL = 1.0

_BUTTONS: dict[MouseButtonCode, int] = {
    MouseButtonCode.LEFT: e.BTN_LEFT,
    MouseButtonCode.RIGHT: e.BTN_RIGHT,
    MouseButtonCode.MIDDLE: e.BTN_MIDDLE,
    MouseButtonCode.BACK: e.BTN_SIDE,
    MouseButtonCode.FORWARD: e.BTN_EXTRA,
}


class WaylandEmulate:
    """Inject input events below the compositor."""

    def __init__(self) -> None:
        if not os.access(_UINPUT_PATH, os.W_OK):
            raise RuntimeError(_NO_ACCESS)
        self._input: UInput | None = None
        self._pointer: UInput | None = None
        self._monitors: list[MonitorInfo] = []
        self._origin = (0, 0)
        self._position: tuple[int, int] | None = None
        self._position_time = 0.0
        self._scroll_x = 0
        self._scroll_y = 0

    def start(self) -> None:
        keys = [code for hid in range(0xE8) if (code := hid_to_evdev(hid)) is not None]
        self._monitors = detect_monitors()
        try:
            self._input = UInput(
                {
                    e.EV_KEY: [*keys, *_BUTTONS.values()],
                    e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL, e.REL_HWHEEL],
                },
                name=f"{VIRTUAL_DEVICE_PREFIX} input",
            )
            if self._monitors:
                self._pointer = self._create_pointer()
        except (UInputError, OSError) as err:
            self.stop()
            raise RuntimeError(_NO_ACCESS) from err

    def _create_pointer(self) -> UInput:
        left = min(m.x for m in self._monitors)
        top = min(m.y for m in self._monitors)
        width = max(m.x + m.width for m in self._monitors) - left
        height = max(m.y + m.height for m in self._monitors) - top
        self._origin = (left, top)

        def axis(size: int) -> AbsInfo:
            return AbsInfo(value=0, min=0, max=size - 1, fuzz=0, flat=0, resolution=0)

        return UInput(
            {
                # A button is what makes the system treat this as a pointer
                e.EV_KEY: [e.BTN_LEFT],
                # evdev takes (axis, AbsInfo) pairs here, but declares only ints
                e.EV_ABS: cast("list[int]", [(e.ABS_X, axis(width)), (e.ABS_Y, axis(height))]),
            },
            name=f"{VIRTUAL_DEVICE_PREFIX} pointer",
        )

    def stop(self) -> None:
        for device in (self._input, self._pointer):
            if device is not None:
                device.close()
        self._input = self._pointer = None

    def inject(self, event: InputEvent) -> None:
        if self._input is None:
            return
        if isinstance(event, MouseMove):
            self._move(event.dx, event.dy)
        elif isinstance(event, MouseButton):
            self._write_key(_BUTTONS[event.button], event.pressed)
        elif isinstance(event, MouseScroll):
            self._scroll(event.dx, event.dy)
        elif isinstance(event, KeyPress | KeyRelease):
            code = hid_to_evdev(event.scancode)
            if code is not None:
                self._write_key(code, isinstance(event, KeyPress))

    def warp(self, x: int, y: int) -> None:
        if self._pointer is None:
            return
        # The kernel drops an absolute position equal to the device's last
        # one, even if a real mouse moved the cursor since: approach it from
        # the next pixel so it always counts as a change.
        self._point_at(x ^ 1, y ^ 1)
        self._point_at(x, y)

    def cursor_position(self) -> tuple[int, int] | None:
        if self._position is None or time.monotonic() - self._position_time > _POSITION_TTL:
            return None
        return self._position

    def _move(self, dx: int, dy: int) -> None:
        if self._pointer is not None:
            if self._position is None:
                main = next((m for m in self._monitors if m.is_primary), self._monitors[0])
                self._position = (main.x + main.width // 2, main.y + main.height // 2)
            self._point_at(*clamp_move(self._monitors, self._position, dx, dy))
        elif self._input is not None:
            # Monitors unknown: fall back to ordinary relative motion
            self._input.write(e.EV_REL, e.REL_X, dx)
            self._input.write(e.EV_REL, e.REL_Y, dy)
            self._input.syn()

    def _point_at(self, x: int, y: int) -> None:
        if self._pointer is None:
            return
        self._pointer.write(e.EV_ABS, e.ABS_X, x - self._origin[0])
        self._pointer.write(e.EV_ABS, e.ABS_Y, y - self._origin[1])
        self._pointer.syn()
        self._position = (x, y)
        self._position_time = time.monotonic()

    def _write_key(self, code: int, pressed: bool) -> None:
        if self._input is not None:
            self._input.write(e.EV_KEY, code, int(pressed))
            self._input.syn()

    def _scroll(self, dx: int, dy: int) -> None:
        # High-resolution wheels send fractions of a notch
        self._scroll_x += dx
        self._scroll_y += dy
        notches_x, notches_y = int(self._scroll_x / _NOTCH), int(self._scroll_y / _NOTCH)
        self._scroll_x -= notches_x * _NOTCH
        self._scroll_y -= notches_y * _NOTCH
        if self._input is None or not (notches_x or notches_y):
            return
        if notches_x:
            self._input.write(e.EV_REL, e.REL_HWHEEL, notches_x)
        if notches_y:
            self._input.write(e.EV_REL, e.REL_WHEEL, notches_y)
        self._input.syn()
