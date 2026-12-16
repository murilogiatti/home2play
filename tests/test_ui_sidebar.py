from __future__ import annotations

from PySide6.QtWidgets import QApplication, QPushButton, QTabBar

from home2play.ui_sidebar import NavSidebar


def _make() -> tuple[QTabBar, NavSidebar]:
    QApplication.instance() or QApplication([])
    tabs = QTabBar()
    for label in ("Library", "Install", "Saves", "Settings"):
        tabs.addTab(label)
    return tabs, NavSidebar(tabs, "home2play", "v1")


def _buttons(bar: NavSidebar) -> list[QPushButton]:
    return bar.findChildren(QPushButton, "NavItem")


def test_click_selects_the_tab_and_model_changes_move_the_highlight() -> None:
    tabs, bar = _make()
    buttons = _buttons(bar)
    assert [b.text() for b in buttons] == ["Library", "Install", "Saves", "Settings"]
    assert buttons[0].isChecked()
    buttons[2].click()
    assert tabs.currentIndex() == 2 and buttons[2].isChecked() and not buttons[0].isChecked()
    tabs.setCurrentIndex(1)  # keyboard cycling and code paths move the model
    assert buttons[1].isChecked() and not buttons[2].isChecked()


def test_disabled_model_blocks_clicks_and_keeps_the_highlight() -> None:
    tabs, bar = _make()
    buttons = _buttons(bar)
    tabs.setEnabled(False)
    assert not any(b.isEnabled() for b in buttons)
    buttons[3].click()  # a disabled button does not emit; the model must not move either
    assert tabs.currentIndex() == 0 and buttons[0].isChecked()
    tabs.setEnabled(True)
    assert all(b.isEnabled() for b in buttons)


def test_label_changes_such_as_the_update_badge_reach_the_buttons() -> None:
    tabs, bar = _make()
    tabs.setTabText(3, "Settings (2)")
    bar.sync()
    assert _buttons(bar)[3].text() == "Settings (2)"
