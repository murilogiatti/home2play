"""Read installed game versions from bounded local metadata. No downloads or execution."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path, PureWindowsPath

import vdf

from .game_root import infer_game_root_from_exe
from .pe_product_version import pe_product_versions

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


_DOTTED = re.compile(r"(?<![0-9])([0-9]+(?:\.[0-9]+){1,4})(?![0-9])", re.ASCII)
_ENGINE_BUILD = re.compile(r"(?i)(?:\+\+UE[0-9]|\bUnreal[ _]+Engine\b|\bUnity[ _]+(?:Engine|Editor)\b)")
_GAME_INI = re.compile(r"^\s*ProjectVersion\s*=\s*(.*?)\s*$", re.IGNORECASE)
_PROJECT = "/script/enginesettings.generalprojectsettings"
_BOOTSTRAP_SUFFIX = re.compile(r"-(?:win64|win32|linux)-(?:shipping|test|development)$", re.IGNORECASE)


def _human_version(raw: object, *, ignore_default: bool = False) -> str:
    value = clean_version(raw)
    match = _DOTTED.search(value)
    if not match or _ENGINE_BUILD.search(value):
        return ""
    if ignore_default and match.group(1) in ("0.0", "0.0.0", "0.0.0.0", "1.0.0", "1.0.0.0"):
        return ""
    return value


def _project_version(path: Path) -> str:
    section = ""
    versions = set()
    for raw in _read(path).splitlines():
        line = raw.strip()
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
        elif section == _PROJECT and (match := _GAME_INI.fullmatch(line)):
            if version := _human_version(match.group(1).strip('"'), ignore_default=True):
                versions.add(version)
    return versions.pop() if len(versions) == 1 else ""


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def _windows_version(exe: Path, display_name: str) -> str:
    identities = {_key(_BOOTSTRAP_SUFFIX.sub("", exe.stem)), _key(display_name)} - {""}
    versions = set()
    for product, raw_version in pe_product_versions(exe):
        # Reject generic engine/bootstrap names and versions of a different publisher product.
        if _key(product) in identities and _key(product) not in ("unrealengine", "unity", "bootstrappackagedgame"):
            if version := _human_version(raw_version, ignore_default=True):
                versions.add(version)
    return versions.pop() if len(versions) == 1 else ""


_UNINSTALL_KEY = re.compile(
    r"^\[software(?:\\+wow6432node)?\\+microsoft\\+windows\\+currentversion\\+uninstall\\+[^\\\]]+\]",
    re.IGNORECASE,
)
_REG_VALUE = re.compile(r'^"(displayname|displayversion|installlocation)"\s*=\s*"((?:[^"\\]|\\.)*)"$', re.IGNORECASE)
_REG_LIMIT = 8 * 1024 * 1024


def _registry_version(prefix: Path, roots: set[Path], display_name: str) -> str:
    """Use installer metadata only when title and exact game directory both agree."""
    if not roots or not _key(display_name) or not (prefix / "drive_c").is_dir():
        return ""

    def version_from(values: dict[str, str]) -> str:
        if _key(values.get("displayname", "")) != _key(display_name):
            return ""
        path = PureWindowsPath(values.get("installlocation", ""))
        if not path.is_absolute() or not re.fullmatch(r"[a-zA-Z]:", path.drive) or ".." in path.parts:
            return ""
        drive = prefix / "dosdevices" / path.drive.lower()
        if path.drive.lower() == "c:" and not drive.is_dir():
            drive = prefix / "drive_c"
        try:
            target = drive.joinpath(*path.parts[1:]).resolve(strict=True)
        except (OSError, RuntimeError):
            return ""
        return _human_version(values.get("displayversion")) if target in roots else ""

    versions: set[str] = set()
    for registry in (prefix / "system.reg", prefix / "user.reg"):
        try:
            if not registry.is_file() or registry.is_symlink() or registry.stat().st_size > _REG_LIMIT:
                continue
            with registry.open("rb") as handle:
                data = handle.read(_REG_LIMIT + 1)
            if len(data) > _REG_LIMIT or not data.startswith(b"WINE REGISTRY Version "):
                continue
        except OSError:
            continue
        values: dict[str, str] = {}
        section = False
        for line in data.decode("utf-8", errors="replace").splitlines() + ["["]:
            if line.startswith("["):
                if section and (value := version_from(values)):
                    versions.add(value)
                section = bool(_UNINSTALL_KEY.match(line))
                values = {}
            elif section and (field := _REG_VALUE.fullmatch(line)):
                key, value = field.groups()
                values[key.casefold()] = value.replace(r'\\', chr(92)).replace(r'\"', '"')
    return versions.pop() if len(versions) == 1 else ""


def installed_game_version(
    exe: Path, steam: dict[tuple[Path, str], GameVersion], *, game_dir: Path | None = None,
    launcher_version: str = "", display_name: str = "", prefix: Path | None = None,
) -> GameVersion | None:
    if not exe.is_absolute() or not exe.is_file():
        return None
    path = exe.resolve()
    if version := _human_version(launcher_version):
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
    location = _steam_location(path)
    fallback = steam.get(location) if location is not None else None
    windows: set[str] = set()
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
                # Some releases use "version" for their numeric metadata schema.
                version = _human_version(data.get("versionName")) or _human_version(data.get("gameVersion"))
                raw_build = str(data.get("buildId", ""))
                build = raw_build if (raw_build.isascii() and raw_build.isdigit()
                                      and 1 <= len(raw_build) <= 24 and int(raw_build) > 0) else ""
                if version:
                    return GameVersion("gog", version=version, build=build)
                if build:
                    fallback = fallback or GameVersion("gog", build=build)
        script = _read(root / "game" / "options.rpy")
        versions = {_human_version(match.group(1)) for match in _RENPY.finditer(script)} - {""}
        if len(versions) == 1:
            return GameVersion("renpy", version=versions.pop())
        # Also look below the single project stem used by common Unreal packaged layouts.
        stem = _BOOTSTRAP_SUFFIX.sub("", exe.stem)
        project_roots = {root, root / stem}
        for parent in path.parents:
            if parent.name.lower() == "binaries" and parent.parent.is_relative_to(root):
                project_roots.add(parent.parent)
                break
        project_versions = {_project_version(folder / "Config" / "DefaultGame.ini") for folder in project_roots} - {""}
        if len(project_versions) == 1:
            return GameVersion("unreal", version=project_versions.pop())
        if len(project_versions) > 1:
            return fallback
        binaries = (root / stem / "Binaries" / "Win64", root / "Binaries" / "Win64")
        for folder in binaries:
            target = folder / f"{stem}-Win64-Shipping.exe"
            if target != path and (version := _windows_version(target, display_name or stem)):
                windows.add(version)
    if len(windows) == 1:  # Prefer the actual packaged game, not the bootstrap executable.
        return GameVersion("product", version=windows.pop())
    if not windows and (version := _windows_version(path, display_name)):
        return GameVersion("product", version=version)
    if len(windows) > 1:
        return fallback
    if prefix is not None:
        roots = {root for root in candidates if path.is_relative_to(root)}
        if version := _registry_version(prefix, roots, display_name):
            return GameVersion("registry", version=version)
    return fallback
