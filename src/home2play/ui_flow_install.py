"""Install / Add / Extract / Adopt flow mixin for MainWindow."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QSettings, Qt, QThread, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QBoxLayout,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QProgressDialog,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QWidget,
)

from . import __app_name__, classify
from .artwork import SteamMatch
from .fsutil import is_within
from .game_root import infer_game_root_from_exe
from .i18n import tr
from .launch_presets import active_flags, apply_presets, parse_presets, turned_off_defaults
from .library import (
    Library,
    discover_libraries,
    disks_without_library,
    ensure_library,
    internal_library_root,
    library_root_on_disk,
    list_unavailable_games,
)
from .modes import STANDALONE, STEAM, ModeEnv, feature_note
from .runtime_manager import get_umu_run_path, list_umu_proton_dirs
from .scanner import (
    DetectedGame,
    default_scan_folders,
    is_native_linux_exe,
    is_proton_exe,
    scan_all_games,
    scan_game_folder,
)
from .standalone import (
    StandaloneGame,
    find_existing_installs,
    get_games_dir,
    planned_game_dir,
    repaired_shortcut_start_dir,
)
from .steam_paths import SteamPaths
from .steam_vdf import ShortcutEntry
from .ui_cards import (
    STAGE_CHOICE,
    STAGE_FOLDER,
    STAGE_INSTALLER,
    PlainMessageBox,
    _dialog_parent,
    _pick_dir_async,
    _pick_file_async,
    _setting_bool,
    ask_yes_no,
    collect_log_for_clipboard,
    format_size_bytes,
)
from .ui_dialogs import open_scan_folders_dialog
from .ui_dialogs.adopt_wizard import open_adopt_wizard
from .ui_dialogs.save_sync_dialog import offer_existing_saves
from .ui_workers import (
    DirStatsWorker,
    ExtractWorker,
    PreviewWorker,
    ScanWorker,
    StandaloneInstallWorker,
    SteamOpWorker,
    SteamSearchWorker,
)
from .vdf_queue import BatchApplyResult, QueuedVdfEdit, VdfEditQueue

if TYPE_CHECKING:
    from .ui import MainWindow
    from .ui_kit import Collapsible, CurrentPageStack
    from .ui_storage import StorageLabel
    from .ui_sync_page import SyncPage


class InstallFlow:
    """Installer extraction, game detection, form population, adoption and installation."""

    if TYPE_CHECKING:
        settings: QSettings
        chk_installer_debug: QCheckBox
        paths: SteamPaths | None
        _steam_root_found: bool
        _smoke: bool
        _steamos: bool
        _closed: bool
        _closing_pending: bool
        _mount_search_roots: list[Path] | None
        _known_scan_disks: set[str]
        sync_page: SyncPage
        cleanup_space: StorageLabel
        install_space: StorageLabel
        library_space: StorageLabel
        add_library_combo: QComboBox
        unavailable_banner: QLabel
        btn_install: QPushButton
        chk_keep_in_place: QCheckBox
        _install_mode_chosen: bool
        btn_mode_steam: QPushButton
        btn_mode_standalone: QPushButton
        _install_mode_group: QButtonGroup
        install_mode_choices: QWidget
        mode_summary_row: QWidget
        lbl_mode_summary_title: QLabel
        lbl_mode_summary_desc: QLabel
        btn_change_mode: QPushButton
        _mode_expanded: bool
        _mode_divider: QWidget
        _options_divider: QWidget
        add_more_options: Collapsible
        install_stepper: QWidget
        _install_stepper_items: list[tuple[QLabel, QLabel]]
        lbl_install_mode: QLabel
        lbl_mode_note: QLabel
        btn_shortcut_menu: QCheckBox
        btn_shortcut_desktop: QCheckBox
        btn_shortcut_steam: QCheckBox
        _standalone_launchers: tuple[bool, ...]
        lbl_shortcuts_note: QLabel
        chk_restart: QCheckBox
        _add_launch_options: str
        _install_probe: int
        extract_src: QLineEdit
        _install_stage: str
        _install_gen: int
        _extract_src_ok: str
        _extract_src_dirty: bool
        install_choice_page: QWidget
        _install_mismatch_path: str
        _install_mismatch_target: str
        install_stack: CurrentPageStack
        btn_choice_installer: QPushButton
        btn_choice_folder: QPushButton
        btn_install_back: QPushButton
        btn_pick_folder: QPushButton
        lbl_install_stage: QLabel
        install_mismatch_box: QWidget
        lbl_install_mismatch: QLabel
        btn_install_mismatch: QPushButton
        install_source_card: QWidget
        install_run_box: QWidget
        install_run_buttons: QWidget
        install_add_page: QWidget
        install_list_box: QWidget
        install_preview_box: QWidget
        install_actions_box: QWidget
        _add_form: QFormLayout
        _steam_art_row: QHBoxLayout
        _add_run_form: QFormLayout
        _run_extra_rows: tuple[QWidget, ...]
        add_name: QLineEdit
        extract_details_box: QWidget
        btn_use_extracted: QPushButton
        status_label: QLabel
        _extract_worker: ExtractWorker | None
        extract_log: QTextEdit
        extract_progress: QProgressBar
        btn_cancel_extract: QPushButton
        _last_extracted_dir: Path | None
        lbl_scan_folders_count: QLabel
        btn_scan_folders: QPushButton
        _scan_worker: ScanWorker | None
        _initial_scan_pending: bool
        _all_detected_games: list[DetectedGame]
        _scan_game_keys: dict[Path, str]
        games_list: QTableWidget
        chk_show_other_programs: QCheckBox
        _detected_games: list[DetectedGame]
        btn_scan_classify: QPushButton
        btn_scan_ignore: QPushButton
        lbl_add_presets: QLabel
        steam_search_input: QLineEdit
        _auto_art_timer: QTimer
        _search_req_id: int
        add_exe_combo: QComboBox
        steam_match_combo: QComboBox
        preview_label: QLabel
        _match_install_timer: QTimer
        _preview_req_id: int
        _vdf_corrupt: bool
        vdf_error_banner: QLabel
        _standalone_games: list[StandaloneGame]
        btn_adopt_games: QPushButton
        _steam_shortcuts: list[ShortcutEntry]
        _vdf_queue: VdfEditQueue
        btn_remove_existing: QPushButton

        @property
        def mode_env(self) -> ModeEnv: ...
        @property
        def _steam_busy(self) -> bool: ...
        def notify(self, text: str, level: str = "success") -> None: ...
        def _show_page(self, idx: int) -> None: ...
        def _track_worker(self, worker: QThread) -> None: ...
        def _on_background_failed(self, err: str) -> None: ...
        def _begin_busy(self, scope: str = "global") -> None: ...
        def _end_busy(self, scope: str = "global") -> None: ...
        def _check_standalone_runtime_online(self, *, require_umu: bool = True) -> bool: ...
        def _switch_library_subview(self, idx: int) -> None: ...
        def _scope_busy(self, scope: str) -> bool: ...
        def _refresh_shortcuts(
            self, *, on_done: Callable[[], None] | None = None, refresh_libraries: bool = True,
        ) -> None: ...
        def _show_bwrap_warning_dialog(self, bwrap_warn: str) -> None: ...
        def _make_pre_snapshot_fn(
            self, force: bool = False, *, game: StandaloneGame | None = None,
        ) -> Callable[[Path, str, str, str], Path | None]: ...
        def enqueue_vdf_edit(self, edit: QueuedVdfEdit, *, trigger_watch: bool = True) -> bool: ...
        def should_queue_vdf_edits(self) -> bool: ...
        def _apply_vdf_queue(self, on_done: Callable[[bool], None] | None = None) -> None: ...
        def _check_steam_running_async(self, on_result: Callable[[bool], None]) -> None: ...
        def _confirm_close_steam_async(
            self,
            on_confirmed: Callable[[], None],
            on_cancelled: Callable[[], None] | None = None,
            parent: QWidget | None = None,
            alive_fn: Callable[[], bool] | None = None,
            prompt: str | None = None,
        ) -> None: ...
        def _uninstall_standalone_async(
            self,
            sa: StandaloneGame,
            *,
            steam_entry: ShortcutEntry | None = None,
            refresh_games: bool = False,
        ) -> None: ...
        def _remove_steam_shortcut_async(
            self,
            entry: ShortcutEntry,
            refresh_games: bool = False,
            done_msg: str = "",
            *,
            defer_on_cancel: bool = False,
            review: bool = True,
        ) -> None: ...
        def isVisible(self) -> bool: ...

    _INHERITED_LAUNCH_KEYS = frozenset({
        "mangohud",
        "mh_level",
        "mh_position",
        "local_shader_cache",
    })

    def _build_extract_page(self) -> QWidget:
        from .ui_pages import build_extract_page

        return build_extract_page(cast("MainWindow", self))

    def _build_add_page(self) -> QWidget:
        from .ui_pages import build_add_page

        return build_add_page(cast("MainWindow", self))

    def _notify_new_scan_disks(self, disks: dict[str, Path]) -> None:
        if self._smoke:
            return
        connected = disks.keys() - self._known_scan_disks
        self._known_scan_disks = set(disks)
        if not connected:
            return
        key = "scan_folders/notified_disks"
        notified = self._scan_folder_set(key)
        roots = self._enabled_scan_roots()
        new = {
            disk_key: disks[disk_key] for disk_key in sorted(connected - notified)
            if not any(is_within(disks[disk_key], root) for root in roots)
        }
        if new:
            self.settings.setValue(key, json.dumps(sorted(notified | new.keys())))
            self.settings.sync()
            notices = [tr("scan_folders.disk_notice", name=disk.name) for disk in new.values()]
            self._notify_scan_folders("\n".join(notices))

    def _notify_scan_folders(self, text: str) -> None:
        if self._closing_pending or self._closed:
            return
        win = cast("MainWindow", self)
        if _dialog_parent(win) is not self:
            QTimer.singleShot(250, win, lambda: self._notify_scan_folders(text))
            return
        self.notify(text, "info")

    def _refresh_libraries(self) -> None:
        """Rebuild the install-target library list and the absent-disk banner."""
        if not hasattr(self, "add_library_combo"):
            return
        try:
            libs = discover_libraries(self._mount_search_roots)
            disks = disks_without_library(self._mount_search_roots)
            unavailable = list_unavailable_games(libs)
        except Exception as exc:
            logging.warning("Library discovery failed: %s", exc)
            libs, disks, unavailable = [], [], []

        self._show_libraries(libs, disks, unavailable)

    def _show_libraries(
        self, libs: list[Library], disks: list[Path], unavailable: list[dict[str, str]],
    ) -> None:
        combo = self.add_library_combo
        wanted = str(self.settings.value("install/library", "") or "")
        combo.blockSignals(True)
        combo.clear()
        internal_root = internal_library_root()
        if not any(lib.internal and lib.available for lib in libs):
            combo.addItem(tr("add.library_internal", path=str(internal_root)), f"lib:{internal_root}")
        for lib in libs:
            if not lib.available:
                continue
            if lib.internal:
                text = tr("add.library_internal", path=str(lib.root))
            elif lib.unix_fs:
                text = tr("add.library_disk", label=lib.label, path=str(lib.root))
            else:
                text = tr("add.library_disk_nounix", label=lib.label, path=str(lib.root))
            combo.addItem(text, f"lib:{lib.root}")
        for mount in disks:
            combo.addItem(tr("add.library_create", label=mount.name, path=str(mount)), f"disk:{mount}")
        idx = combo.findData(wanted) if wanted else -1
        combo.setCurrentIndex(idx if idx >= 0 else 0)
        combo.blockSignals(False)

        targets = {internal_root: tr("storage.internal")}
        targets.update({lib.root: lib.label for lib in libs if lib.available and not lib.internal})
        for display in (self.install_space, self.library_space, self.sync_page.storage, self.cleanup_space):
            display.targets = targets
            display.refresh()

        if unavailable:
            names = ", ".join(f"{g['name']} ({g['library']})" for g in unavailable[:8])
            if len(unavailable) > 8:
                names += ", ..."
            self.unavailable_banner.setText(tr("library.unavailable_banner", count=len(unavailable), names=names))
            self.unavailable_banner.show()
        else:
            self.unavailable_banner.hide()

    def _remember_shortcut_choice(self, key: str, on: bool) -> None:
        """Remember a launcher box only when the user sets it (Standalone mode), not when Steam
        mode turns the boxes off."""
        if self._selected_install_mode() == STANDALONE:
            self.settings.setValue(key, on)

    def _remember_library_choice(self, _idx: int) -> None:
        data = self.add_library_combo.currentData()
        if isinstance(data, str) and data:
            self.settings.setValue("install/library", data)

    def _selected_library(self) -> tuple[bool, Library | None]:
        """Return (ok, library) for the install target; creates the library folder when needed."""
        data = str(self.add_library_combo.currentData() or "")
        kind, _, raw = data.partition(":")
        try:
            if kind == "disk" and raw:
                lib = ensure_library(library_root_on_disk(Path(raw)), label=Path(raw).name)
            elif kind == "lib" and raw:
                root = Path(raw)
                lib = ensure_library(root, internal=root == internal_library_root())
            else:
                lib = ensure_library(internal_library_root(), internal=True)
        except OSError as exc:
            PlainMessageBox.critical(
                _dialog_parent(cast("MainWindow", self)), __app_name__, tr("add.library_error", err=str(exc))
            )
            return False, None
        if kind == "disk":
            self.settings.setValue("install/library", f"lib:{lib.root}")
        if not lib.unix_fs:
            PlainMessageBox.warning(
                _dialog_parent(cast("MainWindow", self)),
                __app_name__,
                tr("add.library_nounix_warn", label=lib.label, fs=lib.fs_type or "?"),
            )
        return True, lib

    def _update_install_label(self) -> None:
        self.btn_install.setText(
            tr("install.btn_install_in_place") if self.chk_keep_in_place.isChecked() else tr("install.btn_install")
        )

    def _toggle_mode_choices(self) -> None:
        self._mode_expanded = not self._mode_expanded
        self._apply_install_mode_ui()

    def _on_install_mode_clicked(self) -> None:
        from .ui import INSTALL_MODE_KEY

        self._install_mode_chosen = True
        self.settings.setValue(INSTALL_MODE_KEY, self._selected_install_mode())  # the default next time

    def _selected_install_mode(self) -> str:
        return STEAM if self.btn_mode_steam.isChecked() else STANDALONE

    def _apply_install_mode_ui(self, follow_default: bool = False) -> None:
        """Enable only what the chosen mode uses and say why the rest is off.

        follow_default: Steam detection changed; pick the system's default mode unless the user chose one.
        """
        from .ui import INSTALL_MODE_KEY

        env = self.mode_env
        notes = {mode: env.mode_note(mode) for mode in (STEAM, STANDALONE)}
        for button, mode in ((self.btn_mode_steam, STEAM), (self.btn_mode_standalone, STANDALONE)):
            button.setEnabled(not notes[mode])
            button.setToolTip(notes[mode])
        available = [mode for mode, note in notes.items() if not note]
        only_mode = available[0] if len(available) == 1 else None
        self.lbl_install_mode.setVisible(only_mode is not None)
        self.lbl_install_mode.setText({
            STEAM: tr("mode.steam"),
            STANDALONE: __app_name__,
        }.get(only_mode or "", ""))
        if only_mode is None and not available:
            self.lbl_mode_note.setText("\n".join(notes.values()))
        checked = self._install_mode_group.checkedButton()
        last = str(self.settings.value(INSTALL_MODE_KEY, "") or "")
        preferred = last if last in (STEAM, STANDALONE) and not env.mode_note(last) else env.default_mode
        default_btn = self.btn_mode_steam if preferred == STEAM else self.btn_mode_standalone
        if (
            checked is None
            or not checked.isEnabled()
            or (follow_default and not self._install_mode_chosen and checked is not default_btn)
        ):
            default_btn.setChecked(True)
            if only_mode is not None or not available:
                self.mode_summary_row.setVisible(False)
                self.btn_change_mode.setVisible(False)
                self.install_mode_choices.setVisible(False)
                self.lbl_mode_note.setVisible(True)
            return  # toggled() calls back with the new mode
        mode = self._selected_install_mode()
        if available:
            self.lbl_mode_note.setText(tr("mode.desc_steam") if mode == STEAM else tr("mode.desc_standalone"))
        if only_mode is not None or not available:
            self.mode_summary_row.setVisible(False)
            self.btn_change_mode.setVisible(False)
            self.install_mode_choices.setVisible(False)
            self.lbl_install_mode.setVisible(only_mode is not None)
            self.lbl_mode_note.setVisible(True)
        else:
            is_default = mode == env.default_mode
            self.lbl_install_mode.setVisible(False)
            self.mode_summary_row.setVisible(True)
            self.btn_change_mode.setVisible(True)
            self.lbl_mode_summary_title.setText(
                tr("add.mode_summary_steam") if mode == STEAM else tr("add.mode_summary_standalone")
            )
            if is_default:
                desc = tr("add.mode_rec_steam") if mode == STEAM else tr("add.mode_rec_standalone")
            else:
                desc = tr("add.mode_alt_steam") if mode == STEAM else tr("add.mode_alt_standalone")
            self.lbl_mode_summary_desc.setText(desc)
            show_choices = self._mode_expanded or not is_default
            self.install_mode_choices.setVisible(show_choices)
            self.lbl_mode_note.setVisible(show_choices)
        shortcuts_note = feature_note("app_shortcuts", mode) or tr("mode.note_steam_shortcut_standalone")
        launchers = (self.btn_shortcut_menu, self.btn_shortcut_desktop)
        if mode == STEAM and self.btn_shortcut_menu.isEnabled():
            # Leaving Standalone: remember its launcher choice and show them off (Steam mode has none).
            self._standalone_launchers = tuple(b.isChecked() for b in launchers)
            for box in launchers:
                box.setChecked(False)
        elif mode == STANDALONE and not self.btn_shortcut_menu.isEnabled():
            for box, was_on in zip(launchers, self._standalone_launchers, strict=True):
                box.setChecked(was_on)
        for box in launchers:
            box.setEnabled(mode == STANDALONE)
        self.btn_shortcut_steam.setChecked(mode == STEAM)  # always disabled: the mode decides it
        self.lbl_shortcuts_note.setText(shortcuts_note)
        self.lbl_shortcuts_note.setVisible(bool(shortcuts_note))
        self.chk_restart.setEnabled(mode == STEAM)
        self.chk_restart.setVisible(mode == STEAM and self._install_stage != STAGE_INSTALLER)
        if feature_note("mangohud", mode) and active_flags(self._add_launch_options).count("mangohud"):
            try:  # Steam mode: Steam's own performance overlay replaces MangoHud
                self._add_launch_options = apply_presets(self._add_launch_options, mangohud=False)
            except ValueError:
                pass
        self._update_add_presets_summary()

    def _probe_install_source(
        self, inspect: Callable[[], object], ready: Callable[[object], None],
    ) -> None:
        self._install_probe += 1
        request = self._install_probe
        worker = SteamOpWorker(inspect)
        self._track_worker(worker)

        def _on_ready(result: object) -> None:
            if request == self._install_probe and not self._closing_pending and not self._closed:
                ready(result)

        worker.finished_ok.connect(_on_ready)
        worker.failed.connect(self._on_background_failed)
        worker.start()

    def _set_install_stage(self, stage: str) -> None:
        """Show the three cards (choice) or one of the two steps; both steps share one page."""
        if stage != self._install_stage and self._scope_busy("install"):
            return  # Cancel, the progress and the log stay on screen while an install runs
        self._install_stage = stage
        self._install_gen += 1  # any analysis still running was started for another screen
        self.install_mismatch_box.setVisible(False)
        if stage == STAGE_CHOICE:
            self.install_stack.setCurrentIndex(0)
            self.btn_choice_installer.setFocus()
            return
        installer = stage == STAGE_INSTALLER
        active_step = 0 if installer else 1
        for i, (num_lbl, text_lbl) in enumerate(self._install_stepper_items):
            num_lbl.setObjectName("StepNumOn" if i == active_step else "StepNum")
            text_lbl.setObjectName("H2" if i == active_step else "Sub")
            for w in (num_lbl, text_lbl):
                w.style().unpolish(w)
                w.style().polish(w)
        self.lbl_install_stage.setText(tr("install.stage_installer") if installer else tr("install.stage_folder"))
        # The installer step needs the source, the name and the library; the folder step the rest.
        self.install_source_card.setVisible(installer)
        self.install_run_box.setVisible(installer)
        self.install_run_buttons.setVisible(installer)
        work = self.install_add_page.parentWidget()
        work_lay = work.layout() if work is not None else None
        if isinstance(work_lay, QBoxLayout):
            work_lay.setStretchFactor(self.install_add_page, 0 if installer else 1)
        self.install_list_box.setVisible(not installer)
        self.install_preview_box.setVisible(not installer)
        self.install_actions_box.setVisible(not installer)
        self._add_form.setRowVisible(self.add_exe_combo, not installer)
        for widget in self._run_extra_rows:
            self._add_run_form.setRowVisible(widget, not installer)
        self._apply_install_mode_ui()
        self.install_stack.setCurrentIndex(1)
        self._install_focus_target().setFocus()

    def _install_focus_target(self) -> QWidget:
        if self._install_stage == STAGE_INSTALLER:
            return self.extract_src
        if self._install_stage == STAGE_FOLDER:
            return self.add_name
        return self.btn_choice_installer

    def _show_install_mismatch(self, path: Path, target: str) -> None:
        """The path fits the other step: say so and offer the switch; never switch silently."""
        self._install_mismatch_path = str(path)
        self._install_mismatch_target = target
        to_installer = target == STAGE_INSTALLER
        self.lbl_install_mismatch.setText(
            tr("install.mismatch_to_installer") if to_installer else tr("install.mismatch_to_folder")
        )
        self.btn_install_mismatch.setText(
            tr("install.mismatch_btn_installer") if to_installer else tr("install.mismatch_btn_folder")
        )
        self.install_mismatch_box.setVisible(True)
        self.btn_install_mismatch.setFocus()

    def _switch_stage_from_mismatch(self) -> None:
        path, target = self._install_mismatch_path, self._install_mismatch_target
        if not path:
            return
        self._set_install_stage(target)
        self._set_extract_source(path)

    def _open_install_cards(self) -> None:
        """"Install game" from the Library: start from the cards (unless an install is running)."""
        from .ui import PAGE_INSTALL

        self._set_install_stage(STAGE_CHOICE)
        self._show_page(PAGE_INSTALL)

    def _pick_game_folder(self) -> None:
        _pick_dir_async(
            cast("MainWindow", self),
            tr("install.pick_folder_title"),
            Path.home(),
            lambda path: self._set_extract_source(path) if path else None,
        )

    def _set_extract_source(self, path_str: str) -> None:
        from .ui import PAGE_INSTALL

        if self._scope_busy("install"):
            return  # an install is running: its screen must stay as it is
        path = Path(path_str)
        gen = self._install_gen

        def _inspect() -> tuple[classify.SourceInfo, bool, DetectedGame | None]:
            info = classify.classify_source(path)
            is_dir = path.is_dir()
            folder = path if is_dir else path.parent
            game = None if info.needs_install else scan_game_folder(folder)
            return info, is_dir, game

        def _ready(result: object) -> None:
            if not isinstance(result, tuple) or gen != self._install_gen:
                return  # the step changed while the path was being analysed
            info, is_dir, game = result
            if info.kind == classify.NATIVE_LINUX:
                self.extract_src.clear()
                self.extract_details_box.setVisible(False)
                self.btn_use_extracted.setEnabled(False)
                msg = tr("install.native_not_supported")
                self.status_label.setText(msg)
                PlainMessageBox.information(_dialog_parent(cast("MainWindow", self)), __app_name__, msg)
                return
            if info.kind == classify.ARCHIVE:
                from .extractor import is_supported_game_archive

                if not is_supported_game_archive(path):
                    self.extract_src.clear()
                    self.extract_details_box.setVisible(False)
                    self.btn_use_extracted.setEnabled(False)
                    msg = tr("install.archive_extract_first")
                    self.status_label.setText(msg)
                    self.notify(msg, "info")
                    return
                if self._install_stage == STAGE_CHOICE:
                    self._set_install_stage(STAGE_INSTALLER)
                elif self._install_stage != STAGE_INSTALLER:
                    self._show_install_mismatch(path, STAGE_INSTALLER)
                    return
                self.install_mismatch_box.setVisible(False)
                self._extract_src_ok = str(path)
                self.extract_src.setText(str(path))
                self.add_name.setText(classify.suggest_install_name(info))
                self.extract_details_box.setVisible(True)
                self.status_label.setText(tr("install.archive_ready", name=path.name))
                return
            is_installer = info.needs_install and info.installer is not None
            target = STAGE_INSTALLER if is_installer else STAGE_FOLDER
            if self._install_stage == STAGE_CHOICE:
                self._set_install_stage(target)  # dropped on the cards: open the step that fits
            elif self._install_stage != target:
                self._show_install_mismatch(path, target)
                return
            self.install_mismatch_box.setVisible(False)
            if info.needs_install and info.installer is not None:
                self._extract_src_ok = str(info.installer)
                self.extract_src.setText(str(info.installer))
                self.add_name.setText(classify.suggest_install_name(info))
                self.extract_details_box.setVisible(True)
                self.status_label.setText(self._detected_kind_text(info))
            elif is_dir and game is not None:
                self._populate_game_form(game)
                self._show_page(PAGE_INSTALL)
                self.add_name.setFocus()
            elif path.is_file():
                self._populate_manual_exe(path, game)
                self._show_page(PAGE_INSTALL)
            else:
                self.notify(tr("install.folder_no_game"), "warning")

        self._probe_install_source(_inspect, _ready)

    def _detected_kind_text(self, info: classify.SourceInfo) -> str:
        texts = {
            classify.GOG_SETUP: tr("install.detected_gog"),
            classify.REPACK: tr("install.detected_repack", name=info.installer.name if info.installer else ""),
            classify.INSTALLER: tr("install.detected_installer"),
        }
        return texts.get(info.kind, "")

    def _pick_archive_or_installer(self) -> None:
        _pick_file_async(
            cast("MainWindow", self),
            tr("install.pick_archive_title"),
            Path.home() / "Downloads",
            tr("install.pick_archive_qt"),
            lambda path: self._set_extract_source(path) if path else None,
        )

    def _on_extract_src_text_edited(self, _text: str) -> None:
        self._extract_src_dirty = True

    def _on_extract_src_edited(self) -> None:
        """A typed or pasted path goes through the same check as a dropped one."""
        text = self.extract_src.text().strip()
        if self._extract_src_dirty and text:
            self._extract_src_dirty = False
            self._set_extract_source(text)

    def _start_extract(self) -> None:
        if self._steam_busy or self._extract_worker is not None:
            return
        text = self.extract_src.text().strip()
        if text and text != self._extract_src_ok and Path(text).exists():
            info = classify.classify_source(Path(text))  # typed or pasted: check it again before running
            if not (info.needs_install and info.installer is not None):
                self._set_extract_source(text)  # a game folder or exe, an archive...: explain, offer the switch
                return
            self.extract_src.setText(str(info.installer))
            self._extract_src_ok = str(info.installer)
        src = Path(self.extract_src.text().strip())
        if not src.is_file():
            PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, tr("install.invalid_file"))
            return
        name = self.add_name.text().strip()
        # Installers and archives go to the library chosen in step 3 (the game name comes from step 2).
        lib_ok, lib = self._selected_library()
        if not lib_ok:
            return
        dst = lib.games_dir if lib is not None else Path.home() / "Games"

        self.extract_details_box.setVisible(True)
        self.extract_log.clear()
        self.extract_progress.setValue(0)
        self._begin_busy("install")
        self.btn_cancel_extract.setEnabled(True)
        self.btn_use_extracted.setEnabled(False)

        self._extract_worker = ExtractWorker(
            src,
            dst,
            name,
            debug=self.chk_installer_debug.isChecked(),
        )
        self._track_worker(self._extract_worker)
        self._extract_worker.progress.connect(self._on_extract_progress)
        worker = self._extract_worker

        def _confirm_runtime(answer: list[bool]) -> None:
            answer[0] = (
                not self._closing_pending and not self._closed and self._check_standalone_runtime_online()
            )

        worker.confirm_runtime.connect(_confirm_runtime, Qt.ConnectionType.BlockingQueuedConnection)
        worker.finished_ok.connect(lambda path: self._on_extract_done(path, worker.kind))
        self._extract_worker.cancelled.connect(self._on_extract_cancelled)
        self._extract_worker.failed.connect(self._on_extract_failed)
        self._extract_worker.start()

    def _cancel_extract(self) -> None:
        if self._extract_worker:
            self.btn_cancel_extract.setEnabled(False)
            self.status_label.setText(tr("install.cancelling"))
            self._extract_worker.cancel()

    def _on_extract_cancelled(self) -> None:
        self._end_busy("install")
        self.btn_cancel_extract.setEnabled(False)
        msg = tr("install.cancelled")
        self.extract_log.append(msg)
        self.status_label.setText(msg)

    def _on_extract_progress(self, pct: int, msg: str) -> None:
        self.extract_progress.setValue(pct)
        self.extract_log.append(msg)
        self.status_label.setText(msg[:140])

    def _on_extract_done(self, out_dir: str, _source_kind: str) -> None:
        self._end_busy("install")
        self.btn_cancel_extract.setEnabled(False)
        self.btn_use_extracted.setEnabled(True)
        self.install_space.refresh()
        self._last_extracted_dir = Path(out_dir)
        self.status_label.setText(tr("install.done_prefix", path=out_dir))
        self._refresh_games()
        if self._closing_pending or self._closed:
            return
        if self.isVisible():
            self._send_extracted_to_add_tab()

    def _on_extract_failed(self, err: str) -> None:
        self._end_busy("install")
        self.btn_cancel_extract.setEnabled(False)
        self.status_label.setText(tr("status.ready"))
        self.extract_log.append(tr("install.error_prefix", err=err))
        if not self._closing_pending:
            PlainMessageBox.critical(
                _dialog_parent(cast("MainWindow", self)),
                __app_name__,
                err,
                copy_log=lambda: collect_log_for_clipboard(extra_text=self.extract_log.toPlainText()),
            )

    def _send_extracted_to_add_tab(self) -> None:
        target = getattr(self, "_last_extracted_dir", None)
        if not isinstance(target, Path) or not target.is_dir():
            return

        gen = self._install_gen

        def _ready(result: object) -> None:
            if gen != self._install_gen:
                return  # the person went back or changed step meanwhile
            if isinstance(result, DetectedGame):
                self._populate_game_form(result, from_extract=True)
            else:
                # Nothing detectable in the output: never keep the previous game's exe next to this name.
                self._clear_game_form()
                self.notify(tr("add.no_games_detected"), "warning")
            self._set_install_stage(STAGE_FOLDER)
            self._switch_library_subview(1)

        self._probe_install_source(lambda: scan_game_folder(target), _ready)

    def _clear_game_form(self) -> None:
        self._auto_art_timer.stop()
        self._search_req_id += 1
        self.add_exe_combo.clear()
        self.steam_match_combo.clear()
        self.steam_search_input.clear()
        self.preview_label.setText(tr("add.art_placeholder"))
        self._update_remove_existing_state()

    def _finish_install_form(self) -> None:
        """Start the next install with no data from the game just added."""
        from .ui import PAGE_LIBRARY

        self._install_probe += 1
        self._preview_req_id += 1
        self._extract_src_ok = ""
        self._extract_src_dirty = False
        self._last_extracted_dir = None
        self._install_mismatch_path = ""
        self._install_mismatch_target = ""
        self.extract_src.clear()
        self.extract_log.clear()
        self.extract_progress.setValue(0)
        self.extract_details_box.hide()
        self.btn_use_extracted.setEnabled(False)
        self.games_list.setCurrentCell(-1, -1)
        self.add_name.clear()
        self.chk_keep_in_place.setChecked(False)
        self._clear_game_form()
        self._reset_add_launch_options()
        self._set_install_stage(STAGE_CHOICE)
        self._show_page(PAGE_LIBRARY)

    def _load_scan_folders(self) -> tuple[list[tuple[Path, bool]], list[dict[str, object]]]:
        """Return the current default and custom scan folders."""
        disabled = self._scan_folder_set("scan_folders/disabled_defaults")
        removed = self._scan_folder_set("scan_folders/removed_defaults")
        defaults = [(p, str(p) not in disabled) for p in default_scan_folders() if str(p) not in removed]

        custom = self._scan_folder_json("scan_folders/custom", [])
        entries: list[dict[str, object]] = []
        seen: set[str] = set()
        if isinstance(custom, (list, tuple)):
            for item in custom:
                if isinstance(item, dict) and item.get("path"):
                    path = str(item["path"])
                    if path not in seen:
                        seen.add(path)
                        entries.append({"path": path, "enabled": bool(item.get("enabled", True))})
        return defaults, entries

    def _scan_folder_json(self, key: str, default: Any) -> Any:
        raw = self.settings.value(key)
        if isinstance(raw, str):
            try:
                return json.loads(raw)
            except ValueError:
                return default
        return raw if raw is not None else default

    def _scan_folder_set(self, key: str) -> set[str]:
        data = self._scan_folder_json(key, [])
        return {str(x) for x in data} if isinstance(data, (list, tuple)) else set()

    def _save_scan_folders(
        self,
        disabled_defaults: list[str],
        custom_entries: list[dict[str, object]],
        removed_defaults: list[str] | None = None,
    ) -> None:
        """Persist scan folder configuration to QSettings and refresh label (None keeps removed_defaults)."""
        self.settings.setValue("scan_folders/disabled_defaults", json.dumps(disabled_defaults))
        self.settings.setValue("scan_folders/custom", json.dumps(custom_entries))
        if removed_defaults is not None:
            self.settings.setValue("scan_folders/removed_defaults", json.dumps(sorted(set(removed_defaults))))
        self.settings.sync()
        self._update_scan_folders_label()

    def _enabled_scan_roots(
        self,
        *,
        folders: tuple[list[tuple[Path, bool]], list[dict[str, object]]] | None = None,
    ) -> list[Path]:
        """Return deduplicated enabled directories."""
        defaults, custom = self._load_scan_folders() if folders is None else folders
        candidates = [p for p, enabled in defaults if enabled]
        candidates.extend(Path(str(e["path"])).expanduser() for e in custom if e.get("enabled", True))
        roots: dict[Path, Path] = {}
        for path in candidates:
            try:
                if path.is_dir():
                    roots.setdefault(path.resolve(), path)
            except (OSError, RuntimeError):
                continue
        return list(roots.values())

    def _update_scan_folders_label(
        self, *, count: int | None = None, partial: bool = False,
    ) -> None:
        """Update the muted active scan folder count label."""
        if hasattr(self, "lbl_scan_folders_count"):
            if count is None:
                count = len(self._enabled_scan_roots())
            text = tr("scan_folders.active_count", count=count)
            if partial:
                text = f"{text} · {tr('scan_folders.partial')}"
            self.lbl_scan_folders_count.setText(text)

    def _open_scan_folders_dialog(self) -> None:
        open_scan_folders_dialog(cast("MainWindow", self))

    def _refresh_games(self, *, on_done: Callable[[], None] | None = None) -> None:
        self._initial_scan_pending = False
        self.btn_scan_folders.setEnabled(False)
        if self._smoke:
            worker = ScanWorker(roots=[], scan_fn=scan_all_games)
        else:
            defaults, custom = self._load_scan_folders()
            worker = ScanWorker(
                scan_fn=scan_all_games,
                roots_fn=lambda _stop, _deadline: self._enabled_scan_roots(
                    folders=(defaults, custom),
                ),
            )
        self._scan_worker = worker
        self._track_worker(worker)

        def _finished_scan(games: list[DetectedGame]) -> None:
            if worker is not self._scan_worker or self._closing_pending or self._closed:
                return
            self._on_games_scanned(worker, games)

        worker.finished_scan.connect(_finished_scan)
        if on_done is not None:
            worker.finished.connect(on_done)
        worker.start(QThread.Priority.LowestPriority)

    def _on_games_scanned(self, worker: ScanWorker, games: list[DetectedGame]) -> None:
        if worker is not self._scan_worker:
            return
        self.btn_scan_folders.setEnabled(True)
        if worker.scanned_root_count is not None:
            self._update_scan_folders_label(count=worker.scanned_root_count, partial=worker.partial)
        self._all_detected_games = games
        self._scan_game_keys = worker.game_keys
        decisions, paths = self._load_scan_decisions()
        seen = {key: str(path) for path, key in self._scan_game_keys.items() if key in decisions}
        if any(paths.get(key) != path for key, path in seen.items()):
            self.settings.setValue("scan_folders/decision_paths", json.dumps(paths | seen))
            self.settings.sync()
        self._show_detected_games()

    def _load_scan_decisions(self) -> tuple[dict[str, str], dict[str, str]]:
        decisions = self._scan_folder_json("scan_folders/decisions", {})
        paths = self._scan_folder_json("scan_folders/decision_paths", {})
        return (
            {
                key: value for key, value in decisions.items()
                if value in ("game", "not_game", "ignore")
            } if isinstance(decisions, dict) else {},
            {key: str(value) for key, value in paths.items()} if isinstance(paths, dict) else {},
        )

    def _set_scan_decision(
        self, key: str, decision: str | None, path: Path | None = None,
    ) -> None:
        decisions, paths = self._load_scan_decisions()
        if decision is None:
            decisions.pop(key, None)
            paths.pop(key, None)
        else:
            decisions[key] = decision
            if path is not None:
                paths[key] = str(path)
        self.settings.setValue("scan_folders/decisions", json.dumps(decisions))
        self.settings.setValue("scan_folders/decision_paths", json.dumps(paths))
        self.settings.sync()
        self._show_detected_games()

    def _decide_selected_game(self, *, ignore: bool = False) -> None:
        game = self._selected_detected_game(self.games_list.currentRow())
        if game is not None:
            decision = "ignore" if ignore else ("not_game" if game.looks_like_game else "game")
            self._set_scan_decision(self._scan_game_keys[game.root_dir], decision, game.root_dir)

    def _show_detected_games(self) -> None:
        """Display scan results with the user's current folder decisions."""
        selected = self._selected_detected_game(self.games_list.currentRow())
        decisions, _ = self._load_scan_decisions()
        games: list[DetectedGame] = []
        for game in getattr(self, "_all_detected_games", []):
            decision = decisions.get(self._scan_game_keys[game.root_dir])
            if decision == "ignore":
                continue
            if decision in ("game", "not_game"):
                game = replace(game, looks_like_game=decision == "game", reason=tr("add.marked_by_you"))
            games.append(game)
        others = sum(1 for g in games if not g.looks_like_game)
        self.chk_show_other_programs.setText(tr("add.show_other_programs", count=others))
        self.chk_show_other_programs.setVisible(others > 0)
        show_all = self.chk_show_other_programs.isChecked()
        self._detected_games = [g for g in games if show_all or g.looks_like_game]
        self.games_list.blockSignals(True)
        self.games_list.setSortingEnabled(False)
        self.games_list.clearSpans()
        self.games_list.setRowCount(0)
        selected_item = None
        for row, g in enumerate(self._detected_games):
            tag = f" [AppID {g.steam_appid}]" if g.steam_appid else ""
            self.games_list.insertRow(row)
            name_item = QTableWidgetItem(f"{g.name}{tag}")
            name_item.setData(Qt.ItemDataRole.UserRole, row)
            self.games_list.setItem(row, 0, name_item)
            self.games_list.setItem(row, 1, QTableWidgetItem(str(g.primary_exe.parent)))
            self.games_list.setItem(row, 2, QTableWidgetItem(g.reason))
            if selected is not None and g.root_dir == selected.root_dir:
                selected_item = name_item
        if self._detected_games:
            self.games_list.setSortingEnabled(True)
            if selected_item is not None:
                self.games_list.setCurrentItem(selected_item)
        else:
            self.games_list.setRowCount(1)
            self.games_list.setSpan(0, 0, 1, self.games_list.columnCount())
            message = tr("add.only_other_programs") if others else tr("add.no_games_detected")
            empty_item = QTableWidgetItem(message)
            empty_item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.games_list.setItem(0, 0, empty_item)
        self.games_list.blockSignals(False)
        self._update_scan_decision_buttons(self._selected_detected_game(self.games_list.currentRow()))

    def _selected_detected_game(self, row: int) -> DetectedGame | None:
        item = self.games_list.item(row, 0) if row >= 0 else None
        game_index = item.data(Qt.ItemDataRole.UserRole) if item else None
        if isinstance(game_index, int) and 0 <= game_index < len(self._detected_games):
            return self._detected_games[game_index]
        return None

    def _update_scan_decision_buttons(self, game: DetectedGame | None) -> None:
        self.btn_scan_classify.setEnabled(game is not None)
        self.btn_scan_ignore.setEnabled(game is not None)
        if game is not None and not game.looks_like_game:
            label = tr("scan_folders.game")
        else:
            label = tr("scan_folders.not_game")
        self.btn_scan_classify.setText(label)

    def _on_game_selected(self, row: int) -> None:
        game = self._selected_detected_game(row)
        self._update_scan_decision_buttons(game)
        if game is not None:
            self._populate_game_form(game)

    def _save_last_launch_prefs(self, launch_opts: str) -> None:
        """Remember only general user preferences (never per-game compatibility workarounds or DLL overrides)."""
        try:
            parsed = parse_presets(launch_opts)
            filtered = {k: v for k, v in parsed.items() if k in InstallFlow._INHERITED_LAUNCH_KEYS}
            presets_only = apply_presets("", filtered, winedlloverrides="")
        except ValueError:
            return
        self.settings.setValue("last_launch_opts/has_saved", True)
        self.settings.setValue("last_launch_opts/presets", presets_only)

    def _load_last_launch_prefs(self) -> str:
        """The general presets chosen last (empty on a first install)."""
        if not _setting_bool(self.settings, "last_launch_opts/has_saved", False):
            return ""
        try:
            parsed = parse_presets(str(self.settings.value("last_launch_opts/presets", "") or ""))
            filtered = {k: v for k, v in parsed.items() if k in InstallFlow._INHERITED_LAUNCH_KEYS}
            return apply_presets("", filtered, winedlloverrides="")
        except ValueError:
            return ""

    def _reset_add_launch_options(self) -> None:
        self._add_launch_options = self._load_last_launch_prefs()
        self._update_add_presets_summary()

    def _update_add_presets_summary(self) -> None:
        names = {  # the same plain names the options have in Configure
            "mangohud": tr("opt.mangohud"),
            "wined3d": tr("opt.wined3d"),
            "no_fsync": tr("opt.no_fsync"),
            "debug_log": tr("opt.debug_log"),
            "local_shader_cache": tr("opt.local_shader_cache"),
            "disable_nvapi": tr("opt.disable_nvapi"),
            "hide_nvidia_gpu": tr("opt.hide_nvidia_gpu"),
            "vendor_amd": tr("opt.vendor_amd"),
            "descriptor_heap": tr("opt.descriptor_heap"),
            "no_ntsync": tr("opt.no_ntsync"),
        }
        active = list(dict.fromkeys(names[k] for k in active_flags(self._add_launch_options) if k in names))
        turned_off = {"local_shader_cache": tr("presets.short_local_shader_cache_off")}  # on by default
        active += [turned_off[k] for k in turned_off_defaults(self._add_launch_options) if k in turned_off]
        self.lbl_add_presets.setText(tr("add.presets_after", opts=", ".join(active) if active else tr("presets.none")))

    def _resolve_add_launch_options(self) -> str:
        try:
            return apply_presets(self._add_launch_options, winedlloverrides="")
        except ValueError:
            return self._add_launch_options.strip()

    def _auto_search_steam_art(self) -> None:
        """Auto-fetch Steam artwork in the background when the Add form is active."""
        if self._closing_pending or not self.isVisible():
            return
        self._search_steam_art(automatic=True)

    def _on_add_name_edited(self, text: str) -> None:
        """Keep Steam search synced and auto-preview artwork after typing stops."""
        if self._closing_pending or not self.isVisible():
            return
        self.steam_search_input.setText(text)
        if len(text.strip()) >= 2:
            self._auto_art_timer.start()
        else:
            self._auto_art_timer.stop()

    def _populate_game_form(self, game: DetectedGame, from_extract: bool = False) -> None:
        self._auto_art_timer.stop()
        self._search_req_id += 1
        self._reset_add_launch_options()
        self.add_name.setText(game.name)
        self.add_exe_combo.clear()
        for exe in game.executables:
            self.add_exe_combo.addItem(str(exe))
        self.chk_keep_in_place.setChecked(not from_extract)
        self.steam_search_input.setText(
            str(game.steam_appid) if game.steam_appid else game.name
        )
        self.steam_match_combo.clear()
        if game.steam_appid:
            self.steam_match_combo.addItem(
                tr("add.detected_appid", appid=game.steam_appid), game.steam_appid
            )
            if self.isVisible() and not self._closing_pending:
                self._on_steam_match_changed()
        elif self.isVisible() and not self._closing_pending:
            self._auto_art_timer.start()
        self._update_remove_existing_state()

    def _on_manual_exe_picked(self, path: str) -> None:
        if path:  # same check as a drop: an installer here gets the wrong-step warning
            self._set_extract_source(path)

    def _populate_manual_exe(self, exe: Path, game: DetectedGame | None) -> None:
        self._auto_art_timer.stop()
        self._search_req_id += 1
        self._reset_add_launch_options()
        name = game.name if game else exe.stem
        self.add_name.setText(name)
        self.add_exe_combo.clear()
        self.add_exe_combo.addItem(str(exe))
        self.chk_keep_in_place.setChecked(True)
        self.steam_search_input.setText(
            str(game.steam_appid) if (game and game.steam_appid) else name
        )
        self.steam_match_combo.clear()
        if game and game.steam_appid:
            self.steam_match_combo.addItem(
                tr("add.appid_label", appid=game.steam_appid), game.steam_appid
            )
            if self.isVisible() and not self._closing_pending:
                self._on_steam_match_changed()
        else:
            self.preview_label.setText(tr("add.art_placeholder"))
            if self.isVisible() and not self._closing_pending:
                self._auto_art_timer.start()
        self._update_remove_existing_state()

    def _on_exe_changed(self, _text: str) -> None:
        """Re-check the "Remove existing" button after the executable changes."""
        self._match_install_timer.start()

    def _display_preview_pixmap(self, pix: QPixmap) -> None:
        dpr = max(1.0, self.preview_label.devicePixelRatioF())
        scaled = pix.scaled(
            self.preview_label.size() * dpr,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        scaled.setDevicePixelRatio(dpr)
        self.preview_label.setPixmap(scaled)

    def _pick_manual_exe(self) -> None:
        _pick_file_async(
            cast("MainWindow", self),
            tr("add.pick_exe_title"),
            Path.home() / "Games",
            tr("add.pick_exe_qt"),
            self._on_manual_exe_picked,
        )

    def _search_steam_art(self, *, automatic: bool = False) -> None:
        self._auto_art_timer.stop()
        query = self.steam_search_input.text().strip()
        if not query:
            return
        if query.isascii() and query.isdigit():
            self._search_req_id += 1
            appid = int(query) if len(query) <= 10 else 0
            if not (1 <= appid <= 0xFFFFFFFF):
                self._preview_req_id += 1
                self.steam_match_combo.clear()
                self.preview_label.setText(tr("add.art_placeholder"))
                self.status_label.setText(tr("add.invalid_appid"))
                return
            self.steam_match_combo.clear()
            self.steam_match_combo.addItem(tr("add.appid_label", appid=appid), appid)
            self.status_label.setText(tr("add.appid_status", appid=appid))
            return

        self.status_label.setText(tr("add.searching_steam", query=query))
        self._search_req_id += 1
        req_id = self._search_req_id
        self._auto_search_id = req_id if automatic else None
        worker = SteamSearchWorker(req_id, query)
        self._track_worker(worker)
        worker.results.connect(self._on_steam_results)
        worker.failed.connect(self._on_steam_search_failed)
        worker.start()

    def _on_steam_search_failed(self, req_id: int, err: str) -> None:
        if req_id != self._search_req_id or self._closing_pending:
            return
        message = tr("add.search_error", err=err)
        if req_id == getattr(self, "_auto_search_id", None):
            self.status_label.setText(message)
            return
        PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, message)

    def _on_steam_results(self, req_id: int, matches: list[SteamMatch]) -> None:
        if req_id != self._search_req_id:
            return
        self.steam_match_combo.clear()
        for m in matches:
            self.steam_match_combo.addItem(f"{m.name} ({m.appid})", m.appid)
        self.status_label.setText(
            tr("add.search_count", count=len(matches))
            if matches
            else tr("add.search_empty")
        )

    def _on_steam_match_changed(self) -> None:
        appid = self.steam_match_combo.currentData()
        self._preview_req_id += 1
        if isinstance(appid, bool) or not isinstance(appid, int) or appid <= 0:
            self.preview_label.setText(tr("add.art_placeholder"))
            return
        req_id = self._preview_req_id
        self.preview_label.setText(tr("add.art_loading"))
        worker = PreviewWorker(req_id, appid)
        self._track_worker(worker)
        worker.loaded.connect(self._set_preview_bytes)
        worker.failed.connect(self._on_preview_failed)
        worker.start()

    def _on_preview_failed(self, req_id: int) -> None:
        if req_id != self._preview_req_id:
            return
        self.preview_label.setText(tr("add.art_placeholder"))

    def _set_preview_bytes(self, req_id: int, raw: bytes) -> None:
        if req_id != self._preview_req_id:
            return
        pix = QPixmap()
        if pix.loadFromData(raw):
            self._display_preview_pixmap(pix)
        else:
            self.preview_label.setText(tr("add.art_placeholder"))

    def _validate_add_inputs(self) -> tuple[str, Path] | None:
        app_name = self.add_name.text().strip()
        exe_str = self.add_exe_combo.currentText().strip()
        exe_path = Path(exe_str) if exe_str else Path()
        if not app_name or not exe_str or not exe_path.is_file():
            PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, tr("add.invalid_input"))
            return None
        if is_native_linux_exe(exe_path):
            PlainMessageBox.warning(
                _dialog_parent(cast("MainWindow", self)), __app_name__, tr("install.native_not_supported")
            )
            return None
        if not is_proton_exe(exe_path):
            PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, tr("add.not_proton_exe"))
            return None
        return app_name, exe_path

    def _resolve_selected_steam_appid(self) -> int | None:
        steam_appid = self.steam_match_combo.currentData()
        if isinstance(steam_appid, bool) or not isinstance(steam_appid, int) or not (1 <= steam_appid <= 0xFFFFFFFF):
            steam_appid = None
        if steam_appid is None:
            raw_q = self.steam_search_input.text().strip()
            if raw_q.isascii() and raw_q.isdigit() and len(raw_q) <= 10:
                candidate = int(raw_q)
                if 1 <= candidate <= 0xFFFFFFFF:
                    steam_appid = candidate
        return steam_appid

    def _confirm_not_duplicate(
        self, app_name: str, steam_appid: int | None, game_dir: Path, container: bool,
    ) -> bool:
        """Ask before installing a game that already looks installed. True = go on."""
        matches = find_existing_installs(
            app_name, steam_appid, game_dir, self._standalone_games, container=container
        )
        if not matches:
            return True
        reason_text = {
            "folder": lambda g: tr("add.duplicate_reason_folder", name=g.name, path=str(g.game_dir)),
            "appid": lambda g: tr("add.duplicate_reason_appid", name=g.name, path=str(g.game_dir)),
            "name": lambda g: tr("add.duplicate_reason_name", name=g.name, path=str(g.game_dir)),
        }
        lines = "\n".join(reason_text[reason](game) for game, reason in matches)
        box = QMessageBox(_dialog_parent(cast("MainWindow", self)))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(__app_name__)
        box.setText(tr("add.duplicate_found", name=app_name, matches=lines))
        btn_copy = box.addButton(tr("add.duplicate_btn_copy"), QMessageBox.ButtonRole.AcceptRole)
        btn_cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(btn_cancel)
        box.exec()
        return box.clickedButton() is btn_copy

    def _install_selected(self) -> None:
        """Install the selected game into the library in the chosen mode.

        Steam mode: the game gets a Steam shortcut (Steam's Proton, no umu/UMU-Proton download, no menu or
        desktop launcher). Standalone mode: launch.sh + umu-run, plus the menu/desktop launchers picked.
        """
        if self._steam_busy:
            return
        mode = self._selected_install_mode()
        if mode == STEAM:
            if self.paths is None:
                PlainMessageBox.critical(
                    _dialog_parent(cast("MainWindow", self)), __app_name__, tr("add.steam_missing")
                )
                return
            if self._vdf_corrupt:
                PlainMessageBox.critical(
                    _dialog_parent(cast("MainWindow", self)),
                    __app_name__,
                    self.vdf_error_banner.text() or tr("library.vdf_error", err="shortcuts.vdf"),
                )
                return
        validated = self._validate_add_inputs()
        if validated is None:
            return
        create_menu = mode == STANDALONE and self.btn_shortcut_menu.isChecked()
        create_desktop = mode == STANDALONE and self.btn_shortcut_desktop.isChecked()
        steam_target = self.paths if mode == STEAM else None
        restart_steam = self.chk_restart.isChecked()
        app_name, exe_path = validated
        steam_appid = self._resolve_selected_steam_appid()
        launch_opts = self._resolve_add_launch_options()
        self._save_last_launch_prefs(launch_opts)

        keep_in_place = self.chk_keep_in_place.isChecked()
        single_exe_only = False
        inferred_container = False
        try:
            game_dir = infer_game_root_from_exe(exe_path)
        except ValueError:
            game_dir = exe_path.parent
            inferred_container = True
            if not keep_in_place:
                single_exe_only = True

        if not self._confirm_not_duplicate(app_name, steam_appid, game_dir, inferred_container):
            return
        anticheat = [] if inferred_container else classify.detect_anticheat(game_dir)
        if anticheat:
            ans = PlainMessageBox.question(
                _dialog_parent(cast("MainWindow", self)), __app_name__,
                tr("add.anticheat_warning", name=app_name, systems=", ".join(anticheat)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        lib_ok, target_library = self._selected_library()
        if not lib_ok:
            return
        games_dir = target_library.games_dir if target_library is not None else get_games_dir()
        try:
            game_dir.resolve().relative_to(games_dir.resolve())
            inside_games_dir = True
        except ValueError:
            inside_games_dir = False

        def _start_install(final_keep_in_place: bool, final_single_exe_only: bool) -> None:
            from .runtime_manager import find_system_umu_run

            steam_only = mode == STEAM  # Steam runs it: no umu-run / UMU-Proton download
            if not steam_only and not self._check_standalone_runtime_online():
                return
            has_umu = find_system_umu_run() is not None or get_umu_run_path().is_file()
            has_proton = bool(list_umu_proton_dirs())
            if (
                not steam_only
                and (self.paths is not None or self._steam_root_found)
                and (not has_umu or not has_proton)
            ):
                # Standalone chosen while Steam exists: say what it downloads before doing it.
                ans = PlainMessageBox.question(
                    _dialog_parent(cast("MainWindow", self)),
                    __app_name__,
                    tr("add.confirm_standalone_runtime"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if ans != QMessageBox.StandardButton.Yes:
                    return
            self._begin_busy("install")
            worker = StandaloneInstallWorker(
                app_name=app_name,
                exe_path=exe_path,
                steam_appid=steam_appid,
                create_menu_shortcut=create_menu,
                create_desktop_shortcut=create_desktop,
                keep_in_place=final_keep_in_place,
                launch_options=launch_opts,
                winedlloverrides="",
                game_dir=game_dir,
                single_exe_only=final_single_exe_only,
                library=target_library,
                prepare_standalone_runtime=not steam_only,
            )
            self._track_worker(worker)
            prog_dlg = QProgressDialog(
                tr("add.installing_progress", name=app_name),
                tr("install.btn_cancel"),
                0,
                100,
                _dialog_parent(cast("MainWindow", self)),
            )
            prog_dlg.setWindowTitle(__app_name__)
            prog_dlg.setWindowModality(Qt.WindowModality.WindowModal)
            prog_dlg.setAutoClose(False)
            prog_dlg.setAutoReset(False)
            prog_dlg.setRange(0, 0)
            prog_dlg.show()
            prog_dlg.canceled.connect(worker.cancel)

            def _on_progress(pct: int) -> None:
                if pct < 0:
                    prog_dlg.setRange(0, 0)
                else:
                    if prog_dlg.maximum() == 0:
                        prog_dlg.setRange(0, 100)
                    prog_dlg.setValue(pct)

            def _on_status(msg: str) -> None:
                self.status_label.setText(msg)
                prog_dlg.setLabelText(msg)

            worker.progress.connect(_on_progress)
            worker.status.connect(_on_status)

            def _close_prog() -> None:
                prog_dlg.close()
                prog_dlg.deleteLater()

            def _ok(game: StandaloneGame, bwrap_warn: str) -> None:
                _close_prog()
                self._end_busy("install")
                self._refresh_shortcuts()
                msg = tr("add.done_standalone", name=game.name, path=str(game.game_dir))
                self.status_label.setText(msg)
                if self._closing_pending or self._closed:
                    return
                self._finish_install_form()
                if bwrap_warn:
                    self._show_bwrap_warning_dialog(bwrap_warn)
                self.notify(msg, "success")
                if steam_target is not None:
                    self._add_installed_shortcuts_to_steam(
                        steam_target, [game], restart_steam=restart_steam,
                        on_done=lambda: offer_existing_saves(cast("MainWindow", self), game),
                    )
                else:
                    offer_existing_saves(cast("MainWindow", self), game)

            def _cancelled() -> None:
                _close_prog()
                self._end_busy("install")
                msg = tr("install.cancelled")
                self.status_label.setText(msg)
                if not self._closing_pending:
                    self.notify(msg, "info")

            def _err(err: str) -> None:
                _close_prog()
                self._end_busy("install")
                if not self._closing_pending:
                    PlainMessageBox.critical(
                        _dialog_parent(cast("MainWindow", self)),
                        __app_name__,
                        err,
                        copy_log=lambda: collect_log_for_clipboard(),
                    )

            worker.finished_ok.connect(_ok)
            worker.cancelled.connect(_cancelled)
            worker.failed.connect(_err)
            worker.start()

        if keep_in_place or inside_games_dir:
            _start_install(keep_in_place, single_exe_only)
            return

        self._begin_busy("install")
        stats_worker = DirStatsWorker(game_dir, exe_path, inferred_container)
        self._track_worker(stats_worker)

        def _on_stats_ready(item_count: int, total_bytes: int) -> None:
            self._end_busy("install")
            if self._closing_pending:
                return
            box = QMessageBox(cast("MainWindow", self))
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle(__app_name__)
            box.setText(
                tr(
                    "add.confirm_move_folder",
                    games_dir=str(games_dir),
                    src=str(game_dir),
                    dst=str(planned_game_dir(games_dir, app_name, game_dir)),
                    count=item_count,
                    size=format_size_bytes(total_bytes),
                )
            )
            if not inferred_container:
                box.addButton(tr("add.btn_move_folder"), QMessageBox.ButtonRole.AcceptRole)
            btn_keep = box.addButton(
                tr("add.btn_keep_in_place"), QMessageBox.ButtonRole.ActionRole
            )
            btn_move_exe = None
            if single_exe_only or inferred_container:
                btn_move_exe = box.addButton(
                    tr("add.btn_move_exe_only"), QMessageBox.ButtonRole.ActionRole
                )
            btn_cancel = box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(btn_cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == btn_cancel or clicked is None:
                return
            if clicked == btn_keep:
                _start_install(True, False)
            elif btn_move_exe is not None and clicked == btn_move_exe:
                _start_install(False, True)
            else:
                _start_install(False, False)

        stats_worker.ready.connect(_on_stats_ready)
        stats_worker.start()

    def _adopt_library_choices(self) -> list[tuple[str, Path]]:
        """Libraries offered by the install tab, as (label, library root) for the adoption wizard."""
        self._refresh_libraries()
        choices: list[tuple[str, Path]] = []
        combo = self.add_library_combo
        for i in range(combo.count()):
            kind, _, raw = str(combo.itemData(i) or "").partition(":")
            if kind == "lib" and raw:
                choices.append((combo.itemText(i), Path(raw)))
            elif kind == "disk" and raw:
                choices.append((combo.itemText(i), library_root_on_disk(Path(raw))))
        if not choices:
            root = internal_library_root()
            choices.append((tr("add.library_internal", path=str(root)), root))
        return choices

    def _open_adopt_wizard(self) -> None:
        """One wizard for Hydra, Heroic, Lutris, Bottles, umu, old Steam shortcuts and loose folders."""
        if self._steam_busy:
            return
        paths = self.paths

        def _open(steam_running: bool) -> None:
            if self._closing_pending:
                return
            # Removing a Steam shortcut rewrites shortcuts.vdf, which needs Steam closed.
            if not paths:
                writable, note = False, ""
            elif self._vdf_corrupt:
                writable, note = False, tr("adopt.steam_vdf_unreadable")
            elif steam_running:
                writable, note = False, tr("adopt.steam_running_note")
            else:
                writable, note = True, ""
            results = open_adopt_wizard(
                _dialog_parent(cast("MainWindow", self)),
                paths,
                self._adopt_library_choices(),
                steam_writable=writable,
                steam_note=note,
                track_worker=self._track_worker,
                snapshot_fn=self._make_pre_snapshot_fn(force=True),
                steam_add_allowed=not self._vdf_corrupt,
                steamos=self._steamos,
            )
            if results:
                self.status_label.setText(tr("adopt.status_done", count=len(results)))
                self._refresh_libraries()
                self._refresh_shortcuts()
                if paths is not None and not self._vdf_corrupt:
                    for r in results:
                        if r.remove_shortcut_deferred and r.shortcut_appid is not None:
                            self.enqueue_vdf_edit(
                                QueuedVdfEdit(
                                    f"remove_shortcut:{r.shortcut_appid}",
                                    "remove_shortcut",
                                    r.shortcut_appid,
                                    r.game.name,
                                    {},
                                ),
                                trigger_watch=False,
                            )
                        elif (
                            r.shortcut_needs_repoint
                            and r.shortcut_appid is not None
                            and not r.removed_from_steam
                        ):
                            matched_sc = next(
                                (e for e in self._steam_shortcuts if e.appid_u32 == r.shortcut_appid),
                                None,
                            )
                            if matched_sc is not None:
                                self.enqueue_vdf_edit(
                                    QueuedVdfEdit(
                                        f"update_shortcut_paths:{paths.user_id}:{matched_sc.appid_u32}",
                                        "update_shortcut_paths",
                                        matched_sc.appid_u32,
                                        matched_sc.app_name,
                                        {
                                            "exe_path": str(r.game.exe_path),
                                            "start_dir": str(repaired_shortcut_start_dir(matched_sc, r.game)),
                                            "expected_exe": matched_sc.exe,
                                            "user_id": paths.user_id,
                                            "steam_root": str(paths.steam_root),
                                        },
                                    ),
                                    trigger_watch=False,
                                )
                    selected = [result.game for result in results if result.add_to_steam]
                    if selected and self._vdf_queue.pending_count() == 0:
                        self._add_installed_shortcuts_to_steam(paths, selected)
                    else:
                        if selected:
                            for game in selected:
                                self.enqueue_vdf_edit(
                                    QueuedVdfEdit(
                                        f"add_installed_game:{paths.user_id}:{game.uid}",
                                        "add_installed_game",
                                        0,
                                        game.name,
                                        {
                                            "game_dir": str(game.game_dir),
                                            "uid": game.uid,
                                            "user_id": paths.user_id,
                                            "steam_root": str(paths.steam_root),
                                        },
                                    ),
                                    trigger_watch=False,
                                )
                        if self._vdf_queue.pending_count() > 0 and not self.should_queue_vdf_edits():
                            self._apply_vdf_queue()

        self._check_steam_running_async(_open)

    def _add_installed_shortcuts_to_steam(
        self,
        paths: SteamPaths,
        games: list[StandaloneGame],
        *,
        restart_steam: bool = True,
        on_done: Callable[[], None] | None = None,
    ) -> None:
        """Finish the Steam part of an install or adoption after the game is available."""
        if self._closing_pending:
            return
        if self.paths is None or self.paths.steam_root != paths.steam_root or self._vdf_corrupt:
            PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, tr("add.steam_unavailable"))
            if on_done is not None:
                on_done()
            return

        edits = [
            QueuedVdfEdit(
                f"add_installed_game:{paths.user_id}:{game.uid}", "add_installed_game", 0, game.name,
                {"game_dir": str(game.game_dir), "uid": game.uid, "user_id": paths.user_id,
                 "steam_root": str(paths.steam_root)},
            )
            for game in games
        ]

        def _queue() -> None:
            queued = sum(1 for edit in edits if self.enqueue_vdf_edit(edit))
            if queued:
                self.status_label.setText(tr("add.steam_shortcuts_queued", count=queued))
            if on_done is not None:
                on_done()

        if self.should_queue_vdf_edits():
            _queue()
            return

        def _apply() -> None:
            self._begin_busy()
            batch = VdfEditQueue()
            for edit in edits:
                batch.enqueue(edit)
            worker = SteamOpWorker(
                lambda: batch.apply_all(paths), need_steam_closed=True, restart_if_was_running=restart_steam,
            )
            self._track_worker(worker)
            worker.status.connect(self.status_label.setText)

            def _done(result: object) -> None:
                self._end_busy()
                self._refresh_shortcuts()
                if self._closing_pending or not isinstance(result, BatchApplyResult):
                    return
                if result.errors:
                    for pending_edit in batch.list_pending():
                        self.enqueue_vdf_edit(pending_edit)
                msg = tr("add.steam_shortcuts_done", count=result.applied)
                self.status_label.setText(msg)
                if result.errors:
                    PlainMessageBox.warning(
                        _dialog_parent(cast("MainWindow", self)),
                        __app_name__,
                        msg + "\n" + "\n".join(result.errors),
                    )
                if on_done is not None:
                    on_done()

            def _failed(err: str) -> None:
                self._end_busy()
                if self._closing_pending:
                    return
                PlainMessageBox.warning(
                    _dialog_parent(cast("MainWindow", self)), __app_name__, tr("add.steam_shortcuts_failed", err=err)
                )
                _queue()

            worker.finished_ok.connect(_done)
            worker.failed.connect(_failed)
            worker.start()

        confirm = (
            tr("add.steam_shortcuts_confirm_restart") if restart_steam else tr("add.steam_shortcuts_confirm_close")
        )
        self._confirm_close_steam_async(_apply, on_cancelled=_queue, prompt=confirm)

    def _find_matching_installed(self) -> tuple[StandaloneGame | None, ShortcutEntry | None]:
        """Match the current Add-tab game/exe against existing Standalone games and Steam shortcuts."""
        exe_str = self.add_exe_combo.currentText().strip()
        name_str = self.add_name.text().strip().lower()
        exe_resolved: Path | None = None
        if exe_str:
            try:
                exe_resolved = Path(exe_str).expanduser().resolve()
            except OSError:
                exe_resolved = Path(exe_str)

        matched_sa: StandaloneGame | None = None
        for game in self._standalone_games:
            try:
                g_exe = game.exe_path.resolve()
                g_dir = game.game_dir.resolve()
            except OSError:
                g_exe = game.exe_path
                g_dir = game.game_dir
            if exe_resolved is not None and (
                exe_resolved == g_exe or exe_resolved.parent == g_dir or g_dir in exe_resolved.parents
            ):
                matched_sa = game
                break
            if name_str and game.name.strip().lower() == name_str:
                matched_sa = game
                break

        matched_steam: ShortcutEntry | None = None
        for entry in self._steam_shortcuts:
            entry_exe = entry.exe.strip().strip('"')
            if exe_resolved is not None and entry_exe:
                try:
                    if Path(entry_exe).resolve() == exe_resolved:
                        matched_steam = entry
                        break
                except OSError:
                    if entry_exe == exe_str:
                        matched_steam = entry
                        break
            if name_str and entry.app_name.strip().lower() == name_str:
                matched_steam = entry
                break

        return matched_sa, matched_steam

    def _update_remove_existing_state(self) -> None:
        """Show/enable the Add-tab Remove button when the current game is already installed."""
        sa, steam_entry = self._find_matching_installed()
        has_match = (sa is not None) or (
            steam_entry is not None and bool(self.paths) and not self._vdf_corrupt
        )
        self.btn_remove_existing.setVisible(has_match)
        self.btn_remove_existing.setEnabled(has_match and not self._steam_busy)

    def _remove_existing_from_add(self) -> None:
        """Remove an existing Standalone game and/or Steam shortcut from the Add tab."""
        if self._steam_busy:
            return
        sa, steam_entry = self._find_matching_installed()
        if sa is None and steam_entry is None:
            return
        if sa is not None:
            self._uninstall_standalone_async(sa, steam_entry=steam_entry, refresh_games=True)
            return

        if steam_entry is not None and self.paths is not None:
            if ask_yes_no(
                _dialog_parent(cast("MainWindow", self)),
                tr("library.remove_confirm", name=steam_entry.app_name),
            ):
                self._remove_steam_shortcut_async(steam_entry, refresh_games=True)
