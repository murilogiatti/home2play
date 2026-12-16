"""The Library has no Refresh button: it reloads when the window comes back, but never during the first load."""

from __future__ import annotations

import time
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from home2play import ui


def _window(tmp_path: Path, monkeypatch) -> ui.MainWindow:  # type: ignore[no-untyped-def]
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(ui.MainWindow, "_maybe_start_initial_scan", lambda self: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_libraries", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    win.show()
    return win


def test_coming_back_reloads_only_after_a_finished_load_and_30_seconds(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    win = _window(tmp_path, monkeypatch)
    calls: list[int] = []
    monkeypatch.setattr(ui.MainWindow, "_refresh_shortcuts", lambda self, **_kw: calls.append(1))
    try:
        active = Qt.ApplicationState.ApplicationActive
        win._on_app_state_changed(active)  # no load has happened yet
        assert calls == []
        win._library_loaded = True
        win._library_loaded_at = time.monotonic()
        win._on_app_state_changed(active)  # just loaded
        assert calls == []
        win._library_loaded_at = time.monotonic() - 31
        win._on_app_state_changed(Qt.ApplicationState.ApplicationInactive)
        assert calls == []
        win._on_app_state_changed(active)
        assert calls == [1]
        win.stack.setCurrentIndex(ui.PAGE_SAVES)  # only the Library page reloads
        win._on_app_state_changed(active)
        assert calls == [1]
    finally:
        win.close()
