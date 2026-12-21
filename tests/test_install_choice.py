"""Install tab: four intent cards, two steps, drops routed by classify_source, wrong-step warning."""

from __future__ import annotations

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QMimeData, QPointF, QSettings, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from home2play import ui, ui_flow_install
from home2play.i18n import tr
from home2play.ui_cards import STAGE_CHOICE, STAGE_FOLDER, STAGE_INSTALLER


@contextmanager
def _window() -> Iterator[tuple[QApplication, ui.MainWindow, Path]]:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    with tempfile.TemporaryDirectory() as tmp, (
        mock.patch.object(ui, "QSettings", return_value=QSettings(str(Path(tmp) / "p.ini"), QSettings.Format.IniFormat))
    ), (
        mock.patch.object(ui, "resolve_steam_paths", return_value=None)
    ), (
        mock.patch.object(ui, "find_steam_root", return_value=None)
    ), (
        mock.patch.object(ui, "list_standalone_games", return_value=[])
    ), (
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[])
    ), (
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[])
    ):
        win = ui.MainWindow(app)
        try:
            yield app, win, Path(tmp)
        finally:
            ui._wait_for_workers(app, win, 10.0)
            win.close()
            app.processEvents()


def _drop(app: QApplication, win: ui.MainWindow, path: Path, widget: QWidget | None = None) -> None:
    if widget is None:
        win._set_extract_source(str(path))
    else:  # a real drop event, as the window system delivers it
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        event = QDropEvent(
            QPointF(5, 5), Qt.DropAction.CopyAction, mime,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier,
        )
        widget.dropEvent(event)  # Qt drops a synthetic Drop sent outside a real drag; call the handler
    assert ui._wait_for_workers(app, win, 10.0)
    app.processEvents()


def _samples(root: Path) -> tuple[Path, Path, Path, Path]:
    setup = root / "CoolGameSetup" / "setup.exe"
    setup.parent.mkdir()
    setup.write_bytes(b"MZ")
    game_dir = root / "CoolGame"
    game_dir.mkdir()
    game_exe = game_dir / "CoolGame.exe"
    game_exe.write_bytes(b"MZ")
    zip_file = root / "CoolGame-v1.zip"
    zip_file.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    return setup, game_dir, game_exe, zip_file


def test_install_tab_starts_on_four_big_cards() -> None:
    with _window() as (_app, win, _root):
        assert win._install_stage == STAGE_CHOICE
        assert win.install_stack.currentIndex() == 0
        for card in (win.btn_choice_installer, win.btn_choice_folder, win.btn_adopt_games, win.btn_install_from_device):
            assert win.install_choice_page.isAncestorOf(card)
            assert card.minimumHeight() >= 48
            assert card.accessibleName() and card.accessibleDescription()
        assert win.btn_choice_installer.accessibleName() == tr("install.choice_installer_title")
        assert win.btn_choice_folder.accessibleName() == tr("install.choice_folder_title")


def test_cards_open_the_right_step_and_back_returns() -> None:
    with _window() as (_app, win, _root):
        win.btn_choice_installer.click()
        assert win._install_stage == STAGE_INSTALLER and win.install_stack.currentIndex() == 1
        assert win._install_stepper_items[0][0].objectName() == "StepNumOn"
        assert win._install_stepper_items[1][0].objectName() == "StepNum"
        assert not win.install_source_card.isHidden()
        assert win.install_list_box.isHidden()
        assert win.install_actions_box.isHidden()  # the installer has its own Install button
        win.btn_install_back.click()
        assert win._install_stage == STAGE_CHOICE and win.install_stack.currentIndex() == 0

        win.btn_choice_folder.click()
        assert win._install_stage == STAGE_FOLDER and win.install_stack.currentIndex() == 1
        assert win._install_stepper_items[0][0].objectName() == "StepNum"
        assert win._install_stepper_items[1][0].objectName() == "StepNumOn"
        assert not win.add_more_options.isHidden()  # sections are always open: nothing to click
        assert win.install_source_card.isHidden()
        assert not win.install_list_box.isHidden()
        assert not win.install_actions_box.isHidden()
        assert not win.btn_pick_folder.isHidden()
        win.btn_install_back.click()
        assert win._install_stage == STAGE_CHOICE and win.install_stack.currentIndex() == 0


