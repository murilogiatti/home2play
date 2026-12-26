"""Save snapshot creation, indexing, retention policies and per-game snapshot locking."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import zipfile
import zlib
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import save_sync_repo as repo
from .app_paths import open_settings
from .fsutil import atomic_write_bytes, file_identity, file_lock, needs_zip64, open_regular_fd
from .i18n import tr
from .save_discovery import (
    ExtraDirs,
    _collect_prefix_save_entries,
    _game_slug_hashed,
    _parse_sync_zip_entry,
    _read_sync_meta,
    _slugify,
    _validate_open_zip,
)
from .steam_prefixes import (
    _RESTORE_MAX_ENTRIES,
    _RESTORE_MAX_FILE_BYTES,
    _RESTORE_MAX_TOTAL_BYTES,
)

_SNAPSHOT_INDEX = ".index.json"
_META_MAX_BYTES = 1024 * 1024
_PROTECTED_SNAPSHOT_RE = re.compile(
    r"-(?:pre-restore|pre-import|pre-sync-pull|ludusavi-import)(?:-\d+)?\.zip$"
)




GAME_POLICIES_KEY = "saves/game_policies"
SNAPSHOT_KEEP_MIN = 1
SNAPSHOT_KEEP_MAX = 10
_SNAPSHOT_MODES = ("default", "off", "keep")


def _rotate_snapshots(snap_dir: Path, max_keep: int, *, newest: Path | None = None) -> int:
    """Keep at most max_keep newest normal .zip snapshots in snap_dir (safety/imports preserved)."""
    if max_keep <= 0:
        return 0
    if snap_dir.is_symlink() or not snap_dir.is_dir():
        return 0
    rejected = _read_snapshot_index(snap_dir).get("rejected", [])
    zips: list[tuple[float, str, Path]] = []
    for path in snap_dir.glob("*.zip"):
        if isinstance(rejected, list) and path.name in rejected:
            continue
        if path.is_symlink() or not path.is_file() or _PROTECTED_SNAPSHOT_RE.search(path.name):
            continue
        try:
            zips.append((path.stat().st_mtime, path.name, path))
        except OSError:
            continue
    zips.sort(key=lambda item: (item[2] == newest, item[0], item[1]), reverse=True)
    removed = 0
    for _, _, old_zip in zips[max_keep:]:
        try:
            old_zip.unlink()
            removed += 1
        except OSError:
            pass
    return removed

@dataclass(frozen=True)
class GameSavePolicy:
    """Per-game snapshot and save-sync exceptions."""

    snapshot_mode: str = "default"  # "default" | "off" | "keep"
    snapshot_keep: int | None = None
    sync_excluded: bool = False

def parse_game_save_policy(raw: object) -> GameSavePolicy:
    """Parse per-game save settings tolerantly; invalid or missing values fall back to defaults."""
    if not isinstance(raw, dict):
        return GameSavePolicy()
    raw_mode = raw.get("snapshot_mode")
    mode = raw_mode if isinstance(raw_mode, str) and raw_mode in _SNAPSHOT_MODES else "default"
    raw_keep = raw.get("snapshot_keep")
    keep = (
        raw_keep
        if isinstance(raw_keep, int)
        and not isinstance(raw_keep, bool)
        and SNAPSHOT_KEEP_MIN <= raw_keep <= SNAPSHOT_KEEP_MAX
        else None
    )
    if mode == "keep" and keep is None:
        mode = "default"
    if mode != "keep":
        keep = None
    return GameSavePolicy(
        snapshot_mode=mode,
        snapshot_keep=keep,
        sync_excluded=raw.get("sync_excluded") is True,
    )

def serialize_game_save_policy(policy: GameSavePolicy) -> dict[str, Any]:
    """Return a minimal dict for storage (empty when all fields are default)."""
    clean = parse_game_save_policy({
        "snapshot_mode": policy.snapshot_mode,
        "snapshot_keep": policy.snapshot_keep,
        "sync_excluded": policy.sync_excluded,
    })
    out: dict[str, Any] = {}
    if clean.snapshot_mode == "off":
        out["snapshot_mode"] = "off"
    elif clean.snapshot_mode == "keep" and clean.snapshot_keep is not None:
        out["snapshot_mode"] = "keep"
        out["snapshot_keep"] = clean.snapshot_keep
    if clean.sync_excluded:
        out["sync_excluded"] = True
    return out

def _read_settings_policies(settings: object | None = None) -> dict[str, Any]:
    from PySide6.QtCore import QSettings

    s = settings if isinstance(settings, QSettings) else open_settings(QSettings)
    raw = s.value(GAME_POLICIES_KEY, "")
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            if isinstance(loaded, dict):
                return loaded
        except (ValueError, TypeError):
            return {}
    return {}

def get_game_save_policy(
    *,
    game_dir: Path | None = None,
    game_name: str = "",
    settings: object | None = None,
) -> GameSavePolicy:
    """Read per-game save policy from .deckinstall.json when present, else app settings."""
    if game_dir is not None:
        try:
            from .manifest import find_manifest, read_manifest_fields

            manifest_path = find_manifest(game_dir)
            if manifest_path is not None:
                fields = read_manifest_fields(manifest_path)
                if fields is not None:
                    meta = fields.get("meta")
                    raw = meta.get("saves") if isinstance(meta, dict) else None
                    return parse_game_save_policy(raw)
        except Exception:
            return GameSavePolicy()
    if not game_name.strip():
        return GameSavePolicy()
    policies = _read_settings_policies(settings)
    entry = policies.get(_game_slug_hashed(game_name))
    if entry is None:
        entry = policies.get(_slugify(game_name))
    return parse_game_save_policy(entry)

def set_game_save_policy(
    policy: GameSavePolicy,
    *,
    game_dir: Path | None = None,
    game_name: str = "",
    settings: object | None = None,
) -> None:
    """Persist per-game save policy in .deckinstall.json when present, else app settings."""
    payload = serialize_game_save_policy(policy)
    if game_dir is not None:
        from .manifest import find_manifest

        manifest_path = find_manifest(game_dir)
        if manifest_path is not None:
            from .standalone import _load_manifest, _write_manifest

            game = _load_manifest(manifest_path)
            if game is None:
                raise FileNotFoundError(f"Standalone manifest not found in {game_dir}")
            if game.meta.get("read_only_future"):
                raise ValueError(
                    f"Game {game.name} uses a newer manifest schema; update home2play before modifying it"
                )
            if payload:
                game.meta["saves"] = payload
            else:
                game.meta.pop("saves", None)
            _write_manifest(game)
            # Mirrored by name too: callers that only know the name (no game folder) must see it.
            game_name = game_name or game.name
    if not game_name.strip():
        return
    from PySide6.QtCore import QSettings

    s = settings if isinstance(settings, QSettings) else open_settings(QSettings)
    policies = _read_settings_policies(s)
    key = _game_slug_hashed(game_name)
    if payload:
        policies[key] = payload
    else:
        policies.pop(key, None)
    if policies:
        s.setValue(GAME_POLICIES_KEY, json.dumps(policies, separators=(",", ":"), sort_keys=True))
    else:
        s.remove(GAME_POLICIES_KEY)
    s.sync()

def _manifest_keep_overrides() -> dict[str, int]:
    from .save_sync import snapshot_dir_for
    """Per-game snapshot keep overrides from standalone manifests, keyed by game slug."""
    overrides: dict[str, int] = {}
    try:
        from .standalone import list_standalone_games

        for sg in list_standalone_games():
            pol = parse_game_save_policy(sg.meta.get("saves"))
            if pol.snapshot_mode == "keep" and pol.snapshot_keep is not None:
                folder = snapshot_dir_for(sg.name, prefix_dir=sg.prefix_dir, game_dir=sg.game_dir)
                overrides[folder.name] = pol.snapshot_keep
                overrides[_game_slug_hashed(sg.name)] = pol.snapshot_keep
                overrides[_slugify(sg.name)] = pol.snapshot_keep
    except Exception:
        pass
    return overrides

def _format_limit_bytes(num_bytes: int) -> str:
    """Format byte count using binary units (B, KiB, MiB, GiB) for save limit messages."""
    if num_bytes >= 1024 ** 3:
        return f"{num_bytes / (1024 ** 3):.2f} GiB"
    if num_bytes >= 1024 ** 2:
        mib = num_bytes / (1024 ** 2)
        return f"{mib:.1f}".removesuffix(".0") + " MiB"
    if num_bytes >= 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    return f"{num_bytes} B"

def _format_excess_size(size: int, limit: int) -> str:
    """Show the exact excess when rounding would hide why the backup was refused."""
    actual = _format_limit_bytes(size)
    maximum = _format_limit_bytes(limit)
    if size > limit and actual == maximum:
        return f"{maximum} + {size - limit} B"
    return actual

def check_save_limits(
    items: Iterable[tuple[str, int]],
    *,
    error_cls: type[Exception] = RuntimeError,
) -> None:
    """Validate entry count, per-file size, and total size before compressing or copying saves."""
    count = 0
    total = 0
    for name, size in items:
        count += 1
        if count > _RESTORE_MAX_ENTRIES:
            raise error_cls(tr("saves.too_many_entries", limit=_RESTORE_MAX_ENTRIES))
        if size > _RESTORE_MAX_FILE_BYTES:
            raise error_cls(
                tr(
                    "saves.file_too_large",
                    name=name,
                    size=_format_excess_size(size, _RESTORE_MAX_FILE_BYTES),
                    limit=_format_limit_bytes(_RESTORE_MAX_FILE_BYTES),
                )
            )
        total += size
    if total > _RESTORE_MAX_TOTAL_BYTES:
        raise error_cls(
            tr(
                "saves.total_too_large",
                size=_format_excess_size(total, _RESTORE_MAX_TOTAL_BYTES),
                limit=_format_limit_bytes(_RESTORE_MAX_TOTAL_BYTES),
            )
        )


def _check_save_entries_limits(entries: list[tuple[str, Path, Path]]) -> None:
    """Stat unique save entries and fail immediately if count, file size, or total size exceeds limits."""
    items: list[tuple[str, int]] = []
    seen: set[str] = set()
    for section, src_file, rel_path in entries:
        key = f"{section}/{rel_path.as_posix()}"
        if key in seen:
            continue
        seen.add(key)
        try:
            st = src_file.lstat()
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            continue
        items.append((src_file.name, st.st_size))
    check_save_limits(items)

def _snapshot_matches(path: Path, expected: str, count: int) -> bool:
    """Re-read every archived byte, including CRCs, under the restore limits. Never trust the index alone."""
    digest = hashlib.sha256()
    try:
        with os.fdopen(open_regular_fd(path), "rb") as stream:
            before = file_identity(os.fstat(stream.fileno()))
            with repo._open_revision_zip(stream) as zf:
                entries = _validate_open_zip(zf)
                if len(entries) != count:
                    return False
                for info in entries:
                    parsed = _parse_sync_zip_entry(info.filename)
                    _, sep, name = info.filename.partition("/")
                    if (not sep or parsed is None or "/".join((parsed[0], *parsed[1])) != name
                            or stat.S_ISLNK(info.external_attr >> 16) or info.is_dir()):
                        return False
                    digest.update(f"{name}\0{info.file_size}\0".encode())
                    with zf.open(info) as src:
                        while chunk := src.read(65536):
                            digest.update(chunk)
            return digest.hexdigest() == expected and before == file_identity(path.lstat())
    except (OSError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error):
        return False

def _write_saves_zip_atomic(
    prefix_dir: Path,
    target_zip: Path | None,
    key_prefix: str,
    game_name: str = "",
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
) -> tuple[int, str]:
    """Write and fingerprint the same save bytes in one pass.

    With target_zip None nothing is written: only (count, digest) are computed, the same way.
    """
    entries = _collect_prefix_save_entries(
        prefix_dir, game_name, game_dir, steam_appid, extra_dirs, strict=True,
    )
    _check_save_entries_limits(entries)
    written = 0
    total_bytes = 0
    digest = hashlib.sha256()
    if target_zip is not None:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{target_zip.stem}-", suffix=".zip.tmp", dir=target_zip.parent)
        os.close(fd)
        tmp_zip: Path | None = Path(tmp_name)
    else:
        tmp_zip = None
    try:
        with (zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) if tmp_zip is not None
              else nullcontext(None)) as zf:
            seen: set[str] = set()
            for section, src_file, rel_path in entries:
                name = f"{section}/{rel_path.as_posix()}"
                if name in seen:
                    continue
                with os.fdopen(open_regular_fd(src_file), "rb") as source:
                    before = os.fstat(source.fileno())
                    size = before.st_size
                    if written >= _RESTORE_MAX_ENTRIES:
                        raise RuntimeError(tr("saves.too_many_entries", limit=_RESTORE_MAX_ENTRIES))
                    if size > _RESTORE_MAX_FILE_BYTES:
                        raise RuntimeError(
                            tr(
                                "saves.file_too_large",
                                name=src_file.name,
                                size=_format_excess_size(size, _RESTORE_MAX_FILE_BYTES),
                                limit=_format_limit_bytes(_RESTORE_MAX_FILE_BYTES),
                            )
                        )
                    if total_bytes + size > _RESTORE_MAX_TOTAL_BYTES:
                        raise RuntimeError(
                            tr(
                                "saves.total_too_large",
                                size=_format_excess_size(total_bytes + size, _RESTORE_MAX_TOTAL_BYTES),
                                limit=_format_limit_bytes(_RESTORE_MAX_TOTAL_BYTES),
                            )
                        )
                    digest.update(f"{name}\0{size}\0".encode())
                    copied = 0
                    with (zf.open(f"{key_prefix}/{name}", "w", force_zip64=needs_zip64(size))
                          if zf is not None else nullcontext(None)) as dest:
                        while chunk := source.read(65536):
                            copied += len(chunk)
                            if copied > size:
                                raise RuntimeError(f"Save changed during snapshot: {src_file}")
                            if dest is not None:
                                dest.write(chunk)
                            digest.update(chunk)
                    if copied != size or file_identity(os.fstat(source.fileno())) != file_identity(before):
                        raise RuntimeError(f"Save changed during snapshot: {src_file}")
                    total_bytes += size
                    written += 1
                    seen.add(name)
        if written and tmp_zip is not None and target_zip is not None:
            if not _snapshot_matches(tmp_zip, digest.hexdigest(), written):
                raise OSError(f"Could not verify save snapshot: {target_zip.name}")
            os.replace(tmp_zip, target_zip)
        return written, digest.hexdigest() if written else ""
    finally:
        if tmp_zip is not None:
            tmp_zip.unlink(missing_ok=True)

@contextmanager
def _snapshot_dir_lock(snap_dir: Path) -> Iterator[None]:
    """Serialize snapshot creation, rotation, and .index.json updates per snapshot folder
    (re-entrant in a thread, exclusive across threads and processes)."""
    with file_lock(snap_dir.parent / f".{snap_dir.name}.lock"):
        yield

def _reserve_snapshot_zip(snap_dir: Path, stem_prefix: str) -> Path:
    """Atomically reserve a unique .zip filename in snap_dir via O_CREAT | O_EXCL."""
    snap_dir.mkdir(parents=True, exist_ok=True)
    counter = 0
    while True:
        suffix = "" if counter == 0 else f"-{counter}"
        cand = snap_dir / f"{stem_prefix}{suffix}.zip"
        try:
            fd = os.open(str(cand), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            counter += 1
            continue
        os.close(fd)
        return cand

def _read_snapshot_index(snap_dir: Path) -> dict[str, object]:
    raw = _read_sync_meta(snap_dir / _SNAPSHOT_INDEX)
    return raw if raw is not None else {}

def _write_snapshot_index(snap_dir: Path, index: dict[str, object]) -> None:
    try:
        atomic_write_bytes(snap_dir / _SNAPSHOT_INDEX, json.dumps(index, sort_keys=True).encode("utf-8"))
    except OSError as exc:
        logging.getLogger(__name__).warning("Could not write snapshot index in %s: %s", snap_dir, exc)

def remember_snapshot_name(snap_dir: Path, game_name: str) -> None:
    """Keep the game's real name next to its snapshots (shown once the game is uninstalled)."""
    if not game_name or not snap_dir.is_dir():
        return
    with _snapshot_dir_lock(snap_dir):
        index = _read_snapshot_index(snap_dir)
        if index.get("name") != game_name:
            index["name"] = game_name
            _write_snapshot_index(snap_dir, index)

