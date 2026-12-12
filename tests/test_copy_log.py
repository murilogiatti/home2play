"""Tests for the Copy log helper and error dialog buttons."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from home2play import app_paths, i18n
from home2play.ui_cards import PlainMessageBox, collect_log_for_clipboard, show_text_dialog


def test_collect_log_for_clipboard_tails_and_masks_home(tmp_path: Path) -> None:
    fake_home = tmp_path / "alice"
    fake_home.mkdir()
    log_file = tmp_path / "game.log"
    lines = [f"line {i} at {fake_home}/Games/Foo" for i in range(250)]
    log_file.write_text("\n".join(lines), encoding="utf-8")

    out = collect_log_for_clipboard(log_file, max_lines=200, home=fake_home)
    out_lines = out.splitlines()
    assert len(out_lines) == 200
    assert out_lines[0].startswith("line 50 ")
    assert out_lines[-1].startswith("line 249 ")
    assert str(fake_home) not in out
    assert "~/Games/Foo" in out


def test_collect_log_for_clipboard_falls_back_to_extra_or_app_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "bob"
    fake_home.mkdir()
    missing = tmp_path / "missing.log"

    # 1. Fallback to extra_text
    out_extra = collect_log_for_clipboard(missing, extra_text=f"err in {fake_home}/Downloads", home=fake_home)
    assert out_extra == "err in ~/Downloads"

    # 2. Fallback to home2play.log when neither log_path nor extra_text has content
    data_root = tmp_path / "data"
    (data_root / "logs").mkdir(parents=True)
    (data_root / "logs" / "home2play.log").write_text(f"app log {fake_home}/pfx", encoding="utf-8")
    monkeypatch.setattr(app_paths, "data_dir", lambda home=None: data_root)
    # ui_cards imported data_dir directly, patch there too
    from home2play import ui_cards

    monkeypatch.setattr(ui_cards, "data_dir", lambda home=None: data_root)
    out_app = collect_log_for_clipboard(missing, extra_text="", home=fake_home)
    assert out_app == "app log ~/pfx"


def test_plain_message_box_critical_has_copy_log_button_and_copies() -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    clipboard.setText("")

    seen_buttons: list[str] = []

    def _click_buttons() -> None:
        box = QApplication.activeModalWidget()
        assert isinstance(box, QMessageBox)
        buttons = box.buttons()
        seen_buttons.extend(b.text() for b in buttons)
        copy_btn = next(b for b in buttons if b.text() == i18n.tr("common.copy_log"))
        copy_btn.click()
        QTimer.singleShot(0, lambda: box.button(QMessageBox.StandardButton.Ok).click())

    QTimer.singleShot(0, _click_buttons)
    PlainMessageBox.critical(None, "Error", "Something failed", copy_log=lambda: "tailed-log-content")

    assert i18n.tr("common.copy_log") in seen_buttons
    assert clipboard.text() == "tailed-log-content"


def test_show_text_dialog_has_copy_log_button_and_copies() -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None
    clipboard = QApplication.clipboard()
    assert clipboard is not None
    clipboard.setText("")

    dlg = show_text_dialog(None, "Title", "Summary", "Details", copy_log=lambda: "play-failed-log")
    try:
        copy_btns = [b for b in dlg.findChildren(QPushButton) if b.text() == i18n.tr("common.copy_log")]
        assert len(copy_btns) == 1
        copy_btns[0].click()
        assert clipboard.text() == "play-failed-log"
        assert copy_btns[0].text() == i18n.tr("common.log_copied")
        assert not copy_btns[0].isEnabled()
    finally:
        dlg.close()