def test_adopt_card_opens_the_adopt_wizard() -> None:
    opened: list[object] = []

    def fake_open(*args: object, **kwargs: object) -> list[object]:
        opened.append(args)
        return []

    with _window() as (_app, win, _root), mock.patch.object(ui_flow_install, "open_adopt_wizard", fake_open), \
            mock.patch.object(win, "_check_steam_running_async", lambda cb: cb(False)):
        win.btn_adopt_games.click()
        assert len(opened) == 1
        assert win._install_stage == STAGE_CHOICE  # the wizard is its own dialog


def test_dropping_on_the_cards_opens_the_step_that_fits() -> None:
    with _window() as (app, win, root):
        setup, game_dir, game_exe, zip_file = _samples(root)

        _drop(app, win, setup, win.install_choice_page)
        assert win._install_stage == STAGE_INSTALLER
        assert win.extract_src.text() == str(setup)

        win._set_install_stage(STAGE_CHOICE)
        _drop(app, win, game_exe, win.install_choice_page)
        assert win._install_stage == STAGE_FOLDER
        assert win.add_exe_combo.currentText() == str(game_exe)

        win._set_install_stage(STAGE_CHOICE)
        _drop(app, win, game_dir, win.install_choice_page)
        assert win._install_stage == STAGE_FOLDER

        win._set_install_stage(STAGE_CHOICE)
        _drop(app, win, zip_file, win.install_choice_page)
        assert win._install_stage == STAGE_INSTALLER
        assert win.extract_src.text() == str(zip_file)

        rar_file = root / "game.rar"
        rar_file.write_bytes(b"Rar!")
        win._set_install_stage(STAGE_CHOICE)
        _drop(app, win, rar_file, win.install_choice_page)
        assert win._install_stage == STAGE_CHOICE  # .rar is not opened here: extract it first
        assert win.message_bar.text() == tr("install.archive_extract_first")


def test_wrong_step_shows_a_warning_with_a_switch_button() -> None:
    with _window() as (app, win, root):
        setup, _game_dir, game_exe, _zip = _samples(root)

        win._set_install_stage(STAGE_INSTALLER)
        _drop(app, win, game_exe)
        assert win._install_stage == STAGE_INSTALLER  # never switches by itself
        assert not win.install_mismatch_box.isHidden()
        assert win.lbl_install_mismatch.text() == tr("install.mismatch_to_folder")
        assert win.extract_src.text() == ""
        win.btn_install_mismatch.click()
        app.processEvents()
        assert ui._wait_for_workers(app, win, 10.0)
        app.processEvents()
        assert win._install_stage == STAGE_FOLDER
        assert win.install_mismatch_box.isHidden()
        assert win.add_exe_combo.currentText() == str(game_exe)

        _drop(app, win, setup)
        assert win._install_stage == STAGE_FOLDER
        assert not win.install_mismatch_box.isHidden()
        assert win.lbl_install_mismatch.text() == tr("install.mismatch_to_installer")
        win.btn_install_mismatch.click()
        assert ui._wait_for_workers(app, win, 10.0)
        app.processEvents()
        assert win._install_stage == STAGE_INSTALLER
        assert win.extract_src.text() == str(setup)


def test_going_back_clears_the_warning() -> None:
    with _window() as (app, win, root):
        _setup, _game_dir, game_exe, _zip = _samples(root)
        win._set_install_stage(STAGE_INSTALLER)
        _drop(app, win, game_exe)
        assert not win.install_mismatch_box.isHidden()
        win.btn_install_back.click()
        assert win.install_mismatch_box.isHidden()


def test_back_and_cards_are_locked_while_an_install_runs() -> None:
    with _window() as (app, win, root):
        setup, _game_dir, game_exe, _zip = _samples(root)
        win._set_install_stage(STAGE_INSTALLER)
        win._begin_busy("install")
        try:
            for button in (win.btn_install_back, win.btn_choice_installer, win.btn_choice_folder, win.btn_adopt_games,
                           win.btn_install_from_device):
                assert not button.isEnabled()
            win._set_install_stage(STAGE_CHOICE)  # nothing, not even in code, may hide Cancel and the log
            win._set_install_stage(STAGE_FOLDER)
            win._open_install_cards()
            assert win._install_stage == STAGE_INSTALLER
            _drop(app, win, game_exe)  # dropped paths are ignored too: no warning, no switch
            assert win.install_mismatch_box.isHidden()
        finally:
            win._end_busy("install")
        assert win.btn_install_back.isEnabled() and win.btn_choice_installer.isEnabled()


