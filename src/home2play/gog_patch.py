"""Read-only preflight for local GOG patchers and the selected game's Wine prefix."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from .game_root import infer_game_root_from_exe

_PATCH_BUILD = re.compile(r"^patch_.+_\(([0-9]+)\)_to_.+_\(([0-9]+)\)\.exe$", re.IGNORECASE | re.ASCII)
_GOG_INFO = re.compile(r"goggame-([0-9]{1,20})\.info", re.IGNORECASE | re.ASCII)
_GOG_KEY = re.compile(
    r"^\[software(?:\\+wow6432node)?\\+gog\.com\\+games\\+([0-9]{1,20})\]",
    re.IGNORECASE | re.ASCII,
)
_REG_PATH = re.compile(r'^"(?:path|installlocation)"\s*=\s*"([^"]+)"', re.IGNORECASE)
_MAX_REGISTRY = 16 * 1024 * 1024


@dataclass(frozen=True)
class GogPatch:
    source_build: str
    target_build: str


def identify_gog_patch(path: Path) -> GogPatch | None:
    match = _PATCH_BUILD.fullmatch(path.name)
    return GogPatch(*match.groups()) if match else None


def _product_ids(game_dir: Path) -> set[str]:
    # Only inspect the selected installation; ambiguous base/DLC markers remain unverified.
    return {
        match.group(1)
        for p in game_dir.glob("goggame-*.info")
        if (match := _GOG_INFO.fullmatch(p.name)) and p.is_file() and not p.is_symlink()
    }


def gog_installation(game_exe: Path | None) -> tuple[Path, str] | None:
    if game_exe is None or not game_exe.is_file():
        return None
    try:
        game_dir = game_exe.parent
        ids = _product_ids(game_dir)
        if not ids:
            game_dir = infer_game_root_from_exe(game_exe)
            ids = _product_ids(game_dir)
    except (OSError, ValueError):
        return None
    return (game_dir, ids.pop()) if len(ids) == 1 else None


def gog_registration(prefix: Path, game_exe: Path | None) -> str:
    """Return registered, missing, different_path, or unknown. Never modify the prefix."""
    source = gog_installation(game_exe)
    if source is None or not (prefix / "drive_c").is_dir():
        return "unknown"
    game_dir, product_id = source
    found = False
    readable = False
    mismatch = False
    for registry in (prefix / "system.reg", prefix / "user.reg"):
        try:
            if registry.is_symlink() or not registry.is_file() or registry.stat().st_size > _MAX_REGISTRY:
                continue
            with registry.open(encoding="utf-8", errors="replace") as handle:
                data = handle.read(_MAX_REGISTRY + 1)
            if len(data) > _MAX_REGISTRY or not data.startswith("WINE REGISTRY Version"):
                continue
        except OSError:
            continue
        readable = True
        in_product = False
        for line in data.splitlines():
            if line.startswith("["):
                section = _GOG_KEY.match(line)
                in_product = bool(section and section.group(1) == product_id)
                found |= in_product
            elif in_product and (entry := _REG_PATH.match(line)):
                path = PureWindowsPath(entry.group(1).replace("\\\\", "\\"))
                if not path.is_absolute() or len(path.drive) != 2 or ".." in path.parts:
                    continue
                drive = prefix / "dosdevices" / path.drive.lower()
                if not drive.is_dir() and path.drive.lower() == "c:":
                    drive = prefix / "drive_c"
                if not drive.is_dir():
                    # The installer may have registered a temporary D: drive that no longer exists.
                    mismatch = True
                    continue
                try:
                    installed_at = drive.joinpath(*path.parts[1:]).resolve(strict=True)
                    if installed_at == game_dir.resolve() or (
                        game_exe is not None and game_exe.resolve().is_relative_to(installed_at)
                    ):
                        return "registered"
                    mismatch = True
                except FileNotFoundError:
                    mismatch = True
                except (OSError, RuntimeError):
                    continue
    if found:
        return "different_path" if mismatch else "unknown"
    return "missing" if readable else "unknown"
