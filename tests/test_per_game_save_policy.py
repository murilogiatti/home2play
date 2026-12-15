"""Regression tests for per-game snapshot and save-sync exceptions."""

from __future__ import annotations

import json
import time
import zipfile
from pathlib import Path

import pytest
from PySide6.QtCore import QSettings, QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QDialog, QPushButton, QSpinBox

from home2play import lan_sync, save_sync, save_sync_repo, settings_transfer, standalone
from home2play.i18n import tr
from home2play.launcher_scan import ExternalLauncherGame
from home2play.ui_dialogs import configure_game_dialog


def _make_prefix_with_save(prefix_dir: Path, filename: str = "slot1.sav", content: bytes = b"save-v1") -> Path:
    save_dir = prefix_dir / "drive_c" / "users" / "steamuser" / "Saved Games" / "TestGame"
    save_dir.mkdir(parents=True, exist_ok=True)
    save_file = save_dir / filename
    save_file.write_bytes(content)
    return save_file


def _make_standalone_game(name: str = "Hollow Test") -> standalone.StandaloneGame:
    game_dir = standalone.get_games_dir() / name
    game_dir.mkdir(parents=True, exist_ok=True)
    exe = game_dir / "game.exe"
    exe.write_bytes(b"MZ")
    prefix = standalone.get_prefixes_dir() / name
    prefix.mkdir(parents=True, exist_ok=True)
    game = standalone.StandaloneGame(
        name=name,
        game_dir=game_dir,
        exe_path=exe,
        prefix_dir=prefix,
        proton_name="",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=game_dir / "launch.sh",
        desktop_file=game_dir / f"{name}.desktop",
        uid="test-uid-123",
    )
    standalone._write_manifest(game)
    return game


def _modal(open_fn, steps):
    pending = list(steps)
    result = None

    def _tick() -> None:
        dlg = next(
            (w for w in QApplication.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible()),
            None,
        )
        if dlg is not None and pending:
            if pending[0](dlg):
                pending.pop(0)
        if pending:
            QTimer.singleShot(10, _tick)

    QTimer.singleShot(10, _tick)
    result = open_fn()
    assert not pending
    return result


def test_snapshot_off_skips_auto_but_allows_manual_manifest_game(tmp_path: Path) -> None:
    game = _make_standalone_game("ManifestOff")
    _make_prefix_with_save(game.prefix_dir, content=b"v1")
    snap_root = tmp_path / "snapshots"
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(snapshot_mode="off"),
        game_dir=game.game_dir,
        game_name=game.name,
    )

    # Automatic snapshot is skipped.
    assert save_sync.auto_snapshot(
        game.prefix_dir, game.name, "proton-change", game_dir=game.game_dir, dest_root=snap_root,
    ) is None

    # After-play snapshot is skipped too.
    run_log = tmp_path / "run.log"
    run_log.write_bytes(b"== home2play: exit code 0\n")
    assert save_sync.snapshot_after_play(
        game.prefix_dir, game.name, run_log, game_dir=game.game_dir, dest_root=snap_root,
    ) is None

    # Manual snapshot still works.
    manual_zip = save_sync.auto_snapshot(
        game.prefix_dir, game.name, "manual", game_dir=game.game_dir, dest_root=snap_root, manual=True,
    )
    assert manual_zip is not None and manual_zip.is_file()


def test_snapshot_off_skips_auto_non_manifest_game(tmp_path: Path) -> None:
    prefix = tmp_path / "compatdata" / "12345" / "pfx"
    _make_prefix_with_save(prefix, content=b"v1")
    snap_root = tmp_path / "snapshots"
    name = "Shortcut: Off"
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(snapshot_mode="off"),
        game_name=name,
    )

    assert save_sync.auto_snapshot(prefix, name, "optiscaler", dest_root=snap_root) is None
    manual_zip = save_sync.auto_snapshot(prefix, name, "manual", dest_root=snap_root, manual=True)
    assert manual_zip is not None and manual_zip.is_file()