def import_fingerprints(snap_dir: Path) -> dict[str, str]:
    """{zip name: content fingerprint} recorded for the Ludusavi imports still on disk."""
    raw = _read_snapshot_index(snap_dir).get("import_fingerprints")
    if not isinstance(raw, dict):
        return {}
    return {k: v for k, v in raw.items() if isinstance(v, str) and (snap_dir / k).is_file()}

def remember_import_fingerprint(snap_dir: Path, zip_name: str, fingerprint: str) -> None:
    """Record the content fingerprint of one Ludusavi import zip (to skip importing it again)."""
    with _snapshot_dir_lock(snap_dir):
        index = _read_snapshot_index(snap_dir)
        known = import_fingerprints(snap_dir)
        known[zip_name] = fingerprint
        index["import_fingerprints"] = known
        _write_snapshot_index(snap_dir, index)

def remember_steamcloud_appid(snap_dir: Path, zip_name: str, appid: str) -> None:
    """Record which Steam app the "steamcloud" files of one snapshot zip belong to."""
    with _snapshot_dir_lock(snap_dir):
        index = _read_snapshot_index(snap_dir)
        raw = index.get("steamcloud_appids")
        known = {k: v for k, v in raw.items() if (snap_dir / k).is_file()} if isinstance(raw, dict) else {}
        known[zip_name] = appid
        index["steamcloud_appids"] = known
        _write_snapshot_index(snap_dir, index)

