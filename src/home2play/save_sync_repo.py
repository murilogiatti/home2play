"""Shared save-sync folder, format 2: one immutable, self-contained ZIP per revision.

Layout (inside the folder the user picked, replicated by Syncthing, rclone, rsync, SFTP...)::

    <root>/.deckinstall-sync.json         {"format": 2}: tells a real sync folder from a missing disk
    <root>/<game>/revs/<rev_id>.zip       one revision, never rewritten
    <root>/<game>/.staging/               half-written revisions of this device (ignored by readers)

Every revision ZIP carries ``deckinstall-revision.json`` with its id, the ids of the revisions
it replaces (``parents``), the save history id, the device that made it, the digest of its save
files and their count. A revision is used only when the ZIP opens, every entry passes its CRC and
the save files hash to the recorded digest, so a file still being transferred, truncated or
damaged is "waiting" and never restored. The current state is computed from the parents: the
heads are the revisions no other one replaces. Two heads with different saves are a conflict;
nothing is ever overwritten, so a device that was offline can only add a branch.

The transport only copies files. This module owns format, integrity, identity and conflicts.
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shutil
import tempfile
import time
import uuid
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

from .app_paths import cache_dir, state_dir
from .fsutil import atomic_write_bytes, file_lock

FORMAT = 2
# On-disk name shared with earlier releases.
ROOT_MARKER = ".deckinstall-sync.json"
REVS_DIR = "revs"
STAGING_DIR = ".staging"
# On-disk name shared with earlier releases.
REV_MANIFEST = "deckinstall-revision.json"
_MANIFEST_MAX = 64 * 1024
MAX_ZIP_DIRECTORY_BYTES = 96 * 1024 * 1024
_DEFAULT_MAX_ENTRIES = 20_000
_DEFAULT_MAX_FILE_BYTES = 512 * 1024 * 1024
_DEFAULT_MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024


class SyncFolderUnavailable(RuntimeError):
    """The sync folder is missing, not mounted, or was replaced: nothing is read or written."""


class SyncRemoteChanged(RuntimeError):
    """The shared folder changed since the plan was made: plan again (nothing was written)."""


class RevisionInvalid(RuntimeError):
    """A revision is incomplete, damaged or does not match its manifest."""


class _ZipLimitExceeded(RevisionInvalid):
    """The archive payload exceeds its entry or byte budget."""


@dataclass(frozen=True)
class Revision:
    rev_id: str
    path: Path
    parents: tuple[str, ...]
    save_id: str
    content_digest: str
    file_count: int
    uncompressed_bytes: int
    created_at: float
    device_id: str = ""
    device_label: str = ""
    game_name: str = ""
    app_version: str = ""
    stored_bytes: int = 0
    pruned: bool = False  # only its manifest is left (the saves were cleaned up to free space)
    steam_appid: int | None = None  # a hint of which game these saves belong to


@dataclass
class RepoState:
    """What a game's folder holds right now."""

    revisions: dict[str, Revision] = field(default_factory=dict)
    waiting: list[Path] = field(default_factory=list)  # incomplete or invalid revision files

    def heads(self) -> list[Revision]:
        replaced = {p for rev in self.revisions.values() for p in rev.parents}
        return sorted(
            (r for r in self.revisions.values() if r.rev_id not in replaced),
            key=lambda r: (r.created_at, r.rev_id),
        )

    def distinct_heads(self) -> list[Revision]:
        """Heads with different saves (the newest of each identical group)."""
        by_digest: dict[str, Revision] = {}
        for rev in self.heads():
            by_digest[rev.content_digest] = rev  # heads() is oldest first: keep the newest
        return sorted(by_digest.values(), key=lambda r: (r.created_at, r.rev_id))

    def ancestors(self, rev_id: str) -> set[str]:
        seen: set[str] = set()
        stack = [rev_id]
        while stack:
            cur = self.revisions.get(stack.pop())
            if cur is None:
                continue
            for parent in cur.parents:
                if parent not in seen:
                    seen.add(parent)
                    stack.append(parent)
        return seen


# --- device identity -------------------------------------------------------------------------


def _state_dir() -> Path:
    return state_dir()


