"""Regression tests for all critical, high, and medium fixes from the 360 audit."""

from __future__ import annotations

import json
import os
import time
import zipfile
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtWidgets import QApplication

from home2play import (
    adopt,
    cleanup,
    extractor,
    fsutil,
    lan_service,
    lan_sync,
    library,
    manifest,
    operations,
    relocate,
    save_sync,
    steam_compat,
    steam_paths,
    ui_cards,
)
from home2play import lan_game_transfer as lgt
from home2play.ui_dialogs.lan_sync_dialog import _ClientPairPrompt


def test_client_pair_prompt_reset_reenables_after_cancel_on_close() -> None:
    QApplication.instance() or QApplication([])
    prompt = _ClientPairPrompt()
    prompt.cancel_on_close()
    assert prompt._closed.is_set()
    assert prompt.confirm_sas("Deck", "123456") is False

    prompt.reset()
    assert not prompt._closed.is_set()
    prompt.deleteLater()


def test_reconcile_lan_transfer_rolls_back_unregistered_folder(tmp_path: Path) -> None:
    games_dir = tmp_path / "Games"
    final_dir = games_dir / "MyGame"
    final_dir.mkdir(parents=True)
    (final_dir / "game.exe").write_bytes(b"MZ")
    staging = games_dir / f"{lgt.STAGING_PREFIX}deadbeef00001111"

    jpath = operations.journal_dir("lan_transfer") / "op1.json"
    operations.write_journal(
        jpath,
        {
            "type": "lan_transfer",
            "op_id": "op1",
            "name": "MyGame",
            "staging": str(staging),
            "final_dir": str(final_dir),
        },
        "moving",
    )

    recovered, pending = operations.reconcile_operations()
    assert recovered == 1
    assert pending == []
    assert not jpath.exists()
    assert not final_dir.exists()
    assert staging.is_dir()
    assert (staging / lgt.STAGING_MARKER).is_file()


def test_desktop_exec_quote_and_sanitizers_block_control_chars() -> None:
    with pytest.raises(ValueError):
        fsutil.desktop_exec_quote(Path("/tmp/Game\nExec=evil"))
    with pytest.raises(ValueError):
        fsutil.desktop_exec_quote(Path("/tmp/Game\rExec=evil"))
    assert "\n" not in fsutil.sanitize_dir_name("My\nGame\x00Name")
    assert "\x00" not in fsutil.sanitize_dir_name("My\nGame\x00Name")
    with pytest.raises(ValueError):
        extractor.sanitize_folder_name("My\nGame")


def test_pre_restore_snapshot_never_dedups_onto_rotatable_after_play(tmp_path: Path) -> None:
    prefix = tmp_path / "pfx"
    save_dir = prefix / "drive_c" / "users" / "steamuser" / "Documents" / "MyGame"
    save_dir.mkdir(parents=True)
    (save_dir / "slot1.sav").write_bytes(b"SAVE-V1")
    snap_root = tmp_path / "snapshots"

    first = save_sync.auto_snapshot(prefix, "MyGame", "after-play", "ap", keep=1, dest_root=snap_root)
    assert first is not None and "after-play" in first.name

    # Pre-restore safety snapshot with identical saves MUST create a protected zip, not reuse after-play.
    safety = save_sync.auto_snapshot(prefix, "MyGame", "pre-restore", "pr", keep=0, dest_root=snap_root, manual=True)
    assert safety is not None
    assert safety != first
    assert "pre-restore" in safety.name

    # Subsequent normal rotation (keep=1) must NEVER delete the safety snapshot.
    (save_dir / "slot1.sav").write_bytes(b"SAVE-V2")
    second = save_sync.auto_snapshot(prefix, "MyGame", "after-play", "ap", keep=1, dest_root=snap_root)
    assert second is not None and second.is_file()
    assert safety.is_file()


def test_relocate_interrupted_in_integration_step_keeps_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    old_dir = tmp_path / "src" / "Games" / "G"
    new_dir = tmp_path / "dst" / "Games" / "G"
    new_dir.mkdir(parents=True)
    old_pfx = tmp_path / "src" / "Prefixes" / "G"
    new_pfx = tmp_path / "dst" / "Prefixes" / "G"
    new_pfx.mkdir(parents=True)
    (new_dir / "game.exe").write_bytes(b"MZ")
    # Old manifest still points to old_pfx after folder move crashed in "integration".
    (new_dir / manifest.MANIFEST_V2).write_text(
        json.dumps({
            "schema": 2,
            "id": "u1",
            "name": "G",
            "game": {"dir": str(new_dir), "exe": "game.exe"},
            "prefix": {"path": str(old_pfx)},
        }),
        encoding="utf-8",
    )
    jdir = tmp_path / "state" / "home2play" / "relocations"
    jdir.mkdir(parents=True)
    jfile = jdir / "u1.json"
    jfile.write_text(
        json.dumps({
            "name": "G",
            "uid": "u1",
            "step": "integration",
            "target_root": str(tmp_path / "dst"),
            "old_dir": str(old_dir),
            "new_dir": str(new_dir),
            "old_prefix": str(old_pfx),
            "new_prefix": str(new_pfx),
        }),
        encoding="utf-8",
    )

    found = relocate.interrupted_moves()
    assert len(found) == 1
    assert jfile.exists()


