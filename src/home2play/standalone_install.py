"""Transactional standalone game installation, journal reconciliation, and removal."""

from __future__ import annotations

import hashlib
import logging
import os
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from . import library as _lib
from . import standalone_launch as _launch
from . import standalone_model as _model
from .extractor import check_disk_space
from .fsutil import (
    CopyCancelledError,
    atomic_copy_file,
    fsync_directory,
    is_within,
    move_dir_safely,
    move_file_safely,
    prune_empty_parents,
    remove_path_or_tree,
    sanitize_dir_name,
)
from .launch_options import _validate_launch_options
from .library import Library, ensure_library, find_library_root, forget_game, internal_library_root, record_game
from .manifest import MANIFEST_V2, find_manifest, new_uid, now_iso
from .operations import ReceiptItem, journal_dir, journal_lock, path_identity, record_receipt, write_journal
from .scanner import detect_steam_appid, detect_steam_emulator, gog_product_id
from .standalone_launch import (
    _foreign_launch_backup_path,
    _startup_wm_class,
    _unlink_steam_compatdata,
    _write_desktop_file,
    merge_dll_overrides,
    preserve_foreign_launch_script,
    restore_foreign_launch_script,
)
from .standalone_model import (
    OrphanCacheEntry,
    StandaloneGame,
    _games_roots_for,
    _is_protected_dir,
    _library_index_path,
    _load_manifest,
    _managed_roots,
    _resolve_desktop_file_path,
    _resolve_desktop_shortcut_path,
    get_game_cache_dir,
    planned_game_dir,
)
from .steam_paths import dir_size_bytes


def _prefix_used_by_other_game(prefix_dir: Path, game_dir: Path) -> bool:
    """True when another registered standalone game already uses prefix_dir."""
    try:
        own = game_dir.resolve()
        target = prefix_dir.resolve()
    except OSError:
        return True
    for other in _model.list_standalone_games():
        try:
            if other.game_dir.resolve() != own and other.prefix_dir.resolve() == target:
                return True
        except OSError:
            continue
    return False


def _choose_prefix_dir(
    target_game_dir: Path, prefixes_dir: Path, keep_in_place: bool, uid: str = ""
) -> Path:
    """Reuse the game's existing prefix, else pick one not shared with another game.

    In a library (uid given) a new prefix is named after the game's stable id.
    """
    manifest = find_manifest(target_game_dir)
    if manifest is not None:
        existing = _load_manifest(manifest)
        if existing is not None and is_within(existing.prefix_dir, prefixes_dir, strict=True):
            return existing.prefix_dir
    if uid:
        return prefixes_dir / uid
    base_pfx_name = sanitize_dir_name(target_game_dir.name)
    dir_hash = hashlib.sha256(str(target_game_dir.resolve()).encode("utf-8")).hexdigest()[:8]
    if keep_in_place:
        return prefixes_dir / f"{base_pfx_name}-{dir_hash}"
    prefix_dir = prefixes_dir / base_pfx_name
    if _prefix_used_by_other_game(prefix_dir, target_game_dir):
        prefix_dir = prefixes_dir / f"{base_pfx_name}-{dir_hash}"
    return prefix_dir