_MACHINE_ID_FILES = (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id"))


def _machine_hash(purpose: str) -> str:
    """An app-specific one-way hash of the OS install's machine-id and this user ("" without one).

    The machine-id itself never leaves this computer (like systemd's app-specific ids); the user
    id keeps two accounts on one computer apart."""
    for path in _MACHINE_ID_FILES:
        try:
            with path.open("rb") as fh:
                raw = fh.read(64).decode("ascii").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if len(raw) == 32 and all(c in "0123456789abcdef" for c in raw) and raw.strip("0"):
            return hashlib.sha256(f"home2play:{purpose}:{raw}:{os.getuid()}".encode()).hexdigest()[:32]
    return ""


def machine_tag() -> str:
    """Tells this computer apart from another one that mounts the same prefix (microSD)."""
    return _machine_hash("sync-base")


def device_id() -> str:
    """An id for this device (no personal data), created once.

    A new one comes from the machine-id, so losing the state folder ("Remove everything", a
    cleaned home) gives the same id back and this device keeps its sync history."""
    path = _state_dir() / "device_id"
    try:
        value = path.read_text(encoding="utf-8").strip()
        if len(value) == 32 and all(c in "0123456789abcdef" for c in value):
            return value
    except OSError:
        pass
    value = _machine_hash("device") or uuid.uuid4().hex
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(path, value.encode())
    except OSError as exc:
        logging.warning("Could not save the device id: %s", exc)
    return value


def device_label() -> str:
    """The machine model (e.g. "Jupiter", "ROG Strix G16"): shown in conflicts, never a user name."""
    try:
        vendor = Path("/sys/class/dmi/id/sys_vendor").read_text(encoding="utf-8").strip()
        product = Path("/sys/class/dmi/id/product_name").read_text(encoding="utf-8").strip()
    except OSError:
        return "Linux PC"
    label = f"{vendor} {product}".strip() if product and vendor.split()[0:1] != product.split()[0:1] else product
    return "".join(c for c in label if c.isprintable())[:60] or "Linux PC"


# --- the shared folder -----------------------------------------------------------------------


def _known_roots_file() -> Path:
    return _state_dir() / "sync_roots.json"


def _known_roots() -> set[str]:
    try:
        raw = json.loads(_known_roots_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    return {str(p) for p in raw.get("roots", [])} if isinstance(raw, dict) else set()


def _remember_root(root: Path) -> None:
    roots = _known_roots() | {str(root)}
    try:
        _known_roots_file().parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(_known_roots_file(), json.dumps({"roots": sorted(roots)}, indent=2).encode())
    except OSError as exc:
        logging.warning("Could not remember the sync folder %s: %s", root, exc)


def _root_key(sync_root: Path) -> Path:
    try:
        return sync_root.absolute()
    except OSError:
        return sync_root


def is_new_sync_root(sync_root: Path) -> bool:
    """True for a folder this device never used and that has no marker yet (first setup)."""
    if str(_root_key(sync_root)) in _known_roots() or (sync_root / ROOT_MARKER).exists():
        return False
    return sync_root.is_dir() or (sync_root.parent.is_dir() and not sync_root.is_symlink())


def sync_root_id(sync_root: Path) -> str:
    """Return the root_id recorded in .deckinstall-sync.json, or '' when absent."""
    marker = sync_root / ROOT_MARKER
    try:
        if marker.is_file() and not marker.is_symlink():
            raw = json.loads(marker.read_text(encoding="utf-8"))
            rid = raw.get("root_id") if isinstance(raw, dict) else None
            if isinstance(rid, str) and rid:
                return rid
    except (OSError, ValueError) as exc:
        logging.debug("Could not read sync root id from %s: %s", marker, exc)
    return ""


def open_sync_root(sync_root: Path, *, initialize: bool = True) -> Path:
    """Check that sync_root is the sync folder this device uses.

    Only a folder this device never used is created (first setup). A folder used before that
    is missing or lost its marker (a removable disk not mounted, an
    empty mount point, another folder in its place) is unavailable, never "empty". The first
    use writes the marker (which the transport then copies to the other devices).
    """
    key = _root_key(sync_root)
    if not sync_root.is_dir():
        known = str(key) in _known_roots()
        if known or not initialize or not sync_root.parent.is_dir() or sync_root.is_symlink():
            raise SyncFolderUnavailable(
                f"The sync folder is not available (not found or not mounted): {sync_root}"
                + (". It was used before, so it is not created again; mount the disk or pick the folder."
                   if known else "")
            )
        sync_root.mkdir()  # first setup of a folder this device never used
    marker = sync_root / ROOT_MARKER
    if marker.is_file() and not marker.is_symlink():
        try:
            raw = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SyncFolderUnavailable(f"The sync folder marker cannot be read: {marker} ({exc})") from exc
        fmt = raw.get("format") if isinstance(raw, dict) else None
        if not isinstance(fmt, int) or fmt < FORMAT:
            raise SyncFolderUnavailable(f"Unknown sync folder marker: {marker}")
        if fmt > FORMAT:
            raise SyncFolderUnavailable(
                f"This sync folder was set up by a newer home2play (format {fmt}); update home2play"
            )
        if str(key) not in _known_roots():
            _remember_root(key)
        return sync_root
    if str(key) in _known_roots():
        raise SyncFolderUnavailable(
            f"The sync folder is not the one used before (its marker {ROOT_MARKER} is missing): "
            f"{sync_root}. Mount the disk or check the folder; nothing was changed."
        )
    if not initialize:
        raise SyncFolderUnavailable(f"The sync folder is not set up yet: {sync_root}")
    atomic_write_bytes(
        marker,
        json.dumps({"format": FORMAT, "root_id": uuid.uuid4().hex}, indent=2).encode(),
    )
    _remember_root(key)
    return sync_root


# --- reading revisions -----------------------------------------------------------------------


def _read_manifest(zf: zipfile.ZipFile) -> dict[str, object]:
    try:
        info = zf.getinfo(REV_MANIFEST)
    except KeyError as exc:
        raise RevisionInvalid("no revision manifest") from exc
    if info.file_size > _MANIFEST_MAX:
        raise RevisionInvalid("revision manifest too large")
    if info.compress_type not in _ALLOWED_COMPRESSION:
        raise RevisionInvalid("archive uses an unsupported compression method")
    try:
        raw = json.loads(zf.read(info).decode("utf-8"))
    except (ValueError, zipfile.BadZipFile, OSError) as exc:
        raise RevisionInvalid(f"unreadable revision manifest: {exc}") from exc
    if not isinstance(raw, dict):
        raise RevisionInvalid("revision manifest is not an object")
    return raw


def _is_hex(value: object, length: int) -> bool:
    return isinstance(value, str) and len(value) == length and all(c in "0123456789abcdef" for c in value)


def _revision_from_manifest(raw: dict[str, object], path: Path) -> Revision:
    rev_id = raw.get("rev_id")
    parents = raw.get("parents")
    if raw.get("format") != FORMAT:
        raise RevisionInvalid(f"unsupported revision format {raw.get('format')!r}")
    if not isinstance(rev_id, str) or path.stem != rev_id or not _is_hex(rev_id, 32):
        raise RevisionInvalid("revision id does not match its file name")
    if not isinstance(parents, list) or not all(isinstance(p, str) and _valid_parent_id(p) for p in parents):
        raise RevisionInvalid("bad parents")
    if rev_id in parents:
        raise RevisionInvalid("revision cannot list itself as a parent")
    if not _is_hex(raw.get("content_digest"), 64):
        raise RevisionInvalid("bad content digest")
    count, size, created = raw.get("file_count"), raw.get("uncompressed_bytes"), raw.get("created_at")
    if not isinstance(count, int) or not isinstance(size, int) or not isinstance(created, (int, float)):
        raise RevisionInvalid("bad sizes")
    try:
        stored = path.stat().st_size
    except OSError:
        stored = 0
    return Revision(
        rev_id=rev_id, path=path, parents=tuple(parents), save_id=str(raw.get("save_id") or ""),
        content_digest=str(raw["content_digest"]), file_count=count, uncompressed_bytes=size,
        created_at=float(created), device_id=str(raw.get("device_id") or ""),
        device_label=str(raw.get("device_label") or ""), game_name=str(raw.get("game_name") or ""),
        app_version=str(raw.get("app_version") or ""), stored_bytes=stored,
        steam_appid=_appid_or_none(raw.get("steam_appid")),
    )


def _appid_or_none(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 < value <= 0xFFFFFFFF else None


def _valid_parent_id(rev_id: str) -> bool:
    return _is_hex(rev_id, 32)


class _ZipDirectoryTooLarge(zipfile.BadZipFile):
    """The central directory exceeds the preflight budget."""


@contextmanager
def _open_revision_zip(source: Path | BinaryIO) -> Iterator[zipfile.ZipFile]:
    # ZipFile loads the entire central directory on open. Check the same handle first.
    with (source.open("rb") if isinstance(source, Path) else nullcontext(source)) as stream:
        end = zipfile._EndRecData(stream)  # type: ignore[attr-defined]
        if end is None:
            raise zipfile.BadZipFile("Missing end of central directory")
        directory_bytes = end[zipfile._ECD_SIZE]  # type: ignore[attr-defined]
        entry_count = end[zipfile._ECD_ENTRIES_TOTAL]  # type: ignore[attr-defined]
        if directory_bytes > MAX_ZIP_DIRECTORY_BYTES or entry_count > _DEFAULT_MAX_ENTRIES + 1:
            raise _ZipDirectoryTooLarge("ZIP central directory too large")
        with zipfile.ZipFile(stream) as zf:
            yield zf


def read_revision(path: Path) -> Revision:
    """Read a revision's manifest (cheap: no CRC pass). Raises RevisionInvalid."""
    if path.is_symlink() or not path.is_file():
        raise RevisionInvalid("not a regular file")
    try:
        with _open_revision_zip(path) as zf:
            return _revision_from_manifest(_read_manifest(zf), path)
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError) as exc:
        raise RevisionInvalid(f"not a complete ZIP yet: {exc}") from exc


def _ignored_name(name: str) -> bool:
    low = name.lower()
    return (
        name.startswith(".")
        or low.endswith((".tmp", ".part", ".partial"))
        or ".sync-conflict-" in low
        or low.startswith("~syncthing~")
    )


def scan_game_folder(game_dir: Path) -> RepoState:
    """Revisions of one game (valid ones by id; files that are not usable yet are listed apart)."""
    state = RepoState()
    if game_dir.is_symlink():
        return state
    revs = game_dir / REVS_DIR
    if revs.is_symlink():
        return state
    try:
        entries = sorted(os.scandir(revs), key=lambda e: e.name)
    except OSError:
        return state
    for entry in entries:
        if entry.name.endswith(PRUNED_SUFFIX) and not entry.name.startswith("."):
            pruned = _read_pruned(Path(entry.path))
            if pruned is not None:
                state.revisions.setdefault(pruned.rev_id, pruned)
            continue
        if _ignored_name(entry.name) or not entry.name.endswith(".zip"):
            continue
        path = Path(entry.path)
        try:
            rev = read_revision(path)
        except RevisionInvalid as exc:
            logging.info("Sync revision %s not usable yet: %s", path.name, exc)
            state.waiting.append(path)
            continue
        state.revisions[rev.rev_id] = rev  # a full copy wins over its pruned marker
    return state


# --- cleaning up old revisions (only when the user asks) -------------------------------------

PRUNED_SUFFIX = ".pruned.json"
KEEP_ANCESTORS = 2


def _read_pruned(path: Path) -> Revision | None:
    try:
        if path.is_symlink() or path.stat().st_size > _MANIFEST_MAX:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        rev = _revision_from_manifest(raw, path.with_name(path.name[: -len(PRUNED_SUFFIX)] + ".zip"))
    except (OSError, ValueError, RevisionInvalid):
        return None
    return Revision(**{**rev.__dict__, "pruned": True, "stored_bytes": 0})


@dataclass(frozen=True)
class CleanupPlan:
    game_dir: Path
    remove: tuple[Revision, ...]
    kept: int
    freed_bytes: int
    used_bytes: int = 0  # every stored revision, measured in the same scan


def _has_cycle(revisions: dict[str, Revision]) -> bool:
    """Return True if the revision parent graph contains any directed cycle."""
    # 0 = unvisited, 1 = on current path, 2 = finished
    color: dict[str, int] = {}
    for start in revisions:
        if color.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        color[start] = 1
        while stack:
            rid, idx = stack[-1]
            rev = revisions.get(rid)
            parents = rev.parents if rev is not None else ()
            if idx < len(parents):
                stack[-1] = (rid, idx + 1)
                parent = parents[idx]
                if parent not in revisions:
                    continue
                state = color.get(parent, 0)
                if state == 1:
                    return True
                if state == 0:
                    color[parent] = 1
                    stack.append((parent, 0))
            else:
                color[rid] = 2
                stack.pop()
    return False


def _has_missing_ancestors(revisions: dict[str, Revision]) -> bool:
    """Return True if any known revision points to a parent absent from the folder."""
    return any(parent not in revisions for rev in revisions.values() for parent in rev.parents)


def _plan_cleanup_from_state(
    game_dir: Path, state: RepoState, keep_ancestors: int = KEEP_ANCESTORS,
) -> CleanupPlan:
    full = [r for r in state.revisions.values() if not r.pruned]
    used = sum(r.stored_bytes for r in state.revisions.values())
    heads = state.heads()
    has_pending_rev = any(_is_hex(p.stem, 32) for p in state.waiting)
    if (
        has_pending_rev
        or _has_cycle(state.revisions)
        or _has_missing_ancestors(state.revisions)
        or (state.revisions and not heads)
    ):
        return CleanupPlan(game_dir, (), len(full), 0, used)
    keep: set[str] = set()
    frontier = [h.rev_id for h in heads]
    keep.update(frontier)
    for _ in range(keep_ancestors):
        nxt: list[str] = []
        for rid in frontier:
            rev = state.revisions.get(rid)
            for parent in rev.parents if rev is not None else ():
                if parent not in keep:
                    keep.add(parent)
                    nxt.append(parent)
        frontier = nxt
    remove = tuple(
        r for r in state.revisions.values()
        if r.rev_id not in keep and not r.pruned and r.path.is_file()
    )
    return CleanupPlan(game_dir, remove, len(full) - len(remove), sum(r.stored_bytes for r in remove), used)


def plan_cleanup(game_dir: Path, keep_ancestors: int = KEEP_ANCESTORS) -> CleanupPlan:
    """Old revisions whose saves can go: never a head, never one of the last keep_ancestors
    versions before each head, never a file not verified as complete."""
    return _plan_cleanup_from_state(game_dir, scan_game_folder(game_dir), keep_ancestors=keep_ancestors)


def apply_cleanup(plan: CleanupPlan) -> int:
    """Replace each planned revision by its manifest only. Returns the bytes freed.

    The marker is written before the ZIP is deleted, so the history (which revision replaced
    which) survives; a device that synced one of these versions still recognises its base.
    """
    if plan.game_dir.is_symlink() or (plan.game_dir / REVS_DIR).is_symlink():
        return 0
    revs_resolved = (plan.game_dir / REVS_DIR).resolve()
    freed = 0
    with game_lock(plan.game_dir):
        state = scan_game_folder(plan.game_dir)
        current = _plan_cleanup_from_state(plan.game_dir, state)
        allowed = {r.rev_id for r in current.remove}
        if not allowed:
            return 0
        # Verify every full revision we intend to keep before deleting any older copy.
        for kept in state.revisions.values():
            if kept.pruned or kept.rev_id in allowed:
                continue
            if kept.path.is_symlink():
                logging.warning("Aborting sync cleanup for %s: kept revision %s is a symlink", plan.game_dir, kept.path)
                return 0
            try:
                if not kept.path.resolve().is_relative_to(revs_resolved):
                    logging.warning("Aborting sync cleanup for %s: kept revision escapes revs dir", plan.game_dir)
                    return 0
                verify_revision_zip(kept.path, kept.path)
            except (OSError, zipfile.BadZipFile, zlib.error, EOFError, RevisionInvalid) as exc:
                logging.warning(
                    "Aborting sync cleanup for %s: kept revision %s failed integrity check: %s",
                    plan.game_dir, kept.path.name, exc,
                )
                return 0
        for rev in plan.remove:
            if rev.rev_id not in allowed:
                continue  # it became current again (e.g. a branch arrived meanwhile)
            if rev.path.is_symlink():
                continue
            try:
                if not rev.path.resolve().is_relative_to(revs_resolved):
                    continue
                with _open_revision_zip(rev.path) as zf:
                    manifest = zf.read(REV_MANIFEST)
                marker = rev.path.with_name(rev.rev_id + PRUNED_SUFFIX)
                atomic_write_bytes(marker, manifest)
                if _read_pruned(marker) is None:
                    marker.unlink(missing_ok=True)
                    continue
                size = rev.path.stat().st_size
                rev.path.unlink()
                freed += size
            except (OSError, KeyError, zipfile.BadZipFile, zlib.error) as exc:
                logging.warning("Could not clean up sync revision %s: %s", rev.path, exc)
    return freed


# --- verifying a copy ------------------------------------------------------------------------


def save_entries_digest(zf: zipfile.ZipFile) -> tuple[str, int, int]:
    """(digest, file_count, bytes) of the save/ entries, computed like the save fingerprint."""
    h = hashlib.sha256()
    count = 0
    total = 0
    any_file = False
    for info in zf.infolist():
        if info.is_dir() or not info.filename.startswith("save/"):
            continue
        rel = info.filename[len("save/"):]
        any_file = True
        total += info.file_size
        if info.file_size == 0:
            continue  # the fingerprint skips empty files
        h.update(f"{rel}\0{info.file_size}\0".encode())
        with zf.open(info) as src:
            while chunk := src.read(65536):
                h.update(chunk)
        count += 1
    return (h.hexdigest() if any_file else ""), count, total


_ALLOWED_COMPRESSION = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})