def test_adopt_interrupted_before_post_install_steps_keeps_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    lib = tmp_path / "lib"
    gdir = lib / "Games" / "G"
    gdir.mkdir(parents=True)
    (gdir / "game.exe").write_bytes(b"MZ")
    (gdir / manifest.MANIFEST_V2).write_text(
        json.dumps({
            "schema": 2,
            "id": "u9",
            "name": "G",
            "game": {"dir": "Games/G", "exe": "game.exe"},
            "prefix": {"path": "Prefixes/G"},
        }),
        encoding="utf-8",
    )
    jdir = tmp_path / "state" / "home2play" / "adoptions"
    jdir.mkdir(parents=True)
    jfile = jdir / "u9.json"
    jfile.write_text(
        json.dumps({
            "name": "G",
            "uid": "u9",
            "library_root": str(lib),
            "game_dir": str(gdir),
            "step": adopt.STEP_SAVES,
            "has_post_install_steps": True,
            "moves": [],
        }),
        encoding="utf-8",
    )

    found = adopt.interrupted_adoptions()
    assert len(found) == 1
    assert jfile.exists()


def test_extract_game_archive_does_not_overwrite_existing_folder(tmp_path: Path) -> None:
    dest_root = tmp_path / "Games"
    existing = dest_root / "MyGame"
    existing.mkdir(parents=True)
    (existing / "keep.txt").write_text("original", encoding="utf-8")

    arc = tmp_path / "MyGame.zip"
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr("MyGame/keep.txt", "new")
        zf.writestr("MyGame/game.exe", b"MZ" + b"\x00" * 64)

    out = extractor.extract_game_archive(arc, dest_root, "MyGame")
    assert out != existing
    assert out.name == "MyGame (2)"
    assert (existing / "keep.txt").read_text(encoding="utf-8") == "original"
    assert (out / "keep.txt").read_text(encoding="utf-8") == "new"


def test_orphan_compatdata_protects_external_and_standalone_prefixes(tmp_path: Path) -> None:
    steam_root = tmp_path / "steam"
    compat = steam_root / "steamapps" / "compatdata"
    ext_compat = compat / "2999999991"
    (ext_compat / "pfx" / "drive_c").mkdir(parents=True)
    orphan_compat = compat / "2999999992"
    (orphan_compat / "pfx" / "drive_c").mkdir(parents=True)
    paths = steam_paths.SteamPaths(
        steam_root=steam_root,
        user_id="12345",
        userdata_dir=steam_root / "userdata" / "12345",
        shortcuts_vdf=steam_root / "userdata" / "12345" / "config" / "shortcuts.vdf",
        config_vdf=steam_root / "config" / "config.vdf",
        grid_dir=steam_root / "userdata" / "12345" / "config" / "grid",
        compatdata_dir=compat,
    )
    ctx = cleanup._ScanContext(paths, None, tmp_path / "home", None)
    ctx.shortcuts_readable = True
    ctx.external_scan_failed = False
    ctx.active_external_prefixes = {(ext_compat / "pfx").resolve()}
    found = [cand.path for cand, _ in cleanup._find_orphan_compatdata(ctx)]
    assert ext_compat not in found
    assert orphan_compat in found
    ctx.external_scan_failed = True
    assert list(cleanup._find_orphan_compatdata(ctx)) == []


def test_set_steam_app_launch_options_rejects_nul_byte(tmp_path: Path) -> None:
    cfg = tmp_path / "config" / "localconfig.vdf"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('"UserLocalConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n\t\t\t{\n\t\t\t\t"apps"\n\t\t\t\t{\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n')
    paths = steam_paths.SteamPaths(
        steam_root=tmp_path,
        user_id="1",
        userdata_dir=tmp_path,
        shortcuts_vdf=tmp_path / "config" / "shortcuts.vdf",
        config_vdf=tmp_path / "config" / "config.vdf",
        grid_dir=tmp_path / "config" / "grid",
        compatdata_dir=tmp_path / "compatdata",
    )
    with pytest.raises(ValueError):
        steam_compat.set_steam_app_launch_options(paths, 123, "FOO=1\x00BAR")


def test_collect_log_for_clipboard_reads_real_data_dir_log(tmp_path: Path) -> None:
    data = tmp_path / ".local" / "share" / "home2play"
    data.mkdir(parents=True)
    (data / "home2play.log").write_text("line1\nERROR boom\n", encoding="utf-8")
    text = ui_cards.collect_log_for_clipboard(home=tmp_path)
    assert "ERROR boom" in text


