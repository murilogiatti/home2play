"""Transactional save & prefix-state restoration with durable rollback journals."""

from __future__ import annotations

import hashlib
import logging
import os
import stat
import tempfile
from collections.abc import Callable
from pathlib import Path

from . import save_sync_repo as repo
from .fsutil import file_lock, is_within
from .save_discovery import _require_safe_drive_c, _require_safe_wine_root
from .steam_prefixes import (
    _RESTORE_MAX_ENTRIES,
    _RESTORE_MAX_FILE_BYTES,
    _RESTORE_MAX_TOTAL_BYTES,
    _safe_parents_within,
)

_PREFIX_STATE_MAX_BYTES = 256 * 1024 * 1024


def _wrap_restore_error(exc: Exception, safety: Path | None) -> Exception:
    """Attach the created safety snapshot path to a restore failure while preserving OSError."""
    if safety is None or str(safety) in str(exc):
        return exc
    msg = f"{exc} (safety snapshot: {safety})"
    if isinstance(exc, OSError):
        try:
            return type(exc)(msg)
        except TypeError:
            return OSError(msg)
    return RuntimeError(msg)

def _restore_lock_path(lock_root: Path) -> Path:
    from .operations import journal_dir

    anchor = hashlib.sha256(str(lock_root.resolve()).encode("utf-8")).hexdigest()[:16]
    return journal_dir("save_restore") / f".prefix-{anchor}.lock"

def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)

def _recover_save_restore_journal(journal: Path, data: dict[str, object]) -> None:
    """Idempotently finish or roll back an interrupted multi-file save restore."""
    from .operations import path_identity

    lock_root_raw = data.get("lock_root")
    entries = data.get("entries")
    step = data.get("step")
    if not isinstance(lock_root_raw, str) or not isinstance(entries, list) or step not in ("committing", "committed"):
        raise ValueError(f"Invalid save_restore journal: {journal}")

    lock_root = Path(lock_root_raw)
    with file_lock(_restore_lock_path(lock_root)):
        if not journal.exists():
            return
        if step == "committed":
            for raw in entries:
                if not isinstance(raw, dict):
                    continue
                bak_raw = raw.get("bak")
                orig_id = raw.get("orig_id")
                if isinstance(bak_raw, str) and isinstance(orig_id, list):
                    bak_path = Path(bak_raw)
                    if not bak_path.is_symlink() and path_identity(bak_path) == orig_id:
                        bak_path.unlink(missing_ok=True)
            journal.unlink(missing_ok=True)
            return

        # Interrupted mid-commit: roll back every file using recorded inode identities.
        # Preserve both target and backup if target was independently modified after the crash.
        for raw in reversed(entries):
            if not isinstance(raw, dict):
                continue
            target_raw = raw.get("target")
            tmp_raw = raw.get("tmp")
            bak_raw = raw.get("bak")
            existed = bool(raw.get("existed"))
            orig_id = raw.get("orig_id")
            tmp_id = raw.get("tmp_id")
            bak_placeholder_id = raw.get("bak_placeholder_id")
            if not isinstance(target_raw, str):
                continue
            target = Path(target_raw)
            target_id = None if target.is_symlink() else path_identity(target)
            if existed:
                if isinstance(bak_raw, str):
                    bak_path = Path(bak_raw)
                    if not bak_path.is_symlink():
                        bak_id = path_identity(bak_path)
                        if isinstance(orig_id, list) and bak_id == orig_id:
                            if target_id is None or (isinstance(tmp_id, list) and target_id == tmp_id):
                                os.replace(bak_path, target)
                            else:
                                logging.warning(
                                    "Preserving both modified %s and pre-restore backup %s",
                                    target, bak_path,
                                )
                        elif isinstance(bak_placeholder_id, list) and bak_id == bak_placeholder_id:
                            bak_path.unlink(missing_ok=True)
            else:
                if not target.is_symlink() and isinstance(tmp_id, list) and target_id == tmp_id:
                    target.unlink(missing_ok=True)
            if isinstance(tmp_raw, str) and isinstance(tmp_id, list):
                tmp_path = Path(tmp_raw)
                if not tmp_path.is_symlink() and path_identity(tmp_path) == tmp_id:
                    tmp_path.unlink(missing_ok=True)
        journal.unlink(missing_ok=True)

def reconcile_save_restore(journal: Path, data: dict[str, object]) -> None:
    """Entry point used by operations.reconcile_operations()."""
    _recover_save_restore_journal(journal, data)

