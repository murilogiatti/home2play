"""Staging directory management, scanning, hashing, recovery and transactional finalization for LAN transfers."""

from __future__ import annotations

import errno
import hashlib
import logging
import os
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from ..i18n import tr
from ..library import Library, discover_libraries, internal_library_root
from ..manifest import new_uid
from ..operations import journal_dir, path_identity, write_journal
from ..standalone import StandaloneGame, install_standalone_game
from .protocol import (
    EXCLUDED_TOP_FILES,
    MAX_GAME_FILES,
    MIN_FREE_GAME_BYTES,
    MIN_FREE_INTERNAL_BYTES,
    ORPHAN_STAGING_AGE_SECS,
    STAGING_MARKER,
    STAGING_PREFIX,
    TRANSFER_CHUNK_BYTES,
    DestinationSpace,
    GameFileEntry,
    GameTransferCancelled,
    GameTransferError,
    validate_rel_path,
)

_OPTISCALER_TEMP_LOGS = ("OptiScaler.log", "fakenvapi.log", "dlssg_to_fsr3.log")


def _sha256_file(path: Path, cancelled: Callable[[], bool] | None = None) -> str:
    digest = hashlib.sha256()
    fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Not a regular file", str(path))
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as fh:
        while True:
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            chunk = fh.read(TRANSFER_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def scan_game_files_fast(
    game: StandaloneGame,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[list[GameFileEntry], int]:
    """Collect portable regular files inside game.game_dir without reading file contents."""
    root = game.game_dir.resolve()
    if not root.is_dir() or root.is_symlink():
        raise GameTransferError(tr("game_transfer.err_missing_dir"))
    entries: list[GameFileEntry] = []
    seen_lower: set[str] = set()
    total_bytes = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if not (Path(dirpath) / d).is_symlink() and not d.startswith(STAGING_PREFIX)
        )
        for fname in sorted(filenames):
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            fpath = Path(dirpath) / fname
            try:
                st = fpath.lstat()
            except OSError as exc:
                raise GameTransferError(f"Cannot read {fpath}: {exc}") from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            rel = fpath.relative_to(root).as_posix()
            if "/" not in rel and fname in EXCLUDED_TOP_FILES:
                continue
            validate_rel_path(rel)
            lower = rel.casefold()
            if lower in seen_lower:
                raise GameTransferError(tr("game_transfer.err_case_collision", path=rel))
            seen_lower.add(lower)
            mode = 0o755 if (st.st_mode & 0o111) else 0o644
            entries.append(GameFileEntry(rel_path=rel, size=st.st_size, mode=mode, sha256=""))
            total_bytes += st.st_size
            if len(entries) > MAX_GAME_FILES:
                raise GameTransferError(tr("game_transfer.err_too_many_files"))

    exe_rel = game.exe_path.resolve().relative_to(root).as_posix()
    if not any(e.rel_path == exe_rel for e in entries):
        raise GameTransferError(tr("game_transfer.err_missing_exe"))
    return entries, total_bytes


def scan_game_files(
    game: StandaloneGame,
    *,
    cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int, str], None] | None = None,
) -> tuple[list[GameFileEntry], int]:
    """Collect portable regular files inside game.game_dir with SHA-256 digests."""
    root = game.game_dir.resolve()
    if not root.is_dir() or root.is_symlink():
        raise GameTransferError(tr("game_transfer.err_missing_dir"))
    raw_files: list[tuple[str, Path, int, int]] = []
    seen_lower: set[str] = set()
    total_bytes = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if not (Path(dirpath) / d).is_symlink() and not d.startswith(STAGING_PREFIX)
        )
        for fname in sorted(filenames):
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            fpath = Path(dirpath) / fname
            try:
                st = fpath.lstat()
            except OSError as exc:
                raise GameTransferError(f"Cannot read {fpath}: {exc}") from exc
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            rel = fpath.relative_to(root).as_posix()
            if "/" not in rel and fname in EXCLUDED_TOP_FILES:
                continue
            validate_rel_path(rel)
            lower = rel.casefold()
            if lower in seen_lower:
                raise GameTransferError(tr("game_transfer.err_case_collision", path=rel))
            seen_lower.add(lower)
            mode = 0o755 if (st.st_mode & 0o111) else 0o644
            raw_files.append((rel, fpath, st.st_size, mode))
            total_bytes += st.st_size
            if len(raw_files) > MAX_GAME_FILES:
                raise GameTransferError(tr("game_transfer.err_too_many_files"))

    exe_rel = game.exe_path.resolve().relative_to(root).as_posix()
    if not any(r[0] == exe_rel for r in raw_files):
        raise GameTransferError(tr("game_transfer.err_missing_exe"))

    entries: list[GameFileEntry] = []
    done_bytes = 0
    for rel, fpath, size, mode in raw_files:
        if on_progress is not None:
            on_progress(done_bytes, total_bytes, rel)
        digest = _sha256_file(fpath, cancelled=cancelled)
        entries.append(GameFileEntry(rel_path=rel, size=size, mode=mode, sha256=digest))
        done_bytes += size
    if on_progress is not None:
        on_progress(total_bytes, total_bytes, "")
    return entries, total_bytes