def _check_zip_limits(
    zf: zipfile.ZipFile,
    *,
    max_entries: int = _DEFAULT_MAX_ENTRIES,
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
) -> None:
    """Enforce entry-count and uncompressed size budgets before testzip()/decompression."""
    entries = zf.infolist()
    # home2play only writes stored/deflated members. BZIP2 and LZMA can allocate before the
    # size checks below see a byte, so an archive using them is refused unopened.
    if any(info.compress_type not in _ALLOWED_COMPRESSION for info in entries):
        raise RevisionInvalid("archive uses an unsupported compression method")
    manifests = [info for info in entries if info.filename == REV_MANIFEST]
    if len(manifests) > 1:  # duplicates would escape the entry budget
        raise RevisionInvalid("archive has more than one revision manifest")
    if manifests and manifests[0].file_size > _MANIFEST_MAX:
        raise RevisionInvalid("revision manifest exceeds size limit")

    payload_entries = 0
    payload_bytes = 0
    for info in entries:
        if info.filename == REV_MANIFEST:
            continue
        payload_entries += 1
        if payload_entries > max_entries:
            raise _ZipLimitExceeded(f"archive exceeds maximum entry count ({max_entries})")
        size = max(0, info.file_size)
        if size > max_file_bytes:
            raise _ZipLimitExceeded(f"archive entry exceeds maximum file size ({max_file_bytes})")
        payload_bytes += size
        if payload_bytes > max_total_bytes:
            raise _ZipLimitExceeded(f"archive exceeds maximum uncompressed size ({max_total_bytes})")