def test_no_game_after_the_installer_clears_the_form_and_warns() -> None:
    with _window() as (app, win, root):
        win._set_install_stage(STAGE_FOLDER)
        win.add_exe_combo.addItem("/somewhere/other_game.exe")  # left from an earlier game
        win.steam_search_input.setText("Other Game")
        empty = root / "installed_but_empty"
        empty.mkdir()
        win._last_extracted_dir = empty
        win._send_extracted_to_add_tab()
        assert ui._wait_for_workers(app, win, 10.0)
        app.processEvents()
        assert win._install_stage == STAGE_FOLDER
        assert win.add_exe_combo.count() == 0
        assert win.steam_search_input.text() == ""
        assert win.message_bar.text() == tr("add.no_games_detected")


def test_picked_exe_and_typed_paths_get_the_wrong_step_warning() -> None:
    with _window() as (app, win, root):
        setup, game_dir, game_exe, _zip = _samples(root)

        win._set_install_stage(STAGE_FOLDER)  # "Pick an executable" with an installer
        win._on_manual_exe_picked(str(setup))
        assert ui._wait_for_workers(app, win, 10.0)
        app.processEvents()
        assert not win.install_mismatch_box.isHidden()
        assert win.add_exe_combo.currentText() == ""

        win._set_install_stage(STAGE_INSTALLER)  # a folder typed in the installer field
        win.extract_src.setText(str(game_dir))
        win.extract_src.textEdited.emit(str(game_dir))
        win.extract_src.editingFinished.emit()
        assert ui._wait_for_workers(app, win, 10.0)
        app.processEvents()
        assert win._install_stage == STAGE_INSTALLER
        assert not win.install_mismatch_box.isHidden()
        assert win.lbl_install_mismatch.text() == tr("install.mismatch_to_folder")

        win._set_install_stage(STAGE_INSTALLER)  # a game exe pasted, then Install
        win.extract_src.setText(str(game_exe))
        win._start_extract()
        assert ui._wait_for_workers(app, win, 10.0)
        app.processEvents()
        assert win._extract_worker is None  # it never reached the installer worker
        assert not win.install_mismatch_box.isHidden()


def test_a_slow_analysis_is_dropped_when_the_step_changed() -> None:
    with _window() as (app, win, root):
        setup, _game_dir, _game_exe, _zip = _samples(root)
        win._set_extract_source(str(setup))  # analysis starts on the cards...
        win._set_install_stage(STAGE_CHOICE)  # ...and the person goes back before it ends
        assert ui._wait_for_workers(app, win, 10.0)
        app.processEvents()
        assert win._install_stage == STAGE_CHOICE
        assert win.install_stack.currentIndex() == 0
        assert win.extract_src.text() == ""


def test_install_game_from_the_empty_library_opens_the_cards() -> None:
    with _window() as (app, win, _root):
        win._set_install_stage(STAGE_FOLDER)
        win._show_page(ui.PAGE_LIBRARY)
        button = next(
            b for b in win.library_empty_state.findChildren(QPushButton) if b.text() == tr("library.empty_install")
        )
        button.click()
        app.processEvents()
        assert win.stack.currentIndex() == ui.PAGE_INSTALL
        assert win._install_stage == STAGE_CHOICE and win.install_stack.currentIndex() == 0


