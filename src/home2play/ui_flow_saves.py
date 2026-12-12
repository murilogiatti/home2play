"""Saves & Backup/Sync flow mixin for MainWindow."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QSettings, QThread
from PySide6.QtWidgets import QLabel, QMessageBox, QWidget

from . import __app_name__
from .app_paths import open_settings
from .i18n import tr
from .save_sync import auto_snapshot
from .standalone import StandaloneGame
from .steam_paths import SteamPaths
from .ui_cards import PlainMessageBox, _dialog_parent, _is_wine_game_running, _setting_bool
from .ui_dialogs import open_save_sync_dialog
from .ui_dialogs.save_sync_dialog import (
    AUTO_SNAPSHOT_KEY,
    build_saves_page,
    refresh_saves_page,
    snapshot_keep,
    update_saves_action_states,
)
from .ui_workers import SteamOpWorker

if TYPE_CHECKING:
    from .ui import MainWindow


class SavesFlow:
    """Backup, restore, folder sync, LAN sync and snapshot methods for MainWindow."""

    if TYPE_CHECKING:
        settings: QSettings
        paths: SteamPaths | None
        _closing_pending: bool
        status_label: QLabel

        def _begin_busy(self, scope: str = "global") -> None: ...
        def _end_busy(self, scope: str = "global") -> None: ...
        def _track_worker(self, worker: QThread) -> None: ...

    def _build_saves_page(self) -> QWidget:
        return build_saves_page(cast("MainWindow", self))

    def _update_saves_action_states(self) -> None:
        update_saves_action_states(cast("MainWindow", self))

    def _refresh_saves_list(self) -> None:
        refresh_saves_page(cast("MainWindow", self))

    def _open_save_sync_dialog(self) -> None:
        open_save_sync_dialog(cast("MainWindow", self))

    def _is_auto_snapshot_enabled(self) -> bool:
        """Read safety/auto_snapshot on the main thread."""
        return _setting_bool(self.settings, AUTO_SNAPSHOT_KEY, True)

    def _make_pre_snapshot_fn(
        self, force: bool = False, *, game: StandaloneGame | None = None,
    ) -> Callable[[Path, str, str, str], Path | None]:
        """Capture the snapshot settings on the main thread for worker threads.

        force=True snapshots even when automatic snapshots are off (uninstall, adopt, move).
        """
        enabled = force or self._is_auto_snapshot_enabled()
        keep = snapshot_keep(self.settings)
        game_dir = game.game_dir if game is not None else None
        steam_appid = game.steam_appid if game is not None else None

        def _snap(
            prefix_dir: Path,
            game_name: str,
            reason: str,
            key_prefix: str = "snap",
        ) -> Path | None:
            if not enabled or (game_dir is None and not prefix_dir.is_dir()):
                return None
            return auto_snapshot(
                prefix_dir, game_name, reason, key_prefix, keep=keep, game_dir=game_dir, steam_appid=steam_appid,
                manual=force,  # uninstall, adopt and move snapshot even when this game's snapshots are off
            )

        return _snap

    def _auto_snapshot_if_enabled(
        self,
        prefix_dir: Path,
        game_name: str,
        reason: str,
        key_prefix: str = "snap",
        enabled: bool | None = None,
        *,
        game_dir: Path | None = None,
        steam_appid: int | None = None,
    ) -> Path | None:
        """Best-effort pre-operation save snapshot when safety/auto_snapshot is enabled."""
        local_settings = open_settings(QSettings)
        if enabled is None:
            enabled = _setting_bool(local_settings, AUTO_SNAPSHOT_KEY, True)
        if not enabled or not prefix_dir.is_dir():
            return None
        try:
            return auto_snapshot(
                prefix_dir,
                game_name,
                reason,
                key_prefix,
                keep=snapshot_keep(local_settings),
                game_dir=game_dir,
                steam_appid=steam_appid,
            )
        except Exception as exc:
            logging.getLogger(__name__).warning(
                "Pre-operation save snapshot failed for %s (%s): %s",
                game_name,
                reason,
                exc,
            )
            return None

    def _offer_imported_backup_cleanup(
        self, backup: Path, *, remove: Callable[[], bool] | None = None,
    ) -> None:
        from .steam_prefixes import remove_imported_save_backup

        if PlainMessageBox.question(
            _dialog_parent(cast("MainWindow", self)),
            __app_name__,
            tr("restore.offer_remove_imported", path=str(backup)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        paths = self.paths

        def _remove() -> bool:
            if _is_wine_game_running():
                raise RuntimeError(tr("cleanup.wine_running"))
            return remove() if remove is not None else remove_imported_save_backup(paths, backup)

        def _done(removed: object) -> None:
            self._end_busy()
            if self._closing_pending:
                return
            self._refresh_saves_list()
            if removed is True:
                self.status_label.setText(tr("restore.imported_backup_removed", name=backup.name))
            else:
                PlainMessageBox.warning(
                    _dialog_parent(cast("MainWindow", self)), __app_name__, tr("restore.imported_backup_kept")
                )

        def _failed(err: str) -> None:
            self._end_busy()
            if not self._closing_pending:
                PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, err)

        self._begin_busy()
        worker = SteamOpWorker(_remove)
        self._track_worker(worker)
        worker.finished_ok.connect(_done)
        worker.failed.connect(_failed)
        worker.start()
