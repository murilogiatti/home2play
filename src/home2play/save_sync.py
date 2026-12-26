"""Pre-operation save snapshots and folder-based save synchronization."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from . import save_sync_decision as _decision
from . import save_sync_repo as repo
from .app_paths import saves_dir as default_saves_dir
from .fsutil import atomic_write_bytes, file_identity, is_within, needs_zip64, open_regular_fd
from .i18n import tr
from .save_discovery import (
    _DEVICE_CONFIG_FILENAMES as _DEVICE_CONFIG_FILENAMES,
)
from .save_discovery import (
    _EXTRA_SKIP_DIRS as _EXTRA_SKIP_DIRS,
)
from .save_discovery import (
    _EXTRA_SKIP_SUFFIXES as _EXTRA_SKIP_SUFFIXES,
)
from .save_discovery import (
    _PREFIX_SYSTEM_PREFIXES as _PREFIX_SYSTEM_PREFIXES,
)
from .save_discovery import (
    _SYSTEM_WINE_USERS as _SYSTEM_WINE_USERS,
)
from .save_discovery import (
    EXTRA_SECTIONS as EXTRA_SECTIONS,
)
from .save_discovery import (
    SKIP_DEVICE_CONFIGS_KEY as SKIP_DEVICE_CONFIGS_KEY,
)
from .save_discovery import (
    ExtraDirs as ExtraDirs,
)
from .save_discovery import (
    _ci_path as _ci_path,
)
from .save_discovery import (
    _collect_prefix_save_entries as _collect_prefix_save_entries,
)
from .save_discovery import (
    _collect_prefix_state_entries as _collect_prefix_state_entries,
)
from .save_discovery import (
    _detect_prefix_user as _detect_prefix_user,
)
from .save_discovery import (
    _extra_save_entries as _extra_save_entries,
)
from .save_discovery import (
    _find_child_ci as _find_child_ci,
)
from .save_discovery import (
    _game_slug_hashed as _game_slug_hashed,
)
from .save_discovery import (
    _home_root as _home_root,
)
from .save_discovery import (
    _parse_sync_zip_entry as _parse_sync_zip_entry,
)
from .save_discovery import (
    _read_sync_meta as _read_sync_meta,
)
from .save_discovery import (
    _require_safe_drive_c as _require_safe_drive_c,
)
from .save_discovery import (
    _require_safe_prefix_root as _require_safe_prefix_root,
)
from .save_discovery import (
    _require_safe_wine_root as _require_safe_wine_root,
)
from .save_discovery import (
    _resolve_drive_c_target as _resolve_drive_c_target,
)
from .save_discovery import (
    _resolve_game_slug_dir as _resolve_game_slug_dir,
)
from .save_discovery import (
    _resolve_wine_root as _resolve_wine_root,
)
from .save_discovery import (
    _slugify as _slugify,
)
from .save_discovery import (
    _unwrap_prefix_root as _unwrap_prefix_root,
)
from .save_discovery import (
    _validate_open_zip as _validate_open_zip,
)
from .save_discovery import (
    get_skip_device_configs as get_skip_device_configs,
)
from .save_discovery import (
    is_device_config_path as is_device_config_path,
)
from .save_discovery import (
    set_skip_device_configs as set_skip_device_configs,
)
from .save_restore import (
    _PREFIX_STATE_MAX_BYTES as _PREFIX_STATE_MAX_BYTES,
)
from .save_restore import (
    _commit_staged_files as _commit_staged_files,
)
from .save_restore import (
    _fsync_dir as _fsync_dir,
)
from .save_restore import (
    _recover_save_restore_journal as _recover_save_restore_journal,
)
from .save_restore import (
    _restore_lock_path as _restore_lock_path,
)
from .save_restore import (
    _wrap_restore_error as _wrap_restore_error,
)
from .save_restore import (
    reconcile_save_restore as reconcile_save_restore,
)
from .save_restore import (
    restore_prefix_state_snapshot as restore_prefix_state_snapshot,
)
from .save_snapshot import (
    _META_MAX_BYTES as _META_MAX_BYTES,
)
from .save_snapshot import (
    _PROTECTED_SNAPSHOT_RE as _PROTECTED_SNAPSHOT_RE,
)
from .save_snapshot import (
    _SNAPSHOT_INDEX as _SNAPSHOT_INDEX,
)
from .save_snapshot import (
    _SNAPSHOT_MODES as _SNAPSHOT_MODES,
)
from .save_snapshot import (
    GAME_POLICIES_KEY as GAME_POLICIES_KEY,
)
from .save_snapshot import (
    SNAPSHOT_KEEP_MAX as SNAPSHOT_KEEP_MAX,
)
from .save_snapshot import (
    SNAPSHOT_KEEP_MIN as SNAPSHOT_KEEP_MIN,
)
from .save_snapshot import (
    GameSavePolicy as GameSavePolicy,
)
from .save_snapshot import (
    SaveArchiveEntry as SaveArchiveEntry,
)
from .save_snapshot import (
    SteamCloudAppMismatch as SteamCloudAppMismatch,
)
from .save_snapshot import (
    _check_save_entries_limits as _check_save_entries_limits,
)
from .save_snapshot import (
    _format_excess_size as _format_excess_size,
)
from .save_snapshot import (
    _format_limit_bytes as _format_limit_bytes,
)
from .save_snapshot import (
    _manifest_keep_overrides as _manifest_keep_overrides,
)
from .save_snapshot import (
    _read_settings_policies as _read_settings_policies,
)
from .save_snapshot import (
    _read_snapshot_index as _read_snapshot_index,
)
from .save_snapshot import (
    _reserve_snapshot_zip as _reserve_snapshot_zip,
)
from .save_snapshot import (
    _rotate_snapshots as _rotate_snapshots,
)
from .save_snapshot import (
    _snapshot_dir_lock as _snapshot_dir_lock,
)
from .save_snapshot import (
    _snapshot_matches as _snapshot_matches,
)
from .save_snapshot import (
    _write_saves_zip_atomic as _write_saves_zip_atomic,
)
from .save_snapshot import (
    _write_snapshot_index as _write_snapshot_index,
)
from .save_snapshot import (
    archive_has_steamcloud as archive_has_steamcloud,
)
from .save_snapshot import (
    check_save_limits as check_save_limits,
)
from .save_snapshot import (
    get_game_save_policy as get_game_save_policy,
)
from .save_snapshot import (
    import_fingerprints as import_fingerprints,
)
from .save_snapshot import (
    newest_save_mtime as newest_save_mtime,
)
from .save_snapshot import (
    parse_game_save_policy as parse_game_save_policy,
)
from .save_snapshot import (
    remember_import_fingerprint as remember_import_fingerprint,
)
from .save_snapshot import (
    remember_snapshot_name as remember_snapshot_name,
)
from .save_snapshot import (
    remember_steamcloud_appid as remember_steamcloud_appid,
)
from .save_snapshot import (
    serialize_game_save_policy as serialize_game_save_policy,
)
from .save_snapshot import (
    set_game_save_policy as set_game_save_policy,
)
from .save_snapshot import (
    snapshot_display_name as snapshot_display_name,
)
from .save_snapshot import (
    snapshot_steamcloud_appid as snapshot_steamcloud_appid,
)
from .steam_prefixes import (
    _RESTORE_MAX_ENTRIES,
    _RESTORE_MAX_FILE_BYTES,
    _RESTORE_MAX_TOTAL_BYTES,
    SNAPSHOT_KEEP_DEFAULT,
    _safe_parents_within,
    _zip_member_matches_file,
    restore_entry_blocked,
)


def snapshots_dir() -> Path:
    return default_saves_dir() / "snapshots"


def sync_dir() -> Path:
    return default_saves_dir() / "sync"


# SNAPSHOT_KEEP_DEFAULT (steam_prefixes): snapshots kept per game unless the Backup/Sync screen changes it.
# Per-game sidecar in snapshots/<slug>/: {"digest": last content hash, "zip": its file, "played": run.log mtime}.
# Run-log line game_runner writes when a game ends.
_RUN_EXIT_MARKERS = (b"== home2play: exit code",)



class SyncRemoteChangedError(repo.SyncRemoteChanged):
    """The current remote head IDs differ from the ones the caller reviewed."""


@dataclass(frozen=True)
class SaveFingerprint:
    """Deterministic fingerprint of all save files inside a Wine/Proton prefix."""

    latest_mtime: float
    file_count: int
    digest: str


@dataclass(frozen=True)
class SyncGameTarget:
    """Game metadata passed to folder save synchronization."""

    game_name: str
    prefix_dir: Path
    game_dir: Path | None = None
    steam_appid: int | None = None
    extra_dirs: ExtraDirs = ()
    source: str = "deckinstall"


SYNC_REASON_CODES: tuple[str, ...] = (
    "match",
    "local_only",
    "remote_only",
    "local_changed",
    "remote_changed",
    "both_changed",
    "no_base",
    "none",
    "arriving",
    "diverged",
    "multi_heads",
    "identity_save_id",
    "identity_appid",
    "sync_root_unavailable",
    "excluded",
)


@dataclass(frozen=True)
class SyncPlanItem:
    """Planned synchronization action for a single game prefix."""

    game_name: str
    slug: str
    prefix_dir: Path
    action: str  # "PUSH", "PULL", "IN_SYNC", "CONFLICT", "NO_SAVES", "UNAVAILABLE", "EXCLUDED"
    reason: str
    game_dir: Path | None = None
    steam_appid: int | None = None
    extra_dirs: ExtraDirs = ()
    source: str = "deckinstall"
    heads: tuple[repo.Revision, ...] = ()  # the shared versions (several when they conflict)
    waiting: int = 0  # revision files still arriving or damaged (never used)
    reason_code: str = ""
    reason_params: tuple[tuple[str, str], ...] = ()
    local_digest: str = ""  # this device's saves now ("" when not compared)
    newer_elsewhere: repo.Revision | None = None  # a newer version in another sync folder (LAN copies)


@dataclass(frozen=True)
class PrefixStateSnapshot:
    """Snapshot of Wine prefix registry files and system DLLs."""

    snapshot_zip: Path
    prefix_dir: Path
    reason: str
    reg_count: int
    dll_count: int


@dataclass(frozen=True)
class SyncDryRunFile:
    """Single file entry in a save-sync dry-run preview."""

    rel_path: str
    size_bytes: int
    operation: str


@dataclass(frozen=True)
class SyncDryRunPreview:
    """Dry-run summary of a planned save-sync operation."""

    game_name: str
    slug: str
    action: str
    reason: str
    files: list[SyncDryRunFile]
    total_bytes: int
    registry_entries: int = 0



























































def prune_all_snapshots(
    max_keep: int,
    *,
    saves_dir: Path | None = None,
) -> int:
    """Enforce max_keep newest normal snapshots per game (respecting per-game keep overrides)."""
    root = (saves_dir or default_saves_dir()) / "snapshots"
    if max_keep <= 0 or root.is_symlink() or not root.is_dir():
        return 0
    manifest_keeps = _manifest_keep_overrides()
    removed = 0
    for folder in sorted(root.iterdir()):
        if folder.is_symlink() or not folder.is_dir() or folder.name.startswith("."):
            continue
        index = _read_snapshot_index(folder)
        game_name = str(index.get("name") or "").strip()
        keep = manifest_keeps.get(folder.name)
        if keep is None and game_name and "~" not in folder.name:
            keep = manifest_keeps.get(_game_slug_hashed(game_name))
        if keep is None:
            pol = get_game_save_policy(game_name=game_name or folder.name)
            if pol.snapshot_mode == "keep" and pol.snapshot_keep is not None:
                keep = pol.snapshot_keep
        with _snapshot_dir_lock(folder):
            removed += _rotate_snapshots(folder, keep if keep is not None else max_keep)
    return removed


















def snapshot_dir_for(
    game_name: str, dest_root: Path | None = None, *, prefix_dir: Path | None = None,
    game_dir: Path | None = None,
) -> Path:
    """The folder holding a game's save snapshots."""
    root = dest_root or snapshots_dir()
    if prefix_dir is not None:
        # A title (even with the same Steam AppID) can have independent installations.
        if game_dir is not None:
            from .manifest import find_manifest, read_manifest_fields

            manifest = find_manifest(game_dir)
            fields = read_manifest_fields(manifest) if manifest is not None else None
            if fields and fields.get("uid") and fields.get("prefix_dir") == prefix_dir:
                # A managed move preserves the installation ID even when its prefix changes disks.
                uid = hashlib.sha256(fields["uid"].encode()).hexdigest()[:32]
                return root / f"managed~{uid}"
        identity = os.fsencode(_resolve_wine_root(prefix_dir).resolve())
        return root / f"{_game_slug_hashed(game_name)}~{hashlib.sha256(identity).hexdigest()[:20]}"
    _, path = _resolve_game_slug_dir(root, game_name, meta_file=_SNAPSHOT_INDEX, name_key="name")
    return path
