def _commit_staged_files(
    staged: list[tuple[Path, Path]],
    *,
    mtime: float | None = None,
    post_commit: Callable[[], None] | None = None,
    lock_root: Path | None = None,
) -> None:
    """Validate every target and atomically replace them all, with a durable rollback journal."""
    if not staged and post_commit is None:
        return
    from .manifest import new_uid
    from .operations import journal_dir, path_identity, write_journal

    effective_lock_root = lock_root or (staged[0][1].parent if staged else Path("."))
    with file_lock(_restore_lock_path(effective_lock_root)):
        for _tmp_path, target in staged:
            if target.is_symlink():
                raise OSError(f"Refusing to overwrite symlink target: {target}")
            if target.exists() and target.is_dir():
                raise IsADirectoryError(f"Target path is a directory: {target}")

        # Flush staged files and prepare backup placeholders + durable journal before mutating targets.
        prepared: list[tuple[Path, Path, Path | None, bool, list[int] | None, list[int] | None, list[int] | None]] = []
        journal_entries: list[dict[str, object]] = []
        try:
            for tmp_path, target in staged:
                with tmp_path.open("rb") as fh:
                    os.fsync(fh.fileno())
                tmp_id = path_identity(tmp_path)
                orig_id = path_identity(target)
                existed = orig_id is not None
                bak_path: Path | None = None
                bak_placeholder_id: list[int] | None = None
                if existed:
                    fd, bak_name = tempfile.mkstemp(
                        prefix=f".{target.name}.", suffix=".bak.tmp", dir=str(target.parent)
                    )
                    os.close(fd)
                    bak_path = Path(bak_name)
                    bak_placeholder_id = path_identity(bak_path)
                prepared.append((tmp_path, target, bak_path, existed, orig_id, tmp_id, bak_placeholder_id))
                journal_entries.append({
                    "target": str(target),
                    "tmp": str(tmp_path),
                    "bak": str(bak_path) if bak_path is not None else None,
                    "existed": existed,
                    "orig_id": orig_id,
                    "tmp_id": tmp_id,
                    "bak_placeholder_id": bak_placeholder_id,
                })
        except BaseException:
            for _tmp, _target, bak_path, _existed, _orig_id, _tmp_id, _bp_id in prepared:
                if bak_path is not None:
                    bak_path.unlink(missing_ok=True)
            raise

        jpath: Path | None = None
        journal_data: dict[str, object] = {
            "type": "save_restore",
            "lock_root": str(effective_lock_root.resolve()),
            "entries": journal_entries,
        }
        if staged:
            jpath = journal_dir("save_restore") / f"{new_uid()}.json"
            write_journal(jpath, journal_data, "committing")

        committed: list[tuple[Path, Path | None, bool, list[int] | None, list[int] | None]] = []
        remaining_idx = 0
        try:
            for idx, (tmp_path, target, bak_path, existed, orig_id, tmp_id, _bp_id) in enumerate(prepared):
                remaining_idx = idx
                if existed and bak_path is not None:
                    os.replace(target, bak_path)
                committed.append((target, bak_path, existed, orig_id, tmp_id))
                os.replace(tmp_path, target)
                remaining_idx = idx + 1
            if post_commit is not None:
                post_commit()
        except BaseException:
            rollback_ok = True
            for target, bak_path, existed, orig_id, tmp_id in reversed(committed):
                try:
                    target_id = path_identity(target)
                    if existed and bak_path is not None:
                        if path_identity(bak_path) == orig_id and target_id in (None, tmp_id):
                            os.replace(bak_path, target)
                        else:
                            rollback_ok = False
                            logging.warning(
                                "Skipping rollback of save file %s due to concurrent modification", target
                            )
                    elif not existed:
                        if target_id == tmp_id:
                            target.unlink(missing_ok=True)
                        elif target_id is not None:
                            rollback_ok = False
                            logging.warning(
                                "Skipping unlink of save file %s due to concurrent modification", target
                            )
                except OSError as rb_exc:
                    rollback_ok = False
                    logging.warning("Could not roll back save file %s: %s", target, rb_exc)
            for tmp_path, _target, bak_path, _existed, _orig_id, tmp_id, bp_id in prepared[remaining_idx:]:
                if path_identity(tmp_path) == tmp_id:
                    tmp_path.unlink(missing_ok=True)
                if bak_path is not None and path_identity(bak_path) == bp_id:
                    bak_path.unlink(missing_ok=True)
            if jpath is not None and rollback_ok:
                jpath.unlink(missing_ok=True)
            raise

        for parent_dir in {target.parent for _tmp_path, target in staged}:
            _fsync_dir(parent_dir)
        if jpath is not None:
            write_journal(jpath, journal_data, "committed")
        for _target, bak_path, _existed, _orig_id, _tmp_id in committed:
            if bak_path is not None:
                bak_path.unlink(missing_ok=True)
        if jpath is not None:
            jpath.unlink(missing_ok=True)
        if mtime is not None:
            for _tmp_path, target in staged:
                try:
                    os.utime(target, (mtime, mtime))
                except OSError:
                    pass

