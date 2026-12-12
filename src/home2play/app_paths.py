"""Per-user paths and compatibility with DeckInstall installations."""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from . import __app_name__

if TYPE_CHECKING:
    from PySide6.QtCore import QSettings

_LEGACY_NAME = "DeckInstall"
_MAX_DESKTOP_ENTRY_BYTES = 64 * 1024
_DESKTOP_COMMENT = "Your Windows games, at home on Linux"
_DESKTOP_COMMENT_PT_BR = "Seus jogos de Windows, em casa no Linux"
_DESKTOP_GENERIC_NAME = "Windows game installer"
_DESKTOP_GENERIC_NAME_PT_BR = "Instalador de jogos de Windows"
_CONFIG = ("XDG_CONFIG_HOME", ".config")
_DATA = ("XDG_DATA_HOME", ".local/share")
_STATE = ("XDG_STATE_HOME", ".local/state")
_CACHE = ("XDG_CACHE_HOME", ".cache")
_warned_collisions: set[Path] = set()
_saves_migration_fallback: set[Path] = set()
_LOG = logging.getLogger(__name__)


def _base(location: tuple[str, str], home: Path | None = None) -> Path:
    var, relative = location
    value = os.environ.get(var, "").strip() if home is None else ""
    return Path(value).expanduser() if value else (home or Path.home()) / relative


def _app_dir(base: Path) -> Path:
    legacy = base / _LEGACY_NAME
    current = base / __app_name__
    if not os.path.lexists(current) and not legacy.is_symlink() and legacy.is_dir():
        return legacy
    return current


def config_dir(*, home: Path | None = None) -> Path:
    return _app_dir(_base(_CONFIG, home))


def data_dir(*, home: Path | None = None) -> Path:
    return _app_dir(_base(_DATA, home))


def state_dir() -> Path:
    return _app_dir(_base(_STATE))


def cache_dir(*, home: Path | None = None) -> Path:
    return _app_dir(_base(_CACHE, home))


def _default_runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if xdg:
        base = Path(xdg)
        if base.is_dir():
            return runtime_dir(base)
    return Path(tempfile.gettempdir()) / f"home2play-{os.geteuid()}"


def runtime_dir(base: Path) -> Path:
    return base / __app_name__


def formerly_fixed_path(current: Path, default: Path) -> Path:
    """Keep finding resources that older releases stored under HOME even with custom XDG roots."""
    if current != default and not os.path.lexists(current) and os.path.lexists(default):
        return default
    return current


def settings_file() -> Path:
    return config_dir() / f"{__app_name__}.conf"


def open_settings(factory: type[QSettings]) -> QSettings:
    target = settings_file()
    if target.parent.name == __app_name__:
        return factory(__app_name__, __app_name__)
    from PySide6.QtCore import QSettings

    return factory(str(target), QSettings.Format.NativeFormat)


def _warn_directory_collision(legacy: Path, current: Path) -> None:
    if current not in _warned_collisions:
        _warned_collisions.add(current)
        _LOG.warning("Keeping %s and %s because the destination already contains data", legacy, current)


def _migrate_directory(base: Path) -> None:
    legacy = base / _LEGACY_NAME
    current = base / __app_name__
    if legacy.is_symlink() or not legacy.is_dir():
        return
    try:
        fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
        try:
            # Lock the parent so another startup cannot remove an already migrated empty directory.
            fcntl.flock(fd, fcntl.LOCK_EX)
            if legacy.is_symlink() or not legacy.is_dir():
                return
            try:
                current.rmdir()
            except FileNotFoundError:
                pass
            except OSError as exc:
                if exc.errno in (errno.ENOTEMPTY, errno.EEXIST, errno.ENOTDIR):
                    _warn_directory_collision(legacy, current)
                    return
                raise
            os.rename(legacy, current)
            try:
                legacy.symlink_to(current.name, target_is_directory=True)
            except OSError as exc:
                _LOG.warning("Could not link %s to %s: %s", legacy, current, exc)
        finally:
            os.close(fd)
    except OSError as exc:
        if not current.is_dir() or (legacy.is_dir() and not legacy.is_symlink()):
            _LOG.warning("Could not move %s to %s: %s", legacy, current, exc)


def _migrate_settings() -> None:
    target = settings_file()
    unmigrated = target.parent.with_name(_LEGACY_NAME)
    if os.path.lexists(target) or (
        target.parent.name == __app_name__ and not unmigrated.is_symlink() and unmigrated.is_dir()
    ):
        return
    old_name = f"{_LEGACY_NAME}.conf"
    for source in dict.fromkeys((
        target.with_name(old_name),
        _base(_CONFIG) / _LEGACY_NAME / old_name,
        config_dir(home=Path.home()) / old_name,
        _base(_CONFIG, Path.home()) / _LEGACY_NAME / old_name,
    )):
        if not source.is_file():
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent) as temporary:
                with source.open("rb") as old_file:
                    shutil.copyfileobj(old_file, temporary)
                temporary.flush()
                os.link(temporary.name, target)
        except FileExistsError:
            pass  # Another startup already published the settings.
        except OSError as exc:
            _LOG.warning("Could not copy settings from %s to %s: %s", source, target, exc)
        return