def snapshot_prefix_saves(
    prefix_dir: Path,
    game_name: str,
    reason: str,
    key_prefix: str = "snap",
    dest_root: Path | None = None,
    max_keep: int = SNAPSHOT_KEEP_DEFAULT,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    dedup: bool = False,
    extra_dirs: ExtraDirs | None = None,
    session_valid: Callable[[], bool] | None = None,
) -> Path | None:
    """Create a rotated ZIP snapshot of prefix saves (max_keep <= 0: no rotation).

    With dedup, a matching content hash reuses the newest snapshot.
    """
    snap_dir = snapshot_dir_for(game_name, dest_root, prefix_dir=prefix_dir, game_dir=game_dir)
    if snap_dir.is_symlink():
        raise OSError(f"Unsafe snapshot folder: {snap_dir}")
    with _snapshot_dir_lock(snap_dir):
        if not prefix_dir.is_dir() and not extra_dirs and not (game_dir and game_dir.is_dir()):
            return None
        safe_reason = _slugify(reason, fallback="op")
        protected_req = max_keep <= 0 or bool(_PROTECTED_SNAPSHOT_RE.search(f"-{safe_reason}.zip"))
        index = _read_snapshot_index(snap_dir)
        if dedup:
            last_zip = snap_dir / Path(str(index.get("zip") or "")).name
            can_reuse = not protected_req or bool(_PROTECTED_SNAPSHOT_RE.search(last_zip.name))
            if (
                can_reuse
                and last_zip.suffix == ".zip"
                and last_zip.is_file()
                and not last_zip.is_symlink()
                and index.get("digest")
            ):
                count, pre_digest = _write_saves_zip_atomic(
                    prefix_dir, None, key_prefix, game_name=game_name,
                    game_dir=game_dir, steam_appid=steam_appid, extra_dirs=extra_dirs,
                )
                if count and pre_digest == index.get("digest"):
                    if _snapshot_matches(last_zip, pre_digest, count):
                        if index.get("name") != game_name:
                            index["name"] = game_name
                            _write_snapshot_index(snap_dir, index)
                        return last_zip
                    # Keep suspect files for manual recovery, outside normal retention and restore choices.
                    rejected = index.get("rejected")
                    index["rejected"] = [*(rejected if isinstance(rejected, list) else []), last_zip.name]
                    logging.warning("Previous save snapshot failed verification: %s", last_zip)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        target_zip = _reserve_snapshot_zip(snap_dir, f"{stamp}-{safe_reason}")
        try:
            written, digest = _write_saves_zip_atomic(
                prefix_dir, target_zip, key_prefix, game_name=game_name,
                game_dir=game_dir, steam_appid=steam_appid, extra_dirs=extra_dirs,
            )
            if written == 0 or (dedup and not digest) or (session_valid is not None and not session_valid()):
                target_zip.unlink(missing_ok=True)
                return None
        except BaseException:
            target_zip.unlink(missing_ok=True)
            raise
        if steam_appid is not None and any(name == "steamcloud" for name, _ in extra_dirs or ()):
            cloud = index.get("steamcloud_appids")
            known = cloud if isinstance(cloud, dict) else {}
            index["steamcloud_appids"] = {
                **{k: v for k, v in known.items() if Path(k).name == k and (snap_dir / k).is_file()},
                target_zip.name: str(steam_appid),
            }
        if dedup:
            index.update(digest=digest, zip=target_zip.name)
        index["name"] = game_name
        atomic_write_bytes(snap_dir / _SNAPSHOT_INDEX, json.dumps(index, sort_keys=True).encode("utf-8"))
        _rotate_snapshots(snap_dir, max_keep, newest=target_zip)
        return target_zip


def auto_snapshot(
    prefix_dir: Path,
    game_name: str,
    reason: str,
    key_prefix: str = "snap",
    *,
    keep: int = SNAPSHOT_KEEP_DEFAULT,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    dest_root: Path | None = None,
    extra_dirs: ExtraDirs | None = None,
    manual: bool = False,
    session_valid: Callable[[], bool] | None = None,
) -> Path | None:
    """The one entry point for app snapshots: deduplicated by content, newest `keep` kept per game.

    manual=True (asked by the user, or a safety snapshot before removing/moving) ignores the game's "off".
    """
    policy = get_game_save_policy(game_dir=game_dir, game_name=game_name)
    if not manual and keep != 0 and policy.snapshot_mode == "off":
        return None
    effective_keep = (
        policy.snapshot_keep
        if keep != 0 and policy.snapshot_mode == "keep" and policy.snapshot_keep is not None
        else keep
    )
    return snapshot_prefix_saves(
        prefix_dir,
        game_name,
        reason,
        key_prefix=key_prefix,
        dest_root=dest_root,
        max_keep=effective_keep,
        game_dir=game_dir,
        steam_appid=steam_appid,
        dedup=True,
        session_valid=session_valid,
        extra_dirs=extra_dirs,
    )


