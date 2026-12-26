"""Wine prefix path validation, device-config filtering and save file discovery."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import zipfile
from collections.abc import Sequence
from pathlib import Path

from . import save_sync_repo as repo
from .app_paths import open_settings
from .steam_prefixes import (
    _RESTORE_MAX_ENTRIES,
    _RESTORE_MAX_FILE_BYTES,
    _RESTORE_MAX_TOTAL_BYTES,
    _iter_prefix_save_pairs,
    _iter_programdata_save_pairs,
    _norm_key,
    _prefix_programdata_dir,
    _prefix_users_dir,
    _safe_parents_within,
)

# Save folders outside the Wine prefix, stored in snapshots under their own section.
# "steamcloud" = Steam's local cloud copy (userdata/<user>/<appid>/remote).
_META_MAX_BYTES = 1024 * 1024
_PREFIX_SYSTEM_PREFIXES = ("/usr", "/bin", "/sbin", "/opt", "/etc", "/lib", "/lib64", "/boot", "/proc", "/sys", "/dev")
_SYSTEM_WINE_USERS = frozenset({"public", "default", "default user", "all users"})

EXTRA_SECTIONS = ("steamcloud",)
ExtraDirs = tuple[tuple[str, Path], ...]
_EXTRA_SKIP_DIRS = frozenset({"shadercache", "cache", "logs", "dxvk", "temp", "gpucache"})
_EXTRA_SKIP_SUFFIXES = (".log", ".dxvk-cache", ".tmp")
SKIP_DEVICE_CONFIGS_KEY = "saves/skip_device_configs"
_DEVICE_CONFIG_FILENAMES = frozenset({
    "gameusersettings.ini",
    "scalability.ini",
    "deviceprofiles.ini",
    "graphicsconfig.xml",
    "graphics.ini",
    "graphics.cfg",
    "graphics.json",
    "graphicssettings.ini",
    "graphicssettings.cfg",
    "graphicssettings.json",
    "graphicssettings.xml",
    "videosettings.ini",
    "videosettings.cfg",
    "videosettings.json",
    "videosettings.xml",
    "video.ini",
    "video.cfg",
    "displaysettings.ini",
    "displaysettings.json",
    "display.ini",
    "render.ini",
    "rendersettings.ini",
    "hardware_settings_config.xml",
    "hardware_settings_info.xml",
    "hardware_settings_restrictions.xml",
})


def _unwrap_prefix_root(prefix_dir: Path) -> Path:
    """Follow prefix_dir only when it is a symlink to a real Wine/Proton prefix directory."""
    if not prefix_dir.is_symlink():
        return prefix_dir
    try:
        real = prefix_dir.resolve()
    except OSError:
        return prefix_dir
    s = str(real)
    if s == "/" or any(s == r or s.startswith(r + "/") for r in _PREFIX_SYSTEM_PREFIXES):
        return prefix_dir
    if s == "/var" or (s.startswith("/var/") and not s.startswith(("/var/home/", "/var/mnt/", "/var/tmp/"))):
        return prefix_dir
    if real.is_dir() and ((real / "drive_c").is_dir() or (real / "pfx" / "drive_c").is_dir()):
        return real
    return prefix_dir

def _resolve_wine_root(prefix_dir: Path) -> Path:
    """Return the Wine prefix root containing .reg files (pfx/ or prefix_dir)."""
    root = _unwrap_prefix_root(prefix_dir)
    pfx_dir = root / "pfx"
    if pfx_dir.is_dir() and not pfx_dir.is_symlink():
        return pfx_dir
    return root

def _require_safe_prefix_root(prefix_dir: Path) -> Path:
    """Unwrap prefix_dir and reject any symlink that failed prefix validation."""
    root = _unwrap_prefix_root(prefix_dir)
    if root.is_symlink():
        raise OSError(f"Unsafe target prefix root: {prefix_dir}")
    return root

def _require_safe_wine_root(prefix_dir: Path) -> tuple[Path, Path]:
    """Return validated (root, wine_root) for writing .reg files, rejecting unsafe symlinks."""
    root = _require_safe_prefix_root(prefix_dir)
    pfx_dir = root / "pfx"
    if pfx_dir.is_symlink():
        try:
            if pfx_dir.resolve() == root.resolve():
                return root, root
        except OSError as exc:
            raise OSError(f"Unsafe target wine root: {pfx_dir}") from exc
        raise OSError(f"Unsafe target wine root: {pfx_dir}")
    if pfx_dir.exists():
        if not pfx_dir.is_dir():
            raise OSError(f"Unsafe target wine root: {pfx_dir}")
        try:
            root_resolved = root.resolve()
        except OSError as exc:
            raise OSError(f"Unsafe target wine root: {pfx_dir}") from exc
        if not _safe_parents_within(root, root_resolved, ("pfx",)):
            raise OSError(f"Unsafe target wine root: {pfx_dir}")
        return root, pfx_dir
    return root, root

def _require_safe_drive_c(prefix_dir: Path) -> tuple[Path, Path]:
    """Return validated (root, drive_c) for writing prefix files, rejecting unsafe symlinks."""
    root = _require_safe_prefix_root(prefix_dir)
    drive_c = _resolve_drive_c_target(root)
    try:
        root_resolved = root.resolve()
        rel_parts = drive_c.relative_to(root).parts
    except (OSError, ValueError) as exc:
        raise OSError(f"Unsafe target drive_c path: {drive_c}") from exc
    if not _safe_parents_within(root, root_resolved, rel_parts):
        raise OSError(f"Unsafe target drive_c path: {drive_c}")
    return root, drive_c

def _detect_prefix_user(drive_c: Path) -> str:
    """Return the existing non-Public Wine user directory name under drive_c/users, or 'steamuser'."""
    users_dir = _find_child_ci(drive_c, "users")
    if users_dir is None:
        return "steamuser"
    candidates: list[str] = []
    try:
        for child in users_dir.iterdir():
            if child.is_symlink() or not child.is_dir():
                continue
            if child.name.lower() in _SYSTEM_WINE_USERS:
                continue
            candidates.append(child.name)
    except OSError:
        return "steamuser"
    for name in candidates:
        if name.lower() == "steamuser":
            return name
    return min(candidates) if candidates else "steamuser"

def _find_child_ci(parent: Path, name_lower: str) -> Path | None:
    """Find a direct non-symlink child directory matching name_lower."""
    if not parent.is_dir() or parent.is_symlink():
        return None
    try:
        for child in parent.iterdir():
            if not child.is_symlink() and child.is_dir() and child.name.lower() == name_lower:
                return child
    except OSError:
        return None
    return None

def _ci_path(base: Path, parts: tuple[str, ...], *, match_file: bool = False) -> tuple[str, ...]:
    """Reuse existing directory (and optionally file) names that differ only in case."""
    cur, out = base, []
    for part in parts[:-1]:
        exact = cur / part
        found = (
            _find_child_ci(cur, part.lower())
            if not (exact.is_dir() and not exact.is_symlink())
            else None
        )
        name = found.name if found is not None else part
        out.append(name)
        cur = cur / name
    leaf = parts[-1]
    exact_leaf = cur / leaf
    if match_file and not (exact_leaf.exists() or exact_leaf.is_symlink()) and cur.is_dir() and not cur.is_symlink():
        leaf_low = leaf.lower()
        try:
            for child in sorted(cur.iterdir()):
                if not child.is_symlink() and child.is_file() and child.name.lower() == leaf_low:
                    leaf = child.name
                    break
        except OSError as exc:
            logging.debug("Could not list %s for case-insensitive save match: %s", cur, exc)
    return (*out, leaf)

def _collect_prefix_state_entries(
    prefix_dir: Path, include_system_dlls: bool = True,
) -> list[tuple[str, Path, Path]]:
    """Collect sorted (kind, src_file, rel_path) tuples for prefix .reg and system DLL files."""
    root = _unwrap_prefix_root(prefix_dir)
    if not root.is_dir() or root.is_symlink():
        return []
    entries: list[tuple[str, Path, Path]] = []
    wine_root = _resolve_wine_root(root)
    if wine_root.is_dir() and not wine_root.is_symlink():
        try:
            for item in sorted(wine_root.iterdir()):
                if not item.is_symlink() and item.is_file() and item.suffix.lower() == ".reg":
                    entries.append(("reg", item, Path(item.name)))
        except OSError as exc:
            logging.debug("Could not list registry files in %s: %s", wine_root, exc)

    drive_c = _resolve_drive_c_target(root)
    windows_dir = _find_child_ci(drive_c, "windows") if include_system_dlls else None
    if windows_dir is not None:
        for sys_name in ("system32", "syswow64"):
            sys_dir = _find_child_ci(windows_dir, sys_name)
            if sys_dir is None:
                continue
            for dirpath, dirnames, filenames in os.walk(sys_dir, followlinks=False):
                dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                cur = Path(dirpath)
                for fname in filenames:
                    if not fname.lower().endswith(".dll"):
                        continue
                    src_file = cur / fname
                    if src_file.is_symlink() or not src_file.is_file():
                        continue
                    entries.append(("dll", src_file, src_file.relative_to(drive_c)))

    entries.sort(key=lambda item: (item[0], item[2].as_posix()))
    return entries

def is_device_config_path(rel_path: Path | Sequence[str]) -> bool:
    """Return True only for well-known per-device graphics/display config files.

    Conservative by design: never matches generic config/settings/profile files or save binaries.
    """
    parts = [p.lower() for p in (rel_path.parts if isinstance(rel_path, Path) else rel_path) if p]
    if not parts:
        return False
    fname = parts[-1]
    if fname in _DEVICE_CONFIG_FILENAMES:
        return True
    # Unreal Engine 4/5: .../Saved/Config/Windows*/<graphics_or_device>.ini (preserve Input.ini / Game.ini)
    _unreal_gfx = {"gameusersettings.ini", "engine.ini", "scalability.ini", "deviceprofiles.ini", "hardware.ini"}
    if fname in _unreal_gfx and len(parts) >= 4:
        for i in range(len(parts) - 3):
            if parts[i] == "saved" and parts[i + 1] == "config" and parts[i + 2].startswith("windows"):
                return True
    return False

def get_skip_device_configs(settings: object | None = None) -> bool:
    """Whether save sync skips per-device graphics/display config files (default: True)."""
    try:
        from PySide6.QtCore import QSettings

        s = settings if isinstance(settings, QSettings) else open_settings(QSettings)
        raw = s.value(SKIP_DEVICE_CONFIGS_KEY, True)
    except Exception:
        return True
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "no", "off")
    return bool(raw)

def set_skip_device_configs(enabled: bool, settings: object | None = None) -> None:
    """Persist whether save sync skips per-device graphics/display config files."""
    from PySide6.QtCore import QSettings

    s = settings if isinstance(settings, QSettings) else open_settings(QSettings)
    s.setValue(SKIP_DEVICE_CONFIGS_KEY, bool(enabled))
    s.sync()

def _home_root() -> Path:
    """Home folder (a seam for tests)."""
    return Path.home()

def _extra_save_entries(extra_dirs: ExtraDirs | None) -> list[tuple[str, Path, Path]]:
    """(section, file, path inside that folder) for extra save folders; caches and logs left out."""
    entries: list[tuple[str, Path, Path]] = []
    for section, root in extra_dirs or ():
        if section not in EXTRA_SECTIONS or root.is_symlink() or not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = [d for d in dirnames if d.lower() not in _EXTRA_SKIP_DIRS]
            cur = Path(dirpath)
            for fname in filenames:
                if fname.lower().endswith(_EXTRA_SKIP_SUFFIXES):
                    continue
                src = cur / fname
                if src.is_symlink() or not src.is_file():
                    continue
                entries.append((section, src, src.relative_to(root)))
    return entries

def _collect_prefix_save_entries(
    prefix_dir: Path,
    game_name: str = "",
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
    *,
    strict: bool = False,
    skip_device_configs: bool = False,
) -> list[tuple[str, Path, Path]]:
    """Collect sorted (section, src_file, rel_path) tuples for save files in prefix_dir (and extra_dirs)."""
    entries: list[tuple[str, Path, Path]] = _extra_save_entries(extra_dirs)
    seen: set[tuple[str, str]] = {(sec, rel.as_posix()) for sec, _src, rel in entries}
    if prefix_dir.is_dir():
        src_users = _prefix_users_dir(prefix_dir)
        if src_users is not None:
            dummy_users = prefix_dir / "__fp_users__"
            for src_file, dst_rel in _iter_prefix_save_pairs(
                src_users, dummy_users, preserve_user_dirs=True, raise_on_error=strict
            ):
                rel = dst_rel.relative_to(dummy_users)
                seen.add(("users", rel.as_posix()))
                entries.append(("users", src_file, rel))
        src_progdata = _prefix_programdata_dir(prefix_dir)
        if src_progdata is not None:
            dummy_pd = prefix_dir / "__fp_pd__"
            for src_file, dst_rel in _iter_programdata_save_pairs(
                src_progdata, dummy_pd, raise_on_error=strict
            ):
                rel = dst_rel.relative_to(dummy_pd)
                seen.add(("ProgramData", rel.as_posix()))
                entries.append(("ProgramData", src_file, rel))

    if skip_device_configs:
        entries = [item for item in entries if not is_device_config_path(item[2])]

    entries.sort(key=lambda item: (item[0], item[2].as_posix()))
    return entries


def _slugify(value: str, fallback: str = "game") -> str:
    """Return a filesystem-safe lowercase slug (legacy ASCII behavior for reason tags/compat)."""
    stripped = value.strip()
    if not stripped:
        return fallback
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", stripped).strip("-.")
    digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:8]
    if cleaned in ("", ".", ".."):
        norm = _norm_key(stripped)
        base = norm or fallback
        return f"{base}-{digest}"
    if not stripped.isascii():
        return f"{cleaned.lower()}-{digest}"
    return cleaned.lower()

def _game_slug_hashed(game_name: str, fallback: str = "game") -> str:
    """Collision-free game slug: appends an 8-char SHA-256 suffix whenever punctuation could collide."""
    stripped = game_name.strip()
    if not stripped:
        return fallback
    base = _slugify(stripped, fallback=fallback)
    digest = hashlib.sha256(stripped.encode("utf-8")).hexdigest()[:8]
    if base.endswith(f"-{digest}"):
        return base
    # Plain alphanumeric words separated by single spaces map bijectively (case-insensitively)
    # to hyphen-joined lowercase, so they never collide with punctuated names (which get -<hash8>).
    if re.fullmatch(r"[A-Za-z0-9]+(?: [A-Za-z0-9]+)*", stripped):
        return base
    return f"{base}-{digest}"

def _resolve_game_slug_dir(root: Path, game_name: str, *, meta_file: str = "", name_key: str = "") -> tuple[str, Path]:
    """Resolve a game's folder under root using the hashed slug scheme."""
    del meta_file, name_key
    hashed = _game_slug_hashed(game_name)
    return hashed, root / hashed