def verify_revision_zip(
    source: Path | BinaryIO,
    expected_path: Path | None = None,
    *,
    max_entries: int = _DEFAULT_MAX_ENTRIES,
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
) -> Revision:
    """Validate structure, limits, manifest, CRC, duplicate names and content digest of a revision ZIP."""
    with _open_revision_zip(source) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in Path(name).parts:
                raise RevisionInvalid(f"unsafe archive entry {info.filename!r}")
        _check_zip_limits(
            zf,
            max_entries=max_entries,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )
        names = [i.filename for i in zf.infolist()]
        if len(names) != len(set(names)) or len({n.lower() for n in names}) != len(names):
            raise RevisionInvalid("repeated entry names")
        raw = _read_manifest(zf)
        path_for_check = expected_path
        if path_for_check is None:
            raw_id = raw.get("rev_id")
            if not isinstance(raw_id, str):
                raise RevisionInvalid("missing revision id")
            path_for_check = Path(f"{raw_id}.zip")
        copied = _revision_from_manifest(raw, path_for_check)
        bad = zf.testzip()
        if bad is not None:
            raise RevisionInvalid(f"damaged entry {bad}")
        digest, count, total = save_entries_digest(zf)
    if digest != copied.content_digest or count != copied.file_count or total != copied.uncompressed_bytes:
        raise RevisionInvalid("save files do not match the revision manifest")
    return copied