def _run_finished(run_log: Path) -> bool:
    """True when launch.sh wrote its exit line (the game is not running anymore)."""
    try:
        with run_log.open("rb") as fh:
            size = fh.seek(0, os.SEEK_END)
            fh.seek(max(0, size - 4096))
            tail = fh.read()
            lines = tail.rstrip().splitlines()
            return bool(lines) and any(lines[-1].startswith(marker + b" 0 at ") for marker in _RUN_EXIT_MARKERS)
    except OSError:
        return False


def snapshot_after_play(
    prefix_dir: Path,
    game_name: str,
    run_log: Path,
    *,
    keep: int = SNAPSHOT_KEEP_DEFAULT,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    dest_root: Path | None = None,
) -> Path | None:
    """Snapshot once per finished session recorded in run.log; None when there is nothing new."""
    if get_game_save_policy(game_dir=game_dir, game_name=game_name).snapshot_mode == "off":
        return None
    if run_log.is_symlink() or not run_log.is_file():
        return None
    try:
        session = run_log.lstat()
        played = session.st_mtime
    except OSError:
        return None
    snap_dir = snapshot_dir_for(game_name, dest_root, prefix_dir=prefix_dir, game_dir=game_dir)
    if snap_dir.is_symlink():
        raise OSError(f"Unsafe snapshot folder: {snap_dir}")
    with _snapshot_dir_lock(snap_dir):
        seen = _read_snapshot_index(snap_dir).get("played")
        if isinstance(seen, (int, float)) and played <= float(seen):
            return None
        def still_finished() -> bool:
            try:
                return file_identity(session) == file_identity(run_log.lstat())
            except OSError:
                return False  # A new launch can rotate the log before opening the next one.

        if not _run_finished(run_log) or not still_finished():
            return None
        snap = auto_snapshot(
            prefix_dir, game_name, "after-play", keep=keep,
            game_dir=game_dir, steam_appid=steam_appid, dest_root=dest_root,
            session_valid=still_finished,
        )
        if not still_finished():
            return None
        snap_dir.mkdir(parents=True, exist_ok=True)
        index = _read_snapshot_index(snap_dir)
        index["played"] = played
        _write_snapshot_index(snap_dir, index)
        return snap




def restore_snapshot_safely(
    snapshot_zip: Path,
    prefix_dir: Path,
    game_name: str,
    *,
    state: bool = False,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    dest_root: Path | None = None,
    extra_dirs: ExtraDirs | None = None,
) -> tuple[int, Path | None]:
    """Snapshot the current saves (never rotated away), then restore snapshot_zip.

    Returns (items restored, safety snapshot). A failed safety snapshot aborts the restore.
    Steam cloud files go only into the cloud folder of the Steam app recorded for the snapshot
    (SteamCloudAppMismatch otherwise).
    """
    if snapshot_zip.is_symlink() or not snapshot_zip.is_file():
        raise FileNotFoundError(f"Snapshot not found: {snapshot_zip}")
    if not state:
        has_cloud = archive_has_steamcloud(snapshot_zip)
        if has_cloud and any(name == "steamcloud" for name, _ in extra_dirs or ()):
            want = snapshot_steamcloud_appid(snapshot_zip)
            if want is None or want != str(steam_appid):
                raise SteamCloudAppMismatch(want, steam_appid)
    if state:
        state_snap = snapshot_prefix_state(
            prefix_dir, game_name, "pre-restore", dest_root=dest_root,
        )
        safety = state_snap.snapshot_zip if state_snap is not None else None
        try:
            files, regs = restore_prefix_state_snapshot(snapshot_zip, prefix_dir)
        except Exception as exc:
            raise _wrap_restore_error(exc, safety) from exc
        return files + regs, safety
    safety = auto_snapshot(
        prefix_dir, game_name, "pre-restore", keep=0,
        game_dir=game_dir, steam_appid=steam_appid, dest_root=dest_root, extra_dirs=extra_dirs,
    )
    try:
        count = _restore_saves_archive(
            snapshot_zip,
            prefix_dir,
            game_dir,
            extra_dirs=extra_dirs,
            game_name=game_name,
            steam_appid=steam_appid,
            enforce_game_roots=False,
        )
    except Exception as exc:
        raise _wrap_restore_error(exc, safety) from exc
    return count, safety


def snapshot_prefix_state(
    prefix_dir: Path,
    game_name: str,
    reason: str = "state",
    dest_root: Path | None = None,
    max_keep: int = 5,
    max_total_bytes: int = _PREFIX_STATE_MAX_BYTES,
    include_system_dlls: bool = True,
) -> PrefixStateSnapshot | None:
    """Create a rotated ZIP snapshot of prefix .reg files and system DLLs."""
    root = _unwrap_prefix_root(prefix_dir)
    if not root.is_dir() or root.is_symlink():
        return None
    entries = _collect_prefix_state_entries(root, include_system_dlls=include_system_dlls)
    if not entries:
        return None
    _check_save_entries_limits(entries)

    dest = dest_root or snapshots_dir()
    safe_slug = _slugify(game_name)
    safe_reason = _slugify(reason, fallback="state")
    snap_dir = dest / safe_slug / "state"
    stamp = time.strftime("%Y%m%d-%H%M%S")

    with _snapshot_dir_lock(snap_dir):
        target_zip = _reserve_snapshot_zip(snap_dir, f"{stamp}-{safe_reason}")
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target_zip.stem}-", suffix=".zip.tmp", dir=str(snap_dir)
        )
        os.close(fd)
        tmp_zip = Path(tmp_name)

        reg_count = 0
        dll_count = 0
        total_uncompressed = 0
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for kind, src_file, rel_path in entries:
                    try:
                        st = src_file.stat()
                    except OSError:
                        continue
                    fsize = st.st_size
                    if reg_count + dll_count + 1 > _RESTORE_MAX_ENTRIES:
                        raise RuntimeError(
                            f"Prefix state snapshot exceeds maximum entry count ({_RESTORE_MAX_ENTRIES})"
                        )
                    if fsize > _RESTORE_MAX_FILE_BYTES or total_uncompressed + fsize > max_total_bytes:
                        raise RuntimeError(
                            f"Prefix state snapshot size limit exceeded on {src_file.name}"
                        )
                    try:
                        sfd = os.open(str(src_file), os.O_RDONLY | os.O_NOFOLLOW)
                    except OSError:
                        continue
                    arcname = f"{kind}/{rel_path.as_posix()}"
                    file_bytes = 0
                    with os.fdopen(sfd, "rb") as fh, zf.open(arcname, "w", force_zip64=needs_zip64(fsize)) as zout:
                        while chunk := fh.read(65536):
                            file_bytes += len(chunk)
                            if (
                                file_bytes > _RESTORE_MAX_FILE_BYTES
                                or total_uncompressed + file_bytes > max_total_bytes
                            ):
                                raise RuntimeError(
                                    f"Prefix state snapshot size limit exceeded on {src_file.name}"
                                )
                            zout.write(chunk)
                    total_uncompressed += file_bytes
                    if kind == "reg":
                        reg_count += 1
                    else:
                        dll_count += 1
            if reg_count + dll_count == 0:
                tmp_zip.unlink(missing_ok=True)
                target_zip.unlink(missing_ok=True)
                return None
            os.replace(tmp_zip, target_zip)
        except BaseException:
            tmp_zip.unlink(missing_ok=True)
            target_zip.unlink(missing_ok=True)
            raise

        _rotate_snapshots(snap_dir, max_keep)
        return PrefixStateSnapshot(
            snapshot_zip=target_zip,
            prefix_dir=prefix_dir,
            reason=reason,
            reg_count=reg_count,
            dll_count=dll_count,
        )














