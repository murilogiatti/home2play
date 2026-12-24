"""Direct LAN game transfer over pinned TLS 1.3 (HTTP/1.1 Keep-Alive, resumable).

Transfers portable game files + portable metadata (name, relative exe, steam_appid,
DLL overrides, notes/status, cover) from a managed home2play game to a paired device.
Wine prefixes, shader caches, launch.sh and .deckinstall.json are never transferred.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import select
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import time
import urllib.parse
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import lan_sync
from .fsutil import CopyCancelledError, SleepInhibitor, _safe_chmod, is_battery_low, sanitize_dir_name
from .i18n import tr
from .library import Library, discover_libraries, internal_library_root
from .manifest import new_uid
from .operations import journal_dir, path_identity, write_journal
from .standalone import StandaloneGame, install_standalone_game

MAX_GAME_FILES = 100_000
MAX_GAME_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_OFFER_BYTES = 256 * 1024
MAX_COVER_BYTES = 4 * 1024 * 1024
MIN_FREE_GAME_BYTES = 1 * 1024 * 1024 * 1024
MIN_FREE_INTERNAL_BYTES = 512 * 1024 * 1024
GAME_TRANSFER_IDLE_SECS = 60.0
TRANSFER_CONNECT_TIMEOUT_SECS = 10.0
TRANSFER_SOCKET_IDLE_SECS = 15.0
TRANSFER_POLL_SLICE_SECS = 2.0
LEGACY_PAUSE_BLOCK_BYTES = 4 * 1024 * 1024
PAUSE_BLOCK_BYTES = 32 * 1024 * 1024
TRANSFER_CHUNK_BYTES = 1024 * 1024
SMALL_FILE_THRESHOLD = 4 * 1024 * 1024
PERSIST_PART_MIN_BYTES = 4 * 1024 * 1024
PARALLEL_WORKERS = 3
RETRY_BACKOFF_SECS = (0.5, 1.5, 3.0, 5.0)
BATTERY_CHECK_INTERVAL_SECS = 2.0
SPEED_WINDOW_SECS = 5.0
ORPHAN_STAGING_AGE_SECS = 24 * 60 * 60
OFFER_POLL_SECS = 0.5
OFFER_WAIT_TIMEOUT_SECS = 180.0
SESSION_ID_RE = re.compile(r"^[a-f0-9]{32}$")
SHA256_RE = re.compile(r"^[a-f0-9]{64}$")
STAGING_PREFIX = ".lan-recv-"
STAGING_MARKER = ".home2play-lan-staging"
SESSION_IDLE_EXPIRE_SECS = 120.0
EXCLUDED_TOP_FILES = frozenset({".deckinstall.json", "launch.sh", STAGING_MARKER})
ALLOWED_COVER_EXTS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
ALLOWED_ART_SUFFIXES = frozenset({"p", "", "_hero", "_logo"})


class GameTransferError(RuntimeError):
    """Raised when a LAN game transfer fails or is rejected."""


class GameTransferCancelled(GameTransferError):
    """Raised when a LAN game transfer is cancelled by the user."""


class _TransientTransferError(GameTransferError):
    """Retryable mid-stream network EOF or connection drop."""


class _SpeedMeter:
    """Sliding-window throughput estimator (bytes/sec over the last few seconds)."""

    def __init__(self, window_secs: float = SPEED_WINDOW_SECS) -> None:
        self._window = window_secs
        self._samples: deque[tuple[float, int]] = deque()
        self._total = 0

    def reset(self) -> None:
        self._samples.clear()
        self._total = 0

    def add(self, nbytes: int, now: float | None = None) -> None:
        if nbytes <= 0:
            return
        t = time.monotonic() if now is None else now
        self._samples.append((t, nbytes))
        self._total += nbytes
        self._prune(t)

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        while self._samples and self._samples[0][0] < cutoff:
            _, old = self._samples.popleft()
            self._total -= old

    def rate(self, now: float | None = None) -> float:
        t = time.monotonic() if now is None else now
        self._prune(t)
        if not self._samples or self._total <= 0:
            return 0.0
        span = max(0.25, t - self._samples[0][0])
        return self._total / span


def _sleep_interruptible(seconds: float, cancelled: Callable[[], bool] | None = None) -> None:
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancelled is not None and cancelled():
            raise GameTransferCancelled("Transfer cancelled")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(0.1, remaining))


@dataclass(frozen=True)
class GameFileEntry:
    rel_path: str
    size: int
    mode: int
    sha256: str


@dataclass(frozen=True)
class GameTransferOffer:
    session_id: str
    peer_id: str
    peer_device: str
    peer_fp: str
    name: str
    exe_rel: str
    total_bytes: int
    file_count: int
    steam_appid: int | None
    winedlloverrides: str
    note: str
    status: str
    cover_ext: str = ""
    cover_bytes: bytes = b""
    artwork: dict[str, tuple[str, bytes]] = field(default_factory=dict)


@dataclass(frozen=True)
class GamePullRequest:
    session_id: str
    peer_id: str
    peer_device: str
    peer_fp: str
    uid: str
    game_name: str
    total_bytes: int
    file_count: int


@dataclass(frozen=True)
class GameTransferProgress:
    phase: str  # "hashing" | "waiting_approval" | "transferring" | "committing" | "done" | "cancelled"
    bytes_done: int
    bytes_total: int
    files_done: int
    files_total: int
    current_file: str = ""
    speed_bps: float = 0.0
    pausable: bool = True
    direction: str = "receive"  # "receive" | "send"
    game_name: str = ""
    peer_device: str = ""


@dataclass(frozen=True)
class GameTransferResult:
    game_name: str
    files_sent: int
    files_skipped: int
    bytes_sent: int
    bytes_total: int
    steam_pending: bool = False
    installed_dir: str = ""


@dataclass(frozen=True)
class RemoteGameInfo:
    uid: str
    name: str
    steam_appid: int | None
    total_bytes: int
    file_count: int


def validate_rel_path(raw: str) -> PurePosixPath:
    """Validate a POSIX relative file path inside a game folder."""
    if not isinstance(raw, str) or not raw or len(raw) > 1024:
        raise GameTransferError("Invalid file path")
    if "\\" in raw or raw.startswith("/") or "\x00" in raw:
        raise GameTransferError(f"Unsafe file path: {raw!r}")
    if any(ord(c) < 32 for c in raw):
        raise GameTransferError(f"Control character in path: {raw!r}")
    rel = PurePosixPath(raw)
    if rel.is_absolute() or not rel.parts:
        raise GameTransferError(f"Unsafe file path: {raw!r}")
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise GameTransferError(f"Path traversal rejected: {raw!r}")
    if len(rel.parts) == 1 and rel.parts[0] in EXCLUDED_TOP_FILES:
        raise GameTransferError(f"Reserved installer file rejected: {raw!r}")
    if rel.parts[0].startswith(STAGING_PREFIX):
        raise GameTransferError(f"Reserved staging prefix rejected: {raw!r}")
    return rel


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


@dataclass(frozen=True)
class DestinationSpace:
    free: int | None = None
    internal_low: bool = False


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


def _eq_const(a: str, b: str) -> bool:
    """Constant-time string comparison safe for non-ASCII inputs."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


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
    from .manifest import find_manifest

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


def _strict_content_length(headers: Any) -> int | None:
    """Reject Transfer-Encoding and ambiguous/multiple Content-Length headers."""
    if headers.get("Transfer-Encoding"):
        return None
    raw_values = headers.get_all("Content-Length") or []
    if len(raw_values) != 1:
        return None
    try:
        val = int(raw_values[0].strip())
    except ValueError:
        return None
    return val if val >= 0 else None


def _staging_token(peer_fp: str, entries: list[GameFileEntry] | Any) -> str:
    """Deterministic staging folder token shared by push and pull for the same game."""
    canonical = json.dumps(
        [[e.rel_path, e.size, ""] for e in sorted(entries, key=lambda x: x.rel_path)],
        separators=(",", ":"),
    ).encode("utf-8")
    manifest_sha = hashlib.sha256(canonical).hexdigest()
    return hashlib.sha256(f"{peer_fp}:{manifest_sha}".encode()).hexdigest()[:16]


def _part_path_for(dst: Path) -> Path:
    """Deterministic staging partial file path for persistent intra-file resume."""
    return dst.parent / f".part-{dst.name}.tmp"


def _expected_part_rels(expected_rels: set[str]) -> set[str]:
    out: set[str] = set()
    for rel in expected_rels:
        p = PurePosixPath(rel)
        part = p.parent / f".part-{p.name}.tmp" if str(p.parent) != "." else PurePosixPath(f".part-{p.name}.tmp")
        out.add(part.as_posix())
    return out


def _hash_prefix(fh: Any, length: int, cancelled: Callable[[], bool] | None = None) -> Any:
    """Compute SHA-256 of the first *length* bytes of an open binary file."""
    digest = hashlib.sha256()
    fh.seek(0)
    remaining = length
    while remaining > 0:
        if cancelled is not None and cancelled():
            raise GameTransferCancelled("Transfer cancelled")
        chunk = fh.read(min(remaining, TRANSFER_CHUNK_BYTES))
        if not chunk:
            raise GameTransferError("Partial file shorter than expected")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest


def _ensure_no_symlink_components(base: Path, rel: PurePosixPath) -> Path:
    """Resolve base / rel while rejecting any symlink along the path (TOCTOU guard)."""
    cur = base
    if cur.is_symlink():
        raise GameTransferError("Staging root is a symlink")
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise GameTransferError(f"Symlink rejected in staging: {part}")
    return cur


@dataclass
class _ActiveReceiveSession:
    offer: GameTransferOffer
    state: str = "pending"  # pending | accepted | declined | transferring | committed | cancelled
    reason: str = ""
    target_library: Library | None = None
    target_mode: str = "standalone"  # "standalone" | "steam"
    manifest_sha: str = ""
    manifest_files: dict[str, GameFileEntry] | None = None
    staging_dir: Path | None = None
    final_dir: Path | None = None
    bytes_received: int = 0
    bytes_transferred: int = 0
    files_received: int = 0
    current_file: str = ""
    started_at: float = 0.0
    paused_at: float = 0.0
    last_activity: float = 0.0
    verified_files: dict[str, tuple[int, int, int]] | None = None
    received_hashes: dict[str, str] = field(default_factory=dict)
    received_this_session: set[str] = field(default_factory=set)
    stream_hash: bool = False
    commit_result: dict[str, Any] | None = None
    pausable: bool = False
    paused: bool = False
    active_files: set[str] = field(default_factory=set)
    last_block: tuple[str, int, int] | None = None
    partial: tuple[str, Path, Any, Any] | None = None
    prehashed_parts: dict[str, tuple[int, int, int, Any]] = field(default_factory=dict)
    speed: _SpeedMeter = field(default_factory=_SpeedMeter)
    last_bat_check: float = 0.0

    def discard_partial(self, *, keep_large: bool = False) -> None:
        if self.partial is not None:
            _, path, out, _ = self.partial
            self.partial = None
            try:
                pos = out.tell()
                out.flush()
            except OSError:
                pos = 0
            out.close()
            if not (keep_large and pos >= PERSIST_PART_MIN_BYTES):
                path.unlink(missing_ok=True)


@dataclass
class _ActivePullSession:
    session_id: str
    peer_id: str
    peer_fp: str
    uid: str
    game_name: str
    peer_device: str
    total_bytes: int
    file_count: int
    state: str = "accepted"  # pending | accepted | declined | transferring | done | cancelled
    reason: str = ""
    bytes_done: int = 0
    bytes_sent: int = 0
    files_done: int = 0
    files_sent: int = 0
    current_file: str = ""
    started_at: float = 0.0
    last_activity: float = 0.0
    last_emit: float = 0.0
    paused: bool = False
    paused_at: float = 0.0
    cancelled: bool = False
    sent_hashes: dict[str, tuple[int, int, str]] = field(default_factory=dict)
    partial_hashes: dict[str, tuple[int, Any]] = field(default_factory=dict)
    counted_resume: set[str] = field(default_factory=set)
    speed: _SpeedMeter = field(default_factory=_SpeedMeter)
    last_bat_check: float = 0.0


_OPTISCALER_TEMP_LOGS = ("OptiScaler.log", "fakenvapi.log", "dlssg_to_fsr3.log")


def _strip_received_optiscaler(exe_path: Path, winedlloverrides: str) -> str:
    """Remove device-specific OptiScaler files after receiving a game over LAN.

    Restores backed-up original DLLs (when present) and strips the proxy entry
    from winedlloverrides so AMD/NVIDIA GPU mods never cross between machines.
    """
    try:
        from .optiscaler import swap_proxy_override, uninstall_optiscaler_for_game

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


