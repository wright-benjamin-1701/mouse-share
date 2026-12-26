"""Input capture for Linux Wayland sessions, reading evdev devices directly.

Wayland clients can't observe global input, so this works below the
compositor. Suppressing grabs the devices exclusively (EVIOCGRAB), which
hides them from the compositor. Needs read access to /dev/input.
"""

from __future__ import annotations

import contextlib
import logging
import select
import threading
import time
from typing import TYPE_CHECKING

import evdev
from evdev import ecodes as e

from mouse_share.emulate.linux_wayland import VIRTUAL_DEVICE_PREFIX
from mouse_share.event.scancode import evdev_to_hid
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

_NOTCH = 120
_POLL_TIMEOUT = 0.5
_RESCAN_INTERVAL = 2.0  # how quickly newly plugged-in devices are picked up

_BUTTONS: dict[int, MouseButtonCode] = {
    e.BTN_LEFT: MouseButtonCode.LEFT,
    e.BTN_RIGHT: MouseButtonCode.RIGHT,
    e.BTN_MIDDLE: MouseButtonCode.MIDDLE,
    e.BTN_SIDE: MouseButtonCode.BACK,
    e.BTN_EXTRA: MouseButtonCode.FORWARD,
}


class _Device:
    """One physical keyboard or mouse."""

    def __init__(self, device: evdev.InputDevice[str]) -> None:
        self.device = device
        self.grabbed = False
        self.dx = 0
        self.dy = 0

    def grab_if_idle(self) -> None:
        """Take the device from the compositor, unless something is held.

        A release that happens after the grab never reaches the compositor,
        which would then consider the key held forever. While keys are down
        the grab is left for :meth:`WaylandCapture._handle` to retry.
        """
        if self.grabbed or self.device.active_keys():
            return
        self.device.grab()
        self.grabbed = True

    def ungrab(self) -> None:
        if self.grabbed:
            self.grabbed = False
            self.device.ungrab()


class WaylandCapture:
    """Mouse and keyboard capture below the Wayland compositor."""

    def __init__(self) -> None:
        self._on_event: Callable[[InputEvent], None] | None = None
        self._suppressing = False
        self._ignoring = False
        self._running = False
        self._thread: threading.Thread | None = None
        self._hotkey = HotkeyDetector()
        self._escape_cb: Callable[[], None] | None = None
        # Paths already looked at; None marks devices we don't capture
        self._devices: dict[str, _Device | None] = {}
        # Guards _devices and _suppressing: grabs happen on the app's thread
        self._lock = threading.Lock()
        self._scan()
        if not any(self._devices.values()):
            self._close_all()
            raise RuntimeError(
                "No readable keyboard or mouse in /dev/input, which is needed to capture input under Wayland. "
                "See 'Permissions' in docs/runbook.md."
            )

    def start(self, on_event: Callable[[InputEvent], None]) -> None:
        self._on_event = on_event
        self._running = True
        self._thread = threading.Thread(target=self._read_loop, name="mouse-share-capture", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self.set_suppressing(False)
        self._close_all()

    def set_suppressing(self, suppressing: bool) -> None:
        with self._lock:
            self._suppressing = suppressing
            for item in self._devices.values():
                if item is None:
                    continue
                # An unplugged device fails here; the read loop drops it
                with contextlib.suppress(OSError):
                    if suppressing:
                        item.grab_if_idle()
                    else:
                        item.ungrab()

    def set_ignoring(self, ignoring: bool) -> None:
        """Drop captured input while this machine is being driven remotely."""
        self._ignoring = ignoring

    def set_escape_callback(self, callback: Callable[[], None]) -> None:
        self._escape_cb = callback

    def cursor_position(self) -> tuple[int, int] | None:
        return None  # Wayland doesn't tell clients where the cursor is

    def _scan(self) -> None:
        """Open devices that appeared and forget those that went away."""
        paths = set(evdev.list_devices())
        with self._lock:
            for path in self._devices.keys() - paths:
                self._drop_locked(path)
            for path in paths - self._devices.keys():
                try:
                    device = evdev.InputDevice(path)
                except OSError:
                    continue  # not ready yet, or gone again: retried next time
                if not _is_wanted(device):
                    device.close()
                    self._devices[path] = None
                    continue
                item = self._devices[path] = _Device(device)
                log.info("Capturing input from %s (%s)", device.name, path)
                if self._suppressing:
                    with contextlib.suppress(OSError):
                        item.grab_if_idle()

    def _drop_locked(self, path: str) -> None:
        item = self._devices.pop(path, None)
        if item is not None:
            log.info("Input device %s went away", path)
            with contextlib.suppress(OSError):
                item.device.close()

    def _close_all(self) -> None:
        with self._lock:
            for item in self._devices.values():
                if item is not None:
                    with contextlib.suppress(OSError):
                        item.device.close()
            self._devices.clear()

    def _read_loop(self) -> None:
        next_scan = time.monotonic() + _RESCAN_INTERVAL
        while self._running:
            if time.monotonic() >= next_scan:
                self._scan()
                next_scan = time.monotonic() + _RESCAN_INTERVAL
            with self._lock:
                by_fd = {item.device.fd: (path, item) for path, item in self._devices.items() if item is not None}
            readable, _, _ = select.select(list(by_fd), [], [], _POLL_TIMEOUT)
            for fd in readable:
                path, item = by_fd[fd]
                try:
                    for event in item.device.read():
                        self._handle(item, event)
                except BlockingIOError:
                    pass
                except OSError:  # unplugged
                    with self._lock:
                        self._drop_locked(path)
                except Exception:
                    log.exception("Could not handle input from %s", path)

    def _handle(self, item: _Device, event: evdev.InputEvent) -> None:
        if event.type == e.EV_REL:
            if event.code == e.REL_X:
                item.dx += event.value
            elif event.code == e.REL_Y:
                item.dy += event.value
            elif event.code == e.REL_WHEEL:
                self._deliver(MouseScroll(dx=0, dy=event.value * _NOTCH))
            elif event.code == e.REL_HWHEEL:
                self._deliver(MouseScroll(dx=event.value * _NOTCH, dy=0))

        elif event.type == e.EV_SYN and event.code == e.SYN_REPORT:
            # Both axes of one motion arrive as separate events before this
            dx, dy, item.dx, item.dy = item.dx, item.dy, 0, 0
            if dx or dy:
                self._deliver(MouseMove(dx=dx, dy=dy))

        elif event.type == e.EV_KEY:
            pressed = event.value != 0  # 1 is a press, 2 a repeat
            if event.code in _BUTTONS:
                if event.value != 2:
                    self._deliver(MouseButton(button=_BUTTONS[event.code], pressed=pressed))
            else:
                hid = evdev_to_hid(event.code)
                if hid is not None:
                    self._deliver(KeyPress(scancode=hid) if pressed else KeyRelease(scancode=hid))
            if not pressed:
                with self._lock:
                    if self._suppressing:
                        item.grab_if_idle()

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


def _is_wanted(device: evdev.InputDevice[str]) -> bool:
    """Whether this is a physical keyboard or mouse."""
    if device.name.startswith(VIRTUAL_DEVICE_PREFIX):
        return False  # our own injected input
    capabilities = device.capabilities()
    keys = capabilities.get(e.EV_KEY, [])
    axes = capabilities.get(e.EV_REL, [])
    is_mouse = e.BTN_LEFT in keys and e.REL_X in axes and e.REL_Y in axes
    is_keyboard = e.KEY_A in keys and e.KEY_ENTER in keys
    return is_mouse or is_keyboard