def install_standalone_game(
    game_name: str,
    exe_path: Path,
    game_dir: Path,
    proton_name: str = "",
    steam_appid: int | None = None,
    winedlloverrides: str = "",
    launch_options: str = "",
    icon_path: Path | None = None,
    create_menu_shortcut: bool = True,
    create_desktop_shortcut: bool = False,
    keep_in_place: bool = False,
    single_exe_only: bool = False,
    source: dict[str, Any] | None = None,
    library: Library | None = None,
    uid: str = "",
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    *,
    transactional: bool = True,
) -> StandaloneGame:
    """Standardize a game in ~/Games/<name>/ (or keep in place), create launch.sh + .desktop + manifest.

    uid: id for a new game (adoption moves the prefix to Prefixes/<uid> before calling this);
    ignored when the folder already has a v2 manifest.
    """
    _validate_launch_options(launch_options)
    _validate_launch_options(winedlloverrides)

    if library is None and _model.get_games_dir() == internal_library_root() / _lib.GAMES:
        library = ensure_library(internal_library_root(), internal=True)
    if library is not None and not library.available:
        raise FileNotFoundError(f"Library disk is not mounted: {library.label}")
    prefix_location = "library"
    if library is None:
        games_dir = _model.get_games_dir()
        prefixes_dir = _model.get_prefixes_dir()
        caches_dir: Path | None = None
    else:
        games_dir = library.games_dir
        if library.unix_fs:
            prefixes_dir, caches_dir = library.prefixes_dir, library.caches_dir
        else:
            # exFAT/FAT/NTFS cannot hold a Wine prefix: keep it on the internal disk.
            internal = ensure_library(internal_library_root(), internal=True)
            prefixes_dir, caches_dir = internal.prefixes_dir, internal.caches_dir
            prefix_location = "internal"
    clean_name = game_name.strip() or game_dir.name
    safe_dir_name = sanitize_dir_name(clean_name)

    src_dir = game_dir.resolve()
    src_exe = exe_path.resolve()
    if not src_dir.is_dir():
        raise FileNotFoundError(f"Game directory not found: {game_dir}")
    if not src_exe.is_file():
        raise FileNotFoundError(f"Game executable not found: {exe_path}")
    if not is_within(src_exe, src_dir, strict=True):
        raise ValueError(f"Game executable must be inside the game directory: {exe_path}")

    if transactional and cancel_cb is not None and cancel_cb():
        raise CopyCancelledError("Copy cancelled")
    with journal_lock("install") if transactional else nullcontext():
        target_game_dir = game_dir
        target_exe_path = exe_path
        move_source: Path | None = None
        move_target: Path | None = None
        empty_target = False
        if not keep_in_place and not (is_within(src_dir, games_dir) and src_dir != games_dir.resolve()):
            games_dir = games_dir.resolve()
            games_dir.mkdir(parents=True, exist_ok=True)
            target_game_dir = planned_game_dir(games_dir, clean_name, src_dir)
            if target_game_dir.resolve() != src_dir:
                empty_target = target_game_dir.is_dir() and not target_game_dir.is_symlink()
                if single_exe_only:
                    target_exe_path = target_game_dir / exe_path.name
                    move_source, move_target = exe_path.parent.resolve() / exe_path.name, target_exe_path
                else:
                    if _is_protected_dir(src_dir):
                        raise ValueError(f"Refusing to move protected or Syncthing directory: {src_dir}")
                    target_exe_path = target_game_dir / src_exe.relative_to(src_dir)
                    move_source, move_target = src_dir, target_game_dir

        op_id = new_uid()
        journal = journal_dir("install") / f"{op_id}.json" if transactional else None
        state: dict[str, Any] = {}
        if journal is not None:
            target_exe_path = target_game_dir.resolve() / Path(os.path.abspath(target_exe_path)).relative_to(
                Path(os.path.abspath(target_game_dir))
            )
            target_game_dir = target_game_dir.resolve()
            item_path = move_source or target_game_dir
            size = (
                item_path.lstat().st_size if move_source is not None and single_exe_only
                else dir_size_bytes(item_path)
            )
            state = {
                "type": "install", "title": clean_name, "target": str(target_game_dir),
                "target_parent": path_identity(target_game_dir.parent),
                "target_before": path_identity(target_game_dir),
                "source": str(move_source) if move_source is not None else "",
                "source_id": path_identity(move_source) if move_source is not None else None,
                "source_parent": path_identity(move_source.parent) if move_source is not None else None,
                "destination": str(move_target) if move_target is not None else "",
                # On-disk name shared with earlier releases.
                "stage": str(target_game_dir.parent / f".deckinstall-move-{op_id}"),
                "single_exe": single_exe_only, "empty_target": empty_target,
                "items": [{"path": str(move_target or target_game_dir),
                           "action": "moved" if move_source is not None else "registered", "bytes": size}],
            }
            write_journal(journal, state, "moving")

        try:
            if move_source is not None and move_target is not None:
                def before_publish(staged: Path) -> None:
                    if journal is not None:
                        state["copy_id"] = path_identity(staged)
                        write_journal(journal, state, "moving")

                stage = Path(state["stage"]) if journal is not None else None
                publish = before_publish if journal is not None else None
                if single_exe_only:
                    target_game_dir.mkdir(parents=True, exist_ok=True)
                    move_file_safely(move_source, move_target, progress_cb=progress_cb, cancel_cb=cancel_cb,
                                     stage_dir=stage, before_publish=publish)
                else:
                    if move_source.stat().st_dev != games_dir.stat().st_dev:
                        check_disk_space(games_dir, dir_size_bytes(move_source))
                    move_dir_safely(move_source, move_target, progress_cb=progress_cb, cancel_cb=cancel_cb,
                                    stage_dir=stage, before_publish=publish)
            if journal is not None:
                if move_source is not None and move_target is not None:
                    fsync_directory(move_source.parent)
                    fsync_directory(move_target.parent)
                    if single_exe_only:
                        fsync_directory(target_game_dir.parent)
                state["target_id"] = path_identity(target_game_dir)
                write_journal(journal, state, "files_moved")
            created_at = ""
            launch_backup: Path | None = None
            previous = find_manifest(target_game_dir)
            if previous is not None:
                prev_game = _load_manifest(previous)
                if prev_game is not None:
                    uid = prev_game.uid
                    created_at = str(prev_game.meta.get("created_at") or "")
                if prev_game is not None and isinstance(prev_game.meta.get("launch_script_backup"), Path):
                    launch_backup = prev_game.meta["launch_script_backup"]
            uid = uid or new_uid()
            prefix_dir = _choose_prefix_dir(
                target_game_dir, prefixes_dir, keep_in_place, uid=uid if library is not None else ""
            )
            launch_script = target_game_dir / "launch.sh"
            cache_dir = caches_dir / uid if caches_dir is not None else get_game_cache_dir(target_game_dir)
            if journal is not None:
                foreign_backup = _foreign_launch_backup_path(launch_script) if previous is None else None
                files = [
                    launch_script, target_game_dir / MANIFEST_V2,
                    target_game_dir / ".deckinstall_icon.ico", target_game_dir / ".deckinstall_icon.jpg",
                ]
                if icon_path is not None and icon_path.is_file():
                    files.append(target_game_dir / f".deckinstall_icon{icon_path.suffix.lower()}")
                if prefix_dir.is_symlink():
                    files.append(prefix_dir)
                new_dirs = [prefix_dir]
                if not cache_dir.is_symlink():
                    new_dirs = [cache_dir / "dxvk", cache_dir / "mesa", cache_dir, prefix_dir]
                state.update(
                    uid=uid, manifest_before=path_identity(target_game_dir / MANIFEST_V2),
                    files=_save_install_files(journal, list(dict.fromkeys(files))),
                    new_dirs=[str(p) for p in new_dirs if not p.exists() and not p.is_symlink()],
                    foreign_backup=str(foreign_backup) if foreign_backup is not None else "",
                )
                write_journal(journal, state, "integrating")
            prefixes_dir.mkdir(parents=True, exist_ok=True)
            if prefix_dir.is_symlink():
                prefix_dir.unlink()
            prefix_dir.mkdir(parents=True, exist_ok=True)

            if steam_appid is None:
                steam_appid = detect_steam_appid(target_game_dir)
            if previous is None:
                launch_backup = preserve_foreign_launch_script(launch_script) or launch_backup
            desktop_file = _resolve_desktop_file_path(clean_name, target_game_dir)
            desktop_shortcut = (
                _resolve_desktop_shortcut_path(safe_dir_name, target_game_dir)
                if create_desktop_shortcut
                else None
            )
            resolved_icon = _launch.resolve_game_icon(
                target_exe_path,
                target_game_dir,
                steam_appid=steam_appid,
                explicit_icon=icon_path,
            )

            source_meta = dict(source or {})
            emulator, emu_overrides = detect_steam_emulator(target_exe_path, target_game_dir)
            if emu_overrides:
                winedlloverrides = merge_dll_overrides(winedlloverrides, emu_overrides)
            gog_id = gog_product_id(target_game_dir)
            if gog_id and not source_meta.get("store"):
                source_meta["store"] = "gog"
                source_meta["codename"] = gog_id
            icons: list[Path] = []
            if (
                resolved_icon is not None
                and resolved_icon.name.startswith(".deckinstall_icon")
                and is_within(resolved_icon, target_game_dir, strict=True)
            ):
                icons.append(resolved_icon)
            game = StandaloneGame(
                name=clean_name,
                game_dir=target_game_dir,
                exe_path=target_exe_path,
                prefix_dir=prefix_dir,
                proton_name=proton_name.strip(),
                steam_appid=steam_appid,
                winedlloverrides=winedlloverrides.strip(),
                launch_options=launch_options.strip(),
                launch_script=launch_script,
                desktop_file=desktop_file,
                desktop_shortcut=desktop_shortcut,
                cache_dir=cache_dir,
                uid=uid,
                schema=2,
                meta={
                    "created_at": created_at or now_iso(),
                    "source": source_meta,
                    "proton_mode": "pinned" if proton_name.strip() else "default",
                    "prefix_location": prefix_location,
                    "icons": icons,
                    **({"emulator": emulator} if emulator else {}),
                    **({"launch_script_backup": launch_backup} if launch_backup is not None else {}),
                },
            )

            _launch._write_game_launcher(game)
            if journal is not None:
                state.update(menu=create_menu_shortcut, desktop=create_desktop_shortcut,
                             icon=str(resolved_icon) if resolved_icon is not None else "")
                write_journal(journal, state, "writing_manifest")
                # Atomic manifest publication is the commit point. Registration
                # and requested launchers can be replayed from the journal.
                manifest = _model._write_manifest(game, include_menu=create_menu_shortcut)
                _commit_install(journal, state, game, manifest)
            else:
                # Adoption owns the outer transaction and its rollback.
                _write_install_desktops(game, create_menu_shortcut, create_desktop_shortcut, resolved_icon)
                _register_install(game, _model._write_manifest(game))
            return game
        except Exception:
            if journal is not None:
                try:
                    recovered = reconcile_install(journal, state)
                except (OSError, ValueError, RuntimeError):
                    logging.exception("Installation recovery is pending in %s", journal)
                else:
                    if recovered is not None:
                        return recovered
            raise


