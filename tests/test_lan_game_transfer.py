"""End-to-end and security tests for direct LAN game transfer over TLS 1.3 Keep-Alive."""

from __future__ import annotations

import http.client
import json
from pathlib import Path

import pytest

from home2play import lan_game_transfer as lgt
from home2play import lan_sync
from home2play.lan_service import LanService
from home2play.lan_transfer import protocol as lgt_protocol
from home2play.lan_transfer import staging as lgt_staging
from home2play.library import ensure_library
from home2play.manifest import find_manifest, read_manifest_fields
from home2play.standalone import StandaloneGame


def _pair_devices(server: lan_sync.LanSyncServer, client_trusted: Path) -> str:
    server.open_pairing()

    def confirm(_device: str, _sas: str) -> bool:
        act = server.activity
        assert act.pending_pair_id
        assert server.confirm_pairing(act.pending_pair_id, True)
        return True

    return lan_sync.pair_with_peer(f"127.0.0.1:{server.port}", confirm, trusted_path=client_trusted)


def _make_source_game(root: Path, name: str = "Demo Game") -> StandaloneGame:
    game_dir = root / "Games" / name
    (game_dir / "Binaries").mkdir(parents=True)
    exe = game_dir / "Binaries" / "Game.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 4096)
    (game_dir / "data.pak").write_bytes(b"PAKDATA" * 10000)
    # Local files that must never be transferred:
    (game_dir / ".deckinstall.json").write_text('{"schema":2}', encoding="utf-8")
    (game_dir / "launch.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    return StandaloneGame(
        name=name,
        game_dir=game_dir,
        exe_path=exe,
        prefix_dir=root / "Prefixes" / "src-uid-1",
        proton_name="",
        launch_options="",
        desktop_file=None,
        launch_script=game_dir / "launch.sh",
        uid="src-uid-1",
        steam_appid=2537270,
        winedlloverrides="dxgi=n,b",
    )


def test_validate_rel_path_rejects_traversal_and_reserved() -> None:
    assert lgt.validate_rel_path("Binaries/Game.exe").as_posix() == "Binaries/Game.exe"
    for bad in ("", "/abs/path", "../escape", "a/../../b", "a\\b", ".deckinstall.json", "launch.sh", ".lan-recv-abc/x"):
        with pytest.raises(lgt.GameTransferError):
            lgt.validate_rel_path(bad)


def test_end_to_end_transfer_keep_alive_and_new_uid(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))

    src_game = _make_source_game(tmp_path / "sender_lib")
    dst_lib = ensure_library(tmp_path / "receiver_lib", internal=True)
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"

    committed_games: list[StandaloneGame] = []

    def on_offer(offer: lgt.GameTransferOffer) -> None:
        assert controller.accept_offer(offer.session_id, dst_lib, mode="standalone")

    controller = lgt.GameReceiveController(
        on_offer=on_offer,
        on_committed=lambda g, _o, _p: committed_games.append(g),
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer_id = _pair_devices(lease.server, client_trusted)
        res = lgt.send_game_to_peer(
            peer_id,
            src_game,
            note="Great game",
            status_code="playing",
            trusted_path=client_trusted,
        )

    assert res.game_name == "Demo Game"
    assert res.files_sent == 2
    assert res.files_skipped == 0
    assert len(committed_games) == 1

    installed = committed_games[0]
    assert installed.uid != src_game.uid  # receiver assigns fresh local UID
    assert (installed.game_dir / "Binaries" / "Game.exe").is_file()
    assert (installed.game_dir / "data.pak").read_bytes() == b"PAKDATA" * 10000
    mpath = find_manifest(installed.game_dir)
    assert mpath is not None
    fields = read_manifest_fields(mpath)
    assert fields is not None
    assert fields["steam_appid"] == 2537270
    assert fields["winedlloverrides"] == "dxgi=n,b"


def test_resume_skips_already_staged_files_and_idempotent_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))

    src_game = _make_source_game(tmp_path / "sender_lib", name="Resume Game")
    dst_lib = ensure_library(tmp_path / "receiver_lib", internal=True)
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"

    # Pre-populate staging with data.pak already downloaded from an interrupted run.
    entries, _ = lgt.scan_game_files(src_game)
    _, _, client_fp = lan_sync._ensure_device_tls(client_trusted)
    token = lgt._staging_token(client_fp, entries)
    staging = dst_lib.games_dir / f"{lgt.STAGING_PREFIX}{token}"
    staging.mkdir(parents=True)
    (staging / "data.pak").write_bytes(b"PAKDATA" * 10000)

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dst_lib),
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer_id = _pair_devices(lease.server, client_trusted)
        res = lgt.send_game_to_peer(peer_id, src_game, trusted_path=client_trusted)
        assert res.files_skipped == 1
        assert res.files_sent == 1

        # Second commit call on the same session must be idempotent (200 OK).
        sess = controller._session
        assert sess is not None
        client_id = lan_sync.get_self_device_id(client_trusted)
        ctx = lan_sync._client_ssl_context(lan_sync._ensure_device_tls(client_trusted))
        status, body, _, _ = lan_sync._https_request(
            "127.0.0.1", lease.server.port, "POST", f"/game-transfer/{sess.offer.session_id}/commit",
            context=ctx, peer_id=client_id, expected_fp=lease.server.cert_fp, body=b"{}",
        )
        assert status == 200
        assert json.loads(body)["ok"] is True


def test_peer_without_game_receive_capability_fails_clearly(tmp_path: Path) -> None:
    src_game = _make_source_game(tmp_path / "sender_lib")
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)
    with svc.acquire("pairing") as lease:
        peer_id = _pair_devices(lease.server, client_trusted)
        with pytest.raises(lgt.GameTransferError):
            lgt.send_game_to_peer(peer_id, src_game, trusted_path=client_trusted)


