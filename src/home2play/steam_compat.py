"""Steam text VDF, compatibility tools, and installed games."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import vdf

from .fsutil import atomic_write_bytes
from .steam_paths import SteamPaths, list_steam_users, read_library_paths
from .steam_vdf import LaunchOptionsConflictError, _backup_file, _steam_transaction_lock, _vdf_text, load_shortcuts


def _load_vdf_mapping(config_vdf: Path) -> Any:
    """Load a text VDF file preserving duplicate keys when VDFDict is available and raw non-UTF8 bytes."""
    text = config_vdf.read_bytes().decode("utf-8", errors="surrogateescape")
    mapper = getattr(vdf, "VDFDict", None)
    if mapper is not None:
        try:
            return vdf.loads(text, mapper=mapper)
        except TypeError:
            pass
    return vdf.loads(text)


def _dump_vdf_mapping(config_vdf: Path, data: Any) -> None:
    dumped = vdf.dumps(data, pretty=True)
    atomic_write_bytes(config_vdf, dumped.encode("utf-8", errors="surrogateescape"))


def _get_vdf_section(mapping: Any, key: str) -> Any | None:
    if not hasattr(mapping, "items"):
        return None
    if key in mapping:
        return mapping[key]
    low = key.lower()
    for k, v in mapping.items():
        if str(k).lower() == low:
            return v
    return None


def _vdf_matching_keys(mapping: Any, key: str) -> list[str]:
    low = key.lower()
    seen: list[str] = []
    for k in list(mapping.keys()):
        ks = str(k)
        if ks.lower() == low and ks not in seen:
            seen.append(ks)
    return seen


def _vdf_delete_all(mapping: Any, key: str) -> bool:
    """Remove every occurrence (case-insensitive) of key from a dict or VDFDict."""
    removed = False
    for mk in _vdf_matching_keys(mapping, key):
        while mk in mapping:
            del mapping[mk]
            removed = True
    return removed


def _vdf_set_unique(mapping: Any, key: str, value: Any) -> None:
    """Set key uniquely in a dict or VDFDict without creating duplicate VDFDict entries."""
    matched = _vdf_matching_keys(mapping, key)
    target_key = matched[0] if matched else key
    _vdf_delete_all(mapping, key)
    mapping[target_key] = value


def _ensure_vdf_section(mapping: Any, key: str) -> Any:
    existing = _get_vdf_section(mapping, key)
    if existing is not None and hasattr(existing, "items"):
        return existing
    new_sec: Any = getattr(vdf, "VDFDict", dict)()
    _vdf_set_unique(mapping, key, new_sec)
    return _get_vdf_section(mapping, key)


_COMPAT_TOOL_SECTIONS = ("InstallConfigStore", "Software", "Valve", "Steam", "CompatToolMapping")


def _compat_tool_section(data: Any, *, create: bool = False) -> Any | None:
    section = data
    for key in _COMPAT_TOOL_SECTIONS:
        section = _ensure_vdf_section(section, key) if create else _get_vdf_section(section, key)
        if section is None:
            return None
    return section if hasattr(section, "items") else None


def set_compat_tool(
    config_vdf: Path,
    appid_u32: int,
    tool_name: str,
    create_if_missing: bool = False,
) -> None:
    """Ensure CompatToolMapping for appid_u32 is set in Steam's config.vdf."""
    cleaned_tool = _vdf_text(tool_name, "CompatTool")
    with _steam_transaction_lock(config_vdf):
        if config_vdf.is_file():
            _backup_file(config_vdf)
            data = _load_vdf_mapping(config_vdf)
        elif create_if_missing:
            data = getattr(vdf, "VDFDict", dict)()
        else:
            return
        mapping = _compat_tool_section(data, create=True)
        assert mapping is not None
        _vdf_set_unique(
            mapping,
            str(appid_u32),
            {
                "name": cleaned_tool,
                "config": "",
                "priority": "250",
            },
        )
        _dump_vdf_mapping(config_vdf, data)