def _save_install_files(journal: Path, paths: list[Path]) -> list[dict[str, Any]]:
    saved: list[dict[str, Any]] = []
    for path in paths:
        entry: dict[str, Any] = {"path": str(path)}
        if path.is_symlink():
            entry["link"] = os.readlink(path)
        elif path.is_file():
            backup = journal.with_suffix("") / str(len(saved))
            atomic_copy_file(path, backup)
            with backup.open("rb") as stream:
                os.fsync(stream.fileno())
            fsync_directory(backup.parent)
            entry["backup"] = str(backup)
        elif path.exists():
            # A directory or special file cannot be replaced by these atomic writes.
            continue
        saved.append(entry)
    return saved


def _write_install_desktops(
    game: StandaloneGame, menu: bool, desktop: bool, icon: Path | None,
) -> None:
    startup_wm_class = _startup_wm_class(game)
    if menu:
        _write_desktop_file(
            game.desktop_file, game.name, game.launch_script, game.game_dir,
            icon_path=icon, startup_wm_class=startup_wm_class,
        )
    if desktop and game.desktop_shortcut is not None:
        _write_desktop_file(
            game.desktop_shortcut, game.name, game.launch_script, game.game_dir,
            icon_path=icon, startup_wm_class=startup_wm_class, executable=True,
        )


