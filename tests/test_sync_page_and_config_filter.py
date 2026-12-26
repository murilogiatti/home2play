"""Tests for per-device graphics config filtering in save sync and the dedicated Sync tab."""

from __future__ import annotations

import zipfile
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QSettings

from home2play import save_sync, ui


def test_is_device_config_path_conservative() -> None:
    assert save_sync.is_device_config_path(Path("steamuser/AppData/Local/Game/Saved/Config/WindowsNoEditor/GameUserSettings.ini"))
    assert save_sync.is_device_config_path(Path("steamuser/AppData/Local/Game/Saved/Config/Windows/Engine.ini"))
    assert save_sync.is_device_config_path(Path("steamuser/Documents/My Games/Game/GraphicsConfig.xml"))
    assert save_sync.is_device_config_path(Path("steamuser/Documents/Game/VideoSettings.json"))
    assert save_sync.is_device_config_path(("steamuser", "AppData", "Local", "Game", "hardware_settings_config.xml"))

    # Never exclude actual save files, input/game configs, or generic config/settings/profile names.
    assert not save_sync.is_device_config_path(Path("steamuser/AppData/Local/Game/Saved/SaveGames/Slot1.sav"))
    assert not save_sync.is_device_config_path(Path("steamuser/AppData/Local/Game/Saved/Config/WindowsNoEditor/Input.ini"))
    assert not save_sync.is_device_config_path(Path("steamuser/AppData/Local/Game/Saved/Config/WindowsNoEditor/Game.ini"))
    assert not save_sync.is_device_config_path(Path("steamuser/Documents/Game/config.ini"))
    assert not save_sync.is_device_config_path(Path("steamuser/Documents/Game/settings.ini"))
    assert not save_sync.is_device_config_path(Path("steamuser/Documents/Game/profile.dat"))
    assert not save_sync.is_device_config_path(Path("steamuser/Documents/Game/GameUserSettings.sav"))


def test_save_sync_skips_device_configs_while_snapshots_keep_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path / "cfg"))
    save_sync.set_skip_device_configs(True)

    sync_root = tmp_path / "sync_repo"
    pfx_desktop = tmp_path / "pfx_desktop"
    pfx_deck = tmp_path / "pfx_deck"
    for pfx, res in ((pfx_desktop, "1920x1080@120"), (pfx_deck, "1280x800@90")):
        cfg_dir = pfx / "drive_c/users/steamuser/AppData/Local/TestGame/Saved/Config/WindowsNoEditor"
        sav_dir = pfx / "drive_c/users/steamuser/AppData/Local/TestGame/Saved/SaveGames"
        cfg_dir.mkdir(parents=True)
        sav_dir.mkdir(parents=True)
        (cfg_dir / "GameUserSettings.ini").write_text(f"Resolution={res}\n", encoding="utf-8")
        (sav_dir / "Slot1.sav").write_bytes(b"PROGRESS_FROM_" + res.encode())

    # Local snapshot MUST keep GameUserSettings.ini.
    snap = save_sync.snapshot_prefix_saves(pfx_desktop, "TestGame", "manual", dest_root=tmp_path / "snaps")
    assert snap is not None
    with zipfile.ZipFile(snap) as zf:
        names = [n.lower() for n in zf.namelist()]
        assert any(n.endswith("gameusersettings.ini") for n in names)
        assert any(n.endswith("slot1.sav") for n in names)

    # Push from desktop with skip_device_configs=True must NOT include GameUserSettings.ini.
    pushed = save_sync.push_game_saves("TestGame", pfx_desktop, sync_root)
    assert pushed is not None
    with zipfile.ZipFile(pushed) as zf:
        names = [n.lower() for n in zf.namelist()]
        assert not any(n.endswith("gameusersettings.ini") for n in names)
        assert any(n.endswith("slot1.sav") for n in names)

    # Pull on Deck updates Slot1.sav while keeping Deck's 1280x800 GameUserSettings.ini intact.
    restored, _ = save_sync.pull_game_saves("TestGame", pfx_deck, sync_root, snapshots_root=tmp_path / "snaps_deck")
    assert restored >= 1
    deck_cfg = pfx_deck / "drive_c/users/steamuser/AppData/Local/TestGame/Saved/Config/WindowsNoEditor/GameUserSettings.ini"
    deck_sav = pfx_deck / "drive_c/users/steamuser/AppData/Local/TestGame/Saved/SaveGames/Slot1.sav"
    assert deck_cfg.read_text(encoding="utf-8") == "Resolution=1280x800@90\n"
    assert deck_sav.read_bytes() == b"PROGRESS_FROM_1920x1080@120"

    # Changing only graphics config on Deck must NOT trigger PUSH.
    deck_cfg.write_text("Resolution=1280x800@60\n", encoding="utf-8")
    plan = save_sync.plan_sync_all([save_sync.SyncGameTarget("TestGame", pfx_deck)], sync_root)
    assert plan[0].action == "IN_SYNC"