def app_dir_pairs(*, data_only: bool = False) -> list[tuple[Path, Path]]:
    """Return the legacy and current paths at every location the app used."""
    home = Path.home()
    locations = (_DATA,) if data_only else (_CONFIG, _DATA, _STATE, _CACHE)
    # Some older paths ignored the XDG overrides and were always relative to HOME.
    bases = dict.fromkeys(_base(location, root) for location in locations for root in (None, home))
    return [(base / _LEGACY_NAME, base / __app_name__) for base in bases]


def migrate_legacy_dirs() -> None:
    """Move each legacy directory and retain the original path as a symlink."""
    for _legacy, current in app_dir_pairs():
        _migrate_directory(current.parent)
    _migrate_settings()


def save_dir_pair(home: Path | None = None) -> tuple[Path, Path]:
    from .library import LIBRARY_DIRNAME

    root = home or Path.home()
    return root / "Games" / "saves", root / LIBRARY_DIRNAME / "saves"


def saves_dir(home: Path | None = None) -> Path:
    legacy, current = save_dir_pair(home)
    fallback = current in _saves_migration_fallback
    if fallback or not os.path.lexists(current):
        try:
            if stat.S_ISDIR(legacy.lstat().st_mode):
                return legacy
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            if fallback:
                return legacy
    return current


def _saves_destination_has_data(path: Path) -> bool:
    return not path.parent.is_symlink() and not path.is_symlink() and path.is_dir() and (
        next(path.iterdir(), None) is not None
    )


def migrate_saves_dir() -> None:
    """Move the old saves directory and keep absolute paths in old metadata working."""
    legacy, current = save_dir_pair()
    try:
        fd = os.open(legacy.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return
    except OSError as exc:
        _LOG.warning("Could not inspect %s for migration: %s", legacy, exc)
        try:
            if _saves_destination_has_data(current):
                _saves_migration_fallback.discard(current)
                return
        except OSError:
            pass
        _saves_migration_fallback.add(current)
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if legacy.is_symlink() or not legacy.is_dir():
            return
        if current.parent.is_symlink() or current.is_symlink():
            _warn_directory_collision(legacy, current)
            _saves_migration_fallback.add(current)
            return
        current.parent.mkdir(parents=True, exist_ok=True)
        if _saves_destination_has_data(current):
            _warn_directory_collision(legacy, current)
            _saves_migration_fallback.discard(current)
            return
        try:
            # On Linux, rename replaces a real empty directory atomically.
            os.rename(legacy, current)
        except OSError as exc:
            if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                _warn_directory_collision(legacy, current)
                _saves_migration_fallback.discard(current)
                return
            raise
        _saves_migration_fallback.discard(current)
        try:
            legacy.symlink_to(current, target_is_directory=True)
        except OSError as exc:
            _LOG.warning("Could not link %s to %s: %s", legacy, current, exc)
    except OSError as exc:
        _saves_migration_fallback.add(current)
        _LOG.warning("Could not move %s to %s: %s", legacy, current, exc)
    finally:
        os.close(fd)


def migrate_save_sync_folder(settings: QSettings) -> None:
    """Point a sync folder inside the old saves folder (~/Games/saves/...) at the new one.

    Any folder under it moved with the saves, so the same subfolder is used under ~/home2play/saves.
    """
    home = Path.home()
    legacy, current = save_dir_pair(home)
    configured = settings.value("save_sync/folder", "")
    if not isinstance(configured, str) or not configured.strip() or saves_dir(home) != current:
        return
    path = Path(configured.strip())
    if path.parts[:1] == ("~",):
        path = home.joinpath(*path.parts[1:])
    try:
        rel = path.relative_to(legacy)
    except ValueError:
        return
    settings.setValue("save_sync/folder", str(current / rel))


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


def migrate_command_link(appimage: Path | None) -> None:
    """Install the AppImage command and retain an existing DeckInstall alias."""
    bin_dir = Path.home() / ".local" / "bin"
    legacy = bin_dir / "deckinstall"
    current = bin_dir / __app_name__
    try:
        target = legacy.readlink() if legacy.is_symlink() else None
        managed_legacy = target is not None and _is_appimage_link(bin_dir / target, appimage, name=legacy.name)
        install_target = appimage or (target if managed_legacy else None)
        if install_target is None:
            return
        bin_dir.mkdir(parents=True, exist_ok=True)
        try:
            current.symlink_to(install_target)
        except FileExistsError:
            if not current.is_symlink():
                return
            current_link = current.readlink()
            current_target = Path(os.path.abspath(bin_dir / current_link))
            if current_target != Path(os.path.abspath(bin_dir / install_target)):
                if not any(
                    _is_appimage_link(current_target, appimage, name=name) for name in (current.name, legacy.name)
                ):
                    return
                if appimage is not None:
                    _replace_command_link(current, current_link, appimage)
        if managed_legacy and target is not None:
            _replace_command_link(legacy, target, Path(current.name))
    except OSError as exc:
        _LOG.warning("Could not prepare command link %s: %s", current, exc)


def _resolve_app_icon() -> Path | None:
    for candidate in (
        Path(__file__).resolve().parent / "assets" / "icon.png",
        Path(__file__).resolve().parent.parent.parent / "assets" / "icon.png",
        Path(sys.executable).resolve().parent / "assets" / "icon.png",
    ):
        if candidate.is_file():
            return candidate
    return None


def _atomic_write_bytes(
    target: Path,
    payload: bytes,
    mode: int,
    *,
    expected_stat: os.stat_result | None = None,
) -> bool:
    tmp_path: Path | None = None
    replaced = False
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb", dir=target.parent, prefix=f".{target.name}.", delete=False,
        ) as temporary:
            tmp_path = Path(temporary.name)
            temporary.write(payload)
            temporary.flush()
        os.chmod(tmp_path, mode)
        if expected_stat is not None:
            current_stat = os.stat(target, follow_symlinks=False)
            if (
                current_stat.st_mtime_ns != expected_stat.st_mtime_ns
                or current_stat.st_size != expected_stat.st_size
                or current_stat.st_ino != expected_stat.st_ino
            ):
                _LOG.info("Skipping %s because it changed before update", target)
                return False
        os.replace(tmp_path, target)
        replaced = True
        return True
    finally:
        if tmp_path is not None and not replaced:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _install_desktop_icon(data_root: Path) -> bool:
    source = _resolve_app_icon()
    if source is None:
        _LOG.warning("Could not locate icon.png for desktop integration")
        return False
    dest = data_root / "icons" / "hicolor" / "256x256" / "apps" / f"{__app_name__}.png"
    payload = source.read_bytes()
    if dest.is_file() and not dest.is_symlink():
        try:
            if dest.read_bytes() == payload:
                return True
        except OSError:
            pass
    dest.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(dest, payload, 0o644)
    return True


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