def compute_prefix_saves_fingerprint(
    prefix_dir: Path,
    game_name: str = "",
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
    *,
    skip_device_configs: bool = False,
) -> SaveFingerprint:
    """Compute a deterministic fingerprint over all non-empty save files in prefix_dir (and extra_dirs)."""
    entries = _collect_prefix_save_entries(
        prefix_dir,
        game_name=game_name,
        game_dir=game_dir,
        steam_appid=steam_appid,
        extra_dirs=extra_dirs,
        skip_device_configs=skip_device_configs,
    )
    if not entries:
        return SaveFingerprint(latest_mtime=0.0, file_count=0, digest="")

    h = hashlib.sha256()
    latest_mtime = 0.0
    file_count = 0
    for section, src_file, rel_path in entries:
        try:
            sfd = open_regular_fd(src_file)
        except OSError:
            continue
        with os.fdopen(sfd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if st.st_size == 0:
                continue
            h.update(f"{section}/{rel_path.as_posix()}\0{st.st_size}\0".encode())
            while chunk := fh.read(65536):
                h.update(chunk)
            if file_identity(os.fstat(fh.fileno())) != file_identity(st):
                raise RuntimeError(f"Save changed while calculating its fingerprint: {src_file}")
        latest_mtime = max(latest_mtime, float(st.st_mtime))
        file_count += 1

    if file_count == 0:
        return SaveFingerprint(latest_mtime=0.0, file_count=0, digest="")
    return SaveFingerprint(
        latest_mtime=latest_mtime,
        file_count=file_count,
        digest=h.hexdigest(),
    )


# On-disk name shared with earlier releases.
_SYNC_BASE_FILE = ".deckinstall_sync_base.json"


def _device_scope_id() -> str:
    """Stable per-device identifier so a prefix on a shared ext4 microSD keeps separate sync bases."""
    return repo.device_id()


def _sync_root_token(sync_root: Path) -> str:
    rid = repo.sync_root_id(sync_root)
    if rid:
        return f"root:{rid}"
    try:
        return str(sync_root.resolve())
    except OSError:
        return str(sync_root)


def _sync_base_scoped_key(sync_root: Path, slug: str) -> str:
    return f"v2|{_device_scope_id()}|{_sync_root_token(sync_root)}|{slug}"


def _sync_base_entry(data: dict[str, object], sync_root: Path, slug: str) -> object:
    """Resolve the sync base entry for this device or machine."""
    root_token = _sync_root_token(sync_root)
    scoped_key = _sync_base_scoped_key(sync_root, slug)
    scoped = data.get(scoped_key)
    if isinstance(scoped, dict):
        return scoped
    others = [
        v for k, v in data.items()
        if isinstance(k, str) and k.startswith("v2|") and k.endswith(f"|{root_token}|{slug}") and k != scoped_key
    ]
    if not others:
        return None
    # Another id recorded on this same computer (its id was lost: "Remove everything", a cleaned
    # home): that base is this device's. A different computer on a shared microSD never matches
    # (machine-ids are unique per OS install; a cloned install with a copied one is misconfigured).
    tag = repo.machine_tag()
    mine = [v for v in others if tag and isinstance(v, dict) and v.get("machine") == tag]
    if not mine:
        return None

    def _recorded_at(entry: dict[str, object]) -> float:
        at = entry.get("at")
        return float(at) if isinstance(at, (int, float)) else 0.0

    return max(mine, key=_recorded_at)


def _read_sync_base_pair(prefix_dir: Path, sync_root: Path, slug: str) -> tuple[str, str]:
    """Return (remote_digest, local_digest) last agreed upon by this device."""
    state_path = prefix_dir / _SYNC_BASE_FILE
    try:
        if state_path.is_symlink() or not state_path.is_file() or state_path.stat().st_size > 1_048_576:
            return "", ""
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    value = _sync_base_entry(data, sync_root, slug)
    if isinstance(value, str):
        return value, value
    if isinstance(value, dict):
        rem = value.get("remote")
        loc = value.get("local")
        return (rem if isinstance(rem, str) else ""), (loc if isinstance(loc, str) else "")
    return "", ""


def _portable_link_key(sync_root: Path, game_dir: Path | None, game_name: str) -> str:
    """Mountpoint-independent link key (uses manifest uid when available, else full path/name)."""
    ident: str
    if game_dir is not None:
        uid = ""
        try:
            from .manifest import find_manifest, read_manifest_fields

            m = find_manifest(game_dir)
            fields = read_manifest_fields(m) if m is not None else None
            uid = str(fields.get("uid") or "") if fields else ""
        except Exception:
            uid = ""
        ident = f"uid:{uid}" if uid else f"dir:{game_dir}"
    else:
        ident = f"name:{game_name}"
    return f"v2link|{_sync_root_token(sync_root)}|{ident}"


def _read_sync_link(prefix_dir: Path, sync_root: Path, game_dir: Path | None, game_name: str) -> tuple[str, str]:
    """(folder slug, save history id) this installation is linked to in sync_root ("" when none)."""
    state_path = prefix_dir / _SYNC_BASE_FILE
    try:
        if state_path.is_symlink() or not state_path.is_file() or state_path.stat().st_size > 1_048_576:
            return "", ""
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    value = data.get(_portable_link_key(sync_root, game_dir, game_name))
    if not isinstance(value, dict):
        return "", ""
    slug, save_id = value.get("slug"), value.get("save_id")
    return (slug if isinstance(slug, str) else ""), (save_id if isinstance(save_id, str) else "")


def _record_sync_link(
    prefix_dir: Path, sync_root: Path, game_dir: Path | None, game_name: str, slug: str, save_id: str,
) -> None:
    """Remember which shared folder and history this installation uses (kept when renamed/remounted)."""
    if not save_id or not prefix_dir.is_dir():
        return
    state_path = prefix_dir / _SYNC_BASE_FILE
    try:
        if state_path.is_symlink():
            return
        with repo.game_lock(prefix_dir):
            data: dict[str, object] = {}
            if state_path.is_file():
                try:
                    loaded = json.loads(state_path.read_text(encoding="utf-8"))
                    data = loaded if isinstance(loaded, dict) else {}
                except ValueError:
                    data = {}
            data[_portable_link_key(sync_root, game_dir, game_name)] = {"slug": slug, "save_id": save_id}
            atomic_write_bytes(state_path, json.dumps(data, indent=2).encode("utf-8"))
    except OSError:
        logging.warning("Could not record the sync link of %s in %s", game_name, prefix_dir, exc_info=True)


def _game_sync_folder(
    sync_root: Path, game_name: str, prefix_dir: Path, game_dir: Path | None,
) -> tuple[str, Path, str]:
    """(slug, folder, linked save id): the linked folder when this installation has one (so a
    renamed game keeps its history), otherwise the folder of its name."""
    linked_slug, save_id = _read_sync_link(prefix_dir, sync_root, game_dir, game_name)
    if linked_slug and "/" not in linked_slug and linked_slug not in (".", "..") and (sync_root / linked_slug).is_dir():
        return linked_slug, sync_root / linked_slug, save_id
    slug, folder = _resolve_game_slug_dir(sync_root, game_name, meta_file="meta.json", name_key="game_name")
    return slug, folder, save_id if slug == linked_slug else ""


def _identity_problem_detailed(
    heads: Sequence[repo.Revision], linked_save_id: str, steam_appid: int | None,
) -> tuple[str, str, tuple[tuple[str, str], ...]]:
    """Why the shared saves may belong to another game: (english_reason, reason_code, params)."""
    return _decision.identity_problem_detailed(heads, linked_save_id, steam_appid)


def _identity_problem(
    heads: Sequence[repo.Revision], linked_save_id: str, steam_appid: int | None,
) -> str:
    """Why the shared saves may belong to another game ("" when nothing says so)."""
    return _decision.identity_problem(heads, linked_save_id, steam_appid)


def _read_sync_base_rev(prefix_dir: Path, sync_root: Path, slug: str) -> str:
    """The shared revision this device last pushed or restored ("" when none)."""
    state_path = prefix_dir / _SYNC_BASE_FILE
    try:
        if state_path.is_symlink() or not state_path.is_file() or state_path.stat().st_size > 1_048_576:
            return ""
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    value = _sync_base_entry(data, sync_root, slug)
    rev = value.get("rev") if isinstance(value, dict) else None
    return rev if isinstance(rev, str) else ""


def _record_sync_base(
    prefix_dir: Path,
    sync_root: Path,
    slug: str,
    digest: str,
    local_digest: str | None = None,
    rev_id: str = "",
) -> None:
    """Remember the digest both sides agreed on; stored locally in the prefix (never synced)."""
    state_path = prefix_dir / _SYNC_BASE_FILE
    try:
        if state_path.is_symlink():
            return
        with repo.game_lock(prefix_dir):
            data: dict[str, object] = {}
            if state_path.is_file():
                try:
                    loaded = json.loads(state_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        data = loaded
                except ValueError:
                    data = {}
            scoped: dict[str, object] = {
                "remote": digest,
                "local": local_digest or digest,
                "rev": rev_id,
                "at": time.time(),
            }
            if tag := repo.machine_tag():
                scoped["machine"] = tag
            data[_sync_base_scoped_key(sync_root, slug)] = scoped
            atomic_write_bytes(state_path, json.dumps(data, indent=2).encode("utf-8"))
    except OSError:
        logging.warning("Could not record sync base for %s in %s", slug, prefix_dir, exc_info=True)


def _check_expected_heads(state: repo.RepoState, expected_heads: set[str] | frozenset[str] | None) -> None:
    if expected_heads is not None and {head.rev_id for head in state.heads()} != expected_heads:
        raise SyncRemoteChangedError("The shared save versions changed since they were checked; review them again")


def push_game_saves(
    game_name: str,
    prefix_dir: Path,
    sync_root: Path,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
    *,
    resolve_heads: bool = False,
    expected_heads: set[str] | frozenset[str] | None = None,
) -> Path | None:
    """Publish the prefix saves as a new immutable revision in <sync_root>/<slug>/revs/.

    Nothing in the shared folder is ever replaced. With resolve_heads the new revision replaces
    every current version (the user resolved a conflict); otherwise the push refuses, with
    SyncRemoteChanged, when another device published something this device has not seen.
    Pass expected_heads to require an exact match with the reviewed remote revision IDs.
    """
    if get_game_save_policy(game_dir=game_dir, game_name=game_name).sync_excluded:
        return None
    if not prefix_dir.is_dir() and not extra_dirs:
        return None
    skip_cfg = get_skip_device_configs()
    entries = _collect_prefix_save_entries(
        prefix_dir,
        game_name=game_name,
        game_dir=game_dir,
        steam_appid=steam_appid,
        extra_dirs=extra_dirs,
        skip_device_configs=skip_cfg,
    )
    if not entries:
        return None
    _check_save_entries_limits(entries)

    repo.open_sync_root(sync_root)  # never creates a missing (unmounted) folder
    slug, game_sync_dir, linked_save_id = _game_sync_folder(sync_root, game_name, prefix_dir, game_dir)
    game_sync_dir.mkdir(exist_ok=True)
    with repo.game_lock(game_sync_dir):
        tmp_zip = repo.staging_file(game_sync_dir)
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                file_count, total_uncompressed = _write_save_entries(zf, entries)
                if file_count == 0:
                    zf.close()
                    tmp_zip.unlink(missing_ok=True)
                    return None
                digest, fp_count, _ = repo.save_entries_digest(zf)
                if fp_count == 0:
                    zf.close()
                    tmp_zip.unlink(missing_ok=True)
                    return None
                # Decide the parents only now, right before publishing (the folder may have changed).
                state = repo.scan_game_folder(game_sync_dir)
                _check_expected_heads(state, expected_heads)
                if not resolve_heads:
                    problem = _identity_problem(state.heads(), linked_save_id, steam_appid)
                    if problem:
                        raise repo.SyncRemoteChanged(problem)
                parents, same = _push_parents(state, prefix_dir, sync_root, slug, digest, resolve_heads)
                if same is not None:  # the shared version already has exactly these saves
                    zf.close()
                    tmp_zip.unlink(missing_ok=True)
                    if prefix_dir.is_dir():
                        _record_sync_base(prefix_dir, sync_root, slug, digest, rev_id=same.rev_id)
                        _record_sync_link(prefix_dir, sync_root, game_dir, game_name, slug,
                                          same.save_id or linked_save_id)
                    return same.path
                rev_id = repo.new_rev_id()
                save_id = (
                    next((state.revisions[p].save_id for p in parents
                          if p in state.revisions and state.revisions[p].save_id), "")
                    or linked_save_id or repo.new_rev_id()
                )
                zf.writestr(repo.REV_MANIFEST, repo.revision_manifest(
                    rev_id, parents, save_id, digest, fp_count, total_uncompressed, game_name, steam_appid,
                ))
            final = repo.publish_revision(
                game_sync_dir,
                tmp_zip,
                rev_id,
                max_entries=_RESTORE_MAX_ENTRIES,
                max_file_bytes=_RESTORE_MAX_FILE_BYTES,
                max_total_bytes=_RESTORE_MAX_TOTAL_BYTES,
            )
        except BaseException:
            tmp_zip.unlink(missing_ok=True)
            raise
        if prefix_dir.is_dir():
            _record_sync_base(prefix_dir, sync_root, slug, digest, rev_id=rev_id)
            _record_sync_link(prefix_dir, sync_root, game_dir, game_name, slug, save_id)
        return final


def _push_parents(
    state: repo.RepoState, prefix_dir: Path, sync_root: Path, slug: str, digest: str, resolve_heads: bool,
) -> tuple[list[str], repo.Revision | None]:
    """Parents of a new revision, or the existing head that already holds these saves.

    Raises SyncRemoteChanged when another device published something the plan did not see:
    pushing would hide it, so the user plans again (a conflict resolution passes resolve_heads).
    """
    heads = state.heads()
    if not heads:
        return [], None
    distinct = state.distinct_heads()
    if len(distinct) == 1 and distinct[0].content_digest == digest:
        return [h.rev_id for h in heads] if len(heads) > 1 else [], distinct[0] if len(heads) == 1 else None
    if resolve_heads:
        return [h.rev_id for h in heads], None
    base_rev = _read_sync_base_rev(prefix_dir, sync_root, slug) if prefix_dir.is_dir() else ""
    base_remote, _ = _read_sync_base_pair(prefix_dir, sync_root, slug) if prefix_dir.is_dir() else ("", "")
    head_ids = {h.rev_id for h in heads}
    if len(distinct) == 1 and (base_rev in head_ids or (not base_rev and base_remote == distinct[0].content_digest)):
        return sorted(head_ids), None
    raise repo.SyncRemoteChanged(
        "The shared saves changed since the last sync on this device; check again before sending"
    )


def _write_save_entries(
    zf: zipfile.ZipFile, entries: list[tuple[str, Path, Path]],
) -> tuple[int, int]:
    """Write save/<section>/<path> entries (bounded, checked against changes while reading)."""
    file_count = 0
    total_uncompressed = 0
    for section, src_file, rel_path in entries:
        try:
            sfd = open_regular_fd(src_file)
        except OSError:
            continue
        try:
            st = os.fstat(sfd)
            before_id = file_identity(st)
        except OSError:
            os.close(sfd)
            continue
        fsize = st.st_size
        if file_count + 1 > _RESTORE_MAX_ENTRIES:
            os.close(sfd)
            raise RuntimeError(tr("saves.too_many_entries", limit=_RESTORE_MAX_ENTRIES))
        if fsize > _RESTORE_MAX_FILE_BYTES:
            os.close(sfd)
            raise RuntimeError(
                tr(
                    "saves.file_too_large",
                    name=src_file.name,
                    size=_format_excess_size(fsize, _RESTORE_MAX_FILE_BYTES),
                    limit=_format_limit_bytes(_RESTORE_MAX_FILE_BYTES),
                )
            )
        if total_uncompressed + fsize > _RESTORE_MAX_TOTAL_BYTES:
            os.close(sfd)
            raise RuntimeError(
                tr(
                    "saves.total_too_large",
                    size=_format_excess_size(total_uncompressed + fsize, _RESTORE_MAX_TOTAL_BYTES),
                    limit=_format_limit_bytes(_RESTORE_MAX_TOTAL_BYTES),
                )
            )
        arcname = f"save/{section}/{rel_path.as_posix()}"
        file_bytes = 0
        with os.fdopen(sfd, "rb") as fh, zf.open(arcname, "w", force_zip64=needs_zip64(fsize)) as zout:
            while chunk := fh.read(65536):
                file_bytes += len(chunk)
                if file_bytes > _RESTORE_MAX_FILE_BYTES:
                    raise RuntimeError(
                        tr(
                            "saves.file_too_large",
                            name=src_file.name,
                            size=_format_excess_size(file_bytes, _RESTORE_MAX_FILE_BYTES),
                            limit=_format_limit_bytes(_RESTORE_MAX_FILE_BYTES),
                        )
                    )
                if total_uncompressed + file_bytes > _RESTORE_MAX_TOTAL_BYTES:
                    raise RuntimeError(
                        tr(
                            "saves.total_too_large",
                            size=_format_excess_size(total_uncompressed + file_bytes, _RESTORE_MAX_TOTAL_BYTES),
                            limit=_format_limit_bytes(_RESTORE_MAX_TOTAL_BYTES),
                        )
                    )
                zout.write(chunk)
            after_id = file_identity(os.fstat(fh.fileno()))
            if after_id != before_id or file_bytes != fsize:
                raise RuntimeError(f"Save file changed while syncing (is the game running?): {src_file.name}")
        total_uncompressed += file_bytes
        file_count += 1
    return file_count, total_uncompressed






def pull_game_saves(
    game_name: str,
    prefix_dir: Path,
    sync_root: Path,
    snapshots_root: Path | None = None,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    *,
    max_keep: int = SNAPSHOT_KEEP_DEFAULT,
    extra_dirs: ExtraDirs | None = None,
    rev_id: str = "",
    steam_running: Callable[[], bool] | None = None,
    expected_heads: set[str] | frozenset[str] | None = None,
) -> tuple[int, Path | None]:
    """Verify a private copy of the shared version, snapshot local saves, then restore that copy.

    rev_id picks one version when several conflict; without it there must be exactly one.
    Pass expected_heads to require an exact match with the reviewed remote revision IDs.
    """
    repo.open_sync_root(sync_root)
    if get_game_save_policy(game_dir=game_dir, game_name=game_name).sync_excluded:
        return 0, None
    slug, game_sync_dir, linked_save_id = _game_sync_folder(sync_root, game_name, prefix_dir, game_dir)
    if not game_sync_dir.is_dir() or game_sync_dir.is_symlink():
        _check_expected_heads(repo.RepoState(), expected_heads)
        return 0, None
    with repo.game_lock(game_sync_dir):
        state = repo.scan_game_folder(game_sync_dir)
        _check_expected_heads(state, expected_heads)
        distinct = state.distinct_heads()
        if not distinct:
            if state.waiting:
                raise RuntimeError(
                    f"Sync archive checksum mismatch for {game_name}: the shared version is incomplete "
                    "or damaged (still being copied?); nothing was restored"
                )
            return 0, None
        if rev_id:
            source_opt = state.revisions.get(rev_id)
            if source_opt is None or source_opt.rev_id not in {h.rev_id for h in state.heads()}:
                raise repo.SyncRemoteChanged("The chosen shared version is no longer current; check again")
            source = source_opt
        elif len(distinct) == 1:
            problem = _identity_problem(state.heads(), linked_save_id, steam_appid)
            if problem:
                raise repo.SyncRemoteChanged(problem)
            source = distinct[0]
        else:
            raise repo.SyncRemoteChanged("There are several shared versions of these saves; choose one")
        try:
            copy = repo.verified_local_copy(
                source,
                repo.local_staging_dir(),
                max_entries=_RESTORE_MAX_ENTRIES,
                max_file_bytes=_RESTORE_MAX_FILE_BYTES,
                max_total_bytes=_RESTORE_MAX_TOTAL_BYTES,
            )
        except repo.RevisionInvalid as exc:
            raise RuntimeError(
                f"Sync archive checksum mismatch for {game_name}: the shared version is incomplete "
                f"or damaged ({exc}); it was not restored"
            ) from exc
        try:
            _validate_restore_archive(copy, game_name=game_name, steam_appid=steam_appid)
            # Recheck the verified private copy: the shared file can change after the preview.
            if (
                steam_running is not None
                and any(name == "steamcloud" for name, _ in extra_dirs or ())
                and archive_has_steamcloud(copy)
                and steam_running()
            ):
                raise RuntimeError(tr("saves.steam_running"))
            snap_path = snapshot_prefix_saves(
                prefix_dir,
                game_name,
                "pre-sync-pull",
                dest_root=snapshots_root,
                max_keep=max_keep,
                game_dir=game_dir,
                steam_appid=steam_appid,
                extra_dirs=extra_dirs,
            )
            skip_cfg = get_skip_device_configs()
            try:
                restored_files = _restore_saves_archive(
                    copy,
                    prefix_dir,
                    game_dir,
                    source.created_at or None,
                    extra_dirs=extra_dirs,
                    game_name=game_name,
                    steam_appid=steam_appid,
                    skip_device_configs=skip_cfg,
                )
            except Exception as exc:
                raise _wrap_restore_error(exc, snap_path) from exc
        finally:
            copy.unlink(missing_ok=True)

        if restored_files == 0:
            return 0, snap_path

        if source.content_digest and prefix_dir.is_dir():
            post_fp = compute_prefix_saves_fingerprint(
                prefix_dir,
                game_name=game_name,
                game_dir=game_dir,
                steam_appid=steam_appid,
                extra_dirs=extra_dirs,
                skip_device_configs=skip_cfg,
            )
            _record_sync_base(
                prefix_dir,
                sync_root,
                slug,
                source.content_digest,
                local_digest=post_fp.digest or source.content_digest,
                rev_id=source.rev_id,
            )
            _record_sync_link(prefix_dir, sync_root, game_dir, game_name, slug, source.save_id)
    return restored_files, snap_path


def _resolve_existing_rel_parts(
    drive_c: Path,
    section: str,
    rel_parts: tuple[str, ...],
    target_user: str,
) -> tuple[str, ...]:
    """Remap non-Public users onto target_user if absent and reuse existing Wine path case."""
    adj_rel = rel_parts
    if section == "users" and len(rel_parts) >= 2 and rel_parts[0].lower() != "public":
        users_dir = _find_child_ci(drive_c, "users")
        if users_dir is None or _find_child_ci(users_dir, rel_parts[0].lower()) is None:
            adj_rel = (target_user, *rel_parts[1:])
    return _ci_path(drive_c, (section, *adj_rel), match_file=True)


def restored_snapshot_matches(
    archive_path: Path,
    prefix_dir: Path,
    game_dir: Path | None,
    *,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
    game_name: str = "",
) -> bool:
    """Verify that every file in this save snapshot exists at its restore destination."""
    try:
        root = _home_root().resolve()
        if (
            archive_path.absolute() != archive_path.resolve()
            or not archive_path.is_relative_to(root)
            or not archive_path.is_file()
        ):
            return False
        if archive_has_steamcloud(archive_path):
            if steam_appid is None or snapshot_steamcloud_appid(archive_path) != str(steam_appid):
                return False
        return _restore_saves_archive(
            archive_path, prefix_dir, game_dir, extra_dirs=extra_dirs,
            verify_only=True, game_name=game_name, steam_appid=steam_appid,
            enforce_game_roots=False,
        ) > 0
    except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile):
        return False


def remove_restored_snapshot(
    archive_path: Path,
    prefix_dir: Path,
    game_dir: Path | None,
    *,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
    game_name: str = "",
) -> bool:
    """Remove the source snapshot only if its contents still match the installed saves."""
    try:
        before = file_identity(archive_path.lstat())
        with _snapshot_dir_lock(archive_path.parent):
            if not restored_snapshot_matches(
                archive_path, prefix_dir, game_dir, steam_appid=steam_appid, extra_dirs=extra_dirs,
                game_name=game_name,
            ) or file_identity(archive_path.lstat()) != before:
                return False
            archive_path.unlink()
            return True
    except OSError:
        return False




def _validate_restore_archive(
    archive_path: Path,
    *,
    game_name: str = "",
    steam_appid: int | None = None,
    enforce_game_roots: bool = True,
) -> None:
    """Validate archive limits and fail-closed game/ save-root restrictions before any write."""
    with repo._open_revision_zip(archive_path) as zf:
        _validate_open_zip(
            zf,
            game_name=game_name,
            steam_appid=steam_appid,
            enforce_game_roots=enforce_game_roots,
        )


def _restore_saves_archive(
    archive_path: Path,
    prefix_dir: Path,
    game_dir: Path | None,
    remote_updated_at: float | None = None,
    extra_dirs: ExtraDirs | None = None,
    *,
    verify_only: bool = False,
    game_name: str = "",
    steam_appid: int | None = None,
    enforce_game_roots: bool = True,
    skip_device_configs: bool = False,
) -> int:
    """Extract bounded save entries into explicitly selected prefix, game and extra roots."""
    root_prefix = _unwrap_prefix_root(prefix_dir)
    extras = {name: root for name, root in (extra_dirs or ()) if name in EXTRA_SECTIONS}
    staged_by_target: dict[Path, Path] = {}
    total_bytes = 0
    expected_files = 0
    verified_targets: set[Path] = set()

    try:
        with repo._open_revision_zip(archive_path) as zf:
            infolist = _validate_open_zip(
                zf,
                game_name=game_name,
                steam_appid=steam_appid,
                enforce_game_roots=enforce_game_roots,
            )
            has_prefix = root_prefix.is_dir() or not extras  # an extras-only game (no prefix) never gets one created

            if has_prefix:
                if root_prefix.is_symlink():
                    raise OSError(f"Unsafe target drive_c path: {prefix_dir}")
                drive_c = _resolve_drive_c_target(root_prefix)
                try:
                    root_resolved = root_prefix.resolve()
                    drive_c_rel = drive_c.relative_to(root_prefix).parts
                except (OSError, ValueError) as exc:
                    raise OSError(f"Unsafe target drive_c path: {drive_c}") from exc
                if not _safe_parents_within(root_prefix, root_resolved, drive_c_rel):
                    raise OSError(f"Unsafe target drive_c path: {drive_c}")
                if not verify_only:
                    drive_c.mkdir(parents=True, exist_ok=True)
                drive_c_resolved = drive_c.resolve()
                target_user = _detect_prefix_user(drive_c)
            else:
                drive_c = _resolve_drive_c_target(root_prefix)
                drive_c_resolved = drive_c.resolve() if drive_c.exists() else drive_c
                target_user = "steamuser"

            for info in infolist:
                if info.is_dir():
                    continue
                expected_files += 1
                parsed = _parse_sync_zip_entry(info.filename, game_dir=game_dir)
                if parsed is None:
                    continue
                section, rel_parts = parsed
                if skip_device_configs and is_device_config_path(rel_parts):
                    continue
                # Block symlink entries stored in POSIX zip attributes.
                if stat.S_ISLNK((info.external_attr >> 16) & 0o170000):
                    continue
                if restore_entry_blocked(rel_parts, info.external_attr):
                    continue
                if info.file_size > _RESTORE_MAX_FILE_BYTES:
                    raise RuntimeError(f"Sync file too large: {info.filename}")

                if section == "game":
                    # Nothing writes game/ entries any more (they came from the dropped Ludusavi
                    # index); an old snapshot's copy is never written over the install folder,
                    # which the safety snapshot would not cover.
                    continue
                elif section in EXTRA_SECTIONS:
                    extra_root = extras.get(section)
                    if extra_root is None or extra_root.is_symlink():
                        continue
                    if not verify_only:
                        extra_root.mkdir(parents=True, exist_ok=True)
                    base_dir = extra_root
                    base_resolved = extra_root.resolve()
                    check_parts = rel_parts[:-1]
                    target = extra_root.joinpath(*rel_parts)
                elif not has_prefix:
                    continue
                else:
                    base_dir = drive_c
                    base_resolved = drive_c_resolved
                    resolved_parts = _resolve_existing_rel_parts(drive_c, section, rel_parts, target_user)
                    check_parts = resolved_parts[:-1]
                    target = drive_c.joinpath(*resolved_parts)

                if not _safe_parents_within(base_dir, base_resolved, check_parts):
                    continue

                if verify_only:
                    if target in verified_targets or target == archive_path:
                        return 0
                    if not _zip_member_matches_file(zf, info, target):
                        return 0
                    verified_targets.add(target)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                if not is_within(target.parent, base_resolved) or target.is_symlink():
                    continue
                if target.exists() and target.is_dir():
                    raise IsADirectoryError(f"Target path is a directory: {target}")

                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
                )
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    copied = 0
                    with zf.open(info, "r") as src_fh, tmp_path.open("wb") as dst_fh:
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
                except BaseException:
                    tmp_path.unlink(missing_ok=True)
                    raise

                prev_tmp = staged_by_target.get(target)
                if prev_tmp is not None:
                    prev_tmp.unlink(missing_ok=True)
                staged_by_target[target] = tmp_path

        if verify_only:
            return len(verified_targets) if len(verified_targets) == expected_files else 0

        staged = [(tmp_path, target) for target, tmp_path in staged_by_target.items()]
        _commit_staged_files(staged, mtime=remote_updated_at, lock_root=prefix_dir)
    except BaseException:
        for tmp_path in staged_by_target.values():
            tmp_path.unlink(missing_ok=True)
        raise

    return len(staged_by_target)




