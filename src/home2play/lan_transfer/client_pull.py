"""Client-side LAN game pull workflow, remote catalog and Sync All planning."""

from __future__ import annotations

import base64
import os
import threading
import time
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any

from .. import lan_sync
from ..fsutil import SleepInhibitor, is_battery_low, sanitize_dir_name
from ..i18n import tr
from ..lan_transport import PinnedKeepAliveClient as _PinnedKeepAliveClient
from ..lan_transport import client_ssl_context
from ..library import Library
from ..standalone import StandaloneGame
from . import protocol
from . import staging as _staging
from .protocol import (
    ALLOWED_ART_SUFFIXES,
    ALLOWED_COVER_EXTS,
    BATTERY_CHECK_INTERVAL_SECS,
    MAX_COVER_BYTES,
    MAX_GAME_FILES,
    OFFER_POLL_SECS,
    OFFER_WAIT_TIMEOUT_SECS,
    PARALLEL_WORKERS,
    SHA256_RE,
    STAGING_MARKER,
    STAGING_PREFIX,
    DestinationSpace,
    GameFileEntry,
    GameTransferCancelled,
    GameTransferError,
    GameTransferOffer,
    GameTransferProgress,
    GameTransferResult,
    RemoteGameInfo,
    _ensure_no_symlink_components,
    _expected_part_rels,
    _part_path_for,
    _SpeedMeter,
    _staging_token,
    validate_rel_path,
)
from .staging import _sha256_file, check_target_space, clean_orphan_staging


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
    context = client_ssl_context(lan_sync.ensure_device_tls(trusted_path))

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
    context = client_ssl_context(lan_sync.ensure_device_tls(trusted_path))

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
                    if protocol.PERSIST_PART_MIN_BYTES <= psz < entry.size:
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
            min(protocol.PAUSE_BLOCK_BYTES, raw_pull_bs)
            if (isinstance(raw_pull_bs, int) and not isinstance(raw_pull_bs, bool) and raw_pull_bs > 0)
            else protocol.PAUSE_BLOCK_BYTES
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
                    chunk_bytes=protocol.TRANSFER_CHUNK_BYTES,
                    persist_part_min_bytes=protocol.PERSIST_PART_MIN_BYTES,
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
        small_cap = (
            min(protocol.SMALL_FILE_THRESHOLD, pull_block_size)
            if pull_blocks
            else protocol.SMALL_FILE_THRESHOLD
        )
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

        installed = _staging.finalize_staged_game(
            staging=staging,
            final_dir=final_dir,
            name=name,
            exe_rel=exe_rel,
            steam_appid=steam_appid,
            winedlloverrides=offer.winedlloverrides,
            target_library=target_library,
            origin_device=trusted["device"],
            install_fn=_staging.install_standalone_game,
            replace_fn=os.replace,
        )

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
