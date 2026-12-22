"""The Add tab fits short and narrow windows (a Steam Deck is 1280x800, or about 853x533 at 150 % scale)."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QAbstractScrollArea, QScrollBar
from test_install_choice import _window

from home2play import ui
from home2play.ui_cards import STAGE_CHOICE, STAGE_FOLDER, STAGE_INSTALLER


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


@pytest.mark.parametrize("page", [ui.PAGE_LIBRARY])
@pytest.mark.parametrize("size", [(1280, 800), (1280, 720)])
def test_games_page_fits_without_a_page_bar(page: int, size: tuple[int, int]) -> None:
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


def test_saves_buttons_under_the_table_all_have_the_same_size() -> None:
    with _window() as (app, win, _root):
        win.resize(1280, 800)
        win.show()
        win._show_page(ui.PAGE_SAVES)
        for _ in range(3):
            app.processEvents()
        buttons = [win.btn_save_snapshot_now, win.btn_save_restore_selected, win.btn_save_open_folder, win.btn_games_more]
        assert len({(b.width(), b.height()) for b in buttons if not b.isHidden()}) == 1


def test_game_detail_buttons_share_one_size_and_keep_their_text() -> None:
    with _window() as (app, win, _root):
        win.resize(1280, 720)
        win.show()
        win._show_page(ui.PAGE_LIBRARY)
        for _ in range(3):
            app.processEvents()
        for buttons in (
            [win.btn_configure_game, win.btn_game_saves, win.btn_send_game],
            [win.btn_move_game, win.btn_open_folder, win.btn_more_actions],
        ):
            assert len({(b.width(), b.height()) for b in buttons}) == 1
            for b in buttons:
                assert b.width() >= b.fontMetrics().horizontalAdvance(b.text())


def test_installer_step_has_back_left_and_install_bottom_right() -> None:
    with _window() as (app, win, _root):
        win.resize(1280, 800)
        win.show()
        win._show_page(ui.PAGE_INSTALL)
        win._set_install_stage(STAGE_INSTALLER)
        for _ in range(3):
            app.processEvents()
        back, install = win.btn_install_back, win.btn_extract
        assert abs(back.mapTo(win, back.rect().center()).y() - install.mapTo(win, install.rect().center()).y()) < 8
        assert back.mapTo(win, back.rect().center()).x() < install.mapTo(win, install.rect().center()).x()


def test_option_sections_are_always_open() -> None:
    from home2play.ui_kit import Collapsible

    box = Collapsible("Advanced")
    box.show()
    assert box.body.isVisible()
    assert not hasattr(box, "toggle")
