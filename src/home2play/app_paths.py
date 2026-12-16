"""Per-user paths and desktop integration for home2play."""

from __future__ import annotations

import errno
import logging
import os
import shlex
import stat
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from . import __app_name__

if TYPE_CHECKING:
    from PySide6.QtCore import QSettings

_MAX_DESKTOP_ENTRY_BYTES = 64 * 1024
_CONFIG = ("XDG_CONFIG_HOME", ".config")
_DATA = ("XDG_DATA_HOME", ".local/share")
_STATE = ("XDG_STATE_HOME", ".local/state")
_CACHE = ("XDG_CACHE_HOME", ".cache")
_LOG = logging.getLogger(__name__)


def _base(location: tuple[str, str], home: Path | None = None) -> Path:
    var, relative = location
    value = os.environ.get(var, "").strip() if home is None else ""
    return Path(value).expanduser() if value else (home or Path.home()) / relative


def config_dir(*, home: Path | None = None) -> Path:
    return _base(_CONFIG, home) / __app_name__


def data_dir(*, home: Path | None = None) -> Path:
    return _base(_DATA, home) / __app_name__


def state_dir() -> Path:
    return _base(_STATE) / __app_name__


def cache_dir(*, home: Path | None = None) -> Path:
    return _base(_CACHE, home) / __app_name__


def _default_runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        base = Path(xdg)
        if base.is_dir():
            return runtime_dir(base)
    return Path(tempfile.gettempdir()) / f"home2play-{os.geteuid()}"


def runtime_dir(base: Path) -> Path:
    return base / __app_name__


def settings_file() -> Path:
    return config_dir() / f"{__app_name__}.conf"


def open_settings(factory: type[QSettings]) -> QSettings:
    return factory(__app_name__, __app_name__)


def saves_dir(home: Path | None = None) -> Path:
    from .library import LIBRARY_DIRNAME

    return (home or Path.home()) / LIBRARY_DIRNAME / "saves"


def env(name: str, environ: Mapping[str, str] | None = None) -> str:
    """Get a HOME2PLAY_ setting from the environment ("" when unset)."""
    values = os.environ if environ is None else environ
    return values.get(f"HOME2PLAY_{name.removeprefix('HOME2PLAY_')}", "")


def _is_appimage_link(target: Path, appimage: Path | None, *, name: str) -> bool:
    filename = target.name.lower()
    if target == appimage or (
        filename.startswith((f"{name}-", f"{name}.")) and filename.endswith(".appimage")
    ):
        return True
    if filename != name or not target.is_file():
        return False
    # An extensionless AppImage is valid, but an unrelated script may have the same basename.
    try:
        with target.open("rb") as stream:
            header = stream.read(11)
    except OSError:
        return False
    return header.startswith(b"\x7fELF") and header[8:] in (b"AI\x01", b"AI\x02")


def _replace_command_link(link: Path, expected: Path, target: Path) -> None:
    with tempfile.TemporaryDirectory(dir=link.parent) as temporary:
        replacement = Path(temporary) / link.name
        replacement.symlink_to(target)
        if link.is_symlink() and link.readlink() == expected:
            os.replace(replacement, link)


def install_command_link(appimage: Path | None) -> None:
    """Install or update the `home2play` AppImage command link under ~/.local/bin."""
    if appimage is None:
        return
    bin_dir = Path.home() / ".local" / "bin"
    current = bin_dir / __app_name__
    try:
        bin_dir.mkdir(parents=True, exist_ok=True)
        try:
            current.symlink_to(appimage)
        except FileExistsError:
            if not current.is_symlink():
                return
            current_link = current.readlink()
            current_target = Path(os.path.abspath(bin_dir / current_link))
            if current_target != Path(os.path.abspath(bin_dir / appimage)):
                if not _is_appimage_link(current_target, appimage, name=current.name):
                    return
                _replace_command_link(current, current_link, appimage)
    except OSError as exc:
        _LOG.warning("Could not prepare command link %s: %s", current, exc)


def _path_matches_appimage(raw_path: str, target: Path) -> bool:
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        return False
    try:
        return os.path.samefile(candidate, target)
    except OSError:
        return False


def _exec_matches_appimage(value: str, target: Path, *, is_try_exec: bool) -> bool:
    try:
        tokens = shlex.split(value)
    except ValueError:
        return False
    if not tokens:
        return False
    idx = 0
    if not is_try_exec and tokens[0] in ("env", "/usr/bin/env", "/bin/env"):
        idx = 1
        while idx < len(tokens):
            var, sep, _ = tokens[idx].partition("=")
            if sep == "=" and var.isidentifier():
                idx += 1
                continue
            break
    if idx >= len(tokens):
        return False
    return _path_matches_appimage(tokens[idx], target)


def _entry_launches(text: str, appimage_resolved: Path) -> bool:
    """True when the [Desktop Entry] section's Exec (and TryExec, if any) start *appimage_resolved*."""
    in_entry = False
    exec_matches = False
    try_exec_matches = True
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if in_entry:
                break
            in_entry = stripped == "[Desktop Entry]"
            continue
        if not in_entry or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, val = (part.strip() for part in stripped.partition("="))
        if key == "Exec":
            exec_matches = _exec_matches_appimage(val, appimage_resolved, is_try_exec=False)
        elif key == "TryExec":
            try_exec_matches = _exec_matches_appimage(val, appimage_resolved, is_try_exec=True)
    return exec_matches and try_exec_matches


def own_desktop_entry_id() -> str:
    """The menu entry (file name without .desktop) that starts this AppImage, else the app name.

    The desktop shell (GNOME on Wayland) links a window to its menu entry, and so to its icon, by
    this id; an AppImage integrator may name the file differently from home2play.desktop.
    """
    return _OWN_DESKTOP_ID or __app_name__


_OWN_DESKTOP_ID = ""


def discover_desktop_entry_id(appimage: Path) -> None:
    """Record the menu entry id that launches *appimage* for Wayland dock matching."""
    global _OWN_DESKTOP_ID
    own_id = ""
    try:
        apps_dir = _base(_DATA) / "applications"
        if apps_dir.is_symlink() or not apps_dir.is_dir():
            _OWN_DESKTOP_ID = ""
            return
        appimage_resolved = appimage.resolve()
        for entry in sorted(apps_dir.iterdir()):
            if entry.suffix != ".desktop":
                continue
            if entry.name.lower().startswith(f"{__app_name__}-"):
                continue
            try:
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
                fd = os.open(entry, flags)
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.ENOENT):
                    _LOG.warning("Could not inspect desktop entry %s: %s", entry, exc)
                continue
            raw: bytes | None = None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_DESKTOP_ENTRY_BYTES:
                    continue
                chunks: list[bytes] = []
                total = 0
                while True:
                    chunk = os.read(fd, 8192)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > _MAX_DESKTOP_ENTRY_BYTES:
                        break
                    chunks.append(chunk)
                if total > _MAX_DESKTOP_ENTRY_BYTES:
                    continue
                raw = b"".join(chunks)
            except OSError as exc:
                _LOG.warning("Could not read desktop entry %s: %s", entry, exc)
                continue
            finally:
                os.close(fd)
            if raw is None:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError as exc:
                _LOG.warning("Could not decode desktop entry %s: %s", entry, exc)
                continue
            if _entry_launches(text, appimage_resolved):
                own_id = entry.stem
                break
    except Exception as exc:
        _LOG.warning("Could not inspect desktop entries: %s", exc)
    _OWN_DESKTOP_ID = own_id