def _resolve_drive_c_target(prefix_dir: Path) -> Path:
    """Return the drive_c directory for extraction, supporting Proton pfx/drive_c or drive_c."""
    root = _unwrap_prefix_root(prefix_dir)
    pfx_dir = root / "pfx"
    if pfx_dir.is_symlink():
        try:
            # Our self-link pfx -> . stores files directly in root/drive_c.
            if pfx_dir.resolve() == root.resolve():
                return root / "drive_c"
        except OSError as exc:
            logging.debug("Could not resolve prefix symlink %s: %s", pfx_dir, exc)
        return pfx_dir / "drive_c"  # external symlink: _safe_parents_within rejects it safely
    pfx_drive_c = pfx_dir / "drive_c"
    if pfx_drive_c.is_dir() or pfx_dir.is_dir():
        return pfx_drive_c
    return root / "drive_c"

def _parse_sync_zip_entry(
    filename: str,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
) -> tuple[str, tuple[str, ...]] | None:
    """Extract (section, rel_parts) for valid users/, ProgramData/, game/, or extra save entries."""
    del game_dir, steam_appid
    if not filename or filename.startswith("/") or "\\" in filename:
        return None
    parts = Path(filename).parts
    if any(p in ("..", "", ".") for p in parts):
        return None
    valid_sections = ("users", "ProgramData", "game", *EXTRA_SECTIONS)
    if len(parts) >= 2 and parts[0] in valid_sections:
        found = parts[0], parts[1:]
    elif len(parts) >= 3 and parts[1] in valid_sections:
        found = parts[1], parts[2:]
    else:
        return None
    return found

