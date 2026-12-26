"""Stage 0 characterization tests before structural refactoring (plano_refatoracao.txt):

- 0.2: Dialog lifecycle with active worker (close/cancel/late callbacks) in sync_all_dialog & game_transfer_dialog.
- 0.3: Transactional journal rollback/recovery in save_sync.py and standalone.py.
- 0.4: Clean-subprocess import order checks (circular-import guard) and lan_sync private-hook inventory.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import shiboken6
from PySide6.QtCore import QEvent, QSettings, QThread
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QListWidget, QPushButton, QWidget

from home2play import lan_sync, save_sync, standalone
from home2play.i18n import tr
from home2play.lan_game_transfer import DestinationSpace, GameTransferProgress, GameTransferResult, RemoteGameInfo
from home2play.library import Library
from home2play.manifest import MANIFEST_V2
from home2play.operations import path_identity, write_journal
from home2play.standalone import StandaloneGame


def _find_button(dlg: QDialog, key: str) -> QPushButton:
    label = tr(key)
    for btn in dlg.findChildren(QPushButton):
        if btn.text() == label:
            return btn
    raise AssertionError(f"Button not found for key {key!r} ({label!r})")


def _make_game(tmp_path: Path, name: str = "Demo") -> StandaloneGame:
    gdir = tmp_path / "Games" / name
    gdir.mkdir(parents=True)
    exe = gdir / "game.exe"
    exe.write_bytes(b"MZ")
    pfx = tmp_path / "Prefixes" / "uid-demo"
    pfx.mkdir(parents=True)
    return StandaloneGame(
        name=name,
        game_dir=gdir,
        exe_path=exe,
        prefix_dir=pfx,
        proton_name="",
        winedlloverrides="",
        launch_options="",
        desktop_file=None,
        launch_script=gdir / "launch.sh",
        uid="uid-demo",
        steam_appid=42,
    )


# ---------------------------------------------------------------------------
# Stage 0.2: Dialog lifecycle with active workers (sync_all & game_transfer)
# ---------------------------------------------------------------------------


def test_sync_all_dialog_close_while_running_cancels_and_ignores_late_finish(tmp_path: Path) -> None:
    from home2play.ui_dialogs import sync_all_dialog as dialog

    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win.mode_env = SimpleNamespace(steamos=False, default_mode="standalone")  # type: ignore[attr-defined]
    win.paths = None  # type: ignore[attr-defined]
    win.settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)  # type: ignore[attr-defined]
    win._closing_pending = False  # type: ignore[attr-defined]
    workers: list[QThread] = []
    win._track_worker = workers.append  # type: ignore[attr-defined]

    local = _make_game(tmp_path, "LocalOnly")
    lib = Library("disk", tmp_path, "Internal", True, True)
    started = threading.Event()
    saw_cancel = threading.Event()
    release_worker = threading.Event()

    def _blocking_send(_peer, _game, *, on_progress=None, cancelled=None, **_kwargs):
        started.set()
        if on_progress is not None:
            on_progress(GameTransferProgress("transferring", 10, 100, 0, 1))
        for _ in range(400):
            if cancelled is not None and cancelled():
                saw_cancel.set()
                break
            if release_worker.wait(0.01):
                break
        # Return a normal result AFTER the dialog closed to exercise the late _done guard.
        return GameTransferResult("LocalOnly", 1, 0, 100, 100)

    def _drive_dialog(dlg: QDialog) -> int:
        dlg.show()
        items = dlg.findChild(QListWidget, "sync_all_items")
        assert items is not None
        for _ in range(100):
            if items.count() == 1:
                break
            QTest.qWait(10)
        assert items.count() == 1
        _find_button(dlg, "sync_all.btn_sync_selected").click()
        assert started.wait(3.0)
        # Reject dialog while worker is still executing -> must set cancel_ev and mark state["open"]=False.
        dlg.reject()
        assert saw_cancel.wait(3.0)
        release_worker.set()
        return 0

    try:
        with (
            mock.patch.object(dialog, "list_trusted_peers", return_value={"id": {"device": "Peer"}}),
            mock.patch.object(dialog, "list_standalone_games", return_value=[local]),
            mock.patch.object(dialog, "fetch_remote_plan", return_value=([], False, DestinationSpace(10 * 1024**3))),
            mock.patch.object(dialog, "quick_game_size", return_value=(1, 100)),
            mock.patch.object(dialog, "discover_libraries", return_value=[lib]),
            mock.patch.object(dialog, "send_game_to_peer", side_effect=_blocking_send),
            mock.patch.object(QDialog, "exec", _drive_dialog),
        ):
            dialog.open_sync_all_dialog(win, "id")  # type: ignore[arg-type]
        for w in list(workers):
            assert w.wait(3000)
        app.processEvents()
    finally:
        win.close()
        app.processEvents()


def test_sync_all_dialog_close_at_end_still_finalizes_pulled_extras_and_steam(tmp_path: Path) -> None:
    from home2play.lan_game_transfer import GameTransferOffer, RemoteGameInfo
    from home2play.mode_switch import STEAM
    from home2play.ui_dialogs import sync_all_dialog as dialog

    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win.mode_env = SimpleNamespace(steamos=False, default_mode=STEAM)  # type: ignore[attr-defined]
    win.paths = SimpleNamespace(grid_dir=tmp_path / "grid")  # type: ignore[attr-defined]
    win._vdf_corrupt = False  # type: ignore[attr-defined]
    win.settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)  # type: ignore[attr-defined]
    win._closing_pending = False  # type: ignore[attr-defined]
    workers: list[QThread] = []
    win._track_worker = workers.append  # type: ignore[attr-defined]
    queued_edits: list[object] = []
    win.enqueue_vdf_edit = queued_edits.append  # type: ignore[attr-defined]
    refreshed: list[bool] = []
    win._refresh_shortcuts = lambda: refreshed.append(True)  # type: ignore[attr-defined]

    installed = _make_game(tmp_path, "PulledGame")
    offer = GameTransferOffer(
        session_id="tx1",
        peer_id="id",
        peer_device="Peer",
        peer_fp="fp",
        name="PulledGame",
        exe_rel="game.exe",
        total_bytes=100,
        file_count=1,
        steam_appid=None,
        winedlloverrides="",
        note="great game",
        status="playing",
    )
    remote = RemoteGameInfo(installed.uid, "PulledGame", 1, 100, 0)
    lib = Library("disk", tmp_path, "Internal", True, True)
    started = threading.Event()
    release_pull = threading.Event()

    def _pull(_peer, _rg, _lib, **_kwargs):
        started.set()
        release_pull.wait(3.0)
        return installed, offer, GameTransferResult("PulledGame", 1, 0, 100, 100)

    def _drive_dialog(dlg: QDialog) -> int:
        dlg.show()
        items = dlg.findChild(QListWidget, "sync_all_items")
        assert items is not None
        for _ in range(100):
            if items.count() == 1:
                break
            QTest.qWait(10)
        assert items.count() == 1
        _find_button(dlg, "sync_all.btn_sync_selected").click()
        assert started.wait(3.0)
        # Close dialog right before pull finishes: pulled game must still get extras + Steam queue.
        dlg.reject()
        return 0

    applied_extras: list[str] = []
    try:
        with (
            mock.patch.object(dialog, "list_trusted_peers", return_value={"id": {"device": "Peer"}}),
            mock.patch.object(dialog, "list_standalone_games", return_value=[]),
            mock.patch.object(dialog, "fetch_remote_plan", return_value=([remote], False, DestinationSpace(10 * 1024**3))),
            mock.patch.object(dialog, "discover_libraries", return_value=[lib]),
            mock.patch.object(dialog, "pull_game_from_peer", side_effect=_pull),
            mock.patch.object(dialog, "_apply_received_extras", side_effect=lambda _w, g, _o: applied_extras.append(g.uid)),
            mock.patch.object(dialog, "is_gamescope_session", return_value=False),
            mock.patch.object(dialog, "is_steam_running", return_value=True),
            mock.patch.object(QDialog, "exec", _drive_dialog),
        ):
            dialog.open_sync_all_dialog(win, "id")  # type: ignore[arg-type]
            # Process deleteLater() so the C++ QDialog is gone before the worker completes.
            app.processEvents()
            release_pull.set()
            for w in list(workers):
                assert w.wait(3000)
            app.processEvents()
        assert applied_extras == [installed.uid]
        assert len(queued_edits) == 1
        assert refreshed == [True]
    finally:
        win.close()
        app.processEvents()


def test_game_transfer_send_dialog_close_while_running_cancels_cleanly(tmp_path: Path) -> None:
    from home2play.ui_dialogs import game_transfer_dialog as dialog

    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win._closing_pending = False  # type: ignore[attr-defined]
    win.paths = None  # type: ignore[attr-defined]
    win.settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)  # type: ignore[attr-defined]
    workers: list[QThread] = []
    win._track_worker = workers.append  # type: ignore[attr-defined]

    game = _make_game(tmp_path, "SendClose")
    started = threading.Event()
    saw_cancel = threading.Event()

    def _blocking_send(_peer, _game, *, on_progress=None, cancelled=None, **_kwargs):
        started.set()
        if on_progress is not None:
            on_progress(GameTransferProgress("transferring", 20, 100, 0, 1))
        for _ in range(400):
            if cancelled is not None and cancelled():
                saw_cancel.set()
                return GameTransferResult("SendClose", 0, 0, 20, 100)
            QTest.qSleep(5)
        raise AssertionError("cancel was never signaled on dialog close")

    def _drive_send(dlg: QDialog) -> int:
        dlg.show()
        app.processEvents()
        _find_button(dlg, "game_transfer.btn_send").click()
        assert started.wait(3.0)
        dlg.reject()
        assert saw_cancel.wait(3.0)
        return 0

    try:
        with (
            mock.patch.object(dialog, "running_game_prefixes", return_value=set()),
            mock.patch.object(dialog, "cover_path", return_value=None),
            mock.patch.object(dialog, "list_trusted_peers", return_value={"id": {"device": "Deck", "address": "10.0.0.2"}}),
            mock.patch.object(dialog, "quick_game_size", return_value=(1, 100)),
            mock.patch.object(dialog, "send_game_to_peer", side_effect=_blocking_send),
            mock.patch.object(QDialog, "exec", _drive_send),
        ):
            dialog.open_send_game_dialog(win, game)  # type: ignore[arg-type]
        for w in list(workers):
            assert w.wait(3000)
        app.processEvents()
    finally:
        win.close()
        app.processEvents()


def test_game_transfer_receive_dialog_close_releases_lease_and_cancels(tmp_path: Path) -> None:
    from home2play.ui_dialogs import game_transfer_dialog as dialog

    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win._closing_pending = False  # type: ignore[attr-defined]
    win.mode_env = SimpleNamespace(steamos=False, default_mode="standalone")  # type: ignore[attr-defined]
    win.paths = None  # type: ignore[attr-defined]
    win.settings = QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat)  # type: ignore[attr-defined]
    fake_lease = mock.Mock()
    fake_lease.server = SimpleNamespace(port=28842)
    captured_controller: list[object] = []

    def _acquire(*_services: str, game_transfer_handler=None, **_kwargs):
        captured_controller.append(game_transfer_handler)
        return fake_lease

    win.lan_service = SimpleNamespace(acquire=_acquire)  # type: ignore[attr-defined]
    lib = Library("internal", tmp_path, "Internal", True, True)

    def _drive_recv(dlg: QDialog) -> int:
        dlg.show()
        for _ in range(50):
            if captured_controller:
                break
            QTest.qWait(10)
        assert len(captured_controller) == 1
        ctrl = captured_controller[0]
        with mock.patch.object(ctrl, "cancel_active") as cancel_spy:
            dlg.reject()
            cancel_spy.assert_called_once_with()
        return 0

    try:
        with (
            mock.patch.object(dialog, "discover_libraries", return_value=[lib]),
            mock.patch.object(dialog, "list_trusted_peers", return_value={}),
            mock.patch.object(dialog, "get_local_ips", return_value=["127.0.0.1"]),
            mock.patch.object(QDialog, "exec", _drive_recv),
        ):
            dialog.open_receive_game_dialog(win)  # type: ignore[arg-type]
        fake_lease.release.assert_called_once_with()
        app.processEvents()
    finally:
        win.close()
        app.processEvents()


# ---------------------------------------------------------------------------
# Stage 0.3: Transactional journal rollback/recovery in save_sync & standalone
# ---------------------------------------------------------------------------


def test_save_sync_commit_staged_files_rolls_back_on_post_commit_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    pfx = tmp_path / "pfx"
    pfx.mkdir()
    existing = pfx / "slot1.sav"
    existing.write_bytes(b"ORIGINAL")
    created = pfx / "slot2.sav"

    tmp1 = pfx / ".slot1.tmp"
    tmp1.write_bytes(b"NEW-1")
    tmp2 = pfx / ".slot2.tmp"
    tmp2.write_bytes(b"NEW-2")

    def _fail_post() -> None:
        raise RuntimeError("post-commit boom")

    with pytest.raises(RuntimeError, match="post-commit boom"):
        save_sync._commit_staged_files(
            [(tmp1, existing), (tmp2, created)],
            post_commit=_fail_post,
            lock_root=pfx,
        )

    assert existing.read_bytes() == b"ORIGINAL"
    assert not created.exists()
    assert not tmp1.exists()
    assert not tmp2.exists()
    assert list(pfx.glob("*.bak.tmp")) == []


def test_reconcile_save_restore_committing_preserves_independently_modified_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    pfx = tmp_path / "pfx"
    pfx.mkdir()

    # File A: target still has tmp_id -> should roll back to bak (orig_id).
    target_a = pfx / "a.sav"
    target_a.write_bytes(b"TMP-A")
    bak_a = pfx / ".a.sav.bak.tmp"
    bak_a.write_bytes(b"ORIG-A")

    # File B: target was modified after crash (different inode from tmp_id) -> preserve both target and bak.
    target_b = pfx / "b.sav"
    target_b.write_bytes(b"USER-EDITED-B")
    bak_b = pfx / ".b.sav.bak.tmp"
    bak_b.write_bytes(b"ORIG-B")

    # File C: did not exist before restore, still holds tmp_id -> remove target.
    target_c = pfx / "c.sav"
    target_c.write_bytes(b"NEW-C")

    jpath = tmp_path / "restore.json"
    data = {
        "lock_root": str(pfx),
        "step": "committing",
        "entries": [
            {
                "target": str(target_a),
                "tmp": str(pfx / ".a.tmp"),
                "bak": str(bak_a),
                "existed": True,
                "orig_id": path_identity(bak_a),
                "tmp_id": path_identity(target_a),
                "bak_placeholder_id": None,
            },
            {
                "target": str(target_b),
                "tmp": str(pfx / ".b.tmp"),
                "bak": str(bak_b),
                "existed": True,
                "orig_id": path_identity(bak_b),
                "tmp_id": [-1, -1],
                "bak_placeholder_id": None,
            },
            {
                "target": str(target_c),
                "tmp": str(pfx / ".c.tmp"),
                "bak": None,
                "existed": False,
                "orig_id": None,
                "tmp_id": path_identity(target_c),
                "bak_placeholder_id": None,
            },
        ],
    }
    write_journal(jpath, data, "committing")
    save_sync.reconcile_save_restore(jpath, data)

    assert target_a.read_bytes() == b"ORIG-A"
    assert not bak_a.exists()
    assert target_b.read_bytes() == b"USER-EDITED-B"
    assert bak_b.read_bytes() == b"ORIG-B"
    assert not target_c.exists()
    assert not jpath.exists()

    # Committed step cleans up leftover backups matching orig_id.
    j_done = tmp_path / "restore_done.json"
    done_data = {
        "lock_root": str(pfx),
        "step": "committed",
        "entries": [{"bak": str(bak_b), "orig_id": path_identity(bak_b)}],
    }
    write_journal(j_done, done_data, "committed")
    save_sync.reconcile_save_restore(j_done, done_data)
    assert not bak_b.exists()
    assert not j_done.exists()


def test_standalone_reconcile_install_rolls_back_moved_folder_and_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    src_parent = tmp_path / "Downloads"
    dst_parent = tmp_path / "Games"
    src_parent.mkdir()
    dst_parent.mkdir()

    src = src_parent / "MovedTitle"
    src.mkdir()
    (src / "game.exe").write_bytes(b"MZ")
    src_id = path_identity(src)

    # Simulate crash after moving src -> target and writing launch.sh (before manifest).
    target = dst_parent / "MovedTitle"
    os.rename(src, target)
    launch = target / "launch.sh"
    launch.write_text("#!/bin/sh\n", encoding="utf-8")

    op_id = "op-rollback-1"
    stage = dst_parent / f".deckinstall-move-{op_id}"
    stage.mkdir()
    jpath = tmp_path / f"{op_id}.json"
    state = {
        "type": "install",
        "title": "MovedTitle",
        "target": str(target.resolve()),
        "target_parent": path_identity(dst_parent),
        "target_before": None,
        "target_id": path_identity(target),
        "source": str(src),
        "source_id": src_id,
        "source_parent": path_identity(src_parent),
        "destination": str(target),
        "stage": str(stage),
        "single_exe": False,
        "empty_target": False,
        "new_dirs": [],
        "files": [{"path": str(launch)}],
        "foreign_backup": None,
        "manifest_before": None,
        "uid": "uid-1",
        "step": "integrating",
    }
    write_journal(jpath, state, "integrating")

    recovered = standalone.reconcile_install(jpath, state)
    assert recovered is None
    assert not target.exists()
    assert not stage.exists()
    assert not jpath.exists()
    assert (src / "game.exe").is_file()
    assert not (src / "launch.sh").exists()
    assert not (src / MANIFEST_V2).exists()


# ---------------------------------------------------------------------------
# Stage 0.4: Clean-subprocess import checks & lan_sync private-hook inventory
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "import_order",
    [
        "home2play.lan_game_transfer, home2play.lan_sync, home2play.save_sync, home2play.runtime_manager, home2play.standalone, home2play.ui",
        "home2play.runtime_manager, home2play.save_sync, home2play.standalone, home2play.lan_sync, home2play.lan_game_transfer",
        "home2play.standalone, home2play.runtime_manager, home2play.save_sync, home2play.library, home2play.sdcard_compat",
        "home2play.save_sync, home2play.standalone, home2play.runtime_manager, home2play.ui_flow_saves",
        (
            "home2play.lan_transport, home2play.lan_identity, home2play.lan_discovery, "
            "home2play.lan_transfer.protocol, home2play.lan_transfer.staging, "
            "home2play.lan_transfer.client_push, home2play.lan_transfer.client_pull, "
            "home2play.lan_transfer.server, home2play.save_sync_decision, "
            "home2play.save_discovery, home2play.save_snapshot, home2play.save_restore, "
            "home2play.umu_index, home2play.archive_extract, home2play.installer_runner, "
            "home2play.cleanup_scan, home2play.cleanup_exec, home2play.adopt_plan, "
            "home2play.adopt_exec, home2play.runtime_catalog, home2play.runtime_install, "
            "home2play.standalone_model, home2play.standalone_launch, home2play.standalone_install"
        ),
        (
            "home2play.standalone_install, home2play.runtime_install, home2play.save_restore, "
            "home2play.adopt_exec, home2play.cleanup_exec, home2play.installer_runner, "
            "home2play.ui_dialogs.sync_all_service, home2play.ui_dialogs.game_transfer_service, "
            "home2play.ui_dialogs.configure_game_dialog, home2play.ui_dialogs.lan_sync_dialog, "
            "home2play.ui_dialogs.save_sync_dialog, home2play.ui_dialogs.proton_bulk_dialog, "
            "home2play.ui_dialogs.devices_dialog"
        ),
    ],
)
def test_clean_subprocess_imports_no_circular_errors(import_order: str) -> None:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    src_path = str(Path(__file__).resolve().parent.parent / "src")
    env["PYTHONPATH"] = f"{src_path}:{env['PYTHONPATH']}" if env.get("PYTHONPATH") else src_path
    proc = subprocess.run(
        [sys.executable, "-c", f"import {import_order}"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Import order failed ({import_order}):\n{proc.stderr}"


def test_lan_sync_shared_hooks_inventory_present() -> None:
    """Track lan_sync hooks currently monkeypatched by tests or used by lan_game_transfer before Stage 2.1."""
    expected_attrs = (
        "_DeadlineReader",
        "_client_ssl_context",
        "_ensure_device_tls",
        "_peer_info",
        "_https_request",
        "_https_response",
        "_trusted_path",
        "DEFAULT_TRUSTED_PEERS_PATH",
        "replica_prepare_lock",
    )
    for attr in expected_attrs:
        assert hasattr(lan_sync, attr), f"Missing expected lan_sync symbol {attr!r} before Stage 2.1 migration"
    assert RemoteGameInfo is not None


@pytest.mark.parametrize("emit_before_destroy", [True, False])
def test_receive_game_dialog_close_before_commit_still_finalizes_headless(
    tmp_path: Path, emit_before_destroy: bool,
) -> None:
    """Committed transfers finalize once on the GUI thread even if ReceiveGameDialog is destroyed mid-delivery."""
    from home2play.lan_game_transfer import GameTransferOffer
    from home2play.mode_switch import STEAM
    from home2play.ui_dialogs import game_transfer_dialog as dialog
    from home2play.ui_dialogs.game_transfer_service import CommittedPostProcessResult

    app = QApplication.instance() or QApplication([])
    main_thread = app.thread()
    win = QWidget()
    win.paths = SimpleNamespace(grid_dir=tmp_path / "grid")  # type: ignore[attr-defined]
    win._vdf_corrupt = False  # type: ignore[attr-defined]
    win.settings = QSettings(str(tmp_path / "recv.ini"), QSettings.Format.IniFormat)  # type: ignore[attr-defined]
    win._closing_pending = False  # type: ignore[attr-defined]
    win._closed = False  # type: ignore[attr-defined]
    win._standalone_games = []  # type: ignore[attr-defined]
    workers: list[QThread] = []
    win._track_worker = workers.append  # type: ignore[attr-defined]
    queued_edits: list[object] = []
    win.enqueue_vdf_edit = queued_edits.append  # type: ignore[attr-defined]
    refreshed: list[bool] = []
    win._refresh_shortcuts = lambda: refreshed.append(True)  # type: ignore[attr-defined]

    game = _make_game(tmp_path, "ReceivedEarlyClose")
    offer = GameTransferOffer(
        session_id="rx1",
        peer_id="peer-1",
        peer_device="Peer",
        peer_fp="fp",
        name="ReceivedEarlyClose",
        exe_rel="game.exe",
        total_bytes=128,
        file_count=1,
        steam_appid=None,
        winedlloverrides="",
        note="received note",
        status="playing",
    )
    bg_calls: list[tuple[str, bool]] = []
    applied_extras: list[tuple[str, bool]] = []

    try:
        with (
            mock.patch.object(
                dialog,
                "_apply_received_extras",
                side_effect=lambda _w, g, _o: applied_extras.append((g.uid, QThread.currentThread() is main_thread)),
            ),
            mock.patch.object(dialog, "is_gamescope_session", return_value=False),
            mock.patch.object(dialog, "is_steam_running", return_value=True),
            mock.patch.object(
                dialog,
                "finalize_received_game_background",
                side_effect=lambda g, *, paths, run_steam_switch: (
                    bg_calls.append((g.uid, run_steam_switch)),
                    CommittedPostProcessResult(save_applied=True),
                )[1],
            ),
        ):
            dlg = dialog.ReceiveGameDialog(win)  # type: ignore[arg-type]
            on_committed = dlg._controller._on_committed
            assert on_committed is not None

            def _destroy_dlg() -> None:
                dlg.reject()
                dlg.deleteLater()
                app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                assert not shiboken6.isValid(dlg)

            if emit_before_destroy:
                # Emit from background thread while dialog is still open, then destroy dialog BEFORE event delivery.
                t = threading.Thread(target=on_committed, args=(game, offer, STEAM))
                t.start()
                t.join(timeout=3.0)
                assert not t.is_alive()
                _destroy_dlg()
            else:
                _destroy_dlg()
                t = threading.Thread(target=on_committed, args=(game, offer, STEAM))
                t.start()
                t.join(timeout=3.0)
                assert not t.is_alive()

            for _ in range(100):
                app.processEvents()
                if workers and refreshed:
                    break
                QTest.qWait(10)
            for w in list(workers):
                assert w.wait(3000)
            app.processEvents()

        assert applied_extras == [(game.uid, True)]
        assert len(queued_edits) == 1
        assert bg_calls == [(game.uid, False)]
        assert refreshed == [True]
    finally:
        win.close()
        app.processEvents()


def test_save_sync_keep_spinbox_raise_cancels_lower_pending_prune(tmp_path: Path) -> None:
    """Raising retention while an earlier prune is running must not later prune to a stale lower value."""
    from home2play.ui_dialogs import save_sync_dialog as ssd

    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win.settings = QSettings(str(tmp_path / "keep.ini"), QSettings.Format.IniFormat)  # type: ignore[attr-defined]
    win.settings.setValue(ssd.KEEP_KEY, 10)  # type: ignore[attr-defined]
    win._closing_pending = False  # type: ignore[attr-defined]
    win._closed = False  # type: ignore[attr-defined]
    win._standalone_games = []  # type: ignore[attr-defined]
    win._steam_shortcuts = []  # type: ignore[attr-defined]
    win._external_games = []  # type: ignore[attr-defined]
    win._external_save_targets = []  # type: ignore[attr-defined]
    win.paths = None  # type: ignore[attr-defined]
    workers: list[QThread] = []
    win._track_worker = workers.append  # type: ignore[attr-defined]

    started_first = threading.Event()
    release_first = threading.Event()
    prune_calls: list[int] = []

    def _fake_prune(keep: int) -> int:
        prune_calls.append(keep)
        if len(prune_calls) == 1:
            started_first.set()
            release_first.wait(3.0)
        return 0

    try:
        with (
            mock.patch.object(ssd, "prune_all_snapshots", side_effect=_fake_prune),
            mock.patch.object(ssd, "refresh_saves_page"),
        ):
            page = ssd.build_saves_page(win)  # type: ignore[arg-type]
            spin = win.spin_save_keep  # type: ignore[attr-defined]
            # 10 -> 9 starts first prune; while running, user drops to 3 then raises back to 8.
            spin.setValue(9)
            assert started_first.wait(3.0)
            spin.setValue(3)
            spin.setValue(8)
            release_first.set()

            for _ in range(100):
                app.processEvents()
                if len(prune_calls) >= 2 and all(not w.isRunning() for w in list(workers)):
                    break
                QTest.qWait(10)
            for w in list(workers):
                assert w.wait(3000)
            app.processEvents()

            assert prune_calls == [9, 8]
            page.deleteLater()
    finally:
        win.close()
        app.processEvents()


def test_finalize_staged_game_journal_unlink_failure_does_not_rollback_installed_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If removing the lan_transfer journal fails after install_fn succeeds, keep the installed game."""
    from home2play.lan_transfer import staging as st

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    lib_root = tmp_path / "Library"
    lib_root.mkdir()
    staging_dir = lib_root / ".home2play-staging-rx"
    staging_dir.mkdir()
    (staging_dir / st.STAGING_MARKER).write_text("home2play-lan-staging\n", encoding="utf-8")
    (staging_dir / "game.exe").write_bytes(b"MZ")
    final_dir = lib_root / "MyGame"
    lib = Library("disk", lib_root, "Internal", True, True)
    expected = _make_game(tmp_path / "fake", "MyGame")

    orig_unlink = Path.unlink

    def _fail_journal_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.suffix == ".json" and "lan_transfer" in self.parts:
            raise OSError("simulated unlink error")
        orig_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", _fail_journal_unlink)
    installed = st.finalize_staged_game(
        staging=staging_dir,
        final_dir=final_dir,
        name="MyGame",
        exe_rel="game.exe",
        steam_appid=None,
        winedlloverrides="",
        target_library=lib,
        origin_device="Peer",
        install_fn=lambda *_a, **_kw: expected,
        replace_fn=os.replace,
    )
    assert installed is expected
    assert final_dir.is_dir()
    assert (final_dir / "game.exe").is_file()
    assert not staging_dir.exists()


