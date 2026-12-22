"""Uninstall the runtimes home2play downloaded: umu-run, Steam Runtime 4, Proton, MangoHud, OptiScaler.

Each item can be removed on its own or all together. Nothing here is needed to keep games and
saves: "Update runtimes" (or the next launch) downloads what is missing again. Removing the
Proton that "Default" games use moves them to the newest one left.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from . import runtime_manager as rm
from .steam_paths import SteamPaths, dir_size_bytes

if TYPE_CHECKING:
    from .standalone import StandaloneGame

UMU, STEAMRT4, MANGOHUD, OPTISCALER, PROTON = "umu", "steamrt4", "mangohud", "optiscaler", "proton"


@dataclass(frozen=True)
class RuntimeItem:
    kind: str
    name: str
    path: Path
    size_bytes: int
    users: tuple[str, ...] = ()  # games that use it (custom Proton tools)
    previous_of: tuple[str, ...] = ()  # games that keep it as "Use previous version" (Protons)


def _managed_mangohud_layers() -> list[tuple[Path, int]]:
    """List the user Vulkan manifests pointing into home2play's MangoHud dir."""
    mh_resolved = rm.get_mangohud_dir().resolve()
    layer_dir = rm.get_user_vulkan_layer_dir()
    layers = []
    for json_name in ("MangoHud.x86_64.json", "MangoHud.x86.json", "MangoHud.json"):
        layer = layer_dir / json_name
        if not layer.is_file() or layer.is_symlink():
            continue
        try:
            data = json.loads(layer.read_text(encoding="utf-8"))
            if Path(str(data["layer"]["library_path"])).resolve().is_relative_to(mh_resolved):
                layers.append((layer, layer.stat().st_size))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return layers


def _proton_users(paths: SteamPaths | None, games: list[StandaloneGame]) -> dict[str, list[str]]:
    """{Proton folder/tool name: games using it} for home2play games and Steam shortcuts."""
    from .proton_policy import effective_proton_name

    users: dict[str, list[str]] = {}
    for game in games:
        name = effective_proton_name(game)
        if name:
            users.setdefault(name, []).append(game.name)
    if paths is not None:
        try:
            from .steam_compat import list_compat_tool_usage

            for u in list_compat_tool_usage(paths):
                if u.tool_name and u.source != "Orphan":
                    users.setdefault(u.tool_name, []).append(u.name or str(u.appid_u32))
        except Exception:
            logging.exception("Could not read Steam compat-tool mappings")
    return users


def affected_steam_appids(paths: SteamPaths | None, tool_names: Iterable[str]) -> list[int]:
    """Return Steam AppIDs in config.vdf currently mapped to any tool name in tool_names."""
    wanted = {name.strip() for name in tool_names if name and name.strip()}
    if paths is None or not wanted:
        return []
    from .steam_compat import get_compat_tool_map

    return [
        appid for appid, tool in get_compat_tool_map(paths.config_vdf, strict=True).items()
        if tool in wanted
    ]


def _uses_mangohud(launch_options: str) -> bool:
    """Return True when launch options enable MangoHud (MANGOHUD=1 or mangohud wrapper)."""
    if not launch_options or not launch_options.strip():
        return False
    from .launch_options import _raw_shell_tokens, split_at_command

    try:
        tokens = _raw_shell_tokens(launch_options)
    except ValueError:
        tokens = launch_options.split()
    pre, _post = split_at_command(tokens)
    for tok in pre:
        unquoted = tok.strip().strip('"').strip("'")
        low = unquoted.lower()
        if low == "mangohud" or low.endswith("/mangohud"):
            return True
        if low.startswith("mangohud="):
            val = low.split("=", 1)[1].strip()
            if val not in ("", "0", "false", "no", "off"):
                return True
    return False


def _steam_shortcuts_safe(paths: SteamPaths | None) -> list[object]:
    if paths is None:
        return []
    try:
        from .steam_vdf import load_shortcuts

        return list(load_shortcuts(paths.shortcuts_vdf))
    except Exception:
        logging.debug("Could not load Steam shortcuts for runtime usage", exc_info=True)
        return []


def _mangohud_users(paths: SteamPaths | None, games: list[StandaloneGame]) -> tuple[str, ...]:
    names: list[str] = []
    seen: set[str] = set()
    for game in games:
        if _uses_mangohud(game.launch_options) and game.name not in seen:
            seen.add(game.name)
            names.append(game.name)
    for entry in _steam_shortcuts_safe(paths):
        opts = str(getattr(entry, "launch_options", "") or "")
        name = str(getattr(entry, "app_name", "") or "").strip()
        if name and _uses_mangohud(opts) and name not in seen:
            seen.add(name)
            names.append(name)
    return tuple(names)


def _optiscaler_users(paths: SteamPaths | None, games: list[StandaloneGame]) -> tuple[str, ...]:
    from .optiscaler import inspect_optiscaler_state

    names: list[str] = []
    seen: set[str] = set()
    for game in games:
        try:
            if game.exe_path.exists() and inspect_optiscaler_state(game.exe_path) is not None and game.name not in seen:
                seen.add(game.name)
                names.append(game.name)
        except OSError:
            continue
    for entry in _steam_shortcuts_safe(paths):
        raw_exe = str(getattr(entry, "exe", "") or "").strip().strip('"')
        name = str(getattr(entry, "app_name", "") or "").strip()
        if not raw_exe or not name or name in seen:
            continue
        try:
            exe_path = Path(raw_exe)
            if exe_path.is_file() and inspect_optiscaler_state(exe_path) is not None:
                seen.add(name)
                names.append(name)
        except OSError:
            continue
    return tuple(names)


