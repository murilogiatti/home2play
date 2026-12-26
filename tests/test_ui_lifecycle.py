"""Lifecycle, theme, and i18n unit tests for DeckInstall UI components."""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock, patch

import pytest
import vdf
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QPushButton, QTableWidgetItem, QWidget

from home2play import (
    i18n,
    standalone,
    standalone_launch,
    steam_compat,
    steam_vdf,
    theme,
    ui,
    ui_flow_install,
    vdf_queue,
)
from home2play.launcher_scan import ExternalLauncherGame
from home2play.steam_paths import SteamPaths
from home2play.steam_vdf import ShortcutEntry
from home2play.ui_cards import PlainMessageBox, _BusyGuardedDialog, _dialog_guard
from home2play.ui_dialogs import configure_game_dialog, save_sync_dialog
from home2play.vdf_queue import QueuedVdfEdit

PE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40


class ThemeAndI18nTests(unittest.TestCase):
    def test_theme_qss_contains_danger_hover_in_dark_and_light(self) -> None:
        self.assertIn("QPushButton#dangerBtn:hover", theme.DARK_QSS)
        self.assertIn("QPushButton#dangerBtn:hover", theme.LIGHT_QSS)

    def test_i18n_language_env_priority(self) -> None:
        orig_lang = i18n.get_language()
        try:
            i18n.set_language("pt_BR")
            with mock.patch.dict(
                os.environ,
                {"LANGUAGE": "pt_BR:en", "LC_ALL": "en_US.UTF-8", "LANG": "en_US.UTF-8"},
                clear=False,
            ):
                self.assertEqual(i18n.detect_system_language(), "pt_BR")

            with mock.patch.dict(
                os.environ,
                {"LANGUAGE": "", "LC_ALL": "", "LC_MESSAGES": "pt_BR.UTF-8", "LANG": "en_US.UTF-8"},
                clear=False,
            ):
                self.assertEqual(i18n.detect_system_language(), "pt_BR")
        finally:
            i18n.set_language(orig_lang)


