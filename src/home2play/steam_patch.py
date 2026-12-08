"""Run a local Windows patch using the selected shortcut's installed Steam tools."""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

import vdf

from .fsutil import clean_child_env
from .i18n import tr
from .play_monitor import running_game_prefixes
from .runtime_manager import drain_stream_lines
from .steam_compat import get_compat_tool_map
from .steam_paths import SteamPaths, _list_steam_library_roots, list_installed_protons, resolve_proton_dir

_RUNTIME_DIRS = {
    1391110: "SteamLinuxRuntime_soldier",
    1628350: "SteamLinuxRuntime_sniper",
    4183110: "SteamLinuxRuntime_4",
}


def _small_text(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        with path.open(encoding="utf-8", errors="replace") as stream:
            data = stream.read(64 * 1024 + 1)
        return data if len(data) <= 64 * 1024 else ""
    except OSError:
        return ""


def _vdf_section(path: Path, key: str) -> dict[str, object]:
    try:
        parsed = vdf.loads(_small_text(path)).get(key)
    except (SyntaxError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@dataclass(frozen=True)
class SteamPatchTarget:
    paths: SteamPaths
    appid: int
    game_exe: Path | None = None

    @property
    def prefix(self) -> Path:
        return self.paths.compatdata_dir / str(self.appid) / "pfx"


def _selected_proton(target: SteamPatchTarget) -> Path:
    paths = target.paths
    mapping = get_compat_tool_map(paths.config_vdf, strict=True)
    tool = mapping.get(target.appid)
    # When Steam chooses the default itself, prefer the build that last opened this prefix.
    # config_info is used only to match an installed tool, never as an executable path.
    if not tool:
        recorded = _small_text(target.prefix.parent / "config_info")
        cached = [Path(line) for line in recorded.splitlines() if line.startswith("/")]
        for tool_id, _label in list_installed_protons(paths.steam_root):
            candidate = resolve_proton_dir(tool_id, paths.steam_root)
            if candidate and os.access(candidate / "proton", os.X_OK) and any(
                p.is_relative_to(candidate) or p.is_relative_to(candidate.resolve()) for p in cached
            ):
                return candidate
        tool = mapping.get(0)
    proton = resolve_proton_dir(tool, paths.steam_root) if tool else None
    if proton is None or not os.access(proton / "proton", os.X_OK):
        raise RuntimeError(tr("run_exe.steam_proton_missing"))
    return proton


def _installed_runtime(proton: Path, steam_root: Path) -> Path:
    for name in ("toolmanifest.vdf", "toolmanifest_x86_64.vdf"):
        section = _vdf_section(proton / name, "manifest")
        required = str(section.get("require_tool_appid", ""))
        if required.isascii() and required.isdigit() and len(required) <= 10:
            appid = int(required)
            break
    else:
        raise RuntimeError(tr("run_exe.steam_runtime_unknown"))

    for lib in _list_steam_library_roots(steam_root):
        steamapps = lib / "steamapps"
        state = _vdf_section(steamapps / f"appmanifest_{appid}.acf", "AppState")
        folder = state.get("installdir") or _RUNTIME_DIRS.get(appid)
        if not isinstance(folder, str) or not folder or folder in (".", "..") or Path(folder).name != folder:
            continue
        entry = steamapps / "common" / folder / "_v2-entry-point"
        if entry.is_file() and os.access(entry, os.X_OK):
            return entry
    raise RuntimeError(tr("run_exe.steam_runtime_missing", appid=appid))


def run_steam_patch(
    target: SteamPatchTarget,
    exe_path: Path,
    *,
    cancel_flag: Callable[[], bool] | None = None,
) -> int:
    if cancel_flag and cancel_flag():
        raise RuntimeError(tr("run_exe.cancelled"))
    suffix = exe_path.suffix.lower()
    if suffix not in (".exe", ".msi") or not exe_path.is_file():
        raise RuntimeError(tr("run_exe.invalid_local_file"))
    exe_path = exe_path.resolve()
    prefix = target.prefix
    if not (prefix / "system.reg").is_file() or not (prefix / "drive_c").is_dir():
        raise RuntimeError(tr("run_exe.steam_prefix_missing"))
    if running_game_prefixes([prefix]):
        raise RuntimeError(tr("run_exe.steam_prefix_busy"))

    proton = _selected_proton(target)
    runtime = _installed_runtime(proton, target.paths.steam_root)
    env = clean_child_env()
    for key in ("WINEPREFIX", "PROTONPATH", "GAMEID", "STORE", "SteamGameId", "STEAM_COMPAT_TOOL_PATHS"):
        env.pop(key, None)
    env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(target.paths.steam_root)
    env["STEAM_COMPAT_DATA_PATH"] = str(prefix.parent)
    env["STEAM_COMPAT_INSTALL_PATH"] = str(target.game_exe.parent if target.game_exe else exe_path.parent)
    env["SteamAppId"] = str(target.appid)
    # runinprefix uses the existing Wine prefix without reconfiguring it as a new game launch.
    args = [str(exe_path)] if suffix == ".exe" else [
        "msiexec", "/i", str(PureWindowsPath("Z:/", *exe_path.parts[1:])),
    ]
    if cancel_flag and cancel_flag():
        raise RuntimeError(tr("run_exe.cancelled"))
    proc = subprocess.Popen(
        [str(runtime), "--verb=waitforexitandrun", "--", str(proton / "proton"), "runinprefix", *args],
        cwd=exe_path.parent, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, start_new_session=True,
    )
    return drain_stream_lines(proc, cancel_flag, logging.debug, tr("run_exe.cancelled"))
