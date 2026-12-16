"""Install page: one mode per game (Steam or Standalone) and only that mode's options."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

from PySide6.QtWidgets import QApplication

from home2play import ui, ui_flow_install
from home2play.i18n import tr
from home2play.modes import STANDALONE, STEAM
from tests.test_ui_lifecycle import _drain, _make_window, _steam_paths


def _with_steam(win: ui.MainWindow, tmp_path: Path, steamos: bool = False) -> None:
    win._steamos = steamos
    win.paths = _steam_paths(tmp_path)
    win._update_steam_mode_ui()


def test_no_steam_only_standalone(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        assert win._selected_install_mode() == STANDALONE
        assert not win.btn_mode_steam.isEnabled()
        assert win.btn_mode_steam.toolTip() == tr("mode.note_steam_missing")
        assert win.install_mode_choices.isHidden()
        assert not win.lbl_install_mode.isHidden() and win.lbl_install_mode.text() == ui.__app_name__
        assert win.lbl_mode_note.text() == tr("mode.desc_standalone")
        assert win.btn_shortcut_menu.isEnabled() and win.chk_restart.isHidden()
        # Standalone: menu/desktop yes, Steam shortcut greyed out with the reason.
        assert not win.btn_shortcut_steam.isEnabled() and not win.btn_shortcut_steam.isChecked()
        assert win.lbl_shortcuts_note.text() == tr("mode.note_steam_shortcut_standalone")
    finally:
        _drain(win, app)
        win.close()


def test_steam_found_later_becomes_the_default_until_the_user_picks(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        _with_steam(win, tmp_path)
        assert win._selected_install_mode() == STEAM
        assert win.install_mode_choices.isHidden() and win.lbl_install_mode.isHidden()
        assert not win.btn_change_mode.isHidden()
        win.btn_change_mode.click()
        assert not win.install_mode_choices.isHidden()
        # Steam mode: no menu/desktop launchers, says why, Steam restart option shown.
        assert not win.btn_shortcut_menu.isEnabled() and not win.btn_shortcut_desktop.isEnabled()
        assert win.lbl_shortcuts_note.text() == tr("mode.note_shortcuts_steam")
        assert win.btn_shortcut_steam.isChecked() and not win.btn_shortcut_steam.isEnabled()
        assert not win.btn_shortcut_menu.isChecked() and not win.btn_shortcut_desktop.isChecked()
        assert not win.chk_restart.isHidden()
        win.btn_mode_standalone.click()
        win._update_steam_mode_ui()  # a later Steam re-detection keeps the user's choice
        assert win._selected_install_mode() == STANDALONE
        assert win.btn_shortcut_menu.isEnabled() and win.btn_shortcut_menu.isChecked()  # choice restored
        assert not win.btn_shortcut_steam.isChecked()
    finally:
        win.paths = None
        _drain(win, app)
        win.close()


def test_steamos_offers_steam_mode_only(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        _with_steam(win, tmp_path, steamos=True)
        assert win._selected_install_mode() == STEAM
        assert not win.btn_mode_standalone.isEnabled()
        assert win.btn_mode_standalone.toolTip() == tr("mode.note_standalone_steamos")
        assert win.install_mode_choices.isHidden()
        assert not win.lbl_install_mode.isHidden() and win.lbl_install_mode.text() == tr("mode.steam")
        assert win.lbl_mode_note.text() == tr("mode.desc_steam")
    finally:
        win.paths = None
        _drain(win, app)
        win.close()


def test_steamos_without_steam_does_not_claim_a_launch_path(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        win._steamos = True
        win.paths = None
        win._update_steam_mode_ui()
        assert not win.btn_mode_steam.isEnabled() and not win.btn_mode_standalone.isEnabled()
        assert win.lbl_install_mode.isHidden()
        assert tr("mode.note_steam_missing") in win.lbl_mode_note.text()
    finally:
        _drain(win, app)
        win.close()


def test_steam_mode_drops_mangohud_from_the_install_presets(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        win._add_launch_options = "MANGOHUD=1 gamemoderun %command%"
        _with_steam(win, tmp_path)
        assert "MANGOHUD" not in win._add_launch_options and "gamemoderun" in win._add_launch_options
    finally:
        win.paths = None
        _drain(win, app)
        win.close()


def test_steam_mode_install_creates_no_app_launchers(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        _with_steam(win, tmp_path)
        exe = tmp_path / "Game" / "game.exe"
        exe.parent.mkdir()
        exe.write_bytes(b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40)
        win.add_name.setText("Game")
        win.add_exe_combo.setEditText(str(exe))
        win.btn_shortcut_menu.setChecked(True)
        win.chk_keep_in_place.setChecked(True)
        with mock.patch.object(ui_flow_install, "StandaloneInstallWorker") as worker, mock.patch.object(win, "_track_worker"):
            win._install_selected()  # a Mock worker must not be tracked: closing would wait for it forever
        kwargs = worker.call_args.kwargs
        assert kwargs["create_menu_shortcut"] is False and kwargs["create_desktop_shortcut"] is False
        assert kwargs["prepare_standalone_runtime"] is False
        assert "proton_name" not in kwargs  # Steam's default; changed later in Configure
        win._end_busy()
    finally:
        win.paths = None
        _drain(win, app)
        win.close()


def test_runtimes_tab_greys_out_what_steamos_does_not_use(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        assert win.btn_rt_umu_update.isEnabled() and win.lbl_rt_umu_note.isHidden()  # no Steam
        _with_steam(win, tmp_path)
        assert win.btn_rt_mangohud_update.isEnabled()
        assert win.lbl_rt_mangohud_note.text() == tr("runtimes.note_standalone_only")
        win._steamos = True
        win._update_steam_mode_ui()
        for btn, note, key in (
            (win.btn_rt_proton_update, win.lbl_rt_proton_note, "runtimes.note_proton_steamos"),
            (win.btn_rt_umu_update, win.lbl_rt_umu_note, "runtimes.note_umu_steamos"),
            (win.btn_rt_mangohud_update, win.lbl_rt_mangohud_note, "runtimes.note_mangohud_steamos"),
        ):
            assert not btn.isEnabled() and note.text() == tr(key)
    finally:
        win.paths = None
        _drain(win, app)
        win.close()


def test_card_remove_lists_only_its_component(tmp_path: Path) -> None:
    from home2play import ui_maintenance
    from home2play.runtime_uninstall import MANGOHUD, PROTON, UMU, RuntimeItem

    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        items = [RuntimeItem(UMU, "umu-run", tmp_path / "umu", 1), RuntimeItem(MANGOHUD, "MangoHud", tmp_path / "mh", 1)]
        loader = mock.Mock()
        loader.start.side_effect = lambda: loader.finished_ok.connect.call_args.args[0](items)
        with (
            mock.patch("home2play.ui_workers.SteamOpWorker", return_value=loader),
            mock.patch.object(win, "_track_worker"),
            mock.patch.object(ui_maintenance.PlainMessageBox, "information") as info,
        ):
            ui_maintenance.open_uninstall_runtimes_dialog(win, kinds={PROTON})
        info.assert_not_called()  # nothing of that kind: "nothing to remove" in the bar, no box
        assert win.message_bar.text() == tr("runtime.uninstall_none") and not win.message_bar.isHidden()
    finally:
        _drain(win, app)
        win.close()


def test_remove_runtimes_table_shows_full_names_and_wraps_games(tmp_path: Path) -> None:
    # A long runtime name was cut and the games using it ended in "...".
    import os

    from PySide6.QtWidgets import QDialog, QTableWidget

    from home2play import ui_maintenance
    from home2play.runtime_uninstall import PROTON, UMU, RuntimeItem

    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    games = tuple(f"Some Long Game Name {i}" for i in range(11))
    items = [
        RuntimeItem(PROTON, "UMU-Proton-11.0-2e-x86_64", tmp_path / "p", 1, users=games),
        RuntimeItem(UMU, "umu-run", tmp_path / "umu", 1, users=games),
    ]
    loader = mock.Mock()
    loader.start.side_effect = lambda: loader.finished_ok.connect.call_args.args[0](items)
    seen: dict[str, object] = {}

    def fake_exec(dlg: QDialog) -> int:  # look while the dialog is open (it is deleted right after)
        dlg.show()
        for _ in range(5):
            app.processEvents()
        tbl = dlg.findChild(QTableWidget)
        seen["name_fits"] = tbl.columnWidth(0) >= tbl.fontMetrics().horizontalAdvance("UMU-Proton-11.0-2e-x86_64") + 40
        seen["wraps"] = tbl.rowHeight(0) >= 2 * tbl.fontMetrics().height()
        if os.environ.get("DI_SHOT"):
            dlg.grab().save(os.environ["DI_SHOT"])
        dlg.hide()
        return 0

    try:
        with mock.patch("home2play.ui_workers.SteamOpWorker", return_value=loader), mock.patch.object(win, "_track_worker"):
            with mock.patch.object(QDialog, "exec", fake_exec):
                ui_maintenance.open_uninstall_runtimes_dialog(win)
        assert seen == {"name_fits": True, "wraps": True}
    finally:
        _drain(win, app)
        win.close()