def test_lan_service_restores_previous_game_transfer_handler_on_release(tmp_path: Path) -> None:
    h1, h2 = object(), object()
    svc = lan_service.LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=tmp_path / "t.json")
    try:
        l1 = svc.acquire("game_receive", repo_root=tmp_path / "r1", game_transfer_handler=h1)
        assert l1.server.game_transfer_handler is h1
        l2 = svc.acquire("game_receive", repo_root=tmp_path / "r2", game_transfer_handler=h2)
        assert l1.server.game_transfer_handler is h2
        l2.release()
        assert l1.server.game_transfer_handler is h1
        l1.release()
        assert svc.server is None
    finally:
        svc.stop_all()


def test_clean_orphan_staging_respects_keep_token_and_recent_part(tmp_path: Path) -> None:
    games_dir = tmp_path / "Games"
    games_dir.mkdir()
    old_ts = time.time() - (lgt.ORPHAN_STAGING_AGE_SECS + 3600)

    kept = games_dir / f"{lgt.STAGING_PREFIX}1111222233334444"
    kept.mkdir()
    (kept / lgt.STAGING_MARKER).write_text("home2play-lan-staging\n")
    os.utime(kept / lgt.STAGING_MARKER, (old_ts, old_ts))
    os.utime(kept, (old_ts, old_ts))

    active_sub = games_dir / f"{lgt.STAGING_PREFIX}aaaa222233334444"
    (active_sub / "sub").mkdir(parents=True)
    (active_sub / lgt.STAGING_MARKER).write_text("home2play-lan-staging\n")
    os.utime(active_sub / lgt.STAGING_MARKER, (old_ts, old_ts))
    os.utime(active_sub, (old_ts, old_ts))
    (active_sub / "sub" / ".part-big.pak.tmp").write_bytes(b"x" * 16)

    stale = games_dir / f"{lgt.STAGING_PREFIX}deadbeef00001111"
    stale.mkdir()
    (stale / lgt.STAGING_MARKER).write_text("home2play-lan-staging\n")
    os.utime(stale / lgt.STAGING_MARKER, (old_ts, old_ts))
    os.utime(stale, (old_ts, old_ts))

    lgt.clean_orphan_staging(games_dir, keep_token="1111222233334444")
    assert kept.is_dir()
    assert active_sub.is_dir()
    assert not stale.exists()


def test_lan_transfer_staged_hashes_ignores_traversal_and_outside_paths(tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("top-secret", encoding="utf-8")

    # Exercise the exact staged_hashes validation filter via a mocked peer response.
    src_root = tmp_path / "src" / "Games" / "G"
    src_root.mkdir(parents=True)
    exe = src_root / "game.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 64)
    game = lgt.StandaloneGame(
        name="G",
        game_dir=src_root,
        exe_path=exe,
        prefix_dir=tmp_path / "pfx",
        proton_name="",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=src_root / "launch.sh",
        desktop_file=tmp_path / "g.desktop",
        uid="u-staged",
    )

    t_client = tmp_path / "client.json"
    t_host = tmp_path / "host.json"
    host_repo = tmp_path / "host_repo"
    host_repo.mkdir()
    lib_dst = library.ensure_library(tmp_path / "dst" / library.LIBRARY_DIRNAME, label="Dst")

    ctrl = lgt.GameReceiveController(
        on_offer=lambda offer: ctrl.accept_offer(offer.session_id, lib_dst),
    )
    with lan_sync.LanSyncServer(
        host_repo, "Host", bind_host="127.0.0.1", port=0, trusted_path=t_host,
        enabled_services=("pairing", "game_receive"), game_transfer_handler=ctrl,
    ) as srv:
        srv.open_pairing()
        peer_id = lan_sync.pair_with_peer(
            f"127.0.0.1:{srv.port}",
            confirm_sas=lambda _d, _s: (
                srv.confirm_pairing(srv.activity.pending_pair_id, True) or True
            ),
            trusted_path=t_client,
        )
        orig_json_req = lgt._PinnedKeepAliveClient.json_request
        seen_commits: list[dict] = []

        def _wrapped_json_req(self_c, method, path, payload=None, **kw):
            if path.endswith("/commit") and isinstance(payload, dict):
                seen_commits.append(dict(payload))
            st, resp = orig_json_req(self_c, method, path, payload, **kw)
            if path.endswith("/manifest") and st == 200:
                resp = dict(resp)
                resp["staged_hashes"] = {
                    str(outside): "a" * 64,
                    "../secret.txt": "b" * 64,
                    "/dev/zero": "c" * 64,
                }
            return st, resp

        with mock.patch.object(lgt._PinnedKeepAliveClient, "json_request", _wrapped_json_req):
            res = lgt.send_game_to_peer(peer_id, game, trusted_path=t_client)
        assert res.game_name == "G"
        assert seen_commits and set(seen_commits[0]["hashes"].keys()) == {"game.exe"}
