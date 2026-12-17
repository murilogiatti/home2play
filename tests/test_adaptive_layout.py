"""The Add tab fits short and narrow windows (a Steam Deck is 1280x800, or about 853x533 at 150 % scale)."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QAbstractScrollArea, QScrollBar
from test_install_choice import _window

from home2play import ui
from home2play.ui_cards import STAGE_CHOICE, STAGE_FOLDER


def _bars(win: ui.MainWindow) -> list[tuple[str, str]]:
    found = []
    for bar in win.findChildren(QScrollBar):
        if bar.isVisibleTo(win) and bar.maximum() > 0:
            owner = bar.parent()
            while owner is not None and not isinstance(owner, QAbstractScrollArea):
                owner = owner.parent()
            found.append((bar.orientation().name, type(owner).__name__))
    return found


@pytest.mark.parametrize("size", [(1280, 800), (1280, 720), (1024, 640), (840, 560)])
def test_choice_step_has_no_scroll_bar_at_deck_sizes(size: tuple[int, int]) -> None:
    with _window() as (app, win, _root):
        win.resize(*size)
        win.show()
        win._show_page(ui.PAGE_INSTALL)
        win._set_install_stage(STAGE_FOLDER)  # the tall step first: its size must not leak into the short one
        app.processEvents()
        win._set_install_stage(STAGE_CHOICE)
        for _ in range(3):
            app.processEvents()
        assert _bars(win) == []


@pytest.mark.parametrize("size", [(1280, 800), (840, 560)])
def test_folder_step_never_needs_a_horizontal_bar(size: tuple[int, int]) -> None:
    with _window() as (app, win, _root):
        win.resize(*size)
        win.show()
        win._show_page(ui.PAGE_INSTALL)
        win._set_install_stage(STAGE_FOLDER)
        for _ in range(3):
            app.processEvents()
        assert not [b for b in _bars(win) if b[0] == "Horizontal"]


def test_stack_is_as_tall_as_the_page_on_show() -> None:
    with _window() as (_app, win, _root):
        win._show_page(ui.PAGE_INSTALL)
        win._set_install_stage(STAGE_CHOICE)
        short = win.install_stack.sizeHint().height()
        win._set_install_stage(STAGE_FOLDER)
        assert win.install_stack.sizeHint().height() > short


@pytest.mark.parametrize("page", [ui.PAGE_LIBRARY, ui.PAGE_SAVES])
@pytest.mark.parametrize("size", [(1280, 800), (1280, 720)])
def test_games_and_saves_pages_fit_without_a_page_bar(page: int, size: tuple[int, int]) -> None:
    with _window() as (app, win, _root):
        win.resize(*size)
        win.show()
        win._show_page(page)
        for _ in range(3):
            app.processEvents()
        assert [b for b in _bars(win) if b[1] == "FitScrollArea"] == []


@pytest.mark.parametrize("page", [ui.PAGE_INSTALL, ui.PAGE_LIBRARY, ui.PAGE_SAVES])
def test_no_page_needs_a_horizontal_bar_in_portuguese_on_a_narrow_window(page: int) -> None:
    from home2play import i18n

    previous = i18n.get_language() if hasattr(i18n, "get_language") else "en"
    i18n.set_language("pt_BR")
    try:
        with _window() as (app, win, _root):
            win.resize(840, 560)
            win.show()
            win._show_page(page)
            if page == ui.PAGE_INSTALL:
                win._set_install_stage(STAGE_FOLDER)
                win.chk_show_other_programs.setText(i18n.tr("add.show_other_programs", count=1))
                win.chk_show_other_programs.setVisible(True)
            for _ in range(3):
                app.processEvents()
            assert not [b for b in _bars(win) if b[0] == "Horizontal"]
    finally:
        i18n.set_language(previous)