def _register_install(game: StandaloneGame, manifest: Path) -> None:
    _model._register_standalone_game(game, manifest)
    lib_root = find_library_root(game.game_dir)
    if lib_root is not None:
        record_game(lib_root, game.uid, game.name, game.game_dir)


def _commit_install(journal: Path, state: dict[str, Any], game: StandaloneGame, manifest: Path) -> None:
    if state["step"] not in ("registered", "completed"):
        _register_install(game, manifest)
        icon = Path(state["icon"]) if state["icon"] else None
        _write_install_desktops(game, state["menu"], state["desktop"], icon)
        write_journal(journal, state, "registered")
    if state.get("copy_id") is not None:
        source = Path(state["source"])
        try:
            if path_identity(source.parent) != state["source_parent"]:
                raise OSError(f"Source filesystem unavailable: {source.parent}")
            source_id = path_identity(source)
            if source_id == state["source_id"]:
                remove_path_or_tree(source, ignore_errors=False)
                fsync_directory(source.parent)
            elif source_id is not None:
                raise OSError("Source directory entry changed")
        except OSError as exc:
            logging.warning("Install source could not be removed: %s (%s)", source, exc)
            state["items"].append(ReceiptItem(path=str(source), action="source_not_removed", bytes=0))
    remove_path_or_tree(Path(state["stage"]), ignore_errors=False)
    if state["step"] != "completed":
        try:
            record_receipt(journal.stem, "install", state["title"], state["items"])
        except Exception as exc:
            logging.warning("Could not record completed installation %s: %s", journal.stem, exc)
        write_journal(journal, state, "completed")
    _forget_install_journal(journal)


