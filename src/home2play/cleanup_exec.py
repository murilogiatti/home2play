"""Transactional cleanup execution, journal staging, and startup reconciliation."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from .app_paths import data_dir
from .cleanup_scan import CleanupCandidate, find_cleanup_candidates
from .fsutil import fsync_directory, remove_path_or_tree
from .i18n import tr
from .manifest import new_uid
from .operations import ReceiptItem, journal_dir, journal_lock, path_identity, record_receipt, write_journal
from .steam_paths import SteamPaths
from .steam_vdf import _file_lock, _steam_transaction_lock


def delete_cleanup_candidates_checked(
    paths: SteamPaths | None = None,
    candidates: list[CleanupCandidate] | None = None,
    extra_external_roots: list[Path] | None = None,
    include_system_caches: bool = False,
    home_dir: Path | None = None,
    allow_unverified_saves: bool = False,
    *,
    backed_up_paths: set[Path] | None = None,
    cancelled: Callable[[], bool] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
    removed_paths_out: set[Path] | None = None,
) -> tuple[int, int, list[str]]:
    """Revalidate each candidate immediately before deleting it and return (deleted, freed, errors)."""
    if not candidates:
        return 0, 0, []
    deleted = 0
    freed = 0
    errors: list[str] = []
    lock_ctx = (
        _steam_transaction_lock(paths.shortcuts_vdf)
        if paths is not None
        else _file_lock(data_dir(home=home_dir) / "cleanup.lock")
    )
    with journal_lock("cleanup"), lock_ctx:
        journal = journal_dir("cleanup") / f"{new_uid()}.json"
        state: dict[str, Any] = {"type": "cleanup", "items": []}
        selected: dict[Path, CleanupCandidate] = {}
        directories: set[Path] = set()
        for item in candidates:
            if not item.path.exists():
                continue
            try:
                path = item.path.parent.resolve() / item.path.name
                selected.setdefault(path, item)
                if not path.is_symlink() and path.is_dir():
                    directories.add(path)
            except (OSError, RuntimeError) as exc:
                errors.append(f"{item.label}: {exc}")
        selected = {
            path: item for path, item in selected.items()
            if directories.isdisjoint(path.parents)
        }
        fresh_by_path = {
            c.path.resolve(): c
            for c in find_cleanup_candidates(
                paths,
                extra_external_roots=extra_external_roots,
                include_system_caches=include_system_caches,
                home_dir=home_dir,
                selected_paths={item.path for item in selected.values()},
                cancelled=cancelled,
            )
        }
        if cancelled is not None and cancelled():
            return 0, 0, []
        total_items = len(selected)
        for path, item in selected.items():
            if cancelled is not None and cancelled():
                break
            if not path.exists():
                continue
            try:
                resolved = path.resolve()
            except OSError as exc:
                errors.append(f"{item.label}: {exc}")
                continue
            fresh = fresh_by_path.get(resolved)
            if fresh is None or fresh.review_only or fresh.category != item.category:
                errors.append(f"{item.label}: skipped for safety (no longer orphan/safe).")
                continue
            can_remove_unverified = allow_unverified_saves and (backed_up_paths is None or resolved in backed_up_paths)
            if fresh.has_saves and not fresh.saves_verified_migrated and not can_remove_unverified:
                errors.append(f"{item.label}: skipped for safety (unvalidated saves).")
                continue
            try:
                _stage_cleanup_item(journal, state, paths, replace(fresh, path=item.path), path)
            except (OSError, ValueError) as exc:
                errors.append(f"{item.label}: {exc}")

        if journal.exists():
            staged_total = len(state["items"])
            for idx, entry in enumerate(state["items"], start=1):
                if cancelled is not None and cancelled():
                    _restore_staged_cleanup_item(journal, state, entry)
                    if progress_cb is not None:
                        progress_cb(idx, max(total_items, staged_total))
                    continue
                try:
                    _finish_cleanup_item(journal, state, entry)
                except (OSError, ValueError) as exc:
                    errors.append(f"{entry['label']}: {exc}")
                if entry["status"] == "removed":
                    deleted += 1
                    freed += entry["bytes"]
                    if removed_paths_out is not None:
                        removed_paths_out.add(Path(entry["path"]))
                        for orig_item in selected.values():
                            if orig_item.label == entry["label"]:
                                removed_paths_out.add(orig_item.path)
                if progress_cb is not None:
                    progress_cb(idx, max(total_items, staged_total))
            _complete_cleanup(journal, state)
    return deleted, freed, errors


def _cleanup_trash(journal: Path, path: Path, index: int) -> Path:
    # On-disk name shared with earlier releases.
    return path.parent / f".deckinstall-trash-{journal.stem}-{index}"


def _stage_cleanup_item(
    journal: Path, state: dict[str, Any], paths: SteamPaths | None, item: CleanupCandidate, path: Path,
) -> None:
    def discard(remove: Callable[[Path], None]) -> None:
        if item.idle_prefix is not None:
            from .play_monitor import running_game_prefixes

            if running_game_prefixes((item.idle_prefix,)):
                raise ValueError(tr("cleanup.wine_running"))
        identity = path_identity(path)
        if identity is None:
            raise FileNotFoundError(path)
        trash = _cleanup_trash(journal, path, len(state["items"]))
        entry = {
            "path": str(path), "identity": identity, "parent": path_identity(path.parent),
            "trash": str(trash), "status": "staging", "bytes": item.size_bytes,
            "label": item.label,
            "recreate": item.category == "Prefix Cache" and path.name.lower() == "temp",
            "empty": item.category == "Empty Game Folder", "action": "removed",
        }
        state["items"].append(entry)
        write_journal(journal, state, "discarding")
        try:
            trash.mkdir(mode=0o700)
            path.rename(trash / "item")
        except OSError:
            # A failed rename leaves the item at its original path. Keep the
            # category-specific deletion and record that it ran in place.
            entry.update(status="direct", action="removed_directly")
            write_journal(journal, state, "discarding")
            remove(path)
        else:
            fsync_directory(trash)
            fsync_directory(path.parent)
            entry["status"] = "staged"
            write_journal(journal, state, "discarding")

    if item.category == "Empty Game Folder":
        if any(path.iterdir()):
            raise ValueError(tr("maint.cleanup_folder_changed"))
        discard(Path.rmdir)
    elif item.category == "Imported Save Backup":
        from .steam_prefixes import remove_imported_save_backup

        if not remove_imported_save_backup(paths, item.path, discard=discard):
            raise ValueError(tr("maint.cleanup_backup_changed"))
    elif item.category == "Duplicate Save Snapshot":
        from .ludusavi import remove_import_duplicate

        if not remove_import_duplicate(item.path, discard=discard):
            raise ValueError(tr("maint.cleanup_snapshot_changed"))
    elif item.category == "Runtime Residue":
        from .runtime_manager import remove_runtime_leftover

        if not remove_runtime_leftover(item.path, discard=discard):
            raise ValueError(tr("maint.cleanup_runtime_changed"))
    elif item.category == "Old Proton/Runtime":
        from .runtime_manager import remove_compat_tool

        remove_compat_tool(item.path, managed_only=True, discard=discard)
    else:
        discard(lambda target: remove_path_or_tree(target, ignore_errors=False))


def _restore_staged_cleanup_item(journal: Path, state: dict[str, Any], entry: dict[str, Any]) -> None:
    """Restore an item still in staging back to its original path when the user cancels."""
    if entry["status"] != "staged":
        return
    path, trash = Path(entry["path"]), Path(entry["trash"])
    staged = trash / "item"
    try:
        if staged.exists() and not path.exists():
            entry["status"] = "restoring"
            write_journal(journal, state, "discarding")
            staged.rename(path)
            if trash.is_dir() and not trash.is_symlink():
                trash.rmdir()
            fsync_directory(path.parent)
            entry["status"] = "skipped"
            write_journal(journal, state, "discarding")
    except OSError:
        pass


def _finish_cleanup_item(journal: Path, state: dict[str, Any], entry: dict[str, Any]) -> None:
    status = entry["status"]
    if status in ("removed", "skipped"):
        return
    path, trash = Path(entry["path"]), Path(entry["trash"])
    staged = trash / "item"
    if trash.is_symlink():
        raise OSError(f"Cleanup discard changed: {trash}")
    parent = path_identity(path.parent)
    if parent is None or parent != entry["parent"] or path.parent.resolve() != path.parent:
        raise OSError(f"Cleanup filesystem unavailable: {path.parent}")
    staged_id = path_identity(staged)
    if staged_id is not None:
        if staged_id != entry["identity"]:
            raise OSError(f"Cleanup discard changed: {trash}")
        if entry["empty"] and any(staged.iterdir()):
            if path_identity(path) is not None:
                raise FileExistsError(path)
            entry["status"] = "restoring"
            write_journal(journal, state, "discarding")
            staged.rename(path)
            status = "skipped"
        else:
            # The durable staged state lets recovery recognize a purge that
            # finished just before the process stopped.
            if status == "staging":
                entry["status"] = "staged"
                write_journal(journal, state, "discarding")
            if entry["empty"]:
                staged.rmdir()
            else:
                remove_path_or_tree(staged, ignore_errors=False)
            status = "removed"
    elif status == "staged" or (status == "direct" and path_identity(path) != entry["identity"]):
        status = "removed"
    else:
        status = "skipped"
    if trash.is_dir() and not trash.is_symlink():
        trash.rmdir()
    if status == "removed" and entry["recreate"]:
        path.mkdir(exist_ok=True)
    fsync_directory(path.parent)
    entry["status"] = status
    write_journal(journal, state, "discarding")


def _complete_cleanup(journal: Path, state: dict[str, Any]) -> None:
    if any(entry["status"] not in ("removed", "skipped") for entry in state["items"]):
        return
    items = [
        ReceiptItem(path=entry["path"], action=entry["action"], bytes=entry["bytes"])
        for entry in state["items"] if entry["status"] == "removed"
    ]
    if state["step"] != "completed":
        if items:
            try:
                record_receipt(journal.stem, "cleanup", "cleanup", items)
            except Exception as exc:
                logging.warning("Could not record completed cleanup %s: %s", journal.stem, exc)
        write_journal(journal, state, "completed")
    journal.unlink(missing_ok=True)


def reconcile_cleanup(journal: Path, state: dict[str, Any]) -> None:
    for index, entry in enumerate(state["items"]):
        path, trash = Path(entry["path"]), Path(entry["trash"])
        if not path.is_absolute() or trash != _cleanup_trash(journal, path, index) or trash.is_symlink():
            raise ValueError(f"Invalid cleanup discard path: {trash}")
        if entry["status"] not in ("removed", "skipped"):
            parent = path_identity(path.parent)
            if parent is None or parent != entry["parent"] or path.parent.resolve() != path.parent:
                raise OSError(f"Cleanup filesystem unavailable: {path.parent}")
    errors = []
    for entry in state["items"]:
        try:
            _finish_cleanup_item(journal, state, entry)
        except OSError as exc:
            errors.append(str(exc))
    if errors:
        raise OSError("\n".join(errors))
    _complete_cleanup(journal, state)