def verified_local_copy(
    rev: Revision,
    staging: Path,
    *,
    max_entries: int = _DEFAULT_MAX_ENTRIES,
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
) -> Path:
    """Copy a revision out of the shared folder and verify the copy; return it.

    Restoring from this private copy means the bytes that were checked are the bytes restored,
    even while a transport keeps writing in the shared folder.
    """
    staging.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"{rev.rev_id[:16]}-", suffix=".zip", dir=str(staging))
    os.close(fd)
    copy = Path(name)
    try:
        shutil.copyfile(rev.path, copy)
        copied = verify_revision_zip(
            copy,
            rev.path,
            max_entries=max_entries,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )
        if (copied.content_digest, copied.parents) != (rev.content_digest, rev.parents):
            raise RevisionInvalid("revision changed while it was copied")
        if (copied.file_count, copied.uncompressed_bytes) != (rev.file_count, rev.uncompressed_bytes):
            raise RevisionInvalid("save files do not match the revision manifest")
        return copy
    except (zipfile.BadZipFile, zlib.error, OSError, EOFError, RevisionInvalid) as exc:
        copy.unlink(missing_ok=True)
        if isinstance(exc, RevisionInvalid):
            raise
        raise RevisionInvalid(f"{rev.path.name}: {exc}") from exc