class GameReceiveController:
    """Server-side controller for /game-transfer/* endpoints."""

    def __init__(
        self,
        *,
        on_offer: Callable[[GameTransferOffer], None] | None = None,
        on_pull_request: Callable[[GamePullRequest], None] | None = None,
        on_progress: Callable[[GameTransferProgress], None] | None = None,
        on_committed: Callable[[StandaloneGame, GameTransferOffer, str], None] | None = None,
        catalog_provider: Callable[[], list[StandaloneGame]] | None = None,
        artwork_provider: Callable[[StandaloneGame], dict[str, Path]] | None = None,
        extras_provider: Callable[[StandaloneGame], tuple[str, str]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._session: _ActiveReceiveSession | None = None
        self._pull: _ActivePullSession | None = None
        self._approved_pull_peers: dict[str, float] = {}
        self._inhibitor = SleepInhibitor("LAN game transfer")
        self._on_offer = on_offer
        self._on_pull_request = on_pull_request
        self._on_progress = on_progress
        self._on_committed = on_committed
        self._catalog_provider = catalog_provider
        self._artwork_provider = artwork_provider
        self._extras_provider = extras_provider

    def _sync_inhibitor(self) -> None:
        with self._lock:
            recv_active = (
                self._session is not None
                and self._session.state == "transferring"
                and not self._session.paused
            )
            pull_active = (
                self._pull is not None
                and self._pull.state == "transferring"
                and not self._pull.paused
                and not self._pull.cancelled
            )
        if recv_active or pull_active:
            self._inhibitor.acquire()
        else:
            self._inhibitor.release()

    def approve_peer_pulls(self, peer_id: str, duration_secs: float = 3600.0) -> None:
        if not peer_id:
            return
        with self._lock:
            self._approved_pull_peers[peer_id] = time.monotonic() + max(60.0, duration_secs)

    def clear_approved_pull_peers(self) -> None:
        with self._lock:
            self._approved_pull_peers.clear()

    @property
    def active_offer(self) -> GameTransferOffer | None:
        with self._lock:
            return self._session.offer if self._session is not None else None

    @property
    def last_activity(self) -> float:
        with self._lock:
            s_ts = self._session.last_activity if self._session is not None else 0.0
            p_ts = self._pull.last_activity if self._pull is not None else 0.0
            return max(s_ts, p_ts)

    def accept_offer(self, session_id: str, target_library: Library, *, mode: str = "standalone") -> bool:
        with self._lock:
            sess = self._session
            if sess is None or sess.offer.session_id != session_id or sess.state != "pending":
                return False
            safe_name = sanitize_dir_name(sess.offer.name) or "Game"
            final_dir = target_library.games_dir / safe_name
            if final_dir.exists() or final_dir.is_symlink():
                sess.state = "declined"
                sess.reason = "already_exists"
                return False
            sess.target_library = target_library
            sess.target_mode = mode if mode in ("standalone", "steam") else "standalone"
            sess.final_dir = final_dir
            sess.last_activity = time.monotonic()
            sess.state = "accepted"
            return True

    def decline_offer(self, session_id: str, reason: str = "declined") -> bool:
        with self._lock:
            sess = self._session
            if sess is None or not _eq_const(sess.offer.session_id, session_id):
                return False
            sess.state = "declined"
            sess.reason = reason
            sess.discard_partial(keep_large=True)
        self._sync_inhibitor()
        return True

    def accept_pull(self, session_id: str) -> bool:
        with self._lock:
            pull = self._pull
            if pull is None or not _eq_const(pull.session_id, session_id) or pull.state != "pending":
                return False
            pull.state = "accepted"
            pull.last_activity = time.monotonic()
            return True

    def decline_pull(self, session_id: str, reason: str = "declined") -> bool:
        with self._lock:
            pull = self._pull
            if pull is None or not _eq_const(pull.session_id, session_id):
                return False
            pull.state = "declined"
            pull.reason = reason
            pull.cancelled = True
        self._sync_inhibitor()
        return True

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            now = time.monotonic()
            sess = self._session
            if sess is not None and sess.state == "transferring":
                if paused and not sess.paused:
                    sess.paused = True
                    sess.paused_at = now
                    sess.speed.reset()
                elif not paused and sess.paused:
                    sess.paused = False
                    if sess.paused_at > 0.0 and sess.started_at > 0.0:
                        sess.started_at += now - sess.paused_at
                    sess.paused_at = 0.0
                    sess.speed.reset()
            pull = self._pull
            if pull is not None and pull.state == "transferring" and not pull.cancelled:
                if paused and not pull.paused:
                    pull.paused = True
                    pull.paused_at = now
                    pull.speed.reset()
                elif not paused and pull.paused:
                    pull.paused = False
                    if pull.paused_at > 0.0 and pull.started_at > 0.0:
                        pull.started_at += now - pull.paused_at
                    pull.paused_at = 0.0
                    pull.speed.reset()
        self._sync_inhibitor()

    def cancel_active(self) -> None:
        pull_cancelled: _ActivePullSession | None = None
        with self._lock:
            if self._session is not None and self._session.state not in ("committed", "declined"):
                self._session.state = "cancelled"
                self._session.reason = "cancelled"
                self._session.discard_partial(keep_large=True)
            if self._pull is not None and not self._pull.cancelled:
                self._pull.state = "cancelled"
                self._pull.reason = "cancelled"
                self._pull.cancelled = True
                pull_cancelled = self._pull
        self._sync_inhibitor()
        if pull_cancelled is not None:
            self._emit_pull_progress(pull_cancelled, "cancelled", force=True)

    def _emit_pull_progress(self, pull: _ActivePullSession, phase: str, *, force: bool = False) -> None:
        if self._on_progress is None:
            return
        now = time.monotonic()
        if not force and (now - pull.last_emit) < 0.15:
            return
        pull.last_emit = now
        speed = pull.speed.rate(now) if (phase == "transferring" and pull.bytes_sent > 0) else 0.0
        try:
            self._on_progress(GameTransferProgress(
                phase=phase,
                bytes_done=min(pull.bytes_done, pull.total_bytes),
                bytes_total=pull.total_bytes,
                files_done=min(pull.files_done, pull.file_count),
                files_total=pull.file_count,
                current_file=pull.current_file,
                speed_bps=speed,
                pausable=True,
                direction="send",
                game_name=pull.game_name,
                peer_device=pull.peer_device,
            ))
        except Exception:
            logging.debug("Game pull progress callback failed", exc_info=True)

    def _emit_progress(self, sess: _ActiveReceiveSession, phase: str) -> None:
        if self._on_progress is None:
            return
        now = sess.paused_at if (sess.paused and sess.paused_at > 0.0) else time.monotonic()
        speed = sess.speed.rate(now) if (phase == "transferring" and sess.bytes_transferred > 0) else 0.0
        try:
            self._on_progress(GameTransferProgress(
                phase=phase,
                bytes_done=sess.bytes_received,
                bytes_total=sess.offer.total_bytes,
                files_done=sess.files_received,
                files_total=sess.offer.file_count,
                current_file=sess.current_file,
                speed_bps=speed,
                pausable=sess.pausable,
                direction="receive",
                game_name=sess.offer.name,
                peer_device=sess.offer.peer_device,
            ))
        except Exception:
            logging.debug("Game receive progress callback failed", exc_info=True)

    def handle_request(self, req: Any, method: str) -> None:
        parsed = urllib.parse.urlsplit(req.path)
        parts = [p for p in parsed.path.strip("/").split("/") if p]
        # Expected: ["game-transfer", "offer"|"catalog"|"pull-manifest"|"pull-file"]
        # or ["game-transfer", <sid>, <action>]
        if len(parts) == 2 and parts[1] == "offer" and method == "POST":
            self._handle_offer(req)
            return
        if len(parts) == 2 and parts[1] == "catalog" and method == "GET":
            self._handle_catalog(req)
            return
        if len(parts) == 2 and parts[1] == "pull-offer" and method == "POST":
            self._handle_pull_offer(req)
            return
        if len(parts) == 2 and parts[1] == "pull-manifest" and method == "POST":
            self._handle_pull_manifest(req)
            return
        if len(parts) == 2 and parts[1] == "pull-verify" and method == "POST":
            self._handle_pull_verify(req)
            return
        if len(parts) == 2 and parts[1] == "pull-file" and method == "GET":
            qs = urllib.parse.parse_qs(parsed.query)
            uid = (qs.get("uid") or [""])[0]
            rel_raw = (qs.get("path") or [""])[0]
            sid = (qs.get("sid") or [""])[0] or str(req.headers.get("X-Pull-Session") or "").strip()
            self._handle_pull_file(req, uid, rel_raw, sid)
            return
        if len(parts) == 4 and parts[1] == "pull" and SESSION_ID_RE.fullmatch(parts[2]):
            sid, action = parts[2], parts[3]
            if action == "status" and method == "GET":
                self._handle_pull_status(req, sid)
                return
            if action == "cancel" and method == "POST":
                self._handle_pull_cancel(req, sid)
                return
        if len(parts) == 3 and SESSION_ID_RE.fullmatch(parts[1]):
            sid, action = parts[1], parts[2]
            if action == "status" and method == "GET":
                self._handle_status(req, sid)
                return
            if action == "manifest" and method == "POST":
                self._handle_manifest(req, sid)
                return
            if action == "file" and method == "PUT":
                qs = urllib.parse.parse_qs(parsed.query)
                rel_raw = (qs.get("path") or [""])[0]
                self._handle_file(req, sid, rel_raw)
                return
            if action == "commit" and method == "POST":
                self._handle_commit(req, sid)
                return
            if action == "cancel" and method == "POST":
                self._handle_cancel(req, sid)
                return
        req.send_error(404)

    def _read_json_body(self, req: Any, max_bytes: int) -> dict[str, Any] | None:
        length = _strict_content_length(req.headers)
        if length is None or length <= 0 or length > max_bytes:
            req.send_error(400)
            return None
        if isinstance(req.rfile, lan_sync._DeadlineReader):
            req.rfile.set_timeout(GAME_TRANSFER_IDLE_SECS)
        body = req.rfile.read(length)
        if len(body) != length:
            req.send_error(400)
            return None
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            req.send_error(400)
            return None
        if not isinstance(data, dict):
            req.send_error(400)
            return None
        return data

    def _verify_session(self, req: Any, sid: str) -> _ActiveReceiveSession | None:
        peer_id = getattr(req, "_peer_quota_key", "")
        peer_fp = getattr(req, "_peer_fingerprint", "")
        with self._lock:
            sess = self._session
            if sess is None or not _eq_const(sess.offer.session_id, sid):
                return None
            if (
                sess.offer.peer_id != peer_id
                or not hmac.compare_digest(sess.offer.peer_fp, peer_fp)
            ):
                return None
            return sess

    def _handle_offer(self, req: Any) -> None:
        data = self._read_json_body(req, MAX_OFFER_BYTES + MAX_COVER_BYTES * 8)
        if data is None:
            return
        raw_name = str(data.get("name") or "")
        name = "".join(c for c in raw_name if c.isprintable()).strip()[:120]
        exe_rel = str(data.get("exe") or "").strip()
        total_bytes = data.get("total_bytes")
        file_count = data.get("file_count")
        if (
            not name
            or not isinstance(total_bytes, int) or isinstance(total_bytes, bool) or total_bytes < 0
            or not isinstance(file_count, int) or isinstance(file_count, bool) or not 1 <= file_count <= MAX_GAME_FILES
        ):
            req.send_error(400)
            return
        try:
            validate_rel_path(exe_rel)
        except GameTransferError:
            req.send_error(400)
            return

        steam_appid_raw = data.get("steam_appid")
        steam_appid = (
            steam_appid_raw
            if isinstance(steam_appid_raw, int) and not isinstance(steam_appid_raw, bool) and steam_appid_raw > 0
            else None
        )
        winedll = str(data.get("winedlloverrides") or "")[:512]
        note = str(data.get("note") or "")[:2000]
        status_val = str(data.get("status") or "")[:32]
        cover_ext = str(data.get("cover_ext") or "").lower()
        cover_bytes = b""
        if cover_ext in ALLOWED_COVER_EXTS and isinstance(data.get("cover_b64"), str):
            try:
                decoded = base64.b64decode(data["cover_b64"], validate=True)
                if len(decoded) <= MAX_COVER_BYTES:
                    cover_bytes = decoded
            except ValueError:
                cover_bytes = b""
                cover_ext = ""
        else:
            cover_ext = ""

        artwork: dict[str, tuple[str, bytes]] = {}
        raw_art = data.get("artwork")
        if isinstance(raw_art, dict):
            for suffix, entry in raw_art.items():
                if suffix not in ALLOWED_ART_SUFFIXES or not isinstance(entry, dict):
                    continue
                ext = str(entry.get("ext") or "").lower()
                b64 = entry.get("b64")
                if ext not in ALLOWED_COVER_EXTS or not isinstance(b64, str):
                    continue
                try:
                    decoded = base64.b64decode(b64, validate=True)
                except ValueError:
                    continue
                if decoded and len(decoded) <= MAX_COVER_BYTES:
                    artwork[suffix] = (ext, decoded)
        if cover_bytes and cover_ext and "p" not in artwork:
            artwork["p"] = (cover_ext, cover_bytes)
        elif not cover_bytes and "p" in artwork:
            cover_ext, cover_bytes = artwork["p"]

        offer = GameTransferOffer(
            session_id=secrets.token_hex(16),
            peer_id=getattr(req, "_peer_quota_key", ""),
            peer_device=getattr(req, "_peer_name", ""),
            peer_fp=getattr(req, "_peer_fingerprint", ""),
            name=name,
            exe_rel=exe_rel,
            total_bytes=total_bytes,
            file_count=file_count,
            steam_appid=steam_appid,
            winedlloverrides=winedll,
            note=note,
            status=status_val,
            cover_ext=cover_ext,
            cover_bytes=cover_bytes,
            artwork=artwork,
        )
        with self._lock:
            now = time.monotonic()
            if (
                self._session is not None
                and self._session.state in ("pending", "accepted", "transferring", "committing")
                and now - self._session.last_activity < SESSION_IDLE_EXPIRE_SECS
            ):
                req._send(409, json.dumps({"error": "busy"}).encode(), "application/json")
                return
            if self._session is not None:
                self._session.discard_partial()
            self._session = _ActiveReceiveSession(offer=offer, last_activity=now)
        if self._on_offer is not None:
            try:
                self._on_offer(offer)
            except Exception:
                logging.exception("Game transfer offer callback failed")
        payload = json.dumps({"session_id": offer.session_id, "status": "pending"}).encode()
        req._send(200, payload, "application/json", keep_alive=True)

    def _drain_optional_empty_body(self, req: Any) -> bool:
        raw_cl = req.headers.get_all("Content-Length") or []
        if req.headers.get("Transfer-Encoding"):
            req.send_error(400)
            return False
        if not raw_cl:
            return True
        length = _strict_content_length(req.headers)
        if length is None or length > 4096:
            req.send_error(400)
            return False
        if length > 0:
            if isinstance(req.rfile, lan_sync._DeadlineReader):
                req.rfile.set_timeout(15.0)
            if len(req.rfile.read(length)) != length:
                req.send_error(400)
                return False
        return True

    def _handle_status(self, req: Any, sid: str) -> None:
        if not self._drain_optional_empty_body(req):
            return
        sess = self._verify_session(req, sid)
        if sess is None:
            req.send_error(403)
            return
        with self._lock:
            sess.last_activity = time.monotonic()
            payload = json.dumps({"status": sess.state, "reason": sess.reason, "paused": sess.paused}).encode()
            remote_pause = sess.state == "transferring" and req.path.endswith("?paused=1")
        if remote_pause:
            self._emit_progress(sess, "remote_pause")
        req._send(200, payload, "application/json", keep_alive=True)

    def _handle_manifest(self, req: Any, sid: str) -> None:
        sess = self._verify_session(req, sid)
        if sess is None:
            req.send_error(403)
            return
        data = self._read_json_body(req, MAX_GAME_MANIFEST_BYTES)
        if data is None:
            return
        with self._lock:
            if (
                self._session is not sess
                or sess.state != "accepted"
                or sess.target_library is None
                or sess.final_dir is None
            ):
                req.send_error(409)
                return
            sess.state = "preparing"
            sess.last_activity = time.monotonic()
            target_lib = sess.target_library
            final_dir = sess.final_dir
            offer = sess.offer

        def _revert_preparing() -> None:
            with self._lock:
                if self._session is sess and sess.state == "preparing":
                    sess.state = "accepted"
                    sess.last_activity = time.monotonic()

        raw_files = data.get("files")
        if not isinstance(raw_files, list) or not 1 <= len(raw_files) <= MAX_GAME_FILES:
            _revert_preparing()
            req.send_error(400)
            return
        stream_hash = data.get("stream_hash") is True

        entries: dict[str, GameFileEntry] = {}
        seen_lower: set[str] = set()
        total_bytes = 0
        try:
            for item in raw_files:
                if not isinstance(item, dict):
                    raise GameTransferError("Bad manifest item")
                rel = validate_rel_path(str(item.get("path") or "")).as_posix()
                lower = rel.casefold()
                if lower in seen_lower:
                    raise GameTransferError("Case collision")
                seen_lower.add(lower)
                size = item.get("size")
                mode = item.get("mode", 0o644)
                sha = item.get("sha256", "") if stream_hash else item.get("sha256")
                bad_sha = (
                    (not stream_hash and (not isinstance(sha, str) or not SHA256_RE.fullmatch(sha)))
                    or (
                        stream_hash
                        and sha not in ("", None)
                        and (not isinstance(sha, str) or not SHA256_RE.fullmatch(sha))
                    )
                )
                if (
                    not isinstance(size, int) or isinstance(size, bool) or size < 0
                    or not isinstance(mode, int) or isinstance(mode, bool)
                    or bad_sha
                ):
                    raise GameTransferError("Bad manifest entry fields")
                safe_mode = 0o755 if (mode & 0o111) else 0o644
                entries[rel] = GameFileEntry(rel, size, safe_mode, sha or "")
                total_bytes += size
        except GameTransferError:
            _revert_preparing()
            req.send_error(400)
            return

        if offer.exe_rel not in entries or len(entries) != offer.file_count or total_bytes != offer.total_bytes:
            _revert_preparing()
            req.send_error(400)
            return
        if final_dir.exists() or final_dir.is_symlink():
            _revert_preparing()
            req._send(409, json.dumps({"error": "already_exists"}).encode(), "application/json")
            return

        manifest_canonical = json.dumps(
            [[e.rel_path, e.size, e.sha256] for e in sorted(entries.values(), key=lambda x: x.rel_path)],
            separators=(",", ":"),
        ).encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_canonical).hexdigest()
        token = _staging_token(offer.peer_fp, entries.values())

        target_lib.games_dir.mkdir(parents=True, exist_ok=True)
        clean_orphan_staging(target_lib.games_dir, keep_token=token)
        staging = target_lib.games_dir / f"{STAGING_PREFIX}{token}"
        if staging.is_symlink():
            _revert_preparing()
            req.send_error(400)
            return
        staging.mkdir(parents=True, exist_ok=True)
        marker = staging / STAGING_MARKER
        if marker.is_symlink():
            _revert_preparing()
            req.send_error(400)
            return
        marker.write_text("home2play-lan-staging\n", encoding="utf-8")
        try:
            os.utime(staging, None)
        except OSError:
            pass

        expected_rels = set(entries.keys())
        keep_parts = _expected_part_rels(expected_rels)
        for dirpath, dirnames, filenames in os.walk(staging, topdown=False, followlinks=False):
            cur = Path(dirpath)
            for fname in filenames:
                fpath = cur / fname
                rel_s = fpath.relative_to(staging).as_posix()
                if rel_s == STAGING_MARKER:
                    continue
                if fpath.is_symlink() or (rel_s not in expected_rels and rel_s not in keep_parts):
                    fpath.unlink(missing_ok=True)
            for dname in dirnames:
                dpath = cur / dname
                if dpath.is_symlink():
                    dpath.unlink(missing_ok=True)
                else:
                    try:
                        dpath.rmdir()
                    except OSError:
                        pass

        missing: list[str] = []
        partial_offsets: dict[str, int] = {}
        prehashed_parts: dict[str, tuple[int, int, int, Any]] = {}
        staged_hashes: dict[str, str] = {}
        received_hashes: dict[str, str] = {}
        verified: dict[str, tuple[int, int, int]] = {}
        already_bytes = 0
        already_files = 0
        # Emit hashing progress when verifying existing staged files so the receiver UI
        # opens immediately instead of looking frozen on large resumes.
        staged_existing: list[tuple[str, GameFileEntry, Path, os.stat_result]] = []
        staged_parts: list[tuple[str, Path, int, os.stat_result]] = []
        staged_verify_total = 0
        for rel, entry in entries.items():
            dst = _ensure_no_symlink_components(staging, PurePosixPath(rel))
            if dst.is_file() and not dst.is_symlink():
                try:
                    st_dst = dst.lstat()
                    if st_dst.st_size == entry.size:
                        staged_existing.append((rel, entry, dst, st_dst))
                        staged_verify_total += entry.size
                        continue
                except OSError:
                    pass
            missing.append(rel)
            part = _part_path_for(dst)
            if part.is_file() and not part.is_symlink():
                try:
                    st_part = part.lstat()
                    psz = st_part.st_size
                    aligned = (psz // TRANSFER_CHUNK_BYTES) * TRANSFER_CHUNK_BYTES
                    if PERSIST_PART_MIN_BYTES <= aligned < entry.size:
                        partial_offsets[rel] = aligned
                        staged_parts.append((rel, part, aligned, st_part))
                        staged_verify_total += aligned
                        already_bytes += aligned
                    else:
                        part.unlink(missing_ok=True)
                except OSError:
                    pass

        def _is_prep_cancelled() -> bool:
            with self._lock:
                return self._session is not sess or sess.state != "preparing"

        if staged_existing or staged_parts:
            verified_so_far = 0
            last_emit = 0.0
            total_to_hash = len(staged_existing) + len(staged_parts)
            for rel, entry, dst, st_dst in staged_existing:
                if _is_prep_cancelled():
                    req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                    return
                now = time.monotonic()
                with self._lock:
                    sess.last_activity = now
                if self._on_progress is not None and (verified_so_far == 0 or (now - last_emit) >= 0.15):
                    last_emit = now
                    try:
                        self._on_progress(GameTransferProgress(
                            phase="hashing",
                            bytes_done=verified_so_far,
                            bytes_total=staged_verify_total,
                            files_done=already_files,
                            files_total=total_to_hash,
                            current_file=rel,
                            pausable=False,
                            direction="receive",
                            game_name=offer.name,
                            peer_device=offer.peer_device,
                        ))
                    except Exception:
                        pass
                try:
                    local_sha = _sha256_file(dst, cancelled=_is_prep_cancelled)
                except GameTransferCancelled:
                    req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                    return
                except OSError:
                    missing.append(rel)
                    continue
                verified_so_far += entry.size
                if not stream_hash and local_sha != entry.sha256:
                    missing.append(rel)
                    continue
                verified[rel] = (st_dst.st_ino, st_dst.st_size, st_dst.st_mtime_ns)
                if stream_hash:
                    staged_hashes[rel] = local_sha
                received_hashes[rel] = local_sha
                already_bytes += entry.size
                already_files += 1
                _part_path_for(dst).unlink(missing_ok=True)

            # Pre-hash resumable .part prefixes during /manifest (180s timeout) so the first
            # resumed PUT /file does not stall >15s hashing gigabytes on slow storage.
            for rel, part_path, aligned, st_part in staged_parts:
                if _is_prep_cancelled():
                    req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                    return
                now = time.monotonic()
                with self._lock:
                    sess.last_activity = now
                if self._on_progress is not None and (verified_so_far == 0 or (now - last_emit) >= 0.15):
                    last_emit = now
                    try:
                        self._on_progress(GameTransferProgress(
                            phase="hashing",
                            bytes_done=verified_so_far,
                            bytes_total=staged_verify_total,
                            files_done=already_files,
                            files_total=total_to_hash,
                            current_file=rel,
                            pausable=False,
                            direction="receive",
                            game_name=offer.name,
                            peer_device=offer.peer_device,
                        ))
                    except Exception:
                        pass
                try:
                    fd_p = os.open(str(part_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    with os.fdopen(fd_p, "rb") as pfh:
                        part_digest = _hash_prefix(pfh, aligned, cancelled=_is_prep_cancelled)
                    prehashed_parts[rel] = (st_part.st_ino, st_part.st_mtime_ns, aligned, part_digest)
                    verified_so_far += aligned
                except GameTransferCancelled:
                    req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                    return
                except (GameTransferError, OSError):
                    partial_offsets.pop(rel, None)
                    already_bytes = max(0, already_bytes - aligned)
                    part_path.unlink(missing_ok=True)

        needed = sum(entries[r].size - partial_offsets.get(r, 0) for r in missing)
        try:
            check_target_space(target_lib, needed)
        except GameTransferError:
            _revert_preparing()
            req._send(507, json.dumps({"error": "disk_full"}).encode(), "application/json")
            return

        with self._lock:
            if self._session is not sess or sess.state != "preparing":
                req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                return
            sess.pausable = data.get("blocks") is True
            sess.stream_hash = stream_hash
            sess.manifest_sha = manifest_sha
            sess.manifest_files = entries
            sess.verified_files = verified
            sess.received_hashes = received_hashes
            sess.received_this_session = set()
            sess.prehashed_parts = prehashed_parts
            sess.staging_dir = staging
            sess.bytes_received = already_bytes
            sess.bytes_transferred = 0
            sess.files_received = already_files
            now_done = time.monotonic()
            sess.started_at = now_done
            sess.last_activity = now_done
            sess.paused_at = 0.0
            sess.speed.reset()
            sess.state = "transferring"
        self._sync_inhibitor()
        self._emit_progress(sess, "transferring")
        payload = json.dumps({
            "missing": missing,
            "staged_hashes": staged_hashes,
            "partial_offsets": partial_offsets,
            "manifest_sha": manifest_sha,
            "stream_hash": stream_hash,
            "blocks": sess.pausable,
            "block_size": PAUSE_BLOCK_BYTES,
            "parallel": True,
            "max_parallel": PARALLEL_WORKERS,
        }).encode()
        req._send(200, payload, "application/json", keep_alive=True)

    @staticmethod
    def _drain_stream(source: Any, length: int) -> bool:
        remaining = length
        while remaining > 0:
            chunk = source.read1(min(remaining, TRANSFER_CHUNK_BYTES))
            if not chunk:
                return False
            remaining -= len(chunk)
        return True

    def _handle_file(self, req: Any, sid: str, rel_raw: str) -> None:
        sess = self._verify_session(req, sid)
        if sess is None:
            req.send_error(403)
            return
        length = _strict_content_length(req.headers)
        if length is None:
            req.send_error(400)
            return
        try:
            rel = validate_rel_path(rel_raw)
        except GameTransferError:
            req.send_error(400)
            return
        rel_str = rel.as_posix()
        with self._lock:
            if sess.state != "transferring" or sess.manifest_files is None or sess.staging_dir is None:
                req.send_error(409)
                return
            entry = sess.manifest_files.get(rel_str)
            staging = sess.staging_dir
        try:
            offset = int(req.headers.get("X-File-Offset", "0"))
        except ValueError:
            req.send_error(400)
            return
        if entry is None or offset < 0 or offset + length > entry.size or (
            (offset or length != entry.size) and (not sess.pausable or not length)
        ):
            req.send_error(400)
            return
        if sess.pausable and length > PAUSE_BLOCK_BYTES:
            req.send_error(400)
            return

        try:
            dst = _ensure_no_symlink_components(staging, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            _ensure_no_symlink_components(staging, rel)
        except (GameTransferError, OSError):
            req.send_error(400)
            return

        if isinstance(req.rfile, lan_sync._DeadlineReader):
            req.rfile.set_idle_only(GAME_TRANSFER_IDLE_SECS)

        is_whole_file = offset == 0 and length == entry.size
        block_id = (rel_str, offset, length)
        # Whole-file PUTs for distinct paths run concurrently; multi-block files stream
        # sequentially through sess.partial with digest/offset rollback on broken connections.
        duplicate_status: int | None = None
        partial = None
        resuming_part: Path | None = None
        with self._lock:
            if self._session is not sess or sess.state != "transferring":
                req.send_error(409)
                return
            if is_whole_file:
                if (
                    (not sess.stream_hash and sess.verified_files is not None and rel_str in sess.verified_files)
                    or (sess.stream_hash and rel_str in sess.received_this_session)
                ):
                    duplicate_status = 201
                elif rel_str in sess.active_files or (sess.partial is not None and sess.partial[0] == rel_str):
                    req.send_error(409)
                    return
                else:
                    sess.active_files.add(rel_str)
            else:
                if sess.pausable and sess.last_block == block_id:
                    duplicate_status = 200
                else:
                    partial = sess.partial
                    if rel_str in sess.active_files:
                        req.send_error(409)
                        return
                    if partial is None and offset > 0:
                        cand_part = _part_path_for(dst)
                        if (
                            offset >= PERSIST_PART_MIN_BYTES
                            and cand_part.is_file()
                            and not cand_part.is_symlink()
                            and cand_part.lstat().st_size >= offset
                        ):
                            resuming_part = cand_part
                        else:
                            req.send_error(409)
                            return
                    elif partial is not None and (partial[0] != rel_str or partial[2].tell() != offset):
                        req.send_error(409)
                        return
                    sess.active_files.add(rel_str)
                    sess.partial = None

        if duplicate_status is not None:
            if not self._drain_stream(req.rfile, length):
                req.close_connection = True
                req.send_error(400)
                return
            with self._lock:
                payload = json.dumps({"ok": True, "paused": sess.paused}).encode()
            req._send(duplicate_status, payload, "application/json", keep_alive=True)
            return

        handed_off = False
        tmp_path: Path | None = None
        out: Any = None
        digest_snapshot = None
        discard_part_file = False
        try:
            if partial is None:
                if resuming_part is not None:
                    tmp_path = resuming_part
                    fd_r = os.open(str(tmp_path), os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
                    st_r = os.fstat(fd_r)
                    out = os.fdopen(fd_r, "r+b")
                    with self._lock:
                        cached_part = sess.prehashed_parts.pop(rel_str, None)
                    if (
                        cached_part is not None
                        and cached_part[0] == st_r.st_ino
                        and cached_part[1] == st_r.st_mtime_ns
                        and cached_part[2] == offset
                    ):
                        digest = cached_part[3].copy()
                    else:
                        digest = _hash_prefix(out, offset, cancelled=lambda: sess.state != "transferring")
                    out.seek(offset)
                    out.truncate(offset)
                    digest_snapshot = digest.copy()
                elif not is_whole_file:
                    tmp_path = _part_path_for(dst)
                    if tmp_path.is_symlink():
                        tmp_path.unlink(missing_ok=True)
                    flags = os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(str(tmp_path), flags, 0o600)
                    out = os.fdopen(fd, "wb")
                    digest = hashlib.sha256()
                else:
                    fd, tmp_name = tempfile.mkstemp(prefix=".part-", suffix=".tmp", dir=dst.parent)
                    tmp_path = Path(tmp_name)
                    out = os.fdopen(fd, "wb")
                    digest = hashlib.sha256()
            else:
                _, tmp_path, out, digest = partial
                digest_snapshot = digest.copy()
            remaining = length
            while remaining > 0:
                with self._lock:
                    if sess.state != "transferring":
                        raise GameTransferCancelled("Cancelled")
                try:
                    chunk = req.rfile.read1(min(remaining, TRANSFER_CHUNK_BYTES))
                except OSError as exc:
                    raise GameTransferError(f"Read failed: {exc}") from exc
                if not chunk:
                    raise GameTransferError("Unexpected EOF")
                out.write(chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            out.flush()
            if offset + length < entry.size:
                with self._lock:
                    if sess.state != "transferring" or self._session is not sess:
                        raise GameTransferCancelled("Cancelled")
                    sess.partial = (rel_str, tmp_path, out, digest)
                    handed_off = True
                    sess.bytes_received += length
                    sess.bytes_transferred += length
                    sess.speed.add(length)
                    sess.current_file = rel_str
                    sess.last_activity = time.monotonic()
                    sess.last_block = block_id
                    sess.active_files.discard(rel_str)
                    check_bat = (sess.last_activity - sess.last_bat_check) >= BATTERY_CHECK_INTERVAL_SECS
                    if check_bat:
                        sess.last_bat_check = sess.last_activity
                if check_bat and is_battery_low():
                    self.set_paused(True)
                    self._emit_progress(sess, "low_battery_pause")
                else:
                    self._emit_progress(sess, "transferring")
                with self._lock:
                    payload = json.dumps({"paused": sess.paused}).encode()
                req._send(200, payload, "application/json", keep_alive=True)
                return
            out.close()
            out = None
            actual_sha = digest.hexdigest()
            if not sess.stream_hash and not hmac.compare_digest(actual_sha, entry.sha256):
                discard_part_file = True
                req._send(400, json.dumps({"error": "hash_mismatch"}).encode(), "application/json")
                return
            with self._lock:
                if sess.state != "transferring" or self._session is not sess:
                    raise GameTransferCancelled("Cancelled")
                _safe_chmod(tmp_path, entry.mode)
                _ensure_no_symlink_components(staging, rel)
                os.replace(tmp_path, dst)
                st_final = dst.lstat()
                if sess.verified_files is not None:
                    sess.verified_files[rel_str] = (st_final.st_ino, st_final.st_size, st_final.st_mtime_ns)
                sess.received_hashes[rel_str] = actual_sha
                sess.received_this_session.add(rel_str)
                sess.bytes_received += length
                sess.bytes_transferred += length
                sess.speed.add(length)
                sess.files_received += 1
                sess.current_file = rel_str
                sess.last_activity = time.monotonic()
                if not is_whole_file:
                    sess.last_block = block_id
                check_bat = (sess.last_activity - sess.last_bat_check) >= BATTERY_CHECK_INTERVAL_SECS
                if check_bat:
                    sess.last_bat_check = sess.last_activity
        except GameTransferCancelled:
            req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
            return
        except OSError as exc:
            status = 507 if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 500
            req._send(status, json.dumps({"error": "io_error"}).encode(), "application/json")
            return
        except GameTransferError:
            # Roll back partial file and rolling hash on mid-block disconnect so resume stays intact.
            if partial is not None and out is not None and tmp_path is not None and digest_snapshot is not None:
                try:
                    out.flush()
                    out.seek(offset)
                    out.truncate(offset)
                    with self._lock:
                        if self._session is sess and sess.state == "transferring":
                            sess.partial = (rel_str, tmp_path, out, digest_snapshot)
                            handed_off = True
                except OSError:
                    pass
            req.close_connection = True
            req.send_error(400)
            return
        finally:
            if not handed_off:
                with self._lock:
                    sess.active_files.discard(rel_str)
                written_pos = 0
                if out is not None:
                    try:
                        written_pos = out.tell()
                        out.flush()
                    except OSError:
                        pass
                    out.close()
                keep_part = (
                    not discard_part_file
                    and not is_whole_file
                    and tmp_path is not None
                    and tmp_path == _part_path_for(dst)
                    and written_pos >= PERSIST_PART_MIN_BYTES
                )
                if tmp_path is not None and not keep_part:
                    tmp_path.unlink(missing_ok=True)
            else:
                with self._lock:
                    sess.active_files.discard(rel_str)

        if check_bat and is_battery_low():
            self.set_paused(True)
            self._emit_progress(sess, "low_battery_pause")
        else:
            self._emit_progress(sess, "transferring")
        with self._lock:
            payload = json.dumps({"ok": True, "paused": sess.paused}).encode()
        req._send(201, payload, "application/json", keep_alive=True)

    def _handle_commit(self, req: Any, sid: str) -> None:
        raw_cl = req.headers.get_all("Content-Length") or []
        commit_body: dict[str, Any] = {}
        if raw_cl and _strict_content_length(req.headers) not in (None, 0):
            parsed = self._read_json_body(req, MAX_GAME_MANIFEST_BYTES)
            if parsed is None:
                return
            commit_body = parsed
        elif not self._drain_optional_empty_body(req):
            return
        sess = self._verify_session(req, sid)
        if sess is None:
            req.send_error(403)
            return
        with self._lock:
            # Idempotent commit: if the previous response was lost, return the same result.
            if sess.state == "committed" and sess.commit_result is not None:
                req._send(200, json.dumps(sess.commit_result).encode(), "application/json", keep_alive=True)
                return
            if (
                sess.state != "transferring"
                or sess.active_files or sess.partial is not None
                or sess.manifest_files is None
                or sess.staging_dir is None
                or sess.final_dir is None
                or sess.target_library is None
            ):
                req.send_error(409)
                return
            sess.state = "committing"
            sess.last_activity = time.monotonic()
            entries = dict(sess.manifest_files)
            verified = dict(sess.verified_files or {})
            received_hashes = dict(sess.received_hashes)
            stream_hash = sess.stream_hash
            staging = sess.staging_dir
            final_dir = sess.final_dir
            target_lib = sess.target_library
            offer = sess.offer
            target_mode = sess.target_mode

        client_hashes: dict[str, str] = {}
        if stream_hash:
            raw_h = commit_body.get("hashes")
            if not isinstance(raw_h, dict) or set(raw_h.keys()) != set(entries.keys()):
                with self._lock:
                    sess.state = "transferring"
                req._send(400, json.dumps({"error": "incomplete"}).encode(), "application/json")
                return
            for k, v in raw_h.items():
                if not isinstance(v, str) or not SHA256_RE.fullmatch(v):
                    with self._lock:
                        sess.state = "transferring"
                    req._send(400, json.dumps({"error": "bad_hash"}).encode(), "application/json")
                    return
                client_hashes[k] = v

        self._emit_progress(sess, "committing")
        # Verify every expected file in staging (no symlinks, exact size; re-hash if inode/mtime changed).
        mismatched_rels: list[str] = []
        for rel, entry in entries.items():
            try:
                p = _ensure_no_symlink_components(staging, PurePosixPath(rel))
                st = p.lstat()
                identity = (st.st_ino, st.st_size, st.st_mtime_ns)
                expected_sha = client_hashes[rel] if stream_hash else entry.sha256
                have_sha = received_hashes.get(rel, "") if verified.get(rel) == identity else ""
                if not have_sha:
                    have_sha = _sha256_file(p)
            except (GameTransferError, OSError):
                with self._lock:
                    sess.state = "transferring"
                req._send(400, json.dumps({"error": "incomplete"}).encode(), "application/json")
                return
            if (
                stat.S_ISLNK(st.st_mode)
                or not stat.S_ISREG(st.st_mode)
                or st.st_size != entry.size
                or not hmac.compare_digest(have_sha, expected_sha)
            ):
                if stream_hash:
                    mismatched_rels.append(rel)
                else:
                    with self._lock:
                        sess.state = "transferring"
                    req._send(400, json.dumps({"error": "incomplete"}).encode(), "application/json")
                    return
        if mismatched_rels:
            with self._lock:
                sess.state = "transferring"
                for mrel in mismatched_rels:
                    sess.received_this_session.discard(mrel)
                    if sess.verified_files is not None:
                        sess.verified_files.pop(mrel, None)
                    sess.received_hashes.pop(mrel, None)
            req._send(
                400,
                json.dumps({"error": "hash_mismatch", "mismatched": mismatched_rels[:200]}).encode(),
                "application/json",
            )
            return

        if final_dir.exists() or final_dir.is_symlink():
            with self._lock:
                sess.state = "declined"
                sess.reason = "already_exists"
            self._sync_inhibitor()
            req._send(409, json.dumps({"error": "already_exists"}).encode(), "application/json")
            return

        (staging / STAGING_MARKER).unlink(missing_ok=True)
        op_id = new_uid()
        jpath = journal_dir("lan_transfer") / f"{op_id}.json"
        write_journal(
            jpath,
            {
                "type": "lan_transfer",
                "op_id": op_id,
                "name": offer.name,
                "staging": str(staging),
                "staging_id": path_identity(staging),
                "final_dir": str(final_dir),
            },
            "moving",
        )
        moved = False
        try:
            os.replace(staging, final_dir)
            moved = True
            exe_path = final_dir / PurePosixPath(offer.exe_rel)
            cleaned_overrides = _strip_received_optiscaler(exe_path, offer.winedlloverrides)
            installed = install_standalone_game(
                offer.name,
                exe_path,
                final_dir,
                steam_appid=offer.steam_appid,
                winedlloverrides=cleaned_overrides,
                keep_in_place=True,
                library=target_lib,
                uid=new_uid(),
                source={"kind": "lan_transfer", "origin": offer.peer_device},
            )
            jpath.unlink(missing_ok=True)
        except Exception:
            logging.exception("Failed to commit received game %s", offer.name)
            rolled_back = False
            if moved and final_dir.is_dir() and not staging.exists():
                try:
                    os.replace(final_dir, staging)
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
            with self._lock:
                sess.state = "cancelled"
                sess.reason = "commit_failed"
            self._sync_inhibitor()
            req._send(500, json.dumps({"error": "commit_failed"}).encode(), "application/json")
            return

        result = {"ok": True, "installed_dir": str(final_dir), "steam_pending": False}
        with self._lock:
            sess.state = "committed"
            sess.commit_result = result
        self._sync_inhibitor()
        req._send(200, json.dumps(result).encode(), "application/json", keep_alive=True)
        self._emit_progress(sess, "done")
        if self._on_committed is not None:
            try:
                self._on_committed(installed, offer, target_mode)
            except Exception:
                logging.exception("Post-commit callback failed for %s", offer.name)

    def _find_catalog_game(self, uid: str) -> StandaloneGame | None:
        if self._catalog_provider is None or not uid:
            return None
        for game in self._catalog_provider():
            if game.uid == uid:
                return game
        return None

    def _handle_catalog(self, req: Any) -> None:
        if not self._drain_optional_empty_body(req):
            return
        if self._catalog_provider is None:
            req.send_error(404)
            return
        items: list[dict[str, Any]] = []
        for game in self._catalog_provider():
            if not game.uid or not game.game_dir.is_dir():
                continue
            try:
                cnt, sz = quick_game_size(game)
            except GameTransferError:
                continue
            items.append({
                "uid": game.uid,
                "name": game.name,
                "steam_appid": game.steam_appid,
                "total_bytes": sz,
                "file_count": cnt,
            })
        catalog: dict[str, Any] = {"games": items}
        # Only the paired peer gets the free byte count, never paths or volume names.
        try:
            space = destination_space(default_receive_library())
            if space.free is not None:
                catalog["free_bytes"] = space.free
            if space.internal_low:
                catalog["internal_low"] = True
        except OSError:
            pass
        payload = json.dumps(catalog).encode("utf-8")
        req._send(200, payload, "application/json", keep_alive=True)

    def _verify_pull_session(self, req: Any, sid: str) -> _ActivePullSession | None:
        peer_id = getattr(req, "_peer_quota_key", "")
        peer_fp = getattr(req, "_peer_fingerprint", "")
        with self._lock:
            pull = self._pull
            if pull is None or not _eq_const(pull.session_id, sid):
                return None
            if pull.peer_id != peer_id or not hmac.compare_digest(pull.peer_fp, peer_fp):
                return None
            return pull

    def _handle_pull_offer(self, req: Any) -> None:
        data = self._read_json_body(req, 4096)
        if data is None:
            return
        uid = str(data.get("uid") or "").strip()
        game = self._find_catalog_game(uid)
        if game is None:
            req.send_error(404)
            return
        try:
            file_count, total_bytes = quick_game_size(game)
        except GameTransferError:
            req.send_error(500)
            return
        sid = secrets.token_hex(16)
        peer_id = getattr(req, "_peer_quota_key", "")
        peer_device = getattr(req, "_peer_name", "")
        peer_fp = getattr(req, "_peer_fingerprint", "")
        now = time.monotonic()
        with self._lock:
            approved_until = self._approved_pull_peers.get(peer_id, 0.0)
            pre_approved = approved_until > now
            if approved_until and not pre_approved:
                self._approved_pull_peers.pop(peer_id, None)
            need_approval = self._on_pull_request is not None and not pre_approved
            if (
                self._pull is not None
                and self._pull.state in ("pending", "accepted", "transferring")
                and not self._pull.cancelled
                and now - self._pull.last_activity < SESSION_IDLE_EXPIRE_SECS
            ):
                req._send(409, json.dumps({"error": "busy"}).encode(), "application/json")
                return
            pull = _ActivePullSession(
                session_id=sid,
                peer_id=peer_id,
                peer_fp=peer_fp,
                uid=game.uid,
                game_name=game.name,
                peer_device=peer_device,
                total_bytes=total_bytes,
                file_count=file_count,
                state="pending" if need_approval else "accepted",
                started_at=now,
                last_activity=now,
            )
            self._pull = pull
        if need_approval and self._on_pull_request is not None:
            try:
                self._on_pull_request(GamePullRequest(
                    session_id=sid,
                    peer_id=peer_id,
                    peer_device=peer_device,
                    peer_fp=peer_fp,
                    uid=game.uid,
                    game_name=game.name,
                    total_bytes=total_bytes,
                    file_count=file_count,
                ))
            except Exception:
                logging.exception("Game pull request callback failed")
        payload = json.dumps({"session_id": sid, "status": pull.state}).encode("utf-8")
        req._send(200, payload, "application/json", keep_alive=True)

    def _handle_pull_status(self, req: Any, sid: str) -> None:
        if not self._drain_optional_empty_body(req):
            return
        pull = self._verify_pull_session(req, sid)
        if pull is None:
            req.send_error(403)
            return
        with self._lock:
            pull.last_activity = time.monotonic()
            payload = json.dumps({
                "status": pull.state,
                "reason": pull.reason,
                "paused": pull.paused,
            }).encode("utf-8")
            remote_pause = pull.state == "transferring" and req.path.endswith("?paused=1")
        if remote_pause:
            self._emit_pull_progress(pull, "remote_pause", force=True)
        req._send(200, payload, "application/json", keep_alive=True)

    def _handle_pull_cancel(self, req: Any, sid: str) -> None:
        if not self._drain_optional_empty_body(req):
            return
        pull = self._verify_pull_session(req, sid)
        if pull is None:
            req.send_error(403)
            return
        with self._lock:
            if pull.state != "done":
                pull.state = "cancelled"
                pull.reason = "cancelled"
                pull.cancelled = True
        self._sync_inhibitor()
        self._emit_pull_progress(pull, "cancelled", force=True)
        req._send(200, b'{"ok":true}', "application/json")

    def _handle_pull_manifest(self, req: Any) -> None:
        data = self._read_json_body(req, 4096)
        if data is None:
            return
        uid = str(data.get("uid") or "").strip()
        sid = str(data.get("session_id") or "").strip()
        stream_hash = data.get("stream_hash") is True
        game = self._find_catalog_game(uid)
        if game is None:
            req.send_error(404)
            return
        now_pre = time.monotonic()
        prep_pull: _ActivePullSession
        created_inline = False
        if self._on_pull_request is not None:
            if not sid or not SESSION_ID_RE.fullmatch(sid):
                req.send_error(403)
                return
            with self._lock:
                existing = self._pull
                if (
                    existing is None
                    or not _eq_const(existing.session_id, sid)
                    or existing.peer_id != getattr(req, "_peer_quota_key", "")
                    or not hmac.compare_digest(existing.peer_fp, getattr(req, "_peer_fingerprint", ""))
                    or existing.uid != game.uid
                    or existing.state != "accepted"
                    or existing.cancelled
                ):
                    req.send_error(403)
                    return
                existing.state = "preparing"
                existing.last_activity = now_pre
                prep_pull = existing
        else:
            with self._lock:
                if (
                    self._pull is not None
                    and self._pull.state in ("pending", "accepted", "preparing", "transferring")
                    and not self._pull.cancelled
                    and now_pre - self._pull.last_activity < SESSION_IDLE_EXPIRE_SECS
                    and not (sid and _eq_const(self._pull.session_id, sid) and self._pull.state == "accepted")
                ):
                    req._send(409, json.dumps({"error": "busy"}).encode(), "application/json")
                    return
                if sid and self._pull is not None and _eq_const(self._pull.session_id, sid):
                    prep_pull = self._pull
                    prep_pull.state = "preparing"
                    prep_pull.last_activity = now_pre
                else:
                    prep_pull = _ActivePullSession(
                        session_id=sid or secrets.token_hex(16),
                        peer_id=getattr(req, "_peer_quota_key", ""),
                        peer_fp=getattr(req, "_peer_fingerprint", ""),
                        uid=game.uid,
                        game_name=game.name,
                        peer_device=getattr(req, "_peer_name", ""),
                        total_bytes=0,
                        file_count=0,
                        state="preparing",
                        started_at=now_pre,
                        last_activity=now_pre,
                    )
                    self._pull = prep_pull
                    created_inline = True

        def _is_pull_cancelled() -> bool:
            with self._lock:
                return self._pull is not prep_pull or prep_pull.cancelled or prep_pull.state != "preparing"

        try:
            if stream_hash:
                entries, total_bytes = scan_game_files_fast(game, cancelled=_is_pull_cancelled)
            else:
                entries, total_bytes = scan_game_files(game, cancelled=_is_pull_cancelled)
            exe_rel = game.exe_path.resolve().relative_to(game.game_dir.resolve()).as_posix()
        except GameTransferCancelled:
            req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
            return
        except (GameTransferError, OSError, ValueError):
            with self._lock:
                if self._pull is prep_pull and prep_pull.state == "preparing":
                    prep_pull.state = "cancelled" if created_inline else "accepted"
            req.send_error(500)
            return
        now = time.monotonic()
        with self._lock:
            if self._pull is not prep_pull or prep_pull.cancelled or prep_pull.state != "preparing":
                req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                return
            pull = prep_pull
            pull.total_bytes = total_bytes
            pull.file_count = len(entries)
            pull.started_at = now
            pull.last_activity = now
            pull.state = "transferring"
        self._sync_inhibitor()
        self._emit_pull_progress(pull, "transferring", force=True)

        note, status_val = self._extras_provider(game) if self._extras_provider is not None else ("", "")
        art_map: dict[str, dict[str, str]] = {}
        if self._artwork_provider is not None:
            try:
                for suffix, art_path in self._artwork_provider(game).items():
                    if suffix not in ALLOWED_ART_SUFFIXES or not art_path.is_file() or art_path.is_symlink():
                        continue
                    ext = art_path.suffix.lower()
                    if ext in ALLOWED_COVER_EXTS and art_path.stat().st_size <= MAX_COVER_BYTES:
                        art_map[suffix] = {
                            "ext": ext,
                            "b64": base64.b64encode(art_path.read_bytes()).decode("ascii"),
                        }
            except OSError:
                pass
        files_payload = (
            [{"path": e.rel_path, "size": e.size, "mode": e.mode} for e in entries]
            if stream_hash
            else [{"path": e.rel_path, "size": e.size, "mode": e.mode, "sha256": e.sha256} for e in entries]
        )
        payload = json.dumps({
            "uid": game.uid,
            "name": game.name,
            "exe": exe_rel,
            "total_bytes": total_bytes,
            "file_count": len(entries),
            "steam_appid": game.steam_appid,
            "winedlloverrides": game.winedlloverrides,
            "note": note,
            "status": status_val,
            "artwork": art_map,
            "stream_hash": stream_hash,
            "blocks": True,
            "block_size": PAUSE_BLOCK_BYTES,
            "files": files_payload,
        }).encode("utf-8")
        req._send(200, payload, "application/json", keep_alive=True)

    def _handle_pull_verify(self, req: Any) -> None:
        data = self._read_json_body(req, MAX_GAME_MANIFEST_BYTES)
        if data is None:
            return
        uid = str(data.get("uid") or "").strip()
        sid = str(data.get("session_id") or "").strip()
        finalize = data.get("finalize", True) is not False
        raw_hashes = data.get("hashes")
        if not uid or not isinstance(raw_hashes, dict) or not raw_hashes or len(raw_hashes) > MAX_GAME_FILES:
            req.send_error(400)
            return
        game = self._find_catalog_game(uid)
        if game is None:
            req.send_error(404)
            return
        if self._on_pull_request is not None or sid:
            if not sid or not SESSION_ID_RE.fullmatch(sid):
                req.send_error(403)
                return
            pull = self._verify_pull_session(req, sid)
            if pull is None or pull.uid != uid or pull.state != "transferring":
                req.send_error(403)
                return
        else:
            with self._lock:
                pull = self._pull if (self._pull is not None and self._pull.uid == uid) else None
        root = game.game_dir.resolve()
        with self._lock:
            if pull is not None and pull.cancelled:
                req._send(409, json.dumps({"ok": False, "error": "cancelled"}).encode(), "application/json")
                return
            cached = dict(pull.sent_hashes) if pull is not None else {}

        mismatched: list[str] = []
        skipped_resume_bytes = 0
        skipped_resume_files = 0
        for raw_rel, client_sha in raw_hashes.items():
            if not isinstance(raw_rel, str) or not isinstance(client_sha, str) or not SHA256_RE.fullmatch(client_sha):
                req.send_error(400)
                return
            try:
                rel = validate_rel_path(raw_rel)
                fpath = _ensure_no_symlink_components(root, rel)
                st = fpath.lstat()
            except (GameTransferError, OSError):
                mismatched.append(raw_rel)
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                mismatched.append(raw_rel)
                continue
            rel_str = rel.as_posix()
            hit = cached.get(rel_str)
            if hit is not None and hit[0] == st.st_size and hit[1] == st.st_mtime_ns:
                expected_sha = hit[2]
            else:
                try:
                    expected_sha = _sha256_file(fpath)
                except OSError:
                    mismatched.append(rel_str)
                    continue
            if not hmac.compare_digest(expected_sha, client_sha):
                mismatched.append(rel_str)
            elif not finalize and pull is not None:
                with self._lock:
                    if rel_str not in pull.counted_resume:
                        pull.counted_resume.add(rel_str)
                        skipped_resume_bytes += st.st_size
                        skipped_resume_files += 1

        if not finalize and pull is not None and (skipped_resume_bytes or skipped_resume_files):
            with self._lock:
                pull.bytes_done += skipped_resume_bytes
                pull.files_done += skipped_resume_files
                pull.last_activity = time.monotonic()
            self._emit_pull_progress(pull, "transferring", force=True)

        ok = not mismatched
        if ok and finalize and pull is not None:
            with self._lock:
                pull.bytes_done = pull.total_bytes
                pull.files_done = pull.file_count
                pull.state = "done"
            self._sync_inhibitor()
            self._emit_pull_progress(pull, "done", force=True)
        payload = json.dumps({"ok": ok, "mismatched": mismatched[:200]}).encode("utf-8")
        req._send(200, payload, "application/json", keep_alive=True)

    def _handle_pull_file(self, req: Any, uid: str, rel_raw: str, sid: str = "") -> None:
        if not self._drain_optional_empty_body(req):
            return
        try:
            req.connection.settimeout(GAME_TRANSFER_IDLE_SECS)
        except (AttributeError, OSError):
            pass
        raw_offset = req.headers.get("X-File-Offset")
        raw_block_len = req.headers.get("X-Block-Length")
        is_ranged = raw_offset is not None or raw_block_len is not None
        try:
            req_offset = int(raw_offset or "0") if is_ranged else 0
            req_block_len = int(raw_block_len) if raw_block_len is not None else -1
        except ValueError:
            req.send_error(400)
            return
        if is_ranged and (req_offset < 0 or req_block_len <= 0 or req_block_len > PAUSE_BLOCK_BYTES):
            req.send_error(400)
            return
        game = self._find_catalog_game(uid)
        if game is None:
            req.send_error(404)
            return
        if self._on_pull_request is not None or sid:
            if not sid or not SESSION_ID_RE.fullmatch(sid):
                req.send_error(403)
                return
            pull = self._verify_pull_session(req, sid)
            if pull is None or pull.uid != uid or pull.state != "transferring":
                req.send_error(403)
                return
            with self._lock:
                if pull.cancelled:
                    req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                    return
        else:
            with self._lock:
                pull = self._pull if (self._pull is not None and self._pull.uid == uid) else None
                if pull is not None and pull.cancelled:
                    req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
                    return
        dir_fd: int | None = None
        fd: int | None = None
        try:
            rel = validate_rel_path(rel_raw)
            rel_str = rel.as_posix()
            root = game.game_dir.resolve()
            o_nofollow = getattr(os, "O_NOFOLLOW", 0)
            o_dir = getattr(os, "O_DIRECTORY", 0)
            dir_fd = os.open(str(root), os.O_RDONLY | o_dir | o_nofollow)
            for part in rel.parts[:-1]:
                next_fd = os.open(part, os.O_RDONLY | o_dir | o_nofollow, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            fd = os.open(rel.parts[-1], os.O_RDONLY | o_nofollow, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = None
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                os.close(fd)
                fd = None
                req.send_error(404)
                return
        except (GameTransferError, OSError):
            if fd is not None:
                os.close(fd)
            if dir_fd is not None:
                os.close(dir_fd)
            req.send_error(404)
            return
        try:
            with os.fdopen(fd, "rb") as fh:
                file_size = st.st_size
                if is_ranged:
                    if req_offset + req_block_len > file_size:
                        req.send_error(400)
                        return
                    fh.seek(req_offset)
                    send_size = req_block_len
                else:
                    send_size = file_size

                digest: Any = None
                digest_rollback: tuple[int, Any] | None = None
                track_rolling = False
                if not is_ranged:
                    digest = hashlib.sha256()
                    track_rolling = True
                elif pull is not None:
                    with self._lock:
                        prev = pull.partial_hashes.pop(rel_str, None)
                        if req_offset > 0 and prev is None and rel_str not in pull.counted_resume:
                            pull.counted_resume.add(rel_str)
                            pull.bytes_done += req_offset
                    if req_offset == 0:
                        digest = hashlib.sha256()
                        digest_rollback = (0, digest.copy())
                        track_rolling = True
                    elif prev is not None and prev[0] == req_offset:
                        digest_rollback = (req_offset, prev[1].copy())
                        digest = prev[1]
                        track_rolling = True

                req.send_response(200)
                req.send_header("Content-Type", "application/octet-stream")
                req.send_header("Content-Length", str(send_size))
                if pull is not None and pull.paused:
                    req.send_header("X-Transfer-Paused", "1")
                req.send_header("Connection", "keep-alive")
                req.end_headers()
                remaining = send_size
                while remaining > 0:
                    if pull is not None:
                        with self._lock:
                            if pull.cancelled:
                                req.close_connection = True
                                return
                    chunk = fh.read(min(remaining, TRANSFER_CHUNK_BYTES))
                    if not chunk:
                        break
                    req.wfile.write(chunk)
                    if track_rolling and digest is not None:
                        digest.update(chunk)
                    remaining -= len(chunk)
                    if pull is not None:
                        now = time.monotonic()
                        with self._lock:
                            pull.bytes_done += len(chunk)
                            pull.bytes_sent += len(chunk)
                            pull.speed.add(len(chunk), now)
                            pull.current_file = rel_str
                            pull.last_activity = now
                            check_bat = (now - pull.last_bat_check) >= BATTERY_CHECK_INTERVAL_SECS
                            if check_bat:
                                pull.last_bat_check = now
                        if check_bat and is_battery_low():
                            self.set_paused(True)
                            self._emit_pull_progress(pull, "low_battery_pause", force=True)
                        else:
                            self._emit_pull_progress(pull, "transferring")
                req.wfile.flush()
            if remaining > 0:
                req.close_connection = True
            if pull is not None and remaining == 0:
                end_pos = req_offset + send_size if is_ranged else file_size
                with self._lock:
                    if track_rolling and digest is not None:
                        if end_pos == file_size:
                            pull.sent_hashes[rel_str] = (st.st_size, st.st_mtime_ns, digest.hexdigest())
                        else:
                            pull.partial_hashes[rel_str] = (end_pos, digest)
                    if end_pos == file_size:
                        pull.files_done += 1
                        pull.files_sent += 1
                    pull.last_activity = time.monotonic()
                self._emit_pull_progress(pull, "transferring")
        except OSError:
            req.close_connection = True
            if pull is not None:
                with self._lock:
                    if digest_rollback is not None and rel_str not in pull.partial_hashes:
                        pull.partial_hashes[rel_str] = digest_rollback
                    pull.last_activity = time.monotonic()

    def _handle_cancel(self, req: Any, sid: str) -> None:
        if not self._drain_optional_empty_body(req):
            return
        sess = self._verify_session(req, sid)
        if sess is None:
            req.send_error(403)
            return
        with self._lock:
            if sess.state != "committed":
                sess.state = "cancelled"
                sess.reason = "cancelled"
                sess.discard_partial(keep_large=True)
        self._sync_inhibitor()
        self._emit_progress(sess, "cancelled")
        req._send(200, b'{"ok":true}', "application/json")


class _PinnedKeepAliveClient:
    """Persistent HTTPS (TLS 1.3 mTLS + cert pin) client with automatic reconnect."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        context: ssl.SSLContext,
        peer_id: str,
        expected_fp: str,
    ) -> None:
        self.host = host
        self.port = port
        self.context = context
        self.peer_id = peer_id
        self.expected_fp = expected_fp
        self._conn: http.client.HTTPSConnection | None = None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _ensure_connected(self, timeout: float, *, connect_timeout: float | None = None) -> http.client.HTTPSConnection:
        if self._conn is not None and self._conn.sock is not None:
            self._conn.sock.settimeout(timeout)
            return self._conn
        self.close()
        conn = http.client.HTTPSConnection(
            self.host, self.port, context=self.context, timeout=connect_timeout or timeout,
        )
        try:
            conn.connect()
        except ConnectionRefusedError as exc:
            raise GameTransferError(
                tr("game_transfer.err_not_listening", address=lan_sync.format_address(self.host, self.port))
            ) from exc
        except OSError as exc:
            raise GameTransferError(
                tr("lan_sync.err.connect", host=self.host, port=self.port, detail=exc)
            ) from exc
        sock = conn.sock
        if sock is None:
            conn.close()
            raise GameTransferError(tr("lan_sync.err.tls_failed"))
        peer_der = sock.getpeercert(binary_form=True)
        if not peer_der:
            conn.close()
            raise GameTransferError(tr("lan_sync.err.no_peer_cert"))
        peer_fp = hashlib.sha256(peer_der).hexdigest()
        if not hmac.compare_digest(peer_fp, self.expected_fp):
            conn.close()
            raise GameTransferError(tr("lan_sync.err.tls_fp_mismatch"))
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sock.settimeout(timeout)
        self._conn = conn
        return conn

    @staticmethod
    def _read_chunk_interruptible(
        resp: http.client.HTTPResponse,
        sock: Any,
        nbytes: int,
        cancelled: Callable[[], bool] | None,
    ) -> bytes:
        """Read up to *nbytes* in short socket slices so Cancel and silent Wi-Fi drops respond quickly."""
        if sock is not None:
            try:
                sock.settimeout(TRANSFER_POLL_SLICE_SECS)
            except OSError:
                pass
        deadline = time.monotonic() + TRANSFER_SOCKET_IDLE_SECS
        while True:
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            try:
                return resp.read(nbytes)
            except TimeoutError as exc:
                if cancelled is not None and cancelled():
                    raise GameTransferCancelled("Transfer cancelled") from exc
                if time.monotonic() >= deadline:
                    raise _TransientTransferError("Transfer timed out") from exc

    def json_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        cancelled: Callable[[], bool] | None = None,
        retry: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            conn = self._ensure_connected(timeout, connect_timeout=min(timeout, TRANSFER_CONNECT_TIMEOUT_SECS))
            headers = {
                "X-home2play-Protocol": lan_sync.PROTO_VERSION,
                "X-Peer-Id": self.peer_id,
                "Connection": "keep-alive",
            }
            if payload is not None:
                headers["Content-Type"] = "application/json"
                headers["Content-Length"] = str(len(body))
            try:
                conn.request(method, path, body=body if payload is not None else None, headers=headers)
                if cancelled is not None and conn.sock is not None:
                    deadline = time.monotonic() + timeout
                    while True:
                        if cancelled():
                            self.close()
                            raise GameTransferCancelled("Transfer cancelled")
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError("Request timed out")
                        # Wait for server response bytes via select without calling getresponse() twice.
                        if getattr(conn.sock, "pending", lambda: 0)():
                            break
                        ready, _, _ = select.select([conn.sock], [], [], min(TRANSFER_POLL_SLICE_SECS, rem))
                        if ready:
                            break
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                resp = conn.getresponse()
                raw = resp.read(MAX_GAME_MANIFEST_BYTES)
                status = resp.status
                if resp.will_close:
                    self.close()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return status, parsed if isinstance(parsed, dict) else {}
            except GameTransferCancelled:
                raise
            except TimeoutError:
                self.close()
                raise
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt >= attempts - 1:
                    raise
            except ValueError:
                self.close()
                return 500, {}
        raise GameTransferError("Connection failed")

    def put_file(
        self,
        path: str,
        file_path: Path,
        size: int,
        *,
        cancelled: Callable[[], bool] | None = None,
        offset: int = 0,
        on_chunk: Callable[[int], None] | None = None,
        on_retry: Callable[[], None] | None = None,
        file_obj: Any | None = None,
        digest_box: list[Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        reported = 0
        digest_snap = digest_box[0].copy() if (digest_box is not None and digest_box[0] is not None) else None
        max_attempts = len(RETRY_BACKOFF_SECS) + 1
        for attempt in range(max_attempts):
            cur_digest = digest_snap.copy() if digest_snap is not None else None
            try:
                conn = self._ensure_connected(
                    TRANSFER_SOCKET_IDLE_SECS, connect_timeout=TRANSFER_CONNECT_TIMEOUT_SECS,
                )
                conn.putrequest("PUT", path)
                conn.putheader("X-home2play-Protocol", lan_sync.PROTO_VERSION)
                conn.putheader("X-Peer-Id", self.peer_id)
                conn.putheader("Content-Length", str(size))
                if offset:
                    conn.putheader("X-File-Offset", str(offset))
                conn.putheader("Connection", "keep-alive")
                conn.endheaders()
                if conn.sock is not None:
                    conn.sock.settimeout(TRANSFER_SOCKET_IDLE_SECS)
                remaining = size
                if file_obj is not None:
                    fh = file_obj
                    close_fh = False
                else:
                    fd = os.open(str(file_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    fh = os.fdopen(fd, "rb")
                    close_fh = True
                try:
                    fh.seek(offset)
                    while remaining > 0:
                        if cancelled is not None and cancelled():
                            self.close()
                            raise GameTransferCancelled("Transfer cancelled")
                        chunk = fh.read(min(remaining, TRANSFER_CHUNK_BYTES))
                        if not chunk:
                            self.close()
                            raise GameTransferError("File shrank during transfer")
                        conn.send(chunk)
                        if cur_digest is not None:
                            cur_digest.update(chunk)
                        remaining -= len(chunk)
                        if on_chunk is not None and size - remaining > reported:
                            on_chunk(size - remaining - reported)
                            reported = size - remaining
                finally:
                    if close_fh:
                        fh.close()
                resp = conn.getresponse()
                raw = resp.read(65536)
                status = resp.status
                if resp.will_close:
                    self.close()
                if digest_box is not None and cur_digest is not None and status in (200, 201):
                    digest_box[0] = cur_digest
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return status, parsed if isinstance(parsed, dict) else {}
            except GameTransferCancelled:
                raise
            except (http.client.HTTPException, OSError, _TransientTransferError):
                self.close()
                if attempt >= max_attempts - 1:
                    raise
                if on_retry is not None:
                    on_retry()
                _sleep_interruptible(RETRY_BACKOFF_SECS[attempt], cancelled)
            except ValueError:
                self.close()
                return 500, {}
        raise GameTransferError("Upload failed")

    def get_file_to_path(
        self,
        path: str,
        dst: Path,
        expected_size: int,
        expected_sha256: str,
        mode: int,
        *,
        cancelled: Callable[[], bool] | None = None,
        on_chunk: Callable[[int], None] | None = None,
        on_remote_paused: Callable[[bool], None] | None = None,
        on_retry: Callable[[], None] | None = None,
    ) -> str:
        dst.parent.mkdir(parents=True, exist_ok=True)
        reported = 0
        max_attempts = len(RETRY_BACKOFF_SECS) + 1
        for attempt in range(max_attempts):
            tmp_path: Path | None = None
            out = None
            try:
                conn = self._ensure_connected(
                    TRANSFER_SOCKET_IDLE_SECS, connect_timeout=TRANSFER_CONNECT_TIMEOUT_SECS,
                )
                conn.request(
                    "GET",
                    path,
                    headers={
                        "X-home2play-Protocol": lan_sync.PROTO_VERSION,
                        "X-Peer-Id": self.peer_id,
                        "Connection": "keep-alive",
                    },
                )
                resp = conn.getresponse()
                if resp.status == 409:
                    resp.read(4096)
                    if resp.will_close:
                        self.close()
                    raise GameTransferCancelled("Transfer cancelled by peer")
                if resp.status != 200:
                    resp.read(4096)
                    if resp.will_close:
                        self.close()
                    raise GameTransferError(f"Download failed (HTTP {resp.status})")
                cl = _strict_content_length(resp.headers)
                if cl is None or cl != expected_size:
                    self.close()
                    raise GameTransferError("Unexpected file size from peer")
                if on_remote_paused is not None and resp.headers.get("X-Transfer-Paused") == "1":
                    on_remote_paused(True)
                fd, tmp_name = tempfile.mkstemp(prefix=".part-", suffix=".tmp", dir=dst.parent)
                tmp_path = Path(tmp_name)
                out = os.fdopen(fd, "wb")
                digest = hashlib.sha256()
                remaining = expected_size
                while remaining > 0:
                    chunk = self._read_chunk_interruptible(
                        resp, conn.sock, min(remaining, TRANSFER_CHUNK_BYTES), cancelled,
                    )
                    if not chunk:
                        self.close()
                        raise _TransientTransferError("Unexpected EOF during download")
                    out.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                    got = expected_size - remaining
                    if on_chunk is not None and got > reported:
                        on_chunk(got - reported)
                        reported = got
                out.flush()
                out.close()
                out = None
                if resp.will_close:
                    self.close()
                actual_sha = digest.hexdigest()
                if expected_sha256 and not hmac.compare_digest(actual_sha, expected_sha256):
                    raise GameTransferError("Downloaded file hash mismatch")
                _safe_chmod(tmp_path, mode)
                os.replace(tmp_path, dst)
                tmp_path = None
                return actual_sha
            except GameTransferCancelled:
                self.close()
                raise
            except (http.client.HTTPException, OSError, _TransientTransferError):
                self.close()
                if attempt >= max_attempts - 1:
                    raise
                if on_retry is not None:
                    on_retry()
                _sleep_interruptible(RETRY_BACKOFF_SECS[attempt], cancelled)
            finally:
                if out is not None:
                    out.close()
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
        raise GameTransferError("Download failed")

    def get_file_blocks_to_path(
        self,
        path: str,
        dst: Path,
        expected_size: int,
        expected_sha256: str,
        mode: int,
        block_size: int,
        *,
        cancelled: Callable[[], bool] | None = None,
        on_chunk: Callable[[int], None] | None = None,
        on_resumed: Callable[[int], None] | None = None,
        before_block: Callable[[bool], None] | None = None,
        on_retry: Callable[[], None] | None = None,
    ) -> tuple[str, bool]:
        """Download a large file in resumable/pausable blocks using X-File-Offset/X-Block-Length.

        Returns ``(sha256_hex, resumed_from_part)``. Keeps the deterministic ``.part`` file on
        disk when cancelled or disconnected after >= PERSIST_PART_MIN_BYTES so a later attempt
        resumes without re-downloading gigabytes of a large archive.
        """
        dst.parent.mkdir(parents=True, exist_ok=True)
        part_path = _part_path_for(dst)
        if part_path.is_symlink():
            part_path.unlink(missing_ok=True)
        start_offset = 0
        resumed = False
        if part_path.is_file():
            try:
                existing_sz = part_path.lstat().st_size
                aligned = (existing_sz // TRANSFER_CHUNK_BYTES) * TRANSFER_CHUNK_BYTES
                if PERSIST_PART_MIN_BYTES <= aligned < expected_size:
                    start_offset = aligned
            except OSError:
                start_offset = 0
        out: Any = None
        if start_offset > 0:
            out = part_path.open("r+b")
            digest = _hash_prefix(out, start_offset, cancelled=cancelled)
            out.seek(start_offset)
            out.truncate(start_offset)
            resumed = True
            if on_resumed is not None:
                on_resumed(start_offset)
        else:
            fd = os.open(
                str(part_path),
                os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            out = os.fdopen(fd, "wb")
            digest = hashlib.sha256()

        tmp_path: Path | None = part_path
        discard_part = False
        max_attempts = len(RETRY_BACKOFF_SECS) + 1
        offset = start_offset
        try:
            remote_paused = False
            while offset < expected_size:
                if before_block is not None:
                    before_block(remote_paused)
                    remote_paused = False
                want = min(block_size, expected_size - offset)
                digest_snap = digest.copy()
                reported = 0
                for attempt in range(max_attempts):
                    try:
                        conn = self._ensure_connected(
                            TRANSFER_SOCKET_IDLE_SECS, connect_timeout=TRANSFER_CONNECT_TIMEOUT_SECS,
                        )
                        conn.request(
                            "GET",
                            path,
                            headers={
                                "X-home2play-Protocol": lan_sync.PROTO_VERSION,
                                "X-Peer-Id": self.peer_id,
                                "X-File-Offset": str(offset),
                                "X-Block-Length": str(want),
                                "Connection": "keep-alive",
                            },
                        )
                        resp = conn.getresponse()
                        if resp.status == 409:
                            resp.read(4096)
                            if resp.will_close:
                                self.close()
                            raise GameTransferCancelled("Transfer cancelled by peer")
                        if resp.status != 200:
                            resp.read(4096)
                            if resp.will_close:
                                self.close()
                            raise GameTransferError(f"Download failed (HTTP {resp.status})")
                        cl = _strict_content_length(resp.headers)
                        if cl is None or cl != want:
                            self.close()
                            raise GameTransferError("Unexpected block size from peer")
                        if resp.headers.get("X-Transfer-Paused") == "1":
                            remote_paused = True
                        out.seek(offset)
                        out.truncate(offset)
                        digest = digest_snap.copy()
                        remaining = want
                        while remaining > 0:
                            chunk = self._read_chunk_interruptible(
                                resp, conn.sock, min(remaining, TRANSFER_CHUNK_BYTES), cancelled,
                            )
                            if not chunk:
                                self.close()
                                raise _TransientTransferError("Unexpected EOF during block download")
                            out.write(chunk)
                            digest.update(chunk)
                            remaining -= len(chunk)
                            got = want - remaining
                            if on_chunk is not None and got > reported:
                                on_chunk(got - reported)
                                reported = got
                        if resp.will_close:
                            self.close()
                        break
                    except GameTransferCancelled:
                        self.close()
                        raise
                    except (http.client.HTTPException, OSError, _TransientTransferError):
                        self.close()
                        if attempt >= max_attempts - 1:
                            raise
                        if on_retry is not None:
                            on_retry()
                        _sleep_interruptible(RETRY_BACKOFF_SECS[attempt], cancelled)
                offset += want
            out.flush()
            out.close()
            out = None
            actual_sha = digest.hexdigest()
            if expected_sha256 and not hmac.compare_digest(actual_sha, expected_sha256):
                discard_part = True
                raise GameTransferError("Downloaded file hash mismatch")
            _safe_chmod(part_path, mode)
            os.replace(part_path, dst)
            tmp_path = None
            return actual_sha, resumed
        finally:
            written_pos = offset
            if out is not None:
                try:
                    out.flush()
                    written_pos = out.tell()
                except OSError:
                    pass
                out.close()
            if tmp_path is not None and (discard_part or written_pos < PERSIST_PART_MIN_BYTES):
                tmp_path.unlink(missing_ok=True)


def send_game_to_peer(
    peer_id: str,
    game: StandaloneGame,
    *,
    note: str = "",
    status_code: str = "",
    cover_file: Path | None = None,
    artwork_files: dict[str, Path] | None = None,
    trusted_path: Path | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_progress: Callable[[GameTransferProgress], None] | None = None,
    paused: Callable[[], bool] | None = None,
    address_override: str = "",
) -> GameTransferResult:
    """Send a managed game to a paired device listening for game transfers."""
    trusted = lan_sync.list_trusted_peers(trusted_path).get(peer_id)
    if trusted is None:
        raise GameTransferError(tr("lan_sync.err.revoked"))
    host, port = lan_sync.parse_address(address_override or trusted["address"])
    pinned_fp = trusted["cert_fp"]
    self_id = lan_sync.get_self_device_id(trusted_path)
    context = lan_sync._client_ssl_context(lan_sync._ensure_device_tls(trusted_path))

    client = _PinnedKeepAliveClient(host, port, context=context, peer_id=self_id, expected_fp=pinned_fp)
    session_id = ""
    try:
        # 1. Check peer identity and games-v1 capability.
        st, info = client.json_request("GET", "/info", timeout=15.0)
        if st in (401, 403):
            raise GameTransferError(tr("lan_sync.err.revoked"))
        if st == 426:
            raise GameTransferError(tr("lan_sync.err.version_mismatch"))
        if st != 200 or info.get("device_id") != peer_id:
            raise GameTransferError(tr("lan_sync.err.peer_identity"))
        caps = info.get("capabilities")
        if not isinstance(caps, list) or "games-v1" not in caps:
            raise GameTransferError(tr("game_transfer.err_peer_not_receiving", device=trusted["device"]))

        # 2. Send offer and wait for user approval on the receiver.
        file_count, total_bytes = quick_game_size(game)
        exe_rel = game.exe_path.resolve().relative_to(game.game_dir.resolve()).as_posix()
        offer_payload: dict[str, Any] = {
            "name": game.name,
            "exe": exe_rel,
            "total_bytes": total_bytes,
            "file_count": file_count,
            "steam_appid": game.steam_appid,
            "winedlloverrides": game.winedlloverrides,
            "note": note,
            "status": status_code,
        }
        if cover_file is not None and cover_file.is_file() and not cover_file.is_symlink():
            ext = cover_file.suffix.lower()
            if ext in ALLOWED_COVER_EXTS and cover_file.stat().st_size <= MAX_COVER_BYTES:
                offer_payload["cover_ext"] = ext
                offer_payload["cover_b64"] = base64.b64encode(cover_file.read_bytes()).decode("ascii")
        if artwork_files:
            art_map: dict[str, dict[str, str]] = {}
            for suffix, art_path in artwork_files.items():
                if suffix not in ALLOWED_ART_SUFFIXES or not art_path.is_file() or art_path.is_symlink():
                    continue
                ext = art_path.suffix.lower()
                if ext in ALLOWED_COVER_EXTS and art_path.stat().st_size <= MAX_COVER_BYTES:
                    b64 = base64.b64encode(art_path.read_bytes()).decode("ascii")
                    art_map[suffix] = {"ext": ext, "b64": b64}
                    if suffix == "p" and "cover_b64" not in offer_payload:
                        offer_payload["cover_ext"] = ext
                        offer_payload["cover_b64"] = b64
            if art_map:
                offer_payload["artwork"] = art_map

        st, resp = client.json_request(
            "POST", "/game-transfer/offer", offer_payload, timeout=20.0, cancelled=cancelled, retry=False,
        )
        if st == 409:
            raise GameTransferError(tr("game_transfer.err_peer_busy"))
        if st != 200 or not isinstance(resp.get("session_id"), str):
            raise GameTransferError(tr("game_transfer.err_offer_failed", status=st))
        session_id = resp["session_id"]

        if on_progress is not None:
            on_progress(GameTransferProgress("waiting_approval", 0, total_bytes, 0, file_count))

        deadline = time.monotonic() + OFFER_WAIT_TIMEOUT_SECS
        while True:
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            if time.monotonic() > deadline:
                raise GameTransferError(tr("game_transfer.err_approval_timeout"))
            st, st_resp = client.json_request("GET", f"/game-transfer/{session_id}/status", timeout=15.0)
            if st != 200:
                raise GameTransferError(tr("game_transfer.err_status_failed", status=st))
            cur_state = st_resp.get("status")
            if cur_state == "accepted":
                break
            if cur_state in ("declined", "cancelled"):
                reason = str(st_resp.get("reason") or "")
                if reason == "already_exists":
                    raise GameTransferError(tr("game_transfer.err_already_exists", name=game.name))
                if reason == "disk_full":
                    raise GameTransferError(tr("game_transfer.err_disk_full"))
                raise GameTransferError(tr("game_transfer.err_declined", device=trusted["device"]))
            time.sleep(OFFER_POLL_SECS)

        # 3. Exchange manifest (fast stream_hash when supported, falling back to full pre-hash).
        last_hash_emit = 0.0

        def _hash_prog(done: int, tot: int, rel: str) -> None:
            nonlocal last_hash_emit
            if on_progress is None:
                return
            now = time.monotonic()
            if done == 0 or rel == "" or done >= tot or (now - last_hash_emit) >= 0.05:
                last_hash_emit = now
                on_progress(GameTransferProgress("hashing", done, tot, 0, file_count, rel))

        entries, exact_total = scan_game_files_fast(game, cancelled=cancelled)
        manifest_payload = {
            "blocks": True,
            "stream_hash": True,
            "files": [
                {"path": e.rel_path, "size": e.size, "mode": e.mode}
                for e in entries
            ],
        }
        st, m_resp = client.json_request(
            "POST", f"/game-transfer/{session_id}/manifest", manifest_payload, timeout=180.0, cancelled=cancelled,
        )
        if st == 400:
            # Older peer does not support stream_hash on push: fall back to full pre-hash.
            entries, exact_total = scan_game_files(game, cancelled=cancelled, on_progress=_hash_prog)
            manifest_payload = {
                "blocks": True,
                "files": [
                    {"path": e.rel_path, "size": e.size, "mode": e.mode, "sha256": e.sha256}
                    for e in entries
                ],
            }
            st, m_resp = client.json_request(
                "POST", f"/game-transfer/{session_id}/manifest", manifest_payload, timeout=180.0, cancelled=cancelled,
            )
        if st == 507:
            raise GameTransferError(tr("game_transfer.err_disk_full"))
        if st == 409:
            raise GameTransferError(tr("game_transfer.err_already_exists", name=game.name))
        if st != 200 or not isinstance(m_resp.get("missing"), list):
            raise GameTransferError(tr("game_transfer.err_manifest_failed", status=st))

        stream_hash = m_resp.get("stream_hash") is True
        missing_set = set(m_resp["missing"])
        sent_hashes: dict[str, str] = {}
        root = game.game_dir.resolve()
        if stream_hash:
            raw_staged = m_resp.get("staged_hashes")
            if isinstance(raw_staged, dict) and raw_staged:
                size_by_rel = {e.rel_path: e.size for e in entries}
                valid_staged = [
                    (rel, remote_sha)
                    for rel, remote_sha in raw_staged.items()
                    if isinstance(rel, str)
                    and rel in size_by_rel
                    and isinstance(remote_sha, str)
                    and SHA256_RE.fullmatch(remote_sha)
                ]
                verify_total = sum(size_by_rel[r] for r, _ in valid_staged)
                verify_done = 0
                last_keepalive = time.monotonic()
                for rel, remote_sha in valid_staged:
                    _hash_prog(verify_done, verify_total, rel)
                    local_path = root / PurePosixPath(rel)
                    try:
                        local_sha = _sha256_file(local_path, cancelled=cancelled)
                    except OSError:
                        missing_set.add(rel)
                        continue
                    verify_done += size_by_rel[rel]
                    if hmac.compare_digest(local_sha, remote_sha):
                        sent_hashes[rel] = local_sha
                    else:
                        missing_set.add(rel)
                    now = time.monotonic()
                    if (now - last_keepalive) >= 15.0:
                        last_keepalive = now
                        try:
                            st_k, _ = client.json_request("GET", f"/game-transfer/{session_id}/status", timeout=15.0)
                            if st_k != 200:
                                raise GameTransferCancelled("Transfer cancelled")
                        except (http.client.HTTPException, OSError):
                            pass
                _hash_prog(verify_total, verify_total, "")

        raw_partials = m_resp.get("partial_offsets")
        partial_offsets: dict[str, int] = (
            {
                k: v
                for k, v in raw_partials.items()
                if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and v > 0
            }
            if isinstance(raw_partials, dict)
            else {}
        )
        to_send = [e for e in entries if e.rel_path in missing_set]
        skipped_files = len(entries) - len(to_send)
        skipped_bytes = sum(e.size for e in entries if e.rel_path not in missing_set) + sum(
            min(int(partial_offsets.get(e.rel_path, 0)), e.size) for e in to_send
        )

        # 4. Stream missing files over Keep-Alive TLS 1.3 connection.
        bytes_done = skipped_bytes
        bytes_sent = 0
        files_done = skipped_files
        speed_meter = _SpeedMeter()
        inhibitor = SleepInhibitor("LAN game transfer")
        last_bat_check = 0.0

        pausable = m_resp.get("blocks") is True
        raw_block_size = m_resp.get("block_size")
        if isinstance(raw_block_size, int) and not isinstance(raw_block_size, bool) and raw_block_size > 0:
            negotiated_block_size = min(PAUSE_BLOCK_BYTES, raw_block_size)
        else:
            negotiated_block_size = min(PAUSE_BLOCK_BYTES, LEGACY_PAUSE_BLOCK_BYTES)
        raw_max_par = m_resp.get("max_parallel")
        if m_resp.get("parallel") is True:
            if isinstance(raw_max_par, int) and not isinstance(raw_max_par, bool) and raw_max_par > 0:
                worker_count = min(PARALLEL_WORKERS, raw_max_par)
            else:
                worker_count = PARALLEL_WORKERS
        else:
            worker_count = 1

        prog_lock = threading.Lock()
        pause_lock = threading.Lock()
        low_bat_active = False

        def wait_if_paused(
            remote: bool,
            poll_client: _PinnedKeepAliveClient = client,
            stop_check: Callable[[], bool] | None = None,
        ) -> None:
            nonlocal last_bat_check, low_bat_active
            if not pausable:
                return

            def _aborted() -> bool:
                return bool((cancelled and cancelled()) or (stop_check and stop_check()))

            if _aborted():
                raise GameTransferCancelled("Transfer cancelled")
            with prog_lock:
                now = time.monotonic()
                if (now - last_bat_check) >= BATTERY_CHECK_INTERVAL_SECS:
                    last_bat_check = now
                    low_bat_active = is_battery_low()
                low_bat = low_bat_active
            if not remote and not low_bat and not (paused and paused()):
                return
            with pause_lock:
                if _aborted():
                    raise GameTransferCancelled("Transfer cancelled")
                with prog_lock:
                    low_bat = low_bat_active
                if not remote and not low_bat and not (paused and paused()):
                    return
                inhibitor.release()
                speed_meter.reset()
                next_poll = time.monotonic()
                if low_bat and on_progress:
                    with prog_lock:
                        on_progress(
                            GameTransferProgress(
                                "low_battery_pause", bytes_done, exact_total, files_done, len(entries),
                            )
                        )
                elif remote and on_progress:
                    with prog_lock:
                        on_progress(
                            GameTransferProgress("remote_pause", bytes_done, exact_total, files_done, len(entries))
                        )
                while remote or low_bat or (paused and paused()):
                    if _aborted():
                        raise GameTransferCancelled("Transfer cancelled")
                    now = time.monotonic()
                    if low_bat and (now - last_bat_check) >= BATTERY_CHECK_INTERVAL_SECS:
                        with prog_lock:
                            last_bat_check = now
                            low_bat_active = is_battery_low()
                            low_bat = low_bat_active
                    if now >= next_poll:
                        query = "?paused=1" if (low_bat or (paused and paused())) else ""
                        status, info = poll_client.json_request(
                            "GET", f"/game-transfer/{session_id}/status{query}", cancelled=_aborted,
                        )
                        if status != 200 or info.get("status") != "transferring":
                            raise GameTransferCancelled("Transfer cancelled")
                        remote = bool(info.get("paused"))
                        next_poll = now + (0.5 if remote else 5.0)
                    time.sleep(0.1)
                speed_meter.reset()
                inhibitor.acquire()

        def _send_single_entry(
            conn_client: _PinnedKeepAliveClient, entry: GameFileEntry, *, stop_ev: threading.Event | None = None,
        ) -> None:
            nonlocal bytes_done, bytes_sent, files_done
            if (cancelled is not None and cancelled()) or (stop_ev is not None and stop_ev.is_set()):
                raise GameTransferCancelled("Transfer cancelled")
            fpath = root / PurePosixPath(entry.rel_path)
            enc_path = urllib.parse.quote(entry.rel_path, safe="/")

            def _is_cancelled() -> bool:
                return bool((cancelled is not None and cancelled()) or (stop_ev is not None and stop_ev.is_set()))

            def _on_chunk(n: int, _rel: str = entry.rel_path) -> None:
                nonlocal bytes_done, bytes_sent
                with prog_lock:
                    bytes_done += n
                    bytes_sent += n
                    speed_meter.add(n)
                    if on_progress is not None:
                        on_progress(GameTransferProgress(
                            "transferring",
                            bytes_done,
                            exact_total,
                            files_done,
                            len(entries),
                            _rel,
                            speed_meter.rate(),
                            pausable=pausable,
                        ))

            def _on_retry() -> None:
                if on_progress is not None:
                    with prog_lock:
                        speed_meter.reset()
                        on_progress(
                            GameTransferProgress(
                                "reconnecting", bytes_done, exact_total, files_done, len(entries),
                                entry.rel_path, 0.0, pausable=pausable,
                            )
                        )

            block_size = negotiated_block_size if pausable else max(1, entry.size)
            raw_start = partial_offsets.get(entry.rel_path, 0) if pausable else 0
            start_offset: int = raw_start if (isinstance(raw_start, int) and 0 < raw_start < entry.size) else 0
            fd = os.open(str(fpath), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            st = 500
            f_resp: dict[str, Any] = {}
            with os.fdopen(fd, "rb") as fh:
                digest_box: list[Any] | None = None
                for run_start in (start_offset, 0) if start_offset > 0 else (0,):
                    if run_start == 0 and start_offset > 0:
                        # Previous persisted partial mismatched; retry cleanly from byte 0.
                        with prog_lock:
                            bytes_done = max(0, bytes_done - start_offset)
                    if stream_hash:
                        init_digest = (
                            _hash_prefix(fh, run_start, cancelled=_is_cancelled)
                            if run_start > 0
                            else hashlib.sha256()
                        )
                        digest_box = [init_digest]
                    for offset in range(run_start, max(1, entry.size), block_size):
                        wait_if_paused(False, conn_client, stop_check=_is_cancelled)
                        st, f_resp = conn_client.put_file(
                            f"/game-transfer/{session_id}/file?path={enc_path}",
                            fpath,
                            min(block_size, entry.size - offset),
                            offset=offset,
                            cancelled=_is_cancelled,
                            on_chunk=_on_chunk,
                            on_retry=_on_retry,
                            file_obj=fh,
                            digest_box=digest_box,
                        )
                        if st not in (200, 201):
                            break
                        wait_if_paused(bool(f_resp.get("paused")), conn_client, stop_check=_is_cancelled)
                    if st in (200, 201) or f_resp.get("error") != "hash_mismatch":
                        break
                if st in (200, 201) and stream_hash and digest_box is not None:
                    with prog_lock:
                        sent_hashes[entry.rel_path] = digest_box[0].hexdigest()
            if st == 507:
                raise GameTransferError(tr("game_transfer.err_disk_full"))
            if st not in (200, 201):
                raise GameTransferError(
                    tr("game_transfer.err_file_failed", file=entry.rel_path, status=st, detail=f_resp.get("error", ""))
                )
            with prog_lock:
                files_done += 1
                if on_progress is not None:
                    on_progress(GameTransferProgress(
                        "transferring",
                        bytes_done,
                        exact_total,
                        files_done,
                        len(entries),
                        entry.rel_path,
                        speed_meter.rate(),
                        pausable=pausable,
                    ))

        small_cap = min(SMALL_FILE_THRESHOLD, negotiated_block_size) if pausable else SMALL_FILE_THRESHOLD
        small_files = [e for e in to_send if e.size <= small_cap]
        large_files = [e for e in to_send if e.size > small_cap]

        inhibitor.acquire()
        try:
            if worker_count > 1 and len(small_files) > 1:
                n_workers = min(worker_count, len(small_files))
                extra_clients = [
                    _PinnedKeepAliveClient(host, port, context=context, peer_id=self_id, expected_fp=pinned_fp)
                    for _ in range(n_workers - 1)
                ]
                pool_clients = [client, *extra_clients]
                next_idx = 0
                idx_lock = threading.Lock()
                stop_ev = threading.Event()
                first_err: list[BaseException] = []

                def _worker(conn_client: _PinnedKeepAliveClient) -> None:
                    nonlocal next_idx
                    while not stop_ev.is_set():
                        with idx_lock:
                            if next_idx >= len(small_files):
                                return
                            item = small_files[next_idx]
                            next_idx += 1
                        try:
                            _send_single_entry(conn_client, item, stop_ev=stop_ev)
                        except BaseException as exc:
                            stop_ev.set()
                            with idx_lock:
                                if not first_err:
                                    first_err.append(exc)
                            return

                try:
                    with ThreadPoolExecutor(max_workers=n_workers) as pool:
                        futures = [pool.submit(_worker, c) for c in pool_clients]
                        for fut in futures:
                            fut.result()
                finally:
                    for ec in extra_clients:
                        ec.close()
                if first_err:
                    raise first_err[0]
            else:
                for entry in small_files:
                    _send_single_entry(client, entry)

            for entry in large_files:
                _send_single_entry(client, entry)
        finally:
            inhibitor.release()

        # 5. Atomic idempotent commit on receiver.
        if on_progress is not None:
            on_progress(GameTransferProgress("committing", exact_total, exact_total, len(entries), len(entries)))
        commit_payload = {"hashes": sent_hashes} if stream_hash else None
        st, c_resp = client.json_request(
            "POST", f"/game-transfer/{session_id}/commit", commit_payload, timeout=120.0, cancelled=cancelled,
        )
        # In stream_hash mode, if a resumed .part mismatched on the receiver, re-send it cleanly from byte 0 once.
        if (
            stream_hash
            and st == 400
            and c_resp.get("error") == "hash_mismatch"
            and isinstance(c_resp.get("mismatched"), list)
        ):
            bad_resumed = [r for r in c_resp["mismatched"] if isinstance(r, str) and r in partial_offsets]
            if bad_resumed:
                entry_by_rel = {e.rel_path: e for e in entries}
                for rel in bad_resumed:
                    partial_offsets.pop(rel, None)
                    if rel in entry_by_rel:
                        _send_single_entry(client, entry_by_rel[rel])
                commit_payload = {"hashes": sent_hashes}
                st, c_resp = client.json_request(
                    "POST", f"/game-transfer/{session_id}/commit", commit_payload, timeout=120.0, cancelled=cancelled,
                )
        if st != 200 or not c_resp.get("ok"):
            raise GameTransferError(tr("game_transfer.err_commit_failed", detail=c_resp.get("error", st)))

        if on_progress is not None:
            on_progress(GameTransferProgress("done", exact_total, exact_total, len(entries), len(entries)))
        return GameTransferResult(
            game_name=game.name,
            files_sent=len(to_send),
            files_skipped=skipped_files,
            bytes_sent=bytes_sent,
            bytes_total=exact_total,
            steam_pending=bool(c_resp.get("steam_pending")),
            installed_dir=str(c_resp.get("installed_dir") or ""),
        )
    except (GameTransferCancelled, CopyCancelledError) as exc:
        if session_id:
            try:
                client.json_request("POST", f"/game-transfer/{session_id}/cancel", None, timeout=5.0)
            except Exception:
                pass
        raise GameTransferCancelled("Transfer cancelled") from exc
    finally:
        client.close()


def fetch_remote_catalog(
    peer_id: str,
    *,
    trusted_path: Path | None = None,
    address_override: str = "",
) -> tuple[list[RemoteGameInfo], bool]:
    """Fetch managed games catalog from a paired peer. Returns (games, supports_saves)."""
    games, saves, _ = fetch_remote_plan(peer_id, trusted_path=trusted_path, address_override=address_override)
    return games, saves


def fetch_remote_plan(
    peer_id: str,
    *,
    trusted_path: Path | None = None,
    address_override: str = "",
) -> tuple[list[RemoteGameInfo], bool, DestinationSpace]:
    """Include the default receiver's space when provided by the peer."""
    trusted = lan_sync.list_trusted_peers(trusted_path).get(peer_id)
    if trusted is None:
        raise GameTransferError(tr("lan_sync.err.revoked"))
    host, port = lan_sync.parse_address(address_override or trusted["address"])
    pinned_fp = trusted["cert_fp"]
    self_id = lan_sync.get_self_device_id(trusted_path)
    context = lan_sync._client_ssl_context(lan_sync._ensure_device_tls(trusted_path))

    client = _PinnedKeepAliveClient(host, port, context=context, peer_id=self_id, expected_fp=pinned_fp)
    try:
        st, info = client.json_request("GET", "/info", timeout=15.0)
        if st in (401, 403):
            raise GameTransferError(tr("lan_sync.err.revoked"))
        if st == 426:
            raise GameTransferError(tr("lan_sync.err.version_mismatch"))
        if st != 200 or info.get("device_id") != peer_id:
            raise GameTransferError(tr("lan_sync.err.peer_identity"))
        caps = info.get("capabilities")
        supports_saves = not isinstance(caps, list) or "saves-v4" in caps
        if not isinstance(caps, list) or "games-v1" not in caps:
            raise GameTransferError(tr("game_transfer.err_peer_not_receiving", device=trusted["device"]))

        st, data = client.json_request("GET", "/game-transfer/catalog", timeout=30.0)
        if st == 404:
            raise GameTransferError(tr("game_transfer.err_peer_not_receiving", device=trusted["device"]))
        if st != 200 or not isinstance(data.get("games"), list):
            raise GameTransferError(tr("game_transfer.err_offer_failed", status=st))
        games: list[RemoteGameInfo] = []
        for item in data["games"]:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("uid") or "").strip()
            name = str(item.get("name") or "").strip()
            sz = item.get("total_bytes")
            cnt = item.get("file_count")
            appid_raw = item.get("steam_appid")
            appid = (
                appid_raw
                if isinstance(appid_raw, int) and not isinstance(appid_raw, bool) and appid_raw > 0
                else None
            )
            if (
                uid and name
                and isinstance(sz, int) and not isinstance(sz, bool) and sz >= 0
                and isinstance(cnt, int) and not isinstance(cnt, bool) and cnt >= 0
            ):
                games.append(RemoteGameInfo(uid=uid, name=name, steam_appid=appid, total_bytes=sz, file_count=cnt))
        games.sort(key=lambda g: g.name.casefold())
        free = data.get("free_bytes")
        if type(free) is not int or not 0 <= free < 2**64:
            free = None
        return games, supports_saves, DestinationSpace(free, data.get("internal_low") is True)
    finally:
        client.close()


def _games_match(
    name_a: str, appid_a: int | None, name_b: str, appid_b: int | None,
) -> bool:
    has_a = isinstance(appid_a, int) and appid_a > 0
    has_b = isinstance(appid_b, int) and appid_b > 0
    if has_a and has_b:
        return appid_a == appid_b
    return " ".join(name_a.casefold().split()) == " ".join(name_b.casefold().split())


def plan_sync_all_games(
    local_games: list[StandaloneGame],
    remote_games: list[RemoteGameInfo],
) -> tuple[list[StandaloneGame], list[RemoteGameInfo]]:
    """Return (games_only_local_to_send, games_only_remote_to_pull)."""
    to_send = [
        lg for lg in local_games
        if not any(_games_match(lg.name, lg.steam_appid, rg.name, rg.steam_appid) for rg in remote_games)
    ]
    to_pull = [
        rg for rg in remote_games
        if not any(_games_match(rg.name, rg.steam_appid, lg.name, lg.steam_appid) for lg in local_games)
    ]
    to_send.sort(key=lambda g: g.name.casefold())
    to_pull.sort(key=lambda g: g.name.casefold())
    return to_send, to_pull


def pull_game_from_peer(
    peer_id: str,
    remote_game: RemoteGameInfo,
    target_library: Library,
    *,
    trusted_path: Path | None = None,
    cancelled: Callable[[], bool] | None = None,
    paused: Callable[[], bool] | None = None,
    on_progress: Callable[[GameTransferProgress], None] | None = None,
    address_override: str = "",
) -> tuple[StandaloneGame, GameTransferOffer, GameTransferResult]:
    """Pull a managed game from a paired peer with SHA-256 verification and atomic install."""
    trusted = lan_sync.list_trusted_peers(trusted_path).get(peer_id)
    if trusted is None:
        raise GameTransferError(tr("lan_sync.err.revoked"))
    host, port = lan_sync.parse_address(address_override or trusted["address"])
    pinned_fp = trusted["cert_fp"]
    self_id = lan_sync.get_self_device_id(trusted_path)
    context = lan_sync._client_ssl_context(lan_sync._ensure_device_tls(trusted_path))

    safe_name = sanitize_dir_name(remote_game.name) or "Game"
    final_dir = target_library.games_dir / safe_name
    if final_dir.exists() or final_dir.is_symlink():
        raise GameTransferError(tr("game_transfer.err_already_exists", name=remote_game.name))

    client = _PinnedKeepAliveClient(host, port, context=context, peer_id=self_id, expected_fp=pinned_fp)
    pull_sid = ""
    try:
        # 1. Request peer approval when supported by the server (404 falls back to legacy pull).
        st, offer_resp = client.json_request(
            "POST",
            "/game-transfer/pull-offer",
            {"uid": remote_game.uid},
            timeout=20.0,
            cancelled=cancelled,
            retry=False,
        )
        if st == 409:
            raise GameTransferError(tr("game_transfer.err_peer_busy"))
        if st == 200 and isinstance(offer_resp.get("session_id"), str):
            pull_sid = offer_resp["session_id"]
            if offer_resp.get("status") == "pending":
                if on_progress is not None:
                    on_progress(
                        GameTransferProgress(
                            "waiting_approval", 0, remote_game.total_bytes, 0, remote_game.file_count, pausable=False,
                        )
                    )
                deadline = time.monotonic() + OFFER_WAIT_TIMEOUT_SECS
                while True:
                    if cancelled is not None and cancelled():
                        raise GameTransferCancelled("Transfer cancelled")
                    if time.monotonic() > deadline:
                        raise GameTransferError(tr("game_transfer.err_approval_timeout"))
                    st_s, st_resp = client.json_request(
                        "GET", f"/game-transfer/pull/{pull_sid}/status", timeout=15.0,
                    )
                    if st_s != 200:
                        raise GameTransferError(tr("game_transfer.err_status_failed", status=st_s))
                    cur_state = st_resp.get("status")
                    if cur_state == "accepted":
                        break
                    if cur_state in ("declined", "cancelled"):
                        raise GameTransferError(tr("game_transfer.err_declined", device=trusted["device"]))
                    time.sleep(OFFER_POLL_SECS)
        elif st != 404:
            raise GameTransferError(tr("game_transfer.err_offer_failed", status=st))

        if on_progress is not None:
            on_progress(
                GameTransferProgress("hashing", 0, remote_game.total_bytes, 0, remote_game.file_count, pausable=False)
            )
        manifest_req: dict[str, Any] = {"uid": remote_game.uid, "stream_hash": True}
        if pull_sid:
            manifest_req["session_id"] = pull_sid
        st, data = client.json_request(
            "POST", "/game-transfer/pull-manifest", manifest_req, timeout=180.0, cancelled=cancelled,
        )
        if st != 200 or not isinstance(data.get("files"), list):
            raise GameTransferError(tr("game_transfer.err_manifest_failed", status=st))

        stream_hash = data.get("stream_hash") is True
        raw_pull_name = str(data.get("name") or remote_game.name)
        name = "".join(c for c in raw_pull_name if c.isprintable()).strip()[:120] or "Game"
        exe_rel = validate_rel_path(str(data.get("exe") or "")).as_posix()
        raw_files = data["files"]
        if not 1 <= len(raw_files) <= MAX_GAME_FILES:
            raise GameTransferError(tr("game_transfer.err_too_many_files"))

        entries: list[GameFileEntry] = []
        seen_lower: set[str] = set()
        total_bytes = 0
        for item in raw_files:
            if not isinstance(item, dict):
                raise GameTransferError("Bad manifest item")
            rel = validate_rel_path(str(item.get("path") or "")).as_posix()
            lower = rel.casefold()
            if lower in seen_lower:
                raise GameTransferError("Case collision")
            seen_lower.add(lower)
            size = item.get("size")
            mode = item.get("mode", 0o644)
            sha = item.get("sha256", "") if stream_hash else item.get("sha256")
            bad_sha = (
                (not stream_hash and (not isinstance(sha, str) or not SHA256_RE.fullmatch(sha)))
                or (
                    stream_hash
                    and sha not in ("", None)
                    and (not isinstance(sha, str) or not SHA256_RE.fullmatch(sha))
                )
            )
            if (
                not isinstance(size, int) or isinstance(size, bool) or size < 0
                or not isinstance(mode, int) or isinstance(mode, bool)
                or bad_sha
            ):
                raise GameTransferError("Bad manifest entry")
            entries.append(GameFileEntry(rel, size, 0o755 if (mode & 0o111) else 0o644, sha or ""))
            total_bytes += size
        if not any(e.rel_path == exe_rel for e in entries):
            raise GameTransferError(tr("game_transfer.err_missing_exe"))

        token = _staging_token(pinned_fp, entries)

        target_library.games_dir.mkdir(parents=True, exist_ok=True)
        clean_orphan_staging(target_library.games_dir, keep_token=token)
        staging = target_library.games_dir / f"{STAGING_PREFIX}{token}"
        if staging.is_symlink():
            raise GameTransferError("Staging path is a symlink")
        staging.mkdir(parents=True, exist_ok=True)
        marker = staging / STAGING_MARKER
        if marker.is_symlink():
            raise GameTransferError("Staging marker is a symlink")
        marker.write_text("home2play-lan-staging\n", encoding="utf-8")
        try:
            os.utime(staging, None)
        except OSError:
            pass

        expected_rels = {e.rel_path for e in entries}
        keep_parts = _expected_part_rels(expected_rels)
        for dirpath, dirnames, filenames in os.walk(staging, topdown=False, followlinks=False):
            cur = Path(dirpath)
            for fname in filenames:
                fpath = cur / fname
                rel_s = fpath.relative_to(staging).as_posix()
                if rel_s == STAGING_MARKER:
                    continue
                if fpath.is_symlink() or (rel_s not in expected_rels and rel_s not in keep_parts):
                    fpath.unlink(missing_ok=True)
            for dname in dirnames:
                dpath = cur / dname
                if dpath.is_symlink():
                    dpath.unlink(missing_ok=True)
                else:
                    try:
                        dpath.rmdir()
                    except OSError:
                        pass

        to_fetch: list[GameFileEntry] = []
        skipped_files = 0
        bytes_done = 0
        received_hashes: dict[str, str] = {}
        staged_candidates: dict[str, tuple[GameFileEntry, str]] = {}
        for entry in entries:
            dst = _ensure_no_symlink_components(staging, PurePosixPath(entry.rel_path))
            if dst.is_file() and not dst.is_symlink():
                try:
                    if dst.lstat().st_size == entry.size:
                        local_sha = _sha256_file(dst, cancelled=cancelled)
                        if not stream_hash:
                            if local_sha == entry.sha256:
                                received_hashes[entry.rel_path] = local_sha
                                skipped_files += 1
                                bytes_done += entry.size
                                continue
                        else:
                            staged_candidates[entry.rel_path] = (entry, local_sha)
                            continue
                except OSError:
                    pass
            to_fetch.append(entry)

        # In stream_hash mode, pre-validate staged files against the peer so any diverged
        # same-size files are re-fetched cleanly instead of failing at final verification.
        if stream_hash and staged_candidates:
            pre_payload: dict[str, Any] = {
                "uid": remote_game.uid,
                "hashes": {rel: sha for rel, (_e, sha) in staged_candidates.items()},
                "finalize": False,
            }
            if pull_sid:
                pre_payload["session_id"] = pull_sid
            st_pre, pre_resp = client.json_request(
                "POST", "/game-transfer/pull-verify", pre_payload, timeout=180.0, cancelled=cancelled,
            )
            bad_staged = (
                set(pre_resp.get("mismatched") or ())
                if (st_pre == 200 and isinstance(pre_resp, dict))
                else set(staged_candidates.keys())
            )
            for rel, (entry, local_sha) in staged_candidates.items():
                if rel in bad_staged:
                    to_fetch.append(entry)
                else:
                    received_hashes[rel] = local_sha
                    skipped_files += 1
                    bytes_done += entry.size

        already_part_bytes = 0
        for entry in to_fetch:
            part_p = _part_path_for(_ensure_no_symlink_components(staging, PurePosixPath(entry.rel_path)))
            if part_p.is_file() and not part_p.is_symlink():
                try:
                    psz = part_p.lstat().st_size
                    if PERSIST_PART_MIN_BYTES <= psz < entry.size:
                        already_part_bytes += psz
                except OSError:
                    pass
        check_target_space(target_library, max(0, sum(e.size for e in to_fetch) - already_part_bytes))

        bytes_pulled = 0
        files_done = skipped_files
        enc_uid = urllib.parse.quote(remote_game.uid, safe="")
        sid_qs = f"&sid={pull_sid}" if pull_sid else ""
        prog_lock = threading.Lock()
        pause_lock = threading.Lock()
        speed_meter = _SpeedMeter()
        inhibitor = SleepInhibitor("LAN game transfer")
        last_bat_check = 0.0
        low_bat_active = False

        pull_blocks = bool(pull_sid) and data.get("blocks") is True
        raw_pull_bs = data.get("block_size")
        pull_block_size = (
            min(PAUSE_BLOCK_BYTES, raw_pull_bs)
            if (isinstance(raw_pull_bs, int) and not isinstance(raw_pull_bs, bool) and raw_pull_bs > 0)
            else PAUSE_BLOCK_BYTES
        )
        pausable = bool(pull_sid)

        def _wait_pull_paused(
            remote: bool,
            poll_client: _PinnedKeepAliveClient = client,
            stop_check: Callable[[], bool] | None = None,
        ) -> None:
            nonlocal last_bat_check, low_bat_active
            if not pausable:
                return

            def _aborted() -> bool:
                return bool((cancelled is not None and cancelled()) or (stop_check is not None and stop_check()))

            if _aborted():
                raise GameTransferCancelled("Transfer cancelled")
            with prog_lock:
                now = time.monotonic()
                if (now - last_bat_check) >= BATTERY_CHECK_INTERVAL_SECS:
                    last_bat_check = now
                    low_bat_active = is_battery_low()
                low_bat = low_bat_active
            if not remote and not low_bat and not (paused and paused()):
                return
            with pause_lock:
                if _aborted():
                    raise GameTransferCancelled("Transfer cancelled")
                with prog_lock:
                    low_bat = low_bat_active
                if not remote and not low_bat and not (paused and paused()):
                    return
                inhibitor.release()
                speed_meter.reset()
                next_poll = time.monotonic()
                if low_bat and on_progress is not None:
                    with prog_lock:
                        on_progress(
                            GameTransferProgress(
                                "low_battery_pause", bytes_done, total_bytes, files_done, len(entries),
                                pausable=pausable,
                            )
                        )
                elif remote and on_progress is not None:
                    with prog_lock:
                        on_progress(
                            GameTransferProgress(
                                "remote_pause", bytes_done, total_bytes, files_done, len(entries),
                                pausable=pausable,
                            )
                        )
                while remote or low_bat or (paused and paused()):
                    if _aborted():
                        raise GameTransferCancelled("Transfer cancelled")
                    now = time.monotonic()
                    if low_bat and (now - last_bat_check) >= BATTERY_CHECK_INTERVAL_SECS:
                        with prog_lock:
                            last_bat_check = now
                            low_bat_active = is_battery_low()
                            low_bat = low_bat_active
                    if now >= next_poll:
                        query = "?paused=1" if (low_bat or (paused and paused())) else ""
                        st_p, info_p = poll_client.json_request(
                            "GET", f"/game-transfer/pull/{pull_sid}/status{query}", cancelled=_aborted,
                        )
                        if st_p != 200 or info_p.get("status") != "transferring":
                            raise GameTransferCancelled("Transfer cancelled")
                        remote = bool(info_p.get("paused"))
                        next_poll = now + (0.5 if remote else 5.0)
                    time.sleep(0.1)
                speed_meter.reset()
                inhibitor.acquire()

        def _pull_single_entry(
            conn_client: _PinnedKeepAliveClient,
            entry: GameFileEntry,
            *,
            stop_ev: threading.Event | None = None,
            use_blocks: bool = False,
        ) -> None:
            nonlocal bytes_done, bytes_pulled, files_done

            def _is_cancelled() -> bool:
                return bool((cancelled is not None and cancelled()) or (stop_ev is not None and stop_ev.is_set()))

            if _is_cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            _wait_pull_paused(False, conn_client, stop_check=_is_cancelled)
            dst = _ensure_no_symlink_components(staging, PurePosixPath(entry.rel_path))
            enc_path = urllib.parse.quote(entry.rel_path, safe="/")

            def _on_chunk(n: int, _rel: str = entry.rel_path) -> None:
                nonlocal bytes_done, bytes_pulled
                with prog_lock:
                    bytes_done += n
                    bytes_pulled += n
                    speed_meter.add(n)
                    if on_progress is not None:
                        on_progress(GameTransferProgress(
                            "transferring", bytes_done, total_bytes, files_done, len(entries), _rel,
                            speed_meter.rate(), pausable=pausable,
                        ))

            def _on_retry() -> None:
                if on_progress is not None:
                    with prog_lock:
                        speed_meter.reset()
                        on_progress(
                            GameTransferProgress(
                                "reconnecting", bytes_done, total_bytes, files_done, len(entries),
                                entry.rel_path, 0.0, pausable=pausable,
                            )
                        )

            remote_flag = [False]
            resumed_part = False
            url = f"/game-transfer/pull-file?uid={enc_uid}&path={enc_path}{sid_qs}"

            def _on_resumed(resumed_bytes: int, _rel: str = entry.rel_path) -> None:
                nonlocal bytes_done
                with prog_lock:
                    bytes_done += resumed_bytes
                    if on_progress is not None:
                        on_progress(GameTransferProgress(
                            "transferring", bytes_done, total_bytes, files_done, len(entries), _rel,
                            speed_meter.rate(), pausable=pausable,
                        ))

            if use_blocks and pull_blocks and entry.size > pull_block_size:
                actual_sha, resumed_part = conn_client.get_file_blocks_to_path(
                    url,
                    dst,
                    entry.size,
                    entry.sha256,
                    entry.mode,
                    pull_block_size,
                    cancelled=_is_cancelled,
                    on_chunk=_on_chunk,
                    on_resumed=_on_resumed,
                    before_block=lambda rem: _wait_pull_paused(rem, conn_client, stop_check=_is_cancelled),
                    on_retry=_on_retry,
                )
            else:
                actual_sha = conn_client.get_file_to_path(
                    url,
                    dst,
                    entry.size,
                    entry.sha256,
                    entry.mode,
                    cancelled=_is_cancelled,
                    on_chunk=_on_chunk,
                    on_remote_paused=lambda flag: remote_flag.__setitem__(0, flag),
                    on_retry=_on_retry,
                )
            if remote_flag[0]:
                _wait_pull_paused(True, conn_client, stop_check=_is_cancelled)
            with prog_lock:
                received_hashes[entry.rel_path] = actual_sha
                if resumed_part:
                    resumed_rels.add(entry.rel_path)
                files_done += 1
                if on_progress is not None:
                    on_progress(GameTransferProgress(
                        "transferring", bytes_done, total_bytes, files_done, len(entries), entry.rel_path,
                        speed_meter.rate(), pausable=pausable,
                    ))

        resumed_rels: set[str] = set()
        small_cap = min(SMALL_FILE_THRESHOLD, pull_block_size) if pull_blocks else SMALL_FILE_THRESHOLD
        small_pull = [e for e in to_fetch if e.size <= small_cap]
        large_pull = [e for e in to_fetch if e.size > small_cap]

        inhibitor.acquire()
        try:
            if len(small_pull) > 1:
                n_workers = min(PARALLEL_WORKERS, len(small_pull))
                extra_clients = [
                    _PinnedKeepAliveClient(host, port, context=context, peer_id=self_id, expected_fp=pinned_fp)
                    for _ in range(n_workers - 1)
                ]
                pool_clients = [client, *extra_clients]
                next_idx = 0
                idx_lock = threading.Lock()
                stop_ev = threading.Event()
                first_err: list[BaseException] = []

                def _pull_worker(conn_client: _PinnedKeepAliveClient) -> None:
                    nonlocal next_idx
                    while not stop_ev.is_set():
                        with idx_lock:
                            if next_idx >= len(small_pull):
                                return
                            item = small_pull[next_idx]
                            next_idx += 1
                        try:
                            _pull_single_entry(conn_client, item, stop_ev=stop_ev)
                        except BaseException as exc:
                            stop_ev.set()
                            with idx_lock:
                                if not first_err:
                                    first_err.append(exc)
                            return

                try:
                    with ThreadPoolExecutor(max_workers=n_workers) as pool:
                        futures = [pool.submit(_pull_worker, c) for c in pool_clients]
                        for fut in futures:
                            fut.result()
                finally:
                    for ec in extra_clients:
                        ec.close()
                if first_err:
                    raise first_err[0]
            else:
                for entry in small_pull:
                    _pull_single_entry(client, entry)

            for entry in large_pull:
                _pull_single_entry(client, entry, use_blocks=True)
        finally:
            inhibitor.release()

        if on_progress is not None:
            on_progress(
                GameTransferProgress("committing", total_bytes, total_bytes, len(entries), len(entries), pausable=False)
            )
        if stream_hash:
            verify_payload: dict[str, Any] = {
                "uid": remote_game.uid,
                "hashes": received_hashes,
                "finalize": True,
            }
            if pull_sid:
                verify_payload["session_id"] = pull_sid
            st, v_resp = client.json_request(
                "POST", "/game-transfer/pull-verify", verify_payload, timeout=180.0, cancelled=cancelled,
            )
            if st == 409:
                raise GameTransferCancelled("Transfer cancelled by peer")
            # If any resumed partial file mismatched (e.g. source changed between sessions),
            # discard it and re-fetch cleanly once before failing.
            bad_resumed = [
                r for r in (v_resp.get("mismatched") or [])
                if st == 200 and not v_resp.get("ok") and r in resumed_rels
            ]
            if bad_resumed:
                entry_by_rel = {e.rel_path: e for e in entries}
                for rel in bad_resumed:
                    dst = _ensure_no_symlink_components(staging, PurePosixPath(rel))
                    dst.unlink(missing_ok=True)
                    _part_path_for(dst).unlink(missing_ok=True)
                    resumed_rels.discard(rel)
                    _pull_single_entry(client, entry_by_rel[rel], use_blocks=True)
                verify_payload["hashes"] = received_hashes
                st, v_resp = client.json_request(
                    "POST", "/game-transfer/pull-verify", verify_payload, timeout=180.0, cancelled=cancelled,
                )
                if st == 409:
                    raise GameTransferCancelled("Transfer cancelled by peer")
            if st != 200 or not v_resp.get("ok"):
                raise GameTransferError("Downloaded file hash mismatch")

        artwork: dict[str, tuple[str, bytes]] = {}
        raw_art = data.get("artwork")
        if isinstance(raw_art, dict):
            for suffix, art_entry in raw_art.items():
                if suffix not in ALLOWED_ART_SUFFIXES or not isinstance(art_entry, dict):
                    continue
                ext = str(art_entry.get("ext") or "").lower()
                b64 = art_entry.get("b64")
                if ext in ALLOWED_COVER_EXTS and isinstance(b64, str):
                    try:
                        decoded = base64.b64decode(b64, validate=True)
                        if decoded and len(decoded) <= MAX_COVER_BYTES:
                            artwork[suffix] = (ext, decoded)
                    except ValueError:
                        pass
        cover_ext, cover_bytes = artwork.get("p", ("", b""))
        steam_appid_raw = data.get("steam_appid")
        steam_appid = (
            steam_appid_raw
            if isinstance(steam_appid_raw, int) and not isinstance(steam_appid_raw, bool) and steam_appid_raw > 0
            else None
        )
        offer = GameTransferOffer(
            session_id="",
            peer_id=peer_id,
            peer_device=trusted["device"],
            peer_fp=pinned_fp,
            name=name,
            exe_rel=exe_rel,
            total_bytes=total_bytes,
            file_count=len(entries),
            steam_appid=steam_appid,
            winedlloverrides=str(data.get("winedlloverrides") or "")[:512],
            note=str(data.get("note") or "")[:2000],
            status=str(data.get("status") or "")[:32],
            cover_ext=cover_ext,
            cover_bytes=cover_bytes,
            artwork=artwork,
        )

        if final_dir.exists() or final_dir.is_symlink():
            raise GameTransferError(tr("game_transfer.err_already_exists", name=name))

        (staging / STAGING_MARKER).unlink(missing_ok=True)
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
            os.replace(staging, final_dir)
            moved = True
            exe_path = final_dir / PurePosixPath(exe_rel)
            cleaned_overrides = _strip_received_optiscaler(exe_path, offer.winedlloverrides)
            installed = install_standalone_game(
                name,
                exe_path,
                final_dir,
                steam_appid=steam_appid,
                winedlloverrides=cleaned_overrides,
                keep_in_place=True,
                library=target_library,
                uid=new_uid(),
                source={"kind": "lan_transfer", "origin": trusted["device"]},
            )
            jpath.unlink(missing_ok=True)
        except Exception:
            rolled_back = False
            if moved and final_dir.is_dir() and not staging.exists():
                try:
                    os.replace(final_dir, staging)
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

        result = GameTransferResult(
            game_name=name,
            files_sent=len(to_fetch),
            files_skipped=skipped_files,
            bytes_sent=bytes_pulled,
            bytes_total=total_bytes,
            installed_dir=str(final_dir),
        )
        if on_progress is not None:
            on_progress(
                GameTransferProgress("done", total_bytes, total_bytes, len(entries), len(entries), pausable=False)
            )
        return installed, offer, result
    except BaseException:
        if pull_sid:
            try:
                client.json_request("POST", f"/game-transfer/pull/{pull_sid}/cancel", None, timeout=5.0)
            except Exception:
                pass
        raise
    finally:
        client.close()
