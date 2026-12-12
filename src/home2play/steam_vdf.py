"""Steam shortcuts, process control, and shared VDF transactions."""

from __future__ import annotations

import glob
import hashlib
import logging
import os
import re
import shutil
import struct
import subprocess
import tempfile
import threading
import time
import zlib
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import vdf

from .app_paths import state_dir
from .fsutil import atomic_write_bytes
from .fsutil import file_lock as _file_lock
from .steam_paths import (
    STEAM_FLATPAK,
    SteamPaths,
    find_default_proton_name,
    find_steam_root,
    invalidate_process_cache,
    is_gamescope_session,
    is_steam_running,
    list_steam_users,
    steam_command,
    steam_variant,
)

_THREAD_LOCAL = threading.local()


def _canonical_steam_lock_anchor(anchor: Path) -> Path:
    """Resolve shortcuts/config/localconfig anchors under one Steam root to prevent AB-BA deadlocks."""
    resolved = Path(os.path.realpath(anchor))
    for cand in (resolved, *resolved.parents):
        if (cand / "userdata").is_dir() or (cand / "config" / "config.vdf").is_file():
            return cand
    return resolved


@contextmanager
def _steam_transaction_lock(anchor: Path):
    """Acquire both intra-process RLock and cross-process flock per canonical Steam lock anchor."""
    # Steam Deck Desktop and Gaming Mode must coordinate even with different session environments.
    lock_dir = state_dir() / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if lock_dir.is_symlink():
        raise OSError(f"Refusing symlink lock directory: {lock_dir}")
    canonical = _canonical_steam_lock_anchor(anchor)
    anchor_hash = hashlib.sha256(str(canonical).encode("utf-8")).hexdigest()[:16]
    lock_path = lock_dir / f".deckinstall.{anchor_hash}.vdf.lock"
    with _file_lock(lock_path):
        yield


@contextmanager
def _vdf_batch_backup_scope():
    """Deduplicate _backup_file calls within a single batch apply so pre-batch backups stay intact."""
    depth = int(getattr(_THREAD_LOCAL, "vdf_batch_backup_depth", 0))
    if depth == 0:
        _THREAD_LOCAL.vdf_batch_backed_up = set()
    _THREAD_LOCAL.vdf_batch_backup_depth = depth + 1
    try:
        yield
    finally:
        rem = int(getattr(_THREAD_LOCAL, "vdf_batch_backup_depth", 1)) - 1
        if rem <= 0:
            _THREAD_LOCAL.vdf_batch_backup_depth = 0
            _THREAD_LOCAL.vdf_batch_backed_up = None
        else:
            _THREAD_LOCAL.vdf_batch_backup_depth = rem


def _ci_dict_get(d: dict[Any, Any], key: str, default: Any = "") -> Any:
    if key in d:
        return d[key]
    low = key.lower()
    for k, v in d.items():
        if str(k).lower() == low:
            return v
    return default


def _ci_dict_set_unique(d: dict[Any, Any], canonical_key: str, value: Any) -> None:
    low = canonical_key.lower()
    for k in [k for k in d if str(k).lower() == low and k != canonical_key]:
        del d[k]
    d[canonical_key] = value


@dataclass(frozen=True)
class ShortcutEntry:
    """Normalized representation of a Non-Steam shortcut."""

    index: str
    appid_u32: int
    app_name: str
    exe: str
    start_dir: str
    icon: str
    launch_options: str


def shortcuts_for_exe(entries: list[ShortcutEntry], exe_path: Path) -> list[ShortcutEntry]:
    """Shortcuts (any name) that already start exe_path, compared after resolving links."""
    try:
        target = exe_path.resolve()
    except OSError:
        target = exe_path
    found: list[ShortcutEntry] = []
    for entry in entries:
        raw = entry.exe.strip().strip('"')
        if not raw:
            continue
        try:
            same = Path(raw).resolve() == target
        except OSError:
            same = Path(raw) == exe_path
        if same:
            found.append(entry)
    return found


def compute_shortcut_appid(exe_quoted: str, app_name: str) -> tuple[int, int]:
    """Return (unsigned_u32, signed_i32) Steam shortcut AppID."""
    crc = zlib.crc32((exe_quoted + app_name).encode("utf-8")) & 0xFFFFFFFF
    u32 = crc | 0x80000000
    s32 = struct.unpack("<i", struct.pack("<I", u32))[0]
    return u32, s32