def local_staging_dir() -> Path:
    return cache_dir() / "sync-staging"


# --- writing a revision ----------------------------------------------------------------------


def new_rev_id() -> str:
    return uuid.uuid4().hex


def revision_manifest(
    rev_id: str, parents: Iterable[str], save_id: str, content_digest: str, file_count: int,
    uncompressed_bytes: int, game_name: str, steam_appid: int | None = None,
) -> bytes:
    from . import __version__

    return json.dumps({
        "format": FORMAT,
        "rev_id": rev_id,
        "parents": sorted(set(parents)),
        "save_id": save_id,
        "content_digest": content_digest,
        "file_count": file_count,
        "uncompressed_bytes": uncompressed_bytes,
        "created_at": time.time(),  # shown to people; never used to order revisions
        "device_id": device_id(),
        "device_label": device_label(),
        "game_name": game_name,
        "steam_appid": steam_appid,
        "app_version": __version__,
    }, indent=2, ensure_ascii=False).encode("utf-8")


def staging_file(game_dir: Path) -> Path:
    staging = game_dir / STAGING_DIR
    staging.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="rev-", suffix=".zip.tmp", dir=str(staging))
    os.close(fd)
    return Path(name)


def _fsync_path(path: Path, directory: bool = False) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | (os.O_DIRECTORY if directory else 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass  # best effort (some removable and network filesystems)
    finally:
        os.close(fd)


def publish_revision(
    game_dir: Path,
    tmp: Path,
    rev_id: str,
    *,
    max_entries: int = _DEFAULT_MAX_ENTRIES,
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
) -> Path:
    """Move a finished, checked staging file to revs/<rev_id>.zip without replacing anything."""
    _fsync_path(tmp)
    rev = read_revision_at(
        tmp,
        rev_id,
        max_entries=max_entries,
        max_file_bytes=max_file_bytes,
        max_total_bytes=max_total_bytes,
    )
    revs = game_dir / REVS_DIR
    new_dir = not revs.is_dir()
    revs.mkdir(parents=True, exist_ok=True)
    final = revs / f"{rev_id}.zip"
    try:
        os.link(tmp, final)  # fails if the name exists: never overwrites
        tmp.unlink(missing_ok=True)
    except FileExistsError:
        tmp.unlink(missing_ok=True)
        raise
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK, errno.ENOSYS):
            raise
        if final.exists() or final.is_symlink():  # filesystems without hard links (exFAT, some FUSE)
            tmp.unlink(missing_ok=True)
            raise FileExistsError(final) from exc
        os.replace(tmp, final)
    _fsync_path(revs, directory=True)
    if new_dir:  # the new revs/ entry itself
        _fsync_path(game_dir, directory=True)
    del rev
    return final


