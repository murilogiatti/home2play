"""Cover zoom, text zoom and the draggable side columns of the Games and Saves pages."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication

from home2play import ui, ui_library_grid


def _window(tmp_path: Path, monkeypatch) -> ui.MainWindow:  # type: ignore[no-untyped-def]
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(ui.MainWindow, "_maybe_start_initial_scan", lambda self: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_shortcuts", lambda self, **_kw: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_libraries", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    win.resize(1280, 800)
    win.show()
    app.processEvents()
    return win


def test_cover_zoom_resizes_the_grid_and_is_remembered(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    win = _window(tmp_path, monkeypatch)
    try:
        grid = win.library_grid
        base = grid.gridSize()
        win.library_zoom.slider.setValue(150)
        assert grid.iconSize().width() == 180 and grid.gridSize().width() > base.width()
        win.library_zoom.slider.setValue(70)
        assert grid.iconSize().width() == 84 and grid.gridSize().width() < base.width()
        assert int(str(win.settings.value(ui_library_grid.ZOOM_KEY))) == 70
        # the zoom only makes sense with covers
        win.shortcuts_list.setRowCount(1)
        ui_library_grid.sync_views(win, empty=False, skip_grid=True)
        assert win.library_zoom.isVisibleTo(win.library_zoom.parentWidget())
        ui_library_grid.set_view(win, "list")
        ui_library_grid.sync_views(win, empty=False, skip_grid=True)
        assert not win.library_zoom.isVisibleTo(win.library_zoom.parentWidget())
    finally:
        win.close()


def test_side_columns_keep_the_width_the_user_chose(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    win = _window(tmp_path, monkeypatch)
    try:
        for split, key in ((win.library_splitter, "library/detail_width"), (win.saves_splitter, "saves/side_width")):
            split.set_side_width(10_000)  # clamped to the maximum
            assert split.side_width() == split._max
            split.set_side_width(split._min + 20)
            split.splitterMoved.emit(0, 1)
            win.settings.sync()
            assert int(str(win.settings.value(key))) >= split._min
    finally:
        win.close()


def test_saves_text_zoom_changes_the_table_font(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    win = _window(tmp_path, monkeypatch)
    try:
        table = win.saves_list
        win.saves_zoom.slider.setValue(100)
        base_font, base_row = table.font().pointSizeF(), table.verticalHeader().defaultSectionSize()
        win.saves_zoom.slider.setValue(150)
        assert table.font().pointSizeF() > base_font
        assert table.verticalHeader().defaultSectionSize() > base_row
    finally:
        win.close()