@pytest.mark.parametrize("side", ["sender", "receiver", "cancel"])
def test_pause_inside_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, side: str) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from concurrent.futures import TimeoutError as FuturesTimeoutError
    from threading import Event

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(lgt_protocol, "PAUSE_BLOCK_BYTES", 8192)
    game = _make_source_game(tmp_path / "src")
    dest = ensure_library(tmp_path / "dest", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"
    pause, stopped, cancel, committed_ev = Event(), Event(), Event(), Event()
    progress = []
    committed = []

    def received(p: lgt.GameTransferProgress) -> None:
        if p.phase == "transferring":
            progress.append(p.bytes_done)
            if p.current_file == "data.pak" and not stopped.is_set():
                if side == "receiver":
                    controller.set_paused(True)
                else:
                    pause.set()
        elif p.phase == "remote_pause":
            stopped.set()

    def sent(p: lgt.GameTransferProgress) -> None:
        if p.phase == "remote_pause":
            stopped.set()

    def on_committed(g: StandaloneGame, *_args: object) -> None:
        committed.append(g)
        committed_ev.set()

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dest),
        on_progress=received, on_committed=on_committed,
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        assert lan_sync.forget_trusted_peer(lan_sync.get_self_device_id(client), host)
        assert _pair_devices(lease.server, client) == peer
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(
                lgt.send_game_to_peer, peer, game, trusted_path=client, paused=pause.is_set,
                on_progress=sent, cancelled=cancel.is_set,
            )
            try:
                assert stopped.wait(5)
                before = progress.copy()
                assert 0 < before[-1] < 70000
                with pytest.raises(FuturesTimeoutError):
                    job.result(timeout=0.3)
                assert progress == before
                if side == "cancel":
                    cancel.set()
                    with pytest.raises(lgt.GameTransferCancelled):
                        job.result(timeout=5)
                    assert not committed and not list(dest.games_dir.rglob(".part-*"))
                    return
                pause.clear()
                controller.set_paused(False)
                result = job.result(timeout=5)
                assert result.bytes_sent == result.bytes_total == 74098
                assert progress == sorted(set(progress))
                assert committed_ev.wait(5)
                assert (committed[0].game_dir / "data.pak").read_bytes() == b"PAKDATA" * 10000
            finally:
                cancel.set()


def test_lost_block_response_is_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(lgt_protocol, "PAUSE_BLOCK_BYTES", 8192)
    game = _make_source_game(tmp_path / "src")
    dest = ensure_library(tmp_path / "dest", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"
    original_send = lan_sync._SyncRequestHandler._send
    dropped = set()

    def send(handler, status, *args, **kwargs):
        if handler.command == "PUT" and handler.headers.get("X-File-Offset") and status not in dropped:
            dropped.add(status)
            handler.close_connection = True
            return
        return original_send(handler, status, *args, **kwargs)

    monkeypatch.setattr(lan_sync._SyncRequestHandler, "_send", send)
    controller = lgt.GameReceiveController(on_offer=lambda offer: controller.accept_offer(offer.session_id, dest))
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        assert lan_sync.forget_trusted_peer(peer, client)
        assert _pair_devices(lease.server, client) == peer
        result = lgt.send_game_to_peer(peer, game, trusted_path=client)
        assert dropped == {200, 201}
        assert result.bytes_sent == result.bytes_total == 74098
        assert controller._session is not None
        assert controller._session.bytes_received == result.bytes_sent
        assert (Path(result.installed_dir) / "data.pak").read_bytes() == b"PAKDATA" * 10000


def test_apply_received_extras_writes_library_cover_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QSettings

    from home2play import library_extras
    from home2play.library_art import cover_file_id, covers_dir
    from home2play.ui_dialogs.game_transfer_dialog import _apply_received_extras
    from home2play.ui_library_grid import cover_path

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path / "config"))
    settings = QSettings(str(tmp_path / "config" / "test.ini"), QSettings.Format.IniFormat)
    game = _make_source_game(tmp_path / "recv")
    png_bytes = b"\x89PNG\r\n\x1a\ncover"
    offer = lgt.GameTransferOffer(
        session_id="a" * 32,
        peer_id="b" * 32,
        peer_device="Desktop",
        peer_fp="c" * 64,
        name=game.name,
        exe_rel="bin/game.exe",
        total_bytes=100,
        file_count=1,
        steam_appid=None,
        winedlloverrides="",
        note="Jogando no Deck",
        status="playing",
        cover_ext=".jpeg",
        cover_bytes=png_bytes,
    )

    class _FakeWin:
        def __init__(self, s: QSettings) -> None:
            self.settings = s

    _apply_received_extras(_FakeWin(settings), game, offer)  # type: ignore[arg-type]
    key = f"standalone:{game.game_dir}"
    assert library_extras.game_note(settings, key) == "Jogando no Deck"
    assert library_extras.game_status(settings, key) == "playing"
    expected_cover = covers_dir() / f"{cover_file_id(key)}p.jpg"
    assert expected_cover.is_file()
    assert expected_cover.read_bytes() == png_bytes
    assert cover_path("standalone", game, None, key) == expected_cover


