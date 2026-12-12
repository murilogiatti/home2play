"""Infer the game directory from the executable layout."""

from __future__ import annotations

import os
from pathlib import Path

from .library import LIBRARY_DIRNAMES, LIBRARY_DIRNAMES_LOWER

_SUBDIR_NAMES = {
    "win64",
    "win32",
    "x64",
    "x86",
    "bin",
    "binaries",
    "shipping",
    "retail",
    "build",
    "release",
    "engine",
}


_FORBIDDEN_ROOT_NAMES = {
    ".config",
    ".var",
    ".local",
    *LIBRARY_DIRNAMES_LOWER,
    "heroic",
    "lutris",
    "prefixes",
    "wine-prefixes",
    "bottles",
    "faugus",
    "faugus-launcher",
    "umu",
    "steam",
    "hydralauncher",
}


def _dir_has_game_exe(directory: Path, max_depth: int = 3) -> bool:
    """Return True if directory contains a .exe or .bat file within max_depth levels."""
    stack: list[tuple[Path, int]] = [(directory, 0)]
    while stack:
        cur, depth = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    name_low = entry.name.lower()
                    if entry.is_file(follow_symlinks=False):
                        if name_low.endswith((".exe", ".bat")):
                            return True
                    elif (
                        depth + 1 < max_depth
                        and entry.is_dir(follow_symlinks=False)
                        and not entry.name.startswith(".")
                        and name_low != "drive_c"
                    ):
                        stack.append((Path(entry.path), depth + 1))
        except OSError:
            continue
    return False


def _is_unreal_game_root(directory: Path) -> bool:
    """An Unreal Engine game root: Engine/ next to <Project>/Binaries (one game, not a container)."""
    try:
        if not (directory / "Engine").is_dir():
            return False
        with os.scandir(directory) as it:
            return any(
                entry.is_dir(follow_symlinks=False)
                and entry.name != "Engine"
                and (Path(entry.path) / "Binaries").is_dir()
                for entry in it
            )
    except OSError:
        return False


def _looks_like_multi_game_container(directory: Path) -> bool:
    """Return True if directory is a Syncthing root or contains multiple game subfolders."""
    if directory == directory.parent:
        return False
    try:
        if (directory / ".stfolder").exists() or (directory / ".stfolder").is_symlink():
            return True
    except OSError:
        pass
    if _is_unreal_game_root(directory):
        return False
    game_subdirs = 0
    try:
        with os.scandir(directory) as it:
            for entry in it:
                if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                    continue
                low = entry.name.lower()
                if low in _SUBDIR_NAMES or low in _FORBIDDEN_ROOT_NAMES:
                    continue
                if _dir_has_game_exe(Path(entry.path)):
                    game_subdirs += 1
                    if game_subdirs >= 2:
                        return True
    except OSError:
        return False
    return False


