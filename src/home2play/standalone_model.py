"""Standalone game model, library/path resolution, manifest/index I/O, and listing memo."""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import os
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import library as _lib
from .app_paths import data_dir, env
from .fsutil import (
    atomic_write_text,
    desktop_exec_tokens,
    is_within,
    sanitize_dir_name,
    slugify,
)
from .library import (
    find_library_root,
    internal_library_root,
    list_mount_points,
)
from .manifest import (
    MANIFEST_V2,
    decode_path,
    is_manifest_name,
    read_manifest_fields,
    sanitize_uid,
    write_manifest_v2,
)
from .steam_paths import (
    dir_size_bytes,
    find_proton_binary,
    find_steam_root,
    resolve_proton_dir,
)
from .steam_vdf import ShortcutEntry, _strip_vdf_quotes

_DEFAULT_GAMES_DIR = Path.home() / "Games"


_DEFAULT_PREFIXES_DIR = _DEFAULT_GAMES_DIR / ".prefixes"


_DEFAULT_APPLICATIONS_DIR = Path.home() / ".local" / "share" / "applications"


GAMES_DIR = _DEFAULT_GAMES_DIR


PREFIXES_DIR = _DEFAULT_PREFIXES_DIR


APPLICATIONS_DIR = _DEFAULT_APPLICATIONS_DIR


_UMU_PATH = Path("runtime/umu/umu-run")


UMU_RUN_PATH = data_dir() / _UMU_PATH


_LIBRARY_INDEX_DIR = ".deckinstall-library"


def get_applications_dir() -> Path:
    """Return the desktop applications directory (respecting monkeypatching and XDG_DATA_HOME)."""
    if APPLICATIONS_DIR != _DEFAULT_APPLICATIONS_DIR:
        return APPLICATIONS_DIR
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return Path(xdg_data).expanduser() / "applications"
    return Path.home() / ".local" / "share" / "applications"


def _games_dir_overridden() -> bool:
    """True when the games folder is overridden (HOME2PLAY_GAMES_DIR, GAMES_DIR or a patched
    get_games_dir): games, prefixes and caches then live side by side inside that folder."""
    return get_games_dir() != internal_library_root() / _lib.GAMES


def get_games_dir() -> Path:
    """Return the games directory of the internal library (under the internal library root).

    HOME2PLAY_GAMES_DIR or a patched GAMES_DIR selects a single-folder layout (<dir>, <dir>/.prefixes).
    """
    env_dir = env("GAMES_DIR").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if GAMES_DIR != _DEFAULT_GAMES_DIR:
        return GAMES_DIR
    return internal_library_root() / _lib.GAMES


def get_prefixes_dir() -> Path:
    """Return the Wine prefixes directory of the internal library."""
    env_dir = env("GAMES_DIR").strip()
    if env_dir:
        return get_games_dir() / ".prefixes"
    if PREFIXES_DIR != _DEFAULT_PREFIXES_DIR:
        return PREFIXES_DIR
    if _games_dir_overridden():
        return get_games_dir() / ".prefixes"
    return internal_library_root() / _lib.PREFIXES


def get_shader_caches_dir() -> Path:
    """Return the shader caches directory of the internal library."""
    if _games_dir_overridden():
        return get_games_dir() / ".caches"
    return internal_library_root() / _lib.CACHES


_LISTING_MEMO: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_LISTING_MEMO", default=None,
)


@contextmanager
def _listing_memo() -> Iterator[dict[str, Any]]:
    """Per-listing memo for mounts, library.json roots and Desktop dir (discarded after the call)."""
    existing = _LISTING_MEMO.get()
    if existing is not None:
        yield existing
        return
    memo: dict[str, Any] = {"disk_roots": None, "lib_roots": {}, "desktop_dir": None}
    token = _LISTING_MEMO.set(memo)
    try:
        yield memo
    finally:
        _LISTING_MEMO.reset(token)


def _library_roots_on_disks() -> list[Path]:
    """Return library roots on mounted disks (not the internal one)."""
    memo = _LISTING_MEMO.get()
    if memo is not None and memo["disk_roots"] is not None:
        return list(memo["disk_roots"])
    roots: list[Path] = []
    if _games_dir_overridden():
        return roots
    for mount in list_mount_points():
        roots.extend(root for root, _data in _lib.disk_libraries(mount))
    if memo is not None:
        memo["disk_roots"] = list(roots)
    return roots


