"""Server-side controller for /game-transfer/* endpoints (single owner of self._lock and sessions)."""

from __future__ import annotations

import hmac
import json
import logging
import threading
import time
import urllib.parse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..fsutil import SleepInhibitor, sanitize_dir_name
from ..lan_transport import DeadlineReader
from ..library import Library
from ..standalone import StandaloneGame
from . import protocol
from .protocol import (
    GAME_TRANSFER_IDLE_SECS,
    SESSION_ID_RE,
    GamePullRequest,
    GameTransferOffer,
    GameTransferProgress,
    _ActivePullSession,
    _ActiveReceiveSession,
    _eq_const,
    _strict_content_length,
)
from .server_pull import _PullHandlersMixin
from .server_push import _PushHandlersMixin


class GameReceiveController(_PushHandlersMixin, _PullHandlersMixin):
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

    @staticmethod
    def _drain_stream(source: Any, length: int) -> bool:
        remaining = length
        while remaining > 0:
            chunk = source.read1(min(remaining, protocol.TRANSFER_CHUNK_BYTES))
            if not chunk:
                return False
            remaining -= len(chunk)
        return True