def test_sync_tab_lease_lifecycle_and_config_toggle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtWidgets import QApplication

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path / "cfg"))

    app = QApplication.instance() or QApplication([])
    with (
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_redetect_steam"),
    ):
        win = ui.MainWindow(app)
    fake_lease = mock.MagicMock()
    fake_lease.server.port = 28842
    fake_lease.server.activity = mock.MagicMock(
        pairing_open=False, pending_pair_id="", pending_sas="", pending_pair_accepted=False,
    )
    try:
        with (
            mock.patch.object(win.lan_service, "acquire", return_value=fake_lease) as acq,
            mock.patch("home2play.ui_sync_page.discover_peers", return_value=[]),
        ):
            win._show_page(ui.PAGE_SYNC)
            app.processEvents()
            assert win.stack.currentIndex() == ui.PAGE_SYNC
            acq.assert_called_once()
            assert acq.call_args.args == ("pairing", "saves", "game_receive")

            # Toggle skip_device_configs checkbox persists to settings.
            win.sync_page.chk_skip_configs.setChecked(False)
            assert save_sync.get_skip_device_configs(win.settings) is False
            win.sync_page.chk_skip_configs.setChecked(True)
            assert save_sync.get_skip_device_configs(win.settings) is True

            # Leaving Sync tab releases the pairing lease.
            win._show_page(ui.PAGE_LIBRARY)
            app.processEvents()
            fake_lease.release.assert_called_once()
    finally:
        win.close()
        app.processEvents()