def _find_library_root_cached(game_dir: Path) -> Path | None:
    memo = _LISTING_MEMO.get()
    if memo is None:
        return find_library_root(game_dir)
    cache: dict[Path, Path | None] = memo["lib_roots"]
    parent = game_dir.parent
    if parent not in cache:
        cache[parent] = find_library_root(game_dir)
    return cache[parent]


def _games_roots_for(game_dir: Path) -> list[Path]:
    """Games folders home2play manages: empty wrappers are pruned up to (not including) them."""
    roots = [get_games_dir()]
    lib_root = _find_library_root_cached(game_dir)
    if lib_root is not None:
        roots.append(lib_root / _lib.GAMES)
    return roots


def _managed_roots(sub: str, game_dir: Path | None = None) -> list[Path]:
    """Folders where home2play may keep prefixes (sub=Prefixes) or caches (sub=Caches)."""
    roots = [get_prefixes_dir()] if sub == _lib.PREFIXES else [get_shader_caches_dir()]
    roots.append(_lib.internal_library_root() / sub)
    roots.extend(r / sub for r in _library_roots_on_disks())
    if game_dir is not None:
        lib_root = _find_library_root_cached(game_dir)
        if lib_root is not None:
            roots.append(lib_root / sub)
    out: list[Path] = []
    for r in roots:
        if r not in out:
            out.append(r)
    return out


def get_game_cache_dir(game_dir: Path) -> Path:
    """Return the centralized shader cache directory for a standalone game directory."""
    safe_name = sanitize_dir_name(game_dir.name)
    try:
        resolved = str(game_dir.resolve())
    except OSError:
        resolved = str(game_dir)
    dir_hash = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]
    return get_shader_caches_dir() / f"{safe_name}-{dir_hash}"


@dataclass
class StandaloneGame:
    """Metadata for a standalone game managed outside Steam via umu-run."""

    name: str
    game_dir: Path
    exe_path: Path
    prefix_dir: Path
    proton_name: str
    steam_appid: int | None
    winedlloverrides: str
    launch_options: str
    launch_script: Path
    desktop_file: Path
    desktop_shortcut: Path | None = None
    cache_dir: Path | None = None
    uid: str = ""
    schema: int = 2
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class OrphanCacheEntry:
    """An orphaned shader cache directory under get_shader_caches_dir()."""

    path: Path
    size_bytes: int
    name: str = ""


def _strip_control_chars(value: str) -> str:
    """Remove CR, LF, and ASCII control characters from a string."""
    return "".join(ch for ch in value if ord(ch) >= 32 and ord(ch) != 127)


def _get_protected_dirs() -> set[Path]:
    """Return resolved paths of system/user directories that must never be moved or deleted."""
    home = Path.home()
    candidates = (
        home,
        home / "Downloads",
        home / "Desktop",
        get_desktop_dir(),
        home / "Documents",
        home / "Music",
        home / "Pictures",
        home / "Videos",
        home / "Public",
        home / "Templates",
        home / "Games",
        *(home / _lib.LIBRARY_DIRNAME / sub for sub in ("", "Games", "Prefixes", "Caches")),
        get_games_dir(),
        home / "Syncthing",
        Path("/"),
        Path("/tmp"),
        Path("/var/tmp"),
        Path("/mnt"),
        Path("/var/mnt"),
        Path("/media"),
        Path("/run/media"),
    )
    protected: set[Path] = set()
    for candidate in candidates:
        try:
            protected.add(candidate.resolve())
        except OSError:
            protected.add(candidate)
    return protected


def _is_protected_dir(path: Path) -> bool:
    """Return True if path is a protected directory, library root, mountpoint, or Syncthing root."""
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    if resolved in _get_protected_dirs():
        return True
    if resolved.parent in (Path("/mnt"), Path("/var/mnt"), Path("/media")):
        return True
    try:
        if (resolved / ".stfolder").exists() or (resolved / "library.json").is_file():
            return True
    except OSError:
        return False
    try:
        home_resolved = Path.home().resolve()
        tmp_resolved = {Path("/tmp").resolve(), Path("/var/tmp").resolve()}
        if (
            resolved != Path("/")
            and resolved != home_resolved
            and resolved not in home_resolved.parents
            and resolved not in tmp_resolved
            and os.path.ismount(resolved)
        ):
            return True
    except OSError as exc:
        logging.debug("Could not check mount point for %s: %s", resolved, exc)
    return False