def list_runtimes(paths: SteamPaths | None = None) -> list[RuntimeItem]:
    """What can be uninstalled now, with its size and the games using each runtime."""
    from .standalone import list_standalone_games

    items: list[RuntimeItem] = []
    games = list_standalone_games()
    standalone_users = tuple(game.name for game in games)
    optiscaler_users = _optiscaler_users(paths, games)
    mangohud_users = _mangohud_users(paths, games)
    mh_dir = rm.get_mangohud_dir()
    fixed = (
        (UMU, "umu-run", rm.get_umu_dir(), standalone_users),
        (STEAMRT4, "Steam Runtime 4", rm.get_steamrt4_dir(), standalone_users),
        (OPTISCALER, "OptiScaler", rm.get_optiscaler_dir().parent, optiscaler_users),
    )
    for kind, name, path, users_of_runtime in fixed:
        if path.is_dir() and not path.is_symlink():
            items.append(RuntimeItem(kind, name, path, dir_size_bytes(path), users_of_runtime))
    mh_layers = _managed_mangohud_layers()
    mh_layer_bytes = sum(size for _, size in mh_layers)
    if mh_dir.is_dir() and not mh_dir.is_symlink():
        items.append(
            RuntimeItem(MANGOHUD, "MangoHud", mh_dir, dir_size_bytes(mh_dir) + mh_layer_bytes, mangohud_users)
        )
    elif mh_layers:
        items.append(RuntimeItem(MANGOHUD, "MangoHud", mh_layers[0][0], mh_layer_bytes, mangohud_users))

    users = _proton_users(paths, games)
    compat_dir = rm.get_compat_tools_dir()
    # Every Proton in the user's compatibilitytools.d, whoever installed it (home2play, umu-run,
    # ProtonUp...); the system's (/usr/share) are never listed.
    managed_tools: list[Path] = []
    if compat_dir.is_dir():
        try:
            for entry in compat_dir.iterdir():
                if (entry.is_dir() and not entry.is_symlink() and (entry / "proton").is_file()
                        and not rm.is_system_compat_tool(entry)):
                    managed_tools.append(entry)
        except OSError:
            managed_tools = []
    order = {p: idx for idx, p in enumerate(rm.list_umu_proton_dirs())}
    managed_tools.sort(key=lambda p: (0 if p in order else 1, order.get(p, 0), p.name.lower()))
    for path in managed_tools:
        tool_users = list(users.get(path.name, ()))
        vdf_file = path / "compatibilitytool.vdf"
        if vdf_file.is_file():
            try:
                from .steam_paths import _read_compat_tool_id

                tid = _read_compat_tool_id(vdf_file, path.name)
                if tid != path.name:
                    for u_name in users.get(tid, ()):
                        if u_name not in tool_users:
                            tool_users.append(u_name)
            except OSError as exc:
                logging.debug("Could not read compat tool id from %s: %s", vdf_file, exc)
        previous_of = tuple(
            game.name for game in games
            if str(game.meta.get("proton_previous") or "") == path.name
        )
        items.append(RuntimeItem(PROTON, path.name, path, dir_size_bytes(path), tuple(tool_users), previous_of))
    return items


def uninstall(items: list[RuntimeItem]) -> tuple[list[str], list[str]]:
    """Remove the items. Returns (removed names, errors)."""
    from .proton_policy import is_default, newest_default_proton, retarget_default_games
    from .standalone import list_standalone_games

    removed: list[str] = []
    errors: list[str] = []
    newest_before = newest_default_proton()
    for item in items:
        try:
            if item.kind == UMU:
                changed = rm.uninstall_umu_run()
            elif item.kind == STEAMRT4:
                changed = rm.uninstall_steamrt4()
            elif item.kind == MANGOHUD:
                changed = rm.uninstall_mangohud()
            elif item.kind == OPTISCALER:
                changed = rm.uninstall_optiscaler_package()
            elif item.kind == PROTON and item.path.parent == rm.get_compat_tools_dir():
                from .i18n import tr
                from .steam_paths import _read_compat_tool_id

                names = {item.name, _read_compat_tool_id(item.path / "compatibilitytool.vdf", item.name)}
                if any(
                    not is_default(game) and game.proton_name in names
                    for game in list_standalone_games()
                ):
                    raise ValueError(tr("runtime.uninstall_pinned"))
                rm.remove_compat_tool(item.path)
                changed = True
            else:
                raise ValueError(f"Runtime is not in home2play's reach: {item.path}")
            if changed:
                removed.append(item.name)
        except (OSError, ValueError) as exc:
            errors.append(f"{item.name}: {exc}")
    newest_after = newest_default_proton()
    if newest_before is not None and (newest_after is None or newest_after.name != newest_before.name):
        # "Default" games pointed at the removed newest version: rewrite them to match what remains.
        retarget_default_games("")
    return removed, errors
