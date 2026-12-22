"""UI/UX behaviour: empty states, loading text, check box styling, labels."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from unittest import mock

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from home2play import theme, ui, ui_flow_install
from home2play.i18n import LOCALES_DIR


def _app() -> QApplication:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)
    return app


def _window(app: QApplication, tmp: str) -> ui.MainWindow:
    with (
        mock.patch.object(ui, "QSettings", return_value=QSettings(str(Path(tmp) / "p.ini"), QSettings.Format.IniFormat)),
        mock.patch.object(ui, "resolve_steam_paths", return_value=None),
        mock.patch.object(ui, "find_steam_root", return_value=None),
        mock.patch.object(ui, "list_standalone_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
    ):
        return ui.MainWindow(app)


def _close(app: QApplication, win: ui.MainWindow) -> None:
    assert ui._wait_for_workers(app, win, 10.0)
    win.close()
    app.processEvents()


def test_library_empty_state_only_after_the_first_load() -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            win._filter_library_list()
            assert win.library_empty_state.isHidden()  # detection still running: no "no games" flash
            assert ui._wait_for_workers(app, win, 10.0)
            assert win._library_loaded
            assert not win.library_empty_state.isHidden()
            assert win.shortcuts_list.isHidden()
        finally:
            _close(app, win)


def test_runtime_cards_say_checking_before_the_health_check() -> None:
    from home2play.i18n import tr

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert win.lbl_rt_tools.text() == tr("runtimes.loading")
        finally:
            _close(app, win)


def test_check_boxes_have_a_visible_border_and_a_check_mark(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    app = _app()
    for mode, tokens in (("dark", theme._DARK_TOKENS), ("light", theme._LIGHT_TOKENS)):
        theme.apply_theme(app, mode)  # type: ignore[arg-type]
        qss = app.styleSheet()
        assert "QCheckBox::indicator" in qss and f"border: 1px solid {tokens['muted_fg']}" in qss
    png = tmp_path / "home2play" / "ui" / "check-v1.png"
    assert png.is_file() and png.read_bytes()[:4] == b"\x89PNG"
    assert f"url({png.as_posix()})" in app.styleSheet()


def test_check_box_border_contrast_is_at_least_3_to_1() -> None:
    def lum(color: str) -> float:
        c = [int(color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    for tokens in (theme._DARK_TOKENS, theme._LIGHT_TOKENS):
        a, b = sorted((lum(tokens["muted_fg"]), lum(tokens["bg_surface"])), reverse=True)
        assert (a + 0.05) / (b + 0.05) >= 3.0


def test_check_box_without_cache_dir_still_styles(monkeypatch, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("XDG_CACHE_HOME", str(blocker))  # mkdir fails: no image, border still drawn
    assert theme._check_mark_png() == ""
    assert "image:" not in theme.indicator_qss(theme._DARK_TOKENS, "")


def test_reload_buttons_do_not_say_update_in_portuguese() -> None:
    pt = json.loads((LOCALES_DIR / "pt_BR.json").read_text(encoding="utf-8"))
    for key in ("save_sync.btn_refresh",):
        assert pt[key] == "Recarregar"






def test_main_never_scales_the_interface_even_in_gaming_mode(monkeypatch) -> None:
    """The interface is always 100%: no QT_SCALE_FACTOR is set for the app or its children."""
    import os
    import sys

    seen: dict[str, str | None] = {}
    app = _app()

    def fake_qapp(_argv: object) -> QApplication:
        seen["during"] = os.environ.get("QT_SCALE_FACTOR")
        return app

    fake_win = mock.Mock(_active_workers=set())
    fake_win.close.return_value = True
    monkeypatch.delenv("QT_SCALE_FACTOR", raising=False)
    with (
        mock.patch.object(sys, "argv", ["deckinstall", "--smoke-test"]),
        mock.patch.object(ui, "QApplication", side_effect=fake_qapp),
        mock.patch.object(ui, "qInstallMessageHandler"),
        mock.patch.object(ui, "install_touch_scroll"),
        mock.patch.object(ui, "is_gamescope_session", return_value=True),
        mock.patch.object(ui, "MainWindow", return_value=fake_win),
    ):
        assert ui.main() == 0
    assert seen["during"] is None
    assert "QT_SCALE_FACTOR" not in os.environ


def test_notify_uses_the_bar_and_a_box_only_over_our_open_dialog() -> None:
    from PySide6.QtWidgets import QDialog

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            with mock.patch.object(ui.PlainMessageBox, "information") as box:
                win.notify("Backup done", "success")
                box.assert_not_called()
            assert win.message_bar.text() == "Backup done" and win.message_bar.level() == "success"
            assert win.message_bar._timer.isActive()  # successes fade
            win.notify("Proton fallback", "warning")
            assert not win.message_bar._timer.isActive()  # warnings stay until closed
            dlg = QDialog(win)
            dlg.setModal(True)
            dlg.show()
            app.processEvents()
            with (
                mock.patch.object(ui, "_dialog_parent", return_value=dlg),
                mock.patch.object(ui.PlainMessageBox, "information") as box,
            ):
                win.notify("Saved", "success")
                assert box.call_args.args[0] is dlg  # never hidden behind our own dialog
            dlg.close()
        finally:
            _close(app, win)


def test_message_bar_actions_and_keys() -> None:
    from home2play.ui_cards import MessageBar

    _app()
    bar = MessageBar()
    hits: list[str] = []
    bar.show_message("Update ready", "info", actions=(("Open", lambda: hits.append("open")),), key="updates")
    bar.dismiss("other")
    assert not bar.isHidden()  # only its owner (or anyone without a key) clears it
    btn = [b for b in bar.findChildren(ui.QPushButton) if b.text() == "Open"][0]
    btn.click()
    assert hits == ["open"] and bar.isHidden()


def test_busy_bar_shows_while_an_operation_runs() -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert win.busy_bar.isHidden()
            win._begin_busy()
            win._begin_busy()
            assert not win.busy_bar.isHidden()
            win._end_busy()
            assert not win.busy_bar.isHidden()  # one operation still running
            win._end_busy()
            assert win.busy_bar.isHidden()
        finally:
            _close(app, win)


def test_library_cover_grid_mirrors_the_table(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from PySide6.QtCore import Qt
    from PySide6.QtGui import QImage
    from PySide6.QtWidgets import QTableWidgetItem

    from home2play import ui_library_grid

    app = _app()
    grid_dir = tmp_path / "grid"
    grid_dir.mkdir()
    img = QImage(60, 90, QImage.Format.Format_RGB32)
    img.fill(Qt.GlobalColor.darkGreen)
    assert img.save(str(grid_dir / "1234p.png"))
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            win.paths = SimpleNamespace(grid_dir=grid_dir, steam_root=tmp_path / "steam")  # type: ignore[assignment]
            table = win.shortcuts_list
            table.setSortingEnabled(False)
            games = (("Alpha Quest", ("steam", SimpleNamespace(appid_u32=1234))), ("Beta", ("external", object())))
            for row, (name, data) in enumerate(games):
                table.insertRow(row)
                cell = QTableWidgetItem(name)
                cell.setData(Qt.ItemDataRole.UserRole, data)
                cell.setData(Qt.ItemDataRole.UserRole + 1, f"key:{name}")
                table.setItem(row, 0, cell)
            assert ui_library_grid.cover_path("steam", games[0][1][1], win.paths) == grid_dir / "1234p.png"
            assert ui_library_grid.cover_path("external", object(), win.paths) is None
            win.btn_view_grid.click()
            assert win.settings.value("library/view") == "grid"
            grid = win.library_grid
            assert not grid.isHidden() and table.isHidden() and grid.count() == 2
            assert win.btn_view_grid.isChecked() and not win.btn_view_list.isChecked()
            grid.setCurrentRow(1)
            assert table.currentRow() == 1  # picking a cover selects the row: actions work unchanged
            win.library_search_input.setText("alpha")
            assert grid.count() == 1 and grid.item(0).text() == "Alpha Quest"
            win.btn_view_list.click()
            assert grid.isHidden() and not table.isHidden()
        finally:
            _close(app, win)


def test_cover_tile_without_art_shows_initials() -> None:
    from home2play import ui_library_grid

    _app()
    pix = ui_library_grid._initials_tile("★ Hollow Knight")
    assert pix.size() == ui_library_grid.COVER and not pix.isNull()


def test_welcome_only_on_a_first_start(monkeypatch) -> None:
    from home2play import ui_system

    app = _app()
    monkeypatch.delenv("HOME2PLAY_NO_WELCOME")
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert win._first_run  # nothing saved yet
            ui_system.show_welcome(win)
            assert not win.message_bar.isHidden() and win.message_bar.key == "welcome"
            assert win.settings.value("onboarding/welcomed") in (True, "true")
        finally:
            _close(app, win)
        win = _window(app, tmp)  # same settings file: not a first start any more
        try:
            assert not win._first_run
        finally:
            _close(app, win)


def test_closing_stops_the_game_scan_instead_of_waiting(tmp_path: Path) -> None:
    from home2play import scanner
    from home2play.ui_workers import ScanWorker

    for i in range(3):
        game = tmp_path / "Games" / f"Game{i}"
        game.mkdir(parents=True)
        (game / "game.exe").write_bytes(b"MZ" + b"\0" * 64)
    assert scanner.scan_all_games(roots=[tmp_path / "Games"], should_stop=lambda: True) == []
    assert scanner.find_home_game_dirs(tmp_path, should_stop=lambda: True) == []
    seen: list[object] = []
    worker = ScanWorker(roots=[tmp_path], scan_fn=lambda **kw: seen.append(kw["should_stop"]) or [])
    worker.run()
    assert seen == [worker.isInterruptionRequested]  # closeEvent's requestInterruption() reaches the walk


def test_close_hides_at_once_when_only_read_only_work_runs() -> None:
    import threading

    from PySide6.QtCore import QThread

    from home2play.i18n import tr

    class _Busy(QThread):
        def __init__(self, read_only: bool) -> None:
            super().__init__()
            self.read_only = read_only
            self.release = threading.Event()

        def run(self) -> None:
            self.release.wait(10)

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert ui._wait_for_workers(app, win, 10.0)
            win.show()
            for read_only in (True, False):
                worker = _Busy(read_only)
                win._track_worker(worker)
                worker.start()
                with (
                    mock.patch.object(ui.PlainMessageBox, "question") as asked,
                    mock.patch.object(ui.QCoreApplication, "quit") as quit_app,
                ):
                    win.close()
                    if read_only:  # a scan: nothing to lose, the window goes away now
                        assert not win.isVisible() and win._closing_pending
                    else:  # it writes: the window stays and says why
                        assert win.isVisible() and win.status_label.text() == tr("status.closing_wait")
                    worker.release.set()
                    assert ui._wait_for_workers(app, win, 5.0)
                    asked.assert_not_called()
                    assert win._closed
                    assert quit_app.called == read_only  # a hidden window must end the app itself
                win._closed = False
                win._hidden_for_close = False
                win.show()
        finally:
            win._force_closing = True
            _close(app, win)


def test_the_theme_keeps_the_tables_heights() -> None:
    """A QSS min-height on lists/tables overrode setMinimumHeight: the Library showed 5 rows."""
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            for mode in ("dark", "light"):
                theme.apply_theme(app, mode)  # type: ignore[arg-type]
                app.processEvents()
                assert win.shortcuts_list.minimumHeight() == 160
                grid = win.library_grid  # sized by its minimumSizeHint: one full row of covers
                assert grid.minimumHeight() == 0
                assert grid.minimumSizeHint().height() >= grid.gridSize().height()
                assert win.saves_list.minimumHeight() == 330
                assert win.maint_list.minimumHeight() == 220
        finally:
            _close(app, win)


def test_ctrl_tab_cycles_the_tabs_in_a_loop() -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            win.show()
            app.processEvents()
            last = win.nav_tabs.count() - 1
            win.nav_tabs.setCurrentIndex(last)
            QTest.keyClick(win, Qt.Key.Key_Tab, Qt.KeyboardModifier.ControlModifier)
            assert win.nav_tabs.currentIndex() == 0  # after the last comes the first
            QTest.keyClick(win, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
            assert win.nav_tabs.currentIndex() == last  # and back the other way
            win._cycle_nav_tab(1)
            assert win.nav_tabs.currentIndex() == 0
        finally:
            _close(app, win)


def test_an_action_message_does_not_follow_to_other_tabs() -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            win.notify("No artwork found for: Game", "warning")
            assert not win.message_bar.isHidden()
            win._show_page(ui.PAGE_SAVES)
            assert win.message_bar.isHidden()  # the Library's news stays with the Library
            win.message_bar.show_message("2 updates", "info", key="updates")
            win._show_page(ui.PAGE_INSTALL)
            assert not win.message_bar.isHidden()  # app-wide news stays until closed
        finally:
            _close(app, win)


def test_dialogs_use_theme_colors_not_fixed_ones() -> None:
    """A fixed light yellow (#ffd180) was unreadable on the light theme: warnings use theme names."""
    src = Path(ui.__file__).parent
    offenders = [
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if path.name != "theme.py" and "color: #" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_install_remembers_the_last_choices() -> None:
    from PySide6.QtWidgets import QCheckBox

    from home2play.launch_presets import parse_presets
    from home2play.modes import STANDALONE

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            assert isinstance(win.btn_shortcut_menu, QCheckBox) and isinstance(win.btn_shortcut_desktop, QCheckBox)
            win._save_last_launch_prefs("PROTON_LOCAL_SHADER_CACHE=1 MANGOHUD=1 %command% -game")
            if win.btn_mode_standalone.isEnabled():
                win.btn_mode_standalone.click()
                win.btn_shortcut_desktop.setChecked(True)
                win.btn_shortcut_menu.setChecked(False)
        finally:
            _close(app, win)
        win = _window(app, tmp)  # a new start reads the same settings
        try:
            opts = win._load_last_launch_prefs()
            state = parse_presets(opts)
            assert state["local_shader_cache"] and state["mangohud"]
            assert "-game" not in opts  # a game's own arguments are not carried to the next one
            if win.btn_mode_standalone.isEnabled():
                assert win._selected_install_mode() == STANDALONE
                assert win.btn_shortcut_desktop.isChecked() and not win.btn_shortcut_menu.isChecked()
        finally:
            _close(app, win)


def test_updates_and_components_use_technical_names_and_stacked_status() -> None:
    from PySide6.QtWidgets import QVBoxLayout

    from home2play import ui_updates
    from home2play.i18n import tr

    assert ui_updates._label("umu") == "umu-run"
    assert ui_updates._label("umu_proton") == "UMU-Proton"
    assert tr("runtimes.umu_title") == "umu-run"
    assert tr("maint.health_umu", status="ok").startswith("umu-run:")
    assert tr("maint.health_proton", status="ok").startswith("UMU-Proton:")

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            # Each component's status labels live directly in a QVBoxLayout (never squeezed inside an QHBoxLayout).
            for lbl in (win.lbl_maint_proton, win.lbl_rt_steam_proton, win.lbl_maint_umu, win.lbl_rt_tools):
                parent = lbl.parentWidget()
                assert parent is not None
                assert isinstance(parent.layout(), QVBoxLayout)
        finally:
            _close(app, win)


def test_library_list_columns_fit_contents_without_truncation() -> None:
    from PySide6.QtWidgets import QHeaderView, QTableWidgetItem

    from home2play.ui_pages import fit_library_columns

    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        win = _window(app, tmp)
        try:
            table = win.shortcuts_list
            table.setSortingEnabled(False)
            table.insertRow(0)
            values = (
                "★ Very Long Game Title Definitive Edition",
                "Steam (DeckInstall)",
                "UMU-Proton-10.0-4",
                "DirectX 12",
                "Unreal Engine 5",
                "123.4 GB",
                "/home/deck/Games/VeryLongGame/Binaries/Win64/Game-Win64-Shipping.exe",
            )
            for col, text in enumerate(values):
                table.setItem(0, col, QTableWidgetItem(text))
            from home2play.ui_library_grid import set_view

            assert ui._wait_for_workers(app, win, 5.0)
            win.library_loading_state.hide()
            win.library_empty_state.hide()
            set_view(win, "list")
            table.show()
            win.show()
            win.resize(1800, 900)
            for _ in range(3):
                app.processEvents()
            fit_library_columns(table)
            header = table.horizontalHeader()
            for col in (0, 1, 2, 5):
                assert not table.isColumnHidden(col)
                assert header.sectionResizeMode(col) == QHeaderView.ResizeMode.Interactive
                assert table.columnWidth(col) > 0
            for col in (3, 4, 6):
                assert table.isColumnHidden(col)
            # Shrinking the viewport scales every visible column proportionally, not only Name.
            wide = [table.columnWidth(col) for col in (0, 1, 2, 5)]
            win.resize(1100, 900)
            for _ in range(3):
                app.processEvents()
            narrow = [table.columnWidth(col) for col in (0, 1, 2, 5)]
            assert sum(narrow) < sum(wide)
            assert any(narrow[i] < wide[i] for i in range(1, len(wide)))
        finally:
            _close(app, win)