def quick_game_size(game: StandaloneGame) -> tuple[int, int]:
    """Fast file count and total byte size for the initial offer (no hashing yet)."""
    root = game.game_dir.resolve()
    if not root.is_dir() or root.is_symlink():
        raise GameTransferError(tr("game_transfer.err_missing_dir"))
    count = 0
    total = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames
            if not (Path(dirpath) / d).is_symlink() and not d.startswith(STAGING_PREFIX)
        ]
        for fname in filenames:
            fpath = Path(dirpath) / fname
            try:
                st = fpath.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                continue
            rel = fpath.relative_to(root).as_posix()
            if "/" not in rel and fname in EXCLUDED_TOP_FILES:
                continue
            count += 1
            total += st.st_size
    return count, total


def _free_space(path: Path) -> int:
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def destination_space(target: Library | None) -> DestinationSpace:
    try:
        free = shutil.disk_usage(target.root).free if target else _free_space(internal_library_root())
    except OSError:
        free = None
    if target is not None and not target.unix_fs:
        try:
            return DestinationSpace(free, _free_space(internal_library_root()) < MIN_FREE_INTERNAL_BYTES)
        except OSError:
            pass
    return DestinationSpace(free)


def default_receive_library() -> Library | None:
    return next((lib for lib in discover_libraries() if lib.available), None)


def check_target_space(target_lib: Library, needed_bytes: int) -> None:
    """Verify free disk space on the target library (and internal disk when target is exFAT)."""
    free_target = _free_space(target_lib.root)
    if free_target < needed_bytes + MIN_FREE_GAME_BYTES:
        raise GameTransferError(tr("game_transfer.err_disk_full"))
    if not target_lib.unix_fs:
        internal = internal_library_root()
        if _free_space(internal) < MIN_FREE_INTERNAL_BYTES:
            raise GameTransferError(tr("game_transfer.err_disk_full_internal"))


def _staging_latest_mtime(staging: Path, marker: Path) -> float:
    latest = max(staging.lstat().st_mtime, marker.lstat().st_mtime)
    try:
        for dirpath, _dirnames, filenames in os.walk(staging, followlinks=False):
            cur = Path(dirpath)
            try:
                latest = max(latest, cur.lstat().st_mtime)
            except OSError:
                pass
            for fname in filenames:
                if fname.startswith(".part-") and fname.endswith(".tmp"):
                    try:
                        latest = max(latest, (cur / fname).lstat().st_mtime)
                    except OSError:
                        pass
    except OSError:
        pass
    return latest


def clean_orphan_staging(games_dir: Path, *, keep_token: str = "") -> None:
    """Remove abandoned home2play staging directories older than 24h (verified by marker file)."""
    if not games_dir.is_dir() or games_dir.is_symlink():
        return
    keep_name = f"{STAGING_PREFIX}{keep_token}" if keep_token else ""
    cutoff = time.time() - ORPHAN_STAGING_AGE_SECS
    try:
        for entry in games_dir.iterdir():
            if entry.is_symlink() or not entry.is_dir() or not entry.name.startswith(STAGING_PREFIX):
                continue
            if keep_name and entry.name == keep_name:
                continue
            marker = entry / STAGING_MARKER
            if marker.is_symlink() or not marker.is_file():
                continue
            try:
                if _staging_latest_mtime(entry, marker) < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


