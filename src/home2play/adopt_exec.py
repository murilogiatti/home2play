"""Transactional game adoption execution, rollback, and journal recovery."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from . import library as _lib
from . import save_sync
from .adopt_plan import (
    _UMU_STORES,
    B_NO_SPACE,
    STEP_DONE,
    STEP_LAUNCHER,
    STEP_MOVE_GAME,
    STEP_MOVE_PREFIX,
    STEP_SAVES,
    STEP_SNAPSHOT,
    STEP_STEAM,
    AdoptionError,
    AdoptionPlan,
    AdoptionResult,
    ProgressFn,
    SnapshotFn,
    _adoption_space,
    _is_real_dir,
    _resolved,
)
from .app_paths import state_dir
from .external_actions import import_prefix_saves
from .fsutil import (
    atomic_copy_file,
    atomic_write_bytes,
    is_within,
    move_dir_safely,
    remove_path_or_tree,
    sanitize_dir_name,
)
from .manifest import MANIFEST_V2, encode_path, find_manifest, new_uid
from .operations import ReceiptItem, record_receipt
from .standalone import (
    _foreign_launch_backup_path,
    _has_drive_c,
    _library_index_path,
    _resolve_desktop_file_path,
    _resolve_desktop_shortcut_path,
    _write_manifest,
    install_standalone_game,
    link_compatdata_to_prefix,
)
from .steam_paths import SteamPaths, dir_size_bytes, is_gamescope_session, is_steam_running
from .steam_vdf import remove_shortcut

# --- execution --------------------------------------------------------------------------------


def _move_tree(src: Path, dst: Path) -> None:
    """Move a folder to a new location, staging the copy when crossing disks."""
    if src.is_symlink() or not src.is_dir():
        raise FileNotFoundError(f"Not a folder: {src}")
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f"Target already exists: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    move_dir_safely(src, dst)


def _move_entry(src: Path, dst: Path) -> None:
    """Move one file, symlink or folder (symlinks are moved as links, never followed)."""
    if dst.exists() or dst.is_symlink():
        raise FileExistsError(f"Target already exists: {dst}")
    if src.is_dir() and not src.is_symlink():
        move_dir_safely(src, dst)
        return
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    if src.is_symlink():
        dst.symlink_to(os.readlink(src))
    else:
        atomic_copy_file(src, dst)
    src.unlink()


class _Undo:
    """Undo steps, run in reverse order on failure."""

    def __init__(self) -> None:
        self.steps: list[tuple[str, Callable[[], None]]] = []

    def push(self, label: str, fn: Callable[[], None]) -> None:
        self.steps.append((label, fn))

    def run(self) -> list[str]:
        problems: list[str] = []
        for label, fn in reversed(self.steps):
            try:
                fn()
            except Exception as exc:
                logging.warning("Adoption undo step %r failed: %s", label, exc)
                problems.append(f"{label}: {exc}")
        self.steps.clear()
        return problems


def _move_back(src: Path, dst: Path) -> Callable[[], None]:
    """Undo for a move src -> dst."""

    def fn() -> None:
        if not dst.exists() and not dst.is_symlink():
            raise FileNotFoundError(f"missing {dst} (expected to move back to {src})")
        if src.exists() or src.is_symlink():
            raise FileExistsError(f"{src} already exists; left {dst} in place")
        src.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_dir() and not dst.is_symlink():
            _move_tree(dst, src)
        else:
            _move_entry(dst, src)

    return fn


def _move_prefix(plan: AdoptionPlan, src: Path, dst: Path, undo: _Undo) -> None:
    """Move the prefix to dst; Steam's compatdata/<appid>/{pfx,version,...} becomes dst/{drive_c,version,...}."""
    if plan.prefix_layout != "steam":
        _move_tree(src, dst)
        undo.push(f"move {dst} back", _move_back(src, dst))
        return
    _move_tree(src / "pfx", dst)
    undo.push(f"move {dst} back", _move_back(src / "pfx", dst))
    for item in sorted(src.iterdir()):
        target = dst / item.name
        _move_entry(item, target)
        undo.push(f"move {target} back", _move_back(item, target))
    src.rmdir()
    undo.push(f"recreate {src}", lambda: src.mkdir(exist_ok=False))


