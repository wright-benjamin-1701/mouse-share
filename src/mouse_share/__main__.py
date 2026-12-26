"""Entry point for mouse-share."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import dataclasses
import getpass
import logging
import logging.handlers
import platform
import signal
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from mouse_share import autostart
from mouse_share.app import App
from mouse_share.config import default_config_path, ensure_pairing_key, load_config, save_config
from mouse_share.net.auth import normalize_pairing_key
from mouse_share.net.local_api import DEFAULT_LOCAL_API_PORT
from mouse_share.net.protocol import DEFAULT_TCP_PORT, DEFAULT_UDP_PORT
from mouse_share.platform import create_capture_backend, create_emulate_backend

if TYPE_CHECKING:
    from collections.abc import Callable

    from mouse_share.clipboard.base import ClipboardBackend


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="mouse-share",
        description="Share keyboard and mouse across machines on a LAN.",
    )
    parser.add_argument(
        "--connect",
        metavar="HOST",
        help="Connect to a peer at HOST on startup",
    )
    parser.add_argument(
        "--tcp-port",
        type=int,
        default=None,
        help=f"TCP control port (default: {DEFAULT_TCP_PORT})",
    )
    parser.add_argument(
        "--udp-port",
        type=int,
        default=None,
        help=f"UDP event port (default: {DEFAULT_UDP_PORT})",
    )
    parser.add_argument(
        "--local-api-port",
        type=int,
        default=None,
        help=f"Loopback API port for companion apps like mouse-jiggler; 0 disables "
             f"(default: {DEFAULT_LOCAL_API_PORT})",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        default=None,
        help="Path to config file (default: platform-appropriate location)",
    )
    parser.add_argument(
        "--no-detect",
        action="store_true",
        help="Skip auto-detection and use config defaults for screen size",
    )
    parser.add_argument(
        "--peer-id",
        default=None,
        help="Local peer identifier (default: hostname)",
    )
    parser.add_argument(
        "--gui",
        action="store_true",
        help="Open the screen arrangement window alongside the app",
    )
    parser.add_argument(
        "--no-clipboard",
        action="store_true",
        help="Don't share copied text with peers",
    )
    parser.add_argument(
        "--no-reconnect",
        action="store_true",
        help="Connect once to --connect only: don't save it or retry, and skip saved peers",
    )
    parser.add_argument(
        "--forget",
        metavar="HOST",
        help="Remove HOST from the saved peers that are reconnected on startup, then exit",
    )
    parser.add_argument(
        "--show-pairing-key",
        action="store_true",
        help="Print this machine's pairing key (creating one if needed), then exit",
    )
    parser.add_argument(
        "--set-pairing-key",
        action="store_true",
        help="Ask for the pairing key shown on another machine and save it, then exit",
    )
    parser.add_argument(
        "--install-autostart",
        action="store_true",
        help="Start mouse-share (no console) at Windows sign-in with the other options given, then exit",
    )
    parser.add_argument(
        "--uninstall-autostart",
        action="store_true",
        help="Remove the sign-in entry, then exit",
    )
    parser.add_argument(
        "-v", "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )
    args = parser.parse_args()

    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # None when started without a console
        handlers.append(logging.StreamHandler())
    else:
        log_file = default_config_path().with_name("mouse-share.log")
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=1024 * 1024, backupCount=2, encoding="utf-8",
        ))
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-5s %(name)s: %(message)s",
        handlers=handlers,
    )

    # Load config, then override with CLI args
    config_path = Path(args.config) if args.config else None
    config = load_config(config_path)

    if args.forget:
        kept = [p for p in config.peers if p.hostname != args.forget]
        if len(kept) == len(config.peers):
            print(f"{args.forget} is not a saved peer")
            return 1
        save_config(dataclasses.replace(config, peers=kept), config_path)
        print(f"Forgot {args.forget}")
        return 0

    if args.set_pairing_key:
        # Prompted for rather than an option, so it stays out of shell history
        key = getpass.getpass("Pairing key: ")
        try:
            normalize_pairing_key(key)
        except ValueError as e:
            print(e)
            return 1
        save_config(dataclasses.replace(config, pairing_key=key.strip()), config_path)
        print("Pairing key saved. Restart mouse-share if it is running.")
        return 0

    if args.show_pairing_key:
        print(ensure_pairing_key(config_path)[0])
        return 0

    if args.install_autostart or args.uninstall_autostart:
        if args.uninstall_autostart:
            autostart.disable()
            print("Autostart removed.")
        else:
            passthrough = [a for a in sys.argv[1:] if a != "--install-autostart"]
            print(f"Autostart enabled: {autostart.enable(passthrough)}")
        return 0

    if not autostart.acquire_single_instance():
        logging.error("mouse-share is already running; close it first")
        return 1

    try:
        pairing_key, created = ensure_pairing_key(config_path)
    except OSError as e:
        logging.error("Can't save a pairing key: %s", e)
        return 1
    if created:
        logging.warning(
            "Created a pairing key. Run 'mouse-share --show-pairing-key' here and "
            "'mouse-share --set-pairing-key' on each other machine to pair them.",
        )

    config = dataclasses.replace(
        config,
        pairing_key=pairing_key,
        local_peer_id=args.peer_id or config.local_peer_id or platform.node(),
        tcp_port=args.tcp_port or config.tcp_port,
        udp_port=args.udp_port or config.udp_port,
        local_api_port=config.local_api_port if args.local_api_port is None else args.local_api_port,
    )

    try:
        capture = create_capture_backend()
        emulate = create_emulate_backend()
    except RuntimeError as e:
        logging.error("%s", e)
        return 1

    def make_app(clipboard: ClipboardBackend | None = None) -> App:
        return App(
            config=config,
            capture=capture,
            emulate=emulate,
            no_detect=args.no_detect,
            config_path=config_path,
            clipboard=clipboard,
            reconnect=not args.no_reconnect,
        )

    # The clipboard and the window both need Qt, which must own the main thread
    if args.gui or not args.no_clipboard:
        return _run_under_qt(make_app, args.connect, gui=args.gui, clipboard=not args.no_clipboard)

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(make_app().run(connect_host=args.connect))

    return 0


def _run_under_qt(
    make_app: Callable[[ClipboardBackend | None], App],
    connect_host: str | None,
    *,
    gui: bool,
    clipboard: bool,
) -> int:
    """Run Qt on the main thread and the app's event loop on a worker thread."""
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtWidgets import QApplication

    qt_app = QApplication(sys.argv) if gui else QGuiApplication(sys.argv)

    backend = None
    if clipboard:
        from mouse_share.clipboard.qt import QtClipboard

        backend = QtClipboard()
    app = make_app(backend)

    window = None
    if gui:
        from mouse_share.gui.arrange import ArrangeWindow

        window = ArrangeWindow(app, on_close=app.request_stop)
        window.show()

    def run_app() -> None:
        try:
            asyncio.run(app.run(connect_host=connect_host))
        except asyncio.CancelledError:
            pass  # stopped while still connecting
        except Exception:
            logging.exception("App stopped with an error")
        finally:
            qt_app.quit()  # quit() is thread-safe: it posts to the Qt loop

    # Daemon, so a stop requested before the loop is up can't hang the exit
    worker = threading.Thread(target=run_app, name="mouse-share-app", daemon=True)
    worker.start()

    # Let Ctrl+C reach Python: Qt's loop otherwise never returns to it
    signal.signal(signal.SIGINT, lambda *_: qt_app.quit())
    timer = QTimer()
    timer.timeout.connect(lambda: None)
    timer.start(200)

    qt_app.exec()
    app.request_stop()
    worker.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