def test_snapshot_keep_n_retention_and_prune(tmp_path: Path) -> None:
    game = _make_standalone_game("KeepTwo")
    save_file = _make_prefix_with_save(game.prefix_dir, content=b"v1")
    snap_root = tmp_path / "snapshots"
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(snapshot_mode="keep", snapshot_keep=2),
        game_dir=game.game_dir,
        game_name=game.name,
    )

    for idx in range(4):
        save_file.write_bytes(f"v{idx}".encode("ascii"))
        res = save_sync.auto_snapshot(
            game.prefix_dir, game.name, f"op-{idx}", keep=10, game_dir=game.game_dir, dest_root=snap_root,
        )
        assert res is not None
        time.sleep(0.01)

    snap_dir = save_sync.snapshot_dir_for(game.name, snap_root, prefix_dir=game.prefix_dir, game_dir=game.game_dir)
    zips = sorted(snap_dir.glob("*.zip"))
    assert len(zips) == 2

    # Non-manifest game pruned via prune_all_snapshots respects per-game N=1 even when global=5.
    other_name = "External KeepOne"
    other_pfx = tmp_path / "ext_pfx"
    other_sf = _make_prefix_with_save(other_pfx, content=b"a")
    for idx in range(3):
        other_sf.write_bytes(f"b{idx}".encode("ascii"))
        save_sync.auto_snapshot(other_pfx, other_name, f"op-{idx}", keep=5, dest_root=snap_root)
        time.sleep(0.01)
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(snapshot_mode="keep", snapshot_keep=1),
        game_name=other_name,
    )
    removed = save_sync.prune_all_snapshots(5, saves_dir=tmp_path)
    assert removed == 2
    assert len(list(save_sync.snapshot_dir_for(other_name, snap_root, prefix_dir=other_pfx).glob("*.zip"))) == 1


def test_sync_excluded_folder_and_reinclude(tmp_path: Path) -> None:
    game = _make_standalone_game("ExcludedGame")
    save_file = _make_prefix_with_save(game.prefix_dir, content=b"initial")
    sync_root = tmp_path / "sync_folder"
    save_sync_repo.open_sync_root(sync_root, initialize=True)

    # First sync normally so both local and remote history exist.
    pushed = save_sync.push_game_saves(game.name, game.prefix_dir, sync_root, game_dir=game.game_dir)
    assert pushed is not None and pushed.is_file()

    # Modify local save, then exclude the game.
    save_file.write_bytes(b"local-modified")
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(sync_excluded=True),
        game_dir=game.game_dir,
        game_name=game.name,
    )

    target = save_sync.SyncGameTarget(game.name, game.prefix_dir, game_dir=game.game_dir)
    plan = save_sync.plan_sync_all([target], sync_root)
    assert len(plan) == 1
    assert plan[0].action == "EXCLUDED"
    assert plan[0].reason_code == "excluded"

    # Direct push/pull are also no-ops and never delete local or remote data.
    assert save_sync.push_game_saves(game.name, game.prefix_dir, sync_root, game_dir=game.game_dir) is None
    assert save_sync.pull_game_saves(game.name, game.prefix_dir, sync_root, game_dir=game.game_dir) == (0, None)
    assert save_file.read_bytes() == b"local-modified"
    assert pushed.is_file()

    # Re-including restores normal PUSH detection without losing history.
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(sync_excluded=False),
        game_dir=game.game_dir,
        game_name=game.name,
    )
    plan_after = save_sync.plan_sync_all([target], sync_root)
    assert plan_after[0].action == "PUSH"