def _track_install_file(undo: _Undo, path: Path) -> None:
    """Restore integration files if registration fails, including a replaced symbolic link."""
    if path.is_symlink():
        target = path.readlink()

        def restore_link() -> None:
            if path.is_symlink() and path.readlink() == target:
                return
            path.unlink(missing_ok=True)
            path.symlink_to(target)

        undo.push(f"restore {path}", restore_link)
    elif path.is_file():
        data, mode = path.read_bytes(), stat.S_IMODE(path.stat().st_mode)
        undo.push(f"restore {path}", lambda: atomic_write_bytes(path, data, mode=mode))
    elif not path.exists():
        undo.push(f"remove {path}", lambda: path.unlink(missing_ok=True))


def _source_meta(plan: AdoptionPlan) -> dict[str, Any]:
    c = plan.candidate
    meta: dict[str, Any] = {"kind": "adopted", "origin": c.kind}
    store = _UMU_STORES.get(c.store, c.store)
    if store and store != "steam":
        meta["store"] = store
        if c.game_id:
            meta["codename"] = c.game_id
    if c.game_id:
        meta["launcher_id"] = c.game_id
    if c.shortcut_appid is not None and not plan.options.remove_from_steam:
        meta["shortcut_appid"] = c.shortcut_appid
    if c.game_dir is not None:
        meta["original_game_dir"] = encode_path(c.game_dir, None)
    if c.prefix_dir is not None:
        meta["original_prefix"] = encode_path(c.prefix_dir, None)
    meta["prefix_action"] = plan.prefix_action
    return meta


def _adoption_journal_dir() -> Path:
    return state_dir() / "adoptions"


def _adoption_journal_path(plan: AdoptionPlan) -> Path:
    key = plan.uid or "".join(ch if ch.isalnum() else "-" for ch in plan.name)[:60] or "game"
    return _adoption_journal_dir() / f"{key}.json"


def _write_adoption_journal(path: Path, data: dict[str, Any], *, required: bool = False) -> None:
    from .fsutil import atomic_write_text

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False))
    except OSError as exc:
        if required:
            raise AdoptionError(f"Could not start the adoption journal: {exc}") from exc
        logging.warning("Could not write the adoption journal %s: %s", path, exc)


@dataclass(frozen=True)
class InterruptedAdoption:
    name: str
    step: str
    game_dir: Path
    moves: tuple[tuple[str, Path, Path], ...]
    snapshot: Path | None
    journal: Path


def interrupted_adoptions() -> list[InterruptedAdoption]:
    """Adoptions that did not finish (app closed or power lost), after conservative reconciliation.

    Only removes a journal when nothing was moved yet (with target volume present) or when
    the v2 manifest with the same uid is present and every source folder is gone. Never moves
    or deletes game files automatically.
    """
    from .manifest import read_manifest_fields

    out: list[InterruptedAdoption] = []
    try:
        journals = sorted(_adoption_journal_dir().glob("*.json"))
    except OSError:
        return out
    for path in journals:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        game_dir_s = str(raw.get("game_dir") or "")
        lib_root_s = str(raw.get("library_root") or "")
        uid = str(raw.get("uid") or "")
        if not game_dir_s:
            continue
        game_dir = Path(game_dir_s)
        lib_root = Path(lib_root_s) if lib_root_s else game_dir.parent
        raw_moves = raw.get("moves")
        moves: list[tuple[str, Path, Path]] = []
        if isinstance(raw_moves, list):
            for item in raw_moves:
                if isinstance(item, dict) and item.get("src") and item.get("dst"):
                    moves.append((str(item.get("what") or ""), Path(str(item["src"])), Path(str(item["dst"]))))
        target_present = lib_root.is_dir()
        nothing_moved = (
            target_present
            and not find_manifest(game_dir)
            and all(src.exists() and not dst.exists() for _, src, dst in moves)
        )
        m = find_manifest(game_dir) if game_dir.is_dir() else None
        fields = read_manifest_fields(m) if m is not None else None
        step_val = str(raw.get("step") or "")
        needs_commit = bool(raw.get("has_post_install_steps")) or step_val in (STEP_SAVES, STEP_STEAM)
        all_done = (
            fields is not None
            and (not uid or fields.get("uid") == uid)
            and all(not src.exists() for _, src, _ in moves)
            and (not needs_commit or step_val == "committed")
        )
        if nothing_moved or all_done:
            path.unlink(missing_ok=True)
            continue
        snap_s = str(raw.get("snapshot") or "")
        out.append(InterruptedAdoption(
            name=str(raw.get("name") or ""),
            step=str(raw.get("step") or "?"),
            game_dir=game_dir,
            moves=tuple(moves),
            snapshot=Path(snap_s) if snap_s else None,
            journal=path,
        ))
    return out