def test_remote_catalog_plan_and_pull_game_from_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from home2play import lan_game_transfer as lgt
    from home2play import lan_sync
    from home2play.lan_service import LanService
    from home2play.library import ensure_library
    from home2play.standalone import StandaloneGame, install_standalone_game

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    def _make_game(base: Path, name: str, appid: int | None, payload: bytes) -> StandaloneGame:
        gdir = base / name
        (gdir / "bin").mkdir(parents=True)
        exe = gdir / "bin" / "game.exe"
        exe.write_bytes(b"MZ" + b"\x00" * 64)
        (gdir / "data.pak").write_bytes(payload)
        lib = ensure_library(base / "lib", internal=True)
        return install_standalone_game(name, exe, gdir, steam_appid=appid, keep_in_place=True, library=lib)

    remote_only = _make_game(tmp_path / "remote_src", "Remote Quest", 424242, b"REMOTE_PAK" * 1000)
    shared_remote = _make_game(tmp_path / "remote_src", "Shared RPG", 777777, b"SHARED" * 100)
    local_only = _make_game(tmp_path / "local_src", "Local Only", 111111, b"LOCAL" * 100)
    shared_local = _make_game(tmp_path / "local_src", "Shared RPG", 777777, b"SHARED" * 100)

    art_dir = tmp_path / "art"
    art_dir.mkdir()
    cover_png = art_dir / "cover.png"
    hero_png = art_dir / "hero.png"
    cover_png.write_bytes(b"\x89PNG\r\n\x1a\ncover")
    hero_png.write_bytes(b"\x89PNG\r\n\x1a\nhero")

    host, client = tmp_path / "host.json", tmp_path / "client.json"
    controller = lgt.GameReceiveController(
        catalog_provider=lambda: [remote_only, shared_remote],
        artwork_provider=lambda g: {"p": cover_png, "_hero": hero_png} if g.uid == remote_only.uid else {},
        extras_provider=lambda g: ("Ótimo jogo", "playing") if g.uid == remote_only.uid else ("", ""),
    )
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("pairing", "saves", "game_receive", game_transfer_handler=controller) as lease:
        lease.server.open_pairing()
        import threading

        def _accept() -> None:
            import time

            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                act = lease.server.activity
                if act.pending_pair_id and act.pending_sas and not act.pending_pair_accepted:
                    lease.server.confirm_pairing(act.pending_pair_id, True)
                    return
                time.sleep(0.05)

        t = threading.Thread(target=_accept, daemon=True)
        t.start()
        peer_id = lan_sync.pair_with_peer(
            f"127.0.0.1:{lease.server.port}", lambda _d, _s: True, trusted_path=client,
        )
        t.join(timeout=2)

        remote_catalog, supports_saves, space = lgt.fetch_remote_plan(peer_id, trusted_path=client)
        assert isinstance(space.free, int) and space.free > 0
        from home2play.lan_transfer import staging as lgt_staging

        with mock.patch.object(lgt_staging, "default_receive_library", side_effect=OSError):
            assert lgt.fetch_remote_plan(peer_id, trusted_path=client) == (remote_catalog, supports_saves, lgt.DestinationSpace())
        assert supports_saves is True
        assert [g.name for g in remote_catalog] == ["Remote Quest", "Shared RPG"]

        to_send, to_pull = lgt.plan_sync_all_games([local_only, shared_local], remote_catalog)
        assert [g.name for g in to_send] == ["Local Only"]
        assert [g.name for g in to_pull] == ["Remote Quest"]

        dest_lib = ensure_library(tmp_path / "dest_lib", internal=True)
        installed, offer, res = lgt.pull_game_from_peer(peer_id, to_pull[0], dest_lib, trusted_path=client)
        assert installed.name == "Remote Quest"
        assert (installed.game_dir / "data.pak").read_bytes() == b"REMOTE_PAK" * 1000
        assert res.bytes_sent == res.bytes_total
        assert offer.note == "Ótimo jogo"
        assert offer.status == "playing"
        assert set(offer.artwork) == {"p", "_hero"}


def test_plan_sync_all_games_does_not_merge_distinct_appids(tmp_path: Path) -> None:
    from home2play import lan_game_transfer as lgt
    from home2play.library import ensure_library
    from home2play.standalone import install_standalone_game

    gdir = tmp_path / "g"
    gdir.mkdir()
    exe = gdir / "game.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 16)
    lib = ensure_library(tmp_path / "lib", internal=True)
    local_game = install_standalone_game("Doom", exe, gdir, steam_appid=2280, keep_in_place=True, library=lib)
    remote_game = lgt.RemoteGameInfo(
        uid="remote-doom-2016", name="Doom", steam_appid=379720, total_bytes=1024, file_count=1,
    )
    to_send, to_pull = lgt.plan_sync_all_games([local_game], [remote_game])
    assert [g.uid for g in to_send] == [local_game.uid]
    assert [g.uid for g in to_pull] == ["remote-doom-2016"]


def test_fetch_remote_catalog_404_raises(tmp_path: Path) -> None:
    from home2play import lan_game_transfer as lgt
    from home2play import lan_sync
    from home2play.lan_service import LanService

    host, client = tmp_path / "host.json", tmp_path / "client.json"
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host)
    with svc.acquire("pairing", "saves") as lease:
        lease.server.open_pairing()
        import threading
        import time

        def _accept() -> None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                act = lease.server.activity
                if act.pending_pair_id and act.pending_sas and not act.pending_pair_accepted:
                    lease.server.confirm_pairing(act.pending_pair_id, True)
                    return
                time.sleep(0.05)

        t = threading.Thread(target=_accept, daemon=True)
        t.start()
        peer_id = lan_sync.pair_with_peer(
            f"127.0.0.1:{lease.server.port}", lambda _d, _s: True, trusted_path=client,
        )
        t.join(timeout=2)

        with pytest.raises(lgt.GameTransferError):
            lgt.fetch_remote_catalog(peer_id, trusted_path=client)
