"""Durable operation journals and the bounded maintenance history."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import stat
from collections.abc import Iterator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import Any, TypedDict, cast

from .app_paths import data_dir, state_dir
from .fsutil import atomic_write_text, file_lock, open_regular_fd, remove_path_or_tree
from .manifest import new_uid, now_iso

# On-disk name shared with earlier releases.
_EXTRACTION_PREFIXES = (
    ".deckinstall_stage_", "deckinstall_pfx_", ".deckinstall-prefix-", "deckinstall_gog_", "home2play_tools_",
)
_RECEIPT_KINDS = ("install", "cleanup", "uninstall")
_RECEIPT_ACTIONS = ("moved", "registered", "removed", "removed_directly", "source_not_removed")


class ReceiptItem(TypedDict):
    path: str
    action: str
    bytes: int


class Receipt(TypedDict):
    id: str
    type: str
    date: str
    title: str
    total_bytes: int
    items: list[ReceiptItem]


def journal_dir(kind: str) -> Path:
    return state_dir() / "ops" / kind


def journal_lock(kind: str) -> AbstractContextManager[None]:
    return file_lock(journal_dir(kind) / ".lock")


def write_journal(path: Path, data: dict[str, Any], step: str) -> None:
    data["step"] = step
    atomic_write_text(path, json.dumps(data, ensure_ascii=False) + "\n")


def path_identity(path: Path) -> list[int] | None:
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None
    return [st.st_dev, st.st_ino]


def receipts_path() -> Path:
    return data_dir() / "receipts.json"


def _valid_receipt(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    items = data.get("items")
    return (
        all(isinstance(data.get(key), str) for key in ("id", "type", "date", "title"))
        and data["type"] in _RECEIPT_KINDS
        and type(data.get("total_bytes")) is int
        and isinstance(items, list)
        and all(
            isinstance(item, dict)
            and isinstance(item.get("path"), str)
            and item.get("action") in _RECEIPT_ACTIONS
            and type(item.get("bytes")) is int
            for item in items
        )
    )


def read_receipts() -> tuple[list[Receipt], bool]:
    """Return the history and whether its on-disk format is corrupt."""
    try:
        data = json.loads(receipts_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [], False
    except (ValueError, RecursionError):
        return [], True
    if not isinstance(data, list) or not all(_valid_receipt(receipt) for receipt in data):
        return [], True
    return cast(list[Receipt], data), False


def list_receipts() -> list[Receipt]:
    return read_receipts()[0]


def record_receipt(op_id: str, kind: str, title: str, items: list[ReceiptItem]) -> None:
    path = receipts_path()
    with file_lock(path.with_suffix(".lock")):
        receipts, corrupt = read_receipts()
        if corrupt:
            backup = path.with_suffix(".json.bad")
            if backup.exists() or backup.is_symlink():
                backup = backup.with_name(f"{backup.name}.{new_uid()}")
            path.replace(backup)
            logging.warning("Preserved corrupt receipt history at %s", backup)
        if any(receipt["id"] == op_id for receipt in receipts):
            return
        receipts.insert(0, Receipt(
            id=op_id, type=kind, date=now_iso(), title=title,
            total_bytes=sum(item["bytes"] for item in items), items=items,
        ))
        atomic_write_text(path, json.dumps(receipts[:100], indent=2, ensure_ascii=False) + "\n")


@contextmanager
def _extraction_lock(journal: Path) -> Iterator[bool]:
    """Hold a nonblocking flock on this workspace's sidecar, including within one process."""
    lock = journal.with_suffix(".lock")
    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Not a regular extraction lock: {lock}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _forget_extraction(journal: Path) -> None:
    with journal_lock("extract"):
        journal.with_suffix(".lock").unlink(missing_ok=True)
        journal.unlink(missing_ok=True)


@contextmanager
def extraction_workspace(parent: Path, prefix: str) -> Iterator[Path]:
    """Record the exact app-owned workspace before creating it."""
    if prefix not in _EXTRACTION_PREFIXES:
        raise ValueError(f"Unknown extraction workspace prefix: {prefix}")
    op_id = new_uid()
    workspace = parent.resolve() / f"{prefix}{op_id}"
    journal = journal_dir("extract") / f"{op_id}.json"
    with ExitStack() as stack:
        with journal_lock("extract"):
            if journal.exists() or journal.is_symlink():
                raise FileExistsError(journal)
            write_journal(journal, {
                "type": "extract", "workspace": str(workspace), "parent_id": path_identity(workspace.parent),
            }, "extracting")
            if not stack.enter_context(_extraction_lock(journal)):
                raise FileExistsError(journal)
        workspace.mkdir(mode=0o700)
        try:
            yield workspace
        finally:
            remove_path_or_tree(workspace, ignore_errors=False)
            _forget_extraction(journal)


def _read_journal(journal: Path, kind: str) -> dict[str, Any]:
    with os.fdopen(open_regular_fd(journal), encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or data.get("type") != kind:
        raise ValueError(f"Invalid {kind} journal: {journal}")
    return data


def _recover_extraction(journal: Path) -> bool:
    with ExitStack() as stack:
        with journal_lock("extract"):
            try:
                mode = journal.lstat().st_mode
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(mode):
                raise ValueError(f"Not a regular extraction journal: {journal}")
            if not stack.enter_context(_extraction_lock(journal)):
                return False
            data = _read_journal(journal, "extract")
        workspace = Path(data["workspace"])
        if not workspace.is_absolute() or workspace.name not in {
            f"{prefix}{journal.stem}" for prefix in _EXTRACTION_PREFIXES
        }:
            raise ValueError(f"Invalid extraction workspace: {workspace}")
        parent = path_identity(workspace.parent)
        if parent is None or parent != data["parent_id"] or workspace.parent.resolve() != workspace.parent:
            raise OSError(f"Extraction filesystem unavailable: {workspace.parent}")
        if path_identity(workspace) is not None and (workspace.is_symlink() or not workspace.is_dir()):
            raise ValueError(f"Invalid extraction workspace: {workspace}")
        remove_path_or_tree(workspace, ignore_errors=False)
        _forget_extraction(journal)
        return True


def reconcile_operations() -> tuple[int, list[Path]]:
    from .cleanup import reconcile_cleanup
    from .lan_game_transfer import reconcile_lan_transfer
    from .runtime_manager import reconcile_runtime_publish
    from .save_sync import reconcile_save_restore
    from .standalone import reconcile_install

    recovered = 0
    pending: list[Path] = []
    for kind, recover in (
        ("install", reconcile_install),
        ("cleanup", reconcile_cleanup),
        ("save_restore", reconcile_save_restore),
        ("runtime_publish", reconcile_runtime_publish),
        ("lan_transfer", reconcile_lan_transfer),
    ):
        folder = journal_dir(kind)
        if not any(folder.glob("*.json")):
            continue
        with journal_lock(kind):
            for journal in sorted(folder.glob("*.json")):
                try:
                    recover(journal, _read_journal(journal, kind))
                    recovered += 1
                except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                    logging.exception("Could not recover operation %s", journal)
                    pending.append(journal)

    extract_dir = journal_dir("extract")
    if extract_dir.exists():
        with journal_lock("extract"):
            journals = sorted(extract_dir.glob("*.json"))
        for journal in journals:
            try:
                recovered += _recover_extraction(journal)
            except (OSError, ValueError, TypeError, KeyError, RuntimeError):
                logging.exception("Could not recover operation %s", journal)
                pending.append(journal)
    return recovered, pending