def _save_file_nonempty(path: Path) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_size > 0
    except OSError:
        return False


def _sync_root_problem(sync_root: Path) -> str:
    """Why the sync folder cannot be used now ("" when it can; a new folder is set up on push)."""
    try:
        repo.open_sync_root(sync_root, initialize=False)
    except repo.SyncFolderUnavailable as exc:
        if repo.is_new_sync_root(sync_root):
            return ""  # set up by the first push
        return str(exc)
    return ""


def plan_sync_all(
    games: Sequence[tuple[str, Path] | SyncGameTarget],
    sync_root: Path,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
) -> list[SyncPlanItem]:
    """Compare this device's saves with the shared versions (read only: nothing is written)."""
    plan: list[SyncPlanItem] = []
    unavailable = _sync_root_problem(sync_root)
    for item in games:
        if isinstance(item, SyncGameTarget):
            game_name = item.game_name
            prefix_dir = item.prefix_dir
            item_game_dir = item.game_dir if item.game_dir is not None else game_dir
            item_appid = item.steam_appid if item.steam_appid is not None else steam_appid
            item_extra = item.extra_dirs or extra_dirs
            item_source = item.source
        else:
            game_name, prefix_dir = item
            item_game_dir = game_dir
            item_appid = steam_appid
            item_extra = extra_dirs
            item_source = "deckinstall"

        slug, game_sync_dir, linked_save_id = _game_sync_folder(sync_root, game_name, prefix_dir, item_game_dir)
        common = {
            "game_name": game_name,
            "slug": slug,
            "prefix_dir": prefix_dir,
            "game_dir": item_game_dir,
            "steam_appid": item_appid,
            "extra_dirs": tuple(item_extra or ()),
            "source": item_source,
        }
        if get_game_save_policy(game_dir=item_game_dir, game_name=game_name).sync_excluded:
            plan.append(
                SyncPlanItem(
                    action="EXCLUDED",
                    reason="Excluded from save sync on this device",
                    reason_code="excluded",
                    **common,  # type: ignore[arg-type]
                )
            )
            continue
        if unavailable:
            plan.append(
                SyncPlanItem(
                    action="UNAVAILABLE",
                    reason=unavailable,
                    reason_code="sync_root_unavailable",
                    reason_params=(("detail", unavailable),),
                    **common,  # type: ignore[arg-type]
                )
            )
            continue
        state = repo.scan_game_folder(game_sync_dir) if game_sync_dir.is_dir() else repo.RepoState()
        distinct = state.distinct_heads()
        common["heads"] = tuple(distinct)
        common["waiting"] = len(state.waiting)
        has_remote = bool(distinct)
        local_fp = None
        skip_cfg = get_skip_device_configs()
        if has_remote:
            local_fp = compute_prefix_saves_fingerprint(
                prefix_dir, game_name=game_name, game_dir=item_game_dir, steam_appid=item_appid,
                extra_dirs=item_extra, skip_device_configs=skip_cfg,
            )
            has_local = local_fp.file_count > 0
        else:
            entries = _collect_prefix_save_entries(
                prefix_dir, game_name, item_game_dir, item_appid, item_extra,
                skip_device_configs=skip_cfg,
            )
            has_local = any(_save_file_nonempty(path) for _, path, _ in entries)
        action, reason, reason_code, reason_params = _plan_action_detailed(
            state, distinct, has_local, local_fp, prefix_dir, sync_root, slug
        )
        if distinct:
            problem, prob_code, prob_params = _identity_problem_detailed(state.heads(), linked_save_id, item_appid)
        else:
            problem, prob_code, prob_params = "", "", ()
        if problem and action != "IN_SYNC":  # never pull or push across different games silently
            action, reason, reason_code, reason_params = "CONFLICT", problem, prob_code, prob_params
        if state.waiting and action in ("IN_SYNC", "PUSH", "NO_SAVES"):
            reason += f" ({len(state.waiting)} shared file(s) still arriving or damaged; not used)"
            reason_params += (("waiting", str(len(state.waiting))),)
        plan.append(
            SyncPlanItem(
                action=action,
                reason=reason,
                reason_code=reason_code,
                reason_params=reason_params,
                local_digest=local_fp.digest if local_fp is not None and has_local else "",
                **common,  # type: ignore[arg-type]
            )
        )
    return plan


