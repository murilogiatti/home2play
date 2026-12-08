"""External Wine prefixes, save backups, and prefix symlinks."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import stat
import tempfile
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import vdf

from .app_paths import saves_dir
from .fsutil import atomic_write_text, file_identity, file_sha256, needs_zip64, open_regular_fd
from .game_root import infer_game_root_from_exe
from .manifest import read_manifest_fields
from .scanner import clean_game_name, detect_steam_appid
from .steam_compat import get_compat_tool_map
from .steam_paths import SteamPaths, list_steam_users, read_library_paths
from .steam_vdf import ShortcutEntry, _backup_file, _strip_vdf_quotes, load_shortcuts

if TYPE_CHECKING:
    from .cleanup import CleanupCandidate


# Newest save snapshots kept per game and full saves-*.zip backups kept by cleanup.
SNAPSHOT_KEEP_DEFAULT = 3


_PREFIX_SKIP_DIRS = {
    "microsoft",
    "temp",
    "dxvk",
    "nvidia",
    "amd",
    "d3dscache",
    ".sentry-native",
    "crashes",
    "crashreportclient",
    "cache",
    "shadercache",
    "gpucache",
    "code cache",
    "webcache",
    "telemetry",
    "logs",
    "cef",
    "crashdumps",
}
_PREFIX_SKIP_FILES = {"steam_autocloud.vdf", "player.log", "player-prev.log"}
_PREFIX_REL_DIRS = (
    Path("Documents"),
    Path("Saved Games"),
    Path("Desktop"),
    Path("AppData") / "Local",
    Path("AppData") / "LocalLow",
    Path("AppData") / "Roaming",
)


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", clean_game_name(name).lower())


def external_prefix_roots(include_configured: bool = True) -> list[Path]:
    """Return candidate directories where Hydra, Heroic, Lutris, Bottles, and UMU store prefixes.

    The usual locations plus, with include_configured, the ones each launcher's settings point to
    (custom prefix folders). Those can be broad (the parent of a per-game prefix), so they are
    only for finding a game's prefix by name, never for listing prefixes to delete.
    """
    from .launcher_scan import configured_prefix_roots

    home = Path.home()
    roots = [
        home / ".config" / "hydralauncher" / "wine-prefixes",
        home / ".config" / "hydralauncher" / "umu",
        home / "Games" / "Heroic" / "Prefixes",
        # Heroic before defaultWinePrefixDir: per-game prefixes went inside Prefixes/default/<title>.
        home / "Games" / "Heroic" / "Prefixes" / "default",
        home / ".config" / "heroic" / "Prefixes",
        home / ".var" / "app" / "com.heroicgameslauncher.hgl" / "config" / "heroic" / "Prefixes",
        home / "Games" / "lutris",
        home / ".local" / "share" / "lutris" / "prefixes",
        home / ".var" / "app" / "net.lutris.Lutris" / "data" / "lutris" / "prefixes",
        home / ".local" / "share" / "bottles" / "bottles",
        home / ".var" / "app" / "com.usebottles.bottles" / "data" / "bottles" / "bottles",
        home / ".local" / "share" / "umu",
        home / "Games" / "Prefixes",
        home / "Prefixes",
    ]
    if not include_configured:
        return roots
    try:
        extra = configured_prefix_roots(home)
    except Exception:  # a broken launcher config must never break the prefix search
        extra = []
    return list(dict.fromkeys([*roots, *extra]))


def _prefix_users_dir(prefix_dir: Path) -> Path | None:
    try:
        base_resolved = prefix_dir.resolve()
    except OSError:
        return None
    for rel in (Path("pfx") / "drive_c" / "users", Path("drive_c") / "users"):
        if not _safe_parents_within(prefix_dir, base_resolved, rel.parts):
            continue
        candidate = prefix_dir / rel
        if candidate.is_dir():
            return candidate
    return None


def find_external_prefixes(
    game_name: str,
    steam_appid: int | None = None,
    search_roots: list[Path] | None = None,
) -> list[Path]:
    """Find Wine/UMU/Heroic/Lutris/Bottles prefix directories matching game_name or steam_appid."""
    key = _norm_key(game_name)
    appid_names = {str(steam_appid), f"umu-{steam_appid}"} if steam_appid else set()
    found: list[Path] = []
    seen: set[Path] = set()
    for root in search_roots or external_prefix_roots():
        if not root.is_dir():
            continue
        try:
            children = list(root.iterdir())
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not child.is_dir() or child.name.startswith("."):
                continue
            matched = (child.name in appid_names) or (bool(key) and _norm_key(child.name) == key)
            if not matched or _prefix_users_dir(child) is None:
                continue
            try:
                resolved = child.resolve()
            except OSError:
                continue
            if resolved not in seen:
                seen.add(resolved)
                found.append(child)
    return found


def _raise_oserror(exc: OSError) -> None:
    raise exc


_NON_SAVE_USER_DIRS = {"public", "default", "default user", "all users"}


def _iter_prefix_save_pairs(
    src_users: Path,
    dst_users: Path,
    *,
    preserve_user_dirs: bool = False,
    raise_on_error: bool = False,
):
    """Yield (src_file, dst_file) for user saves across steamuser/deck/Public."""
    try:
        user_dirs = [
            d
            for d in src_users.iterdir()
            if not d.is_symlink() and d.is_dir() and d.name.lower() not in {"default", "default user", "all users"}
        ]
    except OSError:
        if raise_on_error:
            raise
        return
    onerror = _raise_oserror if raise_on_error else None
    non_public_count = sum(1 for d in user_dirs if d.name.lower() not in _NON_SAVE_USER_DIRS)
    for user_dir in user_dirs:
        if user_dir.name.lower() == "public":
            target_user = user_dir.name if preserve_user_dirs else "Public"
            mappings = [(user_dir / "Documents", dst_users / target_user / "Documents")]
        else:
            if preserve_user_dirs or non_public_count > 1:
                target_user = user_dir.name
            else:
                target_user = "steamuser"
            mappings = [
                (user_dir / rel, dst_users / target_user / rel)
                for rel in _PREFIX_REL_DIRS
            ]
        for src_root, dst_root in mappings:
            if src_root.is_symlink() or not src_root.is_dir():
                continue
            for dirpath, dirnames, filenames in os.walk(
                src_root, followlinks=False, onerror=onerror
            ):
                dirnames[:] = [d for d in dirnames if d.lower() not in _PREFIX_SKIP_DIRS]
                cur = Path(dirpath)
                rel_dir = cur.relative_to(src_root)
                for fname in filenames:
                    if fname.lower() in _PREFIX_SKIP_FILES or fname.lower().endswith(".deckinstall.bak"):
                        continue
                    src_file = cur / fname
                    if src_file.is_symlink() or not src_file.is_file():
                        continue
                    yield src_file, dst_root / rel_dir / fname


def _iter_programdata_save_pairs(
    src_progdata: Path,
    dst_progdata: Path,
    *,
    raise_on_error: bool = False,
):
    """Yield (src_file, dst_file) for non-system ProgramData save files."""
    if src_progdata.is_symlink() or not src_progdata.is_dir():
        return
    onerror = _raise_oserror if raise_on_error else None
    for dirpath, dirnames, filenames in os.walk(
        src_progdata, followlinks=False, onerror=onerror
    ):
        dirnames[:] = [d for d in dirnames if d.lower() not in _PROGRAMDATA_SKIP_DIRS]
        cur = Path(dirpath)
        rel_dir = cur.relative_to(src_progdata)
        for fname in filenames:
            src_file = cur / fname
            if src_file.is_symlink() or not src_file.is_file():
                continue
            yield src_file, dst_progdata / rel_dir / fname


def _copy_save_pair_if_newer(
    src_file: Path,
    dst_file: Path,
    dst_root: Path,
    dst_root_resolved: Path,
    errors: list[str],
) -> int:
    try:
        if dst_file.is_symlink():
            return 0
        try:
            rel_parent = dst_file.parent.relative_to(dst_root)
        except ValueError:
            return 0
        if rel_parent.parts and not _safe_parents_within(
            dst_root, dst_root_resolved, rel_parent.parts
        ):
            return 0
        if dst_file.exists() and dst_file.stat().st_mtime >= src_file.stat().st_mtime:
            return 0
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        if not dst_file.parent.resolve().is_relative_to(dst_root_resolved):
            return 0
        if dst_file.exists() and (
            dst_file.stat().st_size != src_file.stat().st_size
            or file_sha256(dst_file) != file_sha256(src_file)
        ):
            # On-disk name shared with earlier releases.
            _backup_file(dst_file, keep=3, backup_dir=dst_root_resolved / ".deckinstall_bak")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dst_file.name}.", suffix=".tmp", dir=str(dst_file.parent)
        )
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copy2(src_file, tmp_path, follow_symlinks=False)
            os.replace(tmp_path, dst_file)
        except Exception:
            try:
                tmp_path.unlink()
            except OSError:
                pass
            raise
        return 1
    except OSError as exc:
        logging.warning("Falha ao importar save %s -> %s: %s", src_file, dst_file, exc)
        errors.append(f"{src_file.name}: {exc}")
        return 0


def _resolve_prefix_drive_c_layout(
    prefix_dir: Path,
    trusted_targets: set[Path] | None = None,
) -> tuple[Path, Path, tuple[str, ...]] | None:
    """Resolve (real_prefix_root, root_resolved, pfx_rel_parts) handling compatdata symlinks and pfx -> . links."""
    target_prefix = prefix_dir
    if target_prefix.is_symlink():
        try:
            real = target_prefix.resolve()
        except OSError:
            return None
        if not real.is_dir():
            return None
        # Only follow an outer prefix symlink when it points to a known prefix or holds Wine prefix dirs.
        is_trusted = (
            (trusted_targets is not None and real in trusted_targets)
            or (real / "drive_c").is_dir()
            or ((real / "pfx").is_dir() and not (real / "pfx").is_symlink() and (real / "pfx" / "drive_c").is_dir())
        )
        if not is_trusted:
            return None
        target_prefix = real
    elif not target_prefix.is_dir():
        return None
    try:
        root_resolved = target_prefix.resolve()
    except OSError:
        return None
    pfx = target_prefix / "pfx"
    if pfx.is_symlink():
        try:
            # home2play links pfx -> . so Steam Proton sees drive_c directly inside Prefixes/<uid>.
            if pfx.resolve() == root_resolved:
                return target_prefix, root_resolved, ("drive_c",)
        except OSError as exc:
            logging.debug("Could not resolve prefix symlink %s: %s", pfx, exc)
        return None
    if (pfx / "drive_c").is_dir() or pfx.is_dir():
        return target_prefix, root_resolved, ("pfx", "drive_c")
    return target_prefix, root_resolved, ("drive_c",)


def import_external_prefix_saves(
    paths: SteamPaths,
    shortcut_appid_u32: int,
    game_name: str,
    steam_appid: int | None = None,
    search_roots: list[Path] | None = None,
) -> int:
    """Import newer/missing save files from Hydra, Heroic, Lutris, Bottles, or UMU prefixes."""
    prefixes = find_external_prefixes(
        game_name=game_name,
        steam_appid=steam_appid,
        search_roots=search_roots,
    )
    if not prefixes:
        return 0
    paths.compatdata_dir.mkdir(parents=True, exist_ok=True)
    compat_dir = paths.compatdata_dir / str(shortcut_appid_u32)
    layout = _resolve_prefix_drive_c_layout(compat_dir)
    if layout is not None:
        target_root, target_root_resolved, pfx_rel = layout
    elif compat_dir.exists() or compat_dir.is_symlink():
        raise OSError(f"Unsafe compatdata users path for {shortcut_appid_u32}")
    else:
        target_root = paths.compatdata_dir
        target_root_resolved = paths.compatdata_dir.resolve()
        pfx_rel = (str(shortcut_appid_u32), "pfx", "drive_c")
    if not _safe_parents_within(target_root, target_root_resolved, (*pfx_rel, "users")):
        raise OSError(f"Unsafe compatdata users path for {shortcut_appid_u32}")
    dst_drive_c = target_root.joinpath(*pfx_rel)
    dst_users = dst_drive_c / "users"
    dst_users.mkdir(parents=True, exist_ok=True)
    dst_users_resolved = dst_users.resolve()
    if not dst_users_resolved.is_relative_to(target_root_resolved):
        raise OSError(f"Resolved users path escapes compatdata: {dst_users_resolved}")
    dst_progdata = dst_drive_c / "ProgramData"
    copied = 0
    errors: list[str] = []
    for prefix_dir in prefixes:
        src_users = _prefix_users_dir(prefix_dir)
        if src_users is not None:
            try:
                for src_file, dst_file in _iter_prefix_save_pairs(
                    src_users, dst_users, raise_on_error=True
                ):
                    copied += _copy_save_pair_if_newer(
                        src_file, dst_file, dst_users, dst_users_resolved, errors
                    )
            except OSError as exc:
                errors.append(f"{src_users}: {exc}")
        src_progdata = _prefix_programdata_dir(prefix_dir)
        if src_progdata is not None:
            if not _safe_parents_within(target_root, target_root_resolved, (*pfx_rel, "ProgramData")):
                raise OSError(f"Unsafe compatdata ProgramData path for {shortcut_appid_u32}")
            dst_progdata.mkdir(parents=True, exist_ok=True)
            dst_progdata_resolved = dst_progdata.resolve()
            if not dst_progdata_resolved.is_relative_to(target_root_resolved):
                raise OSError(f"Resolved ProgramData path escapes compatdata: {dst_progdata_resolved}")
            try:
                for src_file, dst_file in _iter_programdata_save_pairs(
                    src_progdata, dst_progdata, raise_on_error=True
                ):
                    copied += _copy_save_pair_if_newer(
                        src_file, dst_file, dst_progdata, dst_progdata_resolved, errors
                    )
            except OSError as exc:
                errors.append(f"{src_progdata}: {exc}")
    if errors:
        raise RuntimeError(f"Falha ao importar {len(errors)} save(s): {errors[0]}")
    return copied


_PROGRAMDATA_SKIP_DIRS = {
    "microsoft",
    "package cache",
    "packages",
    "usoshared",
    "ssh",
    "temp",
    "nvidia",
    "amd",
}


def _prefix_programdata_dir(prefix_dir: Path) -> Path | None:
    try:
        base_resolved = prefix_dir.resolve()
    except OSError:
        return None
    for rel in (Path("pfx") / "drive_c" / "ProgramData", Path("drive_c") / "ProgramData"):
        if not _safe_parents_within(prefix_dir, base_resolved, rel.parts):
            continue
        cand = prefix_dir / rel
        if cand.is_dir():
            return cand
    return None


_DRIVE_C_SYSTEM_DIRS = {
    "windows",
    "program files",
    "program files (x86)",
    "users",
    "programdata",
    "vr",
}


_PROGRAM_FILES_SYSTEM_DIRS = {
    "common files",
    "internet explorer",
    "windows media player",
    "windows nt",
    "microsoft.net",
    "microsoft",
    "microsoft sdks",
    "reference assemblies",
    "msbuild",
    "dotnet",
    "uninstall information",
    "windows defender",
    "windows mail",
    "windows photo viewer",
    "windows portable devices",
}

_LIKELY_SAVE_SUFFIXES = (".sav", ".save", ".dat", ".slot", ".profile", ".srm", ".state")
_LIKELY_SAVE_DIR_HINTS = ("save", "userdata", "profile")


def _is_likely_program_files_save(rel_parts: tuple[str, ...]) -> bool:
    """True when a file under Program Files looks like a game save rather than runtime/installer files."""
    if not rel_parts:
        return False
    fname = rel_parts[-1].lower()
    if fname.endswith(_LIKELY_SAVE_SUFFIXES) or fname.startswith("save"):
        return True
    return any(
        any(hint in part.lower() for hint in _LIKELY_SAVE_DIR_HINTS)
        for part in rel_parts[:-1]
    )


def _prefix_has_unconventional_saves(prefix_dir: Path, src_users: Path | None = None) -> bool:
    """Return True if drive_c contains non-symlink files outside standard Windows user/system dirs."""
    users_dir = src_users if src_users is not None else _prefix_users_dir(prefix_dir)
    if users_dir is None:
        return True
    drive_c = users_dir.parent
    if drive_c.is_symlink() or not drive_c.is_dir():
        return True
    try:
        for sub in drive_c.iterdir():
            if sub.is_symlink():
                continue
            # Regular files directly under drive_c (e.g. C:\save.dat) may be saves.
            if sub.is_file():
                return True
            if not sub.is_dir():
                continue
            low = sub.name.lower()
            if low in ("program files", "program files (x86)"):
                # Games or Steam installed inside Program Files may store portable saves there.
                for pf_child in sub.iterdir():
                    if pf_child.is_symlink():
                        continue
                    if pf_child.is_file():
                        return True
                    if pf_child.is_dir() and pf_child.name.lower() not in _PROGRAM_FILES_SYSTEM_DIRS:
                        for dirpath, _, filenames in os.walk(pf_child, followlinks=False, onerror=_raise_oserror):
                            cur = Path(dirpath)
                            for fname in filenames:
                                fp = cur / fname
                                if not fp.is_symlink() and fp.is_file():
                                    if _is_likely_program_files_save(fp.relative_to(pf_child).parts):
                                        return True
                continue
            if low in _DRIVE_C_SYSTEM_DIRS:
                continue
            for dirpath, _, filenames in os.walk(sub, followlinks=False, onerror=_raise_oserror):
                cur = Path(dirpath)
                for fname in filenames:
                    fp = cur / fname
                    if not fp.is_symlink() and fp.is_file():
                        return True
    except OSError:
        return True
    return False


_GENERIC_GAME_HINT_DIRS = _PREFIX_SKIP_DIRS | {
    "unrealengine",
    "unity",
    "gse saves",
    "steam",
    "valve",
    "vulkan",
    "goldberg steamemu saves",
    "empress",
    "rune",
    "codex",
    "saved",
    "config",
    "default",
}


def _infer_prefix_game_name(prefix_dir: Path) -> str:
    """Best-effort inference of the game name from save/AppData folders inside a Wine prefix."""
    src_users = _prefix_users_dir(prefix_dir)
    if src_users is None:
        return ""
    try:
        user_dirs = [d for d in src_users.iterdir() if d.is_dir() and d.name.lower() != "public"]
    except OSError:
        return ""
    for user_dir in user_dirs:
        candidates_roots = [
            (user_dir / "Documents" / "My Games", False),
            (user_dir / "Saved Games", False),
            (user_dir / "AppData" / "LocalLow", True),
            (user_dir / "AppData" / "Local", False),
            (user_dir / "AppData" / "Roaming", False),
        ]
        for root_dir, check_sub in candidates_roots:
            if not root_dir.is_dir():
                continue
            try:
                subdirs = sorted(
                    d for d in root_dir.iterdir()
                    if d.is_dir() and not d.name.startswith(".") and d.name.lower() not in _GENERIC_GAME_HINT_DIRS
                )
            except OSError:
                continue
            for sd in subdirs:
                if check_sub:
                    try:
                        inner = sorted(
                            c
                            for c in sd.iterdir()
                            if c.is_dir()
                            and not c.name.startswith(".")
                            and c.name.lower() not in _GENERIC_GAME_HINT_DIRS
                        )
                    except OSError:
                        inner = []
                    if inner:
                        for inn in inner:
                            if any(p.is_file() for p in inn.rglob("*")):
                                return inn.name
                if any(p.is_file() for p in sd.rglob("*")):
                    return sd.name
    return ""




def _entry_steam_appid(entry: ShortcutEntry) -> int | None:
    start_str = _strip_vdf_quotes(entry.start_dir)
    if start_str:
        sa = detect_steam_appid(Path(start_str))
        if sa:
            return sa
    exe_str = _strip_vdf_quotes(entry.exe)
    if exe_str:
        exe_path = Path(exe_str)
        sa = detect_steam_appid(exe_path.parent)
        if sa:
            return sa
        try:
            return detect_steam_appid(infer_game_root_from_exe(exe_path))
        except Exception as exc:
            logging.debug("Could not infer Steam AppID from %s: %s", exe_path, exc)
    return None


def _add_manifest_prefix(manifest: Path, out: set[Path]) -> None:
    """Add the prefix recorded in a v1/v2 game manifest to out (best effort)."""
    fields = read_manifest_fields(manifest)
    if fields is None:
        return
    try:
        out.add(Path(fields["prefix_dir"]).resolve())
    except OSError as exc:
        logging.debug("Could not resolve manifest prefix %s: %s", fields["prefix_dir"], exc)


def _installed_steam_appids(steam_root: Path) -> set[int]:
    """Return installed Steam AppIDs from appmanifest_*.acf and libraryfolders.vdf apps entries."""
    appids: set[int] = {0, 228980, 1070560, 1391110, 1493710, 1628350, 1887720}
    for lib_vdf in (
        steam_root / "steamapps" / "libraryfolders.vdf",
        steam_root / "config" / "libraryfolders.vdf",
    ):
        if not lib_vdf.is_file():
            continue
        try:
            data = vdf.loads(lib_vdf.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        folders = data.get("libraryfolders") or data.get("LibraryFolders") or {}
        if not isinstance(folders, dict):
            continue
        for entry in folders.values():
            if not isinstance(entry, dict):
                continue
            apps = entry.get("apps")
            if not isinstance(apps, dict):
                continue
            for app_k in apps:
                key_str = str(app_k).strip()
                if key_str.isascii() and key_str.isdigit():
                    appids.add(int(key_str))
    steamapps_dirs = [steam_root / "steamapps"]
    steamapps_dirs.extend(lib / "steamapps" for lib in read_library_paths(steam_root))
    for sa in steamapps_dirs:
        if not sa.is_dir():
            continue
        for acf in sa.glob("appmanifest_*.acf"):
            stem_id = acf.stem.removeprefix("appmanifest_")
            if stem_id.isascii() and stem_id.isdigit():
                appids.add(int(stem_id))
    return appids


def _is_prefix_referenced_by_shortcuts(
    prefix_resolved: Path, entries: list[ShortcutEntry]
) -> bool:
    """Return True if any shortcut exe, start_dir, icon, or launch_options points inside prefix_resolved."""
    prefix_str = str(prefix_resolved)
    home_str = str(Path.home())
    for entry in entries:
        lo_expanded = entry.launch_options.replace("$HOME", home_str).replace("${HOME}", home_str)
        if prefix_str and (prefix_str in entry.launch_options or prefix_str in lo_expanded):
            return True
        try:
            for tok in shlex.split(lo_expanded):
                val = tok.split("=", 1)[1] if ("=" in tok and not tok.startswith("-")) else tok
                if val.startswith("~"):
                    val = os.path.expanduser(val)
                if val.startswith("/"):
                    try:
                        rp = Path(val).resolve()
                        if rp == prefix_resolved or rp.is_relative_to(prefix_resolved):
                            return True
                    except OSError:
                        pass
        except ValueError:
            pass
        for raw in (entry.exe, entry.start_dir, entry.icon):
            cleaned = _strip_vdf_quotes(raw)
            if not cleaned:
                continue
            try:
                p = Path(cleaned).resolve()
                if p == prefix_resolved or p.is_relative_to(prefix_resolved):
                    return True
            except OSError:
                continue
    return False


def _active_compat_tools(config_vdf: Path, active_appids: set[int]) -> set[str]:
    """Return compatibility tool names currently mapped to active games/shortcuts."""
    return {
        tname
        for appid, tname in get_compat_tool_map(config_vdf).items()
        if appid in active_appids and tname
    }


def _all_user_shortcuts(
    paths: SteamPaths,
    *,
    strict: bool = False,
) -> tuple[list[ShortcutEntry], list[ShortcutEntry]]:
    """Return (current_user_entries, deduplicated_all_user_entries) for Steam shortcuts."""
    current_entries = load_shortcuts(paths.shortcuts_vdf, strict=strict)
    all_users = list_steam_users(paths.steam_root)
    all_user_entries: list[ShortcutEntry] = list(current_entries)
    if all_users:
        seen_entry_keys = {
            (e.appid_u32, e.exe, e.start_dir, e.icon, e.launch_options)
            for e in current_entries
        }
        for uid in all_users:
            sv = paths.steam_root / "userdata" / uid / "config" / "shortcuts.vdf"
            for e in load_shortcuts(sv, strict=strict):
                key = (e.appid_u32, e.exe, e.start_dir, e.icon, e.launch_options)
                if key not in seen_entry_keys:
                    all_user_entries.append(e)
                    seen_entry_keys.add(key)
    return current_entries, all_user_entries


_RESTORE_MAX_FILE_BYTES = 512 * 1024 * 1024
_RESTORE_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024
_MANIFEST_MAX_BYTES = 4 * 1024 * 1024
_RESTORE_MAX_ENTRIES = 20_000


def _reserve_unique_backup_zip(out_dir: Path, stamp: str) -> Path:
    """Atomically reserve a unique destination path for the backup ZIP."""
    candidates = [out_dir / f"saves-{stamp}.zip"] + [
        out_dir / f"saves-{stamp}-{idx}.zip" for idx in range(1, 1000)
    ]
    for cand in candidates:
        try:
            fd = os.open(str(cand), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            os.close(fd)
            return cand
        except FileExistsError:
            continue
    cand = out_dir / f"saves-{stamp}-{int(time.time() * 1000)}-{os.getpid()}.zip"
    fd = os.open(str(cand), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    os.close(fd)
    return cand


def _write_prefix_saves_to_zip(
    zf: zipfile.ZipFile,
    prefix_dir: Path,
    key_prefix: str,
    files_backed: int,
    total_uncompressed: int,
) -> tuple[int, int, int]:
    """Write saves from a single Wine/Proton prefix into zf; return (game_files, files_backed, total_uncompressed)."""
    game_files = 0

    def _add_save_pairs(pairs: list[tuple[Path, Path]], dummy_base: Path, subfolder: str) -> None:
        nonlocal game_files, files_backed, total_uncompressed
        for src_file, dst_rel in pairs:
            fsize = src_file.stat().st_size
            if fsize == 0:
                continue
            if files_backed + 1 >= _RESTORE_MAX_ENTRIES:
                raise RuntimeError(f"Backup exceeds maximum entry count ({_RESTORE_MAX_ENTRIES})")
            if fsize > _RESTORE_MAX_FILE_BYTES or total_uncompressed + fsize > _RESTORE_MAX_TOTAL_BYTES:
                raise RuntimeError(f"Backup size limit exceeded on {src_file.name}")
            rel = dst_rel.relative_to(dummy_base)
            arcname = f"{key_prefix}/{subfolder}/{rel.as_posix()}"
            sfd = os.open(str(src_file), os.O_RDONLY | os.O_NOFOLLOW)
            copied = 0
            with os.fdopen(sfd, "rb") as sfh, zf.open(arcname, "w", force_zip64=needs_zip64(fsize)) as zout:
                while chunk := sfh.read(65536):
                    copied += len(chunk)
                    total_uncompressed += len(chunk)
                    if copied > _RESTORE_MAX_FILE_BYTES or total_uncompressed > _RESTORE_MAX_TOTAL_BYTES:
                        raise RuntimeError(f"Backup size limit exceeded on {src_file.name}")
                    zout.write(chunk)
            game_files += 1
            files_backed += 1

    src_users = _prefix_users_dir(prefix_dir)
    if src_users is not None:
        dummy_dst = prefix_dir / "__bak_rel__"
        _add_save_pairs(
            _iter_prefix_save_pairs(src_users, dummy_dst, preserve_user_dirs=True, raise_on_error=True),
            dummy_dst,
            "users",
        )
    src_progdata = _prefix_programdata_dir(prefix_dir)
    if src_progdata is not None:
        dummy_pd = prefix_dir / "__bak_pd_rel__"
        _add_save_pairs(
            _iter_programdata_save_pairs(src_progdata, dummy_pd, raise_on_error=True),
            dummy_pd,
            "ProgramData",
        )
    return game_files, files_backed, total_uncompressed


def backup_prefix_candidates_to_zip(
    candidates: list[CleanupCandidate],
    dest_root: Path | None = None,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[Path, int, int]:
    """Create a ZIP backup of saves found inside the given cleanup prefix candidates."""
    root = dest_root or (saves_dir() / "backups")
    root.mkdir(parents=True, exist_ok=True)
    zip_path = _reserve_unique_backup_zip(root, "prefix-cleanup-backup")
    manifest: dict[str, str] = {}
    games_count = 0
    files_count = 0
    total_uncompressed = 0

    fd, tmp_name = tempfile.mkstemp(prefix=".saves-", suffix=".zip.tmp", dir=str(root))
    os.close(fd)
    tmp_zip = Path(tmp_name)
    try:
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for cand in candidates:
                if cancelled is not None and cancelled():
                    raise InterruptedError("cancelled")
                if not cand.path.is_dir():
                    continue
                slug_base = re.sub(r"[^a-zA-Z0-9._-]+", "-", cand.label).strip("-") or "prefix"
                key = slug_base
                idx = 2
                while key in manifest:
                    key = f"{slug_base}-{idx}"
                    idx += 1
                game_files, files_count, total_uncompressed = _write_prefix_saves_to_zip(
                    zf, cand.path, key, files_count, total_uncompressed
                )
                if game_files > 0:
                    manifest[key] = cand.label
                    games_count += 1
            zf.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False))
        os.replace(tmp_zip, zip_path)
    except Exception:
        for p in (tmp_zip, zip_path):
            try:
                if p.exists() and p.stat().st_size == 0:
                    p.unlink()
            except OSError:
                pass
        try:
            tmp_zip.unlink()
        except OSError:
            pass
        raise
    return zip_path, games_count, files_count


# Save restores write data, never programs: these are refused in every restored archive section.
_RESTORE_BLOCKED_SUFFIXES = (
    ".exe", ".dll", ".bat", ".cmd", ".com", ".scr", ".pif", ".cpl", ".msi", ".lnk", ".vbs", ".vbe",
    ".ps1", ".ps1xml", ".psm1", ".psd1", ".js", ".jse", ".wsf", ".wsh", ".hta", ".asi", ".reg", ".inf",
    ".url", ".jar", ".so", ".dylib", ".sh", ".bash", ".zsh", ".fish", ".command", ".desktop", ".appimage",
    ".py", ".pyc", ".pyd", ".rpy", ".rpyc", ".asar", ".node", ".ocx", ".ax", ".drv", ".sys", ".acm",
    ".tlb", ".lua", ".luac", ".pl", ".rb", ".apk", ".vb", ".msc", ".gadget", ".application", ".xbap",
    ".mui",
)
_VERSIONED_SO_RE = re.compile(r"\.so\.[0-9.]+$")


def restore_entry_blocked(rel_parts: tuple[str, ...], external_attr: int) -> bool:
    """True for an archive entry that is a program, Startup item, or executable and must not be restored."""
    if not rel_parts:
        return False
    low_parts = [p.lower() for p in rel_parts]
    leaf = low_parts[-1]
    if leaf.endswith(_RESTORE_BLOCKED_SUFFIXES) or _VERSIONED_SO_RE.search(leaf):
        return True
    # Block Windows Startup folders (e.g. Start Menu/Programs/Startup) to prevent autostart persistence.
    if "startup" in low_parts and ("start menu" in low_parts or "programs" in low_parts):
        return True
    return bool((external_attr >> 16) & 0o111)


def _safe_parents_within(base_dir: Path, base_resolved: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = base_dir
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return False
        if cur.exists():
            try:
                if not cur.resolve().is_relative_to(base_resolved):
                    return False
            except OSError:
                return False
    return True


def save_backup_matches_installed_games(paths: SteamPaths | None, zip_path: Path) -> bool:
    """True only when every archived save has an identical file at its restore destination."""
    try:
        _, files = _verify_saves_backup(paths, zip_path)
        return files > 0
    except (OSError, ValueError, RuntimeError, zipfile.BadZipFile, NotImplementedError):
        return False


def remove_imported_save_backup(
    paths: SteamPaths | None, zip_path: Path, *,
    discard: Callable[[Callable[[Path], None]], None] | None = None,
) -> bool:
    """Recheck an archive selected for cleanup and unlink only the verified source file."""
    try:
        before = zip_path.lstat()
        if not stat.S_ISREG(before.st_mode) or zip_path.absolute() != zip_path.resolve():
            return False
        if not save_backup_matches_installed_games(paths, zip_path):
            return False
        if file_identity(zip_path.lstat()) != file_identity(before):
            return False
    except OSError:
        return False
    if discard is not None:
        discard(Path.unlink)
        return True
    try:
        zip_path.unlink()
        return True
    except OSError:
        return False


def _zip_member_matches_file(zf: zipfile.ZipFile, info: zipfile.ZipInfo, path: Path) -> bool:
    try:
        with os.fdopen(open_regular_fd(path), "rb") as live, zf.open(info) as archived:
            before = os.fstat(live.fileno())
            if before.st_size != info.file_size:
                return False
            while chunk := archived.read(65536):
                if live.read(len(chunk)) != chunk:
                    return False
            return not live.read(1) and file_identity(before) == file_identity(path.lstat())
    except OSError:
        return False


def _verify_saves_backup(paths: SteamPaths | None, zip_path: Path) -> tuple[int, int]:
    """Map an old all-saves ZIP onto today's Steam or Standalone prefixes, read-only.

    Returns (games, files) when every archived save has an identical file at its mapped
    destination, otherwise (0, 0). Cleanup uses it before offering to delete such a ZIP.
    """
    from .standalone import list_standalone_games

    entries = load_shortcuts(paths.shortcuts_vdf, strict=True) if paths is not None else []
    active_ids = {str(e.appid_u32) for e in entries}
    by_exact: dict[str, str | None] = {}
    norm_counts: dict[str, list[str]] = {}
    for e in entries:
        by_exact[e.app_name] = None if e.app_name in by_exact else str(e.appid_u32)
        nk = _norm_key(e.app_name)
        if nk:
            norm_counts.setdefault(nk, []).append(str(e.appid_u32))
    by_norm = {nk: ids[0] for nk, ids in norm_counts.items() if len(ids) == 1}

    standalone_games = list_standalone_games()
    standalone_by_key: dict[str, Path] = {}
    standalone_names: dict[str, str] = {}
    standalone_by_exact: dict[str, Path | None] = {}
    standalone_norm_counts: dict[str, list[Path]] = {}
    for sgame in standalone_games:
        slug_base = re.sub(r"[^a-zA-Z0-9._-]+", "-", sgame.game_dir.name).strip("-") or "game"
        skey = f"standalone-{slug_base}"
        idx = 2
        while skey in standalone_by_key:
            skey = f"standalone-{slug_base}-{idx}"
            idx += 1
        standalone_by_key[skey] = sgame.prefix_dir
        standalone_names[skey] = sgame.name
        standalone_by_exact[sgame.name] = None if sgame.name in standalone_by_exact else sgame.prefix_dir
        snk = _norm_key(sgame.name)
        if snk:
            standalone_norm_counts.setdefault(snk, []).append(sgame.prefix_dir)
    standalone_by_norm = {
        nk: pdirs[0] for nk, pdirs in standalone_norm_counts.items() if len(pdirs) == 1
    }

    compat_root_resolved: Path | None = None
    if paths is not None:
        compat_root_resolved = paths.compatdata_dir.resolve()
    restored_games: set[str] = set()
    restored_files = 0
    total_bytes = 0
    trusted_pfx = {p.resolve() for p in standalone_by_key.values() if p.exists()}
    with zipfile.ZipFile(zip_path, "r") as zf:
        infolist = zf.infolist()
        if len(infolist) > _RESTORE_MAX_ENTRIES:
            raise RuntimeError(f"Backup exceeds maximum entry count ({_RESTORE_MAX_ENTRIES})")
        manifest: dict[str, str] = {}
        try:
            minfo = zf.getinfo("manifest.json")
        except KeyError:
            minfo = None
        if minfo is not None:
            if minfo.file_size > _MANIFEST_MAX_BYTES:
                raise ValueError("manifest.json exceeds size limit")
            chunks: list[bytes] = []
            read_len = 0
            with zf.open(minfo, "r") as mfh:
                while chunk := mfh.read(65536):
                    read_len += len(chunk)
                    if read_len > _MANIFEST_MAX_BYTES:
                        raise ValueError("manifest.json exceeds size limit")
                    chunks.append(chunk)
            raw_manifest = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
            if not isinstance(raw_manifest, dict):
                raise ValueError("Invalid manifest.json format")
            manifest = {str(k): str(v) for k, v in raw_manifest.items()}

        expected_members = 0
        seen_targets: set[Path] = set()
        for info in infolist:
            if info.is_dir() or info.filename == "manifest.json":
                continue
            expected_members += 1
            if stat.S_ISLNK((info.external_attr >> 16) & 0o170000):
                continue
            parts = Path(info.filename).parts
            if len(parts) < 3 or parts[1] not in ("users", "ProgramData"):
                continue
            prefix_key = parts[0]
            section = parts[1]
            rel_parts = parts[2:]
            if any(p in ("..", "", ".") for p in rel_parts):
                continue
            if restore_entry_blocked(rel_parts, info.external_attr):
                continue
            if info.file_size > _RESTORE_MAX_FILE_BYTES:
                raise RuntimeError(f"Backup file too large: {info.filename}")

            mapped_standalone: Path | None = None
            mapped_steam_appid: str | None = None
            if prefix_key.isascii() and prefix_key.isdigit():
                if paths is not None and compat_root_resolved is not None:
                    if prefix_key in active_ids:
                        mapped_steam_appid = prefix_key
                    elif manifest:
                        old_name = manifest.get(prefix_key, "")
                        mapped_steam_appid = by_exact.get(old_name) or by_norm.get(_norm_key(old_name))
                if mapped_steam_appid is None and manifest:
                    old_name = manifest.get(prefix_key, "")
                    mapped_standalone = standalone_by_exact.get(old_name) or standalone_by_norm.get(
                        _norm_key(old_name)
                    )
            elif prefix_key.startswith("standalone-"):
                old_name = manifest.get(prefix_key, "")
                sprefix = standalone_by_key.get(prefix_key)
                if old_name and standalone_names.get(prefix_key) != old_name:
                    sprefix = standalone_by_exact.get(old_name) or standalone_by_norm.get(_norm_key(old_name))
                mapped_standalone = sprefix
                if (
                    mapped_standalone is None
                    and manifest
                    and paths is not None
                    and compat_root_resolved is not None
                ):
                    mapped_steam_appid = by_exact.get(old_name) or by_norm.get(_norm_key(old_name))
            else:
                continue

            if mapped_steam_appid is not None and paths is not None and compat_root_resolved is not None:
                compat_candidate = paths.compatdata_dir / mapped_steam_appid
                layout = _resolve_prefix_drive_c_layout(compat_candidate, trusted_pfx)
                if layout is not None:
                    target_prefix, target_root_resolved, pfx_rel = layout
                    target_root = target_prefix
                    prefix_rel = (*pfx_rel, section, *rel_parts[:-1])
                elif compat_candidate.exists() or compat_candidate.is_symlink():
                    continue
                else:
                    target_root = paths.compatdata_dir
                    target_root_resolved = compat_root_resolved
                    target_prefix = compat_candidate
                    pfx_rel = ("pfx", "drive_c")
                    prefix_rel = (mapped_steam_appid, *pfx_rel, section, *rel_parts[:-1])
                game_id_key = mapped_steam_appid
            elif mapped_standalone is not None:
                if not mapped_standalone.is_dir() or mapped_standalone.is_symlink():
                    continue
                layout = _resolve_prefix_drive_c_layout(mapped_standalone)
                if layout is None:
                    continue
                target_prefix, target_root_resolved, pfx_rel = layout
                target_root = target_prefix
                prefix_rel = (*pfx_rel, section, *rel_parts[:-1])
                game_id_key = prefix_key
            else:
                continue

            if not _safe_parents_within(target_root, target_root_resolved, prefix_rel):
                continue
            dst_base = target_prefix.joinpath(*pfx_rel, section)
            target = dst_base.joinpath(*rel_parts)
            if target in seen_targets or target == zip_path:
                return 0, 0
            total_bytes += info.file_size
            if total_bytes > _RESTORE_MAX_TOTAL_BYTES or not _zip_member_matches_file(zf, info, target):
                return 0, 0
            seen_targets.add(target)
            restored_games.add(game_id_key)
            restored_files += 1
    if expected_members != restored_files:
        return 0, 0
    return len(restored_games), restored_files


def sync_prefix_symlinks(
    paths: SteamPaths,
    links_root: Path | None = None,
) -> tuple[int, int]:
    """Create Shortix-style named symlinks in ~/Games/.prefixes/<Game> -> compatdata/<appid>."""
    from .standalone import get_legacy_prefixes_dir

    root = links_root or get_legacy_prefixes_dir()
    root.mkdir(parents=True, exist_ok=True)
    # On-disk name shared with earlier releases.
    manifest_file = root / ".deckinstall_links.json"
    managed_prev: set[str] = set()
    if manifest_file.is_file():
        try:
            raw = json.loads(manifest_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, list):
                managed_prev = {str(x) for x in raw}
        except Exception:
            managed_prev = set()

    entries = load_shortcuts(paths.shortcuts_vdf)
    expected: dict[str, Path] = {}
    for entry in entries:
        compat = paths.compatdata_dir / str(entry.appid_u32)
        if not compat.is_dir():
            continue
        safe = re.sub(r'[\\/:*?"<>|]+', " ", entry.app_name).strip() or str(entry.appid_u32)
        if safe in expected:
            safe = f"{safe} ({entry.appid_u32})"
        expected[safe] = compat

    created = 0
    removed = 0
    for child in root.iterdir():
        if not child.is_symlink() or child.name in expected:
            continue
        if child.name in managed_prev:
            child.unlink()
            removed += 1
    managed_now: set[str] = set(managed_prev - {c for c in managed_prev if c not in expected})
    for name, target in expected.items():
        link = root / name
        if link.is_symlink():
            try:
                if link.resolve() == target.resolve():
                    managed_now.add(name)
                    continue
            except OSError as exc:
                logging.debug("Could not resolve managed symlink %s: %s", link, exc)
            if name not in managed_prev:
                continue
            link.unlink()
        elif link.exists():
            continue
        link.symlink_to(target)
        managed_now.add(name)
        created += 1

    try:
        atomic_write_text(
            manifest_file,
            json.dumps(sorted(managed_now), indent=2, ensure_ascii=False),
        )
    except OSError as exc:
        logging.debug("Could not write managed links manifest %s: %s", manifest_file, exc)
    return created, removed