def test_save_restore_rollback_preserves_concurrent_target_modification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Immediate rollback must not overwrite a target modified concurrently after os.replace."""
    from home2play import save_restore

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg_data"))
    pfx = tmp_path / "pfx"
    pfx.mkdir()
    target = pfx / "slot1.sav"
    target.write_bytes(b"ORIGINAL")
    staged_tmp = pfx / ".slot1.sav.new.tmp"
    staged_tmp.write_bytes(b"RESTORED")

    def _concurrent_replace_and_fail() -> None:
        # Simulate another process replacing target with a new inode right before failure.
        ext = pfx / "concurrent.tmp"
        ext.write_bytes(b"CONCURRENT-USER-SAVE")
        os.replace(ext, target)
        raise RuntimeError("boom after commit")

    with pytest.raises(RuntimeError, match="boom after commit"):
        save_restore._commit_staged_files(
            [(staged_tmp, target)],
            lock_root=pfx,
            post_commit=_concurrent_replace_and_fail,
        )

    assert target.read_bytes() == b"CONCURRENT-USER-SAVE"
    # Backup and journal must remain preserved for safe inspection/reconciliation.
    baks = list(pfx.glob(".slot1.sav.*.bak.tmp"))
    assert len(baks) == 1
    assert baks[0].read_bytes() == b"ORIGINAL"
    from home2play.operations import journal_dir

    journals = list(journal_dir("save_restore").glob("*.json"))
    assert len(journals) == 1
