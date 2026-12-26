"""Folder-based Save Sync dialog with typed state and background planning/sync/preview workers."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QThread, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__
from .. import save_sync_repo as repo
from ..app_paths import saves_dir
from ..i18n import tr
from ..play_monitor import running_game_prefixes
from ..save_sources import is_nexus_running
from ..save_sync import (
    StoredSyncCopy,
    SyncDryRunPreview,
    SyncGameTarget,
    SyncPlanItem,
    SyncRemoteChangedError,
    list_unlinked_sync_copies,
    mark_newer_elsewhere,
    plan_sync_all,
    preview_sync_operation,
    pull_game_saves,
    push_game_saves,
    sync_dir,
)
from ..steam_vdf import shutdown_steam
from ..ui_cards import (
    PlainMessageBox,
    _dialog_parent,
    _format_worker_error,
    _pick_dir_async,
    _SortableTableItem,
    ask_yes_no,
    clamp_dialog_size,
    dialog_footer,
    format_size_bytes,
)
from ..ui_workers import SteamOpWorker
from ..ui_workers_library import close_steam_for_edit
from .save_conflict_dialog import (
    ask_conflict_choice,
    confirm_sync_game,
    local_saves_line,
    localize_sync_reason,
    newer_elsewhere_note,
    show_sync_preview,
)

if TYPE_CHECKING:
    from ..ui import MainWindow


@dataclass(frozen=True)
class FolderSyncOps:
    """Injectable operations so save_sync_dialog facade monkeypatches work transparently."""

    collect_targets: Callable[[MainWindow], list[Any]]
    snapshot_keep: Callable[[Any], int]
    refresh_saves_page: Callable[..., None]
    confirm_steam_restore: Callable[[QWidget | None], bool]
    pull_targets_cloud: Callable[[SyncPlanItem, str], bool]
    steam_running_for_restore: Callable[[], bool]
    plan_sync_all: Callable[[list[SyncGameTarget], Path], list[SyncPlanItem]] = plan_sync_all
    mark_newer_elsewhere: Callable[[list[SyncPlanItem], Path, Path], list[SyncPlanItem]] = mark_newer_elsewhere
    list_unlinked_sync_copies: Callable[[Path, list[SyncPlanItem]], list[StoredSyncCopy]] = list_unlinked_sync_copies
    push_game_saves: Callable[..., object] = push_game_saves
    pull_game_saves: Callable[..., tuple[int, object]] = pull_game_saves
    preview_sync_operation: Callable[..., SyncDryRunPreview] = preview_sync_operation
    running_game_prefixes: Callable[[tuple[Path, ...]], set[Path]] = running_game_prefixes
    shutdown_steam: Callable[[], bool] = shutdown_steam
    saves_dir: Callable[[], Path] = saves_dir
    sync_dir: Callable[[], Path] = sync_dir
    ask_conflict_choice: Callable[[QWidget, SyncPlanItem, str], str] = ask_conflict_choice


@dataclass
class _FolderSyncState:
    open: bool = True
    syncing: bool = False
    plan_req_id: int = 0
    current_plan: list[SyncPlanItem] = field(default_factory=list)
    planned_root: Path | None = None
    plan_summary: str = ""
    local_lines: dict[tuple[str, str], str] = field(default_factory=dict)


class _PlanSyncWorker(QThread):
    ready = Signal(int, list, list, object)  # tuple keys cannot pass through QVariantMap
    failed = Signal(int, str)

    def __init__(self, req_id: int, games: list[SyncGameTarget], sync_root: Path, ops: FolderSyncOps) -> None:
        super().__init__()
        self._req_id = req_id
        self._games = games
        self._sync_root = sync_root
        self._ops = ops

    def run(self) -> None:
        try:
            if self.isInterruptionRequested():
                return
            items = self._ops.plan_sync_all(self._games, self._sync_root)
            if self.isInterruptionRequested():
                return
            items = self._ops.mark_newer_elsewhere(items, self._sync_root, self._ops.saves_dir() / "lan_sync_replica")
            if self.isInterruptionRequested():
                return
            copies = self._ops.list_unlinked_sync_copies(self._sync_root, items)
            lines = {
                (item.slug, str(item.prefix_dir)): local_saves_line(item)
                for item in items
                if item.action == "CONFLICT"
            }
            if not self.isInterruptionRequested():
                self.ready.emit(self._req_id, items, copies, lines)
        except Exception as exc:
            self.failed.emit(self._req_id, _format_worker_error(exc))


class _FolderSaveSyncWorker(QThread):
    status = Signal(str)
    confirmation = Signal(str, bool, object)
    finished_ok = Signal(int, int, list)
    failed = Signal(str)

    def __init__(
        self,
        items_ops: list[tuple[SyncPlanItem, str]],
        sync_root: Path,
        max_keep: int,
        *,
        local_device: str,
        running_on_peer: Mapping[str, str],
        action_labels: Mapping[str, str],
        ops: FolderSyncOps,
    ) -> None:
        super().__init__()
        self._items_ops = items_ops
        self._sync_root = sync_root
        self._max_keep = max_keep
        self._local_device = local_device
        self._running_on_peer = running_on_peer
        self._action_labels = action_labels
        self._ops = ops
        self.closed_steam = False

    def _confirm(self, message: str, *, close_steam: bool = False) -> bool:
        answer: list[bool] = [False]
        self.confirmation.emit(message, close_steam, answer)
        return answer[0] and not self.isInterruptionRequested()

    def run(self) -> None:
        try:
            pushed = 0
            pulled = 0
            errors: list[str] = []
            for item, action in self._items_ops:
                if self.isInterruptionRequested():
                    break
                sending = action in ("PUSH", "PUSH_RESOLVE")
                proceed, confirmed_open = confirm_sync_game(
                    item,
                    sending=sending,
                    local_device=self._local_device,
                    peer_running=self._running_on_peer,
                    confirm=self._confirm,
                    running_prefixes_fn=self._ops.running_game_prefixes,
                )
                if not proceed:
                    continue
                self.status.emit(
                    tr(
                        "save_sync.syncing_game",
                        name=item.game_name,
                        action=self._action_labels["PUSH" if sending else "PULL"],
                    )
                )
                try:
                    expected_heads = frozenset(h.rev_id for h in item.heads)
                    pull_rev = action.split(":", 1)[1] if action.startswith("PULL:") else ""
                    if sending:
                        if (
                            self._ops.push_game_saves(
                                item.game_name,
                                item.prefix_dir,
                                self._sync_root,
                                game_dir=item.game_dir,
                                steam_appid=item.steam_appid,
                                extra_dirs=item.extra_dirs,
                                resolve_heads=action == "PUSH_RESOLVE",
                                expected_heads=expected_heads,
                            )
                            is not None
                        ):
                            pushed += 1
                    elif action == "PULL" or pull_rev:
                        if item.source == "nexus" and is_nexus_running():
                            raise RuntimeError(tr("saves.nexus_running"))
                        has_cloud = self._ops.pull_targets_cloud(item, pull_rev)
                        if has_cloud and self._ops.steam_running_for_restore():
                            if not self._confirm("", close_steam=True):
                                continue
                            if close_steam_for_edit(
                                self._ops.steam_running_for_restore,
                                self._ops.shutdown_steam,
                                self.status.emit,
                            ):
                                self.closed_steam = True
                            if not confirmed_open:
                                proceed, _ = confirm_sync_game(
                                    item,
                                    sending=False,
                                    local_device=self._local_device,
                                    peer_running={},
                                    confirm=self._confirm,
                                    running_prefixes_fn=self._ops.running_game_prefixes,
                                )
                                if not proceed:
                                    continue
                        if has_cloud and self._ops.steam_running_for_restore():
                            raise RuntimeError(tr("saves.steam_running"))
                        restored, _ = self._ops.pull_game_saves(
                            item.game_name,
                            item.prefix_dir,
                            self._sync_root,
                            game_dir=item.game_dir,
                            steam_appid=item.steam_appid,
                            max_keep=self._max_keep,
                            extra_dirs=item.extra_dirs,
                            rev_id=pull_rev,
                            steam_running=self._ops.steam_running_for_restore,
                            expected_heads=expected_heads,
                        )
                        if restored > 0:
                            pulled += 1
                        if pull_rev and len(item.heads) > 1:
                            self._ops.push_game_saves(
                                item.game_name,
                                item.prefix_dir,
                                self._sync_root,
                                game_dir=item.game_dir,
                                steam_appid=item.steam_appid,
                                extra_dirs=item.extra_dirs,
                                resolve_heads=True,
                                expected_heads=expected_heads,
                            )
                except SyncRemoteChangedError:
                    errors.append(tr("save_sync.remote_changed", name=item.game_name))
                except Exception as exc:
                    errors.append(f"{item.game_name}: {_format_worker_error(exc)}")
            self.finished_ok.emit(pushed, pulled, errors)
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))


class _PreviewSyncWorker(QThread):
    ready = Signal(list)
    failed = Signal(str)

    def __init__(self, targets: list[SyncPlanItem], sync_root: Path, ops: FolderSyncOps) -> None:
        super().__init__()
        self._targets = targets
        self._sync_root = sync_root
        self._ops = ops

    def run(self) -> None:
        try:
            previews: list[SyncDryRunPreview] = []
            for item in self._targets:
                if self.isInterruptionRequested():
                    return
                action_arg = item.action if item.action in ("PUSH", "PULL") else None
                previews.append(
                    self._ops.preview_sync_operation(
                        item.game_name,
                        item.prefix_dir,
                        self._sync_root,
                        action=action_arg,
                        game_dir=item.game_dir,
                        steam_appid=item.steam_appid,
                        extra_dirs=item.extra_dirs,
                    )
                )
            if self.isInterruptionRequested():
                return
            self.ready.emit(previews)
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))


class FolderSaveSyncDialog(QDialog):
    """Folder-based Save Sync dialog with typed state and non-blocking workers."""

    def __init__(
        self,
        win: MainWindow,
        ops: FolderSyncOps,
        *,
        folder_override: Path | None = None,
        peer_running: Mapping[str, str] | None = None,
        review_old_versions: bool = False,
    ) -> None:
        super().__init__(_dialog_parent(win))
        self._win = win
        self._ops = ops
        self._folder_override = folder_override
        self._running_on_peer = dict(peer_running or {})
        self._local_device = repo.device_label()
        self._state = _FolderSyncState()

        no_saves_label = tr("save_sync.action_skip")
        self._action_labels = {
            "PUSH": tr("save_sync.action_push"),
            "PULL": tr("save_sync.action_pull"),
            "CONFLICT": tr("save_sync.action_conflict"),
            "IN_SYNC": tr("save_sync.action_in_sync"),
            "SKIP": no_saves_label,
            "NO_SAVES": no_saves_label,
            "EXCLUDED": tr("save_sync.action_excluded"),
            "UNAVAILABLE": tr("save_sync.action_unavailable"),
        }
        self._action_order = {"CONFLICT": 0, "PULL": 1, "PUSH": 2}

        self.setWindowTitle(tr("save_sync.title"))
        clamp_dialog_size(self, 780, 540, self.parentWidget())
        self._build_ui()
        self._connect_signals()
        self._refresh_plan()
        if review_old_versions:
            QTimer.singleShot(0, self, self._cleanup_old_versions)

    def reject(self) -> None:
        if self._state.syncing:
            return
        super().reject()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._state.syncing:
            event.ignore()
            return
        super().closeEvent(event)

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)

        folder_row = QHBoxLayout()
        folder_row.addWidget(QLabel(tr("save_sync.folder_label")))
        if self._folder_override is not None:
            saved_dir = str(self._folder_override)
        else:
            default_sync = str(self._ops.sync_dir())
            saved_dir = str(self._win.settings.value("save_sync/folder", default_sync) or default_sync)
        self.sync_dir_edit = QLineEdit(saved_dir)
        self.btn_browse = QPushButton(tr("install.browse"))
        folder_row.addWidget(self.sync_dir_edit, 1)
        folder_row.addWidget(self.btn_browse)
        lay.addLayout(folder_row)

        plan_top = QHBoxLayout()
        plan_top.addWidget(QLabel(tr("save_sync.plan_label")))
        plan_top.addStretch()
        self.btn_refresh = QPushButton(tr("save_sync.btn_refresh"))
        self.btn_cleanup = QPushButton(tr("save_sync.btn_cleanup"))
        self.btn_cleanup.setToolTip(tr("save_sync.cleanup_tip"))
        plan_top.addWidget(self.btn_cleanup)
        plan_top.addWidget(self.btn_refresh)
        lay.addLayout(plan_top)

        self.plan_list = QTableWidget(0, 4)
        self.plan_list.setHorizontalHeaderLabels(
            [
                tr("add.detected_name_column"),
                tr("save_sync.table_origin"),
                tr("save_sync.table_action"),
                tr("save_sync.table_reason"),
            ]
        )
        self.plan_list.verticalHeader().setVisible(False)
        self.plan_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.plan_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.plan_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.plan_list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.plan_list.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.plan_list.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.plan_list.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        self.plan_list.horizontalHeader().setStretchLastSection(True)
        self.plan_list.horizontalHeader().setSectionsClickable(True)
        self.plan_list.setSortingEnabled(True)
        lay.addWidget(self.plan_list, 1)

        self.lbl_status = QLabel(tr("status.ready"))
        self.lbl_status.setObjectName("MutedText")
        self.lbl_status.setWordWrap(True)
        lay.addWidget(self.lbl_status)

        self.btn_preview = QPushButton(tr("save_sync.btn_preview"))
        self.btn_preview.setEnabled(False)
        self.btn_sync = QPushButton(tr("save_sync.btn_sync_now"))
        self.btn_sync.setObjectName("primaryBtn")
        self.btn_close = QPushButton(tr("proton_mgr.btn_close"))
        lay.addLayout(dialog_footer(self.btn_sync, self.btn_close, left=(self.btn_preview,)))

    def _connect_signals(self) -> None:
        self.finished.connect(self._on_finished)
        self.btn_close.clicked.connect(self.reject)
        self.btn_browse.clicked.connect(self._on_browse)
        self.btn_refresh.clicked.connect(self._refresh_plan)
        self.btn_cleanup.clicked.connect(self._cleanup_old_versions)
        self.btn_preview.clicked.connect(self._on_preview)
        self.btn_sync.clicked.connect(self._on_sync_now)
        self.sync_dir_edit.editingFinished.connect(self._refresh_plan)

    def _on_finished(self, _r: int) -> None:
        self._state.open = False

    def _collect_games_for_sync(self) -> list[SyncGameTarget]:
        return [
            SyncGameTarget(
                game_name=t.name,
                prefix_dir=t.prefix_dir,
                game_dir=t.game_dir,
                steam_appid=t.steam_appid,
                extra_dirs=t.extra_dirs,
                source=t.source,
            )
            for t in self._ops.collect_targets(self._win)
        ]

    def _current_sync_root(self) -> Path:
        raw = self.sync_dir_edit.text().strip() or str(self._ops.sync_dir())
        if self._folder_override is None:
            self._win.settings.setValue("save_sync/folder", raw)
        return Path(raw).expanduser()

    @staticmethod
    def _plan_item_origin(item: SyncPlanItem | StoredSyncCopy) -> str:
        devices = list(
            dict.fromkeys((h.device_label or "").strip() for h in item.heads if (h.device_label or "").strip())
        )
        return " / ".join(devices) if devices else "—"

    def _apply_plan_items(self, items: list[SyncPlanItem], copies: list[StoredSyncCopy]) -> None:
        self.plan_list.setSortingEnabled(False)
        self.plan_list.clearSpans()
        self.plan_list.setRowCount(0)
        self._state.current_plan.clear()
        self._state.current_plan.extend(items)
        counts = Counter(item.action for item in items)
        summary = (
            tr(
                "save_sync.plan_summary",
                pull=counts["PULL"],
                push=counts["PUSH"],
                conflict=counts["CONFLICT"],
                ok=counts["IN_SYNC"],
            )
            + "\n"
            + tr("save_sync.plan_safety")
        )
        if copies:
            summary += "\n" + tr("save_sync.backups_without_install", count=len(copies))
        self._state.plan_summary = summary
        self.lbl_status.setText(summary)
        if not items and not copies:
            self.plan_list.setRowCount(1)
            self.plan_list.setSpan(0, 0, 1, 4)
            empty = QTableWidgetItem(tr("save_sync.no_games"))
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.plan_list.setItem(0, 0, empty)
            self.btn_sync.setEnabled(False)
            self.btn_preview.setEnabled(False)
            return
        rows: list[SyncPlanItem | StoredSyncCopy] = [*items, *copies]
        for row, item in enumerate(rows):
            self.plan_list.insertRow(row)
            it = QTableWidgetItem(item.game_name)
            it.setData(Qt.ItemDataRole.UserRole, item)
            self.plan_list.setItem(row, 0, it)
            origin_text = self._plan_item_origin(item)
            origin_cell = QTableWidgetItem(origin_text)
            origin_cell.setToolTip(f"<qt>{escape(origin_text)}</qt>")
            self.plan_list.setItem(row, 1, origin_cell)
            if isinstance(item, StoredSyncCopy):
                order = len(self._action_order) + 1
                action = tr("save_sync.action_backup_only")
                localized_reason = tr("save_sync.reason_backup_only")
            else:
                order = self._action_order.get(item.action, len(self._action_order))
                action = self._action_labels.get(item.action, "")
                localized_reason = localize_sync_reason(item)
                if item.newer_elsewhere is not None:
                    localized_reason += " " + newer_elsewhere_note(item)
            self.plan_list.setItem(row, 2, _SortableTableItem(action, sort_key=order))
            reason = QTableWidgetItem(localized_reason)
            reason.setToolTip(localized_reason)
            self.plan_list.setItem(row, 3, reason)
        self.plan_list.horizontalHeader().setSortIndicator(2, Qt.SortOrder.AscendingOrder)
        self.plan_list.setSortingEnabled(True)
        self.btn_sync.setEnabled(any(counts[action] for action in self._action_order))
        self.btn_preview.setEnabled(bool(items))

    def _refresh_plan(self) -> None:
        if not self._state.open or self._win._closing_pending or self._state.syncing:
            return
        self._state.plan_req_id += 1
        req_id = self._state.plan_req_id
        sync_root = self._current_sync_root()
        games = self._collect_games_for_sync()
        self._state.planned_root = None
        self.btn_sync.setEnabled(False)
        self.btn_preview.setEnabled(False)
        self.btn_refresh.setEnabled(False)
        self.lbl_status.setText(tr("save_sync.loading_plan"))

        worker = _PlanSyncWorker(req_id, games, sync_root, self._ops)
        self._win._track_worker(worker)

        def _on_plan_ready(
            r_id: int,
            items: list[SyncPlanItem],
            copies: list[StoredSyncCopy],
            lines: dict[tuple[str, str], str],
        ) -> None:
            if (
                not self._state.open
                or self._win._closing_pending
                or self._state.syncing
                or r_id != self._state.plan_req_id
            ):
                return
            self._state.local_lines.clear()
            self._state.local_lines.update(lines)
            self.btn_refresh.setEnabled(True)
            self._state.planned_root = sync_root
            self._apply_plan_items(items, copies)

        def _on_plan_err(r_id: int, err: str) -> None:
            if (
                not self._state.open
                or self._win._closing_pending
                or self._state.syncing
                or r_id != self._state.plan_req_id
            ):
                return
            self.btn_refresh.setEnabled(True)
            self.lbl_status.setText(tr("save_sync.error", err=err))

        worker.ready.connect(_on_plan_ready)
        worker.failed.connect(_on_plan_err)
        worker.start()

    def _on_browse(self) -> None:
        def _picked(picked: str) -> None:
            if picked and self._state.open and not self._win._closing_pending and not self._state.syncing:
                self.sync_dir_edit.setText(picked)
                self._refresh_plan()

        _pick_dir_async(self, tr("save_sync.pick_folder"), self._current_sync_root(), _picked)

    def _on_sync_now(self) -> None:
        if self._state.syncing or self._win._steam_busy or self._win._closing_pending:
            return
        sync_root = self._current_sync_root()
        if sync_root != self._state.planned_root:
            self._refresh_plan()
            return
        req_id = self._state.plan_req_id
        ops_list: list[tuple[SyncPlanItem, str]] = []
        for item in list(self._state.current_plan):
            if not self._state.open or self._win._closing_pending:
                return
            if item.action in ("PUSH", "PULL"):
                ops_list.append((item, item.action))
            elif item.action == "CONFLICT":
                choice = self._ops.ask_conflict_choice(
                    self, item, self._state.local_lines.get((item.slug, str(item.prefix_dir)), "")
                )
                if choice:
                    ops_list.append((item, choice))

        if not self._state.open or self._win._closing_pending or req_id != self._state.plan_req_id:
            return
        if not ops_list:
            PlainMessageBox.information(self, __app_name__, tr("save_sync.nothing_to_sync"))
            return

        keep = self._ops.snapshot_keep(self._win.settings)
        self._state.syncing = True
        self._win._begin_busy()
        for w in (
            self.btn_sync, self.btn_preview, self.btn_refresh, self.btn_browse, self.btn_close, self.sync_dir_edit
        ):
            w.setEnabled(False)
        self.lbl_status.setText(tr("save_sync.syncing"))

        worker = _FolderSaveSyncWorker(
            ops_list,
            sync_root,
            keep,
            local_device=self._local_device,
            running_on_peer=self._running_on_peer,
            action_labels=self._action_labels,
            ops=self._ops,
        )
        self._win._track_worker(worker)

        def _finish_sync_state() -> None:
            self._state.syncing = False
            self._win._end_busy()
            if not self._win._closing_pending:
                self._ops.refresh_saves_page(self._win, after_play=False)

        def _ok(pushed: int, pulled: int, errors: list[str]) -> None:
            _finish_sync_state()
            if not self._state.open or self._win._closing_pending:
                return
            for w in (self.btn_refresh, self.btn_browse, self.btn_close, self.sync_dir_edit):
                w.setEnabled(True)
            msg = tr("save_sync.done", pushed=pushed, pulled=pulled)
            if errors:
                msg += tr("save_sync.partial_errors", errs="\n".join(errors))
            self.lbl_status.setText(msg.splitlines()[0])
            self._refresh_plan()
            if errors:
                PlainMessageBox.warning(self, __app_name__, msg)
            else:
                PlainMessageBox.information(self, __app_name__, msg)

        def _err(err: str) -> None:
            _finish_sync_state()
            if not self._state.open or self._win._closing_pending:
                return
            for w in (self.btn_sync, self.btn_refresh, self.btn_browse, self.btn_close, self.sync_dir_edit):
                w.setEnabled(True)
            self.btn_preview.setEnabled(bool(self._state.current_plan))
            self.lbl_status.setText(tr("save_sync.error", err=err))
            PlainMessageBox.critical(self, __app_name__, tr("save_sync.error", err=err))

        def _on_sync_status(m: str) -> None:
            if self._state.open:
                self.lbl_status.setText(m)

        def _confirm_operation(message: str, close_steam: bool, answer: list[bool]) -> None:
            if self._state.open and not self._win._closing_pending:
                answer[0] = self._ops.confirm_steam_restore(self) if close_steam else ask_yes_no(self, message)

        worker.status.connect(_on_sync_status)
        worker.confirmation.connect(_confirm_operation, Qt.ConnectionType.BlockingQueuedConnection)
        worker.finished_ok.connect(_ok)
        worker.failed.connect(_err)
        worker.start()

    def _on_preview(self) -> None:
        if self._state.syncing:
            return
        sync_root = self._current_sync_root()
        if sync_root != self._state.planned_root:
            self._refresh_plan()
            return
        req_id = self._state.plan_req_id
        cur_item = self.plan_list.item(self.plan_list.currentRow(), 0)
        selected_plan = cur_item.data(Qt.ItemDataRole.UserRole) if cur_item is not None else None
        if isinstance(selected_plan, StoredSyncCopy):
            PlainMessageBox.information(self, __app_name__, tr("save_sync.reason_backup_only"))
            return
        if isinstance(selected_plan, SyncPlanItem):
            targets = [selected_plan]
        else:
            targets = [it for it in self._state.current_plan if it.action in self._action_order]
            if not targets:
                targets = list(self._state.current_plan)
        if not targets:
            PlainMessageBox.information(self, __app_name__, tr("save_sync.nothing_to_sync"))
            return

        self.btn_preview.setEnabled(False)
        self.lbl_status.setText(tr("save_sync.preview_loading"))

        p_worker = _PreviewSyncWorker(targets, sync_root, self._ops)
        self._win._track_worker(p_worker)

        def _on_prev_ok(previews: list[SyncDryRunPreview]) -> None:
            if (
                not self._state.open
                or self._win._closing_pending
                or self._state.syncing
                or req_id != self._state.plan_req_id
            ):
                return
            self.btn_preview.setEnabled(True)
            self.lbl_status.setText(self._state.plan_summary)
            show_sync_preview(self, list(zip(targets, previews, strict=True)), self._action_labels)

        def _on_prev_err(err: str) -> None:
            if (
                not self._state.open
                or self._win._closing_pending
                or self._state.syncing
                or req_id != self._state.plan_req_id
            ):
                return
            self.btn_preview.setEnabled(True)
            self.lbl_status.setText(tr("save_sync.error", err=err))
            PlainMessageBox.critical(self, __app_name__, tr("save_sync.error", err=err))

        p_worker.ready.connect(_on_prev_ok)
        p_worker.failed.connect(_on_prev_err)
        p_worker.start()

    def _cleanup_old_versions(self) -> None:
        """Show what a cleanup of old shared versions frees, and do it only when confirmed."""
        if self._state.syncing or self._win._closing_pending:
            return
        root = self._current_sync_root()

        def _plan() -> object:
            try:
                games = sorted(
                    p for p in root.iterdir()
                    if not p.is_symlink() and p.is_dir() and not p.name.startswith(".")
                )
            except OSError:
                games = []
            plans = [repo.plan_cleanup(g) for g in games]
            return sum(pl.used_bytes for pl in plans), [pl for pl in plans if pl.remove]

        def _planned(result: object) -> None:
            if not self._state.open or not isinstance(result, tuple):
                return
            used, plans = result
            freed = sum(pl.freed_bytes for pl in plans)
            count = sum(len(pl.remove) for pl in plans)
            if not count:
                PlainMessageBox.information(
                    self, __app_name__, tr("save_sync.cleanup_nothing", used=format_size_bytes(used))
                )
                return
            ans = PlainMessageBox.question(
                self,
                __app_name__,
                tr(
                    "save_sync.cleanup_confirm",
                    used=format_size_bytes(used),
                    count=count,
                    games=len(plans),
                    freed=format_size_bytes(freed),
                    keep=repo.KEEP_ANCESTORS,
                ),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
            from ..ui_maintenance import _show_old_save_notices, save_review_roots
            from ..ui_workers_maint import find_old_save_notices

            roots = save_review_roots(self._win) if self._win._maint_scanned else ()

            def _apply() -> object:
                released = sum(repo.apply_cleanup(pl) for pl in plans)
                notices = find_old_save_notices(roots, cancelled=lambda: False) if roots else None
                return released, notices

            def _finished(res: object) -> None:
                if self._win._closing_pending or not isinstance(res, tuple):
                    return
                released, notices = res
                if notices is not None:
                    _show_old_save_notices(self._win, notices)
                self._win.cleanup_space.refresh()
                if self._state.open:
                    self.lbl_status.setText(tr("save_sync.cleanup_done", freed=format_size_bytes(released)))

            def _cleanup_err(err: str) -> None:
                if self._state.open:
                    self.lbl_status.setText(tr("worker.failed", err=err))

            worker2 = SteamOpWorker(_apply)
            self._win._track_worker(worker2)
            worker2.finished_ok.connect(_finished)
            worker2.failed.connect(_cleanup_err)
            worker2.start()

        def _plan_err(err: str) -> None:
            if self._state.open:
                self.lbl_status.setText(tr("worker.failed", err=err))

        worker = SteamOpWorker(_plan)
        self._win._track_worker(worker)
        worker.finished_ok.connect(_planned)
        worker.failed.connect(_plan_err)
        worker.start()