def remove_compat_tool(config_vdf: Path, appid_u32: int) -> None:
    """Remove CompatToolMapping entry for appid_u32 if present."""
    with _steam_transaction_lock(config_vdf):
        if not config_vdf.is_file():
            return
        data = _load_vdf_mapping(config_vdf)
        mapping = _compat_tool_section(data)
        if mapping is not None and _vdf_matching_keys(mapping, str(appid_u32)):
            _backup_file(config_vdf)
            _vdf_delete_all(mapping, str(appid_u32))
            _dump_vdf_mapping(config_vdf, data)


@dataclass(frozen=True)
class CompatMappingEntry:
    """One entry in Steam's CompatToolMapping resolved against active games."""

    appid_u32: int
    name: str
    source: str
    tool_name: str


def _installed_steam_app_names(steam_root: Path) -> dict[int, str]:
    """Return {appid: name} for installed Steam games across all library folders."""
    names: dict[int, str] = {}
    steamapps_dirs = [steam_root / "steamapps"]
    steamapps_dirs.extend(lib / "steamapps" for lib in read_library_paths(steam_root))
    for sa in steamapps_dirs:
        if not sa.is_dir():
            continue
        for acf in sa.glob("appmanifest_*.acf"):
            stem_id = acf.stem.removeprefix("appmanifest_")
            if not (stem_id.isascii() and stem_id.isdigit()):
                continue
            appid = int(stem_id)
            app_name = f"AppID {appid}"
            try:
                parsed = vdf.loads(acf.read_text(encoding="utf-8", errors="replace"))
                state = parsed.get("AppState") or parsed.get("appstate") or {}
                if isinstance(state, dict) and state.get("name"):
                    app_name = str(state["name"])
            except Exception as exc:
                logging.debug("Could not parse Steam manifest %s: %s", acf, exc)
            names[appid] = app_name
    return names


@dataclass(frozen=True)
class SteamLibraryGame:
    """An installed Steam (store) game that runs through Proton and has a locatable Windows exe."""

    appid: int
    name: str
    install_dir: Path
    exe_path: Path
    prefix_dir: Path


def _localconfig_apps(data: Any, create: bool = False) -> Any | None:
    node = data
    for key in ("UserLocalConfigStore", "Software", "Valve", "Steam", "apps"):
        child = _get_vdf_section(node, key)
        if child is None:
            if not create or not hasattr(node, "items"):
                return None
            child = type(node)()
            node[key] = child
        node = child
    return node


def get_steam_app_launch_options(paths: SteamPaths, appid: int) -> str:
    """Return the LaunchOptions of a Steam store game from localconfig.vdf ("" if unset)."""
    cfg = paths.localconfig_vdf
    if not cfg.is_file():
        return ""
    try:
        apps = _localconfig_apps(_load_vdf_mapping(cfg))
    except Exception:
        return ""
    app = _get_vdf_section(apps, str(appid)) if apps is not None else None
    value = _get_vdf_section(app, "LaunchOptions") if app is not None else None
    return str(value or "")


def set_steam_app_launch_options(
    paths: SteamPaths,
    appid: int,
    launch_options: str,
    *,
    expected_launch_options: str | None = None,
) -> bool:
    """Write LaunchOptions of a Steam store game into localconfig.vdf (backup first). Steam must be closed."""
    cleaned_options = _vdf_text(launch_options, "LaunchOptions")
    cfg = paths.localconfig_vdf
    with _steam_transaction_lock(cfg):
        if not cfg.is_file():
            return False
        data = _load_vdf_mapping(cfg)
        apps = _localconfig_apps(data, create=True)
        if apps is None:
            return False
        app = _ensure_vdf_section(apps, str(appid))
        key = next((str(k) for k in app if str(k).lower() == "launchoptions"), "LaunchOptions")
        if expected_launch_options is not None:
            cur = str(app.get(key, "") or "")
            if cur != expected_launch_options and cur != cleaned_options:
                raise LaunchOptionsConflictError(
                    f"Launch options for app {appid} changed in Steam since this edit was queued"
                )
        _vdf_set_unique(app, key, cleaned_options)
        _backup_file(cfg)
        _dump_vdf_mapping(cfg, data)
        return True