def _validate_open_zip(
    zf: zipfile.ZipFile,
    *,
    game_name: str = "",
    steam_appid: int | None = None,
    enforce_game_roots: bool = True,
) -> list[zipfile.ZipInfo]:
    """Validate archive limits and fail-closed game/ save-root restrictions on an open ZipFile."""
    del steam_appid
    infolist = zf.infolist()
    repo._check_zip_limits(  # RevisionInvalid is a RuntimeError, like the checks below
        zf, max_entries=_RESTORE_MAX_ENTRIES, max_file_bytes=_RESTORE_MAX_FILE_BYTES,
        max_total_bytes=_RESTORE_MAX_TOTAL_BYTES,
    )
    for info in infolist:
        if info.is_dir():
            continue
        if stat.S_ISLNK((info.external_attr >> 16) & 0o170000):
            continue
        parsed = _parse_sync_zip_entry(info.filename)
        if parsed is None:
            continue
        section, _rel_parts = parsed
        if info.file_size > _RESTORE_MAX_FILE_BYTES:
            raise RuntimeError(f"Sync file too large: {info.filename}")
        if enforce_game_roots and section == "game":
            raise RuntimeError(
                f"Refused game/ save entry outside known save roots for "
                f"{game_name or 'game'}: {info.filename}"
            )
    return infolist

def _read_sync_meta(meta_path: Path) -> dict[str, object] | None:
    """Safely read sync meta.json if present and valid."""
    if not meta_path.is_file() or meta_path.is_symlink():
        return None
    try:
        if meta_path.stat().st_size > _META_MAX_BYTES:
            return None
        raw = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    return raw if isinstance(raw, dict) else None