def reconcile_lan_transfer(journal: Path, data: dict[str, Any]) -> None:
    """Recover a LAN game transfer interrupted between staging rename and registration."""
    staging_raw = str(data.get("staging") or "")
    final_raw = str(data.get("final_dir") or "")
    if not staging_raw or not final_raw:
        journal.unlink(missing_ok=True)
        return
    staging = Path(staging_raw)
    final_dir = Path(final_raw)
    if not staging.is_absolute() or not final_dir.is_absolute():
        journal.unlink(missing_ok=True)
        return
    if not staging.name.startswith(STAGING_PREFIX) or staging.parent != final_dir.parent:
        journal.unlink(missing_ok=True)
        return
    if not final_dir.parent.is_dir():
        raise OSError(f"Target filesystem unavailable: {final_dir.parent}")
    from ..manifest import find_manifest

    if final_dir.is_dir() and not final_dir.is_symlink() and find_manifest(final_dir) is not None:
        # Installation completed before crash; just drop the stale journal.
        journal.unlink(missing_ok=True)
        return
    recorded_id = data.get("staging_id")
    if final_dir.is_dir() and not final_dir.is_symlink() and not staging.exists() and not staging.is_symlink():
        # Crashed after os.replace(staging, final_dir) but before manifest/registration: roll back to staging
        # only when the directory inode matches the staging folder we moved (when recorded).
        if not isinstance(recorded_id, list) or path_identity(final_dir) == recorded_id:
            os.replace(final_dir, staging)
            marker = staging / STAGING_MARKER
            if not marker.is_symlink():
                marker.write_text("home2play-lan-staging\n", encoding="utf-8")
    elif staging.is_dir() and not staging.is_symlink():
        marker = staging / STAGING_MARKER
        if not marker.is_symlink() and not marker.exists():
            marker.write_text("home2play-lan-staging\n", encoding="utf-8")
    journal.unlink(missing_ok=True)


def _strip_received_optiscaler(exe_path: Path, winedlloverrides: str) -> str:
    """Remove device-specific OptiScaler files after receiving a game over LAN.

    Restores backed-up original DLLs (when present) and strips the proxy entry
    from winedlloverrides so AMD/NVIDIA GPU mods never cross between machines.
    """
    try:
        from ..optiscaler import swap_proxy_override, uninstall_optiscaler_for_game

        result = uninstall_optiscaler_for_game(exe_path)
        if result.state is None:
            return winedlloverrides
        for log_name in _OPTISCALER_TEMP_LOGS:
            try:
                (result.state.exe_dir / log_name).unlink(missing_ok=True)
            except OSError:
                pass
        cleaned = swap_proxy_override(winedlloverrides, result.state.proxy_dll, "")
        logging.info(
            "Cleaned OptiScaler (%s) from received game %s (removed=%d restored=%d)",
            result.state.proxy_dll,
            exe_path.name,
            result.removed_count,
            result.restored_count,
        )
        return cleaned
    except Exception as exc:
        logging.warning("Could not clean OptiScaler from received game %s: %s", exe_path, exc)
        return winedlloverrides


def finalize_staged_game(
    *,
    staging: Path,
    final_dir: Path,
    name: str,
    exe_rel: str,
    steam_appid: int | None,
    winedlloverrides: str,
    target_library: Library,
    origin_device: str,
    install_fn: Callable[..., StandaloneGame] = install_standalone_game,
    replace_fn: Callable[[Path, Path], None] = os.replace,
) -> StandaloneGame:
    """Atomically promote a completed LAN staging folder to final_dir and register the game.

    Writes a durable ``lan_transfer`` journal before renaming, strips device-specific OptiScaler
    DLLs, and rolls back ``final_dir`` to ``staging`` (recreating ``STAGING_MARKER``) on failure.
    """
    op_id = new_uid()
    jpath = journal_dir("lan_transfer") / f"{op_id}.json"
    write_journal(
        jpath,
        {
            "type": "lan_transfer",
            "op_id": op_id,
            "name": name,
            "staging": str(staging),
            "staging_id": path_identity(staging),
            "final_dir": str(final_dir),
        },
        "moving",
    )
    moved = False
    try:
        (staging / STAGING_MARKER).unlink(missing_ok=True)
        replace_fn(staging, final_dir)
        moved = True
        exe_path = final_dir / PurePosixPath(exe_rel)
        cleaned_overrides = _strip_received_optiscaler(exe_path, winedlloverrides)
        installed = install_fn(
            name,
            exe_path,
            final_dir,
            steam_appid=steam_appid,
            winedlloverrides=cleaned_overrides,
            keep_in_place=True,
            library=target_library,
            uid=new_uid(),
            source={"kind": "lan_transfer", "origin": origin_device},
        )
    except Exception:
        rolled_back = False
        if moved and final_dir.is_dir() and not staging.exists():
            try:
                replace_fn(final_dir, staging)
                rolled_back = True
            except OSError:
                pass
        elif not moved and staging.is_dir():
            rolled_back = True
        if rolled_back:
            try:
                (staging / STAGING_MARKER).write_text("home2play-lan-staging\n", encoding="utf-8")
            except OSError:
                pass
            jpath.unlink(missing_ok=True)
        raise
    try:
        jpath.unlink(missing_ok=True)
    except OSError as exc:
        logging.warning("Could not remove completed lan_transfer journal %s: %s", jpath, exc)
    return installed