class UiLifecycleTests(unittest.TestCase):
    def test_close_keeps_pending_vdf_edits_when_apply_fails(self) -> None:
        from types import SimpleNamespace

        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QApplication

        from home2play import ui, ui_flow_install, ui_workers
        from home2play.vdf_queue import QueuedVdfEdit

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        with (
            mock.patch.object(ui, "resolve_steam_paths", return_value=None),
            mock.patch.object(ui, "find_steam_root", return_value=None),
            mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
            mock.patch.object(ui, "list_standalone_games", return_value=[]),
            mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
        ):
            win = ui.MainWindow(app)
            try:
                # Idle = no worker running AND the deferred Install scan already started (it starts from a
                # queued signal after the Library's first load, so "no worker running" alone is not enough).
                for _ in range(400):
                    app.processEvents()
                    if not win._initial_scan_pending and not any(w.isRunning() for w in win._active_workers):
                        break
                    for w in list(win._active_workers):
                        w.wait(20)
                app.processEvents()
                self.assertFalse(win._initial_scan_pending)
            except BaseException:
                win._vdf_queue.clear()
                raise
        try:
            win._vdf_queue.clear()
            win.paths = SimpleNamespace(shortcuts_vdf=Path("/nonexistent"))  # type: ignore[assignment]
            win._vdf_queue.enqueue(
                QueuedVdfEdit(
                    "set_launch_options:1",
                    "set_launch_options",
                    1,
                    "Game",
                    {"launch_options": "X=1"},
                )
            )
            for failure in (RuntimeError("write failed"), SimpleNamespace(applied=0, errors=["write failed"])):
                with self.subTest(failure=failure):
                    apply_mock = mock.Mock()
                    if isinstance(failure, Exception):
                        apply_mock.side_effect = failure
                    else:
                        apply_mock.return_value = failure
                    with (
                        mock.patch.object(win._vdf_queue, "apply_all", apply_mock),
                        mock.patch.object(win, "_refresh_shortcuts"),
                        mock.patch.object(ui, "QMessageBox") as box_type,
                        mock.patch.object(ui, "PlainMessageBox"),
                        mock.patch.object(ui, "is_gamescope_session", return_value=False),
                        mock.patch.object(ui_workers, "is_steam_running", return_value=False),
                    ):
                        box = box_type.return_value
                        apply_button = object()
                        box.addButton.side_effect = [apply_button, object(), object()]
                        box.clickedButton.return_value = apply_button
                        ev = QCloseEvent()
                        win.closeEvent(ev)
                        self.assertFalse(ev.isAccepted())
                        for _ in range(200):
                            app.processEvents()
                            if not any(w.isRunning() for w in win._active_workers):
                                break
                            for w in list(win._active_workers):
                                w.wait(20)
                        app.processEvents()
                        apply_mock.assert_called_once_with(win.paths)
                        self.assertEqual(win._vdf_queue.pending_count(), 1)
                        self.assertFalse(win._skip_vdf_close_prompt)
                        self.assertFalse(win._vdf_applying)
                        self.assertEqual(win._busy_count, 0)
        finally:
            win._vdf_queue.clear()
            for _ in range(200):
                app.processEvents()
                if not any(w.isRunning() for w in win._active_workers):
                    break
                for w in list(win._active_workers):
                    w.wait(20)
            win._active_workers.clear()
            win.close()

    def test_close_keeps_pending_vdf_edits_when_steam_is_missing(self) -> None:
        from PySide6.QtGui import QCloseEvent

        from home2play import ui

        win = mock.Mock()
        win._closed = False
        win._force_closing = False
        win._vdf_applying = False
        win.paths = None
        win._vdf_queue.pending_count.return_value = 1
        busy = mock.Mock()
        busy.isRunning.return_value = True  # stop closeEvent before QMainWindow.closeEvent
        win._active_workers = {busy}
        win._running_workers.side_effect = lambda: ui.MainWindow._running_workers(win)
        with mock.patch.object(ui, "QMessageBox") as box_type, mock.patch.object(ui, "PlainMessageBox") as plain:
            ev = QCloseEvent()
            ui.MainWindow.closeEvent(win, ev)
            box_type.assert_not_called()  # no Steam: nothing about the queue is shown
            assert not plain.mock_calls
            win._vdf_queue.apply_all.assert_not_called()
            win._vdf_queue.clear.assert_not_called()  # the saved queue waits for Steam

    def test_worker_cancel_uses_threading_event(self) -> None:
        from PySide6.QtWidgets import QApplication

        from home2play.ui_workers import ExtractWorker, WinetricksWorker

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        with tempfile.TemporaryDirectory() as tmp:
            ew = ExtractWorker(Path(tmp) / "a.zip", Path(tmp), "Game")
            self.assertFalse(ew._cancel_event.is_set())
            ew.cancel()
            self.assertTrue(ew._cancel_event.is_set())

            ww = WinetricksWorker(Path(tmp), ["vcrun2022"])
            self.assertFalse(ww._cancel_event.is_set())
            ww.cancel()
            self.assertTrue(ww._cancel_event.is_set())

    def test_dialog_guard_flips_false_on_finish(self) -> None:
        from PySide6.QtWidgets import QApplication, QDialog

        from home2play.ui_cards import _dialog_guard

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        dlg = QDialog()
        alive = _dialog_guard(dlg)
        self.assertTrue(alive())
        dlg.done(0)
        self.assertFalse(alive())

    def test_close_event_cancels_all_active_workers(self) -> None:
        from PySide6.QtGui import QCloseEvent
        from PySide6.QtWidgets import QApplication

        from home2play import ui

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        with (
            mock.patch.object(ui, "resolve_steam_paths", return_value=None),
            mock.patch.object(ui, "find_steam_root", return_value=None),
            mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
            mock.patch.object(ui, "list_standalone_games", return_value=[]),
            mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
        ):
            win = ui.MainWindow(app)
            app.processEvents()
            for w in list(win._active_workers):
                w.wait(2000)
            app.processEvents()

            fake_w1 = mock.Mock()
            fake_w1.read_only = True
            fake_w1.isRunning.return_value = True
            fake_w2 = mock.Mock(spec=["isRunning", "requestInterruption", "read_only"])
            fake_w2.read_only = False
            fake_w2.isRunning.return_value = True
            win._active_workers.add(fake_w1)
            win._active_workers.add(fake_w2)

            ev = QCloseEvent()
            win.closeEvent(ev)
            self.assertFalse(ev.isAccepted())
            fake_w1.cancel.assert_called_once()
            fake_w2.requestInterruption.assert_not_called()

            with mock.patch.object(ui, "ask_yes_no", return_value=True):
                win._on_close_force_timeout()
            fake_w2.requestInterruption.assert_called_once()

            if win._close_force_timer is not None:
                win._close_force_timer.stop()
            win._active_workers.clear()
            win.close()

    def test_run_exe_in_prefix_worker_calls_run_exe_with_correct_args(self) -> None:
        from PySide6.QtWidgets import QApplication

        from home2play import ui_workers

        app = QApplication.instance() or QApplication([])
        self.assertIsNotNone(app)
        with tempfile.TemporaryDirectory() as tmp:
            prefix = Path(tmp) / "pfx"
            exe = Path(tmp) / "setup.exe"
            proton = Path(tmp) / "GE-Proton"
            worker = ui_workers.RunExeInPrefixWorker(prefix, exe, proton_dir=proton)

            with mock.patch.object(ui_workers, "run_exe_in_prefix") as mock_run:
                worker.run()

            mock_run.assert_called_once_with(
                exe, prefix, proton_path=proton, cancel_flag=worker.isInterruptionRequested,
            )


