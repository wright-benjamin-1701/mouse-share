"""Tests for platform.py — mock sys.platform for backend selection."""

from unittest.mock import patch

import pytest

from mouse_share.platform import _is_wayland, create_capture_backend, create_emulate_backend


class TestPlatformDetection:
    def test_unsupported_platform_capture(self) -> None:
        with patch("mouse_share.platform.sys") as mock_sys:
            mock_sys.platform = "freebsd"
            with pytest.raises(RuntimeError, match="Unsupported platform"):
                create_capture_backend()

    def test_unsupported_platform_emulate(self) -> None:
        with patch("mouse_share.platform.sys") as mock_sys:
            mock_sys.platform = "freebsd"
            with pytest.raises(RuntimeError, match="Unsupported platform"):
                create_emulate_backend()

    @pytest.mark.parametrize("create", [create_capture_backend, create_emulate_backend])
    def test_macos_without_its_extra_says_what_to_install(self, create) -> None:
        with (
            patch("mouse_share.platform.sys") as mock_sys,
            patch.dict("sys.modules", {
                "Quartz": None, "mouse_share.capture.macos": None, "mouse_share.emulate.macos": None,
            }),
        ):
            mock_sys.platform = "darwin"
            with pytest.raises(RuntimeError, match="--extra macos"):
                create()

    @pytest.mark.parametrize(("env", "expected"), [
        ({"XDG_SESSION_TYPE": "wayland"}, True),
        ({"XDG_SESSION_TYPE": "x11", "WAYLAND_DISPLAY": "wayland-0"}, False),
        ({"XDG_SESSION_TYPE": "tty", "WAYLAND_DISPLAY": "wayland-0"}, True),
        ({"WAYLAND_DISPLAY": "wayland-0"}, True),
        ({"DISPLAY": ":0"}, False),
    ])
    def test_wayland_detection(self, env: dict[str, str], expected: bool) -> None:
        with patch.dict("os.environ", env, clear=True):
            assert _is_wayland() is expected