def _forget_install_journal(journal: Path) -> None:
    remove_path_or_tree(journal.with_suffix(""), ignore_errors=False)
    journal.unlink(missing_ok=True)


def reconcile_install(journal: Path, state: dict[str, Any]) -> StandaloneGame | None:
    step = state["step"]
    if step == "completed":
        _forget_install_journal(journal)
        return None
    target = Path(state["target"])
    stage = Path(state["stage"])
    if not target.is_absolute() or stage != target.parent / f".deckinstall-move-{journal.stem}" or stage.is_symlink():
        raise ValueError(f"Invalid installation staging path: {stage}")
    parent = path_identity(target.parent)
    if parent is None or parent != state["target_parent"] or target.parent.resolve() != target.parent:
        raise OSError(f"Install destination filesystem unavailable: {target.parent}")
    if step in ("writing_manifest", "registered"):
        manifest = target / MANIFEST_V2
        if path_identity(manifest) != state["manifest_before"]:
            game = _load_manifest(manifest)
            if (
                game is not None and game.uid == state["uid"] and game.game_dir.resolve() == target
                and game.exe_path.is_file() and path_identity(target) == state["target_id"]
            ):
                _commit_install(journal, state, game, manifest)
                return game
        if step == "registered":
            raise OSError(f"Committed install manifest unavailable: {manifest}")

    if step in ("integrating", "writing_manifest", "rollback_artifacts"):
        if path_identity(target) != state["target_id"]:
            raise OSError(f"Install destination changed: {target}")
        write_journal(journal, state, "rollback_artifacts")
        for name in state["new_dirs"]:
            path = Path(name)
            if path.is_dir() and not path.is_symlink() and not any(path.iterdir()):
                path.rmdir()
        for entry in state["files"]:
            path = Path(entry["path"])
            if "link" in entry:
                if path.is_dir() and not path.is_symlink():
                    path.rmdir()
                path.unlink(missing_ok=True)
                path.symlink_to(entry["link"])
            elif "backup" in entry:
                atomic_copy_file(Path(entry["backup"]), path)
            else:
                path.unlink(missing_ok=True)
        if state["foreign_backup"]:
            Path(state["foreign_backup"]).unlink(missing_ok=True)
        fsync_directory(target)
    write_journal(journal, state, "rollback_files")

    if state["source"]:
        source, destination = Path(state["source"]), Path(state["destination"])
        if path_identity(source.parent) != state["source_parent"]:
            raise OSError(f"Install source filesystem unavailable: {source.parent}")
        source_id, destination_id = path_identity(source), path_identity(destination)
        if state.get("copy_id") is not None and destination_id == state["copy_id"]:
            if source_id != state["source_id"]:
                raise OSError(f"Install source changed: {source}")
            remove_path_or_tree(destination, ignore_errors=False)
        elif destination_id == state["source_id"]:
            if source_id is not None:
                raise FileExistsError(f"Install source occupied: {source}")
            os.rename(destination, source)
            fsync_directory(source.parent)
            fsync_directory(destination.parent)
        elif source_id != state["source_id"]:
            raise OSError(f"Install files unavailable: {source}, {destination}")
        if state["single_exe"] and state["target_before"] is None:
            if target.is_dir() and not target.is_symlink() and not any(target.iterdir()):
                target.rmdir()
        elif state["empty_target"] and not target.exists():
            target.mkdir()

    remove_path_or_tree(stage, ignore_errors=False)
    fsync_directory(target.parent)
    _forget_install_journal(journal)
    return None