def test_dynamic_artwork_transfer_and_steam_grid_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QSettings

    from home2play.library_art import collect_game_artwork, copy_standalone_art_to_steam, cover_file_id, covers_dir
    from home2play.ui_dialogs.game_transfer_dialog import _apply_received_extras

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path / "config"))
    settings = QSettings(str(tmp_path / "config" / "test.ini"), QSettings.Format.IniFormat)

    game = _make_source_game(tmp_path / "src")
    src_grid = tmp_path / "src_grid"
    src_grid.mkdir()
    src_appid = 123456789
    payloads = {
        "p": (".png", b"\x89PNG\r\n\x1a\ncapsule"),
        "": (".jpg", b"\xff\xd8\xffheader"),
        "_hero": (".png", b"\x89PNG\r\n\x1a\nhero"),
        "_logo": (".png", b"\x89PNG\r\n\x1a\nlogo"),
    }
    for suffix, (ext, data) in payloads.items():
        (src_grid / f"{src_appid}{suffix}{ext}").write_bytes(data)

    art_files = collect_game_artwork("steam", game.game_dir, src_grid, f"steam:{src_appid}")
    assert set(art_files) == {"p", "", "_hero", "_logo"}

    from threading import Event

    dest = ensure_library(tmp_path / "dest", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"
    received: list[tuple[StandaloneGame, lgt.GameTransferOffer]] = []
    received_ev = Event()

    def on_committed_art(g: StandaloneGame, offer: lgt.GameTransferOffer, _mode: str) -> None:
        received.append((g, offer))
        received_ev.set()

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dest),
        on_committed=on_committed_art,
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        lgt.send_game_to_peer(peer, game, artwork_files=art_files, trusted_path=client)
        assert received_ev.wait(5)

    assert len(received) == 1
    recv_game, recv_offer = received[0]
    assert set(recv_offer.artwork) == {"p", "", "_hero", "_logo"}

    class _FakeWin:
        def __init__(self, s: QSettings) -> None:
            self.settings = s

    _apply_received_extras(_FakeWin(settings), recv_game, recv_offer)  # type: ignore[arg-type]
    fid = cover_file_id(f"standalone:{recv_game.game_dir}")
    for suffix, (ext, data) in payloads.items():
        assert (covers_dir() / f"{fid}{suffix}{ext}").read_bytes() == data

    dst_grid = tmp_path / "dst_grid"
    dst_appid = 987654321
    assert copy_standalone_art_to_steam(recv_game.game_dir, dst_grid, dst_appid) == 4
    for suffix, (ext, data) in payloads.items():
        assert (dst_grid / f"{dst_appid}{suffix}{ext}").read_bytes() == data


def test_receiver_speed_excludes_resumed_bytes_after_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    game = _make_source_game(tmp_path / "src")
    dest = ensure_library(tmp_path / "dest", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"

    import threading

    # First attempt: cancel right after data.pak (70,000 bytes) is written so it stays in staging.
    cancel_first = threading.Event()
    first_events: list[lgt.GameTransferProgress] = []

    def on_prog_first(p: lgt.GameTransferProgress) -> None:
        first_events.append(p)
        if p.phase == "transferring" and p.files_done >= 1:
            cancel_first.set()

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dest),
        on_progress=on_prog_first,
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        with pytest.raises(lgt.GameTransferCancelled):
            lgt.send_game_to_peer(peer, game, trusted_path=client, cancelled=cancel_first.is_set)

        # Second attempt (resume): manifest already has >=1 file in staging; initial speed must be 0.0,
        # and transferred bytes must only count the newly sent bytes, not already_bytes.
        resume_events: list[lgt.GameTransferProgress] = []
        controller._on_progress = resume_events.append
        result = lgt.send_game_to_peer(peer, game, trusted_path=client)
        assert result.files_skipped >= 1
        assert result.bytes_sent < result.bytes_total
        first_transfer_event = next(e for e in resume_events if e.phase == "transferring")
        assert first_transfer_event.bytes_done > 0
        assert first_transfer_event.speed_bps == 0.0
        assert controller._session is not None
        assert controller._session.bytes_transferred == result.bytes_sent
        assert controller._session.bytes_received == result.bytes_total