def mark_newer_elsewhere(
    plan: Sequence[SyncPlanItem], sync_root: Path, other_root: Path,
) -> list[SyncPlanItem]:
    """Note each game whose copy in other_root (the LAN copies) is newer than every version the
    plan compared with and differs from this device's saves: the compared folder is behind."""
    try:
        if sync_root.resolve() == other_root.resolve() or not (other_root / repo.ROOT_MARKER).is_file():
            return list(plan)
        repo.open_sync_root(other_root, initialize=False)
    except (OSError, repo.SyncFolderUnavailable):
        return list(plan)
    out: list[SyncPlanItem] = []
    for item in plan:
        newer = _newer_head_in(item, other_root) if item.action not in ("UNAVAILABLE", "EXCLUDED") else None
        out.append(replace(item, newer_elsewhere=newer) if newer is not None else item)
    return out


def _newer_head_in(item: SyncPlanItem, other_root: Path) -> repo.Revision | None:
    _slug, folder, linked_save_id = _game_sync_folder(other_root, item.game_name, item.prefix_dir, item.game_dir)
    if folder.is_symlink() or not folder.is_dir():
        return None
    heads = [h for h in repo.scan_game_folder(folder).distinct_heads() if not h.pruned and h.file_count > 0]
    if not heads or _identity_problem(heads, linked_save_id, item.steam_appid):
        return None
    compared_at = max((h.created_at for h in item.heads), default=0.0)
    compared = {h.content_digest for h in item.heads}
    newer = [h for h in heads if h.created_at > compared_at and h.content_digest not in compared]
    if not newer:
        return None
    local = item.local_digest
    if not local:
        fp = compute_prefix_saves_fingerprint(
            item.prefix_dir, game_name=item.game_name, game_dir=item.game_dir,
            steam_appid=item.steam_appid, extra_dirs=item.extra_dirs,
        )
        local = fp.digest if fp.file_count else ""
    newer = [h for h in newer if h.content_digest != local]
    return newer[-1] if newer else None  # distinct_heads() is oldest first