def snapshot_steamcloud_appid(snapshot_zip: Path) -> str | None:
    """The Steam app id recorded for a snapshot's "steamcloud" files, or None when unknown."""
    raw = _read_snapshot_index(snapshot_zip.parent).get("steamcloud_appids")
    value = raw.get(snapshot_zip.name) if isinstance(raw, dict) else None
    return value if isinstance(value, str) and value.isdigit() else None

def archive_has_steamcloud(archive_path: Path) -> bool:
    """True when a snapshot zip holds Steam cloud ("steamcloud") files."""
    with os.fdopen(open_regular_fd(archive_path), "rb") as source, repo._open_revision_zip(source) as zf:
        for info in zf.infolist():
            parsed = None if info.is_dir() else _parse_sync_zip_entry(info.filename)
            if parsed is not None and parsed[0] == "steamcloud":
                return True
    return False

class SteamCloudAppMismatch(RuntimeError):
    """A snapshot's Steam cloud files belong to another (or an unknown) Steam app."""

    def __init__(self, snap_appid: str | None, target_appid: int | None) -> None:
        super().__init__(f"Steam cloud saves of app {snap_appid or '?'} cannot go into app {target_appid or '?'}")
        self.snap_appid = snap_appid
        self.target_appid = target_appid

def snapshot_display_name(slug: str, dest_root: Path | None = None) -> str:
    """The name saved with a game's snapshots, or the folder name."""
    if dest_root is None:
        from .save_sync import snapshots_dir

        dest_root = snapshots_dir()
    name = _read_snapshot_index(dest_root / slug).get("name")
    return name if isinstance(name, str) and name.strip() else slug

def newest_save_mtime(
    prefix_dir: Path,
    game_name: str,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
) -> float:
    """Modification time of the newest save file the game has now (0 when it has none)."""
    newest = 0.0
    for _section, src, _rel in _collect_prefix_save_entries(
        prefix_dir, game_name, game_dir, steam_appid, extra_dirs
    ):
        try:
            newest = max(newest, src.stat().st_mtime)
        except OSError:
            continue
    return newest

@dataclass(frozen=True)
class SaveArchiveEntry:
    """Discovered backup or snapshot ZIP archive."""

    path: Path
    kind: str  # "backup" | "save_snapshot" | "state_snapshot"
    label: str
    game_slug: str
    mtime: float
    size_bytes: int