def test_sync_excluded_lan_replica_and_peer_exchange(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lan_sync, "trusted_peers_path", lambda *a, **k: tmp_path / "trusted.json", raising=False)
    name = "LAN Excluded"
    pfx = tmp_path / "lan_pfx"
    _make_prefix_with_save(pfx, content=b"local-only")
    replica_dir = tmp_path / "replica"
    save_sync.set_game_save_policy(save_sync.GameSavePolicy(sync_excluded=True), game_name=name)

    target = save_sync.SyncGameTarget(name, pfx)
    published, failures = lan_sync.prepare_lan_replica([target], replica_dir)
    assert published == 0
    assert failures == ()
    slug, _, _ = save_sync._game_sync_folder(replica_dir, name, pfx, None)
    assert not (replica_dir / slug).exists()

    # Verify _run_sync_with_peer skips excluded slugs when exchanging revisions.
    peer_id = "peer-1"
    trusted_file = tmp_path / "trusted.json"
    monkeypatch.setattr(lan_sync, "get_self_device_id", lambda *_a, **_k: "self-1")
    monkeypatch.setattr(
        lan_sync,
        "list_trusted_peers",
        lambda *_a, **_k: {peer_id: {"device": "DeckPeer", "address": "127.0.0.1:40999", "cert_fp": "0" * 64}},
    )
    # Seed a local revision for both an excluded game and an included game.
    inc_pfx = tmp_path / "inc_pfx"
    _make_prefix_with_save(inc_pfx, content=b"inc")
    save_sync.push_game_saves("LAN Included", inc_pfx, replica_dir)
    # Temporarily re-include to seed an old revision in replica, then exclude again.
    save_sync.set_game_save_policy(save_sync.GameSavePolicy(sync_excluded=False), game_name=name)
    save_sync.push_game_saves(name, pfx, replica_dir)
    save_sync.set_game_save_policy(save_sync.GameSavePolicy(sync_excluded=True), game_name=name)

    uploaded_paths: list[str] = []
    downloaded_paths: list[str] = []

    class _FakeResp:
        def __init__(self, status: int, body: bytes = b"{}") -> None:
            self.status = status
            self._body = body
            self.length = len(body)
            self.chunked = False

        def read(self) -> bytes:
            return self._body

        def getheader(self, _name: str) -> str:
            return ""

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def _fake_https_request(host, port, method, path, **_kwargs):
        if path == "/manifest":
            manifest = {
                slug: ["rev-remote-1"],
                "_running": {"slugs": []},
                "_names": {slug: name},
                "_pruned": {},
            }
            return 200, json.dumps(manifest).encode("utf-8"), "TLSv1.3", "0" * 64
        return 200, b"{}", "TLSv1.3", "0" * 64

    from contextlib import contextmanager

    @contextmanager
    def _fake_https_response(host, port, method, path, **_kwargs):
        if method == "GET":
            downloaded_paths.append(path)
        elif method == "PUT":
            uploaded_paths.append(path)
        yield _FakeResp(201), "TLSv1.3", "0" * 64

    monkeypatch.setattr(lan_sync, "_ensure_device_tls", lambda *_a, **_k: (tmp_path / "c.pem", tmp_path / "k.pem", "0" * 64))
    monkeypatch.setattr(lan_sync, "_client_ssl_context", lambda *_a, **_k: None)
    monkeypatch.setattr(lan_sync, "_peer_info", lambda *a, **k: ({"device_id": peer_id}, "TLSv1.3"))
    monkeypatch.setattr(lan_sync, "_https_request", _fake_https_request)
    monkeypatch.setattr(lan_sync, "_https_response", _fake_https_response)

    res = lan_sync.sync_with_peer(
        peer_id, replica_dir, trusted_path=trusted_file, excluded_slugs={slug},
    )
    assert not any(slug in p for p in downloaded_paths)
    assert not any(slug in p for p in uploaded_paths)
    assert any("lan-included" in p for p in uploaded_paths)
    assert res.pushed == 1
    assert res.pulled == 0


def test_tolerant_policy_parsing_and_settings_export(tmp_path: Path) -> None:
    assert save_sync.parse_game_save_policy(None) == save_sync.GameSavePolicy()
    assert save_sync.parse_game_save_policy("bad") == save_sync.GameSavePolicy()
    assert save_sync.parse_game_save_policy({"snapshot_mode": "bogus", "snapshot_keep": True, "sync_excluded": "yes"}) == save_sync.GameSavePolicy()
    assert save_sync.parse_game_save_policy({"snapshot_mode": "keep", "snapshot_keep": 99}) == save_sync.GameSavePolicy()
    assert save_sync.parse_game_save_policy({"snapshot_mode": "keep", "snapshot_keep": 0}) == save_sync.GameSavePolicy()

    # Corrupted manifest saves section falls back to defaults.
    game = _make_standalone_game("CorruptManifest")
    mpath = game.game_dir / ".deckinstall.json"
    raw = json.loads(mpath.read_text(encoding="utf-8"))
    raw["saves"] = {"snapshot_mode": "invalid", "snapshot_keep": "five", "sync_excluded": 1}
    mpath.write_text(json.dumps(raw), encoding="utf-8")
    assert save_sync.get_game_save_policy(game_dir=game.game_dir, game_name=game.name) == save_sync.GameSavePolicy()

    from home2play import app_paths

    # Corrupted QSettings JSON falls back to defaults.
    s = QSettings(str(app_paths.settings_file()), QSettings.Format.IniFormat)
    s.setValue(save_sync.GAME_POLICIES_KEY, "{not-json")
    s.sync()
    assert save_sync.get_game_save_policy(game_name="NoManifest", settings=s) == save_sync.GameSavePolicy()

    # Valid non-manifest policy travels with settings export.
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(snapshot_mode="keep", snapshot_keep=4, sync_excluded=True),
        game_name="Portable Game",
        settings=s,
    )
    bundle = tmp_path / "settings.zip"
    settings_transfer.export_settings(bundle)
    with zipfile.ZipFile(bundle) as zf:
        conf_text = zf.read(settings_transfer.SETTINGS).decode("utf-8")
    assert "game_policies" in conf_text