def _default_snapshot(prefix: Path, name: str, reason: str, key_prefix: str) -> Path | None:
    return save_sync.auto_snapshot(prefix, name, reason, key_prefix, manual=True)


def adopt(
    plan: AdoptionPlan,
    progress_cb: ProgressFn | None = None,
    snapshot_fn: SnapshotFn | None = None,
    paths: SteamPaths | None = None,
) -> AdoptionResult:
    """Carry out plan (see the module docstring). Raises AdoptionError after undoing everything.

    paths is needed for Steam shortcuts (compatdata link, removing the shortcut).
    """
    if not plan.ok:
        raise AdoptionError(f"Adoption blocked: {', '.join(plan.blockers)}")
    if not _adoption_space(plan.moves)[1]:
        raise AdoptionError(f"Adoption blocked: {B_NO_SPACE}")
    c = plan.candidate
    opts = plan.options

    def progress(step: str) -> None:
        if progress_cb is not None:
            progress_cb(step)

    # 1. Saves snapshot before anything moves (nothing is touched if it fails).
    snapshot: Path | None = None
    src_prefix = c.prefix_dir
    if src_prefix is not None and _is_real_dir(src_prefix) and _has_drive_c(src_prefix):
        progress(STEP_SNAPSHOT)
        try:
            snapshot = (snapshot_fn or _default_snapshot)(src_prefix, plan.name, "adopt", "adopt")
        except Exception as exc:
            raise AdoptionError(f"Save snapshot failed, nothing was changed: {exc}") from exc

    journal = _adoption_journal_path(plan)
    has_post_install = (
        (plan.prefix_action == "copy_saves" and src_prefix is not None)
        or bool(c.extra_save_prefixes)
        or (c.shortcut_appid is not None and paths is not None)
    )
    record: dict[str, Any] = {
        "schema": 1,
        "name": plan.name,
        "uid": plan.uid,
        "library_root": str(plan.library_root),
        "game_dir": str(plan.game_dir),
        "prefix_action": plan.prefix_action,
        "prefix_dir": str(plan.prefix_dir),
        "snapshot": str(snapshot) if snapshot is not None else "",
        "step": "started",
        "has_post_install_steps": has_post_install,
        "moves": [{"what": m.what, "src": str(m.src), "dst": str(m.dst)} for m in plan.moves],
    }
    _write_adoption_journal(journal, record, required=True)

    def _step(step: str) -> None:
        record["step"] = step
        _write_adoption_journal(journal, record)
        progress(step)

    undo = _Undo()
    result_warnings = list(plan.warnings)
    try:
        internal = plan.library_root == _lib.internal_library_root()
        lib = _lib.ensure_library(plan.library_root, internal=internal)
        if plan.prefix_location == "internal":
            _lib.ensure_library(_lib.internal_library_root(), internal=True)

        # 2. Game folder (first, so a game inside drive_c leaves the prefix before it moves).
        game_move = next((m for m in plan.moves if m.what == "game"), None)
        icon_path = c.icon
        if game_move is not None:
            if icon_path is not None and is_within(icon_path, game_move.src, strict=True):
                icon_path = game_move.dst / _resolved(icon_path).relative_to(_resolved(game_move.src))
            _step(STEP_MOVE_GAME)
            _move_tree(game_move.src, game_move.dst)
            undo.push(f"move {game_move.dst} back", _move_back(game_move.src, game_move.dst))

        # 3. Prefix: moved (never copied) to Prefixes/<uid>.
        if plan.prefix_action == "move" and src_prefix is not None:
            _step(STEP_MOVE_PREFIX)
            _move_prefix(plan, src_prefix, plan.prefix_dir, undo)

        # 4. launch.sh, .desktop, v2 manifest, library registration.
        _step(STEP_LAUNCHER)
        launch_sh = plan.game_dir / "launch.sh"
        backup_path = _foreign_launch_backup_path(launch_sh)
        if backup_path is None:
            _track_install_file(undo, launch_sh)
        else:
            def restore_launch() -> None:
                if backup_path.is_file() and not backup_path.is_symlink():
                    os.replace(backup_path, launch_sh)

            undo.push(f"restore {launch_sh}", restore_launch)
        _track_install_file(undo, plan.game_dir / MANIFEST_V2)
        index_path = _library_index_path(plan.game_dir)
        if not index_path.parent.is_symlink():
            _track_install_file(undo, index_path)
        if opts.create_menu_shortcut:
            _track_install_file(undo, _resolve_desktop_file_path(plan.name, plan.game_dir))
        if opts.create_desktop_shortcut:
            desktop_path = _resolve_desktop_shortcut_path(sanitize_dir_name(plan.name), plan.game_dir)
            _track_install_file(undo, desktop_path)
        icon_extensions = {".ico", ".jpg"}
        if icon_path is not None:
            icon_extensions.add(icon_path.suffix.lower())
        for ext in icon_extensions:
            _track_install_file(undo, plan.game_dir / f".deckinstall_icon{ext}")
        cache_root = lib.caches_dir if lib.unix_fs else _lib.internal_library_root() / _lib.CACHES
        for folder, root in ((plan.prefix_dir, plan.prefixes_root), (cache_root / plan.uid, cache_root)):
            if not folder.exists() and is_within(folder, root, strict=True):
                undo.push(f"remove {folder}", partial(remove_path_or_tree, folder))
        if (game_library_root := _lib.find_library_root(plan.game_dir)) is not None:
            undo.push(f"forget {plan.uid}", lambda: _lib.forget_game(game_library_root, plan.uid))

        game = install_standalone_game(
            game_name=plan.name,
            exe_path=plan.exe,
            game_dir=plan.game_dir,
            proton_name=plan.proton_name,
            steam_appid=c.steam_appid,
            winedlloverrides=c.winedlloverrides,
            launch_options=c.launch_options,
            icon_path=icon_path,
            create_menu_shortcut=opts.create_menu_shortcut,
            create_desktop_shortcut=opts.create_desktop_shortcut,
            keep_in_place=game_move is None,
            source=_source_meta(plan),
            library=lib,
            uid=plan.uid,
            transactional=False,
        )

        if game.prefix_dir != plan.prefix_dir:
            raise RuntimeError(f"Unexpected prefix {game.prefix_dir} (planned {plan.prefix_dir})")

        # 5. Saves from prefixes that stay where they are (including secondary merged prefixes).
        saves_copied = 0
        seen_save_srcs: set[Path] = set()
        if plan.prefix_action == "copy_saves" and src_prefix is not None:
            _step(STEP_SAVES)
            seen_save_srcs.add(_resolved(src_prefix))
            saves_copied += import_prefix_saves(src_prefix, game.prefix_dir, game.name)
        for extra_pfx in c.extra_save_prefixes:
            if not _is_real_dir(extra_pfx) or not _has_drive_c(extra_pfx):
                continue
            res_extra = _resolved(extra_pfx)
            if res_extra in seen_save_srcs or res_extra == _resolved(game.prefix_dir):
                continue
            seen_save_srcs.add(res_extra)
            _step(STEP_SAVES)
            saves_copied += import_prefix_saves(extra_pfx, game.prefix_dir, game.name)

        # 6. Steam: keep the shortcut on the same prefix, or remove it (last step, never undone).
        steam_link: Path | None = None
        removed = False
        remove_deferred = False
        shortcut_needs_repoint = (
            c.shortcut_appid is not None
            and not opts.remove_from_steam
            and (game_move is not None or plan.exe != c.exe)
        )
        if c.shortcut_appid is not None and paths is not None:
            _step(STEP_STEAM)
            if not opts.remove_from_steam:
                compat = paths.compatdata_dir / str(c.shortcut_appid)
                compat_points_elsewhere = False
                if compat.is_symlink() and compat.exists():
                    try:
                        compat_points_elsewhere = compat.resolve() != game.prefix_dir.resolve()
                    except OSError:
                        compat_points_elsewhere = True
                can_link_compat = (
                    opts.link_steam_compatdata
                    and opts.move_prefix
                    and plan.prefix_action in ("move", "new")
                    and not c.prefix_shared
                    and not compat_points_elsewhere
                    and not (
                        plan.prefix_action == "new"
                        and compat.is_dir()
                        and not compat.is_symlink()
                        and _has_drive_c(compat)
                    )
                )
                if can_link_compat:
                    pfx_link = game.prefix_dir / "pfx"
                    had_pfx = pfx_link.exists() or pfx_link.is_symlink()
                    backup = link_compatdata_to_prefix(compat, game.prefix_dir)

                    def undo_link() -> None:
                        if compat.is_symlink():
                            compat.unlink()
                        if not had_pfx and pfx_link.is_symlink():
                            pfx_link.unlink()
                        if backup is not None and not compat.exists() and backup.is_dir():
                            os.replace(backup, compat)

                    undo.push(f"unlink {compat}", undo_link)
                    steam_meta: dict[str, Any] = {
                        "user_id": paths.user_id,
                        "shortcut_appid": c.shortcut_appid,
                        "compatdata_link": encode_path(compat, None),
                    }
                    if plan.proton_name:
                        steam_meta["compat_tool"] = plan.proton_name
                    if backup is not None:
                        steam_meta["compatdata_backup"] = encode_path(backup, None)
                    game.meta["steam"] = steam_meta
                    _write_manifest(game)
                    steam_link = compat
                elif not game.meta.get("steam"):
                    steam_meta = {
                        "user_id": paths.user_id,
                        "shortcut_appid": c.shortcut_appid,
                    }
                    if plan.proton_name:
                        steam_meta["compat_tool"] = plan.proton_name
                    game.meta["steam"] = steam_meta
                    _write_manifest(game)
            if opts.remove_from_steam:
                if is_steam_running() or is_gamescope_session():
                    remove_deferred = True
                else:
                    if not remove_shortcut(paths, c.shortcut_appid):
                        raise RuntimeError(f"Shortcut {c.shortcut_appid} could not be removed from Steam.")
                    removed = True
    except Exception as exc:
        logging.exception("Adoption of %s failed; undoing it", plan.name)
        problems = undo.run()
        ambiguous = any(m.src.exists() and m.dst.exists() for m in plan.moves)
        if ambiguous:
            problems.append("both source and destination exist after failure")
        if problems:
            record["step"] = f"rollback incomplete after {record['step']}"
            record["problems"] = problems
            _write_adoption_journal(journal, record)
        else:
            journal.unlink(missing_ok=True)
        msg = str(exc) if not problems else f"{exc} (undo problems: {'; '.join(problems)})"
        raise AdoptionError(msg, rolled_back=not problems, problems=problems) from exc

    record["step"] = "committed"
    _write_adoption_journal(journal, record)
    journal.unlink(missing_ok=True)
    try:
        items = [ReceiptItem(path=str(move.dst), action="moved", bytes=move.size_bytes) for move in plan.moves]
        if game_move is None:
            items.append(ReceiptItem(path=str(game.game_dir), action="registered", bytes=dir_size_bytes(game.game_dir)))
        record_receipt(new_uid(), "install", game.name, items)
    except (OSError, ValueError, TypeError, KeyError):
        logging.exception("Could not record adoption of %s", game.name)
    progress(STEP_DONE)
    return AdoptionResult(
        game=game,
        snapshot=snapshot,
        saves_copied=saves_copied,
        steam_link=steam_link,
        removed_from_steam=removed,
        warnings=result_warnings,
        add_to_steam=opts.add_to_steam,
        shortcut_needs_repoint=shortcut_needs_repoint,
        shortcut_appid=c.shortcut_appid,
        remove_shortcut_deferred=remove_deferred,
    )
