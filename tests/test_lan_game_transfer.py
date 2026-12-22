"""End-to-end and security tests for direct LAN game transfer over TLS 1.3 Keep-Alive."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from home2play import lan_game_transfer as lgt
from home2play import lan_sync
from home2play.lan_service import LanService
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
    manifest_canonical = json.dumps(
        [[e.rel_path, e.size, e.sha256] for e in sorted(entries, key=lambda x: x.rel_path)],
        separators=(",", ":"),
    ).encode("utf-8")
    manifest_sha = hashlib.sha256(manifest_canonical).hexdigest()
    _, _, client_fp = lan_sync._ensure_device_tls(client_trusted)
    token = hashlib.sha256(f"{client_fp}:{manifest_sha}".encode()).hexdigest()[:16]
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
    monkeypatch.setattr(lgt, "PAUSE_BLOCK_BYTES", 8192)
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
    monkeypatch.setattr(lgt, "PAUSE_BLOCK_BYTES", 8192)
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
