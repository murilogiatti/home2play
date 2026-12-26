"""Pull-side HTTP handlers for GameReceiveController (mixed into server.py)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..fsutil import is_battery_low
from ..standalone import StandaloneGame
from . import protocol
from . import staging as _staging
from .protocol import (
    ALLOWED_ART_SUFFIXES,
    ALLOWED_COVER_EXTS,
    BATTERY_CHECK_INTERVAL_SECS,
    GAME_TRANSFER_IDLE_SECS,
    MAX_COVER_BYTES,
    MAX_GAME_FILES,
    MAX_GAME_MANIFEST_BYTES,
    SESSION_ID_RE,
    SESSION_IDLE_EXPIRE_SECS,
    SHA256_RE,
    GamePullRequest,
    GameTransferCancelled,
    GameTransferError,
    _ActivePullSession,
    _ensure_no_symlink_components,
    _eq_const,
    validate_rel_path,
)
from .staging import _sha256_file, destination_space, quick_game_size

if TYPE_CHECKING:
    import threading


class _PullHandlersMixin:
    if TYPE_CHECKING:
        _lock: threading.Lock
        _pull: _ActivePullSession | None
        _approved_pull_peers: dict[str, float]
        _catalog_provider: Callable[[], list[StandaloneGame]] | None
        _on_pull_request: Callable[[GamePullRequest], None] | None
        _artwork_provider: Callable[[StandaloneGame], dict[str, Path]] | None
        _extras_provider: Callable[[StandaloneGame], tuple[str, str]] | None

        def _sync_inhibitor(self) -> None: ...
        def _emit_pull_progress(self, pull: _ActivePullSession, phase: str, *, force: bool = False) -> None: ...
        def _read_json_body(self, req: Any, max_bytes: int) -> dict[str, Any] | None: ...
        def _drain_optional_empty_body(self, req: Any) -> bool: ...
        def set_paused(self, paused: bool) -> None: ...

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
            space = destination_space(_staging.default_receive_library())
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