def _line_newline(line: str) -> str:
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    return ""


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
    this id; an AppImage integrator may have named the file after the old name (deckinstall.desktop).
    """
    return _OWN_DESKTOP_ID or __app_name__


_OWN_DESKTOP_ID = ""


def _rewrite_desktop_entry(text: str, appimage_resolved: Path, *, has_icon: bool) -> str | None:
    lines = text.splitlines(keepends=True)
    entry_start: int | None = None
    entry_end = len(lines)
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            if entry_start is None:
                if stripped == "[Desktop Entry]":
                    entry_start = idx + 1
            else:
                entry_end = idx
                break
    if entry_start is None:
        return None

    is_legacy_name = False
    exec_matches = False
    saw_try_exec = False
    try_exec_matches = True
    for line in lines[entry_start:entry_end]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        raw_key, _, raw_val = stripped.partition("=")
        key, val = raw_key.strip(), raw_val.strip()
        if key == "Name" and val == _LEGACY_NAME:
            is_legacy_name = True
        elif key == "Exec":
            exec_matches = _exec_matches_appimage(val, appimage_resolved, is_try_exec=False)
        elif key == "TryExec":
            saw_try_exec = True
            try_exec_matches = _exec_matches_appimage(val, appimage_resolved, is_try_exec=True)

    if not (is_legacy_name and exec_matches and (not saw_try_exec or try_exec_matches)):
        return None

    updated_section: list[str] = []
    saw_wm_class = False
    saw_icon = False
    default_nl = "\n"

    for line in lines[entry_start:entry_end]:
        nl = _line_newline(line)
        if nl:
            default_nl = nl
        body = line[:-len(nl)] if nl else line
        stripped = body.strip()
        if not stripped or stripped.startswith("#") or "=" not in body:
            updated_section.append(line)
            continue
        raw_key, _, raw_val = body.partition("=")
        key = raw_key.strip()
        val = raw_val.strip()

        if key == "Name":
            updated_section.append(f"Name={__app_name__}{nl}")
        elif key.startswith("Name[") and key.endswith("]") and _LEGACY_NAME in val:
            continue
        elif key == "StartupWMClass":
            saw_wm_class = True
            updated_section.append(f"StartupWMClass={__app_name__}{nl}")
        elif key == "X-AppImage-Name":
            updated_section.append(f"X-AppImage-Name={__app_name__}{nl}")
        elif key == "X-AppImage-UpdateURL":
            new_url = raw_val.replace(f"/{_LEGACY_NAME}", f"/{__app_name__}")
            updated_section.append(f"X-AppImage-UpdateURL={new_url}{nl}")
        elif key == "Comment":
            updated_section.append(f"Comment={_DESKTOP_COMMENT}{nl}")
        elif key == "Comment[pt_BR]":
            updated_section.append(f"Comment[pt_BR]={_DESKTOP_COMMENT_PT_BR}{nl}")
        elif key == "GenericName":
            updated_section.append(f"GenericName={_DESKTOP_GENERIC_NAME}{nl}")
        elif key == "GenericName[pt_BR]":
            updated_section.append(f"GenericName[pt_BR]={_DESKTOP_GENERIC_NAME_PT_BR}{nl}")
        elif key == "Icon" and has_icon:
            saw_icon = True
            updated_section.append(f"Icon={__app_name__}{nl}")
        else:
            updated_section.append(line)

    extra_lines: list[str] = []
    if not saw_wm_class:
        extra_lines.append(f"StartupWMClass={__app_name__}{default_nl}")
    if has_icon and not saw_icon:
        extra_lines.append(f"Icon={__app_name__}{default_nl}")

    if extra_lines:
        insert_at = len(updated_section)
        while insert_at > 0 and not updated_section[insert_at - 1].strip():
            insert_at -= 1
        if insert_at > 0 and not _line_newline(updated_section[insert_at - 1]):
            updated_section[insert_at - 1] += default_nl
        updated_section[insert_at:insert_at] = extra_lines

    new_text = "".join([*lines[:entry_start], *updated_section, *lines[entry_end:]])
    return None if new_text == text else new_text


def _run_desktop_cache_tools_async(apps_dir: Path, hicolor_dir: Path) -> None:
    commands: list[list[str]] = []
    if (exe := shutil.which("update-desktop-database")) is not None:
        commands.append([exe, str(apps_dir)])
    if hicolor_dir.is_dir() and (exe := shutil.which("gtk-update-icon-cache")) is not None:
        commands.append([exe, "-q", "-t", str(hicolor_dir)])
    if not commands:
        return

    def _worker() -> None:
        for cmd in commands:
            try:
                subprocess.run(
                    cmd,
                    check=False,
                    timeout=5,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except (OSError, subprocess.SubprocessError):
                pass

    from threading import Thread

    Thread(target=_worker, name="desktop-cache-refresh", daemon=True).start()


def refresh_legacy_desktop_entries(appimage: Path) -> None:
    """Update legacy DeckInstall AppImage .desktop shortcuts pointing to *appimage*."""
    try:
        data_root = _base(_DATA)
        apps_dir = data_root / "applications"
        if apps_dir.is_symlink() or not apps_dir.is_dir():
            return
        appimage_resolved = appimage.resolve()
        icon_ready: bool | None = None
        updated_any = False
        own_id = ""

        for entry in sorted(apps_dir.iterdir()):
            if entry.suffix != ".desktop":
                continue
            if entry.name.lower().startswith((f"{_LEGACY_NAME.lower()}-", f"{__app_name__}-")):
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

            if not own_id and _entry_launches(text, appimage_resolved):
                own_id = entry.stem
            if icon_ready is None:
                new_text = _rewrite_desktop_entry(text, appimage_resolved, has_icon=True)
                if new_text is None:
                    continue
                icon_ready = _install_desktop_icon(data_root)
                if not icon_ready:
                    new_text = _rewrite_desktop_entry(text, appimage_resolved, has_icon=False)
            else:
                new_text = _rewrite_desktop_entry(text, appimage_resolved, has_icon=icon_ready)
            if new_text is None:
                continue
            try:
                written = _atomic_write_bytes(
                    entry, new_text.encode("utf-8"), stat.S_IMODE(st.st_mode), expected_stat=st,
                )
            except OSError as exc:
                _LOG.warning("Could not update desktop entry %s: %s", entry, exc)
                continue
            if written:
                _LOG.info("Updated legacy desktop entry %s", entry)
                updated_any = True

        global _OWN_DESKTOP_ID
        _OWN_DESKTOP_ID = own_id
        if updated_any:
            _run_desktop_cache_tools_async(apps_dir, data_root / "icons" / "hicolor")
    except Exception as exc:
        _LOG.warning("Could not refresh legacy desktop entries: %s", exc)