def test_busy_dialog_ignores_escape_and_window_close() -> None:
    app = QApplication.instance() or QApplication([])
    parent = QWidget()
    busy = True
    dialog = _BusyGuardedDialog(parent, lambda: busy)
    alive = _dialog_guard(dialog)
    dialog.show()
    try:
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        assert alive() and dialog.isVisible()
        assert not dialog.close()
        assert alive() and dialog.isVisible()

        busy = False
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        assert not alive()
        assert not dialog.isVisible()
    finally:
        busy = False
        dialog.close()
        parent.close()
        app.processEvents()


def test_library_search_stays_applied_after_sorting() -> None:
    app = QApplication.instance() or QApplication([])
    with patch.object(ui.MainWindow, "_refresh_games"), patch.object(ui.MainWindow, "_redetect_steam"):
        window = ui.MainWindow(app)
    try:
        table = window.shortcuts_list
        table.setSortingEnabled(False)
        table.setRowCount(2)
        table.setItem(0, 0, QTableWidgetItem("Alpha"))
        table.setItem(1, 0, QTableWidgetItem("Beta"))
        table.setSortingEnabled(True)
        table.sortItems(0, Qt.SortOrder.AscendingOrder)
        window.library_search_input.setText("Alpha")
        app.processEvents()
        assert not table.isRowHidden(0) and table.isRowHidden(1)

        table.sortItems(0, Qt.SortOrder.DescendingOrder)
        app.processEvents()
        assert table.item(1, 0).text() == "Alpha"
        assert table.isRowHidden(0) and not table.isRowHidden(1)
    finally:
        window.close()


def test_runtime_update_unlocks_and_refreshes_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    win = Mock(_steam_busy=False, _closing_pending=False)
    updater = Mock()
    worker_cls = Mock(return_value=updater)
    from home2play import ui_flow_settings

    monkeypatch.setattr(ui_flow_settings, "RuntimeUpdateWorker", worker_cls)
    monkeypatch.setattr(ui_flow_settings, "_dialog_parent", lambda parent: parent)
    monkeypatch.setattr(ui_flow_settings, "QMessageBox", Mock())
    monkeypatch.setattr(ui_flow_settings, "PlainMessageBox", Mock())

    ui.MainWindow._update_runtimes(win, ("mangohud",))  # one Runtimes card updates only its component
    assert worker_cls.call_args.args[1] == ("mangohud",)
    win._begin_busy.assert_called_once()
    win._end_busy.assert_not_called()
    updater.finished_ok.connect.call_args.args[0]("Updated", "")
    win._end_busy.assert_called_once()
    win._refresh_maintenance_health.assert_called_once()
    win._refresh_shortcuts.assert_called_once()


