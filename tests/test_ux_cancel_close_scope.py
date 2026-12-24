"""Tests for cooperative cancellation, safe force-close, scoped busy state, and UX quick wins."""

from __future__ import annotations

import errno
import json
import os
import tempfile
import threading
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import QApplication, QScrollArea

from home2play import app_updater, fsutil, relocate, theme, ui, ui_flow_install, ui_flow_library, ui_flow_settings
from home2play.i18n import tr
from home2play.library import Library
from home2play.standalone import StandaloneGame
from home2play.ui_cards import PlainMessageBox
from home2play.ui_dialogs.remove_all_dialog import RemoveAllDialog
from home2play.ui_dialogs.uninstall_dialog import UninstallDialog
from home2play.ui_workers import StandaloneInstallWorker
from home2play.uninstall import UninstallItem, UninstallPlan


def _app() -> QApplication:
    inst = QApplication.instance()
    assert inst is None or isinstance(inst, QApplication)
    return inst or QApplication([])


def _window(app: QApplication, tmp: str) -> ui.MainWindow:
    with (
        mock.patch.object(ui, "resolve_steam_paths", return_value=None),
        mock.patch.object(ui, "find_steam_root", return_value=None),
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
        mock.patch.object(ui, "list_standalone_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
    ):
        win = ui.MainWindow(app)
    win.settings.clear()
    win._skip_vdf_close_prompt = True
    return win


def test_move_dir_safely_cancel_cleans_stage_and_keeps_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "src_game"
    src.mkdir()
    (src / "a.bin").write_bytes(b"A" * 2048)
    (src / "b.bin").write_bytes(b"B" * 2048)
    dst = tmp_path / "dst_game"

    def _exdev(s: Path | str, d: Path | str) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(fsutil.os, "rename", _exdev)
    seen_progress: list[tuple[int, int]] = []
    cancel_after_first = False

    def _prog(copied: int, total: int) -> None:
        nonlocal cancel_after_first
        seen_progress.append((copied, total))
        if copied > 0:
            cancel_after_first = True

    with pytest.raises(fsutil.CopyCancelledError):
        fsutil.move_dir_safely(src, dst, progress_cb=_prog, cancel_cb=lambda: cancel_after_first)

    assert seen_progress
    assert not dst.exists()
    assert not list(tmp_path.glob(".deckinstall-move-*"))
    assert (src / "a.bin").read_bytes() == b"A" * 2048
    assert (src / "b.bin").read_bytes() == b"B" * 2048


def test_standalone_install_worker_cancel_cleans_partial_copy_and_keeps_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    src = tmp_path / "source"
    src.mkdir()
    exe = src / "game.exe"
    exe.write_bytes(b"MZ" + b"0" * 4096)
    lib_root = tmp_path / "Lib"
    lib_root.mkdir()
    lib = Library("lib", lib_root, "Lib", True, True)

    def _exdev(s: Path | str, d: Path | str) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(fsutil.os, "rename", _exdev)
    worker = StandaloneInstallWorker(
        app_name="TestGame",
        exe_path=exe,
        steam_appid=None,
        create_menu_shortcut=False,
        create_desktop_shortcut=False,
        game_dir=src,
        library=lib,
        prepare_standalone_runtime=False,
    )
    cancelled: list[bool] = []
    worker.cancelled.connect(lambda: cancelled.append(True))
    worker.progress.connect(lambda pct: worker.cancel() if pct >= 0 else None)
    worker.cancel()
    worker.start()
    assert worker.wait(5000)
    app.processEvents()
    assert cancelled == [True]
    assert exe.exists()
    assert not (lib.games_dir / "TestGame").exists()


def test_relocate_game_cancel_rolls_back_via_journal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    old_lib = Library("old", tmp_path / "OldLib", "OldLib", True, True)
    new_lib = Library("new", tmp_path / "NewLib", "NewLib", False, True)
    for root in (old_lib.root, new_lib.root):
        (root / "Games").mkdir(parents=True, exist_ok=True)
        (root / "Prefixes").mkdir(parents=True, exist_ok=True)

    game_dir = old_lib.games_dir / "MyGame"
    game_dir.mkdir(parents=True)
    exe = game_dir / "game.exe"
    exe.write_bytes(b"MZ")
    launch = game_dir / "launch.sh"
    launch.write_text("#!/bin/sh\n", encoding="utf-8")
    pfx = old_lib.prefixes_dir / "uid1"
    pfx.mkdir(parents=True)
    (pfx / "pfx.txt").write_text("keep", encoding="utf-8")

    game = StandaloneGame(
        name="MyGame",
        game_dir=game_dir,
        exe_path=exe,
        prefix_dir=pfx,
        proton_name="",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=launch,
        desktop_file=game_dir / "MyGame.desktop",
        uid="uid1",
        schema=2,
    )
    plan = relocate.RelocatePlan(
        game=game,
        target=new_lib,
        new_game_dir=new_lib.games_dir / "MyGame",
        new_prefix_dir=new_lib.prefixes_dir / "uid1",
    )
    should_cancel = False

    def _on_step(step: str) -> None:
        nonlocal should_cancel
        if step == "prefix":
            should_cancel = True

    with pytest.raises(relocate.RelocateCancelledError) as exc_info:
        relocate.relocate_game(
            plan,
            progress=_on_step,
            snapshot_fn=lambda *_a, **_k: None,
            cancel_cb=lambda: should_cancel,
        )

    assert exc_info.value.rolled_back
    assert game_dir.is_dir() and exe.is_file()
    assert not plan.new_game_dir.exists()
    assert not relocate.interrupted_moves()


def test_app_update_download_cancel_deletes_partial_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "DeckInstall.AppImage"
    target.write_bytes(b"ORIGINAL")
    monkeypatch.setattr(app_updater, "get_running_appimage", lambda: target)

    class _FakeResp:
        headers = {"Content-Length": "100"}

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def raise_for_status(self) -> None:
            return None

        def iter_content(self, chunk_size: int = 65536):
            yield b"12345"
            yield b"67890"

    monkeypatch.setattr(app_updater, "_request_github_with_validated_redirects", lambda *_a, **_k: _FakeResp())
    monkeypatch.setattr(app_updater, "_verify_release_signature", lambda *_: "")
    info = app_updater.AppUpdateInfo(
        current_version="1.0.0",
        latest_version="1.1.0",
        has_update=True,
        download_url="https://github.com/murilogiatti/home2play/releases/download/v1.1.0/DeckInstall-x86_64.AppImage",
        asset_name="DeckInstall-x86_64.AppImage",
        expected_sha256="0" * 64,
        release_notes="",
        html_url="https://github.com/murilogiatti/home2play/releases/latest",
        is_appimage=True,
        appimage_path=target,
        can_self_update=True,
        cannot_update_reason="",
        # From 0.48.0 a release must carry a signed manifest; the cancel happens before it is checked.
        release_manifest=(b"{}", b"sig"),
    )
    cancel_flag = False

    def _prog(_pct: int) -> None:
        nonlocal cancel_flag
        cancel_flag = True

    with pytest.raises(app_updater.AppUpdateCancelledError):
        app_updater.download_and_replace_appimage(info, progress_cb=_prog, cancel_cb=lambda: cancel_flag)

    assert target.read_bytes() == b"ORIGINAL"
    assert not list(tmp_path.glob(".deckinstall-update-*"))


def test_force_close_write_worker_asks_names_op_cancels_and_waits() -> None:
    class _FakeWriteWorker(QThread):
        read_only = False
        op_name = "Gravando jogo teste"

        def __init__(self) -> None:
            super().__init__()
            self.cancelled_evt = threading.Event()
            self.cancel_count = 0

        def cancel(self) -> None:
            self.cancel_count += 1
            self.requestInterruption()
            self.cancelled_evt.set()

        def run(self) -> None:
            self.cancelled_evt.wait(5.0)

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            win.show()
            worker = _FakeWriteWorker()
            win._track_worker(worker)
            worker.start()

            win.close()
            assert win._closing_pending
            assert not win._closed
            assert worker.cancel_count == 0

            with mock.patch.object(ui, "ask_yes_no", return_value=False) as asked:
                win._on_close_force_timeout()
                asked.assert_called_once()
                assert "Gravando jogo teste" in asked.call_args.args[1]
                assert worker.cancel_count == 0
                assert win._closing_pending

            with mock.patch.object(ui, "ask_yes_no", return_value=True) as asked:
                win._on_close_force_timeout()
                asked.assert_called_once()
                assert worker.cancel_count == 1
                assert win.status_label.text() == tr("status.cancelling")

            assert ui._wait_for_workers(app, win, 5.0)
            app.processEvents()
            assert win._closed
            assert not win._force_closing
        finally:
            win._force_closing = True
            win.close()


def test_force_close_after_10s_prompts_again_and_keeps_waiting_by_default() -> None:
    class _StubbornWriteWorker(QThread):
        read_only = False
        op_name = "Operação lenta"

        def __init__(self) -> None:
            super().__init__()
            self.release = threading.Event()

        def cancel(self) -> None:
            self.requestInterruption()

        def run(self) -> None:
            self.release.wait(5.0)

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            win.show()
            worker = _StubbornWriteWorker()
            win._track_worker(worker)
            worker.start()
            win.close()
            with mock.patch.object(ui, "ask_yes_no", return_value=True):
                win._on_close_force_timeout()
            assert win._force_cancelling
            # 10s elapsed while worker is still running: ask again, default No = keep waiting
            with mock.patch.object(ui, "ask_yes_no", return_value=False) as asked:
                win._on_close_force_timeout()
                asked.assert_called_once()
                assert "Operação lenta" in asked.call_args.args[1]
            assert win._closing_pending and not win._closed and not win._force_closing
            # Only when user explicitly chooses Yes does it force close
            with mock.patch.object(ui, "ask_yes_no", return_value=True):
                win._on_close_force_timeout()
            assert win._closed and win._force_closing
            worker.release.set()
            worker.wait(2000)
        finally:
            win._force_closing = True
            win.close()


def test_force_close_read_only_worker_abandons_without_asking() -> None:
    class _FakeReadWorker(QThread):
        read_only = True

        def __init__(self) -> None:
            super().__init__()
            self.release = threading.Event()

        def run(self) -> None:
            self.release.wait(5.0)

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            win.show()
            worker = _FakeReadWorker()
            win._track_worker(worker)
            worker.start()
            win.close()
            with mock.patch.object(ui, "ask_yes_no") as asked:
                win._on_close_force_timeout()
                asked.assert_not_called()
            assert win._closed
            worker.release.set()
            worker.wait(2000)
        finally:
            win._force_closing = True
            win.close()


def test_busy_scope_locks_only_active_tab() -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            win._begin_busy("maint")
            assert not win.btn_maint_scan.isEnabled()
            assert not win.btn_maint_delete_selected.isEnabled()
            assert win.btn_install.isEnabled()
            assert win.btn_save_refresh.isEnabled()
            assert win.shortcuts_list.isEnabled()
            win._end_busy("maint")

            win._begin_busy("install")
            assert not win.btn_install.isEnabled()
            assert not win.btn_extract.isEnabled()
            assert win.btn_maint_scan.isEnabled()
            assert win.shortcuts_list.isEnabled()
            win._end_busy("install")

            win._begin_busy()
            assert not win.btn_install.isEnabled()
            assert not win.btn_maint_scan.isEnabled()
            assert not win.shortcuts_list.isEnabled()
            win._end_busy()
            assert win.btn_install.isEnabled()
        finally:
            win._force_closing = True
            win.close()


def test_quick_wins_ui_theme_dialogs_locales_and_3000_games() -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            # 1. Loading placeholder before initial library scan completes
            assert win.library_loading_state.isVisibleTo(win) or not win._library_loaded
            assert win.games_list.rowCount() == 1
            assert win.games_list.item(0, 0).text() == tr("library.loading")

            # 2. _on_background_failed calls notify(); _on_extract_failed resets status_label
            win.status_label.setText("Extracting...")
            with mock.patch.object(win, "notify") as notify_mock, mock.patch.object(ui.PlainMessageBox, "critical"):
                win._on_background_failed("boom")
                notify_mock.assert_called_once()
                assert notify_mock.call_args.args[1] == "error"
                win._on_extract_failed("extract boom")
                assert win.status_label.text() == tr("status.ready")

            # 3. 3,000 games in _apply_shortcuts_data
            from home2play.steam_vdf import ShortcutEntry

            entries = [
                ShortcutEntry(str(i), 2000000000 + i, f"Game {i}", f"/g/{i}/game.exe", f"/g/{i}", "", "")
                for i in range(3000)
            ]
            win._apply_shortcuts_data(None, entries, [], [], "", runner_labels={})
            assert win._library_loaded
            assert not win.library_loading_state.isVisible()
            assert win.shortcuts_list.rowCount() == 3000

            # 4. theme.py focus & sizes
            theme.apply_theme(app, "dark")
            qss = app.styleSheet()
            for selector in ("QTreeWidget:focus", "QRadioButton:focus", "QToolButton:focus", "QPlainTextEdit:focus"):
                assert selector in qss
            assert "width: 20px; height: 20px;" in qss
            assert "min-height: 36px;" in qss

            # 5. UninstallDialog and RemoveAllDialog fit 1280x800 and use QScrollArea
            fake_game = StandaloneGame(
                name="G",
                game_dir=Path(tmp),
                exe_path=Path(tmp) / "g.exe",
                prefix_dir=Path(tmp) / "p",
                proton_name="",
                steam_appid=None,
                winedlloverrides="",
                launch_options="",
                launch_script=Path(tmp) / "launch.sh",
                desktop_file=Path(tmp) / "G.desktop",
            )
            plan = UninstallPlan(
                game=fake_game,
                items=[
                    UninstallItem(id=f"id_{i}", paths=[Path(tmp) / f"f_{i}"], size_bytes=1024, checked=True)
                    for i in range(12)
                ],
            )
            udlg = UninstallDialog(plan)
            assert udlg.findChild(QScrollArea) is not None
            assert udlg.width() <= 1280 and udlg.height() <= 800
            udlg.deleteLater()

            rdlg = RemoveAllDialog([], games=1, kept=["a.txt"])
            assert rdlg.findChild(QScrollArea) is not None
            assert rdlg.width() <= 1280 and rdlg.height() <= 800
            rdlg.deleteLater()

            # 6. pt_BR.json has no "..." in values
            pt_path = Path(ui.__file__).resolve().parent / "locales" / "pt_BR.json"
            pt_data = json.loads(pt_path.read_text(encoding="utf-8"))
            assert not [k for k, v in pt_data.items() if "..." in str(v)]
            assert os.fspath(pt_path).endswith("pt_BR.json")
        finally:
            assert ui._wait_for_workers(app, win, 10.0)
            win._force_closing = True
            win.close()


def test_library_view_switch_and_shortcuts_focus() -> None:
    from home2play import ui_library_grid

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            win.show()
            sa = StandaloneGame(
                name="Hades",
                game_dir=Path(tmp) / "Hades",
                exe_path=Path(tmp) / "Hades" / "hades.exe",
                prefix_dir=Path(tmp) / "pfx",
                proton_name="",
                steam_appid=None,
                winedlloverrides="",
                launch_options="",
                launch_script=Path(tmp) / "Hades" / "launch.sh",
                desktop_file=Path(tmp) / "Hades.desktop",
            )
            win._apply_shortcuts_data(None, [], [sa], [], "", runner_labels={})
            app.processEvents()
            ui_library_grid.set_view(win, "grid")
            app.processEvents()
            assert win.library_grid.isVisible()
            assert win.library_grid.hasFocus()
            ui_library_grid.set_view(win, "list")
            app.processEvents()
            assert win.shortcuts_list.isVisible()
            assert win.shortcuts_list.hasFocus()
        finally:
            win._force_closing = True
            win.close()


def test_maint_uninstall_dialog_select_rows_and_cancel() -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialog, QTableWidget

    from home2play import ui_maintenance
    from home2play.runtime_uninstall import PROTON, RuntimeItem

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            items = [
                RuntimeItem(PROTON, "GE-Proton-1", Path(tmp) / "p1", 1024, (), ()),
                RuntimeItem(PROTON, "GE-Proton-2", Path(tmp) / "p2", 2048, (), ()),
            ]
            seen_behavior: list[object] = []

            def _inspect_and_close() -> None:
                for w in QApplication.topLevelWidgets():
                    if isinstance(w, QDialog) and w.isVisible() and w.windowTitle() == tr("runtime.uninstall_title"):
                        tbl = w.findChild(QTableWidget)
                        assert tbl is not None
                        seen_behavior.append(tbl.selectionBehavior())
                        w.reject()
                        return
                QTimer.singleShot(20, _inspect_and_close)

            with mock.patch("home2play.runtime_uninstall.list_runtimes", return_value=items):
                QTimer.singleShot(20, _inspect_and_close)
                ui_maintenance.open_uninstall_runtimes_dialog(win)
                assert ui._wait_for_workers(app, win, 5.0)
                for _ in range(50):
                    app.processEvents()
                    if seen_behavior:
                        break
            assert seen_behavior == [QTableWidget.SelectionBehavior.SelectRows]
        finally:
            win._force_closing = True
            win.close()


def test_point_of_no_return_fsutil_and_relocate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. fsutil.move_dir_safely: cancelling during sync_filesystem (after os.replace) still completes
    src = tmp_path / "src"
    src.mkdir()
    (src / "file.bin").write_bytes(b"DATA")
    dst = tmp_path / "dst"
    monkeypatch.setattr(fsutil.os, "rename", mock.Mock(side_effect=OSError(errno.EXDEV, "EXDEV")))
    cancel_flag = False

    def _sync_sets_cancel(_p: Path) -> None:
        nonlocal cancel_flag
        cancel_flag = True

    monkeypatch.setattr(fsutil, "sync_filesystem", _sync_sets_cancel)
    fsutil.move_dir_safely(src, dst, cancel_cb=lambda: cancel_flag)
    assert dst.is_dir() and (dst / "file.bin").read_bytes() == b"DATA"
    assert not src.exists()

    # 2. relocate_game: cancelling after step("integration") (point of no return) still completes
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    old_lib = Library("old", tmp_path / "OldLib", "OldLib", True, True)
    new_lib = Library("new", tmp_path / "NewLib", "NewLib", False, True)
    for root in (old_lib.root, new_lib.root):
        (root / "Games").mkdir(parents=True, exist_ok=True)
        (root / "Prefixes").mkdir(parents=True, exist_ok=True)
    gdir = old_lib.games_dir / "G"
    gdir.mkdir()
    exe = gdir / "g.exe"
    exe.write_bytes(b"MZ")
    launch = gdir / "launch.sh"
    launch.write_text("#!/bin/sh\n", encoding="utf-8")
    pfx = old_lib.prefixes_dir / "u1"
    pfx.mkdir()
    game = StandaloneGame(
        name="G",
        game_dir=gdir,
        exe_path=exe,
        prefix_dir=pfx,
        proton_name="",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=launch,
        desktop_file=gdir / "G.desktop",
        uid="u1",
        schema=2,
    )
    plan = relocate.RelocatePlan(game=game, target=new_lib, new_game_dir=new_lib.games_dir / "G")
    rel_cancel = False

    def _step(s: str) -> None:
        nonlocal rel_cancel
        if s == "integration":
            rel_cancel = True

    moved = relocate.relocate_game(
        plan, progress=_step, snapshot_fn=lambda *_a, **_k: None, cancel_cb=lambda: rel_cancel,
    )
    assert moved.game_dir == plan.new_game_dir
    assert plan.new_game_dir.is_dir()


def test_single_exe_only_move_file_safely_cancel_and_special_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. move_file_safely cancels cleanly on EXDEV without deleting source
    src_exe = tmp_path / "solo.exe"
    src_exe.write_bytes(b"MZ" + b"X" * 4096)
    dst_exe = tmp_path / "dst" / "solo.exe"
    dst_exe.parent.mkdir()
    monkeypatch.setattr(fsutil.os, "rename", mock.Mock(side_effect=OSError(errno.EXDEV, "EXDEV")))
    seen: list[tuple[int, int]] = []
    cancel_now = False

    def _prog(done: int, tot: int) -> None:
        nonlocal cancel_now
        seen.append((done, tot))
        if done > 0:
            cancel_now = True

    with pytest.raises(fsutil.CopyCancelledError):
        fsutil.move_file_safely(src_exe, dst_exe, progress_cb=_prog, cancel_cb=lambda: cancel_now)
    assert seen
    assert src_exe.is_file()
    assert not dst_exe.exists()
    assert not list(dst_exe.parent.glob("*.tmp"))

    # 2. move_dir_safely skips FIFOs (special files) without blocking
    fifo_src = tmp_path / "fifo_src"
    fifo_src.mkdir()
    (fifo_src / "ok.txt").write_text("hi", encoding="utf-8")
    os.mkfifo(fifo_src / "pipe")
    fifo_dst = tmp_path / "fifo_dst"
    fsutil.move_dir_safely(fifo_src, fifo_dst, cancel_cb=lambda: False)
    assert (fifo_dst / "ok.txt").read_text(encoding="utf-8") == "hi"
    assert not (fifo_dst / "pipe").exists()


def test_proton_update_locks_library_and_ext_import_err_balances_busy() -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            # 1. Proton update locks library write actions
            release = threading.Event()

            class _FakeUpdateWorker(QThread):
                status = mock.Mock()
                finished_ok = mock.Mock()
                failed = mock.Mock()

                def __init__(self, *_a: object) -> None:
                    super().__init__()
                    self.updated_proton = ""
                    self.updated_optiscaler = ""

                def start(self, *_a: object) -> None:
                    return None

            with mock.patch.object(ui_flow_settings, "RuntimeUpdateWorker", _FakeUpdateWorker):
                win._update_runtimes(("proton",))
            assert not win.shortcuts_list.isEnabled()
            assert not win.btn_configure_game.isEnabled()
            assert not win.act_move_game.isEnabled()
            win._end_busy("library")
            assert win.shortcuts_list.isEnabled()
            release.set()

            # 2. _external_import_saves failure restores busy scope cleanly
            from home2play.launcher_scan import ExternalLauncherGame

            ext_pfx = Path(tmp) / "ext_pfx"
            ext_pfx.mkdir()
            ext = ExternalLauncherGame("lutris", "Game", Path(tmp) / "g.exe", Path(tmp), ext_pfx, "wine")
            sa_target = StandaloneGame(
                name="Target",
                game_dir=Path(tmp) / "Target",
                exe_path=Path(tmp) / "Target" / "t.exe",
                prefix_dir=Path(tmp) / "t_pfx",
                proton_name="",
                steam_appid=None,
                winedlloverrides="",
                launch_options="",
                launch_script=Path(tmp) / "Target" / "launch.sh",
                desktop_file=Path(tmp) / "Target.desktop",
            )
            win._standalone_games = [sa_target]
            label = f"{tr('library.tag_standalone')} {sa_target.name}"
            with (
                mock.patch.object(win, "_selected_library_item", return_value=("external", ext)),
                mock.patch.object(ui_flow_library.QInputDialog, "getItem", return_value=(label, True)),
                mock.patch.object(ui_flow_library, "ExtImportSavesWorker") as worker_cls,
                mock.patch.object(ui_flow_library.PlainMessageBox, "critical"),
            ):
                fake_w = mock.Mock()
                fake_w.isRunning.return_value = False
                worker_cls.return_value = fake_w
                win._external_import_saves()
                assert win._busy_count == 1
                fail_cb = fake_w.failed.connect.call_args.args[0]
                fail_cb("boom")
            assert win._busy_count == 0
            assert win._busy_scopes == {}
        finally:
            win._force_closing = True
            win.close()


def test_runtime_uninstall_cancel_keeps_dialog_open_with_remaining_selected() -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QDialog, QMessageBox, QPushButton, QTableWidget

    from home2play import ui_maintenance
    from home2play.runtime_uninstall import PROTON, RuntimeItem

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            items = [
                RuntimeItem(PROTON, "GE-Proton-1", Path(tmp) / "p1", 1024, (), ()),
                RuntimeItem(PROTON, "GE-Proton-2", Path(tmp) / "p2", 2048, (), ()),
            ]
            seen_msgs: list[str] = []
            dlg_ref: list[QDialog] = []
            removed_calls: list[str] = []
            checked_states: list[Qt.CheckState] = []
            first_done = threading.Event()

            def _uninstall_one(batch: list[RuntimeItem]) -> tuple[list[str], list[str]]:
                name = batch[0].name
                removed_calls.append(name)
                if len(removed_calls) == 1:
                    first_done.set()
                    threading.Event().wait(0.08)
                return [name], []

            def _drive() -> None:
                for w in QApplication.topLevelWidgets():
                    if isinstance(w, QDialog) and w.isVisible() and w.windowTitle() == tr("runtime.uninstall_title"):
                        dlg_ref.append(w)
                        tbl = w.findChild(QTableWidget)
                        assert tbl is not None
                        for r in range(tbl.rowCount()):
                            tbl.item(r, 0).setCheckState(Qt.CheckState.Checked)
                        for btn in w.findChildren(QPushButton):
                            if btn.text() == tr("runtime.uninstall_btn_selected"):
                                btn.click()
                                return
                QTimer.singleShot(20, _drive)

            with (
                mock.patch("home2play.runtime_uninstall.list_runtimes", return_value=items),
                mock.patch("home2play.runtime_uninstall.uninstall", side_effect=_uninstall_one),
                mock.patch.object(ui_maintenance, "ask_yes_no", return_value=True),
                mock.patch.object(ui_maintenance, "offer_maintenance_review", return_value=False),
                mock.patch.object(
                    PlainMessageBox,
                    "information",
                    side_effect=lambda _p, _t, text: (seen_msgs.append(text), QMessageBox.StandardButton.Ok)[1],
                ),
            ):
                def _cancel_prog() -> None:
                    if first_done.is_set():
                        for w in QApplication.topLevelWidgets():
                            if w.metaObject().className() == "QProgressDialog":
                                w.canceled.emit()
                                return
                    QTimer.singleShot(10, _cancel_prog)

                def _close_after() -> None:
                    if seen_msgs and dlg_ref and dlg_ref[0].isVisible():
                        try:
                            tbl = dlg_ref[0].findChild(QTableWidget)
                            if tbl is not None and tbl.rowCount() == 1:
                                checked_states.append(tbl.item(0, 0).checkState())
                        finally:
                            dlg_ref[0].reject()
                        return
                    if seen_msgs:
                        return
                    QTimer.singleShot(20, _close_after)

                QTimer.singleShot(20, _drive)
                QTimer.singleShot(20, _cancel_prog)
                QTimer.singleShot(60, _close_after)
                ui_maintenance.open_uninstall_runtimes_dialog(win)
                assert ui._wait_for_workers(app, win, 5.0)
            assert seen_msgs == [tr("runtime.uninstall_cancelled", removed=1, remaining=1)]
            assert checked_states == [Qt.CheckState.Checked]
        finally:
            win._force_closing = True
            win.close()


@pytest.mark.parametrize("already_cancelling", [False, True])
def test_force_close_rechecks_workers_after_confirmation(tmp_path: Path, monkeypatch, already_cancelling: bool) -> None:
    from shiboken6 import delete

    app = _app()
    win = _window(app, str(tmp_path))
    assert ui._wait_for_workers(app, win, 5)
    finished_worker = mock.Mock(spec=QThread)
    finished_worker.read_only = False
    finished_worker.isRunning.return_value = True
    finished_worker.requestInterruption.side_effect = RuntimeError("C++ object already deleted")
    stale_wrapper = QThread()
    win._active_workers.add(finished_worker)
    win._force_cancelling = already_cancelling
    win._closing_pending = True
    close = mock.Mock()
    monkeypatch.setattr(win, "close", close)

    def confirm(*_args):
        win._active_workers.discard(finished_worker)
        delete(stale_wrapper)
        win._active_workers.add(stale_wrapper)
        return True

    monkeypatch.setattr(ui, "ask_yes_no", confirm)
    try:
        win._on_close_force_timeout()
        finished_worker.requestInterruption.assert_not_called()
        assert stale_wrapper not in win._active_workers
        assert not win._force_closing
        close.assert_called_once()
    finally:
        win._active_workers.clear()
        win._closing_pending = False


def test_maintenance_delete_blocks_library_actions_while_scan_does_not(tmp_path: Path, monkeypatch) -> None:
    from home2play import ui_maintenance

    app = _app()
    win = _window(app, str(tmp_path))
    assert ui._wait_for_workers(app, win, 5)
    release = threading.Event()
    def finish_delete(worker):
        release.wait(5)
        worker.done.emit(0, 0, [], [], "")

    monkeypatch.setattr(ui_maintenance.MaintDeleteWorker, "run", finish_delete)
    game = StandaloneGame(
        "Game", tmp_path, tmp_path / "game.exe", tmp_path / "pfx", "", None, "", "",
        tmp_path / "launch.sh", tmp_path / "game.desktop",
    )
    monkeypatch.setattr(win, "_selected_library_item", lambda: ("standalone", game))
    win._update_library_action_states()
    controls = [win.btn_play_game, win.btn_configure_game, win.act_move_game, win.act_remove_game]
    try:
        assert all(control.isEnabled() for control in controls)
        win._begin_busy("maint")
        assert all(control.isEnabled() for control in controls)
        win._end_busy("maint")
        ui_maintenance._run_maint_delete(win, [])
        win._update_library_action_states()
        assert not any(control.isEnabled() for control in controls)
        release.set()
        assert ui._wait_for_workers(app, win, 5)
        assert all(control.isEnabled() for control in controls)
    finally:
        release.set()
        assert ui._wait_for_workers(app, win, 5)
        win.close()


def test_close_waits_for_save_snapshot_and_keeps_game_alive(tmp_path: Path) -> None:
    import zipfile

    from home2play import play_monitor, save_sync
    from home2play.ui_workers import SteamOpWorker

    app = _app()
    win = _window(app, str(tmp_path))
    assert ui._wait_for_workers(app, win, 10.0)
    win.show()
    prefix = tmp_path / "prefix"
    save = prefix / "drive_c/users/steamuser/Documents/Test/slot.sav"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"test progress")
    started, finish = threading.Event(), threading.Event()

    def snapshot():
        started.set()
        assert finish.wait(10)
        return save_sync.auto_snapshot(prefix, "Test", "manual", dest_root=tmp_path / "snapshots", manual=True)

    worker = SteamOpWorker(snapshot, op_name="Snapshot")
    win._track_worker(worker)
    with mock.patch.object(play_monitor, "_in_own_scope", lambda cmd, env: cmd):
        win._play.launch("test", "Test", ["sleep", "30"])
    proc = win._play._runs["test"].proc
    assert proc is not None
    try:
        assert proc.waitForStarted()
        worker.start()
        assert started.wait(5)
        win.close()
        assert win._closing_pending and not win._closed and not worker.is_cancelled()
        finish.set()
        assert ui._wait_for_workers(app, win, 10)
        app.processEvents()
        assert win._closed and proc.processId() > 0
        os.kill(proc.processId(), 0)
        archive, = (tmp_path / "snapshots").rglob("*.zip")
        with zipfile.ZipFile(archive) as zf:
            member, = [name for name in zf.namelist() if name.endswith("slot.sav")]
            assert zf.read(member) == save.read_bytes()
    finally:
        finish.set()
        proc.terminate()
        proc.waitForFinished(3000)
        if proc in play_monitor._RELEASED:
            play_monitor._RELEASED.remove(proc)
        ui._wait_for_workers(app, win, 10)
        win.close()
