"""Tests for confirmation dialogs and default-No safety."""

from __future__ import annotations

import ast
from pathlib import Path

from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from home2play.ui_cards import ask_yes_no


def test_no_qmessagebox_question_without_default_button() -> None:
    """Every QMessageBox.question() in src/ must explicitly pass defaultButton (or use ask_yes_no)."""
    src_root = Path(__file__).resolve().parents[1] / "src"
    offenders: list[str] = []

    for py_file in sorted(src_root.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "question"
                and isinstance(func.value, ast.Name)
                and func.value.id in {"QMessageBox", "PlainMessageBox"}
            ):
                kw_name = "default" if func.value.id == "PlainMessageBox" else "defaultButton"
                has_kw = any(kw.arg == kw_name for kw in node.keywords)
                if len(node.args) < 5 and not has_kw:
                    rel = py_file.relative_to(src_root.parent)
                    offenders.append(f"{rel}:{node.lineno}")

    assert not offenders, f"QMessageBox.question without defaultButton: {offenders}"


def test_ask_yes_no_enter_returns_false() -> None:
    """Pressing Enter on ask_yes_no must choose No and return False."""
    app = QApplication.instance() or QApplication([])
    assert app is not None

    seen_default: list[QMessageBox.StandardButton] = []

    def _press_enter() -> None:
        widget = QApplication.activeModalWidget()
        if isinstance(widget, QMessageBox):
            default_btn = widget.defaultButton()
            if default_btn is not None:
                seen_default.append(widget.standardButton(default_btn))
            QTest.keyClick(widget, Qt.Key.Key_Return)
        else:
            QTimer.singleShot(20, _press_enter)

    QTimer.singleShot(30, _press_enter)
    result = ask_yes_no(None, "Proceed with destructive action?")
    assert result is False
    assert seen_default == [QMessageBox.StandardButton.No]


def test_no_message_box_defaults_to_yes() -> None:
    """Enter must never pick Yes: a Yes button is an action, so the default is No or Cancel."""
    src_root = Path(__file__).resolve().parents[1] / "src"
    offenders = [
        f"{py_file.relative_to(src_root.parent)}:{node.lineno}"
        for py_file in sorted(src_root.rglob("*.py"))
        for node in ast.walk(ast.parse(py_file.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "setDefaultButton"
        and any(
            ast.unparse(arg).endswith(("StandardButton.Yes", "StandardButton.Ok"))
            for arg in [*node.args, *(kw.value for kw in node.keywords)]
        )
    ]
    assert not offenders, f"setDefaultButton(Yes/Ok): {offenders}"


def test_enter_on_delete_unverified_saves_deletes_nothing(monkeypatch) -> None:
    from types import SimpleNamespace

    from home2play import ui_maintenance

    QApplication.instance() or QApplication([])
    cand = SimpleNamespace(
        path=Path("/nowhere/prefix"), label="Some game", review_only=False,
        has_saves=True, saves_verified_migrated=False, size_bytes=1,
    )
    win = SimpleNamespace(_maint_checked={cand.path: True})
    deleted: list[object] = []
    monkeypatch.setattr(ui_maintenance, "_is_wine_game_running", lambda: False)
    monkeypatch.setattr(ui_maintenance, "_visible_maint_candidates", lambda _win: [cand])
    monkeypatch.setattr(ui_maintenance, "_dialog_parent", lambda _win: None)
    monkeypatch.setattr(ui_maintenance, "_run_maint_delete", lambda *args, **kwargs: deleted.append(args))

    def press_enter(box: QMessageBox) -> int:
        box.defaultButton().click()  # what Enter does
        return 0

    monkeypatch.setattr(QMessageBox, "exec", press_enter)
    ui_maintenance.maint_delete_selected(win)
    assert deleted == []
