"""Direct characterization tests for home2play.ui_flow_saves (SavesFlow mixin)."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QSettings, QThread
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QWidget

from home2play import ui_flow_saves
from home2play.standalone import StandaloneGame
from home2play.ui_dialogs.save_sync_dialog import AUTO_SNAPSHOT_KEY
from home2play.ui_flow_saves import SavesFlow


class _DummySavesHost(SavesFlow, QWidget):
    def __init__(self, settings: QSettings) -> None:
        super().__init__()
        self.settings = settings
        self.paths = None
        self._closing_pending = False
        self.status_label = QLabel(self)
        self.busy_calls: list[tuple[str, str]] = []
        self.tracked_workers: list[QThread] = []
        self.refresh_count = 0

    def _begin_busy(self, scope: str = "global") -> None:
        self.busy_calls.append(("begin", scope))

    def _end_busy(self, scope: str = "global") -> None:
        self.busy_calls.append(("end", scope))

    def _track_worker(self, worker: QThread) -> None:
        self.tracked_workers.append(worker)

    def _refresh_saves_list(self) -> None:
        self.refresh_count += 1


def _wait_workers(app: QApplication, host: _DummySavesHost) -> None:
    for worker in list(host.tracked_workers):
        assert worker.wait(3000)
    app.processEvents()


def test_is_auto_snapshot_enabled_reads_setting(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    host = _DummySavesHost(settings)
    try:
        assert host._is_auto_snapshot_enabled() is True
        settings.setValue(AUTO_SNAPSHOT_KEY, False)
        assert host._is_auto_snapshot_enabled() is False
        settings.setValue(AUTO_SNAPSHOT_KEY, True)
        assert host._is_auto_snapshot_enabled() is True
    finally:
        host.close()
        app.processEvents()


def test_make_pre_snapshot_fn_respects_setting_and_force(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    settings.setValue(AUTO_SNAPSHOT_KEY, False)
    host = _DummySavesHost(settings)
    pfx = tmp_path / "pfx"
    pfx.mkdir()
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    game = StandaloneGame(
        name="Alpha",
        game_dir=game_dir,
        exe_path=game_dir / "alpha.exe",
        prefix_dir=pfx,
        proton_name="",
        winedlloverrides="",
        launch_options="",
        desktop_file=None,
        launch_script=game_dir / "launch.sh",
        uid="uid-alpha",
        steam_appid=12345,
    )
    snap_out = tmp_path / "snap.tar.gz"
    try:
        with mock.patch.object(ui_flow_saves, "auto_snapshot", return_value=snap_out) as mock_snap:
            fn_disabled = host._make_pre_snapshot_fn(force=False, game=game)
            assert fn_disabled(pfx, "Alpha", "before-patch", "pre") is None
            mock_snap.assert_not_called()

            fn_forced = host._make_pre_snapshot_fn(force=True, game=game)
            assert fn_forced(pfx, "Alpha", "before-uninstall", "pre") == snap_out
            mock_snap.assert_called_once()
            _, kwargs = mock_snap.call_args
            assert kwargs["manual"] is True
            assert kwargs["game_dir"] == game_dir
            assert kwargs["steam_appid"] == 12345

            # Missing prefix and no game_dir skips snapshot even when forced.
            mock_snap.reset_mock()
            fn_missing = host._make_pre_snapshot_fn(force=True, game=None)
            assert fn_missing(tmp_path / "no-pfx", "Ghost", "reason", "pre") is None
            mock_snap.assert_not_called()
    finally:
        host.close()
        app.processEvents()


def test_auto_snapshot_if_enabled_swallows_errors_and_honors_flag(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    host = _DummySavesHost(settings)
    pfx = tmp_path / "pfx"
    pfx.mkdir()
    try:
        with (
            mock.patch.object(ui_flow_saves, "open_settings", return_value=settings),
            mock.patch.object(ui_flow_saves, "auto_snapshot", side_effect=OSError("disk error")) as mock_snap,
            caplog.at_level(logging.WARNING),
        ):
            assert host._auto_snapshot_if_enabled(pfx, "Demo", "pre-op", enabled=False) is None
            mock_snap.assert_not_called()

            assert host._auto_snapshot_if_enabled(tmp_path / "missing", "Demo", "pre-op", enabled=True) is None
            mock_snap.assert_not_called()

            assert host._auto_snapshot_if_enabled(pfx, "Demo", "pre-op", enabled=True) is None
            mock_snap.assert_called_once()
            assert "Pre-operation save snapshot failed for Demo (pre-op)" in caplog.text
    finally:
        host.close()
        app.processEvents()


def test_offer_imported_backup_cleanup_paths(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    host = _DummySavesHost(settings)
    backup = tmp_path / "old-backup.zip"
    backup.write_bytes(b"zip")
    try:
        # 1) User declines -> no worker launched.
        with mock.patch.object(ui_flow_saves.PlainMessageBox, "question", return_value=QMessageBox.StandardButton.No):
            host._offer_imported_backup_cleanup(backup, remove=lambda: True)
        assert host.tracked_workers == []

        # 2) User confirms and removal succeeds -> refreshes saves and updates status label.
        with (
            mock.patch.object(ui_flow_saves.PlainMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            mock.patch.object(ui_flow_saves, "_is_wine_game_running", return_value=False),
            mock.patch.object(ui_flow_saves.PlainMessageBox, "warning") as warn,
        ):
            host._offer_imported_backup_cleanup(backup, remove=lambda: True)
            _wait_workers(app, host)
        assert host.refresh_count == 1
        assert backup.name in host.status_label.text()
        warn.assert_not_called()

        # 3) User confirms, remove() returns False -> warning shown.
        with (
            mock.patch.object(ui_flow_saves.PlainMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            mock.patch.object(ui_flow_saves, "_is_wine_game_running", return_value=False),
            mock.patch.object(ui_flow_saves.PlainMessageBox, "warning") as warn,
        ):
            host._offer_imported_backup_cleanup(backup, remove=lambda: False)
            _wait_workers(app, host)
        assert host.refresh_count == 2
        warn.assert_called_once()

        # 4) Wine game running -> worker fails and warning is shown (unless closing).
        with (
            mock.patch.object(ui_flow_saves.PlainMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            mock.patch.object(ui_flow_saves, "_is_wine_game_running", return_value=True),
            mock.patch.object(ui_flow_saves.PlainMessageBox, "warning") as warn,
        ):
            host._offer_imported_backup_cleanup(backup, remove=lambda: True)
            _wait_workers(app, host)
        warn.assert_called_once()

        # 5) Closing pending suppresses late UI updates/warnings.
        host._closing_pending = True
        with (
            mock.patch.object(ui_flow_saves.PlainMessageBox, "question", return_value=QMessageBox.StandardButton.Yes),
            mock.patch.object(ui_flow_saves, "_is_wine_game_running", return_value=True),
            mock.patch.object(ui_flow_saves.PlainMessageBox, "warning") as warn,
        ):
            host._offer_imported_backup_cleanup(backup, remove=lambda: True)
            _wait_workers(app, host)
        warn.assert_not_called()
        assert host.refresh_count == 2
    finally:
        host.close()
        app.processEvents()
