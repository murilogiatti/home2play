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
