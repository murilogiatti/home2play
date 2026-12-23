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
import io
import json
import logging
import os
import re
import secrets
import shutil
import socket
import ssl
import stat
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import lan_sync
from .fsutil import CopyCancelledError, sanitize_dir_name
from .i18n import tr
from .library import Library, discover_libraries, internal_library_root
from .manifest import new_uid
from .operations import journal_dir, write_journal
from .standalone import StandaloneGame, install_standalone_game

MAX_GAME_FILES = 100_000
MAX_GAME_MANIFEST_BYTES = 32 * 1024 * 1024
MAX_OFFER_BYTES = 256 * 1024
MAX_COVER_BYTES = 4 * 1024 * 1024
MIN_FREE_GAME_BYTES = 1 * 1024 * 1024 * 1024
MIN_FREE_INTERNAL_BYTES = 512 * 1024 * 1024
GAME_TRANSFER_IDLE_SECS = 60.0
LEGACY_PAUSE_BLOCK_BYTES = 4 * 1024 * 1024
PAUSE_BLOCK_BYTES = 32 * 1024 * 1024
TRANSFER_CHUNK_BYTES = 1024 * 1024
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
class GameTransferProgress:
    phase: str  # "hashing" | "waiting_approval" | "transferring" | "committing" | "done"
    bytes_done: int
    bytes_total: int
    files_done: int
    files_total: int
    current_file: str = ""
    speed_bps: float = 0.0
    pausable: bool = True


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
    with path.open("rb") as fh:
        while True:
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            chunk = fh.read(TRANSFER_CHUNK_BYTES)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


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


def clean_orphan_staging(games_dir: Path) -> None:
    """Remove abandoned home2play staging directories older than 24h (verified by marker file)."""
    if not games_dir.is_dir() or games_dir.is_symlink():
        return
    cutoff = time.time() - ORPHAN_STAGING_AGE_SECS
    try:
        for entry in games_dir.iterdir():
            if entry.is_symlink() or not entry.is_dir() or not entry.name.startswith(STAGING_PREFIX):
                continue
            marker = entry / STAGING_MARKER
            if marker.is_symlink() or not marker.is_file():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    shutil.rmtree(entry, ignore_errors=True)
            except OSError:
                pass
    except OSError:
        pass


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
    commit_result: dict[str, Any] | None = None
    pausable: bool = False
    paused: bool = False
    writing: bool = False
    last_block: tuple[str, int, int] | None = None
    partial: tuple[str, Path, Any, Any] | None = None

    def discard_partial(self) -> None:
        if self.partial is not None:
            _, path, out, _ = self.partial
            self.partial = None
            out.close()
            path.unlink(missing_ok=True)


