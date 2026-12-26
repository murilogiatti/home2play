"""Modern KDE-style PySide6 interface for home2play."""

from __future__ import annotations

import linecache
import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from .ui_kit import Banner
    from .ui_library_grid import LibraryGridView
    from .ui_maintenance import SaveReview
    from .ui_storage import StorageLabel

from PySide6.QtCore import (
    QCoreApplication,
    QEventLoop,
    QLibraryInfo,
    QSettings,
    Qt,
    QThread,
    QTimer,
    QTranslator,
    qInstallMessageHandler,
)
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QIcon,
    QKeySequence,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStackedWidget,
    QTabBar,
    QTableWidget,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import __app_name__, __version__, scanner, vdf_queue
from .app_paths import open_settings
from .app_updater import relaunch_appimage
from .cleanup import CleanupCandidate
from .fsutil import folder_keys
from .i18n import LOCALES_DIR, set_language, tr
from .lan_service import LanService
from .launcher_scan import ExternalLauncherGame, scan_external_launcher_games
from .library import (
    discover_libraries,
    disk_libraries,
    list_mount_points,
    list_unavailable_games,
)
from .modes import ModeEnv, is_steamos
from .play_monitor import PlayMonitor
from .runtime_manager import (
    get_umu_run_path,
    is_network_available,
    is_win32_prefix,
    list_umu_proton_dirs,
)
from .scanner import DetectedGame, mounted_disks
from .standalone import StandaloneGame, get_games_dir, list_standalone_games
from .steam_paths import (
    SteamPaths,
    find_steam_root,
    is_gamescope_session,
    is_steam_running,
    resolve_steam_paths,
)
from .steam_vdf import ShortcutEntry, load_shortcuts, start_steam
from .touch_scroll import install_touch_scroll
from .ui_cards import MessageBar, PlainMessageBox, _dialog_parent, _resolve_asset_path, ask_yes_no, page_layout
from .ui_dialogs.save_sync_dialog import SaveTarget, drain_after_play, save_row_buttons
from .ui_flow_install import InstallFlow
from .ui_flow_library import LibraryFlow
from .ui_flow_saves import SavesFlow
from .ui_flow_settings import SettingsFlow
from .ui_kit import FitScrollArea, ScaleWithViewport, SideSplitter, make_elastic
from .ui_maintenance import (
    _update_maint_summary,
    refresh_maint_games_list,
    refresh_maintenance_health,
    scan_maintenance_cleanup,
)
from .ui_pages import build_appearance_card, build_backup_diagnostics_card
from .ui_runtimes import apply_runtimes_mode, build_runtimes_page
from .ui_sidebar import NavSidebar
from .ui_workers import (
    ExtractWorker,
    ScanWorker,
    SteamDetectWorker,
    SteamOpWorker,
    SteamRunningWorker,
)
from .vdf_queue import BatchApplyResult, QueuedVdfEdit, VdfEditQueue, VdfQueueSaveError

INSTALL_MODE_KEY = "install/mode"  # the mode chosen last, offered first on the next install
_VDF_WATCH_MS = 5000  # how often queued Steam edits check whether Steam has closed
_PROBLEM_ROLE = Qt.ItemDataRole.UserRole + 2  # "exe_missing" / "disk_missing" / "proton_missing" / ""

# How versions before 0.32 stored the last presets (one setting each); still read once.
def _inside_any(path: Path, dirs: set[str] | list[str]) -> bool:
    if not dirs:
        return False
    dir_set = dirs if isinstance(dirs, set) else set(dirs)
    cur = os.path.normpath(str(path))
    while True:
        if cur in dir_set:
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


PAGE_INSTALL, PAGE_LIBRARY, PAGE_SAVES, PAGE_SETTINGS, PAGE_SYNC, PAGE_MAINT = range(6)
PAGE_RUNTIMES = 6  # section anchor within Settings
NAV_PAGES = (PAGE_LIBRARY, PAGE_INSTALL, PAGE_SAVES, PAGE_SYNC, PAGE_MAINT, PAGE_SETTINGS)
# Message bar keys about one tab's action; switching tabs clears them (updates and welcome stay).
_PAGE_MESSAGE_KEYS = ("notify", "scale")
SETTINGS_SECTIONS = (PAGE_RUNTIMES,)


def nav_tab_of(page: int) -> int:
    """The top tab that shows this page."""
    return NAV_PAGES.index(PAGE_SETTINGS if page in SETTINGS_SECTIONS else page)