def _safe_remove_prefix_dir(prefix_dir: Path, game_dir: Path | None = None) -> None:
    """Remove prefix_dir only if it is a non-symlink strictly inside a managed prefixes folder."""
    if not any(is_within(prefix_dir, r, strict=True) for r in _managed_roots(_lib.PREFIXES, game_dir)):
        logging.warning(
            "Refusing to remove prefix_dir outside prefixes directory: %s",
            prefix_dir,
        )
        return
    remove_path_or_tree(prefix_dir)


def _safe_remove_cache_dir(cache_dir: Path | None, game_dir: Path | None = None) -> None:
    """Remove cache_dir only if it is a non-symlink strictly inside _model.get_shader_caches_dir()."""
    if cache_dir is None:
        return
    if not any(is_within(cache_dir, r, strict=True) for r in _managed_roots(_lib.CACHES, game_dir)):
        logging.warning(
            "Refusing to remove cache_dir outside shader caches directory: %s",
            cache_dir,
        )
        return
    remove_path_or_tree(cache_dir)


def _orphan_cache_roots(games_dir: Path | None) -> list[Path]:
    if games_dir is not None:
        return [games_dir / ".caches"]
    return _managed_roots(_lib.CACHES)


def find_orphan_shader_caches(games_dir: Path | None = None) -> list[OrphanCacheEntry]:
    """Return shader cache directories (in every library by default) with no known game."""
    caches_dirs = [d for d in _orphan_cache_roots(games_dir) if d.is_dir() and not d.is_symlink()]
    if not caches_dirs:
        return []

    # Only home2play's own libraries and the legacy ~/Games decide which games exist, never the
    # user's scan folders (a disk that is not a scan folder must not make its caches look orphaned).
    active_games = _model.list_standalone_games(games_dir=games_dir)
    active_caches: set[Path] = set()
    for game in active_games:
        if game.cache_dir is not None:
            try:
                active_caches.add(game.cache_dir.resolve())
            except OSError as exc:
                logging.debug("Could not resolve active cache dir %s: %s", game.cache_dir, exc)
        else:
            fallback_name = get_game_cache_dir(game.game_dir).name
            for caches_dir in caches_dirs:
                try:
                    active_caches.add((caches_dir / fallback_name).resolve())
                except OSError as exc:
                    logging.debug("Could not resolve fallback cache dir %s: %s", caches_dir / fallback_name, exc)
    # Games on an unmounted disk may keep their cache on the internal disk (exFAT/NTFS).
    protected_uids = {game.uid for game in active_games if game.uid}
    if games_dir is None:
        libraries = _lib.discover_libraries()
        protected_uids.update(g["id"] for g in _lib.list_unavailable_games(libraries) if g.get("id"))
        for lib in libraries:
            if lib.available and (data := _lib.read_library_file(lib.root)) is not None:
                protected_uids.update(
                    str(entry["id"]) for entry in data.get("games") or []
                    if isinstance(entry, dict) and entry.get("id")
                )

    orphans: list[OrphanCacheEntry] = []
    for caches_dir in caches_dirs:
        try:
            entries = list(caches_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() or not entry.is_dir() or entry.name.startswith("."):
                continue
            if entry.name in protected_uids:
                continue
            try:
                resolved_entry = entry.resolve()
            except OSError:
                continue
            if resolved_entry not in active_caches:
                orphans.append(
                    OrphanCacheEntry(
                        path=entry,
                        size_bytes=dir_size_bytes(entry),
                        name=entry.name,
                    )
                )
    orphans.sort(key=lambda e: e.name.lower())
    return orphans


def remove_standalone_game(
    game: StandaloneGame,
    delete_files: bool = False,
    delete_prefix: bool = False,
    delete_cache: bool = True,
) -> None:
    """Remove standalone integration files and optionally delete game, prefix, and cache directories."""
    try:
        resolved_game_dir = game.game_dir.resolve()
    except OSError:
        resolved_game_dir = game.game_dir

    validated_targets: list[tuple[Path, Path]] = [
        (game.desktop_file, _model.get_applications_dir()),
        (game.launch_script, resolved_game_dir),
        (game.game_dir / MANIFEST_V2, resolved_game_dir),
    ]
    if game.desktop_shortcut is not None:
        validated_targets.append((game.desktop_shortcut, _model.get_desktop_dir()))

    for fpath, allowed_parent in validated_targets:
        if not is_within(fpath, allowed_parent, strict=True):
            logging.warning(
                "Skipping out-of-bounds or symlink integration file %s (expected inside %s)",
                fpath,
                allowed_parent,
            )
            continue
        try:
            if fpath.exists():
                fpath.unlink()
        except OSError as exc:
            logging.warning("Failed to remove %s: %s", fpath, exc)
    if not delete_files:
        restore_foreign_launch_script(game)

    lib_root = find_library_root(game.game_dir)
    if lib_root is not None:
        try:
            forget_game(lib_root, game.uid)
        except OSError as exc:
            logging.warning("Failed to update library list for %s: %s", game.name, exc)
    index_path = _library_index_path(game.game_dir)
    if not index_path.parent.is_symlink() and index_path.exists():
        try:
            index_path.unlink()
        except OSError as exc:
            logging.warning("Failed to remove standalone library entry %s: %s", index_path, exc)

    if delete_files:
        if game.game_dir.is_symlink() or _is_protected_dir(resolved_game_dir):
            logging.warning(
                "Refusing to delete protected or symlinked directory as game_dir: %s",
                game.game_dir,
            )
        else:
            remove_path_or_tree(game.game_dir)
            prune_empty_parents(game.game_dir, _games_roots_for(game.game_dir))
    if (delete_files or delete_prefix) and not _prefix_used_by_other_game(game.prefix_dir, game.game_dir):
        _unlink_steam_compatdata(game)
        _safe_remove_prefix_dir(game.prefix_dir, game.game_dir)
    elif delete_files or delete_prefix:
        logging.warning("Keeping prefix %s: it is shared with another standalone game", game.prefix_dir)

    if delete_cache:
        _safe_remove_cache_dir(game.cache_dir, game.game_dir)