class GameReceiveController:
    """Server-side controller for /game-transfer/* endpoints."""

    def __init__(
        self,
        *,
        on_offer: Callable[[GameTransferOffer], None] | None = None,
        on_progress: Callable[[GameTransferProgress], None] | None = None,
        on_committed: Callable[[StandaloneGame, GameTransferOffer, str], None] | None = None,
        catalog_provider: Callable[[], list[StandaloneGame]] | None = None,
        artwork_provider: Callable[[StandaloneGame], dict[str, Path]] | None = None,
        extras_provider: Callable[[StandaloneGame], tuple[str, str]] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._session: _ActiveReceiveSession | None = None
        self._on_offer = on_offer
        self._on_progress = on_progress
        self._on_committed = on_committed
        self._catalog_provider = catalog_provider
        self._artwork_provider = artwork_provider
        self._extras_provider = extras_provider

    @property
    def active_offer(self) -> GameTransferOffer | None:
        with self._lock:
            return self._session.offer if self._session is not None else None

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
            if sess is None or sess.offer.session_id != session_id:
                return False
            sess.state = "declined"
            sess.reason = reason
            return True

    def set_paused(self, paused: bool) -> None:
        with self._lock:
            sess = self._session
            if sess is not None and sess.state == "transferring":
                if paused and not sess.paused:
                    sess.paused = True
                    sess.paused_at = time.monotonic()
                elif not paused and sess.paused:
                    sess.paused = False
                    if sess.paused_at > 0.0 and sess.started_at > 0.0:
                        sess.started_at += time.monotonic() - sess.paused_at
                    sess.paused_at = 0.0

    def cancel_active(self) -> None:
        with self._lock:
            if self._session is not None and self._session.state not in ("committed", "declined"):
                self._session.state = "cancelled"
                self._session.reason = "cancelled"
                self._session.discard_partial()

    def _emit_progress(self, sess: _ActiveReceiveSession, phase: str) -> None:
        if self._on_progress is None:
            return
        now = sess.paused_at if (sess.paused and sess.paused_at > 0.0) else time.monotonic()
        elapsed = max(0.001, now - (sess.started_at or now))
        speed = sess.bytes_transferred / elapsed if (phase == "transferring" and sess.bytes_transferred > 0) else 0.0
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
        if len(parts) == 2 and parts[1] == "pull-manifest" and method == "POST":
            self._handle_pull_manifest(req)
            return
        if len(parts) == 2 and parts[1] == "pull-file" and method == "GET":
            qs = urllib.parse.parse_qs(parsed.query)
            uid = (qs.get("uid") or [""])[0]
            rel_raw = (qs.get("path") or [""])[0]
            self._handle_pull_file(req, uid, rel_raw)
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
            if sess is None or sess.offer.session_id != sid:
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
        name = str(data.get("name") or "").strip()[:120]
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
            if sess.state != "accepted" or sess.target_library is None or sess.final_dir is None:
                req.send_error(409)
                return
            sess.last_activity = time.monotonic()
            target_lib = sess.target_library
            final_dir = sess.final_dir
            offer = sess.offer

        raw_files = data.get("files")
        if not isinstance(raw_files, list) or not 1 <= len(raw_files) <= MAX_GAME_FILES:
            req.send_error(400)
            return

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
                sha = item.get("sha256")
                if (
                    not isinstance(size, int) or isinstance(size, bool) or size < 0
                    or not isinstance(mode, int) or isinstance(mode, bool)
                    or not isinstance(sha, str) or not SHA256_RE.fullmatch(sha)
                ):
                    raise GameTransferError("Bad manifest entry fields")
                safe_mode = 0o755 if (mode & 0o111) else 0o644
                entries[rel] = GameFileEntry(rel, size, safe_mode, sha)
                total_bytes += size
        except GameTransferError:
            req.send_error(400)
            return

        if offer.exe_rel not in entries or len(entries) != offer.file_count or total_bytes != offer.total_bytes:
            req.send_error(400)
            return
        if final_dir.exists() or final_dir.is_symlink():
            req._send(409, json.dumps({"error": "already_exists"}).encode(), "application/json")
            return

        manifest_canonical = json.dumps(
            [[e.rel_path, e.size, e.sha256] for e in sorted(entries.values(), key=lambda x: x.rel_path)],
            separators=(",", ":"),
        ).encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_canonical).hexdigest()
        token = hashlib.sha256(f"{offer.peer_fp}:{manifest_sha}".encode()).hexdigest()[:16]

        target_lib.games_dir.mkdir(parents=True, exist_ok=True)
        clean_orphan_staging(target_lib.games_dir)
        staging = target_lib.games_dir / f"{STAGING_PREFIX}{token}"
        if staging.is_symlink():
            req.send_error(400)
            return
        staging.mkdir(parents=True, exist_ok=True)
        marker = staging / STAGING_MARKER
        if marker.is_symlink():
            req.send_error(400)
            return
        marker.write_text("home2play-lan-staging\n", encoding="utf-8")

        expected_rels = set(entries.keys())
        for dirpath, dirnames, filenames in os.walk(staging, topdown=False, followlinks=False):
            cur = Path(dirpath)
            for fname in filenames:
                fpath = cur / fname
                rel_s = fpath.relative_to(staging).as_posix()
                if rel_s == STAGING_MARKER:
                    continue
                if fpath.is_symlink() or rel_s not in expected_rels:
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
        verified: dict[str, tuple[int, int, int]] = {}
        already_bytes = 0
        already_files = 0
        for rel, entry in entries.items():
            dst = _ensure_no_symlink_components(staging, PurePosixPath(rel))
            if dst.is_file() and not dst.is_symlink():
                try:
                    st_dst = dst.lstat()
                    if st_dst.st_size == entry.size and _sha256_file(dst) == entry.sha256:
                        verified[rel] = (st_dst.st_ino, st_dst.st_size, st_dst.st_mtime_ns)
                        already_bytes += entry.size
                        already_files += 1
                        continue
                except OSError:
                    pass
            missing.append(rel)

        needed = sum(entries[r].size for r in missing)
        try:
            check_target_space(target_lib, needed)
        except GameTransferError:
            req._send(507, json.dumps({"error": "disk_full"}).encode(), "application/json")
            return

        with self._lock:
            sess.pausable = data.get("blocks") is True
            sess.manifest_sha = manifest_sha
            sess.manifest_files = entries
            sess.verified_files = verified
            sess.staging_dir = staging
            sess.bytes_received = already_bytes
            sess.bytes_transferred = 0
            sess.files_received = already_files
            sess.started_at = time.monotonic()
            sess.paused_at = 0.0
            sess.state = "transferring"
        self._emit_progress(sess, "transferring")
        payload = json.dumps({
            "missing": missing,
            "manifest_sha": manifest_sha,
            "blocks": sess.pausable,
            "block_size": PAUSE_BLOCK_BYTES,
        }).encode()
        req._send(200, payload, "application/json", keep_alive=True)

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

        try:
            dst = _ensure_no_symlink_components(staging, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            _ensure_no_symlink_components(staging, rel)
        except (GameTransferError, OSError):
            req.send_error(400)
            return

        if isinstance(req.rfile, lan_sync._DeadlineReader):
            req.rfile.set_idle_only(GAME_TRANSFER_IDLE_SECS)

        # Read a negotiated block before touching the partial file. A broken connection
        # leaves the last acknowledged offset and hash intact. Legacy PUTs stay streaming.
        source = req.rfile
        if sess.pausable:
            if length > PAUSE_BLOCK_BYTES:
                req.send_error(400)
                return
            block = source.read(length)
            if len(block) != length:
                req.send_error(400)
                return
            source = io.BytesIO(block)
        block_id = (rel_str, offset, length)
        # A single sequential writer owns the open file and rolling hash between blocks.
        with self._lock:
            if sess.pausable and sess.state == "transferring" and sess.last_block == block_id:
                # Response lost after a successful write. Acknowledge without appending again.
                payload = json.dumps({"ok": True, "paused": sess.paused}).encode()
                req._send(200, payload, "application/json", keep_alive=True)
                return
            partial = sess.partial
            if self._session is not sess or sess.writing or sess.state != "transferring" or (
                partial is None and offset != 0
            ) or (
                partial is not None and (partial[0] != rel_str or partial[2].tell() != offset)
            ):
                req.send_error(409)
                return
            sess.writing = True
            sess.partial = None
        handed_off = False
        tmp_path = None
        out = None
        try:
            if partial is None:
                fd, tmp_name = tempfile.mkstemp(prefix=".part-", suffix=".tmp", dir=dst.parent)
                tmp_path = Path(tmp_name)
                out = os.fdopen(fd, "wb")
                digest = hashlib.sha256()
            else:
                _, tmp_path, out, digest = partial
            remaining = length
            while remaining > 0:
                with self._lock:
                    if sess.state != "transferring":
                        raise GameTransferCancelled("Cancelled")
                chunk = source.read1(min(remaining, TRANSFER_CHUNK_BYTES))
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
                    sess.current_file = rel_str
                    sess.last_activity = time.monotonic()
                    sess.last_block = block_id
                    sess.writing = False
                self._emit_progress(sess, "transferring")
                with self._lock:
                    payload = json.dumps({"paused": sess.paused}).encode()
                req._send(200, payload, "application/json", keep_alive=True)
                return
            out.close()
            if not hmac.compare_digest(digest.hexdigest(), entry.sha256):
                req._send(400, json.dumps({"error": "hash_mismatch"}).encode(), "application/json")
                return
            with self._lock:
                if sess.state != "transferring" or self._session is not sess:
                    raise GameTransferCancelled("Cancelled")
                os.chmod(tmp_path, entry.mode)
                _ensure_no_symlink_components(staging, rel)
                os.replace(tmp_path, dst)
                st_final = dst.lstat()
                if sess.verified_files is not None:
                    sess.verified_files[rel_str] = (st_final.st_ino, st_final.st_size, st_final.st_mtime_ns)
                sess.bytes_received += length
                sess.bytes_transferred += length
                sess.files_received += 1
                sess.current_file = rel_str
                sess.last_activity = time.monotonic()
                sess.last_block = block_id
        except GameTransferCancelled:
            req._send(409, json.dumps({"error": "cancelled"}).encode(), "application/json")
            return
        except OSError as exc:
            status = 507 if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 500
            req._send(status, json.dumps({"error": "io_error"}).encode(), "application/json")
            return
        except GameTransferError:
            req.send_error(400)
            return
        finally:
            if not handed_off:
                with self._lock:
                    sess.writing = False
                if out is not None:
                    out.close()
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

        self._emit_progress(sess, "transferring")
        with self._lock:
            payload = json.dumps({"ok": True, "paused": sess.paused}).encode()
        req._send(201, payload, "application/json", keep_alive=True)

    def _handle_commit(self, req: Any, sid: str) -> None:
        if not self._drain_optional_empty_body(req):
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
                or sess.writing or sess.partial is not None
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
            staging = sess.staging_dir
            final_dir = sess.final_dir
            target_lib = sess.target_library
            offer = sess.offer
            target_mode = sess.target_mode

        self._emit_progress(sess, "committing")
        # Verify every expected file in staging (no symlinks, exact size; re-hash if inode/mtime changed).
        for rel, entry in entries.items():
            try:
                p = _ensure_no_symlink_components(staging, PurePosixPath(rel))
                st = p.lstat()
            except (GameTransferError, OSError):
                with self._lock:
                    sess.state = "transferring"
                req._send(400, json.dumps({"error": "incomplete"}).encode(), "application/json")
                return
            identity = (st.st_ino, st.st_size, st.st_mtime_ns)
            if (
                stat.S_ISLNK(st.st_mode)
                or not stat.S_ISREG(st.st_mode)
                or st.st_size != entry.size
                or (verified.get(rel) != identity and _sha256_file(p) != entry.sha256)
            ):
                with self._lock:
                    sess.state = "transferring"
                req._send(400, json.dumps({"error": "incomplete"}).encode(), "application/json")
                return

        if final_dir.exists() or final_dir.is_symlink():
            with self._lock:
                sess.state = "declined"
                sess.reason = "already_exists"
            req._send(409, json.dumps({"error": "already_exists"}).encode(), "application/json")
            return

        (staging / STAGING_MARKER).unlink(missing_ok=True)
        op_id = new_uid()
        jpath = journal_dir("lan_transfer") / f"{op_id}.json"
        write_journal(
            jpath,
            {"op_id": op_id, "name": offer.name, "staging": str(staging), "final_dir": str(final_dir)},
            "moving",
        )
        moved = False
        try:
            os.replace(staging, final_dir)
            moved = True
            exe_path = final_dir / PurePosixPath(offer.exe_rel)
            installed = install_standalone_game(
                offer.name,
                exe_path,
                final_dir,
                steam_appid=offer.steam_appid,
                winedlloverrides=offer.winedlloverrides,
                keep_in_place=True,
                library=target_lib,
                uid=new_uid(),
                source={"kind": "lan_transfer", "origin": offer.peer_device},
            )
            jpath.unlink(missing_ok=True)
        except Exception as exc:
            logging.exception("Failed to commit received game %s", offer.name)
            if moved and final_dir.is_dir() and not staging.exists():
                try:
                    os.replace(final_dir, staging)
                except OSError:
                    pass
            with self._lock:
                sess.state = "cancelled"
                sess.reason = "commit_failed"
            req._send(500, json.dumps({"error": str(exc)}).encode(), "application/json")
            return

        result = {"ok": True, "installed_dir": str(final_dir), "steam_pending": False}
        with self._lock:
            sess.state = "committed"
            sess.commit_result = result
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

    def _handle_pull_manifest(self, req: Any) -> None:
        data = self._read_json_body(req, 4096)
        if data is None:
            return
        uid = str(data.get("uid") or "").strip()
        game = self._find_catalog_game(uid)
        if game is None:
            req.send_error(404)
            return
        try:
            entries, total_bytes = scan_game_files(game)
            exe_rel = game.exe_path.resolve().relative_to(game.game_dir.resolve()).as_posix()
        except (GameTransferError, OSError, ValueError):
            req.send_error(500)
            return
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
            "files": [
                {"path": e.rel_path, "size": e.size, "mode": e.mode, "sha256": e.sha256}
                for e in entries
            ],
        }).encode("utf-8")
        req._send(200, payload, "application/json", keep_alive=True)

    def _handle_pull_file(self, req: Any, uid: str, rel_raw: str) -> None:
        if not self._drain_optional_empty_body(req):
            return
        game = self._find_catalog_game(uid)
        if game is None:
            req.send_error(404)
            return
        dir_fd: int | None = None
        fd: int | None = None
        try:
            rel = validate_rel_path(rel_raw)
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
                size = st.st_size
                req.send_response(200)
                req.send_header("Content-Type", "application/octet-stream")
                req.send_header("Content-Length", str(size))
                req.send_header("Connection", "keep-alive")
                req.end_headers()
                remaining = size
                while remaining > 0:
                    chunk = fh.read(min(remaining, TRANSFER_CHUNK_BYTES))
                    if not chunk:
                        break
                    req.wfile.write(chunk)
                    remaining -= len(chunk)
                req.wfile.flush()
        except OSError:
            req.close_connection = True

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
                sess.discard_partial()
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

    def _ensure_connected(self, timeout: float) -> http.client.HTTPSConnection:
        if self._conn is not None and self._conn.sock is not None:
            self._conn.sock.settimeout(timeout)
            return self._conn
        self.close()
        conn = http.client.HTTPSConnection(self.host, self.port, context=self.context, timeout=timeout)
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
        self._conn = conn
        return conn

    def json_request(
        self, method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = 30.0,
    ) -> tuple[int, dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        for attempt in range(2):
            conn = self._ensure_connected(timeout)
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
                resp = conn.getresponse()
                raw = resp.read(MAX_GAME_MANIFEST_BYTES)
                status = resp.status
                if resp.will_close:
                    self.close()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return status, parsed if isinstance(parsed, dict) else {}
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt == 1:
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
        file_obj: Any | None = None,
    ) -> tuple[int, dict[str, Any]]:
        reported = 0
        for attempt in range(2):
            conn = self._ensure_connected(GAME_TRANSFER_IDLE_SECS)
            try:
                conn.putrequest("PUT", path)
                conn.putheader("X-home2play-Protocol", lan_sync.PROTO_VERSION)
                conn.putheader("X-Peer-Id", self.peer_id)
                conn.putheader("Content-Length", str(size))
                if offset:
                    conn.putheader("X-File-Offset", str(offset))
                conn.putheader("Connection", "keep-alive")
                conn.endheaders()
                if conn.sock is not None:
                    conn.sock.settimeout(GAME_TRANSFER_IDLE_SECS)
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
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return status, parsed if isinstance(parsed, dict) else {}
            except GameTransferCancelled:
                raise
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt == 1:
                    raise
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
    ) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        for attempt in range(2):
            conn = self._ensure_connected(GAME_TRANSFER_IDLE_SECS)
            tmp_path: Path | None = None
            out = None
            try:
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
                if resp.status != 200:
                    resp.read(4096)
                    if resp.will_close:
                        self.close()
                    raise GameTransferError(f"Download failed (HTTP {resp.status})")
                cl = _strict_content_length(resp.headers)
                if cl is None or cl != expected_size:
                    self.close()
                    raise GameTransferError("Unexpected file size from peer")
                fd, tmp_name = tempfile.mkstemp(prefix=".part-", suffix=".tmp", dir=dst.parent)
                tmp_path = Path(tmp_name)
                out = os.fdopen(fd, "wb")
                digest = hashlib.sha256()
                remaining = expected_size
                while remaining > 0:
                    if cancelled is not None and cancelled():
                        self.close()
                        raise GameTransferCancelled("Transfer cancelled")
                    chunk = resp.read(min(remaining, TRANSFER_CHUNK_BYTES))
                    if not chunk:
                        self.close()
                        raise GameTransferError("Unexpected EOF during download")
                    out.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                    if on_chunk is not None:
                        on_chunk(len(chunk))
                out.flush()
                out.close()
                out = None
                if resp.will_close:
                    self.close()
                if not hmac.compare_digest(digest.hexdigest(), expected_sha256):
                    raise GameTransferError("Downloaded file hash mismatch")
                os.chmod(tmp_path, mode)
                os.replace(tmp_path, dst)
                tmp_path = None
                return
            except GameTransferCancelled:
                raise
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt == 1:
                    raise
            finally:
                if out is not None:
                    out.close()
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
        raise GameTransferError("Download failed")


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

        st, resp = client.json_request("POST", "/game-transfer/offer", offer_payload, timeout=20.0)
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

        # 3. Hash game files and exchange manifest (gets missing list for resume).
        last_hash_emit = 0.0

        def _hash_prog(done: int, tot: int, rel: str) -> None:
            nonlocal last_hash_emit
            if on_progress is None:
                return
            now = time.monotonic()
            if done == 0 or rel == "" or done >= tot or (now - last_hash_emit) >= 0.05:
                last_hash_emit = now
                on_progress(GameTransferProgress("hashing", done, tot, 0, file_count, rel))

        entries, exact_total = scan_game_files(game, cancelled=cancelled, on_progress=_hash_prog)
        manifest_payload = {
            "blocks": True,
            "files": [
                {"path": e.rel_path, "size": e.size, "mode": e.mode, "sha256": e.sha256}
                for e in entries
            ]
        }
        st, m_resp = client.json_request(
            "POST", f"/game-transfer/{session_id}/manifest", manifest_payload, timeout=120.0,
        )
        if st == 507:
            raise GameTransferError(tr("game_transfer.err_disk_full"))
        if st == 409:
            raise GameTransferError(tr("game_transfer.err_already_exists", name=game.name))
        if st != 200 or not isinstance(m_resp.get("missing"), list):
            raise GameTransferError(tr("game_transfer.err_manifest_failed", status=st))

        missing_set = set(m_resp["missing"])
        to_send = [e for e in entries if e.rel_path in missing_set]
        skipped_files = len(entries) - len(to_send)
        skipped_bytes = sum(e.size for e in entries if e.rel_path not in missing_set)

        # 4. Stream missing files over Keep-Alive TLS 1.3 connection.
        bytes_done = skipped_bytes
        bytes_sent = 0
        files_done = skipped_files
        started = time.monotonic()
        root = game.game_dir.resolve()

        pausable = m_resp.get("blocks") is True
        raw_block_size = m_resp.get("block_size")
        if isinstance(raw_block_size, int) and not isinstance(raw_block_size, bool) and raw_block_size > 0:
            negotiated_block_size = min(PAUSE_BLOCK_BYTES, raw_block_size)
        else:
            negotiated_block_size = min(PAUSE_BLOCK_BYTES, LEGACY_PAUSE_BLOCK_BYTES)

        def wait_if_paused(remote: bool) -> None:
            nonlocal started
            if not pausable or (not remote and not (paused and paused())):
                return
            pause_start = time.monotonic()
            next_poll = pause_start
            if remote and on_progress:
                on_progress(GameTransferProgress("remote_pause", bytes_done, exact_total, files_done, len(entries)))
            while remote or (paused and paused()):
                if cancelled and cancelled():
                    raise GameTransferCancelled("Transfer cancelled")
                if time.monotonic() >= next_poll:
                    query = "?paused=1" if paused and paused() else ""
                    status, info = client.json_request("GET", f"/game-transfer/{session_id}/status{query}")
                    if status != 200 or info.get("status") != "transferring":
                        raise GameTransferCancelled("Transfer cancelled")
                    remote = bool(info.get("paused"))
                    next_poll = time.monotonic() + (0.5 if remote else 5.0)
                time.sleep(0.1)
            started += time.monotonic() - pause_start

        for entry in to_send:
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            fpath = root / PurePosixPath(entry.rel_path)
            enc_path = urllib.parse.quote(entry.rel_path, safe="/")

            def _on_chunk(n: int, _rel: str = entry.rel_path, _done_files: int = files_done) -> None:
                nonlocal bytes_done, bytes_sent
                bytes_done += n
                bytes_sent += n
                if on_progress is not None:
                    elapsed = max(0.001, time.monotonic() - started)
                    on_progress(GameTransferProgress(
                        "transferring",
                        bytes_done,
                        exact_total,
                        _done_files,
                        len(entries),
                        _rel,
                        bytes_sent / elapsed,
                        pausable=pausable,
                    ))

            block_size = negotiated_block_size if pausable else max(1, entry.size)
            fd = os.open(str(fpath), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as fh:
                for offset in range(0, max(1, entry.size), block_size):
                    wait_if_paused(False)
                    st, f_resp = client.put_file(
                        f"/game-transfer/{session_id}/file?path={enc_path}",
                        fpath,
                        min(block_size, entry.size - offset),
                        offset=offset,
                        cancelled=cancelled,
                        on_chunk=_on_chunk,
                        file_obj=fh,
                    )
                    if st not in (200, 201):
                        break
                    wait_if_paused(bool(f_resp.get("paused")))
            if st == 507:
                raise GameTransferError(tr("game_transfer.err_disk_full"))
            if st not in (200, 201):
                raise GameTransferError(
                    tr("game_transfer.err_file_failed", file=entry.rel_path, status=st, detail=f_resp.get("error", ""))
                )
            files_done += 1
            if on_progress is not None:
                elapsed = max(0.001, time.monotonic() - started)
                on_progress(GameTransferProgress(
                    "transferring",
                    bytes_done,
                    exact_total,
                    files_done,
                    len(entries),
                    entry.rel_path,
                    bytes_sent / elapsed,
                    pausable=pausable,
                ))

        # 5. Atomic idempotent commit on receiver.
        if on_progress is not None:
            on_progress(GameTransferProgress("committing", exact_total, exact_total, len(entries), len(entries)))
        st, c_resp = client.json_request("POST", f"/game-transfer/{session_id}/commit", None, timeout=120.0)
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
    try:
        if on_progress is not None:
            on_progress(
                GameTransferProgress("hashing", 0, remote_game.total_bytes, 0, remote_game.file_count, pausable=False)
            )
        st, data = client.json_request(
            "POST", "/game-transfer/pull-manifest", {"uid": remote_game.uid}, timeout=180.0,
        )
        if st != 200 or not isinstance(data.get("files"), list):
            raise GameTransferError(tr("game_transfer.err_manifest_failed", status=st))

        name = str(data.get("name") or remote_game.name).strip()[:120]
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
            sha = item.get("sha256")
            if (
                not isinstance(size, int) or isinstance(size, bool) or size < 0
                or not isinstance(mode, int) or isinstance(mode, bool)
                or not isinstance(sha, str) or not SHA256_RE.fullmatch(sha)
            ):
                raise GameTransferError("Bad manifest entry")
            entries.append(GameFileEntry(rel, size, 0o755 if (mode & 0o111) else 0o644, sha))
            total_bytes += size
        if not any(e.rel_path == exe_rel for e in entries):
            raise GameTransferError(tr("game_transfer.err_missing_exe"))

        manifest_canonical = json.dumps(
            [[e.rel_path, e.size, e.sha256] for e in sorted(entries, key=lambda x: x.rel_path)],
            separators=(",", ":"),
        ).encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_canonical).hexdigest()
        token = hashlib.sha256(f"{pinned_fp}:{manifest_sha}".encode()).hexdigest()[:16]

        target_library.games_dir.mkdir(parents=True, exist_ok=True)
        clean_orphan_staging(target_library.games_dir)
        staging = target_library.games_dir / f"{STAGING_PREFIX}{token}"
        if staging.is_symlink():
            raise GameTransferError("Staging path is a symlink")
        staging.mkdir(parents=True, exist_ok=True)
        marker = staging / STAGING_MARKER
        if marker.is_symlink():
            raise GameTransferError("Staging marker is a symlink")
        marker.write_text("home2play-lan-staging\n", encoding="utf-8")

        expected_rels = {e.rel_path for e in entries}
        for dirpath, dirnames, filenames in os.walk(staging, topdown=False, followlinks=False):
            cur = Path(dirpath)
            for fname in filenames:
                fpath = cur / fname
                rel_s = fpath.relative_to(staging).as_posix()
                if rel_s == STAGING_MARKER:
                    continue
                if fpath.is_symlink() or rel_s not in expected_rels:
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
        for entry in entries:
            dst = _ensure_no_symlink_components(staging, PurePosixPath(entry.rel_path))
            if dst.is_file() and not dst.is_symlink():
                try:
                    if dst.lstat().st_size == entry.size and _sha256_file(dst, cancelled=cancelled) == entry.sha256:
                        skipped_files += 1
                        bytes_done += entry.size
                        continue
                except OSError:
                    pass
            to_fetch.append(entry)

        check_target_space(target_library, sum(e.size for e in to_fetch))

        started = time.monotonic()
        bytes_pulled = 0
        files_done = skipped_files
        enc_uid = urllib.parse.quote(remote_game.uid, safe="")

        for entry in to_fetch:
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            dst = _ensure_no_symlink_components(staging, PurePosixPath(entry.rel_path))
            enc_path = urllib.parse.quote(entry.rel_path, safe="/")

            def _on_chunk(n: int, _rel: str = entry.rel_path, _fd: int = files_done) -> None:
                nonlocal bytes_done, bytes_pulled
                bytes_done += n
                bytes_pulled += n
                if on_progress is not None:
                    elapsed = max(0.001, time.monotonic() - started)
                    on_progress(GameTransferProgress(
                        "transferring", bytes_done, total_bytes, _fd, len(entries), _rel,
                        bytes_pulled / elapsed, pausable=False,
                    ))

            client.get_file_to_path(
                f"/game-transfer/pull-file?uid={enc_uid}&path={enc_path}",
                dst, entry.size, entry.sha256, entry.mode,
                cancelled=cancelled, on_chunk=_on_chunk,
            )
            files_done += 1
            if on_progress is not None:
                elapsed = max(0.001, time.monotonic() - started)
                on_progress(GameTransferProgress(
                    "transferring", bytes_done, total_bytes, files_done, len(entries), entry.rel_path,
                    bytes_pulled / elapsed, pausable=False,
                ))

        if on_progress is not None:
            on_progress(
                GameTransferProgress("committing", total_bytes, total_bytes, len(entries), len(entries), pausable=False)
            )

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

        (staging / STAGING_MARKER).unlink(missing_ok=True)
        op_id = new_uid()
        jpath = journal_dir("lan_transfer") / f"{op_id}.json"
        write_journal(
            jpath,
            {"op_id": op_id, "name": name, "staging": str(staging), "final_dir": str(final_dir)},
            "moving",
        )
        moved = False
        try:
            os.replace(staging, final_dir)
            moved = True
            exe_path = final_dir / PurePosixPath(exe_rel)
            installed = install_standalone_game(
                name,
                exe_path,
                final_dir,
                steam_appid=steam_appid,
                winedlloverrides=offer.winedlloverrides,
                keep_in_place=True,
                library=target_library,
                uid=new_uid(),
                source={"kind": "lan_transfer", "origin": trusted["device"]},
            )
            jpath.unlink(missing_ok=True)
        except Exception:
            if moved and final_dir.is_dir() and not staging.exists():
                try:
                    os.replace(final_dir, staging)
                except OSError:
                    pass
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
    finally:
        client.close()
