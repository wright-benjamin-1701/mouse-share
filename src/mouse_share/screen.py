"""Multi-monitor detection — auto-detect connected displays on Linux, macOS and Windows."""

from __future__ import annotations

import logging
import sys
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MonitorInfo:
    """A single physical monitor's geometry in desktop coordinates."""

    name: str
    x: int
    y: int
    width: int
    height: int
    is_primary: bool


def detect_monitors() -> list[MonitorInfo]:
    """Auto-detect all connected monitors.

    Returns an empty list on failure or unsupported platforms — the caller
    should fall back to config defaults.
    """
    try:
        if sys.platform == "linux":
            return _detect_x11()
        if sys.platform == "win32":
            return _detect_windows()
        if sys.platform == "darwin":
            return _detect_macos()
    except Exception:
        log.debug("Monitor detection failed", exc_info=True)
    return []


def _detect_x11() -> list[MonitorInfo]:
    """Detect monitors via Xlib RandR extension."""
    from Xlib import display as xdisplay
    from Xlib.ext import randr

    d = xdisplay.Display()
    try:
        root = d.screen().root
        res = randr.get_screen_resources(root)

        # Map output IDs to names
        output_names: dict[int, str] = {}
        primary_output = randr.get_output_primary(root).output
        for output_id in res.outputs:
            info = randr.get_output_info(root, output_id, res.config_timestamp)
            output_names[output_id] = info.name

        monitors: list[MonitorInfo] = []
        for crtc_id in res.crtcs:
            crtc = randr.get_crtc_info(root, crtc_id, res.config_timestamp)
            if crtc.width == 0 or crtc.height == 0:
                continue  # inactive CRTC

            # Find the output name for this CRTC
            name = "unknown"
            is_primary = False
            for output_id in crtc.outputs:
                if output_id in output_names:
                    name = output_names[output_id]
                    if output_id == primary_output:
                        is_primary = True
                    break

            monitors.append(MonitorInfo(
                name=name,
                x=crtc.x,
                y=crtc.y,
                width=crtc.width,
                height=crtc.height,
                is_primary=is_primary,
            ))

        return monitors
    finally:
        d.close()


def _detect_macos() -> list[MonitorInfo]:
    """Detect monitors via Quartz, in points (the units of cursor coordinates)."""
    import Quartz

    error, display_ids, _count = Quartz.CGGetActiveDisplayList(32, None, None)
    if error:
        return []
    main_id = Quartz.CGMainDisplayID()
    monitors: list[MonitorInfo] = []
    for display_id in display_ids:
        bounds = Quartz.CGDisplayBounds(display_id)
        monitors.append(MonitorInfo(
            name=f"display-{display_id}",
            x=int(bounds.origin.x),
            y=int(bounds.origin.y),
            width=int(bounds.size.width),
            height=int(bounds.size.height),
            is_primary=display_id == main_id,
        ))
    return monitors


def _detect_windows() -> list[MonitorInfo]:
    """Detect monitors via Win32 EnumDisplayMonitors + GetMonitorInfoW."""
    if sys.platform != "win32":
        return []
    import ctypes
    import ctypes.wintypes

    user32 = ctypes.windll.user32

    monitors: list[MonitorInfo] = []

    monitorinfof_primary = 0x00000001

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.wintypes.DWORD),
            ("rcMonitor", ctypes.wintypes.RECT),
            ("rcWork", ctypes.wintypes.RECT),
            ("dwFlags", ctypes.wintypes.DWORD),
            ("szDevice", ctypes.c_wchar * 32),
        ]

    monitor_enum_proc = ctypes.WINFUNCTYPE(
        ctypes.c_int,
        ctypes.wintypes.HMONITOR,
        ctypes.wintypes.HDC,
        ctypes.POINTER(ctypes.wintypes.RECT),
        ctypes.wintypes.LPARAM,
    )

    def _enum_callback(
        hmonitor: int,
        _hdc: int,
        _lprect: ctypes.wintypes.RECT,
        _lparam: int,
    ) -> int:
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            rc = info.rcMonitor
            monitors.append(MonitorInfo(
                name=info.szDevice.rstrip("\x00"),
                x=rc.left,
                y=rc.top,
                width=rc.right - rc.left,
                height=rc.bottom - rc.top,
                is_primary=bool(info.dwFlags & monitorinfof_primary),
            ))
        return 1  # continue enumeration

    callback = monitor_enum_proc(_enum_callback)
    user32.EnumDisplayMonitors(None, None, callback, 0)
    return monitors


def clamp_move(monitors: list[MonitorInfo], position: tuple[int, int], dx: int, dy: int) -> tuple[int, int]:
    """Where a cursor at *position* ends up after a move, staying on a monitor.

    Mirrors what the OS does with a real mouse: it crosses freely between
    adjacent monitors and stops at the outer edges.
    """
    x, y = position[0] + dx, position[1] + dy
    if not monitors or any(_contains(m, x, y) for m in monitors):
        return x, y
    current = next((m for m in monitors if _contains(m, *position)), monitors[0])
    return (
        max(current.x, min(x, current.x + current.width - 1)),
        max(current.y, min(y, current.y + current.height - 1)),
    )


def _contains(monitor: MonitorInfo, x: int, y: int) -> bool:
    return monitor.x <= x < monitor.x + monitor.width and monitor.y <= y < monitor.y + monitor.height
