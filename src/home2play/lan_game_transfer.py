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
import json
import logging
import os
import secrets
import stat
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .fsutil import SleepInhibitor, _safe_chmod, is_battery_low, sanitize_dir_name
from .lan_transfer import protocol
from .lan_transfer import staging as _staging
from .lan_transfer.client_pull import (
    _games_match as _games_match,
)
from .lan_transfer.client_pull import (
    fetch_remote_catalog as fetch_remote_catalog,
)
from .lan_transfer.client_pull import (
    fetch_remote_plan as fetch_remote_plan,
)
from .lan_transfer.client_pull import (
    plan_sync_all_games as plan_sync_all_games,
)
from .lan_transfer.client_pull import (
    pull_game_from_peer as pull_game_from_peer,
)
from .lan_transfer.client_push import (
    send_game_to_peer as send_game_to_peer,
)
from .lan_transfer.protocol import (
    ALLOWED_ART_SUFFIXES,
    ALLOWED_COVER_EXTS,
    BATTERY_CHECK_INTERVAL_SECS,
    GAME_TRANSFER_IDLE_SECS,
    MAX_COVER_BYTES,
    MAX_GAME_FILES,
    MAX_GAME_MANIFEST_BYTES,
    MAX_OFFER_BYTES,
    PARALLEL_WORKERS,
    SESSION_ID_RE,
    SESSION_IDLE_EXPIRE_SECS,
    SHA256_RE,
    STAGING_MARKER,
    STAGING_PREFIX,
    GameFileEntry,
    GamePullRequest,
    GameTransferCancelled,
    GameTransferError,
    GameTransferOffer,
    GameTransferProgress,
)
from .lan_transfer.protocol import (
    EXCLUDED_TOP_FILES as EXCLUDED_TOP_FILES,
)
from .lan_transfer.protocol import (
    MIN_FREE_GAME_BYTES as MIN_FREE_GAME_BYTES,
)
from .lan_transfer.protocol import (
    MIN_FREE_INTERNAL_BYTES as MIN_FREE_INTERNAL_BYTES,
)
from .lan_transfer.protocol import (
    ORPHAN_STAGING_AGE_SECS as ORPHAN_STAGING_AGE_SECS,
)
from .lan_transfer.protocol import (
    SPEED_WINDOW_SECS as SPEED_WINDOW_SECS,
)
from .lan_transfer.protocol import (
    DestinationSpace as DestinationSpace,
)
from .lan_transfer.protocol import (
    GameTransferResult as GameTransferResult,
)
from .lan_transfer.protocol import (
    RemoteGameInfo as RemoteGameInfo,
)
from .lan_transfer.protocol import _ensure_no_symlink_components as _ensure_no_symlink_components
from .lan_transfer.protocol import _eq_const as _eq_const
from .lan_transfer.protocol import _expected_part_rels as _expected_part_rels
from .lan_transfer.protocol import _part_path_for as _part_path_for
from .lan_transfer.protocol import _sleep_interruptible as _sleep_interruptible
from .lan_transfer.protocol import _SpeedMeter as _SpeedMeter
from .lan_transfer.protocol import _staging_token as _staging_token
from .lan_transfer.protocol import _strict_content_length as _strict_content_length
from .lan_transfer.protocol import _TransientTransferError as _TransientTransferError
from .lan_transfer.protocol import validate_rel_path as validate_rel_path
from .lan_transfer.staging import (
    _free_space as _free_space,
)
from .lan_transfer.staging import (
    _sha256_file as _sha256_file,
)
from .lan_transfer.staging import (
    _staging_latest_mtime as _staging_latest_mtime,
)
from .lan_transfer.staging import (
    _strip_received_optiscaler as _strip_received_optiscaler,
)
from .lan_transfer.staging import (
    check_target_space as check_target_space,
)
from .lan_transfer.staging import (
    clean_orphan_staging as clean_orphan_staging,
)
from .lan_transfer.staging import (
    default_receive_library as default_receive_library,
)
from .lan_transfer.staging import (
    destination_space as destination_space,
)
from .lan_transfer.staging import (
    finalize_staged_game,
)
from .lan_transfer.staging import (
    quick_game_size as quick_game_size,
)
from .lan_transfer.staging import (
    reconcile_lan_transfer as reconcile_lan_transfer,
)
from .lan_transfer.staging import (
    scan_game_files as scan_game_files,
)
from .lan_transfer.staging import (
    scan_game_files_fast as scan_game_files_fast,
)
from .lan_transport import (
    DeadlineReader,
    PinnedKeepAliveClient,
    hash_prefix,
)
from .library import Library
from .operations import journal_dir as journal_dir
from .standalone import StandaloneGame

_PinnedKeepAliveClient = PinnedKeepAliveClient
_hash_prefix = hash_prefix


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
            if not (keep_large and pos >= protocol.PERSIST_PART_MIN_BYTES):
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
        if isinstance(req.rfile, DeadlineReader):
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
            if isinstance(req.rfile, DeadlineReader):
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
                    aligned = (psz // protocol.TRANSFER_CHUNK_BYTES) * protocol.TRANSFER_CHUNK_BYTES
                    if protocol.PERSIST_PART_MIN_BYTES <= aligned < entry.size:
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
            "block_size": protocol.PAUSE_BLOCK_BYTES,
            "parallel": True,
            "max_parallel": PARALLEL_WORKERS,
        }).encode()
        req._send(200, payload, "application/json", keep_alive=True)

    @staticmethod
    def _drain_stream(source: Any, length: int) -> bool:
        remaining = length
        while remaining > 0:
            chunk = source.read1(min(remaining, protocol.TRANSFER_CHUNK_BYTES))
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
        if sess.pausable and length > protocol.PAUSE_BLOCK_BYTES:
            req.send_error(400)
            return

        try:
            dst = _ensure_no_symlink_components(staging, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            _ensure_no_symlink_components(staging, rel)
        except (GameTransferError, OSError):
            req.send_error(400)
            return

        if isinstance(req.rfile, DeadlineReader):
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
                            offset >= protocol.PERSIST_PART_MIN_BYTES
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
                    chunk = req.rfile.read1(min(remaining, protocol.TRANSFER_CHUNK_BYTES))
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
                    and written_pos >= protocol.PERSIST_PART_MIN_BYTES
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

        try:
            installed = finalize_staged_game(
                staging=staging,
                final_dir=final_dir,
                name=offer.name,
                exe_rel=offer.exe_rel,
                steam_appid=offer.steam_appid,
                winedlloverrides=offer.winedlloverrides,
                target_library=target_lib,
                origin_device=offer.peer_device,
                install_fn=_staging.install_standalone_game,
                replace_fn=os.replace,
            )
        except Exception:
            logging.exception("Failed to commit received game %s", offer.name)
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
                entries, total_bytes = _staging.scan_game_files_fast(game, cancelled=_is_pull_cancelled)
            else:
                entries, total_bytes = _staging.scan_game_files(game, cancelled=_is_pull_cancelled)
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
            "block_size": protocol.PAUSE_BLOCK_BYTES,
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
        if is_ranged and (req_offset < 0 or req_block_len <= 0 or req_block_len > protocol.PAUSE_BLOCK_BYTES):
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
                    chunk = fh.read(min(remaining, protocol.TRANSFER_CHUNK_BYTES))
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
