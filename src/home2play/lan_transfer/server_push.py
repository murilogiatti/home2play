"""Push-side HTTP handlers for GameReceiveController (mixed into server.py)."""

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
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from ..fsutil import _safe_chmod, is_battery_low
from ..lan_transport import DeadlineReader
from ..lan_transport import hash_prefix as _hash_prefix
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
    MAX_OFFER_BYTES,
    PARALLEL_WORKERS,
    SESSION_IDLE_EXPIRE_SECS,
    SHA256_RE,
    STAGING_MARKER,
    STAGING_PREFIX,
    GameFileEntry,
    GameTransferCancelled,
    GameTransferError,
    GameTransferOffer,
    GameTransferProgress,
    _ActiveReceiveSession,
    _ensure_no_symlink_components,
    _expected_part_rels,
    _part_path_for,
    _staging_token,
    _strict_content_length,
    validate_rel_path,
)
from .staging import _sha256_file, check_target_space, clean_orphan_staging, finalize_staged_game

if TYPE_CHECKING:
    import threading


class _PushHandlersMixin:
    if TYPE_CHECKING:
        _lock: threading.Lock
        _session: _ActiveReceiveSession | None
        _on_offer: Callable[[GameTransferOffer], None] | None
        _on_progress: Callable[[GameTransferProgress], None] | None
        _on_committed: Callable[[StandaloneGame, GameTransferOffer, str], None] | None

        def _sync_inhibitor(self) -> None: ...
        def _emit_progress(self, sess: _ActiveReceiveSession, phase: str) -> None: ...
        def _read_json_body(self, req: Any, max_bytes: int) -> dict[str, Any] | None: ...
        def _verify_session(self, req: Any, sid: str) -> _ActiveReceiveSession | None: ...
        def _drain_optional_empty_body(self, req: Any) -> bool: ...
        def set_paused(self, paused: bool) -> None: ...

        @staticmethod
        def _drain_stream(source: Any, length: int) -> bool: ...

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
        try:
            req._send(200, json.dumps(result).encode(), "application/json", keep_alive=True)
        finally:
            self._emit_progress(sess, "done")
            if self._on_committed is not None:
                try:
                    self._on_committed(installed, offer, target_mode)
                except Exception:
                    logging.exception("Post-commit callback failed for %s", offer.name)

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
