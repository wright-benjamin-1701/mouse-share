"""Platform detection and backend factory functions.

Lazily imports platform-specific modules so they are only loaded when
actually needed (avoids import errors on the wrong OS).
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mouse_share.capture.base import CaptureBackend
    from mouse_share.emulate.base import EmulateBackend


_MACOS_EXTRA = "macOS support is not installed. Run: uv sync --extra macos"
_LINUX_EXTRA = "Linux support is not installed. Run: uv sync --extra linux"


def _is_wayland() -> bool:
    session_type = os.environ.get("XDG_SESSION_TYPE", "").lower()
    if session_type in ("x11", "wayland"):
        return session_type == "wayland"
    # Not set to anything useful, e.g. when started as a systemd user service
    return bool(os.environ.get("WAYLAND_DISPLAY"))


def create_capture_backend() -> CaptureBackend:
    """Create the appropriate capture backend for the current platform.

    Raises RuntimeError with a user-facing message if there isn't one.
    """
    if sys.platform == "win32":
        from mouse_share.capture.windows import WindowsCapture

        return WindowsCapture()

    if sys.platform == "linux":
        try:
            if _is_wayland():
                from mouse_share.capture.linux_wayland import WaylandCapture

                return WaylandCapture()
            from mouse_share.capture.linux_x11 import X11Capture

            return X11Capture()
        except ImportError as e:
            raise RuntimeError(_LINUX_EXTRA) from e

    if sys.platform == "darwin":
        try:
            from mouse_share.capture.macos import MacOSCapture
        except ImportError as e:
            raise RuntimeError(_MACOS_EXTRA) from e
        return MacOSCapture()

    raise RuntimeError(f"Unsupported platform: {sys.platform}")


def create_emulate_backend() -> EmulateBackend:
    """Create the appropriate emulation backend for the current platform.

    Raises RuntimeError with a user-facing message if there isn't one.
    """
    if sys.platform == "win32":
        from mouse_share.emulate.windows import WindowsEmulate

        return WindowsEmulate()

    if sys.platform == "linux":
        try:
            if _is_wayland():
                from mouse_share.emulate.linux_wayland import WaylandEmulate

                return WaylandEmulate()
            from mouse_share.emulate.linux_x11 import X11Emulate

            return X11Emulate()
        except ImportError as e:
            raise RuntimeError(_LINUX_EXTRA) from e

    if sys.platform == "darwin":
        try:
            from mouse_share.emulate.macos import MacOSEmulate
        except ImportError as e:
            raise RuntimeError(_MACOS_EXTRA) from e
        return MacOSEmulate()

    raise RuntimeError(f"Unsupported platform: {sys.platform}")
