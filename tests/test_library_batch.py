"""Bulk Proton and OptiScaler changes live once, in the Library's "All games" menu."""

from __future__ import annotations

from unittest import mock

from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QPushButton

from home2play import ui
from home2play.i18n import tr


def test_batch_actions_are_grouped_in_the_library() -> None:
    app = QApplication.instance() or QApplication([])
    with (
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_redetect_steam"),
    ):
        win = ui.MainWindow(app)
    try:
        pages = {idx: win.stack.widget(idx) for idx in (ui.PAGE_LIBRARY, ui.PAGE_SETTINGS)}
        labels = {
            idx: [b.text() for b in page.findChildren(QPushButton)] + [a.text() for a in page.findChildren(QAction)]
            for idx, page in pages.items()
        }
        labels[ui.PAGE_LIBRARY] += [a.text() for a in win.btn_all_games.menu().actions()]  # the "All games" menu
        expected = {
            "library.btn_bulk_optiscaler": ui.PAGE_LIBRARY,
            "library.btn_bulk_proton": ui.PAGE_LIBRARY,
        }
        for key, home in expected.items():
            for idx, page_labels in labels.items():  # exactly one place, the one of its purpose
                assert page_labels.count(tr(key)) == (1 if idx == home else 0), (key, idx)
        assert not hasattr(win, "btn_maint_protons")
        assert not hasattr(win, "btn_maint_game_protons")
        for gone in ("act_art", "act_revert_art", "act_migrate", "chk_batch_vdf", "act_bulk_migrate", "maint_batch_card"):
            assert not hasattr(win, gone), gone
    finally:
        win.close()