def test_add_to_library_resets_the_next_install_and_keeps_the_steam_queue() -> None:
    from types import SimpleNamespace

    from home2play.scanner import DetectedGame
    from tests.test_install_modes import _with_steam
    from tests.test_ui_lifecycle import PE, _drain

    with _window() as (app, win, root):
        _drain(win, app)
        _with_steam(win, root, steamos=True)
        _setup, installed_dir, exe, _zip = _samples(root)
        exe.write_bytes(PE)
        next_setup = root / "SecondGame" / "setup.exe"
        next_setup.parent.mkdir()
        next_setup.write_bytes(b"MZ")
        detected = DetectedGame("First Game", installed_dir, [exe], exe, None)
        added = SimpleNamespace(name=detected.name, game_dir=installed_dir, uid="fixture-game")
        worker = mock.Mock()
        win._open_install_cards()
        win.btn_choice_installer.click()
        _drop(app, win, _setup)
        win._last_extracted_dir = installed_dir
        win.btn_use_extracted.setEnabled(True)
        win.extract_log.setText("previous installer log")
        win.extract_progress.setValue(100)
        with mock.patch.object(ui_flow_install, "scan_game_folder", return_value=detected):
            win.btn_use_extracted.click()
            assert ui._wait_for_workers(app, win, 10.0)
            app.processEvents()
        assert win._install_stage == STAGE_FOLDER
        assert win.add_name.text() == added.name
        win.chk_keep_in_place.setChecked(True)
        previous_search = win._search_req_id
        previous_preview = win._preview_req_id
        pending = mock.Mock(return_value=True)

        with (
            mock.patch.object(ui_flow_install, "StandaloneInstallWorker", return_value=worker),
            mock.patch.object(win, "_track_worker"),
            mock.patch.object(win, "_refresh_shortcuts"),
            mock.patch.object(win, "should_queue_vdf_edits", return_value=True),
            mock.patch.object(win, "enqueue_vdf_edit", pending),
            mock.patch.object(ui_flow_install, "offer_existing_saves") as saves,
        ):
            win.btn_install.click()
            worker.start.assert_called_once_with()
            worker.finished_ok.connect.call_args.args[0](added, "")
            saves.assert_called_once_with(win, added)
        app.processEvents()
        assert win.stack.currentIndex() == ui.PAGE_LIBRARY
        assert win._install_stage == STAGE_CHOICE
        assert win._last_extracted_dir is None
        pending.assert_called_once()
        assert pending.call_args.args[0].payload["uid"] == added.uid
        assert win.status_label.text() == tr("add.steam_shortcuts_queued", count=1)
        assert exe.is_file()

        win._open_install_cards()
        win.btn_choice_installer.click()
        assert not win.extract_src.text()
        assert not win.add_name.text()
        assert not win.add_exe_combo.currentText()
        assert not win.steam_search_input.text()
        assert not win.steam_match_combo.count()
        assert not win.chk_keep_in_place.isChecked()
        assert not win.btn_use_extracted.isEnabled()
        assert not win.extract_log.toPlainText()
        assert win.extract_progress.value() == 0
        win._on_steam_results(previous_search, [SimpleNamespace(name="Stale", appid=999)])
        win._on_preview_failed(previous_preview)
        assert win.steam_match_combo.count() == 0
        _drop(app, win, next_setup)
        assert win.extract_src.text() == str(next_setup)
        assert win.add_name.text().replace(" ", "") == "SecondGame"
        assert not win.add_exe_combo.currentText()
        win.paths = None


def test_add_failure_or_cancellation_keeps_the_install_draft() -> None:
    from tests.test_install_modes import _with_steam
    from tests.test_ui_lifecycle import PE, _drain

    with _window() as (app, win, root):
        _drain(win, app)
        _with_steam(win, root, steamos=True)
        _setup, _installed_dir, exe, _zip = _samples(root)
        exe.write_bytes(PE)
        win._open_install_cards()
        win.btn_choice_folder.click()
        win._populate_manual_exe(exe, None)
        name = win.add_name.text()

        for signal, args in (("failed", ("synthetic error",)), ("cancelled", ())):
            worker = mock.Mock()
            with (
                mock.patch.object(ui_flow_install, "StandaloneInstallWorker", return_value=worker),
                mock.patch.object(win, "_track_worker"),
                mock.patch.object(ui_flow_install.PlainMessageBox, "critical"),
            ):
                win.btn_install.click()
                worker.start.assert_called_once_with()
                getattr(worker, signal).connect.call_args.args[0](*args)
            assert win.stack.currentIndex() == ui.PAGE_INSTALL
            assert win._install_stage == STAGE_FOLDER
            assert win.add_name.text() == name
            assert win.add_exe_combo.currentText() == str(exe)
        win.paths = None
