"""Proton in batch: home2play games (standalone and Steam shortcuts) with target Proton selector.

Never downloads UMU-Proton implicitly: Steam users default to Steam's official Proton (or pick an
already-installed Proton / explicit GitHub download with confirmation). Only checked rows are modified.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from .. import __app_name__
from ..i18n import tr
from ..proton_policy import (
    DEFAULT_PROTON_ID,
    effective_proton_name,
    is_default,
    newest_default_proton,
    retarget_default_games,
    set_games_proton,
    use_previous_proton,
)
from ..runtime_manager import (
    check_runtime_updates,
    ensure_umu_proton,
    list_installed_compat_tools,
)
from ..standalone import list_standalone_games, match_owned_shortcuts, primary_owned_shortcuts
from ..steam_compat import bulk_migrate_compat_tool, get_compat_tool_map
from ..steam_paths import SteamPaths, find_steam_root, list_installed_protons, resolve_builtin_proton
from ..steam_vdf import load_shortcuts
from ..ui_cards import (
    PlainMessageBox,
    _BusyGuardedDialog,
    _dialog_guard,
    _dialog_parent,
    _format_worker_error,
    clamp_dialog_size,
    dialog_footer,
)
from ..ui_workers import SteamOpWorker
from ..vdf_queue import QueuedVdfEdit

if TYPE_CHECKING:
    from ..ui import MainWindow

STEAM_DEFAULT_PROTON_ID = "__steam_default__"
DOWNLOAD_NEWEST_PROTON_ID = "__download_umu__"


@dataclass(frozen=True)
class ProtonRow:
    name: str
    source: str  # "deckinstall" | "shortcut"
    current: str  # Proton in use now ("" = Steam's default tool)
    newest: bool  # already on the newest local UMU-Proton
    game_dir: Path | None = None  # home2play game (set even on Steam shortcuts owned by a game)
    steam_tools: tuple[tuple[int, str], ...] = ()
    has_previous: bool = False


@dataclass
class _ProtonBulkState:
    busy: bool = False
    newest: str = ""
    custom_map: dict[str, str] = field(default_factory=dict)
    has_official_steam: bool = False
    current_rows: list[ProtonRow] = field(default_factory=list)


def collect_rows(paths: SteamPaths | None) -> tuple[list[ProtonRow], str]:
    """(rows, newest local default Proton name) for the dialog."""
    newest = newest_default_proton()
    newest_name = newest.name if newest is not None else ""
    games = list_standalone_games()
    shortcuts = []
    compat: dict[int, str] = {}
    if paths is not None:
        try:
            shortcuts = load_shortcuts(paths.shortcuts_vdf)
            compat = get_compat_tool_map(paths.config_vdf)
        except Exception:
            logging.exception("Could not read Steam shortcuts for bulk Proton")
    owned = match_owned_shortcuts(shortcuts, games, paths.user_id if paths else None)
    primary = primary_owned_shortcuts(shortcuts, owned)
    chosen_appids = {entry.appid_u32 for entry in primary.values()}
    rows = [
        ProtonRow(
            name=g.name,
            source="deckinstall",
            current=effective_proton_name(g),
            newest=bool(newest_name) and (is_default(g) or g.proton_name.strip() == newest_name),
            game_dir=g.game_dir,
            has_previous=bool(str(g.meta.get("proton_previous") or "").strip()),
        )
        for g in games
        if g.game_dir not in primary
    ]
    for sc in shortcuts:
        game = owned.get(sc.appid_u32)
        if game is None or sc.appid_u32 not in chosen_appids:
            continue
        tool = compat.get(sc.appid_u32, "")
        rows.append(
            ProtonRow(
                name=game.name,
                source="shortcut",
                current=tool,
                newest=bool(newest_name) and tool == newest_name,
                game_dir=game.game_dir,
                steam_tools=((sc.appid_u32, tool),),
                has_previous=bool(str(game.meta.get("proton_previous") or "").strip()),
            )
        )
    rows.sort(key=lambda r: r.name.lower())
    return rows, newest_name


def collect_target_options(
    paths: SteamPaths | None, newest_name: str
) -> tuple[list[tuple[str, str]], dict[str, str], bool]:
    """Return (combo_items, custom_folder_by_id, has_official_steam) with zero network access."""
    steam_root = paths.steam_root if paths is not None else find_steam_root()
    installed = list_installed_protons(steam_root) if steam_root is not None else []
    official = [(tid, label) for tid, label in installed if steam_root and resolve_builtin_proton(tid, steam_root)]
    custom = list_installed_compat_tools()
    has_official = bool(official)

    options: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    custom_map: dict[str, str] = {}

    if paths is not None or has_official:
        options.append((STEAM_DEFAULT_PROTON_ID, tr("proton.steam_default_label")))
        seen_ids.add(STEAM_DEFAULT_PROTON_ID)
        for tid, label in official:
            if tid and tid not in seen_ids:
                options.append((tid, label))
                seen_ids.add(tid)
    if newest_name and DEFAULT_PROTON_ID not in seen_ids:
        options.append((DEFAULT_PROTON_ID, f"{tr('proton.default_label')} ({newest_name})"))
        seen_ids.add(DEFAULT_PROTON_ID)

    for tool in custom:
        custom_map[tool.tool_id] = tool.folder_name
        custom_map[tool.folder_name] = tool.folder_name
        if tool.tool_id not in seen_ids:
            options.append((tool.tool_id, tool.folder_name))
            seen_ids.add(tool.tool_id)

    options.append((DOWNLOAD_NEWEST_PROTON_ID, tr("proton_bulk.target_download_umu")))
    return options, custom_map, has_official


def ensure_newest_default_proton(
    progress: Callable[[str], None] | None = None,
    *,
    retarget_defaults: bool = True,
) -> str:
    """Download a newer UMU-Proton when GitHub has one; optionally retarget all Default games."""
    before = newest_default_proton()
    info = check_runtime_updates(force=True).get("umu_proton", {})
    if info.get("update_available") or not info.get("installed"):
        ensure_umu_proton(
            force_update=bool(info.get("update_available")),
            progress_cb=(lambda msg, _pct: progress(msg)) if progress is not None else None,
        )
    after = newest_default_proton()
    if after is None:
        raise RuntimeError(tr("proton.none_found"))
    if retarget_defaults and before is not None and before.name != after.name:
        retarget_default_games(before.name)
    return after.name


class _LoadWorker(QThread):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, paths: SteamPaths | None) -> None:
        super().__init__()
        self._paths = paths

    def run(self) -> None:
        try:
            rows, newest = collect_rows(self._paths)
            target_info = collect_target_options(self._paths, newest)
            self.ready.emit((rows, newest, target_info))
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))


class _ApplyWorker(QThread):
    """Apply the selected Proton target to checked games (only downloads if explicitly requested)."""

    status = Signal(str)
    done = Signal(str, int, list)
    failed = Signal(str)

    def __init__(
        self,
        game_dirs: list[Path],
        target_id: str,
        standalone_tool: str,
        download_proton: bool,
    ) -> None:
        super().__init__()
        self._dirs = game_dirs
        self._target_id = target_id
        self._standalone_tool = standalone_tool
        self._download_proton = download_proton

    def run(self) -> None:
        try:
            if self._download_proton:
                resolved = ensure_newest_default_proton(self.status.emit, retarget_defaults=False)
                standalone_arg = ""
            else:
                resolved = self._target_id
                standalone_arg = self._standalone_tool
            changed, errors = set_games_proton(self._dirs, standalone_arg) if self._dirs else (0, [])
            self.done.emit(resolved, changed, errors)
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))


def bulk_proton_dialog(
    win: MainWindow,
    *,
    preferred_tool: str = "",
    on_close: Callable[[], None] | None = None,
    only_if_pinned: bool = False,
) -> None:
    """Open the batch Proton dialog (load off the UI thread)."""
    if getattr(win, "_bulk_proton_loading", False):
        return
    win._bulk_proton_loading = True  # type: ignore[attr-defined]
    win.status_label.setText(tr("proton_bulk.loading"))
    worker = _LoadWorker(win.paths)
    win._track_worker(worker)

    def _loaded(res: object) -> None:
        win._bulk_proton_loading = False  # type: ignore[attr-defined]
        win.status_label.setText(tr("status.ready"))
        if win._closing_pending or not isinstance(res, tuple) or len(res) != 3:
            return
        rows, newest, target_info = res
        if only_if_pinned:
            if any(not row.newest for row in rows):
                _show(win, rows, newest, target_info, preferred_tool=preferred_tool)
        elif not rows:
            PlainMessageBox.information(_dialog_parent(win), __app_name__, tr("proton_bulk.empty"))
        else:
            _show(win, rows, newest, target_info, preferred_tool=preferred_tool)
        if on_close is not None:
            on_close()

    def _failed(err: str) -> None:
        win._bulk_proton_loading = False  # type: ignore[attr-defined]
        win.status_label.setText(tr("status.ready"))
        if not win._closing_pending:
            PlainMessageBox.critical(_dialog_parent(win), __app_name__, tr("proton.error", err=err))
            if on_close is not None:
                on_close()

    worker.ready.connect(_loaded)
    worker.failed.connect(_failed)
    worker.start()


def _source_text(row: ProtonRow) -> str:
    return tr("proton_bulk.source_deckinstall") if row.source == "deckinstall" else tr("proton_bulk.source_shortcut")


def _row_matches_target(row: ProtonRow, target_id: str, newest: str, custom_map: dict[str, str]) -> bool:
    if target_id == STEAM_DEFAULT_PROTON_ID:
        if not row.steam_tools:
            return True
        return row.current == ""
    if target_id == DOWNLOAD_NEWEST_PROTON_ID:
        return row.newest
    if target_id == DEFAULT_PROTON_ID:
        return row.newest or (row.game_dir is not None and not row.steam_tools and row.current == newest)
    folder = custom_map.get(target_id, target_id)
    return bool(row.current and row.current in (target_id, folder))


class ProtonBulkDialog(_BusyGuardedDialog):
    """Typed batch Proton selector dialog for standalone games and owned Steam shortcuts."""

    def __init__(
        self,
        win: MainWindow,
        rows: list[ProtonRow],
        newest: str,
        target_info: tuple[list[tuple[str, str]], dict[str, str], bool],
        *,
        preferred_tool: str = "",
    ) -> None:
        self._win = win
        self._state = _ProtonBulkState(
            newest=newest,
            custom_map=dict(target_info[1]),
            has_official_steam=target_info[2],
        )
        super().__init__(_dialog_parent(win), lambda: self._state.busy)
        self.setWindowTitle(tr("proton_bulk.title"))
        clamp_dialog_size(self, 900, 580, self.parentWidget())
        self._alive = _dialog_guard(self)

        self._build_ui()
        preferred_id = (
            next(
                (tool_id for tool_id, _ in target_info[0] if target_info[1].get(tool_id) == preferred_tool),
                None,
            )
            if preferred_tool
            else None
        )
        self._populate_targets(*target_info, preserve_id=preferred_id)
        self._fill(rows)
        self._connect_signals()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        hint = QLabel(tr("proton_bulk.hint"))
        hint.setWordWrap(True)
        lay.addWidget(hint)

        target_row = QHBoxLayout()
        lbl_target = QLabel(tr("proton_bulk.target_label"))
        self.cmb_target = QComboBox()
        target_row.addWidget(lbl_target)
        target_row.addWidget(self.cmb_target, 1)
        lay.addLayout(target_row)

        self.tbl = QTableWidget(0, 4)
        self.tbl.setHorizontalHeaderLabels(
            [tr("table.name"), tr("proton_bulk.col_source"), tr("proton_bulk.col_current"), tr("proton_bulk.col_state")]
        )
        self.tbl.verticalHeader().setVisible(False)
        self.tbl.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        header = self.tbl.horizontalHeader()
        header.setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for col in (1, 2, 3):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
        lay.addWidget(self.tbl, 1)

        self.lbl_status = QLabel()
        self.lbl_status.setObjectName("MutedText")
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)

        self.btn_select_all = QPushButton(tr("optiscaler_bulk.btn_select_all"))
        self.btn_select_none = QPushButton(tr("optiscaler_bulk.btn_select_none"))
        self.btn_update = QPushButton(tr("proton_bulk.btn_update"))
        self.btn_update.setObjectName("primaryBtn")
        self.btn_previous = QPushButton(tr("configure.btn_previous_proton"))
        self.btn_previous.setToolTip(tr("proton_bulk.btn_previous_tip"))
        self.btn_close = QPushButton(tr("proton_bulk.btn_close"))
        lay.addLayout(dialog_footer(self.btn_update, left=(self.btn_select_all, self.btn_select_none)))
        lay.addLayout(dialog_footer(self.btn_close, left=(self.btn_previous,)))

        self._actions = (
            self.cmb_target,
            self.btn_update,
            self.btn_previous,
            self.btn_select_all,
            self.btn_select_none,
            self.btn_close,
        )

    def _connect_signals(self) -> None:
        self.cmb_target.currentIndexChanged.connect(lambda _idx: self._sync_target_states())
        self.btn_close.clicked.connect(self.accept)
        self.btn_select_all.clicked.connect(lambda: self._set_all(Qt.CheckState.Checked))
        self.btn_select_none.clicked.connect(lambda: self._set_all(Qt.CheckState.Unchecked))
        self.btn_update.clicked.connect(lambda: self._update(self._checked()))
        self.btn_previous.clicked.connect(self._previous)

    def _populate_targets(
        self,
        options: list[tuple[str, str]],
        custom_map: dict[str, str],
        has_official: bool,
        *,
        preserve_id: str | None = None,
    ) -> None:
        self._state.custom_map = dict(custom_map)
        self._state.has_official_steam = has_official
        self.cmb_target.blockSignals(True)
        self.cmb_target.clear()
        for tid, label in options:
            self.cmb_target.addItem(label, tid)
        selected_idx = 0
        if preserve_id:
            idx = self.cmb_target.findData(preserve_id)
            if idx >= 0:
                selected_idx = idx
        self.cmb_target.setCurrentIndex(selected_idx)
        self.cmb_target.blockSignals(False)

    def _sync_target_states(self) -> None:
        target_id = str(self.cmb_target.currentData() or STEAM_DEFAULT_PROTON_ID)
        newest_local = self._state.newest
        custom_map = self._state.custom_map
        self.tbl.blockSignals(True)
        was_sorting = self.tbl.isSortingEnabled()
        self.tbl.setSortingEnabled(False)
        for i in range(self.tbl.rowCount()):
            it = self.tbl.item(i, 0)
            if it is None:
                continue
            r = it.data(Qt.ItemDataRole.UserRole)
            matches = _row_matches_target(r, target_id, newest_local, custom_map)
            it.setCheckState(Qt.CheckState.Unchecked if matches else Qt.CheckState.Checked)
            self.tbl.setItem(
                i,
                3,
                QTableWidgetItem(tr("proton_bulk.state_on_target") if matches else tr("proton_bulk.state_will_change")),
            )
        self.tbl.setSortingEnabled(was_sorting)
        self.tbl.blockSignals(False)

    def _fill(self, data: list[ProtonRow]) -> None:
        self._state.current_rows[:] = data
        self.tbl.setSortingEnabled(False)
        self.tbl.setRowCount(0)
        for r in data:
            row = self.tbl.rowCount()
            self.tbl.insertRow(row)
            it = QTableWidgetItem(r.name)
            it.setData(Qt.ItemDataRole.UserRole, r)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            self.tbl.setItem(row, 0, it)
            self.tbl.setItem(row, 1, QTableWidgetItem(_source_text(r)))
            if r.game_dir is None or r.steam_tools:
                proton = r.current or tr("proton.steam_default_label")
            else:
                proton = r.current or tr("proton.default_label")
            self.tbl.setItem(row, 2, QTableWidgetItem(proton))
            self.tbl.setItem(row, 3, QTableWidgetItem(""))
        self._sync_target_states()
        self.tbl.setSortingEnabled(True)

    def _checked(self) -> list[ProtonRow]:
        return [
            it.data(Qt.ItemDataRole.UserRole)
            for i in range(self.tbl.rowCount())
            if (it := self.tbl.item(i, 0)) is not None and it.checkState() == Qt.CheckState.Checked
        ]

    def _set_all(self, state: Qt.CheckState) -> None:
        for i in range(self.tbl.rowCount()):
            it = self.tbl.item(i, 0)
            if it is not None:
                it.setCheckState(state)

    def _set_busy(self, on: bool) -> None:
        self._state.busy = on
        if not self._alive():
            return
        for b in self._actions:
            b.setEnabled(not on)

    def _set_status(self, text: str) -> None:
        self._win.status_label.setText(text)
        if self._alive():
            self.lbl_status.setText(text)

    def _finish_reload(self, extra: list[str]) -> None:
        self._set_busy(False)
        self._set_status(tr("status.ready"))
        if extra:
            parent = self if self._alive() else _dialog_parent(self._win)
            if self._alive() or not self._win._closing_pending:
                PlainMessageBox.information(parent, __app_name__, "\n".join(extra))

    def _reload(self, extra: list[str]) -> None:
        self._win._refresh_shortcuts()
        if not self._alive() or self._win._closing_pending:
            self._finish_reload(extra)
            return
        self._set_busy(True)
        self._set_status(tr("proton_bulk.loading"))
        prev_target = str(self.cmb_target.currentData() or "")
        loader = _LoadWorker(self._win.paths)
        self._win._track_worker(loader)

        def _ready(res: object) -> None:
            if self._alive() and isinstance(res, tuple) and len(res) == 3:
                fresh_rows, fresh_newest, fresh_targets = res
                self._state.newest = fresh_newest
                self._populate_targets(
                    fresh_targets[0], fresh_targets[1], fresh_targets[2], preserve_id=prev_target
                )
                self._fill(fresh_rows)
            self._finish_reload(extra)

        def _fail(err: str) -> None:
            self._finish_reload([*extra, tr("proton.error", err=err)])

        loader.ready.connect(_ready)
        loader.failed.connect(_fail)
        loader.start()

    def _steam_write(
        self,
        appids: list[int],
        tool: str,
        lines: list[str],
        *,
        skip_confirm: bool = False,
    ) -> None:
        paths = self._win.paths
        if not appids or paths is None:
            self._reload(lines)
            return
        display_tool = tool or tr("proton.steam_default_label")
        if self._win.should_queue_vdf_edits():
            edit = QueuedVdfEdit(
                f"bulk_migrate_compat:{tool}:{','.join(map(str, appids))}",
                "bulk_migrate_compat",
                0,
                tr("proton_bulk.queue_label", tool=display_tool),
                {"appids": appids, "target_tool": tool},
            )
            if self._win.enqueue_vdf_edit(edit):
                self._reload([*lines, tr("proton_bulk.queued", count=len(appids))])
            else:
                self._reload(lines)
            return

        auto_snap = self._win._is_auto_snapshot_enabled()

        def _write() -> int:
            for appid in appids:
                self._win._auto_snapshot_if_enabled(
                    paths.compatdata_dir / str(appid) / "pfx",
                    str(appid),
                    "proton-bulk-migrate",
                    "proton",
                    enabled=auto_snap,
                )
            return bulk_migrate_compat_tool(paths.config_vdf, appids, tool)

        def _go() -> None:
            if not self._alive() or self._win._closing_pending:
                self._set_busy(False)
                return
            self._win._begin_busy()
            worker = SteamOpWorker(_write, need_steam_closed=True)
            self._win._track_worker(worker)
            worker.status.connect(self._set_status)

            def _ok(count: object) -> None:
                self._win._end_busy()
                self._reload([*lines, tr("proton_bulk.migrated", count=count, tool=display_tool)])

            def _err(err: str) -> None:
                self._win._end_busy()
                self._reload([*lines, tr("proton.error", err=err)])

            worker.finished_ok.connect(_ok)
            worker.failed.connect(_err)
            worker.start()

        if skip_confirm:
            _go()
        else:
            self._win._confirm_close_steam_async(
                _go,
                on_cancelled=lambda: self._reload([*lines, tr("proton_bulk.steam_skipped")]),
                parent=self,
                alive_fn=self._alive,
            )

    def _update(self, selection: list[ProtonRow]) -> None:
        if not selection:
            PlainMessageBox.information(self, __app_name__, tr("proton_bulk.none_selected"))
            return
        target_id = str(self.cmb_target.currentData() or STEAM_DEFAULT_PROTON_ID)
        custom_map = self._state.custom_map
        dirs = [
            r.game_dir
            for r in selection
            if r.game_dir is not None and not (target_id == STEAM_DEFAULT_PROTON_ID and not r.steam_tools)
        ]
        appids = list(dict.fromkeys(appid for r in selection for appid, _ in r.steam_tools))
        if not dirs and not appids:
            PlainMessageBox.information(self, __app_name__, tr("proton_bulk.none_selected"))
            return
        download_proton = target_id == DOWNLOAD_NEWEST_PROTON_ID
        has_official = bool(
            self._state.has_official_steam or self._win.paths is not None or self._win._steam_root_found
        )
        if download_proton and has_official:
            ans = PlainMessageBox.question(
                self,
                __app_name__,
                tr("proton_bulk.confirm_download_steamos"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        standalone_tool = (
            ""
            if target_id in (STEAM_DEFAULT_PROTON_ID, DEFAULT_PROTON_ID, DOWNLOAD_NEWEST_PROTON_ID)
            else custom_map.get(target_id, target_id)
        )

        def _launch_apply(confirmed_steam: bool) -> None:
            if not self._alive() or self._win._closing_pending:
                return
            self._set_busy(True)
            worker = _ApplyWorker(dirs, target_id, standalone_tool, download_proton)
            self._win._track_worker(worker)
            worker.status.connect(self._set_status)

            def _done(resolved: str, changed: int, errors: list[str]) -> None:
                self._set_status(tr("status.ready"))
                if not self._alive():
                    self._set_busy(False)
                    return
                label_name = resolved if resolved != STEAM_DEFAULT_PROTON_ID else tr("proton.steam_default_label")
                steam_tool = "" if target_id == STEAM_DEFAULT_PROTON_ID else resolved
                lines = [tr("proton_bulk.games_updated", count=changed, name=label_name)] if dirs else []
                self._steam_write(appids, steam_tool, lines + errors, skip_confirm=confirmed_steam)

            def _fail(err: str) -> None:
                self._set_status(tr("status.ready"))
                self._reload([tr("proton.error", err=err)])

            worker.done.connect(_done)
            worker.failed.connect(_fail)
            worker.start()

        if appids and self._win.paths is not None and not self._win.should_queue_vdf_edits():
            self._win._confirm_close_steam_async(
                lambda: _launch_apply(True),
                parent=self,
                alive_fn=self._alive,
            )
        else:
            _launch_apply(False)

    def _previous(self) -> None:
        selection = {row.game_dir: row for row in self._checked() if row.game_dir is not None and row.has_previous}
        if not selection:
            PlainMessageBox.information(self, __app_name__, tr("proton_bulk.no_previous"))
            return
        paths = self._win.paths
        needs_steam_write = paths is not None and any(row.steam_tools for row in selection.values())
        queued = self._win.should_queue_vdf_edits()
        self._set_busy(True)

        def _go() -> None:
            self._win._begin_busy()

            def _job() -> tuple[int, list[str], dict[str, list[int]]]:
                errors: list[str] = []
                writes: dict[str, list[int]] = {}
                changed = 0
                for directory, row in selection.items():
                    try:
                        game = use_previous_proton(directory)
                        changed += 1
                        for appid, _ in row.steam_tools:
                            writes.setdefault(game.proton_name, []).append(appid)
                    except (OSError, ValueError) as exc:
                        errors.append(f"{row.name}: {exc}")
                pending = {}
                for tool, ids in writes.items():
                    if queued:
                        pending[tool] = ids
                    elif paths is not None:
                        try:
                            bulk_migrate_compat_tool(paths.config_vdf, ids, tool)
                        except Exception as exc:
                            errors.append(str(exc))
                            pending[tool] = ids
                return changed, errors, pending

            worker = SteamOpWorker(_job, need_steam_closed=needs_steam_write and not queued)
            self._win._track_worker(worker)

            def _done(result: object) -> None:
                self._win._end_busy()
                assert isinstance(result, tuple)
                changed, errors, pending = result
                for tool, ids in pending.items():
                    self._win.enqueue_vdf_edit(
                        QueuedVdfEdit(
                            f"bulk_migrate_compat:{tool}:{','.join(map(str, ids))}",
                            "bulk_migrate_compat",
                            0,
                            tr("proton_bulk.queue_label", tool=tool),
                            {"appids": ids, "target_tool": tool},
                        ),
                        trigger_watch=queued,
                    )
                self._reload([tr("proton_games.changed", count=changed), *errors])

            def _failed(err: str) -> None:
                self._win._end_busy()
                self._reload([tr("proton.error", err=err)])

            worker.finished_ok.connect(_done)
            worker.failed.connect(_failed)
            worker.start()

        if needs_steam_write and not queued:
            self._win._confirm_close_steam_async(
                _go, on_cancelled=lambda: self._set_busy(False), parent=self, alive_fn=self._alive
            )
        else:
            _go()


def _show(
    win: MainWindow,
    rows: list[ProtonRow],
    newest: str,
    target_info: tuple[list[tuple[str, str]], dict[str, str], bool],
    *,
    preferred_tool: str = "",
) -> None:
    dlg = ProtonBulkDialog(win, rows, newest, target_info, preferred_tool=preferred_tool)
    dlg.exec()
    dlg.deleteLater()