def list_steam_library_games(paths: SteamPaths) -> list[SteamLibraryGame]:
    """List installed Steam store games with a Proton prefix and a Windows .exe found in their folder."""
    from .scanner import scan_game_folder

    out: list[SteamLibraryGame] = []
    seen: set[int] = set()
    steamapps_dirs = [paths.steam_root / "steamapps"]
    steamapps_dirs.extend(lib / "steamapps" for lib in read_library_paths(paths.steam_root))
    for sa in steamapps_dirs:
        if not sa.is_dir():
            continue
        for acf in sorted(sa.glob("appmanifest_*.acf")):
            stem_id = acf.stem.removeprefix("appmanifest_")
            if not (stem_id.isascii() and stem_id.isdigit()):
                continue
            appid = int(stem_id)
            if appid in seen:
                continue
            try:
                parsed = vdf.loads(acf.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                continue
            state = parsed.get("AppState") or parsed.get("appstate") or {}
            if not isinstance(state, dict) or not state.get("installdir"):
                continue
            install_dir = sa / "common" / str(state["installdir"])
            prefix_dir = next(
                (
                    c / str(appid) / "pfx"
                    for c in (sa / "compatdata", paths.compatdata_dir)
                    if (c / str(appid) / "pfx").is_dir()
                ),
                None,
            )
            if prefix_dir is None or not install_dir.is_dir():
                continue  # native Linux game or never launched with Proton
            try:
                detected = scan_game_folder(install_dir)
            except OSError:
                continue
            if detected is None or detected.primary_exe.suffix.lower() != ".exe":
                continue
            seen.add(appid)
            out.append(
                SteamLibraryGame(
                    appid=appid,
                    name=str(state.get("name") or f"AppID {appid}"),
                    install_dir=install_dir,
                    exe_path=detected.primary_exe,
                    prefix_dir=prefix_dir,
                )
            )
    return out


def list_compat_tool_usage(paths: SteamPaths) -> list[CompatMappingEntry]:
    """List all CompatToolMapping entries resolved against Non-Steam shortcuts and Steam games."""
    shortcut_names: dict[int, str] = {}
    for e in load_shortcuts(paths.shortcuts_vdf):
        shortcut_names[e.appid_u32] = e.app_name
    for uid in list_steam_users(paths.steam_root):
        sv = paths.steam_root / "userdata" / uid / "config" / "shortcuts.vdf"
        for e in load_shortcuts(sv):
            shortcut_names.setdefault(e.appid_u32, e.app_name)

    steam_names = _installed_steam_app_names(paths.steam_root)
    mapping = get_compat_tool_map(paths.config_vdf)
    results: list[CompatMappingEntry] = []
    for appid, tool in mapping.items():
        if appid in shortcut_names:
            source, name = "Non-Steam", shortcut_names[appid]
        elif appid in steam_names:
            source, name = "Steam", steam_names[appid]
        else:
            source, name = "Orphan", f"AppID {appid}"
        results.append(CompatMappingEntry(appid_u32=appid, name=name, source=source, tool_name=tool))
    rank = {"Non-Steam": 0, "Steam": 1, "Orphan": 2}
    results.sort(key=lambda r: (rank.get(r.source, 9), r.name.lower(), r.appid_u32))
    return results


def bulk_migrate_compat_tool(config_vdf: Path, appids: list[int], target_tool: str) -> int:
    """Migrate multiple AppIDs in CompatToolMapping to target_tool ("" removes them) atomically."""
    cleaned = target_tool.strip()
    if not appids:
        return 0
    if not cleaned:
        return remove_compat_tools(config_vdf, appids)
    with _steam_transaction_lock(config_vdf):
        if not config_vdf.is_file():
            return 0
        _backup_file(config_vdf)
        data = _load_vdf_mapping(config_vdf)
        mapping = _compat_tool_section(data, create=True)
        assert mapping is not None
        updated = 0
        for appid in appids:
            _vdf_set_unique(
                mapping,
                str(appid),
                {
                    "name": cleaned,
                    "config": "",
                    "priority": "250",
                },
            )
            updated += 1
        _dump_vdf_mapping(config_vdf, data)
        return updated


def remove_compat_tools(config_vdf: Path, appids: list[int]) -> int:
    """Remove multiple AppIDs from CompatToolMapping in one atomic write."""
    if not appids:
        return 0
    with _steam_transaction_lock(config_vdf):
        if not config_vdf.is_file():
            return 0
        data = _load_vdf_mapping(config_vdf)
        mapping = _compat_tool_section(data)
        if mapping is None:
            return 0
        removed = 0
        for appid in appids:
            if _vdf_matching_keys(mapping, str(appid)):
                if removed == 0:
                    _backup_file(config_vdf)
                if _vdf_delete_all(mapping, str(appid)):
                    removed += 1
        if removed:
            _dump_vdf_mapping(config_vdf, data)
        return removed


def orphan_shortcut_mappings(paths: SteamPaths) -> list[int]:
    """Find Non-Steam mappings absent from every readable Steam shortcut file."""
    known: set[int] = set()
    userdata = paths.steam_root / "userdata"
    for account in userdata.iterdir():
        if account.name.isascii() and account.name.isdigit():
            sv = account / "config" / "shortcuts.vdf"
            known.update(entry.appid_u32 for entry in load_shortcuts(sv, strict=True))
    mapping = get_compat_tool_map(paths.config_vdf)
    return sorted(appid for appid in mapping if appid >= 0x80000000 and appid not in known)


def remove_orphan_shortcut_mappings(paths: SteamPaths, appids: list[int]) -> int:
    """Recheck the list before a confirmed cleanup, including edits queued with Steam open."""
    with _steam_transaction_lock(paths.config_vdf):
        still_orphaned = set(orphan_shortcut_mappings(paths))
        return remove_compat_tools(paths.config_vdf, [appid for appid in appids if appid in still_orphaned])


def get_compat_tool_map(config_vdf: Path, *, strict: bool = False) -> dict[int, str]:
    """Return a mapping of appid_u32 -> configured compatibility tool name from config.vdf."""
    try:
        data = _load_vdf_mapping(config_vdf)
    except FileNotFoundError:
        return {}
    except Exception:
        if strict:
            raise
        return {}
    mapping = _compat_tool_section(data)
    if mapping is None:
        return {}
    out: dict[int, str] = {}
    for k, val in mapping.items():
        if str(k).isascii() and str(k).isdigit() and hasattr(val, "items"):
            name = str(_get_vdf_section(val, "name") or "").strip()
            if name:
                out[int(k)] = name
    return out


def get_shortcut_proton(config_vdf: Path, appid_u32: int) -> str:
    """Return configured compatibility tool name for appid_u32, or ''."""
    return get_compat_tool_map(config_vdf).get(appid_u32, "")


def set_shortcut_proton(config_vdf: Path, appid_u32: int, tool_name: str) -> None:
    """Set compatibility tool for a Steam shortcut in config.vdf atomically."""
    cleaned = tool_name.strip()
    if not cleaned:
        remove_compat_tool(config_vdf, appid_u32)
        return
    set_compat_tool(config_vdf, appid_u32, cleaned, create_if_missing=True)


_VALVE_TOOL_RE = re.compile(r"proton_(\d+|experimental|hotfix)|steamlinuxruntime.*", re.IGNORECASE)


def compat_tool_problem(tool: str, steam_root: Path | None) -> bool:
    """A Steam shortcut forced onto a compatibility tool that is not installed. Valve's own tools
    (proton_9, proton_experimental...) do not count: Steam downloads them by itself."""
    from .steam_paths import resolve_proton_dir

    tool = tool.strip()
    if not tool or _VALVE_TOOL_RE.fullmatch(tool):
        return False
    return resolve_proton_dir(tool, steam_root) is None