def _resolve_proton_path(proton_name: str) -> str:
    """Resolve a Proton tool name to a filesystem path for PROTONPATH when possible."""
    name = proton_name.strip()
    if not name:
        # "Default (newest)": the newest installed UMU-Proton, looked up on every run.
        from .runtime_manager import list_default_proton_dirs

        newest = list_default_proton_dirs()
        if newest:
            return str(newest[0])
        steam_root = find_steam_root()
        proton = find_proton_binary(steam_root, include_custom=False) if steam_root is not None else None
        return str(proton.parent) if proton is not None else "UMU-Proton"
    resolved = resolve_proton_dir(name)
    return str(resolved) if resolved is not None else name


def resolve_standalone_proton_fallback(game: StandaloneGame) -> tuple[Path | None, str | None]:
    """Resolve game.proton_name or fall back to the default Proton (the newest UMU-Proton)."""
    from .runtime_manager import list_default_proton_dirs

    pinned_name = game.proton_name.strip()
    if pinned_name:
        resolved_str = _resolve_proton_path(pinned_name)
        resolved_path = Path(resolved_str)
        if resolved_path.is_dir() and (resolved_path / "proton").is_file():
            return (resolved_path, None)

    candidates = list_default_proton_dirs()
    if candidates:
        fallback_dir = candidates[0]
        return (fallback_dir, fallback_dir.name if pinned_name else None)
    return (None, None)


def resolve_umu_game_id(
    steam_appid: int | None,
    store: str = "",
    exe_path: Path | None = None,
    game_title: str = "",
    db_path: Path | None = None,
    codename: str = "",
) -> tuple[str, str]:
    """Return (GAMEID, STORE) for umu-run given an optional Steam AppID, store and store id."""
    cleaned_store = store.strip()
    if isinstance(steam_appid, int) and not isinstance(steam_appid, bool) and steam_appid > 0:
        return f"umu-{steam_appid}", cleaned_store or "steam"

    if codename.strip() and cleaned_store:
        from .runtime_manager import lookup_umu_codename

        by_id = lookup_umu_codename(codename, cleaned_store, db_path=db_path)
        if by_id is not None and by_id.umu_id.strip():
            return by_id.umu_id.strip(), cleaned_store

    if exe_path is not None or game_title.strip():
        from .runtime_manager import lookup_umu_database

        hit = lookup_umu_database(
            exe_path=exe_path,
            game_title=game_title,
            store=cleaned_store,
            db_path=db_path,
        )
        if hit is not None and hit.umu_id.strip():
            return hit.umu_id.strip(), cleaned_store or hit.store.strip() or "none"

    return "umu-default", cleaned_store or "none"


estimate_dir_size = dir_size_bytes


def _desktop_points_to_game_dir(desktop_path: Path, target_game_dir: Path) -> bool:
    """Return True if an existing .desktop file points to target_game_dir."""
    try:
        target_resolved = target_game_dir.resolve()
        text = desktop_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    exec_line = ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("Path="):
            path_val = stripped[5:].strip()
            if path_val:
                try:
                    return Path(path_val).resolve() == target_resolved
                except OSError:
                    return False
        elif stripped.startswith("Exec="):
            exec_line = stripped[5:].strip()
    if exec_line:
        tokens = desktop_exec_tokens(exec_line)
        if tokens:
            try:
                return Path(tokens[0]).parent.resolve() == target_resolved
            except OSError:
                return False
    return False


def _resolve_desktop_file_path(clean_name: str, target_game_dir: Path) -> Path:
    """Return a unique .desktop path, disambiguating if slug collides with another game_dir."""
    apps_dir = get_applications_dir()
    slug = slugify(clean_name)
    candidate = apps_dir / f"deckinstall-{slug}.desktop"
    if not candidate.exists() or _desktop_points_to_game_dir(candidate, target_game_dir):
        return candidate
    try:
        key = str(target_game_dir.resolve())
    except OSError:
        key = str(target_game_dir)
    short_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:8]
    hashed = apps_dir / f"deckinstall-{slug}-{short_hash}.desktop"
    if not hashed.exists() or _desktop_points_to_game_dir(hashed, target_game_dir):
        return hashed
    idx = 2
    while True:
        numbered = apps_dir / f"deckinstall-{slug}-{short_hash}-{idx}.desktop"
        if not numbered.exists() or _desktop_points_to_game_dir(numbered, target_game_dir):
            return numbered
        idx += 1


