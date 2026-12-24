"""Settings, runtimes, maintenance, updates and recovery flow mixin for MainWindow."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, cast

from PySide6.QtCore import QSettings, Qt, QThread
from PySide6.QtWidgets import QApplication, QComboBox, QFormLayout, QLabel, QMessageBox, QProgressDialog, QWidget

from . import __app_name__, __version__
from .app_updater import AppUpdateInfo
from .i18n import tr
from .modes import ModeEnv
from .runtime_manager import (
    fix_bwrap_userns,
    get_umu_run_path,
    list_default_proton_dirs,
    official_mangohud_installed,
    optiscaler_downloaded,
)
from .steam_paths import SteamPaths, find_steam_root, is_gamescope_session
from .theme import ThemeMode, apply_theme
from .ui_cards import PlainMessageBox, _dialog_parent, ask_yes_no
from .ui_dialogs import bulk_proton_dialog
from .ui_maintenance import build_maintenance_page, refresh_maintenance_health
from .ui_workers import AppUpdateDownloadWorker, PkexecWorker, RuntimeUpdateWorker, SteamOpWorker
from .vdf_queue import VdfEditQueue

if TYPE_CHECKING:
    from .ui import MainWindow


class SettingsFlow:
    """Settings, runtimes, maintenance, app updates and recovery methods for MainWindow."""

    if TYPE_CHECKING:
        steam_account_combo: QComboBox
        _settings_system_form: QFormLayout
        paths: SteamPaths | None
        settings: QSettings
        theme_combo: QComboBox
        lang_combo: QComboBox
        app: QApplication
        _closed: bool
        _closing_pending: bool
        status_label: QLabel
        _vdf_queue: VdfEditQueue
        _relaunch_after_close: Path | None
        _skip_vdf_close_prompt: bool

        @property
        def mode_env(self) -> ModeEnv: ...
        @property
        def _steam_busy(self) -> bool: ...
        def _redetect_steam(self) -> None: ...
        def notify(self, text: str, level: str = "success") -> None: ...
        def _track_worker(self, worker: QThread) -> None: ...
        def _begin_busy(self, scope: str = "global") -> None: ...
        def _end_busy(self, scope: str = "global") -> None: ...
        def _refresh_shortcuts(
            self, *, on_done: Callable[[], None] | None = None, refresh_libraries: bool = True,
        ) -> None: ...
        def _apply_vdf_queue(self, on_done: Callable[[bool], None] | None = None) -> None: ...
        def _on_background_failed(self, err: str) -> None: ...
        def close(self) -> bool: ...

    def _build_settings_page(self) -> QWidget:
        from .ui_pages import build_settings_page

        return build_settings_page(cast("MainWindow", self))

    def _remove_everything(self) -> None:
        from .ui_system import remove_everything

        return remove_everything(cast("MainWindow", self))

    def _set_steamgriddb_key(self) -> None:
        from .ui_system import set_steamgriddb_key

        return set_steamgriddb_key(cast("MainWindow", self))

    def _export_settings(self) -> None:
        from .ui_system import export_settings_file

        return export_settings_file(cast("MainWindow", self))

    def _import_settings(self) -> None:
        from .ui_system import import_settings_file

        return import_settings_file(cast("MainWindow", self))

    def _copy_diagnostics(self) -> None:
        from .ui_system import copy_diagnostics

        return copy_diagnostics(cast("MainWindow", self))

    def _refresh_steam_account_selector(self) -> None:
        """Populate and show the Steam account selector when multiple accounts exist in userdata/."""
        if not hasattr(self, "steam_account_combo"):
            return
        from .steam_paths import list_steam_accounts

        root = self.paths.steam_root if self.paths is not None else find_steam_root()
        accounts = list_steam_accounts(root) if root is not None else []
        show = len(accounts) > 1
        self._settings_system_form.setRowVisible(self.steam_account_combo, show)
        if not show:
            return
        saved_uid = str(self.settings.value("steam/user_id", "") or "").strip()
        combo = self.steam_account_combo
        combo.blockSignals(True)
        try:
            combo.clear()
            combo.addItem(tr("settings.steam_account_auto"), "")
            selected_idx = 0
            for idx, acct in enumerate(accounts, start=1):
                combo.addItem(acct.display_label, acct.user_id)
                if acct.user_id == saved_uid:
                    selected_idx = idx
            combo.setCurrentIndex(selected_idx)
        finally:
            combo.blockSignals(False)

    def _on_steam_account_changed(self, index: int) -> None:
        if not hasattr(self, "steam_account_combo") or index < 0:
            return
        uid = str(self.steam_account_combo.itemData(index) or "").strip()
        if str(self.settings.value("steam/user_id", "") or "").strip() == uid:
            return
        self.settings.setValue("steam/user_id", uid)
        self._redetect_steam()

    def _build_maintenance_page(self) -> QWidget:
        return build_maintenance_page(cast("MainWindow", self))

    def _refresh_maintenance_health(self) -> None:
        refresh_maintenance_health(cast("MainWindow", self))

    def _apply_saved_theme(self) -> None:
        saved = str(self.settings.value("theme", "auto"))
        idx = self.theme_combo.findData(saved)
        if idx >= 0:
            self.theme_combo.setCurrentIndex(idx)
        mode: ThemeMode = cast(ThemeMode, saved) if saved in ("auto", "dark", "light") else "auto"
        apply_theme(self.app, mode)
        self.app.styleHints().colorSchemeChanged.connect(self._on_system_scheme_changed)

    def _on_system_scheme_changed(self, *_args: object) -> None:
        """Follow the system light/dark switch live, but only while the theme is set to Auto."""
        if self._closed:
            return  # a closed window must not keep restyling the whole application
        if str(self.theme_combo.currentData() or "auto") == "auto":
            apply_theme(self.app, "auto")

    def _on_theme_changed(self) -> None:
        mode = self.theme_combo.currentData()
        self.settings.setValue("theme", mode)
        apply_theme(self.app, mode)

    def _on_language_changed(self) -> None:
        code = str(self.lang_combo.currentData() or "auto")
        self.settings.setValue("language", code)
        self.notify(tr("lang.changed", name=self.lang_combo.currentText()), "info")

    def _show_about_dialog(self) -> None:
        QMessageBox.about(
            cast("MainWindow", self),
            tr("about.title", app=__app_name__),
            tr("about.body", app=__app_name__, version=__version__),
        )

    def _run_pkexec(
        self,
        fn: Callable[[], tuple[bool, str]],
        *,
        on_result: Callable[[bool, str], None] | None = None,
        on_error: Callable[[str], None] | None = None,
    ) -> PkexecWorker:
        """Run a privileged pkexec operation in a tracked PkexecWorker."""
        worker = PkexecWorker(fn)
        self._track_worker(worker)
        if on_result is not None:
            worker.finished_result.connect(on_result)
        if on_error is not None:
            worker.failed.connect(on_error)
        worker.start()
        return worker

    def _show_bwrap_warning_dialog(self, bwrap_warn: str) -> None:
        box = QMessageBox(cast("MainWindow", self))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(__app_name__)
        box.setText(tr("runtime.bwrap_warning", msg=bwrap_warn))
        fix_btn = box.addButton(tr("runtime.bwrap_fix_btn"), QMessageBox.ButtonRole.AcceptRole)
        box.addButton(QMessageBox.StandardButton.Ok)
        box.exec()
        if box.clickedButton() is fix_btn:
            if not ask_yes_no(_dialog_parent(cast("MainWindow", self)), tr("runtime.bwrap_fix_confirm")):
                return
            self.status_label.setText(tr("runtime.bwrap_fix_btn"))

            def _on_fix_done(ok: bool, out: str) -> None:
                self.status_label.setText(tr("status.ready"))
                if self._closing_pending:
                    return
                if ok:
                    self.notify(tr("runtime.bwrap_fix_done"), "success")
                else:
                    PlainMessageBox.warning(
                        _dialog_parent(cast("MainWindow", self)), __app_name__, tr("runtime.bwrap_fix_error", err=out)
                    )

            def _on_fix_err(err: str) -> None:
                self.status_label.setText(tr("status.ready"))
                if not self._closing_pending:
                    PlainMessageBox.warning(
                        _dialog_parent(cast("MainWindow", self)), __app_name__, tr("runtime.bwrap_fix_error", err=err)
                    )

            self._run_pkexec(
                lambda: fix_bwrap_userns(confirmed=True),
                on_result=_on_fix_done,
                on_error=_on_fix_err,
            )

    def _runtime_components_for_update_all(self) -> tuple[str, ...]:
        """What "Update all" touches: what is already installed, plus umu-run and UMU-Proton when only
        Standalone mode exists.
        Never what the system does not use (SteamOS)."""
        env = self.mode_env
        wanted: list[str] = []
        if get_umu_run_path().is_file() or not env.steam:
            wanted.append("umu")
        if list_default_proton_dirs() or not env.steam:
            wanted.append("umu_proton")
        if official_mangohud_installed():
            wanted.append("mangohud")
        if optiscaler_downloaded():
            wanted.append("optiscaler")
        return tuple(c for c in wanted if not env.component_note(c))

    def _update_runtimes(
        self,
        components: tuple[str, ...] | None = None,
        *,
        on_finished: Callable[[str, bool], None] | None = None,
    ) -> None:
        """Install/update one runtime component (a Runtimes card) or everything in use.

        With on_finished(message, ok) (the Updates card): no result box; it runs after the
        follow-up offers (Proton/OptiScaler for the games), so the caller can go on.
        """
        if self._steam_busy:
            return
        comps = components if components is not None else self._runtime_components_for_update_all()
        if not comps:
            PlainMessageBox.information(
                _dialog_parent(cast("MainWindow", self)), __app_name__, tr("runtimes.nothing_to_update")
            )
            return
        scope = "library" if any("proton" in c.lower() for c in comps) else "updates"
        self._begin_busy(scope)
        self.status_label.setText(tr("runtime.checking"))
        worker = RuntimeUpdateWorker(self.paths, comps)
        self._track_worker(worker)
        worker.status.connect(self.status_label.setText)

        def _ok(msg: str, bwrap_warn: str) -> None:
            self._end_busy(scope)
            self.status_label.setText(msg)
            if self._closing_pending:
                return
            self._refresh_maintenance_health()
            self._refresh_shortcuts()
            if bwrap_warn:
                self._show_bwrap_warning_dialog(bwrap_warn)
            if on_finished is None:
                self.notify(msg, "success")
                from .ui_updates import recheck_if_shown

                recheck_if_shown(cast("MainWindow", self))
            updated_proton = getattr(worker, "updated_proton", "")
            updated_optiscaler = getattr(worker, "updated_optiscaler", "")
            done = (lambda: on_finished(msg, True)) if on_finished is not None else None
            if any(isinstance(value, str) and value for value in (updated_proton, updated_optiscaler)):
                self._offer_runtime_game_update(
                    updated_proton if isinstance(updated_proton, str) else "",
                    optiscaler=updated_optiscaler if isinstance(updated_optiscaler, str) else "",
                    on_done=done,
                )
            elif done is not None:
                done()

        def _err(err: str) -> None:
            self._end_busy(scope)
            msg = tr("runtime.error", err=err)
            self.status_label.setText(msg)
            if self._closing_pending:
                return
            if on_finished is not None:
                on_finished(msg, False)
            else:
                PlainMessageBox.critical(_dialog_parent(cast("MainWindow", self)), __app_name__, msg)

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_err)
        worker.start()

    def _offer_runtime_game_update(
        self, proton: str = "", *, optiscaler: str = "", on_done: Callable[[], None] | None = None,
    ) -> None:
        """Open the bulk Proton/OptiScaler dialogs only when a game is left behind (pinned to an older
        Proton, or holding an older OptiScaler copy), then review old versions; on_done runs after
        the last of these (whatever the answers)."""
        def _review_old_versions() -> None:
            if proton and not self._closing_pending:
                from .ui_maintenance import offer_maintenance_review

                offer_maintenance_review(cast("MainWindow", self), "runtimes")
            if on_done is not None and not self._closing_pending:
                on_done()

        def _offer_optiscaler() -> None:
            if self._closing_pending:
                return
            if optiscaler:
                from .ui_dialogs.optiscaler_bulk_dialog import bulk_optiscaler_dialog

                bulk_optiscaler_dialog(
                    cast("MainWindow", self),
                    target_version=optiscaler,
                    on_close=_review_old_versions,
                    quiet_if_current=True,
                )
            else:
                _review_old_versions()

        if self._closing_pending:
            return
        if proton:
            bulk_proton_dialog(
                cast("MainWindow", self), preferred_tool=proton, on_close=_offer_optiscaler, only_if_pinned=True
            )
        else:
            _offer_optiscaler()

    def _download_app_update(
        self, info: AppUpdateInfo, on_done: Callable[[Path | None, str], None],
    ) -> None:
        """Download, verify and swap in the new AppImage with a progress box; then
        on_done(new_path, "") or on_done(None, error). The running copy keeps working until restart."""
        self._begin_busy("updates")
        prog_dlg = QProgressDialog(
            tr("app_update.downloading", latest=info.latest_version),
            tr("install.btn_cancel"),
            0,
            100,
            cast("MainWindow", self),
        )
        prog_dlg.setWindowTitle(__app_name__)
        prog_dlg.setWindowModality(Qt.WindowModality.WindowModal)
        prog_dlg.setAutoClose(False)
        prog_dlg.setAutoReset(False)
        prog_dlg.setValue(0)
        prog_dlg.show()
        worker = AppUpdateDownloadWorker(info)
        self._track_worker(worker)
        worker.progress.connect(prog_dlg.setValue)
        prog_dlg.canceled.connect(worker.cancel)

        def _finish(path: Path | None, err: str) -> None:
            self._end_busy("updates")
            prog_dlg.close()
            prog_dlg.deleteLater()
            if not self._closing_pending:
                on_done(path, err)

        def _cancelled() -> None:
            self.status_label.setText(tr("install.cancelled"))
            _finish(None, "")

        worker.finished_ok.connect(lambda path: _finish(path, ""))
        worker.cancelled.connect(_cancelled)
        worker.failed.connect(lambda err: _finish(None, err))
        worker.start()

    def _after_app_update(self, info: AppUpdateInfo, updated_path: Path, summary: str) -> None:
        """The new AppImage is in place: offer the restart (Gaming Mode: reopen from Steam)."""
        pending = self._vdf_queue.pending_count() if self.paths is not None else 0
        if is_gamescope_session():
            msg = tr("app_update.done_gamescope", latest=info.latest_version)
            if pending:
                msg += "\n\n" + tr("app_update.pending_kept", count=pending)
            self.status_label.setText(msg.splitlines()[0])
            PlainMessageBox.information(
                _dialog_parent(cast("MainWindow", self)), __app_name__, f"{summary}\n\n{msg}".strip()
            )
        elif pending:
            self._ask_update_with_pending_edits(pending, updated_path, summary=summary)
        else:
            text = f"{summary}\n\n{tr('app_update.done_relaunch', latest=info.latest_version)}".strip()
            if ask_yes_no(_dialog_parent(cast("MainWindow", self)), text):
                self._restart_updated_appimage(updated_path)

    def _restart_updated_appimage(self, updated_path: Path) -> None:
        if self._closed:
            return
        self._relaunch_after_close = updated_path
        self._skip_vdf_close_prompt = True
        self.close()

    def _ask_update_with_pending_edits(
        self, pending: int, updated_path: Path, *, summary: str = "",
    ) -> None:
        """Before restarting into the new version, offer to send the queued edits to Steam."""
        box = QMessageBox(cast("MainWindow", self))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(__app_name__)
        box.setText(f"{summary}\n\n{tr('app_update.pending_prompt', count=pending)}".strip())
        btn_apply = box.addButton(tr("app_update.btn_apply_update"), QMessageBox.ButtonRole.AcceptRole)
        btn_update = box.addButton(tr("app_update.btn_update_only"), QMessageBox.ButtonRole.DestructiveRole)
        box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(btn_apply)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()

        def _restart() -> None:
            if self._closing_pending:
                return
            self._restart_updated_appimage(updated_path)

        if clicked == btn_apply:
            self._apply_vdf_queue(on_done=lambda ok: _restart() if ok else None)
        elif clicked == btn_update:
            _restart()

    def _report_interrupted_moves(self) -> None:
        """A game move that did not finish (app closed, power lost): say where its files are."""
        from .operations import journal_dir, reconcile_operations
        from .relocate import interrupted_moves

        if any(
            any(journal_dir(kind).glob("*.json"))
            for kind in ("install", "cleanup", "save_restore", "runtime_publish", "lan_transfer", "extract")
        ):
            self._begin_busy()
            worker = SteamOpWorker(reconcile_operations)
            self._track_worker(worker)

            def _recovered(result: object) -> None:
                if self._closing_pending or self._closed or not isinstance(result, tuple):
                    return
                count, pending = result
                if count:
                    self.notify(tr("maint.recovered", count=count), "info")
                    self._refresh_shortcuts()
                for journal in pending:
                    self.notify(tr("maint.recovery_pending", path=str(journal)), "warning")

            worker.finished_ok.connect(_recovered)
            worker.failed.connect(self._on_background_failed)
            worker.finished.connect(lambda: self._end_busy())
            worker.start()

        try:
            moves = interrupted_moves()
        except Exception as exc:  # only a hint
            logging.warning("Could not check interrupted moves: %s", exc)
            return
        for move in moves:
            msg = tr(
                "relocate.interrupted", name=move.name or "?", step=move.step,
                old=str(move.old_dir), new=str(move.new_dir), journal=str(move.journal),
            )
            logging.warning("%s", msg)
            if not self._closing_pending:
                self.notify(msg, "warning")

        from .adopt import interrupted_adoptions

        try:
            adoptions = interrupted_adoptions()
        except Exception as exc:
            logging.warning("Could not check interrupted adoptions: %s", exc)
            return
        for item in adoptions:
            msg = tr(
                "adopt.interrupted",
                name=item.name or "?",
                step=item.step,
                dst=str(item.game_dir),
                journal=str(item.journal),
            )
            logging.warning("%s", msg)
            if not self._closing_pending:
                self.notify(msg, "warning")