def test_update_all_skips_what_steamos_does_not_use(monkeypatch: pytest.MonkeyPatch) -> None:
    from home2play import ui_flow_settings
    from home2play.modes import ModeEnv

    monkeypatch.setattr(ui_flow_settings, "get_umu_run_path", lambda: Path("/nonexistent/umu-run"))
    monkeypatch.setattr(ui_flow_settings, "list_default_proton_dirs", lambda: [Path("/x/UMU-Proton-11.0-1")])
    monkeypatch.setattr(ui_flow_settings, "official_mangohud_installed", lambda: True)
    monkeypatch.setattr(ui_flow_settings, "optiscaler_downloaded", lambda: True)
    win = Mock(mode_env=ModeEnv(steamos=True, steam=True))
    assert ui.MainWindow._runtime_components_for_update_all(win) == ("optiscaler",)
    win = Mock(mode_env=ModeEnv(steamos=False, steam=True))
    assert ui.MainWindow._runtime_components_for_update_all(win) == ("umu_proton", "mangohud", "optiscaler")
    win = Mock(mode_env=ModeEnv(steamos=False, steam=False))
    assert ui.MainWindow._runtime_components_for_update_all(win)[:2] == ("umu", "umu_proton")


def _drain(win: ui.MainWindow, app: QApplication) -> None:
    for _ in range(5):
        for _ in range(200):
            app.processEvents()
            if not any(w.isRunning() for w in win._active_workers):
                break
            for w in list(win._active_workers):
                w.wait(20)
        app.processEvents()


def _make_window(tmp_path: Path, app: QApplication) -> ui.MainWindow:
    with (
        mock.patch.object(
            ui, "QSettings", return_value=QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
        ),
        mock.patch.object(save_sync_dialog, "list_save_archives", return_value=[]),
        mock.patch.object(ui, "resolve_steam_paths", return_value=None),
        mock.patch.object(ui, "find_steam_root", return_value=None),
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
        mock.patch.object(ui.MainWindow, "_refresh_games"),
    ):
        win = ui.MainWindow(app)
    _drain(win, app)
    return win


def _steam_paths(tmp_path: Path) -> SteamPaths:
    root = tmp_path / "steam"
    user = root / "userdata" / "1"
    (user / "config").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "steamapps" / "compatdata").mkdir(parents=True)
    paths = SteamPaths(
        steam_root=root,
        user_id="1",
        userdata_dir=user,
        shortcuts_vdf=user / "config" / "shortcuts.vdf",
        grid_dir=user / "config" / "grid",
        config_vdf=root / "config" / "config.vdf",
        compatdata_dir=root / "steamapps" / "compatdata",
    )
    paths.shortcuts_vdf.write_bytes(vdf.binary_dumps({"shortcuts": {}}))
    return paths


