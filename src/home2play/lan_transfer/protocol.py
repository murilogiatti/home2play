"""Pure protocol constants, exceptions, dataclasses and path/manifest helpers for LAN game transfer."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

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


@dataclass(frozen=True)
class DestinationSpace:
    free: int | None = None
    internal_low: bool = False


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


def _eq_const(a: str, b: str) -> bool:
    """Constant-time string comparison safe for non-ASCII inputs."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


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
    target_library: Any = None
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