def s32_to_u32(val: int) -> int:
    """Convert signed 32-bit VDF int to unsigned 32-bit AppID."""
    return val & 0xFFFFFFFF


def _parse_appid_u32(raw_appid: object) -> int | None:
    """Safely parse a VDF appid value into an unsigned 32-bit AppID, or None if malformed."""
    if isinstance(raw_appid, bool) or not isinstance(raw_appid, (int, str, bytes, bytearray)):
        return None
    try:
        return s32_to_u32(int(raw_appid))
    except (TypeError, ValueError):
        return None


def _entry_appid_u32(item: dict) -> int | None:
    """Resolve a shortcut dict's unsigned AppID, recomputing missing or 0 IDs like load_shortcuts."""
    if "appid" in item:
        parsed = _parse_appid_u32(item["appid"])
        if parsed is None:
            return None
        if parsed != 0:
            return parsed
    exe = str(item.get("Exe") or item.get("exe") or "")
    app_name = str(item.get("AppName") or item.get("appname") or "")
    if not exe and not app_name:
        return None
    u32, _ = compute_shortcut_appid(exe, app_name)
    return u32


def _quote_path(path: str) -> str:
    stripped = path.strip().strip('"')
    return f'"{stripped}"'


def _strip_vdf_quotes(val: str) -> str:
    return val.strip().strip('"').strip()