def restore_prefix_state_snapshot(snapshot_zip: Path, prefix_dir: Path) -> tuple[int, int]:
    """Safely restore .reg and system DLL files from a prefix state snapshot ZIP."""
    if not snapshot_zip.is_file() or snapshot_zip.is_symlink():
        raise FileNotFoundError(f"Prefix state snapshot not found: {snapshot_zip}")

    root, wine_root = _require_safe_wine_root(prefix_dir)
    _, drive_c = _require_safe_drive_c(root)
    wine_root.mkdir(parents=True, exist_ok=True)
    drive_c.mkdir(parents=True, exist_ok=True)
    wine_root_resolved = wine_root.resolve()
    drive_c_resolved = drive_c.resolve()

    staged_by_target: dict[Path, tuple[Path, str]] = {}
    total_bytes = 0
    try:
        with repo._open_revision_zip(snapshot_zip) as zf:
            infolist = zf.infolist()
            if len(infolist) > _RESTORE_MAX_ENTRIES:
                raise RuntimeError(
                    f"Prefix state snapshot exceeds maximum entry count ({_RESTORE_MAX_ENTRIES})"
                )
            for info in infolist:
                if info.is_dir():
                    continue
                if stat.S_ISLNK((info.external_attr >> 16) & 0o170000):
                    continue
                filename = info.filename
                if not filename or filename.startswith("/") or "\\" in filename:
                    continue
                parts = Path(filename).parts
                if any(p in ("..", "", ".") for p in parts):
                    continue
                rel_parts: tuple[str, ...]
                if parts[0] == "reg" and len(parts) == 2 and parts[1].lower().endswith(".reg"):
                    base_dir = wine_root
                    base_resolved = wine_root_resolved
                    rel_parts = (parts[1],)
                    kind = "reg"
                elif parts[0] == "dll" and len(parts) >= 2:
                    base_dir = drive_c
                    base_resolved = drive_c_resolved
                    rel_parts = parts[1:]
                    kind = "dll"
                else:
                    continue

                if info.file_size > _RESTORE_MAX_FILE_BYTES:
                    raise RuntimeError(f"Snapshot file too large: {info.filename}")
                if not _safe_parents_within(base_dir, base_resolved, rel_parts[:-1]):
                    continue

                target = base_dir.joinpath(*rel_parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                if not is_within(target.parent, base_resolved) or target.is_symlink():
                    continue
                if target.exists() and target.is_dir():
                    raise IsADirectoryError(f"Target path is a directory: {target}")

                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
                )
                tmp_path = Path(tmp_name)
                try:
                    copied = 0
                    with zf.open(info, "r") as src_fh, os.fdopen(fd, "wb") as dst_fh:
                        fd = -1
                        while chunk := src_fh.read(65536):
                            copied += len(chunk)
                            total_bytes += len(chunk)
                            if (
                                copied > _RESTORE_MAX_FILE_BYTES
                                or total_bytes > _RESTORE_MAX_TOTAL_BYTES
                            ):
                                raise RuntimeError(
                                    f"Decompression limit exceeded on {info.filename}"
                                )
                            dst_fh.write(chunk)
                        dst_fh.flush()
                        os.fsync(dst_fh.fileno())
                        st_fd = os.fstat(dst_fh.fileno())
                    st_path = tmp_path.lstat()
                    if (st_path.st_dev, st_path.st_ino) != (st_fd.st_dev, st_fd.st_ino):
                        raise RuntimeError(f"Staged temporary file changed unexpectedly: {tmp_path}")
                except BaseException:
                    if fd >= 0:
                        os.close(fd)
                    tmp_path.unlink(missing_ok=True)
                    raise

                prev = staged_by_target.get(target)
                if prev is not None:
                    prev[0].unlink(missing_ok=True)
                staged_by_target[target] = (tmp_path, kind)

        staged = [(tmp_path, target) for target, (tmp_path, _kind) in staged_by_target.items()]
        _commit_staged_files(staged, lock_root=root)
    except BaseException:
        for tmp_path, _kind in staged_by_target.values():
            tmp_path.unlink(missing_ok=True)
        raise

    reg_count = sum(1 for _tmp_path, kind in staged_by_target.values() if kind == "reg")
    dll_count = sum(1 for _tmp_path, kind in staged_by_target.values() if kind == "dll")
    return reg_count, dll_count