def read_revision_at(
    path: Path,
    rev_id: str,
    *,
    max_entries: int = _DEFAULT_MAX_ENTRIES,
    max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    max_total_bytes: int = _DEFAULT_MAX_TOTAL_BYTES,
) -> Revision:
    """Fully check a just-written staging file before it is published."""
    with _open_revision_zip(path) as zf:
        _check_zip_limits(
            zf,
            max_entries=max_entries,
            max_file_bytes=max_file_bytes,
            max_total_bytes=max_total_bytes,
        )
        if zf.testzip() is not None:
            raise RevisionInvalid("the new revision is damaged")
        raw = _read_manifest(zf)
        digest, count, total = save_entries_digest(zf)
    rev = _revision_from_manifest(raw, path.with_name(f"{rev_id}.zip"))
    if (digest, count, total) != (rev.content_digest, rev.file_count, rev.uncompressed_bytes):
        raise RevisionInvalid("the new revision does not match its manifest")
    return rev


def game_lock(game_dir: Path) -> AbstractContextManager[None]:
    """Local lock for one game's folder (other devices are never locked: they add branches)."""
    lock_dir = _state_dir() / "sync-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(str(_root_key(game_dir)).encode()).hexdigest()[:24]
    return file_lock(lock_dir / f"{key}.lock")