def test_parallel_small_files_push_and_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(lgt_protocol, "PAUSE_BLOCK_BYTES", 8192)
    monkeypatch.setattr(lgt_protocol, "SMALL_FILE_THRESHOLD", 4096)

    src_root = tmp_path / "src" / "ManyFiles"
    (src_root / "assets").mkdir(parents=True)
    exe = src_root / "game.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 512)
    expected: dict[str, bytes] = {"game.exe": exe.read_bytes()}
    for i in range(24):
        rel = f"assets/item_{i:02d}.dat"
        data = f"payload-{i}-".encode() * 64
        (src_root / rel).write_bytes(data)
        expected[rel] = data
    big = b"BIGBLOCK" * 3000  # 24,000 bytes (> PAUSE_BLOCK_BYTES)
    (src_root / "big.pak").write_bytes(big)
    expected["big.pak"] = big

    game = StandaloneGame(
        name="ManyFiles",
        game_dir=src_root,
        exe_path=exe,
        prefix_dir=src_root / "prefix",
        launch_script=src_root / "launch.sh",
        proton_name="",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        desktop_file=None,
        uid="many-files-uid",
    )
    dest_push = ensure_library(tmp_path / "dest_push", internal=True)
    dest_pull = ensure_library(tmp_path / "dest_pull", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dest_push),
        catalog_provider=lambda: [game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        push_res = lgt.send_game_to_peer(peer, game, trusted_path=client)
        assert push_res.files_sent == len(expected)
        for rel, data in expected.items():
            assert (Path(push_res.installed_dir) / rel).read_bytes() == data

        remote_games, _ = lgt.fetch_remote_catalog(peer, trusted_path=client)
        assert len(remote_games) == 1
        installed, _offer, pull_res = lgt.pull_game_from_peer(
            peer, remote_games[0], dest_pull, trusted_path=client,
        )
        assert pull_res.files_sent == len(expected)
        for rel, data in expected.items():
            assert (installed.game_dir / rel).read_bytes() == data


def test_streaming_block_rollback_on_mid_block_disconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(lgt_protocol, "PAUSE_BLOCK_BYTES", 8192)
    monkeypatch.setattr(lgt_protocol, "TRANSFER_CHUNK_BYTES", 2048)

    game = _make_source_game(tmp_path / "src")
    dest = ensure_library(tmp_path / "dest", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"

    # Drop the TCP connection mid-way through the second block of data.pak (offset=8192).
    # The server must roll back the partial file offset + rolling SHA-256 so the automatic
    # client retry succeeds with exact bytes and hash.
    orig_send = http.client.HTTPSConnection.send
    dropped = {"done": False, "seen_chunks": 0}

    def flaky_send(self, data):
        if not dropped["done"] and isinstance(data, (bytes, bytearray)) and len(data) == 2048:
            dropped["seen_chunks"] += 1
            # First block (8192) = 4 chunks of 2048; fail on chunk 6 (midway through block 2)
            if dropped["seen_chunks"] == 6:
                dropped["done"] = True
                self.close()
                raise ConnectionResetError("Simulated mid-block drop")
        return orig_send(self, data)

    monkeypatch.setattr(http.client.HTTPSConnection, "send", flaky_send)
    controller = lgt.GameReceiveController(on_offer=lambda offer: controller.accept_offer(offer.session_id, dest))
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        res = lgt.send_game_to_peer(peer, game, trusted_path=client)
        assert dropped["done"]
        assert res.bytes_total == 74098
        assert (Path(res.installed_dir) / "data.pak").read_bytes() == b"PAKDATA" * 10000


def test_stream_hash_pull_skips_prehash_and_reports_server_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    game = _make_source_game(tmp_path / "src")
    dest_pull = ensure_library(tmp_path / "dest_pull", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"

    def _forbid_prehash(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("stream_hash pull must not pre-hash files in pull-manifest")

    monkeypatch.setattr(lgt_staging, "scan_game_files", _forbid_prehash)
    server_events: list[lgt.GameTransferProgress] = []
    controller = lgt.GameReceiveController(
        on_progress=server_events.append,
        catalog_provider=lambda: [game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        remote_games, _ = lgt.fetch_remote_catalog(peer, trusted_path=client)
        installed, _offer, pull_res = lgt.pull_game_from_peer(
            peer, remote_games[0], dest_pull, trusted_path=client,
        )
        assert pull_res.bytes_total == 74098
        assert (installed.game_dir / "data.pak").read_bytes() == b"PAKDATA" * 10000
        assert any(e.direction == "send" and e.phase == "transferring" and e.game_name == game.name for e in server_events)
        assert any(e.direction == "send" and e.phase == "done" and e.bytes_done == 74098 for e in server_events)


def test_pull_requires_approval_when_callback_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    game = _make_source_game(tmp_path / "src")
    dest_pull = ensure_library(tmp_path / "dest_pull", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"
    decision = {"accept": False}
    seen_reqs: list[lgt.GamePullRequest] = []

    def on_pull(req: lgt.GamePullRequest) -> None:
        seen_reqs.append(req)
        if decision["accept"]:
            controller.accept_pull(req.session_id)
        else:
            controller.decline_pull(req.session_id)

    controller = lgt.GameReceiveController(
        on_pull_request=on_pull,
        catalog_provider=lambda: [game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        remote_games, _ = lgt.fetch_remote_catalog(peer, trusted_path=client)
        with pytest.raises(lgt.GameTransferError):
            lgt.pull_game_from_peer(peer, remote_games[0], dest_pull, trusted_path=client)
        assert len(seen_reqs) == 1 and seen_reqs[0].game_name == game.name

        decision["accept"] = True
        installed, _offer, pull_res = lgt.pull_game_from_peer(
            peer, remote_games[0], dest_pull, trusted_path=client,
        )
        assert len(seen_reqs) == 2
        assert pull_res.bytes_total == 74098
        assert (installed.game_dir / "data.pak").read_bytes() == b"PAKDATA" * 10000


def test_pull_pause_resume_and_session_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from concurrent.futures import TimeoutError as FuturesTimeoutError
    from threading import Event

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(lgt_protocol, "PAUSE_BLOCK_BYTES", 8192)
    monkeypatch.setattr(lgt_protocol, "SMALL_FILE_THRESHOLD", 4096)

    game = _make_source_game(tmp_path / "src")
    dest1 = ensure_library(tmp_path / "dest1", internal=True)
    dest2 = ensure_library(tmp_path / "dest2", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"

    pause_ev, stopped_ev = Event(), Event()
    pull_reqs: list[lgt.GamePullRequest] = []

    def on_pull(req: lgt.GamePullRequest) -> None:
        pull_reqs.append(req)
        controller.approve_peer_pulls(req.peer_id)
        controller.accept_pull(req.session_id)

    def on_client_prog(p: lgt.GameTransferProgress) -> None:
        if p.phase == "transferring" and p.bytes_done > 0 and not stopped_ev.is_set():
            pause_ev.set()

    def on_server_prog(p: lgt.GameTransferProgress) -> None:
        if p.phase == "remote_pause":
            stopped_ev.set()

    controller = lgt.GameReceiveController(
        on_pull_request=on_pull,
        on_progress=on_server_prog,
        catalog_provider=lambda: [game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        remote_games, _ = lgt.fetch_remote_catalog(peer, trusted_path=client)
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(
                lgt.pull_game_from_peer,
                peer,
                remote_games[0],
                dest1,
                trusted_path=client,
                paused=pause_ev.is_set,
                on_progress=on_client_prog,
            )
            assert stopped_ev.wait(5)
            with pytest.raises(FuturesTimeoutError):
                job.result(timeout=0.3)
            pause_ev.clear()
            installed, _offer, res = job.result(timeout=10)
            assert res.bytes_total == 74098
            assert (installed.game_dir / "data.pak").read_bytes() == b"PAKDATA" * 10000

        # Second pull from the same peer must be auto-approved for this session (no new prompt).
        installed2, _offer2, res2 = lgt.pull_game_from_peer(
            peer, remote_games[0], dest2, trusted_path=client,
        )
        assert len(pull_reqs) == 1
        assert res2.bytes_total == 74098
        assert (installed2.game_dir / "data.pak").read_bytes() == b"PAKDATA" * 10000


def test_battery_low_and_speed_meter(tmp_path: Path) -> None:
    from home2play.fsutil import battery_percent_discharging, is_battery_low

    bat = tmp_path / "BAT0"
    bat.mkdir()
    (bat / "status").write_text("Discharging\n", encoding="utf-8")
    (bat / "capacity").write_text("19\n", encoding="utf-8")
    assert battery_percent_discharging(tmp_path) == 19
    assert is_battery_low(20, tmp_path)

    (bat / "status").write_text("Charging\n", encoding="utf-8")
    assert battery_percent_discharging(tmp_path) is None
    assert not is_battery_low(20, tmp_path)

    meter = lgt._SpeedMeter(window_secs=5.0)
    meter.add(1000, now=10.0)
    meter.add(4000, now=12.0)
    assert meter.rate(now=12.0) == pytest.approx(2500.0)
    # Sample at 10.0 expires after 15.0; only the 4000 bytes remain.
    assert meter.rate(now=16.0) == pytest.approx(1000.0)


def test_cleanup_detects_lan_staging_and_temp_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time

    from home2play.cleanup import find_cleanup_candidates, is_default_checked

    home = tmp_path / "home"
    games_dir = home / "home2play" / "Games"
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))

    old_ts = time.time() - 300.0
    stale = games_dir / f"{lgt.STAGING_PREFIX}deadbeef00001111"
    stale.mkdir(parents=True)
    (stale / lgt.STAGING_MARKER).write_text("home2play-lan-staging\n", encoding="utf-8")
    (stale / "big.pak").write_bytes(b"X" * 4096)
    os.utime(stale, (old_ts, old_ts))

    active = games_dir / f"{lgt.STAGING_PREFIX}feedface00002222"
    active.mkdir(parents=True)
    (active / lgt.STAGING_MARKER).write_text("home2play-lan-staging\n", encoding="utf-8")
    (active / ".part-abc.tmp").write_bytes(b"Y" * 1024)

    replica = home / "home2play" / "saves" / "lan_sync_replica" / "game-a"
    replica.mkdir(parents=True)
    tmp_sync = replica / "rev.lan-abcd1234.tmp"
    tmp_sync.write_bytes(b"Z" * 512)
    os.utime(tmp_sync, (old_ts, old_ts))

    cands = find_cleanup_candidates(home_dir=home)
    by_path = {c.path: c for c in cands}
    assert stale in by_path
    assert by_path[stale].category == "Incomplete LAN Transfer"
    assert by_path[stale].size_bytes >= 4096
    assert not is_default_checked(by_path[stale])
    assert active not in by_path
    assert tmp_sync in by_path
    assert by_path[tmp_sync].category == "LAN Sync Temp File"
    assert is_default_checked(by_path[tmp_sync])


def test_persistent_intra_file_resume_pull_and_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(lgt_protocol, "PAUSE_BLOCK_BYTES", 8192)
    monkeypatch.setattr(lgt_protocol, "TRANSFER_CHUNK_BYTES", 4096)
    monkeypatch.setattr(lgt_protocol, "SMALL_FILE_THRESHOLD", 4096)
    monkeypatch.setattr(lgt_protocol, "PERSIST_PART_MIN_BYTES", 8192)

    game = _make_source_game(tmp_path / "src")
    dest_pull = ensure_library(tmp_path / "dest_pull", internal=True)
    dest_push = ensure_library(tmp_path / "dest_push", internal=True)
    host, client = tmp_path / "host.json", tmp_path / "client.json"

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dest_push),
        catalog_provider=lambda: [game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        remote_games, _ = lgt.fetch_remote_catalog(peer, trusted_path=client)

        # 1. PULL: cancel mid-way through data.pak (70,000 bytes) after >= 20,000 bytes
        cancel_ev = threading.Event()

        def on_pull_prog(p: lgt.GameTransferProgress) -> None:
            if p.phase == "transferring" and p.current_file == "data.pak" and p.bytes_done >= 24000:
                cancel_ev.set()

        with pytest.raises(lgt.GameTransferCancelled):
            lgt.pull_game_from_peer(
                peer, remote_games[0], dest_pull, trusted_path=client,
                cancelled=cancel_ev.is_set, on_progress=on_pull_prog,
            )
        part_files = list(dest_pull.games_dir.rglob(".part-data.pak.tmp"))
        assert len(part_files) == 1 and part_files[0].stat().st_size >= 8192

        # Resume pull: must download strictly fewer bytes than data.pak's full 70,000 bytes
        installed, _offer, pull_res = lgt.pull_game_from_peer(
            peer, remote_games[0], dest_pull, trusted_path=client,
        )
        assert pull_res.bytes_sent < 62000
        assert (installed.game_dir / "data.pak").read_bytes() == b"PAKDATA" * 10000

        # 2. PUSH: cancel mid-way through data.pak after >= 24,000 bytes
        cancel_push = threading.Event()

        def on_push_prog(p: lgt.GameTransferProgress) -> None:
            if p.phase == "transferring" and p.current_file == "data.pak" and p.bytes_done >= 24000:
                cancel_push.set()

        with pytest.raises(lgt.GameTransferCancelled):
            lgt.send_game_to_peer(
                peer, game, trusted_path=client,
                cancelled=cancel_push.is_set, on_progress=on_push_prog,
            )
        push_parts = list(dest_push.games_dir.rglob(".part-data.pak.tmp"))
        assert len(push_parts) == 1 and push_parts[0].stat().st_size >= 8192

        # Resume push: must send strictly fewer bytes than data.pak's full 70,000 bytes
        push_res = lgt.send_game_to_peer(peer, game, trusted_path=client)
        assert push_res.bytes_sent < 62000
        assert (Path(push_res.installed_dir) / "data.pak").read_bytes() == b"PAKDATA" * 10000


def test_cross_flow_staging_reuse_and_stream_hash_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A transfer started via pull and cancelled must be resumable via push (same staging token)."""
    import threading

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(lgt_protocol, "PAUSE_BLOCK_BYTES", 8192)
    monkeypatch.setattr(lgt_protocol, "TRANSFER_CHUNK_BYTES", 4096)
    monkeypatch.setattr(lgt_protocol, "SMALL_FILE_THRESHOLD", 4096)
    monkeypatch.setattr(lgt_protocol, "PERSIST_PART_MIN_BYTES", 8192)

    game = _make_source_game(tmp_path / "src")
    dest_shared = ensure_library(tmp_path / "dest_shared", internal=True)
    # Use the same device identity on both sides so peer_fp matches across pull->push test.
    host, client = tmp_path / "host.json", tmp_path / "client.json"

    def _forbid_prehash(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("stream_hash push must not pre-hash files")

    monkeypatch.setattr(lgt_staging, "scan_game_files", _forbid_prehash)
    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dest_shared),
        catalog_provider=lambda: [game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer = _pair_devices(lease.server, client)
        # First: start push and cancel mid-way through data.pak (without pre-hashing!)
        cancel_ev = threading.Event()

        def on_prog(p: lgt.GameTransferProgress) -> None:
            if p.phase == "transferring" and p.current_file == "data.pak" and p.bytes_done >= 24000:
                cancel_ev.set()

        with pytest.raises(lgt.GameTransferCancelled):
            lgt.send_game_to_peer(
                peer, game, trusted_path=client, cancelled=cancel_ev.is_set, on_progress=on_prog,
            )
        # Verify the staging folder uses the unified _staging_token
        staging_dirs = list(dest_shared.games_dir.glob(f"{lgt.STAGING_PREFIX}*"))
        assert len(staging_dirs) == 1
        entries, _ = lgt.scan_game_files_fast(game)
        _, _, client_fp = lan_sync._ensure_device_tls(client)
        assert staging_dirs[0].name == f"{lgt.STAGING_PREFIX}{lgt._staging_token(client_fp, entries)}"

        # Resume via push without pre-hashing: must reuse staged files + partial data.pak
        res = lgt.send_game_to_peer(peer, game, trusted_path=client)
        assert res.bytes_sent < 62000
        assert (Path(res.installed_dir) / "data.pak").read_bytes() == b"PAKDATA" * 10000


def test_strip_received_optiscaler_restores_backup_and_cleans_override(tmp_path: Path) -> None:
    """Receiving a game with OptiScaler strips mod files, restores backups, and removes its DLL override."""
    from home2play.optiscaler import OPTISCALER_MANIFEST

    exe_dir = tmp_path / "Game" / "Binaries" / "Win64"
    exe_dir.mkdir(parents=True)
    exe = exe_dir / "Game.exe"
    exe.write_bytes(b"MZ")
    (exe_dir / "dxgi.dll").write_bytes(b"optiscaler-proxy")
    (exe_dir / "fakenvapi.dll").write_bytes(b"fake-nvapi")
    (exe_dir / "fakenvapi.log").write_text("log", encoding="utf-8")
    (exe_dir / "amd_fidelityfx_dx12.dll").write_bytes(b"optiscaler-fsr")
    (exe_dir / "amd_fidelityfx_dx12.dll.deckinstall.bak").write_bytes(b"orig-fsr")
    (exe_dir / OPTISCALER_MANIFEST).write_text(
        json.dumps(
            {
                "version": "v0.9.5",
                "proxy_dll": "dxgi",
                "backend": "dlss",
                "exe_dir": str(exe_dir),
                "installed_files": ["dxgi.dll", "fakenvapi.dll", "amd_fidelityfx_dx12.dll"],
                "backed_up_files": ["amd_fidelityfx_dx12.dll"],
                "added_override": "dxgi=n,b",
                "complete": True,
            }
        ),
        encoding="utf-8",
    )

    cleaned = lgt._strip_received_optiscaler(exe, "dinput8=n,b;dxgi=n,b")
    assert "dxgi" not in cleaned
    assert "dinput8=n,b" in cleaned
    assert not (exe_dir / "dxgi.dll").exists()
    assert not (exe_dir / "fakenvapi.dll").exists()
    assert not (exe_dir / "fakenvapi.log").exists()
    assert not (exe_dir / OPTISCALER_MANIFEST).exists()
    assert (exe_dir / "amd_fidelityfx_dx12.dll").read_bytes() == b"orig-fsr"


def test_apply_received_extras_registers_game_for_save_targets(tmp_path: Path) -> None:
    """_apply_received_extras immediately adds the received game to win._standalone_games."""
    from types import SimpleNamespace

    from home2play.ui_dialogs.game_transfer_dialog import _apply_received_extras
    from home2play.ui_dialogs.save_sync_dialog import collect_save_targets

    game_dir = tmp_path / "Games" / "Atomic Heart"
    pfx_dir = tmp_path / "Prefixes" / "uid-1"
    game_dir.mkdir(parents=True)
    pfx_dir.mkdir(parents=True)
    game = StandaloneGame(
        uid="uid-1",
        name="Atomic Heart",
        game_dir=game_dir,
        exe_path=game_dir / "AtomicHeart.exe",
        launch_script=game_dir / "launch.sh",
        prefix_dir=pfx_dir,
        proton_name="",
        winedlloverrides="",
        launch_options="",
        desktop_file=None,
        steam_appid=668580,
    )
    offer = lgt.GameTransferOffer(
        session_id="s1",
        peer_id="p1",
        peer_device="deck",
        peer_fp="fp1",
        name="Atomic Heart",
        exe_rel="AtomicHeart.exe",
        total_bytes=100,
        file_count=1,
        steam_appid=668580,
        winedlloverrides="",
        note="",
        status="",
    )
    fake_win = SimpleNamespace(
        _standalone_games=[],
        _steam_shortcuts=[],
        _external_games=[],
        _external_save_targets=[],
        paths=None,
        settings=SimpleNamespace(),
    )
    _apply_received_extras(fake_win, game, offer)  # type: ignore[arg-type]
    targets = collect_save_targets(fake_win)  # type: ignore[arg-type]
    assert [t.name for t in targets] == ["Atomic Heart"]


def test_apply_lan_saves_auto_applies_pull_without_prompt(tmp_path: Path) -> None:
    """apply_lan_saves_auto restores non-conflicting remote saves into a fresh game prefix."""
    from home2play.save_sync import SyncGameTarget, apply_lan_saves_auto, push_game_saves

    sync_root = tmp_path / "lan_sync_replica"
    src_pfx = tmp_path / "src_pfx"
    dst_pfx = tmp_path / "dst_pfx"
    save_rel = Path("pfx/drive_c/users/steamuser/AppData/Local/DemoGame/Saved/SaveGames/slot1.sav")
    (src_pfx / save_rel).parent.mkdir(parents=True)
    (src_pfx / save_rel).write_bytes(b"PROGRESS-100%")
    (dst_pfx / "pfx/drive_c/users/steamuser/AppData/Local").mkdir(parents=True)

    push_game_saves("DemoGame", src_pfx, sync_root)
    res = apply_lan_saves_auto([SyncGameTarget("DemoGame", dst_pfx, None, None)], sync_root)
    assert res.applied == ("DemoGame",)
    assert res.conflicts == ()
    assert res.errors == ()
    assert (dst_pfx / save_rel).read_bytes() == b"PROGRESS-100%"


# ---------------------------------------------------------------------------
# Stage 0.1 characterization tests: push vs pull finalization parity & recovery
# ---------------------------------------------------------------------------


def test_push_and_pull_finalization_already_exists_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both push and pull reject commit when final_dir already exists; push sets declined/409."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))

    src_game = _make_source_game(tmp_path / "sender_lib", name="Exists Game")
    dst_push = ensure_library(tmp_path / "dst_push", internal=True)
    dst_pull = ensure_library(tmp_path / "dst_pull", internal=False)
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"

    # Pre-create final_dir only right before commit (simulating a race after offer acceptance).
    push_final = dst_push.games_dir / "Exists Game"
    pull_final = dst_pull.games_dir / "Exists Game"

    orig_handle_commit = lgt.GameReceiveController._handle_commit

    def _race_before_push_commit(self: lgt.GameReceiveController, req, body: bytes) -> None:
        push_final.mkdir(parents=True, exist_ok=True)
        (push_final / "sentinel.txt").write_text("keep-push", encoding="utf-8")
        orig_handle_commit(self, req, body)

    monkeypatch.setattr(lgt.GameReceiveController, "_handle_commit", _race_before_push_commit)

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dst_push, mode="standalone"),
        catalog_provider=lambda: [src_game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer_id = _pair_devices(lease.server, client_trusted)
        with pytest.raises(lgt.GameTransferError):
            lgt.send_game_to_peer(peer_id, src_game, trusted_path=client_trusted)
        sess = controller._session
        assert sess is not None
        assert sess.state == "declined"
        assert sess.reason == "already_exists"
        assert (push_final / "sentinel.txt").read_text(encoding="utf-8") == "keep-push"

        # Pull path: create final_dir while files are still being downloaded.
        pull_final.mkdir(parents=True, exist_ok=True)
        (pull_final / "sentinel.txt").write_text("keep-pull", encoding="utf-8")
        remote_games, _ = lgt.fetch_remote_catalog(peer_id, trusted_path=client_trusted)
        with pytest.raises(lgt.GameTransferError):
            lgt.pull_game_from_peer(peer_id, remote_games[0], dst_pull, trusted_path=client_trusted)
        assert (pull_final / "sentinel.txt").read_text(encoding="utf-8") == "keep-pull"


def test_push_and_pull_finalization_os_replace_failure_restores_marker_and_clears_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When os.replace(staging, final_dir) fails, both push and pull restore STAGING_MARKER and clear journal."""
    import os

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))

    src_game = _make_source_game(tmp_path / "sender_lib", name="ReplaceFail")
    dst_push = ensure_library(tmp_path / "dst_push", internal=True)
    dst_pull = ensure_library(tmp_path / "dst_pull", internal=False)
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"

    real_replace = os.replace

    def _fail_final_replace(src, dst) -> None:
        if Path(dst).name == "ReplaceFail":
            raise OSError("simulated os.replace failure")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_final_replace)

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dst_push, mode="standalone"),
        catalog_provider=lambda: [src_game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer_id = _pair_devices(lease.server, client_trusted)
        with pytest.raises(lgt.GameTransferError):
            lgt.send_game_to_peer(peer_id, src_game, trusted_path=client_trusted)

        sess = controller._session
        assert sess is not None
        assert sess.state == "cancelled"
        assert sess.reason == "commit_failed"
        assert sess.staging_dir is not None and (sess.staging_dir / lgt.STAGING_MARKER).is_file()
        assert not (dst_push.games_dir / "ReplaceFail").exists()
        assert list(lgt.journal_dir("lan_transfer").glob("*.json")) == []

        remote_games, _ = lgt.fetch_remote_catalog(peer_id, trusted_path=client_trusted)
        with pytest.raises(OSError, match="simulated os.replace failure"):
            lgt.pull_game_from_peer(peer_id, remote_games[0], dst_pull, trusted_path=client_trusted)

        pull_stagings = list(dst_pull.games_dir.glob(f"{lgt.STAGING_PREFIX}*"))
        assert len(pull_stagings) == 1
        assert (pull_stagings[0] / lgt.STAGING_MARKER).is_file()
        assert not (dst_pull.games_dir / "ReplaceFail").exists()
        assert list(lgt.journal_dir("lan_transfer").glob("*.json")) == []


def test_push_and_pull_finalization_install_failure_rolls_back_to_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When install_standalone_game fails after os.replace, both push and pull roll back final_dir to staging."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg_config"))

    src_game = _make_source_game(tmp_path / "sender_lib", name="InstallFail")
    dst_push = ensure_library(tmp_path / "dst_push", internal=True)
    dst_pull = ensure_library(tmp_path / "dst_pull", internal=False)
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"

    def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("simulated install failure")

    monkeypatch.setattr(lgt_staging, "install_standalone_game", _boom)

    controller = lgt.GameReceiveController(
        on_offer=lambda offer: controller.accept_offer(offer.session_id, dst_push, mode="standalone"),
        catalog_provider=lambda: [src_game],
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)
    with svc.acquire("game_receive", "pairing", game_transfer_handler=controller) as lease:
        peer_id = _pair_devices(lease.server, client_trusted)
        with pytest.raises(lgt.GameTransferError):
            lgt.send_game_to_peer(peer_id, src_game, trusted_path=client_trusted)

        sess = controller._session
        assert sess is not None
        assert sess.state == "cancelled"
        assert sess.reason == "commit_failed"
        assert sess.staging_dir is not None
        assert (sess.staging_dir / lgt.STAGING_MARKER).is_file()
        assert (sess.staging_dir / "data.pak").is_file()
        assert not (dst_push.games_dir / "InstallFail").exists()
        assert list(lgt.journal_dir("lan_transfer").glob("*.json")) == []

        remote_games, _ = lgt.fetch_remote_catalog(peer_id, trusted_path=client_trusted)
        with pytest.raises(RuntimeError, match="simulated install failure"):
            lgt.pull_game_from_peer(peer_id, remote_games[0], dst_pull, trusted_path=client_trusted)

        pull_stagings = list(dst_pull.games_dir.glob(f"{lgt.STAGING_PREFIX}*"))
        assert len(pull_stagings) == 1
        assert (pull_stagings[0] / lgt.STAGING_MARKER).is_file()
        assert (pull_stagings[0] / "data.pak").is_file()
        assert not (dst_pull.games_dir / "InstallFail").exists()
        assert list(lgt.journal_dir("lan_transfer").glob("*.json")) == []


def test_reconcile_lan_transfer_all_recovery_branches(tmp_path: Path) -> None:
    """Characterize reconcile_lan_transfer across rollback, inode mismatch, manifest present, marker restore & missing parent."""
    from home2play.operations import path_identity

    games = tmp_path / "Games"
    games.mkdir()

    # 1) Crash after os.replace(staging, final_dir) before manifest: matching staging_id rolls back.
    final_ok = games / "MovedGame"
    staging_ok = games / f"{lgt.STAGING_PREFIX}ok1"
    final_ok.mkdir()
    (final_ok / "game.exe").write_bytes(b"MZ")
    j1 = tmp_path / "j1.json"
    j1.write_text("{}", encoding="utf-8")
    lgt.reconcile_lan_transfer(
        j1,
        {
            "staging": str(staging_ok),
            "final_dir": str(final_ok),
            "staging_id": path_identity(final_ok),
        },
    )
    assert not final_ok.exists()
    assert (staging_ok / lgt.STAGING_MARKER).is_file()
    assert (staging_ok / "game.exe").is_file()
    assert not j1.exists()

    # 2) staging_id mismatch: another directory now occupies final_dir -> do NOT touch final_dir.
    final_other = games / "OtherGame"
    staging_other = games / f"{lgt.STAGING_PREFIX}other1"
    final_other.mkdir()
    (final_other / "keep.txt").write_text("unrelated", encoding="utf-8")
    j2 = tmp_path / "j2.json"
    j2.write_text("{}", encoding="utf-8")
    lgt.reconcile_lan_transfer(
        j2,
        {
            "staging": str(staging_other),
            "final_dir": str(final_other),
            "staging_id": [-1, -1],
        },
    )
    assert (final_other / "keep.txt").read_text(encoding="utf-8") == "unrelated"
    assert not staging_other.exists()
    assert not j2.exists()

    # 3) Manifest already exists in final_dir: keep final_dir and drop stale journal.
    final_done = games / "DoneGame"
    staging_done = games / f"{lgt.STAGING_PREFIX}done1"
    final_done.mkdir()
    (final_done / ".deckinstall.json").write_text('{"schema": 2}', encoding="utf-8")
    j3 = tmp_path / "j3.json"
    j3.write_text("{}", encoding="utf-8")
    lgt.reconcile_lan_transfer(
        j3,
        {
            "staging": str(staging_done),
            "final_dir": str(final_done),
            "staging_id": path_identity(final_done),
        },
    )
    assert final_done.is_dir()
    assert not staging_done.exists()
    assert not j3.exists()

    # 4) Staging still exists without marker: recreate STAGING_MARKER and drop journal.
    staging_nomark = games / f"{lgt.STAGING_PREFIX}nomark"
    staging_nomark.mkdir()
    j4 = tmp_path / "j4.json"
    j4.write_text("{}", encoding="utf-8")
    lgt.reconcile_lan_transfer(
        j4,
        {
            "staging": str(staging_nomark),
            "final_dir": str(games / "NoMarkGame"),
        },
    )
    assert (staging_nomark / lgt.STAGING_MARKER).is_file()
    assert not j4.exists()

    # 5) Unavailable parent filesystem: raise OSError and keep journal for retry on next boot.
    missing_parent = tmp_path / "unmounted_sd" / "Games"
    j5 = tmp_path / "j5.json"
    j5.write_text("{}", encoding="utf-8")
    with pytest.raises(OSError, match="Target filesystem unavailable"):
        lgt.reconcile_lan_transfer(
            j5,
            {
                "staging": str(missing_parent / f"{lgt.STAGING_PREFIX}offline"),
                "final_dir": str(missing_parent / "OfflineGame"),
            },
        )
    assert j5.exists()