def _resolve_desktop_shortcut_path(safe_dir_name: str, target_game_dir: Path) -> Path:
    """Return a clean Desktop .desktop path, disambiguating with (N) only on collision."""
    desktop_dir = get_desktop_dir()
    candidate = desktop_dir / f"{safe_dir_name}.desktop"
    if not candidate.exists() or _desktop_points_to_game_dir(candidate, target_game_dir):
        return candidate
    idx = 2
    while True:
        numbered = desktop_dir / f"{safe_dir_name} ({idx}).desktop"
        if not numbered.exists() or _desktop_points_to_game_dir(numbered, target_game_dir):
            return numbered
        idx += 1


def get_desktop_dir() -> Path:
    """Return the user's Desktop directory (via xdg-user-dir DESKTOP or ~/Desktop)."""
    memo = _LISTING_MEMO.get()
    if memo is not None and memo["desktop_dir"] is not None:
        return memo["desktop_dir"]
    xdg = shutil.which("xdg-user-dir")
    result = Path.home() / "Desktop"
    if xdg:
        try:
            res = subprocess.run(
                [xdg, "DESKTOP"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            out = res.stdout.strip()
            if res.returncode == 0 and out:
                result = Path(out).expanduser()
        except Exception as exc:
            logging.debug("Could not resolve DESKTOP dir via xdg-user-dir: %s", exc)
    if memo is not None:
        memo["desktop_dir"] = result
    return result


def _write_manifest(game: StandaloneGame, *, include_menu: bool = False) -> Path:
    """Persist the game's manifest."""
    root = find_library_root(game.game_dir) or get_games_dir()
    fields = _game_fields(game)
    if include_menu:
        fields["desktop_file"] = game.desktop_file
    path, payload = write_manifest_v2(fields, root)
    game.uid = str(payload["id"])
    game.meta["created_at"] = payload["created_at"]
    return path


def _library_index_path(game_dir: Path) -> Path:
    key = hashlib.sha256(str(game_dir.resolve()).encode("utf-8")).hexdigest()
    return get_games_dir() / _LIBRARY_INDEX_DIR / f"{key}.json"


def _register_standalone_game(game: StandaloneGame, manifest_path: Path) -> None:
    """Remember an installed game's manifest even when its files stay outside ~/Games."""
    index_path = _library_index_path(game.game_dir)
    if index_path.parent.is_symlink():
        raise OSError(f"Standalone library index cannot be a symlink: {index_path.parent}")
    atomic_write_text(index_path, json.dumps({
        "manifest": str(manifest_path.resolve()),
    }) + "\n")


def _load_manifest(manifest_path: Path) -> StandaloneGame | None:
    """Load a StandaloneGame from a manifest, rejecting out-of-bounds paths."""
    fields = read_manifest_fields(manifest_path)
    if fields is None:
        return None
    try:
        game_dir: Path = fields["game_dir"]
        name = str(fields["name"])
        exe_path: Path = fields["exe_path"]
        prefix_dir: Path = fields["prefix_dir"]
        launch_script: Path = fields["launch_script"]
        if not is_within(exe_path, game_dir, strict=True):
            logging.warning("Manifest exe_path %s escapes game_dir %s", exe_path, game_dir)
            return None
        if not is_within(launch_script, game_dir, strict=True):
            logging.warning("Manifest launch_script %s escapes game_dir %s", launch_script, game_dir)
            return None
        prefix_roots = [*_managed_roots(_lib.PREFIXES, game_dir), game_dir.parent / ".prefixes", game_dir]
        if prefix_dir.is_symlink() or not any(is_within(prefix_dir, r) for r in prefix_roots):
            logging.warning("Manifest prefix_dir %s is invalid or out of bounds", prefix_dir)
            return None
        default_desktop = get_applications_dir() / f"deckinstall-{slugify(name)}.desktop"
        cand_desktop = fields["desktop_file"]
        if cand_desktop is not None and _is_safe_desktop_target(cand_desktop, get_applications_dir()):
            desktop_file = cand_desktop
        else:
            if cand_desktop is not None:
                logging.warning("Manifest desktop_file %s is invalid or out of bounds", cand_desktop)
            desktop_file = default_desktop
        cand_shortcut = fields["desktop_shortcut"]
        desktop_shortcut: Path | None = None
        if cand_shortcut is not None:
            if _is_safe_desktop_target(cand_shortcut, get_desktop_dir()):
                desktop_shortcut = cand_shortcut
            else:
                logging.warning("Manifest desktop_shortcut %s is invalid or out of bounds", cand_shortcut)
        cache_dir: Path | None = None
        cand_cache = fields["cache_dir"]
        if cand_cache is not None:
            cache_roots = [*_managed_roots(_lib.CACHES, game_dir), game_dir.parent / ".caches"]
            if any(is_within(cand_cache, r, strict=True) for r in cache_roots):
                cache_dir = cand_cache
            else:
                logging.warning("Manifest cache_dir %s is invalid or out of bounds", cand_cache)
        safe_uid = sanitize_uid(str(fields["uid"]))
        return StandaloneGame(
            name=name,
            game_dir=game_dir,
            exe_path=exe_path,
            prefix_dir=prefix_dir,
            proton_name=str(fields["proton_name"]),
            steam_appid=fields["steam_appid"],
            winedlloverrides=str(fields["winedlloverrides"]),
            launch_options=str(fields["launch_options"]),
            launch_script=launch_script,
            desktop_file=desktop_file,
            desktop_shortcut=desktop_shortcut,
            cache_dir=cache_dir,
            uid=safe_uid,
            schema=int(fields["schema"]),
            meta=dict(fields["meta"]),
        )
    except Exception as exc:
        logging.warning("Failed to load standalone manifest %s: %s", manifest_path, exc)
        return None


def owned_shortcut_appids(game: StandaloneGame) -> set[int]:
    """Steam shortcut AppIDs that belong to this game: added to Steam by home2play, or the
    shortcut it was adopted from (kept in Steam, now running the same prefix)."""
    out: set[int] = set()
    source = game.meta.get("source") or {}
    candidates = [(game.meta.get("steam") or {}).get("shortcut_appid")]
    if source.get("origin") == "steam" or source.get("kind") == "adopted":
        candidates.append(source.get("shortcut_appid"))
    for raw in candidates:
        try:
            if raw is not None and int(raw) > 0:
                out.add(int(raw))
        except (TypeError, ValueError):
            continue
    return out


def _prior_game_dirs(game: StandaloneGame) -> list[Path]:
    """Return decoded original or previously relocated game directories for a game."""
    source = game.meta.get("source") or {}
    raw_dirs: list[object] = [source.get("original_game_dir")]
    previous = source.get("previous_game_dirs")
    if isinstance(previous, list):
        raw_dirs.extend(previous)
    out: list[Path] = []
    for raw in raw_dirs:
        if not isinstance(raw, str):
            continue
        try:
            decoded = decode_path(raw, None)
        except ValueError:
            continue
        if decoded not in out:
            out.append(decoded)
    return out


def match_owned_shortcuts(
    entries: list[ShortcutEntry], games: list[StandaloneGame], user_id: str | None = None,
) -> dict[int, StandaloneGame]:
    """Associate shortcuts with a unique game using current paths, AppIDs or prior paths."""
    by_path: dict[Path, list[StandaloneGame]] = {}
    by_appid: dict[int, list[StandaloneGame]] = {}
    for g in games:
        paths = {g.exe_path, g.launch_script}
        try:
            rel_exe = g.exe_path.relative_to(g.game_dir)
        except ValueError:
            rel_exe = None
        if rel_exe is not None:
            for prior in _prior_game_dirs(g):
                paths.add(prior / rel_exe)
        for path in paths:
            if path:
                by_path.setdefault(Path(os.path.normpath(path)), []).append(g)
                by_path.setdefault(Path(os.path.realpath(path)), []).append(g)
        account = (g.meta.get("steam") or {}).get("user_id")
        if not account or user_id is None or str(account) == user_id:
            for appid in owned_shortcut_appids(g):
                by_appid.setdefault(appid, []).append(g)
    owned: dict[int, StandaloneGame] = {}
    for entry in entries:
        exe = Path(os.path.normpath(_strip_vdf_quotes(entry.exe)))
        if not exe.is_absolute():
            continue
        candidates = {
            g.game_dir: g
            for g in [
                *by_path.get(exe, ()),
                *by_path.get(Path(os.path.realpath(exe)), ()),
                *by_appid.get(entry.appid_u32, ()),
            ]
        }
        if len(candidates) == 1:
            owned[entry.appid_u32] = next(iter(candidates.values()))
    return owned


def primary_owned_shortcuts(
    entries: list[ShortcutEntry], owned: dict[int, StandaloneGame],
) -> dict[Path, ShortcutEntry]:
    """Choose one Steam entry per managed game, preferring its current executable."""
    primary: dict[Path, ShortcutEntry] = {}
    priorities: dict[Path, bool] = {}
    for entry in entries:
        game = owned.get(entry.appid_u32)
        if game is None:
            continue
        current = os.path.realpath(_strip_vdf_quotes(entry.exe)) == os.path.realpath(game.exe_path)
        if game.game_dir not in primary or (current and not priorities[game.game_dir]):
            primary[game.game_dir] = entry
            priorities[game.game_dir] = current
    return primary


def shortcut_path_repairs(
    entries: list[ShortcutEntry], games: list[StandaloneGame], user_id: str | None = None,
) -> list[tuple[ShortcutEntry, StandaloneGame]]:
    """Owned shortcuts whose exe no longer exists (the game was adopted/moved with Steam open):
    they should run the game's exe from its new folder, keeping their AppID."""
    owned = match_owned_shortcuts(entries, games, user_id)
    out: list[tuple[ShortcutEntry, StandaloneGame]] = []
    for entry in entries:
        game = owned.get(entry.appid_u32)
        if game is None or not game.exe_path.is_file():
            continue
        exe = Path(_strip_vdf_quotes(entry.exe))
        if not exe.exists() and not exe.is_symlink():
            out.append((entry, game))
    return out


def repaired_shortcut_start_dir(entry: ShortcutEntry, game: StandaloneGame) -> Path:
    """Keep the original working directory's relative location when the game moved."""
    start = Path(_strip_vdf_quotes(entry.start_dir))
    norm_start = Path(os.path.normpath(start))
    for root in _prior_game_dirs(game):
        try:
            relative = norm_start.relative_to(root)
            mapped = game.game_dir / relative
            if mapped.is_dir() and is_within(mapped, game.game_dir):
                return mapped
        except ValueError:
            continue
    return game.exe_path.parent


def _comparable_name(name: str) -> str:
    return "".join(ch for ch in name.casefold() if ch.isalnum())


def _overlaps(a: Path, b: Path, *, a_may_contain: bool) -> bool:
    """True when a is inside b, or (a_may_contain) b is inside a."""
    try:
        ra, rb = a.resolve(), b.resolve()
    except (OSError, RuntimeError):
        return False
    return ra == rb or ra.is_relative_to(rb) or (a_may_contain and rb.is_relative_to(ra))


def find_existing_installs(
    game_name: str,
    steam_appid: int | None,
    source_dir: Path,
    games: list[StandaloneGame],
    *,
    container: bool = False,
) -> list[tuple[StandaloneGame, str]]:
    """Installed games the new install would duplicate, each with a reason.

    Reasons: "folder" (the source is, holds or sits inside an installed game or the folder it came
    from), "appid" (same Steam AppID) and "name" (same name, ignoring case and punctuation).
    container: source_dir is a shared folder such as ~/Downloads, so holding a game is no match.
    """
    wanted = _comparable_name(game_name)
    found: list[tuple[StandaloneGame, str]] = []
    for game in games:
        source = game.meta.get("source") or {}
        known_dirs = [game.game_dir]
        for raw in (source.get("origin"), source.get("original_game_dir")):
            if isinstance(raw, str) and raw.startswith("/"):
                known_dirs.append(Path(raw))
        if any(_overlaps(source_dir, d, a_may_contain=not container) for d in known_dirs):
            found.append((game, "folder"))
        elif steam_appid and game.steam_appid == steam_appid:
            found.append((game, "appid"))
        elif wanted and _comparable_name(game.name) == wanted:
            found.append((game, "name"))
    return found


def planned_game_dir(games_dir: Path, game_name: str, source_dir: Path) -> Path:
    """Folder install_standalone_game will move a game into (same "(2)" rule)."""
    safe = sanitize_dir_name(game_name.strip() or source_dir.name)
    target = games_dir / safe
    try:
        if target.is_dir() and not target.is_symlink() and not any(target.iterdir()):
            return target
        if (not target.exists() and not target.is_symlink()) or target.resolve() == source_dir.resolve():
            return target
    except OSError:
        return target
    idx = 2
    while True:
        candidate = games_dir / f"{safe} ({idx})"
        if not candidate.exists() and not candidate.is_symlink():
            return candidate
        idx += 1


def list_standalone_games(games_dir: Path | None = None) -> list[StandaloneGame]:
    """Load games from games_dir, or by default from every library."""
    with _listing_memo():
        if games_dir is not None:
            return _list_games_in(games_dir, set())
        roots = [get_games_dir(), _lib.internal_library_root() / _lib.GAMES]
        roots.extend(r / _lib.GAMES for r in _library_roots_on_disks())
        seen: set[Path] = set()
        games: list[StandaloneGame] = []
        done: list[Path] = []
        for root in roots:
            if root in done:
                continue
            done.append(root)
            games.extend(_list_games_in(root, seen))
        games.sort(key=lambda g: g.name.lower())
        return games


def _list_games_in(root: Path, seen: set[Path]) -> list[StandaloneGame]:
    """Load registered games and recover existing manifests from nested game folders under root."""
    if not root.is_dir():
        return []
    games: list[StandaloneGame] = []

    def add_manifest(manifest: Path) -> None:
        if manifest.is_symlink() or not manifest.is_file():
            return
        resolved = manifest.parent.resolve()
        if resolved in seen:
            return
        seen.add(resolved)
        game = _load_manifest(manifest)
        if game is not None:
            games.append(game)

    index_dir = root / _LIBRARY_INDEX_DIR
    if index_dir.is_dir() and not index_dir.is_symlink():
        for entry in index_dir.glob("*.json"):
            try:
                if entry.is_symlink() or entry.stat().st_size > 16384:
                    continue
                data = json.loads(entry.read_text(encoding="utf-8"))
                manifest_name = data.get("manifest") if isinstance(data, dict) else None
                if isinstance(manifest_name, str):
                    manifest = Path(manifest_name)
                    if manifest.is_absolute() and is_manifest_name(manifest.name):
                        add_manifest(manifest)
            except (OSError, ValueError):
                logging.warning("Failed to read standalone library entry %s", entry)

    # Recover nested games missing from the index. Avoid
    # descending into managed games, prefixes, engine files or symlinked trees.
    skipped = {"engine", "node_modules", "_redist", "drive_c", "compatdata", "shadercache"}
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        folder = Path(current)
        if MANIFEST_V2 in filenames:
            add_manifest(folder / MANIFEST_V2)
            dirnames[:] = []
            continue
        if len(folder.relative_to(root).parts) >= 8:
            dirnames[:] = []
            continue
        dirnames[:] = [
            name for name in dirnames
            if not name.startswith(".") and name.lower() not in skipped
            and not (folder / name).is_symlink()
        ]
    games.sort(key=lambda g: g.name.lower())
    return games



def _game_fields(game: StandaloneGame) -> dict[str, Any]:
    return {
        "uid": game.uid,
        "name": game.name,
        "game_dir": game.game_dir,
        "exe_path": game.exe_path,
        "prefix_dir": game.prefix_dir,
        "proton_name": game.proton_name,
        "steam_appid": game.steam_appid,
        "winedlloverrides": game.winedlloverrides,
        "launch_options": game.launch_options,
        "launch_script": game.launch_script,
        "desktop_file": game.desktop_file if game.desktop_file.is_file() else None,
        "desktop_shortcut": game.desktop_shortcut,
        "cache_dir": game.cache_dir,
        "meta": game.meta,
    }


def _is_safe_desktop_target(path: Path, allowed_dir: Path) -> bool:
    """True when path is a non-symlink .desktop file strictly inside allowed_dir."""
    if path.is_symlink() or path.suffix.lower() != ".desktop":
        return False
    return is_within(path, allowed_dir, strict=True)