def test_configure_dialog_reads_and_writes_policies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from home2play import ui

    game = _make_standalone_game("UiManifestGame")
    app = QApplication.instance() or QApplication([])
    win = ui.MainWindow(app)
    try:
        win._selected_library_item = lambda: ("standalone", game)  # type: ignore[method-assign]
        monkeypatch.setattr(configure_game_dialog, "list_installed_compat_tools", lambda: [])
        monkeypatch.setattr(configure_game_dialog, "list_installed_protons", lambda _: [])

        def _edit_manifest(dlg: QDialog) -> bool:
            combo = dlg.findChild(QComboBox, "gameSnapshotMode")
            spin = dlg.findChild(QSpinBox, "gameSnapshotKeep")
            chk = dlg.findChild(QCheckBox, "gameSyncExcluded")
            apply_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == tr("rec.apply"))
            assert combo is not None and spin is not None and chk is not None
            assert not apply_btn.isEnabled()
            combo.setCurrentIndex(combo.findData("keep"))
            spin.setValue(3)
            chk.setChecked(True)
            assert apply_btn.isEnabled()
            apply_btn.click()
            dlg.accept()
            return True

        _modal(lambda: configure_game_dialog.open_configure_game_dialog(win), [_edit_manifest])
        pol = save_sync.get_game_save_policy(game_dir=game.game_dir, game_name=game.name)
        assert pol == save_sync.GameSavePolicy(snapshot_mode="keep", snapshot_keep=3, sync_excluded=True)

        # Now test non-manifest external game persistence via QSettings.
        ext = ExternalLauncherGame(
            source="lutris",
            game_id="ext-1",
            name="UiExternalGame",
            exe_path=Path("/home/someone/Games/ext/game.exe"),
            game_dir=Path("/home/someone/Games/ext"),
            prefix_dir=tmp_path / "ext_pfx",
            runner="wine",
        )
        win._selected_library_item = lambda: ("external", ext)  # type: ignore[method-assign]

        def _edit_external(dlg: QDialog) -> bool:
            combo = dlg.findChild(QComboBox, "gameSnapshotMode")
            chk = dlg.findChild(QCheckBox, "gameSyncExcluded")
            apply_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == tr("rec.apply"))
            assert combo is not None and chk is not None
            combo.setCurrentIndex(combo.findData("off"))
            chk.setChecked(True)
            apply_btn.click()
            dlg.accept()
            return True

        _modal(lambda: configure_game_dialog.open_configure_game_dialog(win), [_edit_external])
        ext_pol = save_sync.get_game_save_policy(game_name=ext.name, settings=win.settings)
        assert ext_pol == save_sync.GameSavePolicy(snapshot_mode="off", snapshot_keep=None, sync_excluded=True)
    finally:
        win.close()
        win.deleteLater()


def test_policy_in_manifest_is_seen_by_name_only_callers(tmp_path: Path) -> None:
    game = _make_standalone_game("NameOnly")
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(snapshot_mode="off", sync_excluded=True),
        game_dir=game.game_dir,
        game_name=game.name,
    )
    by_name = save_sync.get_game_save_policy(game_name=game.name)
    assert by_name.snapshot_mode == "off" and by_name.sync_excluded

    save_sync.set_game_save_policy(save_sync.GameSavePolicy(), game_dir=game.game_dir, game_name=game.name)
    assert save_sync.get_game_save_policy(game_name=game.name) == save_sync.GameSavePolicy()


def test_safety_snapshots_ignore_the_games_off(tmp_path: Path) -> None:
    from home2play import adopt

    game = _make_standalone_game("SafetyOff")
    _make_prefix_with_save(game.prefix_dir, content=b"keep-me")
    save_sync.set_game_save_policy(
        save_sync.GameSavePolicy(snapshot_mode="off"), game_dir=game.game_dir, game_name=game.name,
    )
    # Adopting, removing and moving a game snapshot its saves first, whatever the game's setting.
    snap = adopt._default_snapshot(game.prefix_dir, game.name, "adopt", "adopt")
    assert snap is not None and snap.is_file()
