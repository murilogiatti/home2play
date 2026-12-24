"""Library flow mixin for MainWindow."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from PySide6.QtCore import QDateTime, QSettings, Qt, QThread, QTimer, QUrl
from PySide6.QtGui import QAction, QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QButtonGroup,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QWidget,
)

from . import __app_name__, game_links, library_extras, protondb
from .external_actions import (
    build_steam_shortcut_payload,
    create_steam_shortcut_from_external,
    load_external_launch_presets,
)
from .i18n import tr
from .launcher_scan import ExternalLauncherGame, scan_external_launcher_games
from .mode_switch import switch_to_standalone, switch_to_steam
from .modes import STANDALONE, STEAM, ModeEnv
from .play_monitor import (
    ERROR,
    LOADING,
    RUNNING,
    PlayMonitor,
    low_memory,
    process_start_epoch,
    stale_instance_pids,
    watch_paths,
)
from .runtime_manager import get_umu_run_path, is_win32_prefix, list_default_proton_dirs, list_umu_proton_dirs
from .standalone import (
    StandaloneGame,
    change_standalone_exe,
    game_log_dir,
    list_standalone_games,
    match_owned_shortcuts,
    primary_owned_shortcuts,
    repaired_shortcut_start_dir,
    shortcut_game_dir,
    shortcut_path_repairs,
)
from .steam_paths import SteamPaths, find_steam_root, is_gamescope_session
from .steam_vdf import ShortcutEntry, _strip_vdf_quotes, load_shortcuts, shortcuts_for_exe
from .ui_cards import (
    PlainMessageBox,
    _dialog_parent,
    _is_wine_game_running,
    _pick_file_async,
    _SortableTableItem,
    ask_yes_no,
    collect_log_for_clipboard,
    format_size_bytes,
    get_game_log_path,
    show_text_dialog,
)
from .ui_dialogs import open_configure_game_dialog, open_winetricks_dialog, run_exe_in_prefix_dialog
from .ui_dialogs.relocate_dialog import move_game_to_disk
from .ui_dialogs.save_sync_dialog import (
    refresh_saves_page,
    snapshot_finished_game,
    snapshot_steam_session,
)
from .ui_dialogs.uninstall_dialog import ask_uninstall
from .ui_workers import (
    ExtImportSavesWorker,
    LaunchPrepWorker,
    RemoveShortcutWorker,
    ShortcutsRefreshWorker,
    SteamOpWorker,
    compute_library_runner_labels,
)
from .ui_workers_library import compute_library_sizes
from .uninstall import GAME_FILES, SHORTCUTS, UninstallPlan, UninstallResult, execute_uninstall, plan_uninstall
from .vdf_queue import QueuedVdfEdit, VdfEditQueue

if TYPE_CHECKING:
    from .ui import MainWindow



def _shader_dirs(obj: object) -> tuple[Path, ...]:
    """Where Proton, DXVK, vkd3d and the GPU drivers keep this game's shader caches."""
    prefix_dir = getattr(obj, "prefix_dir", None)
    dirs = [Path(prefix_dir) / "shadercache"] if prefix_dir else []
    cache_dir = getattr(obj, "cache_dir", None)
    if cache_dir:
        dirs.append(Path(cache_dir))
    return tuple(dirs)


def _umu_cache_dir() -> Path:
    """Where umu-run downloads the Steam Runtime before unpacking it."""
    base = os.environ.get("XDG_CACHE_HOME", "").strip()
    return (Path(base).expanduser() if base else Path.home() / ".cache") / "umu"