@dataclass(frozen=True)
class StoredSyncCopy:
    """A copy in this replica without a matching local game target; not an apply operation."""

    game_name: str
    heads: tuple[repo.Revision, ...]


def list_unlinked_sync_copies(sync_root: Path, plan: Sequence[SyncPlanItem]) -> list[StoredSyncCopy]:
    """List stored revision heads separately from the installed games' push/pull plan."""
    marker = sync_root / repo.ROOT_MARKER
    if sync_root.is_symlink() or marker.is_symlink() or not marker.is_file():
        return []
    installed = {item.slug for item in plan}
    try:
        # The plan checks the format, and a backup-only result must also validate an empty plan's root.
        repo.open_sync_root(sync_root, initialize=False)
        children = sorted(sync_root.iterdir())
    except (OSError, repo.SyncFolderUnavailable):
        return []
    copies = []
    for game_dir in children:
        slug = game_dir.name
        if slug in installed or not re.fullmatch(r"[a-zA-Z0-9_-]{1,150}", slug):
            continue
        if game_dir.is_symlink() or not game_dir.is_dir():
            continue
        # A history-only marker with the same digest must not hide a usable ZIP.
        by_digest = {head.content_digest: head for head in repo.scan_game_folder(game_dir).heads()
                     if not head.pruned and head.file_count > 0}
        heads = tuple(sorted(by_digest.values(), key=lambda head: (head.created_at, head.rev_id)))
        if not heads:
            continue
        name = "".join(ch for ch in heads[-1].game_name[:160] if ch.isprintable()).strip() or slug
        copies.append(StoredSyncCopy(name, heads))
    return copies