def infer_game_root_from_exe(exe_path: Path) -> Path:
    """Infer the top-level game folder from an executable path."""
    home = Path.home()
    home_resolved = home.resolve()
    known_containers = {
        p.resolve()
        for p in (
            home,
            home / "Games",
            *(home / name / sub for name in LIBRARY_DIRNAMES for sub in ("", "Games", "Prefixes", "Caches")),
            home / "Downloads",
            home / "Syncthing",
            home / "Desktop",
            home / "Documents",
            home / "Music",
            home / "Pictures",
            home / "Videos",
            home / "Public",
            home / "Templates",
            Path("/tmp"),
            Path("/var/tmp"),
            Path("/mnt"),
            Path("/var/mnt"),
            Path("/media"),
            Path("/run/media"),
        )
    }
    resolved = exe_path.resolve()
    if any(part.lower() == "drive_c" for part in resolved.parts):
        raise ValueError(
            f"O executável está dentro de um prefixo Wine (drive_c): {resolved}. "
            "Mova o jogo para uma pasta própria antes de migrar."
        )
    tmp_containers = {Path("/tmp").resolve(), Path("/var/tmp").resolve()}

    # Detect real mount roots or home2play library roots anywhere above the executable.
    real_mount: Path | None = None
    media_prefixes = (
        ("/", "run", "media"),
        ("/", "media"),
        ("/", "mnt"),
        ("/", "var", "mnt"),
    )
    for parent in resolved.parents:
        if (
            parent == Path("/")
            or parent in tmp_containers
            or parent == home_resolved
            or parent in home_resolved.parents
        ):
            continue
        try:
            is_mount = os.path.ismount(parent)
            has_lib = (parent / "library.json").is_file()
        except OSError:
            is_mount = False
            has_lib = False
        if is_mount or has_lib:
            if is_mount and real_mount is None and any(parent.parts[: len(pfx)] == pfx for pfx in media_prefixes):
                real_mount = parent
            for extra in (
                parent,
                parent / "Games",
                *(parent / name / sub for name in LIBRARY_DIRNAMES for sub in ("", "Games", "Prefixes", "Caches")),
            ):
                try:
                    known_containers.add(extra.resolve() if extra.exists() or extra.is_symlink() else extra)
                except OSError:
                    known_containers.add(extra)
            if real_mount is not None and has_lib:
                break

    def _is_media_mount_container(p: Path) -> bool:
        if p == Path("/") or p in tmp_containers or p == home_resolved or p in home_resolved.parents:
            return False
        try:
            if os.path.ismount(p) or (p / "library.json").is_file():
                return True
        except OSError:
            pass
        in_media_tree = (
            p.parts[:3] == ("/", "run", "media")
            or p.parts[:2] == ("/", "media")
            or p.parts[:2] == ("/", "mnt")
            or p.parts[:3] == ("/", "var", "mnt")
        )
        if real_mount is not None:
            return in_media_tree and (p == real_mount or p in real_mount.parents)
        return (
            (p.parts[:3] == ("/", "run", "media") and len(p.parts) <= 5)
            or (p.parts[:2] == ("/", "media") and len(p.parts) <= 4)
            or (p.parts[:2] == ("/", "mnt") and len(p.parts) <= 3)
            or (p.parts[:3] == ("/", "var", "mnt") and len(p.parts) <= 4)
        )

    def _is_container(p: Path) -> bool:
        if p in known_containers or _is_media_mount_container(p):
            return True
        if (
            p.name.lower() in ("games", "prefixes", "caches", *LIBRARY_DIRNAMES_LOWER)
            and _is_media_mount_container(p.parent)
        ):
            return True
        return (
            p.name.lower() == "games"
            and p.parent.name.lower() in LIBRARY_DIRNAMES_LOWER
            and _is_media_mount_container(p.parent.parent)
        )

    if _is_container(resolved.parent) or _looks_like_multi_game_container(resolved.parent):
        raise ValueError(
            f"O executável está solto diretamente em {resolved.parent}; "
            "coloque-o dentro de uma subpasta própria antes de migrar."
        )
    candidate = resolved.parent
    for parent in resolved.parents:
        if parent == parent.parent:
            continue
        if _is_container(parent):
            break
        if parent.parent in tmp_containers:
            rel_parts = resolved.relative_to(parent).parts
            if len(rel_parts) == 1 or rel_parts[0].lower() in _SUBDIR_NAMES:
                candidate = parent
                break
            while (
                candidate.name.lower() in _SUBDIR_NAMES
                and candidate.parent != candidate
                and candidate.parent != parent
            ):
                candidate = candidate.parent
            break
        if _is_container(parent.parent) or _looks_like_multi_game_container(parent.parent):
            candidate = parent
            break
    else:
        while (
            candidate.name.lower() in _SUBDIR_NAMES
            and candidate.parent != candidate
            and not _is_container(candidate.parent)
            and not _looks_like_multi_game_container(candidate.parent)
        ):
            candidate = candidate.parent
    if (
        candidate.name.lower() in _FORBIDDEN_ROOT_NAMES
        or _is_container(candidate)
        or _looks_like_multi_game_container(candidate)
    ):
        raise ValueError(f"Raiz inferida inválida ou protegida para migração: {candidate}")
    return candidate
