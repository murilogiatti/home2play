"""Lightweight CLI and process bootstrap (runs before PySide6 is imported)."""

from __future__ import annotations

import faulthandler
import logging
import logging.handlers
import os
import sys
import threading
from pathlib import Path
from typing import NoReturn

from . import __app_name__, __version__
from .app_paths import (
    data_dir,
    env,
    migrate_command_link,
    migrate_legacy_dirs,
    migrate_saves_dir,
    refresh_legacy_desktop_entries,
)

_MAX_FAULTS_LOG_BYTES = 2 * 1024 * 1024
_LOG_CONFIGURED = False
_PATHS_INITIALIZED = False


class _PrivateRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """RotatingFileHandler that keeps log files owner-only (0600)."""

    def _open(self):
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream

    def doRollover(self) -> None:
        super().doRollover()
        for suffix in ("", *(f".{i}" for i in range(1, self.backupCount + 1))):
            try:
                os.chmod(f"{self.baseFilename}{suffix}", 0o600)
            except OSError:
                pass


def _data_log_dir() -> Path:
    return data_dir()


def initialize_paths() -> None:
    """Move old data folders into place; every entry point (CLI, `run`, the window) needs them."""
    global _PATHS_INITIALIZED
    if not _PATHS_INITIALIZED:
        migrate_legacy_dirs()
        migrate_saves_dir()
        _PATHS_INITIALIZED = True


def install_desktop_integration() -> None:
    """Point the `home2play` command and the menu entries at this AppImage.

    Only the window calls this, once it holds the single-instance lock: running any other copy
    with --version, --doctor, --smoke-test or `run` (a download being checked, the .prev backup)
    must not take the command or the menu entries over.
    """
    appimage = None
    if os.environ.get("APPIMAGE"):
        from .app_updater import get_running_appimage

        appimage = get_running_appimage()
    if appimage is not None and appimage.name.endswith(".prev"):
        return  # the backup kept by an update: started by hand to compare, never installed
    migrate_command_link(appimage)
    if appimage is not None:
        refresh_legacy_desktop_entries(appimage)


def configure_logging() -> None:
    """Configure rotating file logging, bounded faulthandler log and excepthooks once."""
    global _LOG_CONFIGURED
    if _LOG_CONFIGURED:
        return
    _LOG_CONFIGURED = True
    log_dir = _data_log_dir()
    log_file = log_dir / "home2play.log"
    faults_file = log_dir / "home2play-faults.log"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        try:
            if (
                faults_file.is_file()
                and not faults_file.is_symlink()
                and faults_file.stat().st_size > _MAX_FAULTS_LOG_BYTES
            ):
                prev = log_dir / "home2play-faults.log.1"
                os.replace(faults_file, prev)
                try:
                    os.chmod(prev, 0o600)
                except OSError:
                    pass
        except OSError:
            pass
        fault_fh = faults_file.open("a", encoding="utf-8")
        try:
            os.chmod(faults_file, 0o600)
        except OSError:
            pass
        faulthandler.enable(file=fault_fh, all_threads=True)
        handler = _PrivateRotatingFileHandler(
            log_file, maxBytes=1_048_576, backupCount=2, encoding="utf-8"
        )
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    except OSError:
        logging.basicConfig(level=logging.INFO)

    def _excepthook(exc_type, exc_value, exc_tb) -> None:
        logging.exception("Uncaught exception", exc_info=(exc_type, exc_value, exc_tb))
        sys.__excepthook__(exc_type, exc_value, exc_tb)

    def _thread_excepthook(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        exc_info = (
            (args.exc_type, args.exc_value, args.exc_traceback)
            if args.exc_value is not None
            else None
        )
        logging.exception(
            "Uncaught exception in thread %s",
            args.thread.name if args.thread is not None else "<unknown>",
            exc_info=exc_info,
        )
        threading.__excepthook__(args)

    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook


def run(argv: list[str] | None = None) -> NoReturn:
    """Entry point for both main.py and the 'home2play' console script.

    Handles --version and --doctor without importing PySide6 or touching Qt/GL.
    """
    initialize_paths()
    args = sys.argv[1:] if argv is None else list(argv)
    if args and args[0] == "run":
        if len(args) < 2 or not args[1].strip():
            print("Usage: home2play run <uid> [args...]", file=sys.stderr)
            raise SystemExit(2)
        from .game_runner import run_game

        os.umask(0o077)  # caches, stamps and logs the runner creates stay private, as with launch.sh
        raise SystemExit(run_game(args[1], args[2:]))

    if "--version" in args:
        print(f"{__app_name__} {__version__}")
        raise SystemExit(0)
    if "--doctor" in args:
        from .doctor import main as doctor_main

        raise SystemExit(doctor_main(args))

    configure_logging()
    if not env("LIBRARY_DIR").strip():  # a library chosen by hand is left where it is
        from .library import migrate_library_dir

        migrate_library_dir()  # the interface only: never while a game started by home2play runs
    from .steam_paths import configure_qt_environment

    # Before any Qt import: portal theme only on the desktop, XWayland in Gaming Mode (SIGSEGV on the Deck).
    configure_qt_environment(os.environ)
    logging.info(
        "Qt env: QT_QPA_PLATFORM=%s QT_QPA_PLATFORMTHEME=%s XDG_CURRENT_DESKTOP=%s WAYLAND_DISPLAY=%s DISPLAY=%s",
        os.environ.get("QT_QPA_PLATFORM", ""),
        os.environ.get("QT_QPA_PLATFORMTHEME", ""),
        os.environ.get("XDG_CURRENT_DESKTOP", ""),
        os.environ.get("WAYLAND_DISPLAY", ""),
        os.environ.get("DISPLAY", ""),
    )

    from .ui import run as ui_run

    ui_run()