def test_delete_external_no_crash_and_managed_steam_passes_entry(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        ext = ExternalLauncherGame(
            source="heroic",
            name="Heroic Game",
            exe_path=tmp_path / "h.exe",
            game_dir=tmp_path,
            prefix_dir=None,
            runner="wine",
        )
        win._apply_shortcuts_data(None, [], [], [ext], "", runner_labels={})
        win.shortcuts_list.setCurrentCell(0, 0)
        win._remove_selected_shortcut()  # must return cleanly without AssertionError

        sa_dir = tmp_path / "src_managed"
        sa_dir.mkdir(parents=True)
        exe = sa_dir / "game.exe"
        exe.write_bytes(PE)
        with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
            sa = standalone.install_standalone_game("ManagedGame", exe, sa_dir)
        sc = ShortcutEntry("0", 3000001234, "ManagedGame", f'"{sa.exe_path}"', f'"{sa.game_dir}"', "", "")
        win.paths = _steam_paths(tmp_path)
        win._apply_shortcuts_data(win.paths, [sc], [sa], [], "", runner_labels={})
        win.shortcuts_list.setCurrentCell(0, 0)
        with mock.patch.object(win, "_uninstall_standalone_async") as uninst:
            win._remove_selected_shortcut()
        uninst.assert_called_once_with(sa, steam_entry=sc)
    finally:
        win._vdf_queue.clear()
        _drain(win, app)
        win.close()


def test_native_elf_is_refused(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        elf = tmp_path / "game_linux"
        elf.write_bytes(b"\x7fELF" + b"\x00" * 60)
        elf.chmod(0o755)

        win.add_name.setText("Native Game")
        win.add_exe_combo.setEditText(str(elf))
        with mock.patch.object(PlainMessageBox, "warning") as warn:
            assert win._validate_add_inputs() is None
        warn.assert_called_once()
    finally:
        _drain(win, app)
        win.close()


def test_configure_dialog_managed_steam_and_reset_default_proton(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        sa_dir = tmp_path / "src_cfg"
        sa_dir.mkdir(parents=True)
        exe1 = sa_dir / "game.exe"
        exe2 = sa_dir / "alt.exe"
        exe1.write_bytes(PE)
        exe2.write_bytes(PE)
        with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
            sa = standalone.install_standalone_game("ManagedSteam", exe1, sa_dir)
        paths = _steam_paths(tmp_path)
        appid = steam_vdf.add_or_update_shortcut(paths, "ManagedSteam", sa.exe_path, sa.game_dir, enable_proton=True)
        steam_compat.set_shortcut_proton(paths.config_vdf, appid, "proton_experimental")
        sc = steam_vdf.load_shortcuts(paths.shortcuts_vdf)[0]

        win.paths = paths
        win._apply_shortcuts_data(paths, [sc], [sa], [], "", runner_labels={})
        win.shortcuts_list.setCurrentCell(0, 0)

        seen: dict[str, object] = {}

        def _inspect() -> None:
            modal = QApplication.activeModalWidget()
            if modal is None:
                QTimer.singleShot(10, _inspect)
                return
            combos = [c.objectName() for c in modal.findChildren(QComboBox) if c.isVisibleTo(modal)]
            buttons = [b.text() for b in modal.findChildren(QPushButton)]
            seen["combos"] = combos
            seen["buttons"] = buttons
            modal.accept()

        with (
            mock.patch.object(configure_game_dialog, "list_installed_protons", return_value=[("proton_experimental", "Proton Experimental")]),
            mock.patch.object(configure_game_dialog, "resolve_game_prefix", return_value=(sa.prefix_dir, None)),
            mock.patch.object(configure_game_dialog, "is_win32_prefix", return_value=False),
            mock.patch.object(
                configure_game_dialog,
                "get_umu_protonfix_status",
                return_value={"found": False, "has_protonfix": False},
            ),
        ):
            QTimer.singleShot(0, _inspect)
            configure_game_dialog.open_configure_game_dialog(win)

        assert {"gameProton", "gameExe"} <= set(seen["combos"])  # the header; every section shows too
        btn_texts = seen["buttons"]
        assert isinstance(btn_texts, list)
        assert not any("microSD" in t or "Compatdata" in t for t in btn_texts)

        # set_shortcut_proton with empty tool removes entry instead of writing "".
        assert steam_compat.get_shortcut_proton(paths.config_vdf, appid) == "proton_experimental"
        steam_compat.set_shortcut_proton(paths.config_vdf, appid, "")
        assert steam_compat.get_shortcut_proton(paths.config_vdf, appid) == ""
    finally:
        win._vdf_queue.clear()
        _drain(win, app)
        win.close()


def test_gaming_mode_queues_edits_and_stops_watch_timer(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        paths = _steam_paths(tmp_path)
        exe = tmp_path / "Game" / "game.exe"
        exe.parent.mkdir(parents=True)
        exe.write_bytes(PE)
        win.paths = paths
        with mock.patch.object(ui, "is_gamescope_session", return_value=True), mock.patch.object(PlainMessageBox, "information"):
            win.add_name.setText("Queued Game")
            win.add_exe_combo.setEditText(str(exe))
            win.enqueue_vdf_edit(
                QueuedVdfEdit(
                    "add_installed_game:x", "add_installed_game", 0, "Queued Game",
                    {"game_dir": str(exe.parent), "uid": "x", "user_id": "0", "steam_root": str(tmp_path)},
                )
            )
            sc = ShortcutEntry("0", 3000007777, "Queued Game", f'"{exe}"', f'"{exe.parent}"', "", "")
            win._remove_steam_shortcut_async(sc)
            assert not win._vdf_watch_timer.isActive()
            with mock.patch.object(ui, "SteamRunningWorker") as srw:
                win._vdf_watch_tick()
            srw.assert_not_called()
        assert win._vdf_queue.pending_count() == 2

        # _auto_apply_vdf_queue must NOT offer Steam restart when Steam was not previously open.
        win._vdf_steam_open = False
        win._vdf_queue.apply_all = lambda _p: SimpleNamespace(applied=2, errors=[])  # type: ignore[method-assign]
        with (
            mock.patch.object(ui, "is_steam_running", return_value=False),
            mock.patch.object(win, "_offer_steam_restart") as offer,
            mock.patch.object(win, "_refresh_shortcuts"),
        ):
            win._auto_apply_vdf_queue()
            _drain(win, app)
        offer.assert_not_called()
    finally:
        win._vdf_queue.clear()
        _drain(win, app)
        win.close()


def test_filter_clears_hidden_selection_and_updates_actions(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        ext = ExternalLauncherGame(
            source="heroic",
            name="OnlyHeroic",
            exe_path=tmp_path / "h.exe",
            game_dir=tmp_path,
            prefix_dir=None,
            runner="wine",
        )
        win._apply_shortcuts_data(None, [], [], [ext], "", runner_labels={})
        win.shortcuts_list.setCurrentCell(0, 0)
        assert win._selected_library_item() is not None
        assert win.btn_configure_game.isEnabled()

        win._on_library_source_filter_changed("steam")
        assert win._selected_library_item() is None
        assert not win.btn_configure_game.isEnabled()
    finally:
        win._vdf_queue.clear()
        _drain(win, app)
        win.close()


def test_library_1200_games_performance_and_no_results_state(tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QTableWidgetItem

    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        win._library_loaded = True
        table = win.shortcuts_list
        table.setSortingEnabled(False)
        table.setRowCount(1200)
        for i in range(1200):
            cell = QTableWidgetItem(f"Game Title {i:04d}")
            cell.setData(Qt.ItemDataRole.UserRole, ("standalone", None))
            cell.setData(Qt.ItemDataRole.UserRole + 1, f"standalone:uid-{i}")
            table.setItem(i, 0, cell)
        table.setSortingEnabled(True)

        t0 = time.perf_counter()
        win.btn_view_grid.click()
        elapsed_grid = time.perf_counter() - t0
        assert win.library_grid.count() == 1200
        assert elapsed_grid < 1.5, f"Grid switch with 1,200 games took {elapsed_grid:.3f}s"

        t1 = time.perf_counter()
        win.library_search_input.setText("Title 0999")
        win._filter_library_list()
        elapsed_filter = time.perf_counter() - t1
        assert win.library_grid.count() == 1
        assert elapsed_filter < 0.5, f"Filter with 1,200 games took {elapsed_filter:.3f}s"

        # Searching for something that matches 0 games shows the no-results state.
        win.library_search_input.setText("nonexistent-xyz-99999")
        win._filter_library_list()
        assert not win.library_no_results_state.isHidden()
        assert win.library_empty_state.isHidden()
        assert win.library_grid.isHidden()

        # Clearing filters restores all 1,200 games.
        win._clear_library_filters()
        assert win.library_no_results_state.isHidden()
        assert win.library_grid.count() == 1200
    finally:
        win._force_closing = True
        win.close()
        app.processEvents()


def test_clamp_dialog_size_respects_deck_1024x640() -> None:
    from PySide6.QtCore import QRect
    from PySide6.QtWidgets import QApplication, QDialog

    from home2play.ui_cards import clamp_dialog_size

    _app = QApplication.instance() or QApplication([])
    dlg = QDialog()
    fake_screen = mock.Mock()
    fake_screen.availableGeometry.return_value = QRect(0, 0, 1024, 640)
    with mock.patch("home2play.ui_cards.QGuiApplication.primaryScreen", return_value=fake_screen):
        clamp_dialog_size(dlg, 1100, 640)
    assert dlg.width() <= 1024
    assert dlg.height() <= 640
    dlg.deleteLater()


def _home_p4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    return h


def test_batch_proton_visible_without_steam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _home_p4(tmp_path, monkeypatch)
    app = QApplication.instance() or QApplication([])
    with (
        mock.patch.object(
            ui, "QSettings", return_value=QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
        ),
        mock.patch.object(save_sync_dialog, "list_save_archives", return_value=[]),
        mock.patch.object(ui, "resolve_steam_paths", return_value=None),
        mock.patch.object(ui, "find_steam_root", return_value=None),
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
        mock.patch.object(ui.MainWindow, "_refresh_games"),
    ):
        win = ui.MainWindow(app)
        try:
            win._update_steam_mode_ui()
            win._apply_shortcuts_data(None, [], [], [], "", None)
            assert win.act_bulk_proton.isVisible()
            assert win.act_bulk_proton.isEnabled()
        finally:
            for w in list(win._active_workers):
                w.wait(100)
            win.close()


def test_ui_vdf_watch_tick_and_close_event_respect_active_workers_and_state() -> None:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QCloseEvent
    from PySide6.QtWidgets import QApplication

    from home2play import ui, ui_flow_install, ui_workers_library

    app = QApplication.instance() or QApplication([])
    assert app is not None
    with (
        mock.patch.object(ui, "resolve_steam_paths", return_value=None),
        mock.patch.object(ui, "find_steam_root", return_value=None),
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
        mock.patch.object(ui, "list_standalone_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
    ):
        win = ui.MainWindow(app)
    try:
        for _ in range(200):
            app.processEvents()
            if not any(w.isRunning() for w in win._active_workers):
                break
            for w in list(win._active_workers):
                w.wait(20)
        app.processEvents()

        steam_root = Path("/tmp/fake-steam")
        win.paths = SimpleNamespace(user_id="42", steam_root=steam_root, shortcuts_vdf=Path("/nonexistent"))  # type: ignore[assignment]
        win.enqueue_vdf_edit(
            vdf_queue.QueuedVdfEdit("e1", "set_proton", 1, "Game", {"proton_name": "GE"}),
            trigger_watch=False,
        )
        saved_edit = win._vdf_queue.list_pending()[0]
        assert saved_edit.payload["user_id"] == "42"
        assert saved_edit.payload["steam_root"] == str(steam_root)

        # Busy worker active when _vdf_watch_tick finishes must NOT auto-apply.
        with (
            mock.patch.object(ui_workers_library, "is_steam_running", return_value=False),
            mock.patch.object(ui, "is_gamescope_session", return_value=False),
            mock.patch.object(win, "_auto_apply_vdf_queue") as auto_apply,
        ):
            win._vdf_watch_tick()
            win._begin_busy()  # busy increases while SteamRunningWorker is in flight
            for _ in range(200):
                app.processEvents()
                if not any(w.isRunning() for w in win._active_workers):
                    break
                for w in list(win._active_workers):
                    w.wait(20)
            app.processEvents()
            auto_apply.assert_not_called()
            win._end_busy()

        # Active worker blocks closeEvent BEFORE VDF prompt opens.
        fake_w = mock.Mock()
        fake_w.isRunning.return_value = True
        win._active_workers.add(fake_w)
        with mock.patch.object(ui, "QMessageBox") as box_cls, mock.patch.object(ui, "PlainMessageBox") as plain:
            ev = QCloseEvent()
            win.closeEvent(ev)
            assert not ev.isAccepted()
            fake_w.cancel.assert_called_once()
            box_cls.assert_not_called()
            assert not plain.mock_calls
        if win._close_force_timer is not None:
            win._close_force_timer.stop()
        win._closing_pending = False
        win._active_workers.discard(fake_w)
    finally:
        win._vdf_queue.clear()
        win._active_workers.clear()
        win.close()


if __name__ == "__main__":
    unittest.main()