class MainWindow(InstallFlow, LibraryFlow, SavesFlow, SettingsFlow, QMainWindow):
    """Main home2play application window."""

    # Built by ui_pages / ui_system (bound onto the window there).
    act_favorite: QAction
    game_action_buttons: dict[QAction, QPushButton]
    _install_mode_chosen: bool
    _standalone_launchers: tuple[bool, ...]
    _add_launch_options: str
    _install_mode_group: QButtonGroup
    _lib_filter_group: QButtonGroup
    _match_install_timer: QTimer
    _sandbox_prompt_open: bool
    act_ext_import_saves: QAction
    act_ext_to_steam: QAction
    add_exe_combo: QComboBox
    cleanup_space: StorageLabel
    btn_maint_games: QPushButton
    maint_games_list: QTableWidget
    lbl_maint_no_games: QLabel
    btn_maint_components: QPushButton
    install_space: StorageLabel
    library_space: StorageLabel
    add_library_combo: QComboBox
    add_name: QLineEdit
    btn_adopt_games: QPushButton
    act_bulk_optiscaler: QAction
    act_bulk_proton: QAction
    btn_cancel_extract: QPushButton
    btn_configure_game: QPushButton
    btn_copy_diag: QPushButton
    btn_extract: QPushButton
    btn_install: QPushButton
    act_game_art: QAction
    lbl_sgdb_state: QLabel
    act_all_art: QAction
    btn_all_games: QToolButton
    btn_game_saves: QPushButton
    btn_install_from_device: QPushButton
    btn_favorite: QToolButton
    btn_send_game: QPushButton
    btn_move_game: QPushButton
    btn_open_folder: QToolButton
    act_send_game: QAction
    btn_more_actions: QToolButton
    game_detail: QFrame
    library_splitter: SideSplitter
    lbl_game_cover: QLabel
    lbl_game_name: QLabel
    chip_game_source: QLabel
    chip_game_size: QLabel
    btn_mode_standalone: QPushButton
    btn_mode_steam: QPushButton
    install_mode_choices: QWidget
    lbl_install_mode: QLabel
    act_move_game: QAction
    btn_play_game: QPushButton
    launch_status_row: QWidget
    launch_status_bar: QProgressBar
    launch_status_label: QLabel
    btn_redetect_steam: QPushButton
    btn_reload: QPushButton
    btn_remove_existing: QPushButton
    act_remove_game: QAction
    chk_show_other_programs: QCheckBox
    btn_scan_folders: QPushButton
    lbl_hardware: QLabel
    lbl_hardware_notes: QLabel
    _hardware_form: QFormLayout
    btn_shortcut_desktop: QCheckBox
    btn_shortcut_menu: QCheckBox
    btn_shortcut_steam: QCheckBox
    btn_use_extracted: QPushButton
    btn_vdf_apply: QPushButton
    btn_vdf_clear: QPushButton
    chk_keep_in_place: QCheckBox
    chk_restart: QCheckBox
    extract_details_box: QWidget
    extract_log: QTextEdit
    extract_progress: QProgressBar
    extract_src: QLineEdit
    btn_scan_classify: QPushButton
    btn_scan_ignore: QPushButton
    games_list: QTableWidget
    lang_combo: QComboBox
    lbl_add_presets: QLabel
    lbl_library_count: QLabel
    lbl_mode_note: QLabel
    lbl_scan_folders_count: QLabel
    lbl_shortcuts_note: QLabel
    lbl_vdf_queue: QLabel
    lbl_library_details: QLabel
    lbl_game_problem: QLabel
    lbl_game_note: QLabel
    chip_game_status: QLabel
    chip_game_protondb: QLabel
    library_status_filter: QComboBox
    library_sort_combo: QComboBox
    act_game_note: QAction
    menu_game_status: Any
    menu_open_in: Any
    lbl_what_found: QLabel
    library_card: QWidget
    library_loading_state: QWidget
    library_search_input: QLineEdit
    preview_label: QLabel
    shortcuts_list: QTableWidget
    steam_match_combo: QComboBox
    steam_search_input: QLineEdit
    steam_status_lbl: QLabel
    _settings_system_form: QFormLayout
    steam_account_combo: QComboBox
    theme_combo: QComboBox
    unavailable_banner: QLabel
    desktop_only_banner: QLabel
    vdf_error_banner: QLabel
    vdf_queue_banner: QFrame
    _maint_candidates: list[CleanupCandidate]
    _maint_checked: dict[Path, bool]
    _maint_active_filter: str
    _maint_scanned: bool
    _maint_scan_req_id: int
    maint_saves: SaveReview
    _maint_filter_bar: QWidget
    _maint_filter_group: QButtonGroup
    maint_list: QTableWidget
    btn_maint_scan: QPushButton
    btn_maint_open_folder: QPushButton
    btn_maint_backup_saves: QPushButton
    btn_maint_toggle_filter: QPushButton
    btn_maint_clean_safe: QPushButton
    btn_maint_delete_selected: QPushButton
    lbl_maint_umu: QLabel
    lbl_maint_proton: QLabel
    lbl_maint_steamrt4: QLabel
    lbl_maint_mangohud: QLabel
    lbl_maint_disk: QLabel
    maint_title: QLabel
    maint_hint: QLabel
    lbl_maint_headline_size: QLabel
    lbl_maint_summary: QLabel
    maint_result_bar: QWidget
    lbl_maint_result: QLabel
    btn_remove_all: QPushButton
    btn_update_runtimes: QPushButton
    library_empty_state: QWidget
    library_no_results_state: QWidget
    message_bar: MessageBar
    busy_bar: QProgressBar
    library_grid: LibraryGridView
    _library_search_timer: QTimer
    btn_view_list: QPushButton
    btn_view_grid: QPushButton
    # Updates card (ui_updates.build_updates_card)
    lbl_updates_status: QLabel
    btn_updates_check: QPushButton
    chk_updates_auto: QCheckBox
    updates_rows: QWidget
    updates_grid: QGridLayout
    _update_results: dict
    _update_checks: dict
    _app_update_ready: tuple[str, Path, int] | None
    _updates_checking: bool
    _updates_cooldown: QTimer
    # Runtimes tab (ui_runtimes.py)
    btn_rt_proton_update: QPushButton
    btn_rt_umu_update: QPushButton
    btn_rt_mangohud_update: QPushButton
    chip_rt_proton: QLabel
    chip_rt_umu: QLabel
    chip_rt_mangohud: QLabel
    chip_rt_optiscaler: QLabel
    chip_rt_tools: QLabel
    _rt_proton_name_lbl: QLabel
    _rt_umu_name_lbl: QLabel
    lbl_rt_steam_proton: QLabel
    lbl_rt_optiscaler: QLabel
    lbl_rt_tools: QLabel
    lbl_rt_proton_note: QLabel
    lbl_rt_umu_note: QLabel
    lbl_rt_mangohud_note: QLabel
    # Backup/Sync page (ui_dialogs/save_sync_dialog.py)
    saves_banner: Banner
    lbl_saves_banner_empty: QLabel
    saves_list: QTableWidget
    lbl_saves_empty: QLabel
    chk_saves_orphans: QCheckBox
    btn_saves_details: QPushButton
    spin_save_keep: QSpinBox
    btn_save_refresh: QPushButton
    btn_saves_backup_missing: QPushButton
    btn_save_snapshot_now: QPushButton
    btn_save_restore_selected: QPushButton
    btn_save_open_folder: QPushButton
    btn_save_export: QPushButton
    btn_save_import: QPushButton
    act_save_export: QAction
    act_save_import: QAction
    btn_games_more: QToolButton
    _after_play_running: bool = False
    _steam_catchup_done: bool = False
    _save_sources_running: bool = False
    _save_sources_pending: bool = False
    _external_save_targets: list = []  # Steam/Hydra/UMU/Nexus games for Backup/Sync (filled by a worker)
    _save_sizes: dict = {}  # slug -> bytes of saves right now
    app: QApplication
    _smoke: bool
    _mount_search_roots: list[Path] | None
    settings: QSettings
    _first_run: bool
    paths: SteamPaths | None
    _steam_root_found: bool
    _steamos: bool
    _detected_games: list[DetectedGame]
    _standalone_games: list[StandaloneGame]
    _library_steam_games: dict[int, StandaloneGame]
    _external_games: list[ExternalLauncherGame]
    _steam_shortcuts: list[ShortcutEntry]
    _library_loaded: bool
    _active_workers: set[QThread]
    _closing_pending: bool
    _closed: bool
    _relaunch_after_close: Path | None
    _force_closing: bool
    _force_cancelling: bool
    _hidden_for_close: bool
    _close_force_timer: QTimer | None
    _busy_scopes: dict[str, int]
    _vdf_corrupt: bool
    _install_probe: int
    _vdf_queue: VdfEditQueue
    _vdf_steam_open: bool
    _vdf_checking: bool
    _vdf_applying: bool
    _vdf_auto_paused: bool
    _skip_vdf_close_prompt: bool
    _restart_prompt: QMessageBox | None
    _vdf_watch_timer: QTimer
    _auto_art_timer: QTimer
    _search_req_id: int
    _preview_req_id: int
    _maint_health_req_id: int
    _shortcuts_req_id: int
    _steam_detect_req_id: int
    _extract_worker: ExtractWorker | None
    _scan_worker: ScanWorker | None
    _initial_scan_pending: bool
    _scan_game_keys: dict[Path, str]
    _library_size_worker: SteamOpWorker | None
    _play: PlayMonitor
    _mount_poll_worker: SteamOpWorker | None
    _known_mounted_disks: frozenset[Path] | None
    _known_scan_disks: set[str]
    _known_external_libraries: frozenset[tuple[Path, str]] | None
    _mount_poll_timer: QTimer
    _last_extracted_dir: Path | None
    _all_detected_games: list[DetectedGame]
    _library_source_filter: str
    _settings_scroll: QScrollArea
    _settings_anchors: dict[int, QWidget]
    nav_tabs: QTabBar
    nav_sidebar: NavSidebar
    stack: QStackedWidget
    status_label: QLabel

    def __init__(self, app: QApplication, *, smoke: bool = False) -> None:
        super().__init__()
        self.app = app
        # --smoke-test: start every worker, but none of them walks the mounted disks (minutes on a
        # big disk or on the CI container's bind mounts); the app only has to start and close.
        self._smoke = smoke
        self._mount_search_roots: list[Path] | None = [] if smoke else None
        self.settings = open_settings(QSettings)
        for dead in ("library/zoom", "saves/zoom"):  # the zoom sliders are gone (0.60.4): drop what they stored
            self.settings.remove(dead)
        self._first_run = not self.settings.allKeys()  # before anything is saved
        _install_qt_translator(app, set_language(str(self.settings.value("language", "auto"))))
        self.paths: SteamPaths | None = None
        self._steam_root_found = False
        self._steamos = is_steamos()
        self._detected_games: list[DetectedGame] = []
        self._standalone_games: list[StandaloneGame] = []
        self._library_steam_games: dict[int, StandaloneGame] = {}
        self._external_games: list[ExternalLauncherGame] = []
        self._steam_shortcuts: list[ShortcutEntry] = []
        self._library_loaded = False  # the library table was filled at least once
        self._active_workers: set[QThread] = set()
        self._closing_pending = False
        self._closed = False
        self._relaunch_after_close: Path | None = None
        self._force_closing = False
        self._force_cancelling = False
        self._hidden_for_close = False  # closed while only read-only work ran: quit when it ends
        self._close_force_timer: QTimer | None = None
        self._busy_scopes: dict[str, int] = {}
        self._pending_after_play: dict[Path, SaveTarget] = {}
        self._vdf_corrupt = False
        self._install_probe = 0
        self._vdf_queue = VdfEditQueue(vdf_queue.default_queue_file())
        self._vdf_steam_open = False  # last poll saw Steam running while edits were queued
        self._vdf_checking = False
        self._vdf_applying = False
        self._vdf_auto_paused = False  # an automatic apply failed: wait for the user
        self._skip_vdf_close_prompt = False  # set when restarting into an update: the queue stays saved
        self._restart_prompt: QMessageBox | None = None
        self._vdf_watch_timer = QTimer(self)
        self._vdf_watch_timer.setInterval(_VDF_WATCH_MS)
        self._vdf_watch_timer.timeout.connect(self._vdf_watch_tick)
        self._auto_art_timer = QTimer(self)
        self._auto_art_timer.setSingleShot(True)
        self._auto_art_timer.setInterval(350)
        self._auto_art_timer.timeout.connect(self._auto_search_steam_art)
        self._search_req_id = 0
        self._preview_req_id = 0
        self._maint_health_req_id = 0
        self._shortcuts_req_id = 0
        self._steam_detect_req_id = 0
        self._extract_worker: ExtractWorker | None = None
        self._scan_worker: ScanWorker | None = None
        self._initial_scan_pending = True
        self._scan_game_keys: dict[Path, str] = {}
        self._library_size_worker: SteamOpWorker | None = None
        self._library_size_timer = QTimer(self)
        self._library_size_timer.setSingleShot(True)
        self._library_size_timer.setInterval(200)
        self._library_size_timer.timeout.connect(self._start_library_measurement)
        self._play = PlayMonitor(self)
        self.lan_service = LanService()
        self._play.changed.connect(self._on_play_changed)
        self._play.failed.connect(self._on_play_failed)
        self._play.timed_out.connect(self._on_play_timed_out)
        self._play.session_ended.connect(self._on_play_session_ended)
        self._play.steam_session_ended.connect(self._on_steam_session_ended)

        self.setWindowTitle(f"{__app_name__} v{__version__}")
        self.resize(1080, 700)
        self.setMinimumSize(840, 560)
        # PySide inspects module sources on import. Reuse that memory for widgets.
        linecache.clearcache()
        self._build_ui()
        self._setup_mount_poll()
        self._apply_saved_theme()
        self._redetect_steam()
        if not smoke and self._first_run:
            from .ui_system import show_welcome

            QTimer.singleShot(800, self, lambda: show_welcome(self))
        elif not smoke:
            from .ui_updates import AUTO_CHECK_DELAY_MS, auto_check_updates

            QTimer.singleShot(AUTO_CHECK_DELAY_MS, self, lambda: auto_check_updates(self))

    _NOTIFY_SUCCESS_MS = 15000  # successes fade; info, warnings and errors stay until closed

    def notify(self, text: str, level: str = "success") -> None:
        """News that needs no answer: the message bar, not a modal box (KDE HIG inline message).

        When one of our dialogs is open on top, the bar would be hidden behind it, so the
        message goes in a box over that dialog instead.
        """
        if self._closing_pending or not text:
            return
        parent = _dialog_parent(self)
        if parent is not self:
            box = PlainMessageBox.warning if level in ("warning", "error") else PlainMessageBox.information
            box(parent, __app_name__, text)
            return
        timeout = self._NOTIFY_SUCCESS_MS if level == "success" else 0
        self.message_bar.show_message(text, level, key="notify", timeout_ms=timeout)

    def _warn_legacy_hooks(self, names: list[str]) -> None:
        if self._closed or self._closing_pending:
            return
        text = "\n\n".join(tr("standalone.hooks_removed_notice", name=name) for name in names)
        box = QMessageBox(QMessageBox.Icon.Warning, __app_name__, text, QMessageBox.StandardButton.Ok, self)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setWindowModality(Qt.WindowModality.NonModal)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.show()

    def _track_worker(self, worker: QThread) -> None:
        """Keep a strong reference to running QThreads until finished to prevent Qt SIGABRT."""
        worker.setParent(self)
        self._active_workers.add(worker)

        def _cleanup() -> None:
            self._active_workers.discard(worker)
            for attr in (
                "_extract_worker",
                "_scan_worker",
                "_library_size_worker",
            ):
                if getattr(self, attr, None) is worker:
                    setattr(self, attr, None)
            worker.deleteLater()
            if self._closing_pending and not self._running_workers():
                if self._close_force_timer is not None:
                    self._close_force_timer.stop()
                self._closing_pending = False
                self._force_cancelling = False
                self.close()

        worker.finished.connect(_cleanup)
        if hasattr(worker, "closed_steam") or hasattr(worker, "restart_failed"):
            worker.finished.connect(lambda: self._maybe_offer_steam_restart(worker))

    _FORCE_CANCEL_GRACE_MS = 10000

    def _active_write_op_names(self, running: list[QThread]) -> list[str]:
        fallback = {
            "ExtractWorker": tr("install.btn_extract"),
            "StandaloneInstallWorker": tr("install.btn_install"),
            "AppUpdateDownloadWorker": tr("updates.btn_check"),
            "RuntimeUpdateWorker": tr("updates.btn_apply", count=1),
            "WinetricksWorker": tr("library.btn_winetricks"),
            "RunExeInPrefixWorker": tr("library.btn_run_exe_in_prefix"),
            "MaintDeleteWorker": tr("maint.cleanup_title"),
            "MaintBackupWorker": tr("maint.backup_running"),
            "MaintScanWorker": tr("maint.btn_scan"),
            "AdoptWorker": tr("adopt.btn_open"),
            "PkexecWorker": tr("runtime.bwrap_fix_btn"),
        }
        names: list[str] = []
        if self._vdf_applying:
            names.append(tr("vdf_queue.btn_apply"))
        for w in running:
            if getattr(w, "read_only", False):
                continue
            label = str(getattr(w, "op_name", "") or fallback.get(type(w).__name__, "") or type(w).__name__)
            if label not in names:
                names.append(label)
        return names

    def _running_workers(self) -> list[QThread]:
        running = []
        for worker in list(self._active_workers):
            try:
                if worker.isRunning():
                    running.append(worker)
            except RuntimeError:  # a nested Qt event loop can process deleteLater
                self._active_workers.discard(worker)
        return running

    def _cancel_running_workers(self) -> None:
        for worker in self._running_workers():
            try:
                cancel = getattr(worker, "cancel", None)
                (cancel if callable(cancel) else worker.requestInterruption)()
            except RuntimeError:
                continue

    def _on_close_force_timeout(self) -> None:
        if not self._closing_pending:
            return
        running = self._running_workers()
        if not running and not self._vdf_applying:
            self._closing_pending = False
            self._force_cancelling = False
            self.close()
            return
        if self._force_cancelling:
            ops_text = ", ".join(self._active_write_op_names(running)) or tr("status.closing_op_unknown")
            force = ask_yes_no(_dialog_parent(self), tr("status.closing_still_running_prompt", ops=ops_text))
            if not self._closing_pending:
                return
            running = self._running_workers()
            if force:
                if running or self._vdf_applying:
                    logging.warning(
                        "User forced exit with write workers still running after %d ms: %s",
                        self._FORCE_CANCEL_GRACE_MS,
                        [type(w).__name__ for w in running],
                    )
                    self._force_closing = True
                self._closing_pending = False
                self._force_cancelling = False
                self.close()
            elif (running or self._vdf_applying) and self._close_force_timer is not None:
                self._close_force_timer.start(self._FORCE_CANCEL_GRACE_MS)
            return
        if self._only_read_only_work():  # scans/checks only read, so abandon them without asking
            logging.warning("Read-only workers still running after close: %s", [type(w).__name__ for w in running])
            self._cancel_running_workers()
            self._force_closing = True
            self._closing_pending = False
            self.close()
            return
        ops_text = ", ".join(self._active_write_op_names(running)) or tr("status.closing_op_unknown")
        confirmed = ask_yes_no(_dialog_parent(self), tr("status.closing_force_prompt", ops=ops_text))
        if not self._closing_pending:
            return
        running = self._running_workers()
        if not running and not self._vdf_applying:
            self._closing_pending = False
            self.close()
            return
        if confirmed:
            self._force_cancelling = True
            self.status_label.setText(tr("status.cancelling"))
            self._cancel_running_workers()
            if self._close_force_timer is not None:
                self._close_force_timer.start(self._FORCE_CANCEL_GRACE_MS)
        elif self._close_force_timer is not None:
            self._close_force_timer.start(5000)

    _READ_ONLY_CLOSE_GRACE_MS = 10000

    def _quit_if_hidden_for_close(self) -> None:
        # Closing a window that is already hidden does not end the event loop by itself.
        if self._hidden_for_close:
            QCoreApplication.quit()

    def _only_read_only_work(self) -> bool:
        """True when everything still running only reads (scans, sizes, checks): nothing to lose."""
        running = self._running_workers()
        return bool(running) and not self._vdf_applying and all(getattr(w, "read_only", False) for w in running)

    def _defer_close_for_workers(self, event: QCloseEvent) -> None:
        """Wait for background workers before closing and arm the force-close timer.

        When they only read (the scans started with the window), the window goes away at once
        and the process ends as soon as they stop; there is nothing to wait for on screen.
        """
        self._closing_pending = True
        running = sorted(type(w).__name__ for w in self._running_workers())
        read_only = self._only_read_only_work()
        logging.info(
            "Close waits for %s%s", ", ".join(running) or "a Steam write", " (window hidden)" if read_only else ""
        )
        if read_only:
            self._hidden_for_close = True
            self.hide()
        else:
            self.status_label.setText(tr("status.closing_wait"))
        if self._close_force_timer is None:
            self._close_force_timer = QTimer(self)
            self._close_force_timer.setSingleShot(True)
            self._close_force_timer.timeout.connect(self._on_close_force_timeout)
        if not self._close_force_timer.isActive():
            self._close_force_timer.start(self._READ_ONLY_CLOSE_GRACE_MS if read_only else 5000)
        event.ignore()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._closed:
            super().closeEvent(event)
            return
        if self._force_closing:
            self._closed = True
            if hasattr(self, "sync_page"):
                self.sync_page.on_leave()
            self.lan_service.stop_all()
            self._play.release()
            super().closeEvent(event)
            self._quit_if_hidden_for_close()
            return
        if self._vdf_applying:
            # Never cancel or double-prompt while an async VDF queue write is in flight.
            self._defer_close_for_workers(event)
            return
        for w in self._running_workers():
            if getattr(w, "read_only", False):
                try:
                    cancel = getattr(w, "cancel", None)
                    (cancel if callable(cancel) else w.requestInterruption)()
                except RuntimeError:
                    continue
        if self._running_workers():
            self._defer_close_for_workers(event)
            return
        if (
            self._vdf_queue.pending_count() > 0
            and self.paths is not None
            and not self._skip_vdf_close_prompt
            and not is_gamescope_session()
        ):
            box = QMessageBox(self)
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle(__app_name__)
            box.setText(tr("vdf_queue.close_prompt", count=self._vdf_queue.pending_count()))
            btn_apply = box.addButton(tr("vdf_queue.btn_apply_exit"), QMessageBox.ButtonRole.AcceptRole)
            btn_later = box.addButton(tr("vdf_queue.btn_later_exit"), QMessageBox.ButtonRole.RejectRole)
            btn_cancel = box.addButton(QMessageBox.StandardButton.Cancel)
            box.setDefaultButton(btn_apply)
            box.exec()
            clicked = box.clickedButton()
            box.deleteLater()
            if clicked == btn_cancel or clicked not in (btn_apply, btn_later):
                event.ignore()
                return
            if clicked == btn_apply:
                if self.paths is None:
                    PlainMessageBox.warning(_dialog_parent(self), __app_name__, tr("add.steam_missing"))
                    event.ignore()
                    return
                event.ignore()

                def _after_apply(ok: bool) -> None:
                    if ok and self._vdf_queue.pending_count() == 0:
                        self._skip_vdf_close_prompt = True
                        self.close()

                self._apply_vdf_queue(on_done=_after_apply)
                return
            self._skip_vdf_close_prompt = True
        if self._close_force_timer is not None:
            self._close_force_timer.stop()
        self._auto_art_timer.stop()
        self._vdf_watch_timer.stop()
        mount_poll = getattr(self, "_mount_poll_timer", None)
        if mount_poll is not None:
            mount_poll.stop()
        updates_cd = getattr(self, "_updates_cooldown", None)
        if updates_cd is not None:
            updates_cd.stop()
        search_timer = getattr(self, "_library_search_timer", None)
        if search_timer is not None:
            search_timer.stop()
        lib_size_timer = getattr(self, "_library_size_timer", None)
        if lib_size_timer is not None:
            lib_size_timer.stop()
        match_timer = getattr(self, "_match_install_timer", None)
        if match_timer is not None:
            match_timer.stop()
        if getattr(self, "_app_state_connected", False):
            self._app_state_connected = False
            app_inst = QApplication.instance()
            if app_inst is not None:
                try:
                    app_inst.applicationStateChanged.disconnect(self._on_app_state_changed)  # type: ignore[attr-defined]
                except (RuntimeError, TypeError):
                    pass
        if hasattr(self, "sync_page"):
            self.sync_page.on_leave()
        self.lan_service.stop_all()
        self._play.release()  # stop following running games; they keep running
        self._closed = True
        super().closeEvent(event)
        self._quit_if_hidden_for_close()
        updated_path, self._relaunch_after_close = self._relaunch_after_close, None
        if updated_path is not None:
            guard = getattr(self, "_single_instance", None)
            if guard is not None:
                guard.release()
            try:
                relaunch_appimage(updated_path)
            except OSError:
                logging.exception("Could not relaunch updated AppImage")

    def _open_devices_dialog(self) -> None:
        from .ui_dialogs.devices_dialog import open_devices_dialog

        open_devices_dialog(self)

    def _open_receive_game_dialog(self) -> None:
        from .ui_dialogs.game_transfer_dialog import open_receive_game_dialog

        open_receive_game_dialog(self)

    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("ContentArea")
        shell = QVBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        brand_strip = QFrame()  # thin gradient line along the top: the app's signature color
        brand_strip.setObjectName("BrandStrip")
        brand_strip.setFixedHeight(3)
        shell.addWidget(brand_strip)

        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(22, 20, 22, 14)
        right_layout.setSpacing(12)

        def _wrap_scroll(w: QWidget) -> QScrollArea:
            sa = FitScrollArea()
            sa.setWidgetResizable(True)
            sa.setFrameShape(QFrame.Shape.NoFrame)
            sa.setWidget(w)
            make_elastic(w)
            return sa

        # The QTabBar is the hidden model; the sidebar shows it.
        self.nav_tabs = QTabBar(central)
        self.nav_tabs.setObjectName("NavTabs")
        self.nav_tabs.setExpanding(False)
        self.nav_tabs.setDrawBase(False)
        self.nav_tabs.setAccessibleName(tr("nav.tabs_accessible_name"))
        self.nav_tabs.setAccessibleDescription(tr("nav.tabs_accessible_desc"))
        for idx, label in enumerate(
            (tr("nav.library"), tr("nav.install"), tr("nav.saves"), tr("nav.sync"),
             tr("nav.cleanup"), tr("nav.settings"))
        ):
            self.nav_tabs.addTab(label)
            self.nav_tabs.setAccessibleTabName(idx, label)
        self.nav_tabs.hide()
        logo_file = _resolve_asset_path("icon.png")
        self.nav_sidebar = NavSidebar(
            self.nav_tabs, "home2play", f"v{__version__}", QPixmap(str(logo_file)) if logo_file else None
        )
        self.message_bar = MessageBar()  # inline news that needs no answer (instead of a modal box)
        right_layout.addWidget(self.message_bar)
        self.stack = QStackedWidget()
        install_area = _wrap_scroll(self._build_extract_page())
        self.stack.addWidget(install_area)  # PAGE_INSTALL
        # The artwork preview and the found-games table give up height on a short window.
        install_area._scale = ScaleWithViewport(  # type: ignore[attr-defined]
            install_area, [(self.preview_label, 0.28, 110, 210), (self.games_list, 0.14, 70, 120)]
        )
        library_area = _wrap_scroll(self._build_library_page())
        self.stack.addWidget(library_area)  # PAGE_LIBRARY
        from .ui_pages import fit_card_to_viewport

        fit_card_to_viewport(library_area, self.library_card)
        saves_area = _wrap_scroll(self._build_saves_page())
        self.stack.addWidget(saves_area)  # PAGE_SAVES
        saves_area._scale = ScaleWithViewport(  # type: ignore[attr-defined]
            saves_area, [(self.saves_list, 0.42, 110, 330)]
        )
        appearance_section = build_appearance_card(self)
        runtimes_section = build_runtimes_page(self)  # its labels are filled by the health check
        backup_section = build_backup_diagnostics_card(self)
        settings_body, settings_lay = page_layout(tr("settings.page_title"), tr("settings.page_subtitle"))
        for section in (appearance_section, runtimes_section, backup_section):
            settings_lay.addWidget(section)
        settings_lay.addStretch(1)
        self._settings_scroll = _wrap_scroll(settings_body)
        self._settings_anchors = {PAGE_RUNTIMES: runtimes_section}
        self.stack.addWidget(self._settings_scroll)  # PAGE_SETTINGS
        from .ui_sync_page import build_sync_page

        self.sync_page = build_sync_page(self)
        self.stack.addWidget(_wrap_scroll(self.sync_page))  # PAGE_SYNC
        self.stack.addWidget(_wrap_scroll(self._build_maintenance_page()))  # PAGE_MAINT
        self.stack.setCurrentIndex(PAGE_LIBRARY)  # always open on the Library (no jump after the scan)
        self.nav_tabs.setCurrentIndex(NAV_PAGES.index(PAGE_LIBRARY))
        self.nav_tabs.currentChanged.connect(self._on_nav_tab_changed)
        QApplication.instance().applicationStateChanged.connect(self._on_app_state_changed)  # type: ignore[union-attr]
        self._app_state_connected = True
        # Ctrl+Tab / Ctrl+Shift+Tab: next / previous tab, in a loop (after the last comes the first).
        for keys, step in ((QKeySequence.StandardKey.NextChild, 1), (QKeySequence.StandardKey.PreviousChild, -1)):
            shortcut = QShortcut(keys, self)  # every binding of the platform (Ctrl+Tab, Ctrl+F6…)
            shortcut.activated.connect(lambda s=step: self._cycle_nav_tab(s))
        self.stack.currentChanged.connect(self._on_stack_tab_changed)
        right_layout.addWidget(self.stack)

        self.status_label = QLabel(tr("status.ready"))
        self.status_label.setObjectName("MutedText")
        self.status_label.setWordWrap(True)
        self.busy_bar = QProgressBar()  # moving bar while any background operation runs
        self.busy_bar.setRange(0, 0)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setFixedSize(96, 8)
        self.busy_bar.setAccessibleName(tr("status.busy"))
        self.busy_bar.setVisible(False)
        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        status_row.addWidget(self.busy_bar, 0, Qt.AlignmentFlag.AlignVCenter)
        status_row.addWidget(self.status_label, 1)
        right_layout.addLayout(status_row)

        body.addWidget(self.nav_sidebar)
        body.addWidget(right, 1)
        shell.addLayout(body, 1)
        self.setCentralWidget(central)
        self._update_steam_mode_ui()

    def _update_steam_status_style(self) -> None:
        """Apply subtle semantic color to the sidebar Steam status label."""
        name = "SteamReady" if self.paths else ("SteamWarning" if self._steam_root_found else "SteamUnavailable")
        self.steam_status_lbl.setObjectName(name)
        style = self.steam_status_lbl.style()
        style.unpolish(self.steam_status_lbl)
        style.polish(self.steam_status_lbl)

    def _show_page(self, idx: int) -> None:
        page = PAGE_SETTINGS if idx in SETTINGS_SECTIONS else idx
        self.nav_tabs.setCurrentIndex(nav_tab_of(page))
        self.stack.setCurrentIndex(page)
        anchor = self._settings_anchors.get(idx)
        if anchor is not None:  # a section of Settings: scroll the page to it
            bar = self._settings_scroll.verticalScrollBar()
            QTimer.singleShot(0, self, lambda: bar.setValue(anchor.y()))  # a direct child of the page body

    def _cycle_nav_tab(self, step: int) -> None:
        if self.nav_tabs.isEnabled():
            self.nav_tabs.setCurrentIndex((self.nav_tabs.currentIndex() + step) % self.nav_tabs.count())

    def _on_nav_tab_changed(self, tab: int) -> None:
        # News about the tab being left (an action's result) must not follow the user to other tabs.
        for key in _PAGE_MESSAGE_KEYS:
            self.message_bar.dismiss(key)
        self.stack.setCurrentIndex(NAV_PAGES[tab])

    def _on_stack_tab_changed(self, idx: int) -> None:
        """Refresh Saves list, Sync page lease or Maintenance metrics when their page opens."""
        if hasattr(self, "sync_page"):
            if idx == PAGE_SYNC:
                self.sync_page.on_enter()
            else:
                self.sync_page.on_leave()
        if idx == PAGE_SAVES:
            self._refresh_saves_list()
        elif idx == PAGE_MAINT:
            refresh_maint_games_list(self)
            refresh_maintenance_health(self)
            if not self._maint_scanned and not self._smoke and not self._scope_busy("maint"):
                scan_maintenance_cleanup(self, interactive=False)
        elif idx == PAGE_SETTINGS:
            refresh_maintenance_health(self)
        QTimer.singleShot(0, self, lambda i=idx: self._focus_page_panel(i))

    def _focus_page_panel(self, idx: int) -> None:
        if self._closing_pending or self.stack.currentIndex() != idx:
            return
        target: QWidget | None = None
        if idx == PAGE_LIBRARY:
            if self.library_grid.isVisible():
                target = self.library_grid
            elif self.shortcuts_list.isVisible():
                target = self.shortcuts_list
            else:
                target = self.library_search_input
        elif idx == PAGE_INSTALL:
            target = self._install_focus_target()
        elif idx == PAGE_SAVES:
            target = getattr(self, "btn_save_snapshot_now", None)
        elif idx == PAGE_SYNC:
            target = getattr(self.sync_page, "btn_sync_all", None) if hasattr(self, "sync_page") else None
        elif idx == PAGE_MAINT:
            target = self.btn_maint_scan
        elif idx == PAGE_SETTINGS:
            target = getattr(self, "_settings_scroll", None)
        if target is not None and target.isVisible() and target.isEnabled():
            target.setFocus()

    def _format_steam_status_text(self) -> str:
        """Return localized sidebar status text for the current Steam detection state."""
        if self.paths:
            return tr("status.steam_id", id=self.paths.user_id)
        if self._steam_root_found:
            return tr("status.steam_needs_login")
        return tr("status.steam_not_detected")

    def _redetect_steam(self) -> None:
        """Re-scan Steam paths in a background worker and update all adaptive UI states."""
        if self._closing_pending:
            return
        self._steam_detect_req_id += 1
        req_id = self._steam_detect_req_id
        self._shortcuts_req_id += 1
        shortcuts_req_id = self._shortcuts_req_id

        def _on_detected(
            r_id: int,
            sc_req_id: int,
            paths: SteamPaths | None,
            steam_root_found: bool,
            entries: list[ShortcutEntry],
            standalone_games: list[StandaloneGame],
            external_games: list[ExternalLauncherGame],
            vdf_err: str,
            runner_labels: dict[tuple[str, str], str],
        ) -> None:
            if self._closing_pending or r_id != self._steam_detect_req_id:
                return
            self.paths = paths
            self._steam_root_found = steam_root_found
            self._on_vdf_queue_paths_ready()
            status_text = self._format_steam_status_text()
            self.steam_status_lbl.setText(status_text)
            self._refresh_steam_account_selector()
            self._update_steam_status_style()
            self._update_steam_mode_ui()
            self.status_label.setText(status_text)
            if sc_req_id == self._shortcuts_req_id:
                self._apply_shortcuts_data(
                    paths,
                    entries,
                    standalone_games,
                    external_games,
                    vdf_err,
                    runner_labels=runner_labels,
                )

        preferred_uid = str(self.settings.value("steam/user_id", "") or "").strip() or None

        def _resolve_paths() -> SteamPaths | None:
            return resolve_steam_paths(user_id=preferred_uid)

        worker = SteamDetectWorker(
            req_id,
            shortcuts_req_id,
            resolve_steam_paths_fn=_resolve_paths,
            find_steam_root_fn=find_steam_root,
            load_shortcuts_fn=load_shortcuts,
            list_standalone_games_fn=(
                (lambda: list_standalone_games(get_games_dir())) if self._smoke else list_standalone_games
            ),
            scan_external_launcher_games_fn=scan_external_launcher_games,
        )
        self._track_worker(worker)
        worker.ready.connect(_on_detected)
        worker.hooks_removed.connect(self._warn_legacy_hooks)
        worker.failed.connect(self._on_background_failed)
        worker.finished.connect(self._maybe_start_initial_scan)
        worker.start()

    def _update_steam_mode_ui(self) -> None:
        """Adapt Add/Extract/Library/Maintenance controls for Steam vs Standalone-only mode."""
        self._apply_install_mode_ui(follow_default=True)
        apply_runtimes_mode(self)
        self._update_steam_status_style()

    def _setup_mount_poll(self) -> None:
        """Poll removable disks without waiting on their filesystems in the UI."""
        self._mount_poll_worker: SteamOpWorker | None = None
        self._known_mounted_disks: frozenset[Path] | None = None
        self._known_scan_disks: set[str] = set()
        self._known_external_libraries: frozenset[tuple[Path, str]] | None = None
        self._mount_poll_timer = QTimer(self)
        self._mount_poll_timer.setInterval(5000)
        from .ui_library_grid import check_cache_pressure

        self._mount_poll_timer.timeout.connect(check_cache_pressure)
        self._mount_poll_timer.timeout.connect(self._poll_mounted_disks)
        # The first poll (it also fills the install-target libraries) starts after the Library's first load:
        # running it alongside that load slowed big libraries by ~1 s. If that load hangs (a slow disk),
        # start anyway after 5 s so the install targets do not stay empty.
        QTimer.singleShot(5000, self, self._start_mount_poll)

    def _start_mount_poll(self) -> None:
        if self._closing_pending or self._closed or self._mount_poll_timer.isActive():
            return
        self._mount_poll_timer.start()
        self._poll_mounted_disks()

    def _poll_mounted_disks(self) -> None:
        if self._closing_pending or self._closed or self._steam_busy or self._mount_poll_worker is not None:
            return
        roots = self._mount_search_roots
        previous_disks = self._known_mounted_disks
        previous_libs = self._known_external_libraries

        def _snapshot() -> object:
            mounts = list_mount_points(roots)
            libraries: set[tuple[Path, str]] = set()
            empty_disks: list[Path] = []
            for mount in mounts:
                found = disk_libraries(mount)
                if not found:
                    empty_disks.append(mount)
                libraries.update((root, str(data["id"])) for root, data in found)
            current_disks = frozenset(mounts)
            current_libs = frozenset(libraries)
            scan_disks: dict[str, Path] = {}
            if not self._smoke:
                mountinfo = scanner._read_mountinfo()
                disks = mounted_disks(mountinfo)
                if disks:
                    scan_disks = {key: disk for disk, key in folder_keys(disks, mountinfo).items()}
            if (current_disks, current_libs) == (previous_disks, previous_libs):
                return scan_disks, None
            libs = discover_libraries(roots, mount_points=mounts)
            return scan_disks, (current_disks, current_libs, libs, empty_disks, list_unavailable_games(libs))

        def _apply(result: Any) -> None:
            if result is None or self._closing_pending or self._closed or self._steam_busy:
                return
            scan_disks, library_snapshot = result
            self._notify_new_scan_disks(scan_disks)
            if library_snapshot is None:
                return
            disks, libraries, libs, empty_disks, unavailable = library_snapshot
            self._known_mounted_disks = disks
            self._known_external_libraries = libraries
            self._show_libraries(libs, empty_disks, unavailable)
            if previous_libs is None:
                return
            lost = previous_libs - libraries
            returned = libraries - previous_libs
            if not lost and not returned:
                return
            self._refresh_shortcuts(refresh_libraries=False)
            if lost and not returned:
                self.notify(tr("library.disk_removed_notice"), "warning")
            elif returned and not lost:
                self.notify(tr("library.disk_added_notice"), "info")
            else:
                self.notify(tr("library.disks_changed_notice"), "info")

        def _finished() -> None:
            self._mount_poll_worker = None

        worker = SteamOpWorker(_snapshot, read_only=True)
        self._mount_poll_worker = worker
        self._track_worker(worker)
        worker.finished_ok.connect(_apply)
        worker.finished.connect(_finished)
        worker.start()

    def _probe_network_available(self) -> bool:
        """Run is_network_available() on a worker thread so Qt stays responsive during DNS/socket waits."""
        result: list[bool] = [False]
        done: list[bool] = [False]
        loop = QEventLoop(self)
        worker = SteamOpWorker(lambda: bool(is_network_available()), read_only=True)
        self._track_worker(worker)

        def _ok(val: object) -> None:
            result[0] = bool(val)
            done[0] = True
            loop.quit()

        def _stop(_err: object = None) -> None:
            done[0] = True
            loop.quit()

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_stop)
        worker.finished.connect(_stop)
        worker.start()
        if not done[0]:
            loop.exec(QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents)
        return result[0]

    def _check_standalone_runtime_online(self, *, require_umu: bool = True) -> bool:
        """Ask whether to proceed when a required runtime is missing and connectivity is unknown."""
        from .runtime_manager import find_system_umu_run

        missing_parts: list[str] = []
        if not list_umu_proton_dirs():
            missing_parts.append("UMU-Proton")
        if require_umu and find_system_umu_run() is None and not get_umu_run_path().is_file():
            missing_parts.append("umu-launcher")
        if not missing_parts or self._probe_network_available():
            return True
        if self._closing_pending or self._closed:
            return False
        box = QMessageBox(
            QMessageBox.Icon.Warning, __app_name__,
            tr("standalone.offline_runtime_missing", missing=" + ".join(missing_parts)),
            QMessageBox.StandardButton.Cancel, _dialog_parent(self),
        )
        box.setTextFormat(Qt.TextFormat.PlainText)
        proceed = box.addButton(tr("standalone.offline_continue"), QMessageBox.ButtonRole.AcceptRole)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        box.exec()
        confirmed = box.clickedButton() is proceed
        box.deleteLater()
        return confirmed

    @property
    def mode_env(self) -> ModeEnv:
        """Which modes this system offers (SteamOS: Steam only; no Steam: Standalone only)."""
        return ModeEnv(steamos=self._steamos, steam=self.paths is not None)

    def should_queue_vdf_edits(self) -> bool:
        """Queue Steam VDF edits whenever Steam is running (Gaming Mode or Desktop Mode).

        In Desktop Mode the top banner lets the user batch multiple edits and apply all of them
        with a single Steam restart, or auto-applies as soon as Steam is closed.
        """
        return self.paths is not None and (is_gamescope_session() or is_steam_running())

    def enqueue_vdf_edit(self, edit: QueuedVdfEdit, *, trigger_watch: bool = True) -> bool:
        """Enqueue a VDF edit; it is applied once Steam is closed.

        Returns False (after telling the user) when the queue could not be saved: the edit is
        then not pending, so callers must not announce it as waiting.
        """
        if self.paths is not None:
            payload = dict(edit.payload)
            path_user_id = getattr(self.paths, "user_id", None)
            path_steam_root = getattr(self.paths, "steam_root", None)
            if not payload.get("user_id") and path_user_id:
                payload["user_id"] = str(path_user_id)
            if not payload.get("steam_root") and path_steam_root is not None:
                payload["steam_root"] = str(path_steam_root)
            if payload != edit.payload:
                edit = replace(edit, payload=payload)
        try:
            self._vdf_queue.enqueue(edit)
        except VdfQueueSaveError as exc:
            msg = tr("vdf_queue.save_failed", name=edit.label or str(edit.appid_u32), err=str(exc))
            self.status_label.setText(msg.splitlines()[0])
            if not self._closing_pending:
                PlainMessageBox.warning(_dialog_parent(self), __app_name__, msg)
            return False
        self._vdf_auto_paused = False
        self._update_vdf_queue_banner()
        if trigger_watch:
            self._vdf_watch_tick()
        return True

    def _report_vdf_queue_load_problem(self) -> None:
        """Tell the user once when the saved Steam edit queue could not be read as it was."""
        problem = self._vdf_queue.load_problem
        if problem is None:
            return
        self._vdf_queue.load_problem = None
        kept = str(problem.preserved) if problem.preserved is not None else tr("vdf_queue.load_not_kept")
        if problem.kind == "future_version":
            msg = tr("vdf_queue.load_future", kept=kept)
        elif problem.kind == "invalid_entries":
            msg = tr("vdf_queue.load_partial", kept_count=problem.kept, dropped=problem.dropped, kept=kept)
        else:
            msg = tr("vdf_queue.load_unreadable", kept=kept)
        logging.warning("Steam edit queue: %s", msg)
        self.status_label.setText(msg.splitlines()[0])
        self.notify(msg, "warning")

    def _on_vdf_queue_paths_ready(self) -> None:
        """Steam was (re)detected: pick up edits saved earlier (e.g. in Gaming Mode) and apply if Steam is closed."""
        if self._busy_count == 0:  # never swap the list under a running apply
            self._vdf_queue.reload()
        self._report_vdf_queue_load_problem()
        self._vdf_auto_paused = False
        self._update_vdf_queue_banner()
        self._vdf_watch_tick()

    def _update_vdf_queue_banner(self) -> None:
        count = self._vdf_queue.pending_count()
        if count <= 0 or self.paths is None:
            self.vdf_queue_banner.setVisible(False)
            self._vdf_watch_timer.stop()
            self._vdf_steam_open = False
            return
        gaming = is_gamescope_session()
        if gaming:
            text = tr("vdf_queue.banner_gaming", count=count)
        elif self._vdf_steam_open:
            text = tr("vdf_queue.banner_waiting", count=count)
        else:
            text = tr("vdf_queue.banner_text", count=count)
        self.lbl_vdf_queue.setText(text)
        self.btn_vdf_apply.setVisible(not gaming)
        self.vdf_queue_banner.setVisible(True)
        if gaming:
            self._vdf_watch_timer.stop()
        elif not self._vdf_watch_timer.isActive():
            self._vdf_watch_timer.start()

    def _vdf_watch_tick(self) -> None:
        """Poll (off the UI thread) whether Steam is closed; queued edits apply as soon as it is."""
        if (
            self._vdf_checking
            or self._vdf_applying
            or self._vdf_auto_paused
            or self._closed
            or self._closing_pending
            or self._busy_count > 0
            or not self.paths
            or self._vdf_corrupt
            or is_gamescope_session()
            or self._vdf_queue.pending_count() <= 0
        ):
            return
        self._vdf_checking = True
        worker = SteamRunningWorker()
        self._track_worker(worker)

        def _done(running: bool) -> None:
            self._vdf_checking = False
            prev_steam_open = self._vdf_steam_open
            self._vdf_steam_open = running
            self._update_vdf_queue_banner()
            if (
                not running
                and not self._closed
                and not self._closing_pending
                and not self._vdf_auto_paused
                and not self._vdf_applying
                and not self._vdf_corrupt
                and self._busy_count == 0
                and self.paths is not None
                and self._vdf_queue.pending_count() > 0
                and not is_gamescope_session()
            ):
                self._auto_apply_vdf_queue(offer_restart=prev_steam_open)

        def _failed(err: str) -> None:
            self._vdf_checking = False
            logging.warning("Steam running check failed; keeping VDF edits queued: %s", err)

        worker.ready.connect(_done)
        worker.failed.connect(_failed)
        worker.start()

    def _auto_apply_vdf_queue(self, offer_restart: bool | None = None) -> None:
        """Apply the queue now that Steam is closed (never while it runs)."""
        paths = self.paths
        queue = self._vdf_queue
        if (
            paths is None
            or self._vdf_applying
            or self._vdf_corrupt
            or self._busy_count > 0
            or queue.pending_count() <= 0
        ):
            return
        should_offer_restart = self._vdf_steam_open if offer_restart is None else offer_restart

        def _apply() -> object:
            if is_steam_running():  # Steam was started again since the poll: keep waiting
                return None
            res = queue.apply_all(paths, steam_running=is_steam_running)  # checked again under the locks
            return None if getattr(res, "steam_running", False) else res

        self._vdf_applying = True
        self._begin_busy()
        worker = SteamOpWorker(_apply)
        self._track_worker(worker)

        def _ok(res: object) -> None:
            self._vdf_applying = False
            self._end_busy()
            self._update_vdf_queue_banner()
            if res is None:
                self._vdf_steam_open = True
                self._update_vdf_queue_banner()
                return
            self._refresh_shortcuts()
            self._review_queued_game_removals(res)
            applied = getattr(res, "applied", 0)
            errors = list(getattr(res, "errors", []))
            confirm_error = str(getattr(res, "confirm_error", "") or "")
            if confirm_error:
                errors.append(tr("vdf_queue.confirm_failed", err=confirm_error))
            if errors:
                self._vdf_auto_paused = True  # do not retry failing edits in a loop
                msg = tr("vdf_queue.applied_errors", applied=applied, errs="\n".join(errors))
                self.status_label.setText(msg.splitlines()[0])
                if not self._closing_pending:
                    PlainMessageBox.warning(_dialog_parent(self), __app_name__, msg)
                return
            self.status_label.setText(tr("vdf_queue.applied_auto", applied=applied))
            if applied and should_offer_restart:
                self._offer_steam_restart()

        def _err(err: str) -> None:
            self._vdf_applying = False
            self._end_busy()
            self._vdf_auto_paused = True
            self._update_vdf_queue_banner()
            self.status_label.setText(tr("worker.failed", err=err))

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_err)
        worker.start()

    def _review_queued_game_removals(self, result: object) -> None:
        if self._closing_pending or not isinstance(result, BatchApplyResult) or not result.removed_for_review:
            return

        def _review() -> None:
            from .ui_maintenance import offer_maintenance_review

            offer_maintenance_review(
                self, "games",
                details="\n".join(name for _, name in result.removed_for_review),
                appids={appid for appid, _ in result.removed_for_review},
            )

        QTimer.singleShot(0, self, _review)

    def _maybe_offer_steam_restart(self, worker: QThread) -> None:
        if self._closed or self._closing_pending or self._relaunch_after_close is not None:
            return
        if getattr(worker, "restart_failed", False):
            self._warn_steam_restart_failed()
        elif getattr(worker, "closed_steam", False) and not getattr(worker, "restart_if_was_running", False):
            self._offer_steam_restart()

    def _warn_steam_restart_failed(self) -> None:
        if self._closed or self._closing_pending or self._force_closing:
            return
        self.status_label.setText(tr("steam.restart_failed"))
        box = QMessageBox(
            QMessageBox.Icon.Warning, __app_name__, tr("steam.restart_failed"), QMessageBox.StandardButton.Ok, self
        )
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        box.open()

    def _offer_steam_restart(self) -> None:
        """Ask (without blocking) whether to start Steam again after it was closed for an edit."""
        if self._closed or self._closing_pending or self._force_closing or self.paths is None:
            return
        if self._restart_prompt is not None:
            return
        box = QMessageBox(
            QMessageBox.Icon.Question,
            __app_name__,
            tr("steam.restart_offer"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        box.setEscapeButton(QMessageBox.StandardButton.No)
        box.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._restart_prompt = box
        steam_root = self.paths.steam_root

        def _answered(result: int) -> None:
            self._restart_prompt = None
            if result != QMessageBox.StandardButton.Yes.value or self._closed or self._closing_pending:
                return
            worker = SteamOpWorker(lambda: start_steam(steam_root))
            self._track_worker(worker)
            worker.failed.connect(self._on_background_failed)
            worker.finished_ok.connect(lambda ok: None if ok else self._warn_steam_restart_failed())
            worker.start()

        box.finished.connect(_answered)
        box.open()

    def _clear_vdf_queue(self) -> None:
        if not ask_yes_no(_dialog_parent(self), tr("vdf_queue.clear_confirm")):
            return
        try:
            self._vdf_queue.clear()
        except VdfQueueSaveError as exc:
            PlainMessageBox.warning(_dialog_parent(self), __app_name__, tr("vdf_queue.clear_failed", err=str(exc)))
            return
        self._update_vdf_queue_banner()
        self.status_label.setText(tr("vdf_queue.cleared"))

    def _apply_vdf_queue(self, on_done: Callable[[bool], None] | None = None) -> None:
        """Send the queued edits to Steam now (closes and reopens it).

        With ``on_done`` the user already agreed to close Steam: no extra question, and
        ``on_done(True)`` runs only when everything was applied (errors are still shown).
        """
        if self._vdf_applying:
            if on_done is not None:
                on_done(False)
            return
        if not self.paths or self._vdf_queue.pending_count() <= 0:
            if on_done is not None:
                on_done(True)
            return
        paths = self.paths

        def _proceed() -> None:
            if self._closing_pending or self._vdf_applying or not self.paths:
                if on_done is not None:
                    on_done(False)
                return
            if self._vdf_queue.pending_count() <= 0:
                if on_done is not None:
                    on_done(True)
                return
            self._vdf_applying = True
            self._begin_busy()
            worker = SteamOpWorker(
                lambda: self._vdf_queue.apply_all(paths),
                need_steam_closed=True,
            )
            self._track_worker(worker)
            worker.status.connect(self.status_label.setText)

            def _ok(res: object) -> None:
                self._vdf_applying = False
                self._end_busy()
                self._update_vdf_queue_banner()
                self._refresh_shortcuts()
                if on_done is None:
                    self._review_queued_game_removals(res)
                applied = getattr(res, "applied", 0)
                errors = list(getattr(res, "errors", []))
                if errors:
                    msg = tr("vdf_queue.applied_errors", applied=applied, errs="\n".join(errors))
                    self.status_label.setText(msg.splitlines()[0])
                    if not self._closing_pending:
                        PlainMessageBox.warning(_dialog_parent(self), __app_name__, msg)
                    if on_done is not None:
                        on_done(False)
                else:
                    msg = tr("vdf_queue.applied_ok", applied=applied)
                    self.status_label.setText(msg)
                    if on_done is not None:
                        on_done(True)
                    elif not self._closing_pending:
                        self.notify(msg, "success")

            def _err(err: str) -> None:
                self._vdf_applying = False
                self._end_busy()
                self._update_vdf_queue_banner()
                if not self._closing_pending:
                    PlainMessageBox.critical(_dialog_parent(self), __app_name__, err)
                if on_done is not None:
                    on_done(False)

            worker.finished_ok.connect(_ok)
            worker.failed.connect(_err)
            worker.start()

        if on_done is not None:
            _proceed()
        else:
            self._confirm_close_steam_async(_proceed)

    def _warn_if_win32_prefix(self, prefix_dir: Path | None) -> bool:
        """Warn and return True if prefix_dir is an unsupported 32-bit Wine prefix."""
        if prefix_dir is not None and is_win32_prefix(prefix_dir):
            PlainMessageBox.warning(
                _dialog_parent(self),
                __app_name__,
                tr("prefix.win32_unsupported", path=str(prefix_dir)),
            )
            return True
        return False

    def _on_background_failed(self, err: str) -> None:
        """A background worker died with an error: say so instead of failing silently."""
        logging.warning("Background worker failed: %s", err)
        if not self._closing_pending:
            msg = tr("worker.failed", err=err)
            self.status_label.setText(msg)
            self.notify(msg, "error")

    def _set_vdf_write_enabled(self, enabled: bool) -> None:
        for w in (
            self.act_ext_to_steam,
        ):
            w.setEnabled(enabled and not self._scope_busy("library"))

    @property
    def _busy_count(self) -> int:
        return sum(self._busy_scopes.values())

    def _scope_busy(self, scope: str) -> bool:
        return (
            self._busy_scopes.get("global", 0) > 0
            or self._busy_scopes.get(scope, 0) > 0
            or (scope in ("maint", "library") and self._busy_scopes.get("maint_write", 0) > 0)
        )

    @property
    def _steam_busy(self) -> bool:
        return (
            self._scope_busy("library")
            or self._scope_busy("vdf")
        )

    def _begin_busy(self, scope: str = "global") -> None:
        """Start one busy operation in *scope*; controls stay locked until every begin has its end."""
        self._busy_scopes[scope] = self._busy_scopes.get(scope, 0) + 1
        self._apply_busy_state()

    def _end_busy(self, scope: str = "global") -> None:
        """Finish one busy operation in *scope* (never goes below zero)."""
        cur = self._busy_scopes.get(scope, 0)
        if cur <= 1:
            self._busy_scopes.pop(scope, None)
        else:
            self._busy_scopes[scope] = cur - 1
        self._apply_busy_state()
        if self._pending_after_play:
            drain_after_play(self)

    def _apply_busy_state(self) -> None:
        any_busy = self._busy_count > 0
        global_idle = not self._scope_busy("global")
        lib_idle = not self._scope_busy("library")
        install_idle = not self._scope_busy("install")
        saves_idle = not self._scope_busy("saves")
        maint_idle = not self._scope_busy("maint")
        self.busy_bar.setVisible(any_busy)
        self.btn_redetect_steam.setEnabled(global_idle)
        for w in (
            self.btn_reload,
            self.shortcuts_list,
            self.library_grid,
            self.btn_play_game,
            self.btn_configure_game,
            self.act_favorite,
            self.act_move_game,
            self.act_remove_game,
            self.act_ext_import_saves,
            self.act_all_art,
            self.btn_game_saves,
            self.btn_more_actions,
            self.btn_open_folder,
            self.btn_all_games,
            self.act_bulk_optiscaler,
            self.act_bulk_proton,
        ):
            w.setEnabled(lib_idle)
        for w in (self.btn_install, self.btn_adopt_games, self.btn_install_back, self.btn_choice_installer,
                  self.btn_choice_folder, self.btn_install_from_device):
            w.setEnabled(install_idle)
        for name in ("btn_extract",):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setEnabled(install_idle)
        for w in (self.btn_save_refresh, self.btn_games_more, self.btn_saves_backup_missing):
            w.setEnabled(saves_idle)
        for b in save_row_buttons(self):
            b.setEnabled(saves_idle)
        for w in (
            self.btn_maint_scan,
            self.btn_maint_clean_safe,
            self.btn_maint_delete_selected,
            self.btn_maint_toggle_filter,
        ):
            w.setEnabled(maint_idle)
        for action in (
            self.maint_saves, self.maint_games_list, self.btn_maint_games,
            self.btn_maint_components, self.btn_remove_all,
        ):
            action.setEnabled(maint_idle and lib_idle and install_idle and saves_idle)
        if maint_idle and lib_idle and install_idle and saves_idle:
            from .ui_maintenance import _update_maint_games_btn

            _update_maint_games_btn(self)
        if hasattr(self, "_update_checks"):  # its buttons also depend on the selection and the check
            from .ui_updates import _sync_apply_button, _sync_check_button

            _sync_apply_button(self)
            _sync_check_button(self)
        can_vdf = global_idle and not self._scope_busy("vdf") and bool(self.paths) and not self._vdf_corrupt
        for name in ("btn_vdf_apply", "btn_vdf_clear"):
            widget = getattr(self, name, None)
            if widget is not None:
                widget.setEnabled(can_vdf)
        self._set_vdf_write_enabled(can_vdf)
        if not lib_idle:
            self.act_game_art.setEnabled(False)
        if lib_idle:
            self._update_library_action_states()
        if maint_idle:
            _update_maint_summary(self)
        if saves_idle:
            self._update_saves_action_states()
        self._update_remove_existing_state()

    def _check_steam_running_async(
        self,
        on_result: Callable[[bool], None],
    ) -> None:
        """Check whether Steam is running on a tracked background thread."""
        worker = SteamRunningWorker()
        self._track_worker(worker)

        def _done(running: bool) -> None:
            if not self._closing_pending:
                on_result(running)

        worker.ready.connect(_done)
        # Unknown state: assume Steam is running, so nothing writes VDF by mistake.

        def _check_failed(err: str) -> None:
            logging.warning("Steam running check failed: %s", err)
            _done(True)

        worker.failed.connect(_check_failed)
        worker.start()

    def _confirm_close_steam_async(
        self,
        on_confirmed: Callable[[], None],
        on_cancelled: Callable[[], None] | None = None,
        parent: QWidget | None = None,
        alive_fn: Callable[[], bool] | None = None,
        prompt: str | None = None,
    ) -> None:
        """Check if Steam is running asynchronously and prompt before proceeding."""

        def _on_checked(running: bool) -> None:
            if alive_fn is not None and not alive_fn():
                return
            if self._closed or self._closing_pending:
                if on_cancelled is not None:
                    on_cancelled()
                return
            if running and not is_gamescope_session():  # Gaming Mode cannot close Steam
                if not ask_yes_no(
                    parent or self,
                    prompt or tr("proton.steam_running_confirm"),
                ):
                    if on_cancelled is not None:
                        on_cancelled()
                    return
            on_confirmed()

        self._check_steam_running_async(_on_checked)


_qt_translators: list[QTranslator] = []


def _install_qt_translator(app: QApplication, lang: str) -> bool:
    """Load Qt's own strings (Yes/No/Cancel...) for lang; looks in Qt's dir, then in the bundled one."""
    if lang == "en":
        return False
    name = f"qtbase_{lang}"
    for directory in (QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath), str(LOCALES_DIR / "qt")):
        translator = QTranslator(app)
        if translator.load(name, directory):
            app.installTranslator(translator)
            _qt_translators.append(translator)
            return True
    return False


def _qt_message_handler(mode, _context, message: str) -> None:
    if "QWaylandTextInputv3::disableSurface" in message:
        return
    logging.warning("Qt[%s]: %s", mode, message)


_SMOKE_WAIT_S = 20.0


def _wait_for_workers(app: QApplication, win: MainWindow, timeout_s: float) -> bool:
    """Wait until every worker is done, including ones started by another worker's result.

    A worker leaves _active_workers when its queued `finished` is handled, after its results;
    an empty set means every result was delivered and no handler started anything new.
    """
    deadline = time.monotonic() + timeout_s
    while True:
        app.processEvents()
        if not win._active_workers:
            return True
        if time.monotonic() >= deadline:
            return False
        running = [w for w in win._active_workers if w.isRunning()]
        if running:
            running[0].wait(100)
        else:
            time.sleep(0.01)  # finished, its queued signals not handled yet


def main() -> int:
    """Application entry point."""
    args = sys.argv[1:]
    if "--version" in args:
        print(f"{__app_name__} {__version__}")
        return 0
    if "--doctor" in args:
        from .doctor import main as doctor_main

        return doctor_main(args)
    qInstallMessageHandler(_qt_message_handler)
    app = QApplication(sys.argv)
    app.setOrganizationName(__app_name__)
    app.setApplicationName(__app_name__)
    app.setApplicationVersion(__version__)
    icon_file = _resolve_asset_path("icon.png")
    if icon_file is not None:
        app.setWindowIcon(QIcon(str(icon_file)))
    install_touch_scroll(app)
    smoke = "--smoke-test" in args
    if smoke:
        from .app_updater import verifier_self_test

        if not verifier_self_test():
            print("Smoke test: release signature verification does not work here", file=sys.stderr)
            return 1
    guard = None
    if not smoke:
        from .single_instance import SingleInstanceGuard

        guard = SingleInstanceGuard()
        if not guard.try_acquire():
            return 0
        from .cli import install_desktop_integration

        install_desktop_integration()  # this window is the one that runs: it owns the command
    from .app_paths import own_desktop_entry_id

    app.setDesktopFileName(own_desktop_entry_id())  # the dock finds the menu entry and its icon
    try:
        win = MainWindow(app, smoke=smoke)
        if guard is not None:
            win._single_instance = guard  # type: ignore[attr-defined]

            def _bring_to_front() -> None:
                if win.isMinimized():
                    win.showNormal()
                else:
                    win.show()
                win.raise_()
                win.activateWindow()

            guard.set_on_activate(_bring_to_front)
        if smoke:
            if not _wait_for_workers(app, win, _SMOKE_WAIT_S):
                print("Smoke test failed: background worker timed out", file=sys.stderr)
                return 1
            if not win.close():
                print("Smoke test failed: MainWindow did not close cleanly", file=sys.stderr)
                return 1
            app.processEvents()
            return 0
        win.showMaximized()
        code = app.exec()
        win.settings.sync()
        return code
    finally:
        if guard is not None:
            guard.release()


def exit_now(code: int) -> NoReturn:
    """End the process without Python's normal shutdown.

    At interpreter exit PySide deletes the Qt objects it still tracks; one already freed by
    Qt (seen with a QPushButton) crashed the app on close (SIGBUS/SIGSEGV in ~QObject).
    Settings are synced in main(), so only the logs and std streams need flushing here.
    """
    logging.shutdown()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except (OSError, ValueError):
            pass
    os._exit(code)


def run() -> NoReturn:
    """Entry point (main.py and the "home2play" command): main(), then exit_now with its code.

    Exiting through os._exit also keeps running games alive: PySide's teardown would destroy
    their QProcess objects, which kills the process.
    """
    try:
        code = main()
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    except BaseException:
        logging.exception("Uncaught exception")
        code = 1
    exit_now(code)
