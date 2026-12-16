"""The draggable side columns of the Games and Saves pages."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication

from home2play import ui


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


def test_side_columns_keep_the_width_the_user_chose(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    win = _window(tmp_path, monkeypatch)
    try:
        for split, key in ((win.library_splitter, "library/detail_width"), (win.saves_splitter, "saves/side_width")):
            split.set_side_width(10_000)  # clamped to the maximum
            assert split.side_width() == split._max
            split.set_side_width(split._min + 20)
            win.settings.sync()
            assert int(str(win.settings.value(key))) == split._min + 20
    finally:
        win.close()


def test_steamos_does_not_flag_unused_runtimes_as_missing(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from home2play import ui_runtimes

    win = _window(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(ui_runtimes, "_installed", lambda component: False)
        monkeypatch.setattr(type(win.mode_env), "component_note", lambda self, c: "not used here")
        ui_runtimes.show_runtime_health(win, {})
        for chip in (win.chip_rt_proton, win.chip_rt_umu, win.chip_rt_mangohud):
            assert chip.objectName() == "Chip" and chip.text() != "Missing"
    finally:
        win.close()
