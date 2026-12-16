"""Headless tests for the live-summary confirmation pattern in UninstallDialog and RemoveAllDialog."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication, QDialogButtonBox

from home2play import remove_all as ra
from home2play import uninstall as un
from home2play.standalone import StandaloneGame
from home2play.ui_dialogs.remove_all_dialog import RemoveAllDialog
from home2play.ui_dialogs.uninstall_dialog import UninstallDialog


def _fake_game(tmp_path: Path) -> StandaloneGame:
    return StandaloneGame(
        name="Neon Drift",
        game_dir=tmp_path / "game",
        exe_path=tmp_path / "game" / "game.exe",
        prefix_dir=tmp_path / "prefix",
        proton_name="GE-Proton",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=tmp_path / "launch.sh",
        desktop_file=tmp_path / "game.desktop",
    )


def _cleanup(app: QApplication, dlg: object) -> None:
    dlg.deleteLater()  # type: ignore[attr-defined]
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def test_uninstall_dialog_summary_updates_and_cancel_is_default(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    plan = un.UninstallPlan(
        game=_fake_game(tmp_path),
        items=[
            un.UninstallItem(un.GAME_FILES, [tmp_path / "game"], size_bytes=2 * 1024 * 1024, checked=True),
            un.UninstallItem(un.PREFIX, [tmp_path / "prefix"], size_bytes=1024 * 1024, checked=True),
            un.UninstallItem(un.SAVES, [tmp_path / "prefix"], checked=True, requires=un.PREFIX),
            un.UninstallItem(un.CACHE, [tmp_path / "cache"], size_bytes=512 * 1024, checked=False),
        ],
    )
    dlg = UninstallDialog(plan)
    try:
        assert dlg.width() <= 640 and dlg.height() <= 480
        assert dlg.removed_frame.objectName() == "Card"
        assert dlg.kept_frame.objectName() == "BannerOk"
        assert dlg.kept_tag.objectName() == "ChipOk"

        box = dlg.findChild(QDialogButtonBox)
        assert box is not None
        cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
        assert cancel is not None and cancel.isDefault()
        assert dlg.btn_uninstall.objectName() == "dangerBtn"
        assert not dlg.btn_uninstall.isDefault()

        initial_removed = dlg.removed_summary.text()
        initial_kept = dlg.kept_summary.text()

        # Unchecking SAVES while PREFIX/GAME_FILES are checked warns that no new backup is made.
        dlg.boxes[un.SAVES].setChecked(False)
        assert dlg.kept_frame.objectName() == "BannerWarn"
        assert dlg.kept_summary.text() != initial_kept

        # Unchecking GAME_FILES updates both "Will be removed" and "Will be kept".
        dlg.boxes[un.GAME_FILES].setChecked(False)
        assert dlg.removed_summary.text() != initial_removed

        # Unchecking PREFIX too means no game data/prefix is removed, so saves are safe again.
        dlg.boxes[un.PREFIX].setChecked(False)
        assert dlg.kept_frame.objectName() == "BannerOk"
    finally:
        _cleanup(app, dlg)


def test_remove_all_dialog_summary_updates_and_cancel_is_default(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    parts = [
        ra.RemovalPart(ra.RUNTIMES, [tmp_path / "proton"], default_on=True),
        ra.RemovalPart(ra.APP_DATA, [tmp_path / "data"], default_on=True),
        ra.RemovalPart(ra.SYSTEM_CHANGES, [], default_on=False),
    ]
    dlg = RemoveAllDialog(parts, games=3, kept=["custom.txt"])
    try:
        assert dlg.width() <= 640 and dlg.height() <= 480
        assert dlg.removed_frame.objectName() == "Card"
        assert dlg.kept_frame.objectName() == "BannerOk"
        assert dlg.kept_tag.objectName() == "ChipOk"

        box = dlg.findChild(QDialogButtonBox)
        assert box is not None
        cancel = box.button(QDialogButtonBox.StandardButton.Cancel)
        assert cancel is not None and cancel.isDefault()
        assert dlg._ok.objectName() == "dangerBtn"
        assert not dlg._ok.isDefault()

        initial_removed = dlg.removed_summary.text()
        initial_kept = dlg.kept_summary.text()

        dlg._boxes[0][0].setChecked(False)
        assert dlg.removed_summary.text() != initial_removed
        assert dlg.kept_summary.text() != initial_kept

        dlg._boxes[1][0].setChecked(False)
        assert not dlg._ok.isEnabled()
    finally:
        _cleanup(app, dlg)