@dataclass(frozen=True)
class AutoApplySavesResult:
    """Outcome of automatically applying non-conflicting saves from a sync root."""

    applied: tuple[str, ...]
    conflicts: tuple[SyncPlanItem, ...]
    errors: tuple[str, ...]


def apply_lan_saves_auto(
    targets: Sequence[SyncGameTarget],
    sync_root: Path,
    *,
    max_keep: int = SNAPSHOT_KEEP_DEFAULT,
) -> AutoApplySavesResult:
    """Apply every non-conflicting PULL from *sync_root* into local game prefixes.

    - Only touches games whose plan action is ``PULL`` (remote is newer or local
      has no saves yet). Never overwrites games in ``CONFLICT``.
    - Skips any game whose prefix is currently running.
    - Always takes a safety snapshot before restoring (via ``pull_game_saves``).
    """
    if not targets or not sync_root.is_dir() or sync_root.is_symlink():
        return AutoApplySavesResult(applied=(), conflicts=(), errors=())
    from .play_monitor import running_game_prefixes

    running = running_game_prefixes(t.prefix_dir for t in targets)
    eligible = [t for t in targets if t.prefix_dir not in running]
    if not eligible:
        return AutoApplySavesResult(applied=(), conflicts=(), errors=())
    plan = plan_sync_all(eligible, sync_root)
    applied: list[str] = []
    conflicts: list[SyncPlanItem] = []
    errors: list[str] = []
    for item in plan:
        if item.action == "CONFLICT":
            conflicts.append(item)
            continue
        if item.action != "PULL":
            continue
        try:
            restored, _snap = pull_game_saves(
                item.game_name,
                item.prefix_dir,
                sync_root,
                game_dir=item.game_dir,
                steam_appid=item.steam_appid,
                max_keep=max_keep,
                extra_dirs=item.extra_dirs,
            )
            if restored > 0:
                applied.append(item.game_name)
        except Exception as exc:
            errors.append(f"{item.game_name}: {exc}")
    return AutoApplySavesResult(
        applied=tuple(applied),
        conflicts=tuple(conflicts),
        errors=tuple(errors),
    )


def _ancestry_still_arriving(state: repo.RepoState, ids: Iterable[str]) -> bool:
    """True when a revision names a parent that is not here yet (and can still arrive)."""
    return _decision.ancestry_still_arriving(state, ids)


def _plan_action_detailed(
    state: repo.RepoState,
    distinct: list[repo.Revision],
    has_local: bool,
    local_fp: SaveFingerprint | None,
    prefix_dir: Path,
    sync_root: Path,
    slug: str,
) -> tuple[str, str, str, tuple[tuple[str, str], ...]]:
    """Three-way decision: (action, english_reason, reason_code, reason_params)."""
    base_rev = _read_sync_base_rev(prefix_dir, sync_root, slug) if distinct and has_local else ""
    base_remote, base_local = _read_sync_base_pair(prefix_dir, sync_root, slug) if distinct and has_local else ("", "")
    return _decision.decide_sync_action(
        state,
        distinct,
        has_local=has_local,
        local_digest=local_fp.digest if local_fp is not None else "",
        base_rev=base_rev,
        base_remote=base_remote,
        base_local=base_local,
    )


def preview_sync_operation(
    game_name: str,
    prefix_dir: Path,
    sync_root: Path,
    action: str | None = None,
    game_dir: Path | None = None,
    steam_appid: int | None = None,
    extra_dirs: ExtraDirs | None = None,
) -> SyncDryRunPreview:
    """Build a dry-run preview of files for a sync operation."""
    slug, preview_dir, _ = _game_sync_folder(sync_root, game_name, prefix_dir, game_dir)
    if action:
        effective_action = action.strip().upper()
        reason = f"Requested {effective_action}"
    else:
        target = SyncGameTarget(
            game_name,
            prefix_dir,
            game_dir=game_dir,
            steam_appid=steam_appid,
            extra_dirs=tuple(extra_dirs or ()),
        )
        planned = plan_sync_all([target], sync_root)[0]
        effective_action = planned.action
        reason = planned.reason

    files: list[SyncDryRunFile] = []
    total_bytes = 0
    registry_entries = 0

    if effective_action == "PUSH":
        entries = _collect_prefix_save_entries(
            prefix_dir,
            game_name=game_name,
            game_dir=game_dir,
            steam_appid=steam_appid,
            extra_dirs=extra_dirs,
            skip_device_configs=get_skip_device_configs(),
        )
        for section, src_file, rel_path in entries:
            try:
                fsize = src_file.stat().st_size
            except OSError:
                continue
            if fsize == 0:
                continue
            files.append(
                SyncDryRunFile(
                    rel_path=f"{section}/{rel_path.as_posix()}",
                    size_bytes=fsize,
                    operation="PUSH",
                )
            )
            total_bytes += fsize
    elif effective_action == "PULL":
        preview_heads = repo.scan_game_folder(preview_dir).distinct_heads() if preview_dir.is_dir() else []
        latest_zip = preview_heads[-1].path if preview_heads else None
        if latest_zip is not None and latest_zip.is_file() and not latest_zip.is_symlink():
            with repo._open_revision_zip(latest_zip) as zf:
                infos = [i for i in zf.infolist() if i.filename != repo.REV_MANIFEST]
                if len(infos) > _RESTORE_MAX_ENTRIES:
                    raise ValueError(
                        f"Sync archive exceeds maximum entry count ({len(infos)} > {_RESTORE_MAX_ENTRIES})"
                    )
                for info in infos:
                    if info.is_dir():
                        continue
                    if stat.S_ISLNK((info.external_attr >> 16) & 0o170000):
                        continue
                    parsed = _parse_sync_zip_entry(
                        info.filename, game_dir=game_dir, steam_appid=steam_appid
                    )
                    if parsed is None:
                        continue
                    section, rel_parts = parsed
                    if section == "game":
                        continue
                    rel_str = f"{section}/{'/'.join(rel_parts)}"
                    files.append(
                        SyncDryRunFile(
                            rel_path=rel_str,
                            size_bytes=info.file_size,
                            operation="PULL",
                        )
                    )
                    total_bytes += info.file_size

    return SyncDryRunPreview(
        game_name=game_name,
        slug=slug,
        action=effective_action,
        reason=reason,
        files=files,
        total_bytes=total_bytes,
        registry_entries=registry_entries,
    )




def list_save_archives(saves_dir: Path | None = None) -> list[SaveArchiveEntry]:
    """List backup and snapshot ZIP archives in the saves folder."""
    base_saves = saves_dir or default_saves_dir()
    seen: set[Path] = set()
    entries: list[SaveArchiveEntry] = []

    def _add_entry(path: Path, kind: str, label: str, game_slug: str) -> None:
        if path.is_symlink() or not path.is_file() or path.suffix.lower() != ".zip":
            return
        try:
            resolved = path.resolve()
            if resolved in seen:
                return
            st = path.stat()
        except OSError:
            return
        seen.add(resolved)
        entries.append(
            SaveArchiveEntry(
                path=path,
                kind=kind,
                label=label,
                game_slug=game_slug,
                mtime=st.st_mtime,
                size_bytes=st.st_size,
            )
        )

    bdir = base_saves / "backups"
    if bdir.is_dir() and not bdir.is_symlink():
        try:
            for child in bdir.iterdir():
                _add_entry(child, "backup", child.name, "")
        except OSError:
            pass

    snapshots_root = base_saves / "snapshots" if saves_dir is not None else snapshots_dir()
    try:
        game_dirs = list(snapshots_root.iterdir()) if not snapshots_root.is_symlink() else []
    except OSError:
        game_dirs = []
    for gdir in game_dirs:
        if gdir.is_symlink() or not gdir.is_dir():
            continue
        slug = gdir.name
        rejected = _read_snapshot_index(gdir).get("rejected", [])
        try:
            for child in gdir.iterdir():
                if isinstance(rejected, list) and child.name in rejected:
                    continue
                if child.is_symlink():
                    continue
                if child.is_file():
                    _add_entry(child, "save_snapshot", f"{slug} — {child.stem}", slug)
                elif child.is_dir() and child.name == "state":
                    for st_zip in child.iterdir():
                        _add_entry(st_zip, "state_snapshot", f"{slug} — {st_zip.stem}", slug)
        except OSError:
            continue

    entries.sort(key=lambda e: e.mtime, reverse=True)
    return entries