def _backup_file(path: Path, keep: int = 5, backup_dir: Path | None = None) -> Path | None:
    if path.is_symlink() or not path.is_file():
        return None
    batch_set: set[Path] | None = getattr(_THREAD_LOCAL, "vdf_batch_backed_up", None)
    batch_key = Path(os.path.abspath(path))
    if batch_set is not None and backup_dir is None:
        if batch_key in batch_set:
            return None
        batch_set.add(batch_key)
    dest_dir = backup_dir if backup_dir is not None else path.parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = dest_dir / f"{path.name}.{stamp}.deckinstall.bak"
    counter = 1
    while backup.exists():
        backup = dest_dir / f"{path.name}.{stamp}.{counter}.deckinstall.bak"
        counter += 1
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".bak.tmp", dir=str(dest_dir))
    tmp = Path(tmp_name)
    try:
        try:
            src_fd = os.open(str(path), os.O_RDONLY | os.O_NOFOLLOW)
            src_fh = os.fdopen(src_fd, "rb")
        except Exception:
            os.close(fd)
            raise
        with src_fh, os.fdopen(fd, "wb") as dst_fh:
            shutil.copyfileobj(src_fh, dst_fh, 65536)
            dst_fh.flush()
            os.fsync(dst_fh.fileno())
        os.replace(tmp, backup)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    old_backups = sorted(
        dest_dir.glob(f"{glob.escape(path.name)}.*.deckinstall.bak"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for stale in old_backups[keep:]:
        try:
            stale.unlink()
        except OSError:
            pass
    return backup


def load_shortcuts(shortcuts_vdf: Path, *, strict: bool = False) -> list[ShortcutEntry]:
    """Read all Non-Steam shortcuts from shortcuts.vdf."""
    try:
        raw = shortcuts_vdf.read_bytes()
        if not raw and not strict:
            return []
        data = vdf.binary_loads(raw)
        if not isinstance(data.get("shortcuts"), dict):
            raise ValueError("Invalid shortcuts.vdf structure")
    except FileNotFoundError:
        return []
    except Exception as exc:
        if strict:
            raise ValueError(f"Could not read {shortcuts_vdf}: {exc}") from exc
        logging.warning("Failed to parse %s: %s", shortcuts_vdf, exc)
        return []
    entries: list[ShortcutEntry] = []
    for idx, item in data["shortcuts"].items():
        if not isinstance(item, dict):
            if strict:
                raise ValueError("Invalid shortcut record")
            continue
        app_name = str(_ci_dict_get(item, "AppName", ""))
        exe = str(_ci_dict_get(item, "Exe", ""))
        appid_raw = _ci_dict_get(item, "appid", 0)
        if isinstance(appid_raw, int) and not isinstance(appid_raw, bool) and appid_raw != 0:
            appid_u32 = s32_to_u32(appid_raw)
        else:
            appid_u32, _ = compute_shortcut_appid(exe, app_name)
        entries.append(
            ShortcutEntry(
                index=str(idx),
                appid_u32=appid_u32,
                app_name=app_name,
                exe=exe,
                start_dir=str(_ci_dict_get(item, "StartDir", "")),
                icon=str(_ci_dict_get(item, "icon", "")),
                launch_options=str(_ci_dict_get(item, "LaunchOptions", "")),
            )
        )
    return entries


def shutdown_steam(timeout_seconds: int = 15, steam_root: Path | None = None) -> bool:
    """Gracefully shut down Steam and wait for exit.

    Raises SteamGamingModeError in SteamOS Gaming Mode: closing Steam there ends the session.
    """
    invalidate_process_cache()
    try:
        return _shutdown_steam(timeout_seconds, steam_root)
    finally:
        invalidate_process_cache()


def _shutdown_steam(timeout_seconds: int, steam_root: Path | None) -> bool:
    if not is_steam_running():
        return True
    if is_gamescope_session():
        raise SteamGamingModeError("Steam cannot be closed in Gaming Mode")
    root = steam_root or find_steam_root()
    use_flatpak = root is not None and steam_variant(root) == STEAM_FLATPAK
    cmd = [*steam_command(root), "-shutdown"]
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logging.debug("Steam shutdown command %s failed: %s", cmd, exc)
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        invalidate_process_cache()
        if not is_steam_running():
            return True
        time.sleep(0.5)
    if use_flatpak:
        try:
            subprocess.run(
                ["flatpak", "kill", "com.valvesoftware.Steam"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logging.debug("flatpak kill Steam failed: %s", exc)
    else:
        try:
            subprocess.run(
                ["pkill", "-u", str(os.getuid()), "-TERM", "-x", "steam"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logging.debug("pkill Steam failed: %s", exc)
    time.sleep(2.0)
    invalidate_process_cache()
    return not is_steam_running()


_STEAM_ENV_DROP = (
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONNOUSERSITE",
    "QT_QPA_PLATFORMTHEME",
    "QT_QPA_PLATFORM",
    "QT_PLUGIN_PATH",
    "QML2_IMPORT_PATH",
    "QT_QPA_PLATFORM_PLUGIN_PATH",
)


_STEAM_STABLE_SECONDS = 3.0


class SteamGamingModeError(RuntimeError):
    """Raised instead of closing Steam inside SteamOS Gaming Mode (it would end the session)."""


def _steam_launch_env() -> dict[str, str]:
    """Environment for Steam without the AppImage's bundled libraries, Python and Qt settings."""
    from .app_updater import build_clean_relaunch_env

    env = build_clean_relaunch_env()
    for key in _STEAM_ENV_DROP:
        env.pop(key, None)
    if "DISPLAY" not in env:
        env["DISPLAY"] = ":0"
    return env


def start_steam(steam_root: Path | None = None, wait_seconds: float = 20.0) -> bool:
    """Start Steam in its own session with a clean environment; return True once it is running.

    Inside Gaming Mode the session restarts Steam by itself, so nothing is launched there.
    """
    invalidate_process_cache()
    try:
        return _start_steam(steam_root, wait_seconds)
    finally:
        invalidate_process_cache()


def _start_steam(steam_root: Path | None, wait_seconds: float) -> bool:
    if is_steam_running():
        return True
    if is_gamescope_session():
        return False
    cmd = [*steam_command(steam_root or find_steam_root()), "-silent"]
    # Own systemd scope: Steam must not share home2play's cgroup, or it dies when that is cleaned up
    # (app closed, ssh/tailscale session ended).
    systemd_run = shutil.which("systemd-run")
    if systemd_run:
        cmd = [systemd_run, "--user", "--scope", "--collect", "--quiet", *cmd]
    try:
        subprocess.Popen(
            cmd,
            env=_steam_launch_env(),
            cwd=str(Path.home()),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        logging.exception("Could not launch Steam with %s", cmd)
        return False
    deadline = time.monotonic() + wait_seconds
    seen_since: float | None = None
    while time.monotonic() < deadline:
        now = time.monotonic()
        invalidate_process_cache()
        if is_steam_running():
            # The bootstrap script also matches for a moment and may exit (e.g. no display):
            # only count Steam as up once it is still running a few seconds later.
            if seen_since is None:
                seen_since = now
            elif now - seen_since >= _STEAM_STABLE_SECONDS:
                return True
        else:
            seen_since = None
        time.sleep(0.5)
    logging.warning("Steam did not appear within %.0f s after %s", wait_seconds, cmd)
    return False


def _is_same_game_entry(item: dict, exe_path: Path, start_dir: Path) -> bool:
    """Decide whether a same-named shortcut refers to the game being added.

    Two different games may share an AppName (e.g. "Launcher"); only treat a name match as
    the same game when its folder overlaps the new one or its executable is gone from a
    non-removable location (the game folder was moved/renamed).
    """
    old_exe_raw = str(item.get("Exe") or item.get("exe") or "").strip().strip('"')
    if not old_exe_raw:
        return True
    old_exe = Path(old_exe_raw)
    old_dir_raw = str(item.get("StartDir") or item.get("startdir") or "").strip().strip('"')
    old_dir = Path(old_dir_raw) if old_dir_raw else old_exe.parent
    if old_exe == exe_path or os.path.realpath(old_exe) == os.path.realpath(exe_path):
        return True  # also through a link, e.g. ~/DeckInstall -> home2play after the library moved
    old_dir, start_dir = Path(os.path.realpath(old_dir)), Path(os.path.realpath(start_dir))
    old_parent, new_parent = Path(os.path.realpath(old_exe.parent)), Path(os.path.realpath(exe_path.parent))
    for a, b in ((old_dir, start_dir), (old_parent, new_parent)):
        if a == b or a in b.parents or b in a.parents:
            return True
    removable = ("/run/media/", "/media/", "/mnt/")
    if not old_exe_raw.startswith(removable):
        try:
            if not old_exe.exists():
                return True
        except OSError:
            return False
    return False


_VDF_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _vdf_text(value: str, field: str) -> str:
    """Validate text written to binary VDF fields, rejecting ASCII control chars."""
    if _VDF_CTRL_RE.search(value):
        raise ValueError(f"Invalid control character in VDF {field}")
    return value


def add_or_update_shortcut(
    paths: SteamPaths,
    app_name: str,
    exe_path: Path,
    start_dir: Path | None = None,
    icon_path: Path | None = None,
    launch_options: str | None = None,
    enable_proton: bool = True,
    preserve_from_appid: int | None = None,
    *,
    match_existing_name: bool = True,
    keep_matching_appid: bool = False,
) -> int:
    """Add or update a Non-Steam shortcut and optionally set default Proton.

    Returns the unsigned 32-bit shortcut AppID.
    """
    from .steam_compat import get_compat_tool_map, remove_compat_tool, set_compat_tool

    app_name = _vdf_text(app_name, "AppName")
    exe_quoted = _quote_path(_vdf_text(str(exe_path), "Exe"))
    dir_quoted = _quote_path(_vdf_text(str(start_dir or exe_path.parent), "StartDir"))
    if icon_path is not None:
        _vdf_text(str(icon_path), "icon")
    if launch_options is not None:
        _vdf_text(launch_options, "LaunchOptions")
    appid_u32, appid_s32 = compute_shortcut_appid(exe_quoted, app_name)

    with _steam_transaction_lock(paths.shortcuts_vdf):
        paths.shortcuts_vdf.parent.mkdir(parents=True, exist_ok=True)
        existed_before = paths.shortcuts_vdf.is_file()
        raw_before = paths.shortcuts_vdf.read_bytes() if existed_before else None
        old_shortcuts_bytes = raw_before if (raw_before and len(raw_before) > 0) else None
        _backup_file(paths.shortcuts_vdf)

        if old_shortcuts_bytes is not None:
            data = vdf.binary_loads(old_shortcuts_bytes)
        else:
            data = {"shortcuts": {}}

        shortcuts = data.setdefault("shortcuts", {})
        if keep_matching_appid and match_existing_name:
            matching = {
                aid for item in shortcuts.values()
                if isinstance(item, dict)
                and _ci_dict_get(item, "AppName") == app_name
                and (aid := _entry_appid_u32(item)) is not None
                and _is_same_game_entry(item, exe_path, start_dir or exe_path.parent)
            }
            if len(matching) == 1 and not any(
                _entry_appid_u32(item) == appid_u32 for item in shortcuts.values() if isinstance(item, dict)
            ):
                matched_appid = next(iter(matching))
                if _other_steam_user_has_shortcut(paths, matched_appid) is False:
                    appid_u32 = matched_appid
                    appid_s32 = struct.unpack("<i", struct.pack("<I", appid_u32))[0]
            # The import can roll back the VDF files without moving another AppID's data.
            match_existing_name = False
        existing_meta: dict = {}
        stale_appids: list[int] = []
        filtered = []
        for item in shortcuts.values():
            if not isinstance(item, dict):
                continue
            item_name = str(item.get("AppName") or item.get("appname") or "")
            item_u32 = _entry_appid_u32(item)
            if item_u32 is None:
                filtered.append(item)
                continue
            if preserve_from_appid is not None and item_u32 == preserve_from_appid:
                existing_meta = dict(item)
                continue
            if item_u32 == appid_u32 or (
                match_existing_name and item_name == app_name
                and _is_same_game_entry(item, exe_path, start_dir or exe_path.parent)
            ):
                if not existing_meta:
                    existing_meta = dict(item)
                if item_u32 and item_u32 != appid_u32 and item_u32 != preserve_from_appid:
                    stale_appids.append(item_u32)
                continue
            filtered.append(item)

        resolved_icon = _vdf_text(
            str(icon_path) if icon_path is not None else str(_ci_dict_get(existing_meta, "icon", "")),
            "icon",
        )
        resolved_launch = _vdf_text(
            launch_options
            if launch_options is not None
            else str(_ci_dict_get(existing_meta, "LaunchOptions", "")),
            "LaunchOptions",
        )
        new_entry = {
            "appid": appid_s32,
            "AppName": app_name,
            "Exe": exe_quoted,
            "StartDir": dir_quoted,
            "icon": resolved_icon,
            "ShortcutPath": _ci_dict_get(existing_meta, "ShortcutPath", ""),
            "LaunchOptions": resolved_launch,
            "IsHidden": _ci_dict_get(existing_meta, "IsHidden", 0),
            "AllowDesktopConfig": _ci_dict_get(existing_meta, "AllowDesktopConfig", 1),
            "AllowOverlay": _ci_dict_get(existing_meta, "AllowOverlay", 1),
            "OpenVR": _ci_dict_get(existing_meta, "OpenVR", 0),
            "Devkit": _ci_dict_get(existing_meta, "Devkit", 0),
            "DevkitGameID": _ci_dict_get(existing_meta, "DevkitGameID", ""),
            "DevkitOverrideAppID": _ci_dict_get(existing_meta, "DevkitOverrideAppID", 0),
            "LastPlayTime": _ci_dict_get(existing_meta, "LastPlayTime", 0),
            "FlatpakAppID": _ci_dict_get(existing_meta, "FlatpakAppID", ""),
            "sortas": _ci_dict_get(existing_meta, "sortas", ""),
            "tags": _ci_dict_get(existing_meta, "tags", {}),
        }
        filtered.append(new_entry)
        data["shortcuts"] = {str(i): entry for i, entry in enumerate(filtered)}
        atomic_write_bytes(paths.shortcuts_vdf, vdf.binary_dumps(data))

        if enable_proton:
            proton_by_appid = get_compat_tool_map(paths.config_vdf)
            existing_proton = proton_by_appid.get(appid_u32)
            if not existing_proton:
                inherited_proton = ""
                if preserve_from_appid is not None:
                    inherited_proton = proton_by_appid.get(preserve_from_appid, "")
                elif stale_appids:
                    for sid in stale_appids:
                        inherited_proton = proton_by_appid.get(sid, "")
                        if inherited_proton:
                            break
                target_proton = inherited_proton or find_default_proton_name(paths.steam_root)
                try:
                    set_compat_tool(
                        paths.config_vdf,
                        appid_u32,
                        target_proton,
                    )
                except Exception:
                    if existed_before and raw_before is not None:
                        atomic_write_bytes(paths.shortcuts_vdf, raw_before)
                    else:
                        paths.shortcuts_vdf.unlink(missing_ok=True)
                    raise
        shared_stale_ids: set[int] = set()
        if stale_appids:
            other_user_appids: set[int] = set()
            unreadable_other = False
            for uid in list_steam_users(paths.steam_root):
                if uid == paths.user_id:
                    continue
                other_sv = paths.steam_root / "userdata" / uid / "config" / "shortcuts.vdf"
                if other_sv.is_file():
                    try:
                        other_user_appids.update(e.appid_u32 for e in load_shortcuts(other_sv, strict=True))
                    except (OSError, ValueError):
                        unreadable_other = True
                        break
            if unreadable_other:
                shared_stale_ids = set(stale_appids)
            else:
                shared_stale_ids = {old_id for old_id in stale_appids if old_id in other_user_appids}

        if preserve_from_appid is None and stale_appids:
            new_compat = paths.compatdata_dir / str(appid_u32)
            for old_id in stale_appids:
                old_compat = paths.compatdata_dir / str(old_id)
                used_by_other = old_id in shared_stale_ids
                if new_compat.is_symlink() and not new_compat.exists():
                    try:
                        new_compat.unlink(missing_ok=True)
                    except OSError:
                        pass
                if not (new_compat.exists() or new_compat.is_symlink()):
                    if old_compat.is_symlink():
                        try:
                            link_target = os.readlink(old_compat)
                            new_compat.parent.mkdir(parents=True, exist_ok=True)
                            new_compat.symlink_to(link_target)
                            if not used_by_other:
                                old_compat.unlink(missing_ok=True)
                        except OSError:
                            logging.warning("Failed migrating compatdata symlink %s -> %s", old_id, appid_u32)
                    elif old_compat.is_dir():
                        try:
                            new_compat.parent.mkdir(parents=True, exist_ok=True)
                            if used_by_other:
                                shutil.copytree(old_compat, new_compat, symlinks=True)
                            else:
                                shutil.move(str(old_compat), str(new_compat))
                        except OSError:
                            logging.warning("Failed migrating compatdata %s -> %s", old_id, appid_u32)
                if paths.grid_dir.is_dir():
                    old_prefix = str(old_id)
                    for art_file in paths.grid_dir.iterdir():
                        if not art_file.is_symlink() and art_file.is_file() and art_file.name.startswith(old_prefix):
                            suffix = art_file.name[len(old_prefix) :]
                            if suffix and suffix[0] not in ("p", "_", "."):
                                continue
                            dest_art = paths.grid_dir / f"{appid_u32}{suffix}"
                            if not dest_art.exists():
                                try:
                                    shutil.move(str(art_file), str(dest_art))
                                except OSError as exc:
                                    logging.debug(
                                        "Could not migrate grid artwork %s -> %s: %s", art_file, dest_art, exc
                                    )
        for stale_id in stale_appids:
            if stale_id not in shared_stale_ids:
                try:
                    remove_compat_tool(paths.config_vdf, stale_id)
                except Exception as exc:
                    logging.debug("Could not remove stale compat tool for %s: %s", stale_id, exc)

    return appid_u32


class LaunchOptionsConflictError(RuntimeError):
    """Raised when Steam's LaunchOptions changed since a queued edit was created."""


def update_shortcut_launch_options(
    paths: SteamPaths,
    appid_u32: int,
    launch_options: str,
    *,
    expected_launch_options: str | None = None,
) -> bool:
    """Update only LaunchOptions on an existing shortcut without altering AppID or metadata."""
    launch_options = _vdf_text(launch_options, "LaunchOptions")
    with _steam_transaction_lock(paths.shortcuts_vdf):
        if not paths.shortcuts_vdf.is_file() or paths.shortcuts_vdf.stat().st_size == 0:
            return False
        data = vdf.binary_loads(paths.shortcuts_vdf.read_bytes())
        shortcuts = data.get("shortcuts", {})
        updated = False
        for item in shortcuts.values():
            if not isinstance(item, dict):
                continue
            item_u32 = _entry_appid_u32(item)
            if item_u32 is not None and item_u32 == appid_u32:
                if expected_launch_options is not None:
                    cur = str(_ci_dict_get(item, "LaunchOptions", "") or "")
                    if cur != expected_launch_options and cur != launch_options:
                        raise LaunchOptionsConflictError(
                            f"Launch options for shortcut {appid_u32} changed in Steam since this edit was queued"
                        )
                _ci_dict_set_unique(item, "LaunchOptions", launch_options)
                updated = True
                break
        if not updated:
            return False
        _backup_file(paths.shortcuts_vdf)
        atomic_write_bytes(paths.shortcuts_vdf, vdf.binary_dumps(data))
        return True


def update_shortcut_paths(
    paths: SteamPaths,
    appid_u32: int,
    exe_path: Path,
    start_dir: Path,
    *,
    expected_exe: str,
    allow_existing_old: bool = False,
) -> bool:
    """Point an existing shortcut at a new exe/StartDir keeping its AppID (artwork, compatdata, playtime)."""
    with _steam_transaction_lock(paths.shortcuts_vdf):
        if paths.shortcuts_vdf.is_symlink() or not paths.shortcuts_vdf.is_file():
            return False
        if not exe_path.is_absolute() or not exe_path.is_file() or not start_dir.is_dir():
            raise ValueError(f"Shortcut destination unavailable: {exe_path}")
        data = vdf.binary_loads(paths.shortcuts_vdf.read_bytes())
        matches = [
            item for item in data.get("shortcuts", {}).values()
            if isinstance(item, dict) and _entry_appid_u32(item) == appid_u32
        ]
        if len(matches) != 1:
            return False
        item = matches[0]
        exe_key = "Exe" if "Exe" in item else "exe"
        current = _strip_vdf_quotes(str(item.get(exe_key) or ""))
        if current == str(exe_path):
            return True
        old = Path(current)
        if current != _strip_vdf_quotes(expected_exe) or not old.is_absolute():
            raise ValueError(f"Shortcut target changed or is available again: {current}")
        if not allow_existing_old and (old.exists() or old.is_symlink()):
            raise ValueError(f"Shortcut target changed or is available again: {current}")
        start_key = "startdir" if "startdir" in item and "StartDir" not in item else "StartDir"
        raw_id = _parse_appid_u32(item.get("appid", 0))
        if not raw_id:
            item["appid"] = appid_u32 - (1 << 32) if appid_u32 >= 0x80000000 else appid_u32
        item[exe_key] = _quote_path(_vdf_text(str(exe_path), "Exe"))
        item[start_key] = _quote_path(_vdf_text(str(start_dir), "StartDir"))
        _backup_file(paths.shortcuts_vdf)
        atomic_write_bytes(paths.shortcuts_vdf, vdf.binary_dumps(data))
        return True


def _other_steam_user_has_shortcut(paths: SteamPaths, appid_u32: int) -> bool | None:
    """Return True if another Steam user has appid_u32, False if confirmed absent, None if unreadable."""
    for uid in list_steam_users(paths.steam_root):
        if uid == paths.user_id:
            continue
        other_sv = paths.steam_root / "userdata" / uid / "config" / "shortcuts.vdf"
        if not other_sv.is_file():
            continue
        try:
            entries = load_shortcuts(other_sv, strict=True)
        except ValueError:
            return None
        if any(e.appid_u32 == appid_u32 for e in entries):
            return True
    return False


def remove_shortcut(paths: SteamPaths, appid_u32: int) -> bool:
    """Remove a Non-Steam shortcut by its unsigned 32-bit AppID."""
    from .steam_compat import remove_compat_tool

    with _steam_transaction_lock(paths.shortcuts_vdf):
        if not paths.shortcuts_vdf.is_file():
            return False
        old_shortcuts_bytes = paths.shortcuts_vdf.read_bytes()
        _backup_file(paths.shortcuts_vdf)
        data = vdf.binary_loads(old_shortcuts_bytes)
        shortcuts = data.get("shortcuts", {})
        kept = []
        removed = False
        for item in shortcuts.values():
            if not isinstance(item, dict):
                continue
            item_u32 = _entry_appid_u32(item)
            if item_u32 is not None and item_u32 == appid_u32:
                removed = True
                continue
            kept.append(item)
        if not removed:
            return False
        data["shortcuts"] = {str(i): entry for i, entry in enumerate(kept)}
        atomic_write_bytes(paths.shortcuts_vdf, vdf.binary_dumps(data))
        try:
            if _other_steam_user_has_shortcut(paths, appid_u32) is False:
                remove_compat_tool(paths.config_vdf, appid_u32)
        except Exception:
            atomic_write_bytes(paths.shortcuts_vdf, old_shortcuts_bytes)
            raise
        return True
