"""Start-with-Windows (per-user Run key) and a single-instance guard."""

from __future__ import annotations

import sys
from pathlib import Path

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
VALUE_NAME = "MouseShare"
_WINDOWS_ONLY = "Autostart is only available on Windows; see docs/runbook.md for systemd and launchd setup."

_mutex_handle: int | None = None


def launch_command(extra_args: list[str]) -> str:
    """Command line that starts mouse-share without a console window."""
    scripts = Path(sys.executable).parent
    gui_exe = scripts / "mouse-share-w.exe"
    if gui_exe.exists():
        cmd = f'"{gui_exe}"'
    else:
        pythonw = scripts / "pythonw.exe"
        exe = pythonw if pythonw.exists() else Path(sys.executable)
        cmd = f'"{exe}" -m mouse_share'
    return " ".join([cmd, *(f'"{a}"' if " " in a else a for a in extra_args)])


def enable(extra_args: list[str]) -> str:
    """Add the sign-in entry and return the command it runs."""
    if sys.platform != "win32":
        raise RuntimeError(_WINDOWS_ONLY)
    import winreg

    cmd = launch_command(extra_args)
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, VALUE_NAME, 0, winreg.REG_SZ, cmd)
    return cmd


def disable() -> None:
    """Remove the sign-in entry, if there is one."""
    if sys.platform != "win32":
        raise RuntimeError(_WINDOWS_ONLY)
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, VALUE_NAME)
    except FileNotFoundError:
        pass


def acquire_single_instance(name: str = "Local\\mouse-share-single-instance") -> bool:
    """False if another mouse-share already runs in this session (Windows only)."""
    global _mutex_handle
    if sys.platform != "win32":
        return True
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return True
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        kernel32.CloseHandle(handle)
        return False
    _mutex_handle = handle  # held for the life of the process
    return True
