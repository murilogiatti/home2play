"""Client-side LAN game push workflow (send_game_to_peer)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import os
import threading
import time
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any

from .. import lan_sync
from ..fsutil import CopyCancelledError, SleepInhibitor, is_battery_low
from ..i18n import tr
from ..lan_transport import PinnedKeepAliveClient as _PinnedKeepAliveClient
from ..lan_transport import client_ssl_context
from ..lan_transport import hash_prefix as _hash_prefix
from ..standalone import StandaloneGame
from . import protocol, staging
from .protocol import (
    ALLOWED_ART_SUFFIXES,
    ALLOWED_COVER_EXTS,
    BATTERY_CHECK_INTERVAL_SECS,
    LEGACY_PAUSE_BLOCK_BYTES,
    MAX_COVER_BYTES,
    OFFER_POLL_SECS,
    OFFER_WAIT_TIMEOUT_SECS,
    PARALLEL_WORKERS,
    SHA256_RE,
    GameFileEntry,
    GameTransferCancelled,
    GameTransferError,
    GameTransferProgress,
    GameTransferResult,
    _SpeedMeter,
)
from .staging import _sha256_file, quick_game_size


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
    context = client_ssl_context(lan_sync.ensure_device_tls(trusted_path))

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

        entries, exact_total = staging.scan_game_files_fast(game, cancelled=cancelled)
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
            entries, exact_total = staging.scan_game_files(game, cancelled=cancelled, on_progress=_hash_prog)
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
            negotiated_block_size = min(protocol.PAUSE_BLOCK_BYTES, raw_block_size)
        else:
            negotiated_block_size = min(protocol.PAUSE_BLOCK_BYTES, LEGACY_PAUSE_BLOCK_BYTES)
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
                            chunk_bytes=protocol.TRANSFER_CHUNK_BYTES,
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

        small_cap = (
            min(protocol.SMALL_FILE_THRESHOLD, negotiated_block_size)
            if pausable
            else protocol.SMALL_FILE_THRESHOLD
        )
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