class LibraryFlow:
    """Library list/grid, filters, play, shortcut repair, configure, remove, move and art methods."""

    if TYPE_CHECKING:
        add_name: QLineEdit
        _library_source_filter: str
        _library_loaded: bool
        _library_size_timer: QTimer
        _library_size_worker: SteamOpWorker | None
        shortcuts_list: QTableWidget
        _vdf_corrupt: bool
        vdf_error_banner: QLabel
        _steam_shortcuts: list[ShortcutEntry]
        _standalone_games: list[StandaloneGame]
        _external_games: list[ExternalLauncherGame]
        stack: QStackedWidget
        paths: SteamPaths | None
        _library_steam_games: dict[int, StandaloneGame]
        settings: QSettings
        _initial_scan_pending: bool
        _closing_pending: bool
        _closed: bool
        _shortcuts_req_id: int
        _vdf_applying: bool
        _vdf_queue: VdfEditQueue
        library_search_input: QLineEdit
        _library_search_timer: QTimer
        lbl_library_count: QLabel
        library_loading_state: QWidget
        library_empty_state: QWidget
        library_no_results_state: QWidget
        _lib_filter_group: QButtonGroup
        btn_configure_game: QPushButton
        lbl_game_name: QLabel
        lbl_game_cover: QLabel
        chip_game_source: QLabel
        chip_game_size: QLabel

        def isVisible(self) -> bool: ...
        act_favorite: QAction
        act_game_art: QAction
        act_move_game: QAction
        act_ext_to_steam: QAction
        act_ext_import_saves: QAction
        act_remove_game: QAction
        lbl_library_details: QLabel
        status_label: QLabel
        _play: PlayMonitor
        btn_play_game: QPushButton
        launch_status_row: QWidget
        launch_status_label: QLabel
        nav_tabs: Any
        _inhibit_warned: bool

        @property
        def mode_env(self) -> ModeEnv: ...
        @property
        def _steam_busy(self) -> bool: ...
        def _show_page(self, idx: int) -> None: ...
        def _report_interrupted_moves(self) -> None: ...
        def _start_mount_poll(self) -> None: ...
        def _set_vdf_write_enabled(self, enabled: bool) -> None: ...
        def _update_remove_existing_state(self) -> None: ...
        def _track_worker(self, worker: QThread) -> None: ...
        def _refresh_libraries(self) -> None: ...
        def _warn_legacy_hooks(self, names: list[str]) -> None: ...
        def _on_background_failed(self, err: str) -> None: ...
        def _refresh_games(self, *, on_done: Callable[[], None] | None = None) -> None: ...
        def enqueue_vdf_edit(self, edit: QueuedVdfEdit, *, trigger_watch: bool = True) -> bool: ...
        def should_queue_vdf_edits(self) -> bool: ...
        def notify(self, text: str, level: str = "success") -> None: ...
        def _begin_busy(self, scope: str = "global") -> None: ...
        def _end_busy(self, scope: str = "global") -> None: ...
        def _confirm_close_steam_async(
            self,
            on_confirmed: Callable[[], None],
            on_cancelled: Callable[[], None] | None = None,
            parent: QWidget | None = None,
            alive_fn: Callable[[], bool] | None = None,
            prompt: str | None = None,
        ) -> None: ...
        def _make_pre_snapshot_fn(
            self, force: bool = False, *, game: StandaloneGame | None = None,
        ) -> Callable[[Path, str, str, str], Path | None]: ...
        def _check_standalone_runtime_online(self, *, require_umu: bool = True) -> bool: ...
        def _scope_busy(self, scope: str) -> bool: ...
        def _warn_if_win32_prefix(self, prefix_dir: Path | None) -> bool: ...
        def style(self) -> QStyle: ...

    def _switch_library_subview(self, idx: int) -> None:
        """Switch to unified Install / Add Game view (Tab 0) and focus game name."""
        from .ui import PAGE_INSTALL

        if idx == 1:
            self._show_page(PAGE_INSTALL)
            self.add_name.setFocus()

    def _build_library_page(self) -> QWidget:
        from .ui_pages import build_library_page

        return build_library_page(cast("MainWindow", self))

    def _open_bulk_optiscaler(self) -> None:
        from .ui_dialogs.optiscaler_bulk_dialog import bulk_optiscaler_dialog

        bulk_optiscaler_dialog(cast("MainWindow", self))

    def _on_library_source_filter_changed(self, key: str) -> None:
        """Update active library source filter pill and re-filter rows."""
        self._library_source_filter = key
        self._filter_library_list()

    def _apply_shortcuts_data(
        self,
        paths_snapshot: SteamPaths | None,
        entries: list[ShortcutEntry],
        standalone_games: list[StandaloneGame],
        external_games: list[ExternalLauncherGame],
        vdf_err: str,
        runner_labels: dict[tuple[str, str], str] | None = None,
        matched: tuple[Any, Any, Any] | None = None,
    ) -> None:
        from .ui import _PROBLEM_ROLE, PAGE_SAVES, _inside_any

        if not self._library_loaded:
            QTimer.singleShot(0, cast("MainWindow", self), self._report_interrupted_moves)
            QTimer.singleShot(0, cast("MainWindow", self), self._start_mount_poll)
        self._library_loaded = True
        self._library_loaded_at = time.monotonic()
        self._library_size_timer.stop()
        if self._library_size_worker is not None:
            self._library_size_worker.requestInterruption()
        self._library_size_worker = None
        self.shortcuts_list.setSortingEnabled(False)
        self.shortcuts_list.setRowCount(0)
        if not paths_snapshot:
            self._vdf_corrupt = False
            self.vdf_error_banner.hide()
            self._set_vdf_write_enabled(False)
        elif vdf_err:
            self._vdf_corrupt = True
            self.vdf_error_banner.setText(tr("library.vdf_error", err=vdf_err))
            self.vdf_error_banner.show()
            self._set_vdf_write_enabled(False)
        else:
            self._vdf_corrupt = False
            self.vdf_error_banner.hide()
            self._set_vdf_write_enabled(True)

        self._steam_shortcuts = entries
        self._standalone_games = standalone_games
        self._external_games = external_games
        self._update_remove_existing_state()
        labels = (
            runner_labels
            if runner_labels is not None
            else compute_library_runner_labels(
                paths_snapshot, entries, standalone_games, external_games
            )
        )
        default_runner = tr("proton.default_label")
        # Managed games with a shortcut use the Steam entry for play and configuration.
        if matched is not None:  # computed by the refresh worker, off the UI thread
            owned, primary, repairs = matched
        else:
            owned = match_owned_shortcuts(entries, standalone_games, paths_snapshot.user_id if paths_snapshot else None)
            primary = primary_owned_shortcuts(entries, owned)
            repairs = None
        self._library_steam_games = {entry.appid_u32: owned[entry.appid_u32] for entry in primary.values()}
        if self.stack.currentIndex() == PAGE_SAVES:  # otherwise it is rebuilt when the page opens
            refresh_saves_page(cast("MainWindow", self), after_play=False, scan_sources=True)
        standalone_dirs = {os.path.normpath(str(g.game_dir)) for g in standalone_games}
        self._queue_shortcut_repairs(
            entries, standalone_games, repairs=repairs if self.paths is paths_snapshot else None,
        )
        rows: list[tuple[str, str, str, str, tuple[str, object], str]] = [
            (
                owned[entry.appid_u32].name if entry.appid_u32 in owned else entry.app_name,
                "Steam",
                labels.get(("steam", str(entry.appid_u32)), default_runner),
                entry.exe,
                ("steam", entry),
                f"steam:{entry.appid_u32}",
            )
            for entry in entries
            if entry.appid_u32 not in owned or entry.appid_u32 in self._library_steam_games
        ]
        rows.extend(
            (
                game.name,
                tr("library.tag_standalone"),
                labels.get(("standalone", str(game.game_dir)), default_runner),
                str(game.exe_path),
                ("standalone", game),
                f"standalone:{game.game_dir}",
            )
            for game in standalone_games
            if game.game_dir not in primary
        )
        rows.extend(
            (
                ext.name,
                ext.source.title(),
                labels.get(("external", f"{ext.source}:{ext.name}:{ext.exe_path}"), default_runner),
                str(ext.exe_path),
                ("external", ext),
                self._play_key("external", ext),
            )
            for ext in external_games
            if not _inside_any(ext.exe_path, standalone_dirs)  # adopted: the home2play row is the game
        )
        favs = library_extras.favorites(self.settings)
        statuses = library_extras.status_table(self.settings)
        loading_txt = tr("library.size_loading")
        loading_tip = tr("library.size_hint")
        table = self.shortcuts_list
        table.setUpdatesEnabled(False)
        table.blockSignals(True)
        try:
            table.setRowCount(len(rows))
            played = library_extras.playtime_table(self.settings)
            for row, (name, source, runner, executable, data, key) in enumerate(rows):
                item = QTableWidgetItem(("★ " + name) if key in favs else name)
                item.setData(Qt.ItemDataRole.UserRole, data)
                api_txt = labels.get(("api", key), "-")
                engine_txt = labels.get(("engine", key), "-")
                tip_parts = [p for p in (self._playtime_tooltip(*data, played=played),) if p]
                meta = " · ".join(p for p in (api_txt, engine_txt) if p and p != "-")
                if meta:
                    tip_parts.append(meta)
                if executable:
                    tip_parts.append(executable)
                problem = labels.get(("problem", key), "")
                if problem:
                    item.setIcon(self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning))
                    tip_parts.insert(0, self._problem_text(problem))
                item.setData(_PROBLEM_ROLE, problem)
                item.setToolTip("\n".join(tip_parts))
                table.setItem(row, 0, item)
                table.setItem(row, 1, QTableWidgetItem(source))
                table.setItem(row, 2, QTableWidgetItem(runner))
                table.setItem(row, 3, QTableWidgetItem(api_txt))
                table.setItem(row, 4, QTableWidgetItem(engine_txt))
                item.setData(Qt.ItemDataRole.UserRole + 1, key)
                loading = _SortableTableItem(loading_txt, -1)
                loading.setToolTip(loading_tip)
                table.setItem(row, 5, loading)
                exe_item = QTableWidgetItem(executable)
                exe_item.setToolTip(executable)
                table.setItem(row, 6, exe_item)
                st_code = statuses.get(key, "")
                st_item = QTableWidgetItem(self._status_label(st_code) if st_code else "-")
                st_item.setData(Qt.ItemDataRole.UserRole, st_code)
                table.setItem(row, 7, st_item)
                appid = self._steam_appid_for_item(*data)
                pdb = protondb.get_cached_summary(appid) if appid else None
                pdb_txt = protondb.tier_label(pdb.tier) if pdb else "-"
                table.setItem(row, 8, _SortableTableItem(pdb_txt, self._protondb_sort_rank(pdb.tier if pdb else "")))
                _total_s, last_ts = library_extras.playtime(self.settings, key, played)
                last_txt = QDateTime.fromSecsSinceEpoch(int(last_ts)).toString("yyyy-MM-dd") if last_ts > 0 else "-"
                table.setItem(row, 9, _SortableTableItem(last_txt, int(last_ts) if last_ts > 0 else -1))
            table.setSortingEnabled(True)
        finally:
            table.blockSignals(False)
            table.setUpdatesEnabled(True)
        from .ui_pages import fit_library_columns

        fit_library_columns(self.shortcuts_list)

        self._filter_library_list()
        self._update_library_action_states()
        self._library_generation = getattr(self, "_library_generation", 0) + 1
        self._sizes_pending = bool(rows)
        if rows and not self._play.busy():
            self._library_size_timer.start()
        if rows:
            missing_appids = [
                aid
                for _n, _s, _r, _e, d, _k in rows
                if (aid := self._steam_appid_for_item(*d)) is not None and protondb.needs_fetch(aid)
            ]
            if missing_appids:
                self._queue_protondb_fetch(missing_appids)
        if self._initial_scan_pending:
            self._maybe_start_initial_scan()

    _sizes_pending = False

    def _start_library_measurement(self) -> None:
        if self._sizes_pending and not self._play.busy() and not self._closing_pending and not self._closed:
            self._sizes_pending = False
            self._measure_library_sizes(self._steam_shortcuts, self._standalone_games, self._external_games, self.paths)

    def _measure_library_sizes(
        self, entries: list[ShortcutEntry], games: list[StandaloneGame],
        external: list[ExternalLauncherGame], paths: SteamPaths | None,
    ) -> None:
        worker = SteamOpWorker(
            lambda: compute_library_sizes(
                entries, games, external, paths, cancelled=worker.isInterruptionRequested,
            ),
            read_only=True,
        )  # closing never waits for it on screen
        self._library_size_worker = worker
        self._track_worker(worker)

        def _finish(result: object) -> None:
            if self._closing_pending or self._library_size_worker is not worker:
                return
            sizes = result if isinstance(result, dict) else {}
            table = self.shortcuts_list
            table.setUpdatesEnabled(False)
            table.blockSignals(True)
            table.setSortingEnabled(False)
            try:
                for row in range(table.rowCount()):
                    name = table.item(row, 0)
                    if name is None:
                        continue
                    size = sizes.get(name.data(Qt.ItemDataRole.UserRole + 1))
                    text = format_size_bytes(size) if size is not None else tr("library.size_unavailable")
                    cell = _SortableTableItem(text, size if size is not None else -1)
                    cell.setToolTip(tr("library.size_hint"))
                    table.setItem(row, 5, cell)
                    name.setData(Qt.ItemDataRole.UserRole + 3, None)
                table.setSortingEnabled(True)
            finally:
                table.blockSignals(False)
                table.setUpdatesEnabled(True)
            from .ui_pages import fit_library_columns

            fit_library_columns(table, columns=(5,))
            self._filter_library_list(skip_grid=True)

        worker.finished_ok.connect(_finish)
        worker.failed.connect(lambda _err: _finish({}))
        worker.start()

    def _refresh_shortcuts(
        self, *, on_done: Callable[[], None] | None = None, refresh_libraries: bool = True,
    ) -> None:
        self._library_loaded_at = time.monotonic()
        if refresh_libraries:
            self._refresh_libraries()
        self._shortcuts_req_id += 1
        req_id = self._shortcuts_req_id
        paths_snapshot = self.paths

        def _on_loaded(
            r_id: int,
            entries: list[ShortcutEntry],
            standalone_games: list[StandaloneGame],
            external_games: list[ExternalLauncherGame],
            vdf_err: str,
            runner_labels: dict[tuple[str, str], str],
        ) -> None:
            if self._closing_pending or r_id != self._shortcuts_req_id:
                return
            self._apply_shortcuts_data(
                paths_snapshot,
                entries,
                standalone_games,
                external_games,
                vdf_err,
                runner_labels=runner_labels,
                matched=(worker.owned, worker.primary, worker.repairs) if worker.owned is not None else None,
            )
            if worker.sandbox_blocked and paths_snapshot is not None:
                self._offer_steam_sandbox_access(paths_snapshot.steam_root, list(worker.sandbox_blocked))

        worker = ShortcutsRefreshWorker(
            req_id,
            paths_snapshot,
            load_shortcuts_fn=load_shortcuts,
            list_standalone_games_fn=list_standalone_games,
            scan_external_launcher_games_fn=scan_external_launcher_games,
        )
        self._track_worker(worker)
        worker.ready.connect(_on_loaded)
        worker.hooks_removed.connect(self._warn_legacy_hooks)
        worker.failed.connect(self._on_background_failed)
        if on_done is not None:
            worker.finished.connect(on_done)
        if self._initial_scan_pending:
            worker.finished.connect(self._maybe_start_initial_scan)
        worker.start()

    def _maybe_start_initial_scan(self) -> None:
        self._start_mount_poll()  # also when the first load failed: the target libraries must still show
        if self._initial_scan_pending and not self._closed and not self._closing_pending:
            self._refresh_games()

    def _offer_steam_sandbox_access(self, steam_root: Path, folders: list[Path]) -> None:
        from .ui_system import offer_steam_sandbox_access

        return offer_steam_sandbox_access(cast("MainWindow", self), steam_root, folders)

    def _queue_shortcut_repairs(
        self,
        entries: list[ShortcutEntry],
        games: list[StandaloneGame],
        *,
        repairs: list[Any] | None = None,
    ) -> None:
        """Steam shortcuts of adopted/moved games still pointing at the old folder (Steam was open):
        queue the fix, applied as soon as Steam is closed (AppID, artwork and playtime are kept)."""
        if self.paths is None or self._vdf_corrupt or self._vdf_applying:
            return
        pending = {e.edit_id: e for e in self._vdf_queue.list_pending()}
        found = repairs if repairs is not None else shortcut_path_repairs(entries, games, self.paths.user_id)
        for entry, game in found:
            edit_id = f"update_shortcut_paths:{self.paths.user_id}:{entry.appid_u32}"
            exe_str = str(game.exe_path)
            start_str = str(repaired_shortcut_start_dir(entry, game))
            existing_edit = pending.get(edit_id)
            if (
                existing_edit is not None
                and str(existing_edit.payload.get("exe_path") or "") == exe_str
                and str(existing_edit.payload.get("start_dir") or "") == start_str
                and str(existing_edit.payload.get("expected_exe") or "") == entry.exe
            ):
                continue
            logging.info("Steam shortcut %s points at a missing exe; queueing %s", entry.appid_u32, game.exe_path)
            self.enqueue_vdf_edit(
                QueuedVdfEdit(
                    edit_id, "update_shortcut_paths", entry.appid_u32, entry.app_name,
                    {"exe_path": exe_str, "start_dir": start_str,
                     "expected_exe": entry.exe, "user_id": self.paths.user_id,
                     "steam_root": str(self.paths.steam_root)},
                )
            )

    def _filter_library_list(self, *, skip_grid: bool = False) -> None:
        """Filter Steam, Standalone, and External library items live and update the count label."""
        source_filter = getattr(self, "_library_source_filter", "all")
        status_combo = getattr(self, "library_status_filter", None)
        status_filter = str(status_combo.currentData() or "all") if status_combo is not None else "all"
        favs = library_extras.favorites(self.settings) if source_filter == "favorites" else set()
        statuses = library_extras.status_table(self.settings) if status_filter != "all" else {}
        query = self.library_search_input.text().strip().lower()
        total = 0
        shown = 0
        table = self.shortcuts_list
        table.setUpdatesEnabled(False)
        try:
            col_count = table.columnCount()
            for i in range(table.rowCount()):
                item = table.item(i, 0)
                if item is None:
                    continue
                total += 1
                data = item.data(Qt.ItemDataRole.UserRole)
                row_key = str(item.data(Qt.ItemDataRole.UserRole + 1) or "")
                kind = data[0] if isinstance(data, tuple) and len(data) == 2 else ""
                if source_filter == "favorites":
                    source_ok = row_key in favs
                else:
                    source_ok = source_filter == "all" or kind == source_filter
                status_ok = status_filter == "all" or statuses.get(row_key, "") == status_filter
                if not query:
                    query_ok = True
                else:
                    haystack = item.data(Qt.ItemDataRole.UserRole + 3)
                    if not isinstance(haystack, str):
                        haystack = "\n".join(
                            cell.text().lower()
                            for column in range(col_count)
                            if (cell := table.item(i, column)) is not None
                        )
                        item.setData(Qt.ItemDataRole.UserRole + 3, haystack)
                    query_ok = query in haystack
                visible = source_ok and status_ok and query_ok
                table.setRowHidden(i, not visible)
                if visible:
                    shown += 1
        finally:
            table.setUpdatesEnabled(True)
        cur_row = table.currentRow()
        if cur_row >= 0 and table.isRowHidden(cur_row):
            table.clearSelection()
            table.setCurrentCell(-1, -1)
        self._update_library_action_states()
        self.lbl_library_count.setText(tr("library.count_summary", shown=shown, total=total))
        loading = not self._library_loaded
        empty = total == 0 and self._library_loaded  # not while the first detection still runs
        no_results = not loading and not empty and total > 0 and shown == 0
        if hasattr(self, "library_loading_state"):
            self.library_loading_state.setVisible(loading)
        self.library_empty_state.setVisible(empty)
        self.library_no_results_state.setVisible(no_results)
        from .ui_library_grid import sync_views

        sync_views(cast("MainWindow", self), loading or empty or no_results, skip_grid=skip_grid)

    def _clear_library_filters(self) -> None:
        """Reset search text and source filter back to All."""
        self.library_search_input.blockSignals(True)
        self.library_search_input.clear()
        self.library_search_input.blockSignals(False)
        self._library_search_timer.stop()
        self._library_source_filter = "all"
        status_combo = getattr(self, "library_status_filter", None)
        if status_combo is not None:
            status_combo.blockSignals(True)
            status_combo.setCurrentIndex(0)
            status_combo.blockSignals(False)
        buttons = self._lib_filter_group.buttons()
        if buttons:
            buttons[0].setChecked(True)
        self._filter_library_list()

    def _on_library_sort_changed(self) -> None:
        combo = getattr(self, "library_sort_combo", None)
        if combo is None:
            return
        mode = str(combo.currentData() or "name")
        col, order = {
            "name": (0, Qt.SortOrder.AscendingOrder),
            "last_played": (9, Qt.SortOrder.DescendingOrder),
            "size": (5, Qt.SortOrder.DescendingOrder),
            "protondb": (8, Qt.SortOrder.DescendingOrder),
        }.get(mode, (0, Qt.SortOrder.AscendingOrder))
        self.shortcuts_list.sortItems(col, order)
        self._filter_library_list()

    @staticmethod
    def _status_label(code: str) -> str:
        return {
            "playing": tr("library.status_playing"),
            "completed": tr("library.status_completed"),
            "backlog": tr("library.status_backlog"),
            "paused": tr("library.status_paused"),
        }.get(code, "")

    @staticmethod
    def _status_chip_kind(code: str) -> str:
        return {
            "playing": "info",
            "completed": "ok",
            "backlog": "",
            "paused": "warn",
        }.get(code, "")

    @staticmethod
    def _protondb_sort_rank(tier: str) -> int:
        return {
            "native": 6,
            "platinum": 5,
            "gold": 4,
            "silver": 3,
            "bronze": 2,
            "pending": 1,
            "borked": 0,
        }.get(tier.lower(), -1)

    def _steam_appid_for_item(self, kind: str, obj: object) -> int | None:
        managed = self._managed_library_game(obj)
        if managed is not None and managed.steam_appid and managed.steam_appid > 0:
            return int(managed.steam_appid)
        return None

    def _set_selected_game_status(self, status: str) -> None:
        row_key = self._selected_row_key()
        row = self.shortcuts_list.currentRow()
        if not row_key or row < 0:
            return
        norm = library_extras.set_game_status(self.settings, row_key, status)
        st_item = self.shortcuts_list.item(row, 7)
        if st_item is not None:
            st_item.setText(self._status_label(norm) if norm else "-")
            st_item.setData(Qt.ItemDataRole.UserRole, norm)
        self._filter_library_list()
        self._update_library_action_states()

    def _edit_selected_game_note(self) -> None:
        row_key = self._selected_row_key()
        sel = self._selected_library_item()
        if not row_key or sel is None:
            return
        current = library_extras.game_note(self.settings, row_key)
        text, ok = QInputDialog.getMultiLineText(
            _dialog_parent(cast("MainWindow", self)),
            tr("library.note_dialog_title"),
            tr("library.note_dialog_prompt"),
            current,
        )
        if not ok:
            return
        library_extras.set_game_note(self.settings, row_key, text)
        self._update_game_panel(sel)

    def _rebuild_dynamic_game_menus(self, sel: tuple[str, object] | None, row_key: str | None) -> None:
        status_menu: QMenu | None = getattr(self, "menu_game_status", None)
        if status_menu is not None:
            status_menu.clear()
            status_menu.setEnabled(bool(row_key) and not self._steam_busy)
            if row_key:
                cur = library_extras.game_status(self.settings, row_key)
                for code, label in (
                    ("", tr("library.status_none")),
                    ("playing", tr("library.status_playing")),
                    ("completed", tr("library.status_completed")),
                    ("backlog", tr("library.status_backlog")),
                    ("paused", tr("library.status_paused")),
                ):
                    act = status_menu.addAction(label)
                    act.setCheckable(True)
                    act.setChecked(cur == code)
                    act.triggered.connect(lambda _c=False, s=code: self._set_selected_game_status(s))

        note_act = getattr(self, "act_game_note", None)
        if note_act is not None:
            note_act.setEnabled(bool(row_key) and not self._steam_busy)

        open_menu: QMenu | None = getattr(self, "menu_open_in", None)
        btn_open = getattr(self, "btn_open_folder", None)
        if open_menu is not None:
            open_menu.clear()
            if sel is None:
                open_menu.setEnabled(False)
                if btn_open is not None:
                    btn_open.setEnabled(False)
                return
            kind, obj = sel
            row = self.shortcuts_list.currentRow()
            name_item = self.shortcuts_list.item(row, 0) if row >= 0 else None
            name = name_item.text().removeprefix("★ ").strip() if name_item is not None else ""
            appid = self._steam_appid_for_item(kind, obj)
            links = game_links.build_game_links(name, appid)
            open_menu.setEnabled(bool(links))
            if btn_open is not None:
                btn_open.setEnabled(bool(links) and not self._steam_busy)
            for link in links:
                act = open_menu.addAction(link.label)
                act.triggered.connect(
                    lambda _c=False, u=link.url: QDesktopServices.openUrl(QUrl(u))
                )

    _protondb_worker: SteamOpWorker | None = None

    def _maybe_fetch_protondb(self, appid: int) -> None:
        self._queue_protondb_fetch([appid])

    def _queue_protondb_fetch(self, appids: list[int]) -> None:
        if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
            return
        if self._closing_pending or self._closed:
            return
        queue: list[int] = getattr(self, "_protondb_queue", [])
        self._protondb_queue = queue
        in_flight: set[int] = getattr(self, "_protondb_in_flight", set())
        self._protondb_in_flight = in_flight
        queued_set = set(queue)
        for aid in appids:
            if aid and aid not in in_flight and aid not in queued_set and protondb.needs_fetch(aid):
                queue.append(aid)
                queued_set.add(aid)
        if not queue or self._protondb_worker is not None:
            return
        self._start_next_protondb_batch()

    def _start_next_protondb_batch(self) -> None:
        if self._closing_pending or self._closed:
            return
        queue: list[int] = getattr(self, "_protondb_queue", [])
        if not queue:
            return
        batch = list(queue)
        queue.clear()
        in_flight: set[int] = getattr(self, "_protondb_in_flight", set())
        self._protondb_in_flight = in_flight
        in_flight.update(batch)

        worker = SteamOpWorker(
            lambda: protondb.fetch_protondb_batch(
                batch, cancelled=lambda: self._closing_pending or self._closed or worker.isInterruptionRequested(),
            )
        )
        worker.read_only = True
        self._protondb_worker = worker
        self._track_worker(worker)

        def _finish(res: object) -> None:
            for aid in batch:
                in_flight.discard(aid)
            if self._protondb_worker is worker:
                self._protondb_worker = None
            if not self._closing_pending and not self._closed and isinstance(res, dict) and res:
                self._apply_protondb_results(res)
            if not self._closing_pending and not self._closed and getattr(self, "_protondb_queue", []):
                self._start_next_protondb_batch()

        def _err(_msg: str) -> None:
            for aid in batch:
                in_flight.discard(aid)
            if self._protondb_worker is worker:
                self._protondb_worker = None

        worker.finished_ok.connect(_finish)
        worker.failed.connect(_err)
        worker.start()

    def _apply_protondb_results(
        self, results: dict[int, protondb.ProtonDbSummary],
    ) -> None:
        table = self.shortcuts_list
        # Build appid -> rows index once per batch (avoids quadratic scans and survives sorting).
        by_appid: dict[int, list[int]] = {}
        for r in range(table.rowCount()):
            it = table.item(r, 0)
            if it is None:
                continue
            d = it.data(Qt.ItemDataRole.UserRole)
            if isinstance(d, tuple) and len(d) == 2:
                aid = self._steam_appid_for_item(d[0], d[1])
                if aid in results:
                    by_appid.setdefault(aid, []).append(r)
        if not by_appid:
            return
        was_sorting = table.isSortingEnabled()
        table.setSortingEnabled(False)
        try:
            for aid, rows in by_appid.items():
                summary = results[aid]
                tier_txt = protondb.tier_label(summary.tier)
                rank = self._protondb_sort_rank(summary.tier)
                for r in rows:
                    table.setItem(r, 8, _SortableTableItem(tier_txt, rank))
        finally:
            table.setSortingEnabled(was_sorting)
        self._update_game_panel()

    def _selected_library_item(
        self,
    ) -> tuple[str, ShortcutEntry | StandaloneGame | ExternalLauncherGame] | None:
        item = self.shortcuts_list.item(self.shortcuts_list.currentRow(), 0)
        if item is None:
            return None
        data = item.data(Qt.ItemDataRole.UserRole)
        if (
            isinstance(data, tuple)
            and len(data) == 2
            and data[0] in ("steam", "standalone", "external")
        ):
            return data
        return None

    def _managed_library_game(self, obj: object) -> StandaloneGame | None:
        if isinstance(obj, StandaloneGame):
            return obj
        if isinstance(obj, ShortcutEntry):
            return self._library_steam_games.get(obj.appid_u32)
        return None

    def _update_library_action_states(self) -> None:
        sel = self._selected_library_item()
        is_steam = sel is not None and sel[0] == "steam"
        is_standalone = sel is not None and sel[0] == "standalone"
        is_external = sel is not None and sel[0] == "external"
        idle = not self._steam_busy
        can_write_vdf = idle and bool(self.paths) and not self._vdf_corrupt

        self.btn_configure_game.setEnabled(idle and sel is not None)
        self._update_play_button(sel)
        row_key = self._selected_row_key()
        self.act_favorite.setEnabled(idle and bool(row_key))
        can_art = bool(row_key) and (is_standalone or (is_steam and self.paths is not None))
        self.act_game_art.setVisible(can_art)
        self.act_game_art.setEnabled(can_art and not self._steam_busy)
        if is_steam:
            self.act_game_art.setText(tr("art.btn_selected_steam"))
            self.act_game_art.setToolTip(tr("art.btn_selected_steam_desc"))
        else:
            self.act_game_art.setText(tr("art.btn_selected"))
            self.act_game_art.setToolTip(tr("art.btn_selected_desc"))
        self.act_favorite.setChecked(bool(row_key) and row_key in library_extras.favorites(self.settings))
        managed = self._managed_library_game(sel[1]) if sel is not None else None
        self.act_move_game.setEnabled(managed is not None and not self._steam_busy)
        act_send = getattr(self, "act_send_game", None)
        if act_send is not None:
            act_send.setVisible(managed is not None)
            act_send.setEnabled(managed is not None and not self._steam_busy)
        btn_send = getattr(self, "btn_send_game", None)
        if btn_send is not None:
            btn_send.setEnabled(managed is not None and not self._steam_busy)

        # Hide mutually exclusive per-game actions instead of merely disabling them
        self.act_ext_to_steam.setVisible(is_external)
        self.act_ext_import_saves.setVisible(is_external)
        ext_prefix = getattr(sel[1], "prefix_dir", None) if is_external and sel is not None else None
        has_ext_prefix = (
            is_external
            and ext_prefix is not None
            and Path(ext_prefix).is_dir()
        )

        self.act_ext_to_steam.setEnabled(is_external and can_write_vdf)
        self.act_ext_import_saves.setEnabled(idle and has_ext_prefix)
        self.act_remove_game.setEnabled((is_steam and can_write_vdf) or (idle and is_standalone))
        self.act_remove_game.setVisible(not is_external)
        self._rebuild_dynamic_game_menus(sel, row_key)
        self._update_library_details(sel)
        self._update_game_panel(sel)

    def _update_game_panel(self, sel: tuple[str, object] | None = None) -> None:
        """The detail panel beside the games: cover, name, chips, structured metadata and note."""
        from .ui_kit import rounded, set_chip
        from .ui_library_grid import _initials_tile, cover_path

        panel = getattr(self, "game_detail", None)
        if panel is None:
            return
        if sel is None:
            sel = self._selected_library_item()
        row = self.shortcuts_list.currentRow()
        name_item = self.shortcuts_list.item(row, 0) if sel is not None and row >= 0 else None
        chip_status = getattr(self, "chip_game_status", None)
        chip_pdb = getattr(self, "chip_game_protondb", None)
        lbl_note = getattr(self, "lbl_game_note", None)
        if sel is None or name_item is None:
            self.lbl_game_name.setText(tr("library.panel_empty"))
            self.lbl_game_cover.clear()
            self.chip_game_source.hide()
            self.chip_game_size.hide()
            if chip_status is not None:
                chip_status.hide()
            if chip_pdb is not None:
                chip_pdb.hide()
            if lbl_note is not None:
                lbl_note.clear()
                lbl_note.hide()
            return
        kind, obj = sel
        name = name_item.text()
        self.lbl_game_name.setText(name)
        row_key = self._selected_row_key() or ""
        path = cover_path(kind, obj, self.paths, row_key)
        pix = QPixmap(str(path)) if path is not None else QPixmap()
        if pix.isNull():
            pix = _initials_tile(name)
        self.lbl_game_cover.setPixmap(rounded(pix, 112, 168))
        source = {
            "steam": "Steam",
            "standalone": tr("library.filter_standalone"),
            "external": tr("library.filter_external"),
        }.get(kind, "")
        set_chip(self.chip_game_source, source, "info")
        self.chip_game_source.setVisible(bool(source))
        size_item = self.shortcuts_list.item(row, 5)
        size = size_item.text().strip() if size_item is not None else ""
        set_chip(self.chip_game_size, size, "")
        self.chip_game_size.setVisible(bool(size) and size != "-")
        if chip_status is not None:
            st_code = library_extras.game_status(self.settings, row_key) if row_key else ""
            st_txt = self._status_label(st_code)
            set_chip(chip_status, st_txt, self._status_chip_kind(st_code))
            chip_status.setVisible(bool(st_txt))
        if chip_pdb is not None:
            appid = self._steam_appid_for_item(kind, obj)
            pdb = protondb.get_cached_summary(appid) if appid else None
            if pdb is not None:
                set_chip(
                    chip_pdb,
                    f"ProtonDB: {protondb.tier_label(pdb.tier)}",
                    protondb.tier_badge_kind(pdb.tier),
                )
                chip_pdb.setVisible(True)
            else:
                chip_pdb.hide()
                if appid:
                    self._maybe_fetch_protondb(appid)
        if lbl_note is not None:
            note = library_extras.game_note(self.settings, row_key) if row_key else ""
            if note:
                lbl_note.setText(tr("library.note_prefix", note=note))
                lbl_note.setVisible(True)
            else:
                lbl_note.clear()
                lbl_note.hide()

    def _on_app_state_changed(self, state: Qt.ApplicationState) -> None:
        """Coming back to the window reloads the Library (there is no Refresh button), at most every 30 s."""
        from .ui import PAGE_LIBRARY

        if self._closed or self._closing_pending:
            return
        if state != Qt.ApplicationState.ApplicationActive or not self.isVisible():
            return
        if self._steam_busy or self.stack.currentIndex() != PAGE_LIBRARY:
            return
        loaded_at = getattr(self, "_library_loaded_at", None)
        if loaded_at is None or not self._library_loaded:  # the first load is still on its way
            return
        if time.monotonic() - loaded_at < 30.0:
            return
        self._refresh_shortcuts()

    def _send_selected_game(self) -> None:
        sel = self._selected_library_item()
        managed = self._managed_library_game(sel[1]) if sel is not None else None
        if managed is None:
            return
        from .ui_dialogs.game_transfer_dialog import open_send_game_dialog

        open_send_game_dialog(cast("MainWindow", self), managed, row_key=self._selected_row_key() or "")

    def _show_saves_of_selected_game(self) -> None:
        """Jump to the Saves page with this game's row selected (when it is listed there)."""
        from .ui import NAV_PAGES, PAGE_SAVES

        name_item = self.shortcuts_list.item(self.shortcuts_list.currentRow(), 0)
        name = name_item.text().removeprefix("★ ") if name_item is not None else ""  # favorites carry a star
        self.nav_tabs.setCurrentIndex(NAV_PAGES.index(PAGE_SAVES))
        table = getattr(self, "saves_list", None)
        if table is None or not name:
            return
        for r in range(table.rowCount()):
            cell = table.item(r, 0)
            if cell is not None and cell.text() == name:
                table.setCurrentCell(r, 0)
                break

    def _update_library_details(self, sel: tuple[str, object] | None = None) -> None:
        """Show selected game's structured metadata lines in the side panel (problem banner separate)."""
        from .ui import _PROBLEM_ROLE

        lbl = getattr(self, "lbl_library_details", None)
        lbl_problem = getattr(self, "lbl_game_problem", None)
        if lbl is None:
            return
        if sel is None:
            sel = self._selected_library_item()
        row = self.shortcuts_list.currentRow()
        if sel is None or row < 0:
            lbl.clear()
            lbl.setVisible(False)
            lbl.setToolTip("")
            if lbl_problem is not None:
                lbl_problem.clear()
                lbl_problem.setVisible(False)
            return
        name_item = self.shortcuts_list.item(row, 0)
        problem = name_item.data(_PROBLEM_ROLE) if name_item is not None else ""
        if lbl_problem is not None:
            if problem:
                lbl_problem.setText("⚠ " + self._problem_text(problem))
                lbl_problem.setVisible(True)
            else:
                lbl_problem.clear()
                lbl_problem.setVisible(False)

        lines: list[str] = []
        if problem and lbl_problem is None:
            lines.append("⚠ " + self._problem_text(problem))
        play_txt = self._playtime_tooltip(*sel)
        if play_txt:
            lines.append(play_txt)
        lbl.setToolTip("")
        if lines:
            lbl.setText("\n".join(lines))
            lbl.setVisible(True)
        else:
            lbl.clear()
            lbl.setVisible(False)

    def _external_add_to_steam(self) -> None:
        sel = self._selected_library_item()
        if not sel or sel[0] != "external" or not isinstance(sel[1], ExternalLauncherGame):
            return
        if not self.paths or self._vdf_corrupt:
            return
        ext = sel[1]
        if ext.runner == "linux":
            PlainMessageBox.warning(
                _dialog_parent(cast("MainWindow", self)), __app_name__, tr("install.native_not_supported")
            )
            return
        paths = self.paths
        launch_opts = load_external_launch_presets(ext)
        existing = shortcuts_for_exe(list(getattr(self, "_steam_shortcuts", []) or []), ext.exe_path)
        if existing:
            ans = PlainMessageBox.question(
                _dialog_parent(cast("MainWindow", self)), __app_name__,
                tr("library.ext_steam_duplicate", name=ext.name, existing=", ".join(e.app_name for e in existing)),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        if self.should_queue_vdf_edits():
            payload = build_steam_shortcut_payload(ext, launch_options=launch_opts)
            self.enqueue_vdf_edit(
                QueuedVdfEdit(
                    f"add_or_update_shortcut:ext:{ext.name}:{payload['exe_path']}",
                    "add_or_update_shortcut",
                    0,
                    ext.name,
                    {
                        "app_name": str(payload.get("app_name") or ext.name),
                        "exe_path": str(payload["exe_path"]),
                        "start_dir": str(payload["start_dir"]) if payload.get("start_dir") else None,
                        "icon_path": str(payload["icon_path"]) if payload.get("icon_path") else None,
                        "launch_options": payload.get("launch_options"),
                        "enable_proton": bool(payload.get("enable_proton", True)),
                    },
                )
            )
            msg = tr("vdf_queue.enqueued", name=ext.name)
            self.status_label.setText(msg)
            if not self._closing_pending:
                self.notify(msg, "info")
            return

        def _proceed() -> None:
            if self._closing_pending:
                return
            self._begin_busy()
            worker = SteamOpWorker(
                lambda: create_steam_shortcut_from_external(
                    paths, ext, launch_options=launch_opts
                ),
                need_steam_closed=True,
            )
            self._track_worker(worker)
            worker.status.connect(self.status_label.setText)

            def _ok(_res: object) -> None:
                self._end_busy()
                self._refresh_shortcuts()
                msg = tr("library.ext_added_steam", name=ext.name)
                self.status_label.setText(msg)
                if not self._closing_pending:
                    self.notify(msg, "success")

            def _err(err: str) -> None:
                self._end_busy()
                if not self._closing_pending:
                    PlainMessageBox.critical(_dialog_parent(cast("MainWindow", self)), __app_name__, err)

            worker.finished_ok.connect(_ok)
            worker.failed.connect(_err)
            worker.start()

        self._confirm_close_steam_async(_proceed)

    def _external_import_saves(self) -> None:
        if self._steam_busy:
            return
        sel = self._selected_library_item()
        if not sel or sel[0] != "external" or not isinstance(sel[1], ExternalLauncherGame):
            return
        ext = sel[1]
        if ext.prefix_dir is None or not ext.prefix_dir.is_dir():
            self.notify(tr("library.ext_no_prefix"), "info")
            return

        targets: list[tuple[str, Path]] = []
        if self.paths is not None:
            for sc in self._steam_shortcuts:
                targets.append((f"[Steam] {sc.app_name}", self.paths.compatdata_dir / str(sc.appid_u32) / "pfx"))
        for sg in self._standalone_games:
            targets.append((f"{tr('library.tag_standalone')} {sg.name}", sg.prefix_dir))

        if not targets:
            self.notify(tr("library.ext_no_import_targets"), "info")
            return

        labels = [t[0] for t in targets]
        picked, ok = QInputDialog.getItem(
            _dialog_parent(cast("MainWindow", self)),
            __app_name__,
            tr("library.ext_pick_save_target", name=ext.name),
            labels,
            0,
            False,
        )
        if not ok or not picked:
            return
        target_label, target_pfx = targets[labels.index(picked)]
        if _is_wine_game_running():
            PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, tr("saves.game_running"))
            return
        self._begin_busy()
        worker = ExtImportSavesWorker(
            ext, target_pfx, target_label, snapshot_fn=self._make_pre_snapshot_fn()
        )
        self._track_worker(worker)

        def _ok(copied: int) -> None:
            self._end_busy()
            msg = tr("library.ext_saves_imported", count=copied, target=target_label)
            self.status_label.setText(msg)
            if not self._closing_pending:
                self.notify(msg, "success")

        def _err(err: str) -> None:
            self._end_busy()
            if not self._closing_pending:
                PlainMessageBox.critical(_dialog_parent(cast("MainWindow", self)), __app_name__, err)

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_err)
        worker.start()

    def _run_exe_in_prefix_dialog(
        self, kind: str | None = None, obj: object | None = None
    ) -> None:
        run_exe_in_prefix_dialog(cast("MainWindow", self), kind=kind, obj=obj)

    def _open_configure_game_dialog(self) -> None:
        if not self._steam_busy:
            open_configure_game_dialog(cast("MainWindow", self))

    @staticmethod
    def _play_key(kind: str, obj: object) -> str:
        """One Play state per library entry."""
        if isinstance(obj, ExternalLauncherGame):
            return f"external:{obj.source}:{obj.name}:{obj.exe_path}"
        if isinstance(obj, ShortcutEntry):
            return f"steam:{obj.appid_u32}"
        return f"{kind}:{getattr(obj, 'game_dir', '') or getattr(obj, 'name', '')}"

    def _update_play_button(
        self, sel: tuple[str, ShortcutEntry | StandaloneGame | ExternalLauncherGame] | None = None
    ) -> None:
        """Play -> Loading... (disabled) -> Stop while running -> Play; Error while the diagnosis is open."""
        btn = self.btn_play_game
        state = self._play.state(self._play_key(*sel)) if sel is not None else ""
        if state == LOADING:
            btn.setText(tr("play.btn_loading") + "." * (self._play.frame % 3 + 1))
            btn.setEnabled(False)
        elif state == RUNNING:
            btn.setText(tr("play.btn_stop"))
            btn.setToolTip(tr("play.running_tip"))
            btn.setEnabled(not self._steam_busy)
        elif state == ERROR:
            btn.setText(tr("play.btn_error"))
            btn.setEnabled(False)
        else:
            btn.setText(tr("library.btn_play"))
            btn.setToolTip("")
            btn.setEnabled(sel is not None and not self._steam_busy)
        self._update_launch_status(sel)
        name = "dangerBtn" if state == RUNNING else "PlayBtn"
        if btn.objectName() != name:
            btn.setObjectName(name)
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def _update_launch_status(
        self, sel: tuple[str, ShortcutEntry | StandaloneGame | ExternalLauncherGame] | None
    ) -> None:
        """The line under the list saying what the selected game's launch is waiting on."""
        phase, size = self._play.activity(self._play_key(*sel)) if sel is not None else ("", 0)
        if phase == "shaders":
            text = tr("play.phase_shaders", size=format_size_bytes(size))
        elif phase == "download":
            text = tr("play.phase_download", size=format_size_bytes(size))
        elif phase == "prepare":
            text = tr("play.phase_prepare")
        else:
            text = ""
        if self.launch_status_label.text() != text:
            self.launch_status_label.setText(text)
            self.launch_status_label.setAccessibleName(text)
        self.launch_status_row.setVisible(bool(text))

    def _selected_row_key(self) -> str:
        row = self.shortcuts_list.currentRow()
        item = self.shortcuts_list.item(row, 0) if row >= 0 else None
        key = item.data(Qt.ItemDataRole.UserRole + 1) if item is not None else None
        return str(key) if key else ""

    def _toggle_favorite(self) -> None:
        key = self._selected_row_key()
        if not key:
            return
        now = library_extras.toggle_favorite(self.settings, key)
        row = self.shortcuts_list.currentRow()
        item = self.shortcuts_list.item(row, 0)
        if item is not None:
            text = item.text().removeprefix("★ ")
            item.setText(("★ " + text) if now else text)
        self.act_favorite.setChecked(now)
        self._filter_library_list()

    def _focus_library_search(self) -> None:
        """Ctrl+F: go to the Library and put the cursor in its search box."""
        from .ui import NAV_PAGES, PAGE_LIBRARY

        self.nav_tabs.setCurrentIndex(NAV_PAGES.index(PAGE_LIBRARY))
        self.library_search_input.setFocus()
        self.library_search_input.selectAll()

    def _playtime_tooltip(self, kind: str, obj: object, played: dict[str, list[float]] | None = None) -> str:
        total, last = library_extras.playtime(self.settings, self._play_key(kind, obj), played)
        if total <= 0:
            return ""
        when = QDateTime.fromSecsSinceEpoch(int(last)).toString("dd/MM/yyyy HH:mm") if last else "-"
        return tr("library.playtime_tip", time=library_extras.format_duration(total), last=when)

    def _on_steam_session_ended(self, key: str) -> None:
        if key.startswith("steam:") and not self._closing_pending:
            snapshot_steam_session(cast("MainWindow", self), key)

    def _on_play_session_ended(self, key: str, seconds: float) -> None:
        library_extras.add_session(self.settings, key, seconds)
        if key.startswith("standalone:") and not self._closing_pending:
            for game in self._standalone_games:
                if game.uid and self._play_key("standalone", game) == key:
                    snapshot_finished_game(cast("MainWindow", self), game)
                    break
        for row in range(self.shortcuts_list.rowCount()):
            item = self.shortcuts_list.item(row, 0)
            data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
            if item is not None and isinstance(data, tuple) and self._play_key(*data) == key:
                item.setToolTip(self._playtime_tooltip(*data))
                if row == self.shortcuts_list.currentRow():
                    self._update_library_details(data)

    def _on_play_changed(self, key: str) -> None:
        if self._play.busy():
            self._library_size_timer.stop()
            if self._library_size_worker is not None:
                self._library_size_worker.requestInterruption()
                self._library_size_worker = None
                self._sizes_pending = True
        elif self._sizes_pending and not self._closing_pending:
            self._library_size_timer.start()
        sel = self._selected_library_item()
        if sel is not None and self._play_key(*sel) == key and not self._closing_pending:
            self._update_play_button(sel)

    def _on_play_failed(self, key: str, name: str, diagnosis: str) -> None:
        if self._closing_pending:
            self._play.acknowledge(key)
            return
        self.status_label.setText(tr("play.failed", name=name))
        dlg = show_text_dialog(
            cast("MainWindow", self),
            tr("play.failed_title"),
            tr("play.failed", name=name),
            diagnosis,
            copy_log=lambda: collect_log_for_clipboard(get_game_log_path(name), extra_text=diagnosis),
        )
        dlg.finished.connect(lambda _r, k=key: self._play.acknowledge(k))

    def _on_play_timed_out(self, _key: str, name: str, steam: bool) -> None:
        if self._closing_pending:
            return
        msg = tr("play.steam_timeout", name=name) if steam else tr("play.timeout", name=name)
        self.status_label.setText(msg)
        if not steam:
            PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, msg)

    def _close_stale_instance(
        self,
        key: str,
        obj: ShortcutEntry | StandaloneGame | ExternalLauncherGame,
        launch: Callable[[], None],
    ) -> None:
        """Launch immediately or after the confirmed cleanup of an old instance."""
        if isinstance(obj, ShortcutEntry):
            exe = Path(_strip_vdf_quotes(obj.exe))
            try:
                game_dir: Path | None = shortcut_game_dir(obj)
            except ValueError:
                game_dir = exe.parent
            compat = self.paths.compatdata_dir / str(obj.appid_u32) if self.paths is not None else None
            name, watch = obj.app_name, watch_paths(game_dir, compat)
        else:
            exe = Path(obj.exe_path)
            name, watch = obj.name, watch_paths(obj.game_dir, obj.prefix_dir)
        attempt = self._play.prepare(key, name)

        def _inspect() -> tuple[set[int], dict[int, float]]:
            pids = stale_instance_pids(exe.name, watch)
            epochs = {pid: epoch for pid in pids if (epoch := process_start_epoch(pid)) is not None}
            return pids, epochs

        def _ready(result: object) -> None:
            if self._closed or self._closing_pending or not self._play.is_preparing(key, attempt):
                return
            if not isinstance(result, tuple):
                self._play.cancel(key)
                return
            pids, epochs = result
            if not pids:
                launch_after_cleanup()
                return
            since = time.strftime("%H:%M", time.localtime(min(epochs.values()))) if epochs else "?"
            box = QMessageBox(
                QMessageBox.Icon.Warning,
                __app_name__,
                tr("play.stale_instance", name=name, since=since),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                _dialog_parent(cast("MainWindow", self)),
            )
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.button(QMessageBox.StandardButton.Yes).setText(tr("play.stale_close_and_play"))
            box.setDefaultButton(QMessageBox.StandardButton.Cancel)  # it kills processes
            answer = box.exec()
            box.deleteLater()
            if answer != QMessageBox.StandardButton.Yes:
                self._play.cancel(key)
                return
            surviving = {pid for pid, epoch in epochs.items() if process_start_epoch(pid) == epoch}
            if not surviving:
                launch_after_cleanup()
                return
            logging.info("Closing old instance of %s: %s", name, sorted(surviving))
            self._play.kill_pids(surviving, on_finished=launch_after_cleanup)

        def launch_after_cleanup() -> None:
            if self._closed or self._closing_pending or not self._play.is_preparing(key, attempt):
                return
            self._play.cancel(key)
            launch()

        def _failed(err: str) -> None:
            if self._play.is_preparing(key, attempt):
                self._play.cancel(key)
                self._on_background_failed(err)

        worker = SteamOpWorker(_inspect)
        self._track_worker(worker)
        worker.finished_ok.connect(_ready)
        worker.failed.connect(_failed)
        worker.start()

    def _play_selected_game(self) -> None:
        """Play the selected game, or stop it when it is already running."""
        from .ui import _PROBLEM_ROLE

        if self._steam_busy:
            return
        sel = self._selected_library_item()
        if not sel:
            return
        kind, obj = sel
        key = self._play_key(kind, obj)
        state = self._play.state(key)
        if state == RUNNING:
            name = obj.app_name if isinstance(obj, ShortcutEntry) else obj.name
            if ask_yes_no(_dialog_parent(cast("MainWindow", self)), tr("play.confirm_stop", name=name)):
                self._play.stop(key)
            return
        if state != "idle":
            return
        row = self.shortcuts_list.currentRow()
        name_item = self.shortcuts_list.item(row, 0) if row >= 0 else None
        if name_item is not None and (problem := name_item.data(_PROBLEM_ROLE)):
            self._offer_problem_fix(problem, kind, obj)
            return
        if (
            isinstance(obj, StandaloneGame)
            and obj.proton_name.strip() in ("", "UMU-Proton")
            and not list_default_proton_dirs()
            and not is_win32_prefix(obj.prefix_dir)
        ):
            from .steam_paths import find_proton_binary

            steam_root = find_steam_root()
            has_steam_proton = steam_root is not None and find_proton_binary(steam_root, include_custom=False)
            if not has_steam_proton and not self._check_standalone_runtime_online(require_umu=False):
                return
        if not self._confirm_play_with_low_memory(obj.app_name if isinstance(obj, ShortcutEntry) else obj.name):
            return
        self._close_stale_instance(key, obj, lambda: self._launch_library_game(key, kind, obj))

    @staticmethod
    def _problem_text(problem: str) -> str:
        return {
            "exe_missing": tr("library.problem_exe_missing"),
            "disk_missing": tr("library.problem_disk_missing"),
            "proton_missing": tr("library.problem_proton_missing"),
        }.get(problem, problem)

    def _offer_problem_fix(self, problem: str, kind: str, obj: object) -> None:
        """Play on a broken game: say what is wrong and offer the fixes (Cancel is the default)."""
        name = obj.app_name if isinstance(obj, ShortcutEntry) else getattr(obj, "name", "")
        box = QMessageBox(_dialog_parent(cast("MainWindow", self)))
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(__app_name__)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(tr("library.problem_title", name=name) + "\n\n" + self._problem_text(problem))
        choose = remove = configure = None
        if problem == "exe_missing" and kind in ("steam", "standalone"):
            choose = box.addButton(tr("library.problem_choose_exe"), QMessageBox.ButtonRole.AcceptRole)
            # Same words as the Library's own button: for a Standalone game it is the full uninstall.
            remove = box.addButton(self.act_remove_game.text().replace("&", ""), QMessageBox.ButtonRole.DestructiveRole)
        elif problem == "proton_missing":
            configure = box.addButton(tr("library.problem_configure"), QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(cancel)
        box.exec()
        clicked = box.clickedButton()
        box.deleteLater()
        if clicked is choose:
            self._choose_new_exe(kind, obj)
        elif clicked is remove:
            self._remove_selected_shortcut()  # asks again before removing anything
        elif clicked is configure:
            self._open_configure_game_dialog()

    def _choose_new_exe(self, kind: str, obj: object) -> None:
        """Point a game whose .exe is gone at the file the user picks (AppID, artwork, playtime kept)."""
        if isinstance(obj, StandaloneGame):
            start = obj.game_dir
        elif isinstance(obj, ShortcutEntry):
            start = Path(_strip_vdf_quotes(obj.start_dir) or str(Path.home()))
        else:
            return
        while not start.is_dir() and start != start.parent:
            start = start.parent
        _pick_file_async(
            _dialog_parent(cast("MainWindow", self)),
            tr("library.problem_choose_exe"),
            start,
            tr("library.problem_exe_filter"),
            lambda picked: self._apply_new_exe(obj, Path(picked)) if picked else None,
        )

    def _apply_new_exe(self, obj: object, new_exe: Path) -> None:
        if isinstance(obj, StandaloneGame):
            try:
                change_standalone_exe(obj.game_dir, new_exe)
            except (OSError, ValueError) as exc:
                self.notify(tr("library.problem_fix_failed", err=exc), "error")
                return
            self.notify(tr("library.problem_fixed", name=obj.name), "success")
        elif isinstance(obj, ShortcutEntry) and self.paths is not None:
            queued = self.enqueue_vdf_edit(
                QueuedVdfEdit(
                    f"update_shortcut_paths:{self.paths.user_id}:{obj.appid_u32}", "update_shortcut_paths",
                    obj.appid_u32, obj.app_name,
                    {"exe_path": str(new_exe), "start_dir": str(new_exe.parent), "expected_exe": obj.exe,
                     "user_id": self.paths.user_id, "steam_root": str(self.paths.steam_root)},
                )
            )
            if not queued:
                return
        self._refresh_shortcuts()

    def _confirm_play_with_low_memory(self, name: str) -> bool:
        """Warn before Play when available physical memory is low."""
        low = low_memory()
        if low is None:
            return True
        free, tmp = low
        text = tr("play.low_memory", name=name, free=format_size_bytes(free))
        if tmp:
            text += "\n\n" + tr("play.low_memory_tmp", tmp=format_size_bytes(tmp))
        logging.warning("Low memory before playing %s: %d bytes free, /tmp in RAM %d", name, free, tmp)
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            __app_name__,
            text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            _dialog_parent(cast("MainWindow", self)),
        )
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.button(QMessageBox.StandardButton.Yes).setText(tr("play.low_memory_play"))
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        answer = box.exec()
        box.deleteLater()
        return answer == QMessageBox.StandardButton.Yes

    def _launch_library_game(
        self, key: str, kind: str, obj: ShortcutEntry | StandaloneGame | ExternalLauncherGame,
    ) -> None:
        if self._scope_busy("maint_write"):
            return
        if isinstance(obj, ShortcutEntry):
            rungameid = (obj.appid_u32 << 32) | 0x02000000
            try:
                game_dir: Path | None = shortcut_game_dir(obj)
            except ValueError:
                game_dir = None
            compat = self.paths.compatdata_dir / str(obj.appid_u32) if self.paths is not None else None
            self._play.watch_only(key, obj.app_name, watch_paths(game_dir, compat))
            QDesktopServices.openUrl(QUrl(f"steam://rungameid/{rungameid}"))
            self.status_label.setText(tr("play.launched", name=obj.app_name))
            return
        title_name = obj.name
        attempt = self._play.prepare(key, title_name)
        paths_snap = self.paths

        def _on_prep_ready(
            status: str,
            msg_or_fallback: str,
            cmd: list[str],
            cwd: Path | None,
            env: dict[str, str] | None,
        ) -> None:
            if self._closing_pending or not self._play.is_preparing(key, attempt):
                return  # closing, or this attempt timed out / was replaced: never launch twice
            if self._scope_busy("maint_write"):
                self._play.cancel(key)
                return
            if status != "ok":
                self._play.cancel(key)
            if status == "win32":
                assert isinstance(obj, StandaloneGame)
                self._warn_if_win32_prefix(obj.prefix_dir)
                return
            if status == "warn":
                PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, msg_or_fallback)
                return
            if status == "error":
                err_log_file = (
                    game_log_dir(obj) / "run.log"
                    if isinstance(obj, StandaloneGame)
                    else get_game_log_path(title_name)
                )
                PlainMessageBox.critical(
                    _dialog_parent(cast("MainWindow", self)),
                    __app_name__,
                    tr("play.error", err=msg_or_fallback),
                    copy_log=lambda: collect_log_for_clipboard(err_log_file, extra_text=msg_or_fallback),
                )
                return
            if msg_or_fallback and isinstance(obj, StandaloneGame):
                obj.proton_name = msg_or_fallback
                fb_msg = tr("play.proton_fallback", name=obj.name, proton=msg_or_fallback)
                self.status_label.setText(fb_msg)
                self.notify(fb_msg, "warning")
            # home2play games log every run from their own launch.sh (any launcher).
            standalone = isinstance(obj, StandaloneGame)
            log_file = None if standalone else get_game_log_path(title_name)
            log_path = game_log_dir(obj) / "run.log" if isinstance(obj, StandaloneGame) else log_file
            self._play.launch(
                key, title_name, cmd, cwd=cwd, env=env, log_file=log_file, log_path=log_path,
                watch=watch_paths(obj.game_dir, obj.prefix_dir), exe_name=Path(obj.exe_path).name,
                shader_dirs=_shader_dirs(obj), download_dirs=(_umu_cache_dir(),),
            )
            self.status_label.setText(tr("play.launched", name=title_name))

        worker = LaunchPrepWorker(kind, obj, paths_snap)
        self._track_worker(worker)
        worker.ready.connect(_on_prep_ready)
        worker.hooks_removed.connect(self._warn_legacy_hooks)

        def _on_inhibit_unavailable(reason: str) -> None:
            if self._closing_pending or getattr(self, "_inhibit_warned", False):
                return  # said once per session: the launcher handles it every time anyway
            self._inhibit_warned = True
            msg = tr("play.inhibit_unavailable", name=title_name, reason=reason)
            logging.warning("%s", msg)
            self.notify(msg, "warning")

        worker.inhibit_unavailable.connect(_on_inhibit_unavailable)
        worker.start()

    def _move_selected_game(self) -> None:
        if self._steam_busy:
            return
        sel = self._selected_library_item()
        game = self._managed_library_game(sel[1]) if sel is not None else None
        if game is not None:
            move_game_to_disk(cast("MainWindow", self), game)

    def _open_winetricks_dialog(
        self, kind: str | None = None, obj: object | None = None
    ) -> None:
        open_winetricks_dialog(cast("MainWindow", self), kind=kind, obj=obj)

    def _switch_game_mode(
        self, game: StandaloneGame, target: str, on_done: Callable[[], None] | None = None,
    ) -> None:
        """Move a managed game to Steam or Standalone mode, leaving nothing of the old mode behind."""
        parent = _dialog_parent(cast("MainWindow", self))
        if self._steam_busy:
            return
        blocked = self.mode_env.mode_note(target)
        if blocked:
            PlainMessageBox.warning(parent, __app_name__, blocked)
            return
        if self.paths is not None and self._vdf_corrupt:
            PlainMessageBox.critical(
                parent, __app_name__, self.vdf_error_banner.text() or tr("library.vdf_error", err="shortcuts.vdf"),
            )
            return
        if is_gamescope_session():
            PlainMessageBox.warning(parent, __app_name__, tr("mode.switch_gaming_mode"))
            return
        if _is_wine_game_running() or self._play.state(self._play_key("standalone", game)) in (LOADING, RUNNING):
            PlainMessageBox.warning(parent, __app_name__, tr("cleanup.wine_running"))
            return
        if target == STEAM and self._warn_if_win32_prefix(game.prefix_dir):
            return
        question = (
            tr("mode.switch_confirm_steam", name=game.name)
            if target == STEAM
            else tr("mode.switch_confirm_standalone", name=game.name)
        )
        if target == STANDALONE and not self._check_standalone_runtime_online():
            return
        if not ask_yes_no(parent, question):
            return
        paths = self.paths

        def _proceed() -> None:
            if self._closing_pending:
                return
            if target == STEAM:
                assert paths is not None
                worker = SteamOpWorker(lambda: switch_to_steam(paths, game), need_steam_closed=True)
            else:
                from .runtime_manager import find_system_umu_run

                needs_runtime = (
                    (find_system_umu_run() is None and not get_umu_run_path().is_file())
                    or not list_umu_proton_dirs()
                )

                def _to_standalone() -> object:
                    if needs_runtime:  # first, so a failed download changes nothing
                        from . import runtime_manager as rm

                        say = worker.status.emit
                        say(tr("add.preparing_runtime"))
                        rm.ensure_umu_run(progress_cb=lambda msg, _pct: say(msg))
                        rm.ensure_umu_database(timeout=15)
                        rm.ensure_umu_proton(progress_cb=lambda msg, _pct: say(msg))
                    return switch_to_standalone(paths, game)

                worker = SteamOpWorker(_to_standalone, need_steam_closed=paths is not None)
            self._begin_busy()
            self._track_worker(worker)
            worker.status.connect(self.status_label.setText)

            def _ok(_res: object) -> None:
                self._end_busy()
                self._refresh_shortcuts()
                mode_name = tr("mode.steam") if target == STEAM else tr("mode.standalone")
                self.status_label.setText(tr("mode.switched", name=game.name, mode=mode_name))
                if on_done is not None and not self._closing_pending:
                    on_done()

            def _err(err: str) -> None:
                self._end_busy()
                if not self._closing_pending:
                    PlainMessageBox.critical(parent, __app_name__, tr("mode.switch_failed", err=err))

            worker.finished_ok.connect(_ok)
            worker.failed.connect(_err)
            worker.start()

        if paths is None:
            _proceed()
        else:
            self._confirm_close_steam_async(_proceed)

    def _remove_steam_shortcut_async(
        self, entry: ShortcutEntry, refresh_games: bool = False, done_msg: str = "",
        *, defer_on_cancel: bool = False, review: bool = True,
    ) -> None:
        """Remove a Steam Non-Steam shortcut in a background thread (or queue it in Gaming Mode)."""
        if not self.paths or self._vdf_corrupt:
            return

        def _queue_removal() -> None:
            closing = self._closed or self._closing_pending
            self.enqueue_vdf_edit(
                QueuedVdfEdit(
                    f"remove_shortcut:{entry.appid_u32}",
                    "remove_shortcut",
                    entry.appid_u32,
                    entry.app_name,
                    {"review_cleanup": review},
                ),
                trigger_watch=not closing,
            )
            if closing:
                return
            if refresh_games:
                self._refresh_games()
            self._refresh_shortcuts()
            self.status_label.setText(done_msg or tr("vdf_queue.enqueued", name=entry.app_name))
        if self.should_queue_vdf_edits():
            _queue_removal()
            return

        paths = self.paths

        def _start_remove() -> None:
            if self._closing_pending:
                return
            self._begin_busy()
            self.status_label.setText(tr("library.removing", name=entry.app_name))

            worker = RemoveShortcutWorker(paths, entry)
            self._track_worker(worker)

            def _on_removed(removed: bool) -> None:
                self._end_busy()
                if refresh_games:
                    self._refresh_games()
                if removed or refresh_games:
                    self._refresh_shortcuts()
                    self.status_label.setText(done_msg or tr("library.removed", name=entry.app_name))
                if removed and review and not self._closing_pending:
                    from .ui_maintenance import offer_maintenance_review

                    offer_maintenance_review(
                        cast("MainWindow", self), "games", details=entry.app_name, appids={entry.appid_u32},
                    )

            def _on_remove_err(err: str) -> None:
                self._end_busy()
                self.status_label.setText(done_msg or tr("status.ready"))
                if not self._closing_pending:
                    PlainMessageBox.critical(_dialog_parent(cast("MainWindow", self)), __app_name__, err)

            worker.done.connect(_on_removed)
            worker.failed.connect(_on_remove_err)
            worker.start()

        self._confirm_close_steam_async(_start_remove, on_cancelled=_queue_removal if defer_on_cancel else None)

    def _uninstall_standalone_async(
        self,
        sa: StandaloneGame,
        *,
        steam_entry: ShortcutEntry | None = None,
        refresh_games: bool = False,
    ) -> None:
        """Plan the uninstall in the background, let the user pick the parts, then remove them."""
        if _is_wine_game_running() or self._play.state(self._play_key("standalone", sa)) in (LOADING, RUNNING):
            PlainMessageBox.warning(_dialog_parent(cast("MainWindow", self)), __app_name__, tr("cleanup.wine_running"))
            return
        self._begin_busy()
        self.status_label.setText(tr("uninstall.planning", name=sa.name))
        planner = SteamOpWorker(lambda: plan_uninstall(sa))
        self._track_worker(planner)

        def _on_err(err: str) -> None:
            self._end_busy()
            self.status_label.setText(tr("status.ready"))
            if not self._closing_pending:
                PlainMessageBox.critical(_dialog_parent(cast("MainWindow", self)), __app_name__, err)

        def _on_planned(plan: object) -> None:
            self._end_busy()
            self.status_label.setText(tr("status.ready"))
            if self._closing_pending or not isinstance(plan, UninstallPlan):
                return
            selected = ask_uninstall(_dialog_parent(cast("MainWindow", self)), plan, also_steam=steam_entry is not None)
            if selected is None:
                return
            self._begin_busy()
            self.status_label.setText(tr("uninstall.running", name=sa.name))

            snap = self._make_pre_snapshot_fn(force=True, game=sa)

            def _uninstall() -> UninstallResult:
                if _is_wine_game_running():
                    raise RuntimeError(tr("cleanup.wine_running"))
                return execute_uninstall(plan, selected, snap)

            worker = SteamOpWorker(_uninstall)
            self._track_worker(worker)
            worker.finished_ok.connect(_on_done)
            worker.failed.connect(_on_err)
            worker.start()

        def _on_done(result: object) -> None:
            self._end_busy()
            if self._closing_pending or not isinstance(result, UninstallResult):
                return
            msg = tr("uninstall.done", name=sa.name, size=format_size_bytes(result.freed_bytes))
            if refresh_games or GAME_FILES in result.removed:
                self._refresh_games()
            self._refresh_shortcuts()
            self.status_label.setText(msg if not result.errors or result.removed else tr("status.ready"))
            if result.errors:
                PlainMessageBox.warning(
                    _dialog_parent(cast("MainWindow", self)),
                    __app_name__,
                    tr("uninstall.errors", errors="\n".join(result.errors)),
                )
                if SHORTCUTS not in result.removed:
                    return
            def _finish_shortcut() -> None:
                if steam_entry is not None and self.paths is not None:
                    self._remove_steam_shortcut_async(
                        steam_entry, done_msg=msg, defer_on_cancel=True, review=result.remaining is None,
                    )

            remaining = result.remaining
            if remaining is None:
                _finish_shortcut()
                return
            selected = ask_uninstall(_dialog_parent(cast("MainWindow", self)), remaining)
            if not selected:
                _finish_shortcut()
                return

            snapshot = self._make_pre_snapshot_fn(force=True, game=sa)

            def _remove_leftovers() -> UninstallResult:
                if _is_wine_game_running():
                    raise RuntimeError(tr("cleanup.wine_running"))
                return execute_uninstall(remaining, selected, snapshot)

            def _leftovers_done(value: object) -> None:
                self._end_busy()
                if self._closing_pending or not isinstance(value, UninstallResult):
                    return
                self._refresh_shortcuts()
                if GAME_FILES in value.removed:
                    self._refresh_games()
                if value.errors:
                    PlainMessageBox.warning(
                        _dialog_parent(cast("MainWindow", self)),
                        __app_name__,
                        tr("uninstall.errors", errors="\n".join(value.errors)),
                    )
                else:
                    self.status_label.setText(
                        tr(
                            "uninstall.done", name=sa.name,
                            size=format_size_bytes(result.freed_bytes + value.freed_bytes),
                        )
                    )
                _finish_shortcut()

            self._begin_busy()
            self.status_label.setText(tr("cleanup.scanning"))
            cleanup_worker = SteamOpWorker(_remove_leftovers)
            self._track_worker(cleanup_worker)
            cleanup_worker.finished_ok.connect(_leftovers_done)
            cleanup_worker.failed.connect(_on_err)
            cleanup_worker.start()

        planner.finished_ok.connect(_on_planned)
        planner.failed.connect(_on_err)
        planner.start()

    def _remove_selected_shortcut(self) -> None:
        if self._steam_busy:
            return
        sel = self._selected_library_item()
        if not sel:
            return
        self._review_game_removal(*sel)

    def _review_game_removal(self, kind: str, obj: object) -> None:
        if self._steam_busy or self._closing_pending or kind == "external":
            return
        if kind == "standalone":
            if isinstance(obj, StandaloneGame):
                self._uninstall_standalone_async(obj)
            return

        if kind != "steam" or not isinstance(obj, ShortcutEntry):
            return
        entry = obj
        if not self.paths or self._vdf_corrupt:
            return
        game = self._managed_library_game(entry)
        if game is not None:
            self._uninstall_standalone_async(game, steam_entry=entry)
            return
        if not ask_yes_no(
            _dialog_parent(cast("MainWindow", self)),
            tr("library.remove_confirm", name=entry.app_name),
        ):
            return
        self._remove_steam_shortcut_async(entry)
