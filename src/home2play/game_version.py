"""Read installed game versions from bounded local metadata. No downloads or execution."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

import vdf

from .game_root import infer_game_root_from_exe

_LIMIT = 128 * 1024
_SAFE = re.compile(r"[\w .+()_-]{1,96}", re.ASCII)
_STEAM_MANIFEST = re.compile(r"appmanifest_([0-9]+)\.acf", re.ASCII)
_GOG_INFO = re.compile(r"goggame-([0-9]{1,20})\.info", re.ASCII)
_RENPY = re.compile(r"""^\s*define\s+config\.version\s*=\s*['"]([^'"]+)['"]\s*(?:#.*)?$""", re.MULTILINE)


@dataclass(frozen=True)
class GameVersion:
    source: str
    version: str = ""
    build: str = ""


def clean_version(value: object) -> str:
    value = value if isinstance(value, str) else ""
    normalized = value.strip()
    return normalized if _SAFE.fullmatch(normalized) and re.search(r"[0-9]", normalized) else ""


def _read(path: Path) -> str:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _LIMIT:
            return ""
        with path.open(encoding="utf-8-sig") as f:
            data = f.read(_LIMIT + 1)
        return data if len(data) <= _LIMIT else ""
    except (OSError, UnicodeError):
        return ""


def _record(path: Path) -> dict[str, object]:
    try:
        value = json.loads(_read(path))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _steam_location(exe: Path) -> tuple[Path, str] | None:
    for game in exe.parents:
        if game.parent.name == "common" and game.parent.parent.name == "steamapps":
            return game.parent.parent, game.name
    return None


def steam_builds(executables: Iterable[Path]) -> dict[tuple[Path, str], GameVersion]:
    """Read each Steam library at most once; identify a title by its actual folder, not shortcut id."""
    wanted: dict[Path, set[str]] = {}
    for exe in executables:
        try:
            if not exe.is_absolute() or not exe.is_file():
                continue
            if location := _steam_location(exe.resolve()):
                wanted.setdefault(location[0], set()).add(location[1])
        except (OSError, RuntimeError):
            continue
    versions: dict[tuple[Path, str], GameVersion] = {}
    ambiguous: set[tuple[Path, str]] = set()
    for steamapps, names in wanted.items():
        for manifest_path in islice(steamapps.glob("appmanifest_*.acf"), 2048):
            # Steam only considers app state files directly in steamapps.
            if not (match := _STEAM_MANIFEST.fullmatch(manifest_path.name)):
                continue
            try:
                state = vdf.loads(_read(manifest_path)).get("AppState")
            except (ValueError, SyntaxError):
                continue
            if not isinstance(state, dict) or str(state.get("appid")) != match.group(1):
                continue
            name = state.get("installdir")
            if not isinstance(name, str) or name not in names:
                continue
            flags, build = str(state.get("StateFlags", "")), str(state.get("buildid", ""))
            if not flags.isascii() or not flags.isdigit() or len(flags) > 10 or not (int(flags) & 4):
                continue
            if not build.isascii() or not build.isdigit() or not (1 <= len(build) <= 24) or int(build) == 0:
                continue
            key = (steamapps, name)
            if key in versions:
                ambiguous.add(key)
            versions[key] = GameVersion("steam", build=build)
    return {key: info for key, info in versions.items() if key not in ambiguous}


def installed_game_version(
    exe: Path, steam: dict[tuple[Path, str], GameVersion], *, game_dir: Path | None = None,
    launcher_version: str = "",
) -> GameVersion | None:
    if not exe.is_absolute() or not exe.is_file():
        return None
    path = exe.resolve()
    if (location := _steam_location(path)) and location in steam:
        return steam[location]
    if version := clean_version(launcher_version):
        return GameVersion("heroic", version=version)

    # Prefer the explicit game directory when present. Fall back to a bounded root inference.
    candidates = [game_dir.resolve() if game_dir is not None else path.parent]
    if game_dir is None:
        try:
            inferred = infer_game_root_from_exe(path)
        except (OSError, ValueError):
            inferred = None
        if inferred and inferred not in candidates:
            candidates.append(inferred)
    for root in candidates:
        if not path.is_relative_to(root):
            continue
        ids = [(f, match.group(1)) for f in islice(root.glob("goggame-*.info"), 32)
               if (match := _GOG_INFO.fullmatch(f.name)) and not f.is_symlink()]
        if len(ids) == 1:
            info_file, product = ids[0]
            data = _record(info_file)
            declared = data.get("gameId")
            if declared is None or str(declared) == product:
                version = clean_version(data.get("version") or data.get("versionName"))
                raw_build = str(data.get("buildId", ""))
                build = raw_build if (raw_build.isascii() and raw_build.isdigit()
                                      and 1 <= len(raw_build) <= 24 and int(raw_build) > 0) else ""
                if version or build:
                    return GameVersion("gog", version=version, build=build)
        script = _read(root / "game" / "options.rpy")
        versions = {clean_version(match.group(1)) for match in _RENPY.finditer(script)} - {""}
        if len(versions) == 1:
            return GameVersion("renpy", version=versions.pop())
    return None
