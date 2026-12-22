"""Maintenance page UI construction and cleanup/health handlers."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressDialog,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import __app_name__
from .app_paths import saves_dir
from .cleanup import GROUP_ORDER, CleanupCandidate
from .i18n import tr
from .operations import read_receipts
from .save_sync import sync_dir
from .ui_cards import (
    FlowLayout,
    PlainMessageBox,
    _BusyGuardedDialog,
    _cleanup_candidate_auto_check,
    _dialog_guard,
    _dialog_parent,
    _format_cleanup_candidate_label,
    _is_wine_game_running,
    _make_card,
    _SortableTableItem,
    ask_yes_no,
    dialog_footer,
    format_size_bytes,
    mask_home_path,
    section_page,
    show_text_dialog,
)
from .ui_kit import install_dynamic_columns
from .ui_kit import label as kit_label
from .ui_runtimes import build_components_card, show_runtime_health
from .ui_storage import StorageLabel
from .ui_workers_maint import (
    MaintBackupWorker,
    MaintDeleteWorker,
    MaintHealthWorker,
    MaintScanWorker,
    OldSaveNotice,
)

if TYPE_CHECKING:
    from .ui import MainWindow


_GROUP_RANK = {group: idx for idx, group in enumerate(GROUP_ORDER)}


class _MaintProgress(QObject):
    progress = Signal(int, int)


def build_maintenance_page(win: MainWindow) -> QWidget:
    """Build the Maintenance & Cleanup page widget and bind controls onto ``win``."""
    page, layout = section_page()

    win._maint_candidates = []
    win._maint_checked = {}
    win._maint_active_filter = "all"
    win._maint_scanned = False
    win._maint_scan_req_id = 0

    page.setObjectName("CleanupPage")
    layout.setSpacing(8)
    header = QHBoxLayout()
    header.setSpacing(18)
    header.addWidget(kit_label(tr("nav.cleanup"), "PageTitle"))
    win.cleanup_space = StorageLabel()
    header.addWidget(win.cleanup_space, 1)
    history = QPushButton(tr("maint.history"))
    history.setObjectName("maintenanceHistory")
    history.clicked.connect(lambda: _show_maintenance_history(win))
    header.addWidget(history)
    layout.addLayout(header)

    clean_card, clean_layout = _make_card()
    clean_layout.setContentsMargins(14, 10, 14, 10)
    clean_layout.setSpacing(6)
    headline_actions = QHBoxLayout()
    headline_actions.setSpacing(10)
    headline = QVBoxLayout()
    headline.setSpacing(2)
    win.maint_title = kit_label(tr("settings.free_space_title"), "SectionTitle")
    headline.addWidget(win.maint_title)
    win.lbl_maint_headline_size = kit_label(tr("settings.free_space_unscanned"), "Big")
    headline.addWidget(win.lbl_maint_headline_size)
    headline_actions.addLayout(headline, 1)
    win.btn_maint_clean_safe = QPushButton()
    win.btn_maint_clean_safe.setObjectName("PlayBtn")
    win.btn_maint_clean_safe.clicked.connect(lambda: maint_clean_safe(win))
    win.btn_maint_scan = QPushButton(tr("settings.btn_check_now"))
    win.btn_maint_scan.setObjectName("primaryBtn")
    win.btn_maint_scan.clicked.connect(lambda: scan_maintenance_cleanup(win))
    headline_actions.addWidget(win.btn_maint_clean_safe)
    headline_actions.addWidget(win.btn_maint_scan)
    clean_layout.addLayout(headline_actions)

    win.maint_hint = kit_label(tr("maint.cleanup_hint"), "Sub", wrap=True)
    clean_layout.addWidget(win.maint_hint)
    pills_flow = FlowLayout(spacing=6)
    win._maint_filter_group = QButtonGroup(win)
    win._maint_filter_group.setExclusive(True)
    group_labels = {
        "games": tr("cleanup.group_games"),
        "runtimes": tr("cleanup.group_runtimes"),
        "launchers": tr("cleanup.group_launchers"),
        "system": tr("cleanup.group_system"),
        "shaders": tr("cleanup.filter_shaders"),
    }
    filter_defs = [("all", tr("maint.filter_all"))] + [(g, group_labels[g]) for g in GROUP_ORDER if g != "saves"]
    for key, label in filter_defs:
        pill = QPushButton(label)
        pill.setObjectName("FilterPill")
        pill.setCheckable(True)
        pill.setProperty("cleanupGroup", key)
        pill.setProperty("baseLabel", label)
        if key == "shaders":
            pill.setToolTip(tr("cleanup.group_shaders"))
            pill.setAccessibleName(tr("cleanup.group_shaders"))
        if key == "all":
            pill.setChecked(True)
        pill.clicked.connect(lambda _=False, k=key: on_maint_filter_changed(win, k))
        win._maint_filter_group.addButton(pill)
        pills_flow.addWidget(pill)
    win._maint_filter_bar = QWidget()
    filter_row = QHBoxLayout(win._maint_filter_bar)
    filter_row.setContentsMargins(0, 0, 0, 0)
    filter_row.setSpacing(8)
    filters = QWidget()
    filters.setLayout(pills_flow)
    filter_row.addWidget(filters, 1)
    win.btn_maint_toggle_filter = QPushButton(tr("maint.btn_select_all_filter"))
    win.btn_maint_toggle_filter.clicked.connect(lambda: toggle_maint_filter_selection(win))
    filter_row.addWidget(win.btn_maint_toggle_filter, 0, Qt.AlignmentFlag.AlignTop)
    clean_layout.addWidget(win._maint_filter_bar)

    win.maint_list = QTableWidget(0, 3)
    win.maint_list.setHorizontalHeaderLabels(
        [tr("maint.column_item"), tr("maint.column_folder"), tr("maint.column_size")]
    )
    win.maint_list.verticalHeader().setVisible(False)
    win.maint_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    win.maint_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    install_dynamic_columns(win.maint_list, (0.48, 0.38, 0.14), min_widths=(160, 120, 76))
    win.maint_list.setSortingEnabled(True)
    win.maint_list.sortItems(2, Qt.SortOrder.DescendingOrder)
    win.maint_list.setAlternatingRowColors(True)
    win.maint_list.itemChanged.connect(lambda item: on_maint_item_changed(win, item))
    win.maint_list.itemSelectionChanged.connect(lambda: _update_maint_row_actions(win))
    clean_layout.addWidget(win.maint_list)

    # Actions for the selected row, visible instead of hidden in a right-click menu.
    row_actions = QHBoxLayout()
    win.btn_maint_open_folder = QPushButton(tr("maint.ctx_open_folder"))
    win.btn_maint_open_folder.clicked.connect(lambda: maint_open_selected_folder(win))
    win.btn_maint_backup_saves = QPushButton(tr("maint.ctx_backup_saves"))
    win.btn_maint_backup_saves.clicked.connect(lambda: maint_backup_selected_saves(win))
    row_actions.addWidget(win.btn_maint_open_folder)
    row_actions.addWidget(win.btn_maint_backup_saves)
    row_actions.addStretch()

    footer = QVBoxLayout()
    footer.setSpacing(4)
    win.lbl_maint_summary = QLabel()
    win.lbl_maint_summary.setWordWrap(True)
    footer.addWidget(win.lbl_maint_summary)
    win.btn_maint_delete_selected = QPushButton()
    win.btn_maint_delete_selected.setObjectName("dangerBtn")
    win.btn_maint_delete_selected.clicked.connect(lambda: maint_delete_selected(win))
    row_actions.addWidget(win.btn_maint_delete_selected)
    footer.addLayout(row_actions)
    clean_layout.addLayout(footer)

    win.maint_result_bar = QWidget()
    result_row = QHBoxLayout(win.maint_result_bar)
    result_row.setContentsMargins(0, 4, 0, 0)
    result_row.setSpacing(8)
    win.lbl_maint_result = QLabel()
    win.lbl_maint_result.setWordWrap(True)
    btn_result_history = QPushButton(tr("maint.history"))
    btn_result_history.clicked.connect(lambda: _show_maintenance_history(win))
    result_row.addWidget(win.lbl_maint_result, 1)
    result_row.addWidget(btn_result_history)
    win.maint_result_bar.setVisible(False)
    clean_layout.addWidget(win.maint_result_bar)
    layout.addWidget(clean_card)
    win.maint_saves = SaveReview(win)
    layout.addWidget(win.maint_saves)
    layout.addWidget(_build_uninstall_games_card(win))
    win.btn_maint_components = QPushButton(tr("maint.choose_components"))
    win.btn_maint_components.setToolTip(tr("maint.components_hint"))
    win.btn_maint_components.clicked.connect(lambda: open_uninstall_runtimes_dialog(win))
    win.lbl_maint_disk = kit_label("", "MutedText", wrap=True)
    win.lbl_maint_disk.hide()
    layout.addWidget(
        build_components_card(win, header_button=win.btn_maint_components, footer_widget=win.lbl_maint_disk)
    )
    layout.addWidget(_build_remove_app_card(win))
    layout.addStretch()
    _populate_maint_list(win)
    refresh_maint_games_list(win)
    return page


class SaveReview(QFrame):
    """Sync revisions have their own retention rules. Only standalone copies are checkable."""

    def __init__(self, win: MainWindow) -> None:
        super().__init__()
        self.setObjectName("Card")
        self.win = win
        self.notices: list[OldSaveNotice] = []
        self.copies: list[CleanupCandidate] = []
        body = QVBoxLayout(self)
        body.setContentsMargins(14, 10, 14, 10)
        body.setSpacing(6)
        header = QHBoxLayout()
        header.addWidget(kit_label(tr("nav.saves"), "SectionTitle"))
        self.summary = kit_label(tr("maint.save_prompt"), "MutedText", wrap=True)
        self.summary.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        header.addWidget(self.summary, 1)
        body.addLayout(header)
        self.sources = QVBoxLayout()
        body.addLayout(self.sources)
        self.archives = QWidget()
        self._archive_layout = QVBoxLayout(self.archives)
        self._archive_layout.setContentsMargins(0, 0, 0, 0)
        self._archive_layout.setSpacing(6)
        self._archive_layout.addWidget(kit_label(tr("maint.save_hint"), "Sub", wrap=True))
        self.items = QListWidget()
        self.items.setSelectionMode(QListWidget.SelectionMode.SingleSelection)
        self.items.setAlternatingRowColors(True)
        self.items.setUniformItemSizes(True)
        self.items.itemChanged.connect(self._selection_changed)
        self._archive_layout.addWidget(self.items)
        actions = QHBoxLayout()
        self.open_folder = QPushButton(tr("maint.ctx_open_folder"))
        self.open_folder.clicked.connect(self._open_folder)
        self.items.currentRowChanged.connect(lambda row: self.open_folder.setEnabled(row >= 0))
        actions.addWidget(self.open_folder)
        actions.addStretch()
        self.remove = QPushButton()
        self.remove.setObjectName("dangerBtn")
        self.remove.clicked.connect(self._review_copies)
        actions.addWidget(self.remove)
        self._archive_layout.addLayout(actions)
        body.addWidget(self.archives)
        self.archives.hide()

    def _update_summary(self) -> None:
        count = len(self.copies) + sum(n.count for n in self.notices)
        total = sum(c.size_bytes for c in self.copies) + sum(n.size_bytes for n in self.notices)
        if count:
            size = format_size_bytes(total, small_units=True)
            if self.copies:
                text = tr("maint.save_total", count=count, size=size) if count > 1 else tr("maint.save_one", size=size)
            else:
                text = tr("maint.version_total", versions=self._versions(count), size=size)
        else:
            text = tr("maint.no_save_copies") if self.win._maint_scanned else tr("maint.save_prompt")
        self.summary.setText(text)

    @staticmethod
    def _versions(count: int) -> str:
        return tr("maint.old_save_one") if count == 1 else tr("maint.old_saves_notice", count=count)

    def set_notices(self, notices: list[OldSaveNotice]) -> None:
        self.notices = notices
        while self.sources.count():
            item = self.sources.takeAt(0)
            row = item.widget() if item else None
            if row is not None:
                row.hide()
                row.deleteLater()
        folders = {"maint.old_saves_lan": tr("maint.old_saves_lan"),
                   "maint.old_saves_folder": tr("maint.old_saves_folder")}
        for notice in notices:
            row = QWidget()
            line = QHBoxLayout(row)
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(10)
            name = folders.get(notice.kind, notice.kind)
            source = QLabel(name)
            source.setToolTip(str(notice.root))
            line.addWidget(source, 3)
            line.addWidget(kit_label(self._versions(notice.count), "MutedText"), 2)
            size_lbl = QLabel(format_size_bytes(notice.size_bytes, small_units=True))
            size_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            line.addWidget(size_lbl, 1)
            button = QPushButton(tr("maint.old_saves_review"))
            button.setAccessibleName(f"{button.text()} · {name}")
            button.clicked.connect(lambda _checked=False, root=notice.root: _review_old_saves(self.win, root))
            line.addWidget(button)
            self.sources.addWidget(row)
        self._archive_layout.setContentsMargins(0, 6 if self.notices else 0, 0, 0)
        self._update_summary()

    def set_copies(self, candidates: list[CleanupCandidate]) -> None:
        self.copies = [c for c in candidates if c.group == "saves" and not c.review_only]
        self.items.blockSignals(True)
        self.items.clear()
        for copy in self.copies:
            title = _format_cleanup_candidate_label(copy)
            item = QListWidgetItem(f"{format_size_bytes(copy.size_bytes, small_units=True)}   ·   {title}")
            item.setToolTip(str(copy.path))
            item.setData(Qt.ItemDataRole.UserRole, copy)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.items.addItem(item)
        self.items.blockSignals(False)
        self.open_folder.setEnabled(False)
        self.archives.setVisible(bool(self.copies))
        self._archive_layout.setContentsMargins(0, 6 if self.notices else 0, 0, 0)
        if self.copies:
            row_h = max(34, self.items.sizeHintForRow(0))
            self.items.setFixedHeight(row_h * min(5, len(self.copies)) + 2 * self.items.frameWidth() + 6)
        self._selection_changed()
        self._update_summary()

    def _open_folder(self) -> None:
        item = self.items.currentItem()
        if item is not None:
            copy = item.data(Qt.ItemDataRole.UserRole)
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(copy.path.parent)))

    def _checked(self) -> list[CleanupCandidate]:
        return [item.data(Qt.ItemDataRole.UserRole) for i in range(self.items.count())
                if (item := self.items.item(i)).checkState() == Qt.CheckState.Checked]

    def _selection_changed(self) -> None:
        checked = self._checked()
        self.remove.setEnabled(bool(checked))
        if checked:
            size = format_size_bytes(sum(c.size_bytes for c in checked), small_units=True)
            self.remove.setText(tr("maint.review_copies_size", count=len(checked), size=size))
        else:
            self.remove.setText(tr("maint.review_copies", count=0))

    def _review_copies(self) -> None:
        if not self.win._busy_count:
            _confirm_maint_delete(self.win, self._checked())


def _build_uninstall_games_card(win: MainWindow) -> QWidget:
    """Expanded list of managed games ready to uninstall directly from Cleanup."""
    card, body = _make_card()
    body.setContentsMargins(14, 10, 14, 10)
    body.setSpacing(6)
    header = QHBoxLayout()
    header.addWidget(kit_label(tr("maint.uninstall_games_title"), "SectionTitle"))
    header.addStretch()
    win.btn_maint_games = QPushButton(tr("maint.uninstall_game_btn"))
    win.btn_maint_games.setObjectName("dangerBtn")
    win.btn_maint_games.setToolTip(tr("maint.games_hint"))
    win.btn_maint_games.clicked.connect(lambda: _uninstall_selected_maint_game(win))
    header.addWidget(win.btn_maint_games)
    body.addLayout(header)
    body.addWidget(kit_label(tr("maint.games_hint"), "Sub", wrap=True))

    table = QTableWidget(0, 3)
    table.setHorizontalHeaderLabels([tr("table.name"), tr("maint.column_folder"), tr("table.size")])
    table.verticalHeader().setVisible(False)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    install_dynamic_columns(table, (0.42, 0.44, 0.14), min_widths=(130, 120, 72))
    table.setAlternatingRowColors(True)
    table.itemSelectionChanged.connect(lambda: _update_maint_games_btn(win))
    table.doubleClicked.connect(lambda *_a: _uninstall_selected_maint_game(win))
    win.maint_games_list = table
    body.addWidget(table)

    win.lbl_maint_no_games = kit_label(tr("maint.no_games"), "MutedText", wrap=True)
    body.addWidget(win.lbl_maint_no_games)
    return card


def _build_remove_app_card(win: MainWindow) -> QWidget:
    card, body = _make_card()
    body.setContentsMargins(14, 10, 14, 10)
    body.setSpacing(6)
    row = QHBoxLayout()
    col = QVBoxLayout()
    col.setSpacing(2)
    col.addWidget(kit_label(tr("maint.remove_app_title"), "SectionTitle"))
    col.addWidget(kit_label(tr("remove_all.open_tip"), "Sub", wrap=True))
    row.addLayout(col, 1)
    win.btn_remove_all = QPushButton(tr("remove_all.open_btn"))
    win.btn_remove_all.setObjectName("dangerBtn")
    win.btn_remove_all.setToolTip(tr("remove_all.open_tip"))
    win.btn_remove_all.clicked.connect(win._remove_everything)
    row.addWidget(win.btn_remove_all, 0, Qt.AlignmentFlag.AlignVCenter)
    body.addLayout(row)
    return card


def _managed_games_for_cleanup(win: MainWindow) -> list[tuple[str, object, str, Path, str]]:
    entries: list[tuple[str, object, str, Path, str]] = []
    for row in range(win.shortcuts_list.rowCount()):
        item = win.shortcuts_list.item(row, 0)
        data = item.data(Qt.ItemDataRole.UserRole) if item else None
        if not isinstance(data, tuple) or len(data) != 2:
            continue
        kind, obj = data
        if kind == "steam" and (not win.paths or win._vdf_corrupt):
            continue
        game = win._managed_library_game(obj)
        if game is None or kind not in ("steam", "standalone"):
            continue
        size_item = win.shortcuts_list.item(row, 5)
        size_txt = size_item.text() if size_item else ""
        entries.append((kind, obj, game.name, game.game_dir, size_txt))
    entries.sort(key=lambda e: e[2].casefold())
    return entries


def refresh_maint_games_list(win: MainWindow) -> None:
    """Populate the expanded Uninstall games table from the current managed library."""
    if not hasattr(win, "maint_games_list") or not hasattr(win, "shortcuts_list"):
        return
    table = win.maint_games_list
    entries = _managed_games_for_cleanup(win)
    table.blockSignals(True)
    table.setRowCount(0)
    for idx, (kind, obj, name, game_dir, size_txt) in enumerate(entries):
        table.insertRow(idx)
        name_item = QTableWidgetItem(name)
        name_item.setData(Qt.ItemDataRole.UserRole, (kind, obj, win._shortcuts_req_id))
        table.setItem(idx, 0, name_item)
        path_item = QTableWidgetItem(mask_home_path(str(game_dir)))
        path_item.setToolTip(str(game_dir))
        table.setItem(idx, 1, path_item)
        table.setItem(idx, 2, QTableWidgetItem(size_txt))
    table.blockSignals(False)
    has_games = bool(entries)
    table.setVisible(has_games)
    win.lbl_maint_no_games.setVisible(not has_games)
    if has_games:
        header = table.horizontalHeader().sizeHint().height()
        rows = sum(table.rowHeight(i) for i in range(min(len(entries), 5)))
        height = min(220, header + rows + 2 * table.frameWidth() + 4)
        table.setMinimumHeight(height)
        table.setMaximumHeight(height if len(entries) <= 5 else 240)
    _update_maint_games_btn(win)


def _update_maint_games_btn(win: MainWindow) -> None:
    if not hasattr(win, "btn_maint_games") or not hasattr(win, "maint_games_list"):
        return
    idle = not win._busy_count and not win._closing_pending
    has_sel = win.maint_games_list.currentRow() >= 0
    win.btn_maint_games.setEnabled(idle and has_sel)


def _uninstall_selected_maint_game(win: MainWindow) -> None:
    """Reuse the library's uninstall flow for the selected game in the expanded list."""
    if win._busy_count or win._closing_pending:
        return
    row = win.maint_games_list.currentRow() if hasattr(win, "maint_games_list") else -1
    if row < 0:
        _choose_game(win)
        return
    item = win.maint_games_list.item(row, 0)
    data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
    if not isinstance(data, tuple) or len(data) != 3:
        return
    kind, obj, generation = data
    if win._shortcuts_req_id != generation:
        refresh_maint_games_list(win)
        win.notify(tr("maint.library_changed"), "info")
        return
    win._review_game_removal(kind, obj)


def _choose_game(win: MainWindow) -> None:
    """Fallback picker when no row is selected in the expanded uninstall table."""
    if win._busy_count or win._closing_pending:
        return
    choices: dict[str, tuple[str, object]] = {}
    generation = win._shortcuts_req_id
    for idx, (kind, obj, name, game_dir, size_txt) in enumerate(_managed_games_for_cleanup(win)):
        label = f"{name}  ·  {size_txt}  ·  {game_dir}" if size_txt else f"{name}  ·  {game_dir}"
        if label in choices:
            label += f"  (#{idx + 1})"
        choices[label] = (kind, obj)
    if not choices:
        win.notify(tr("maint.no_games"), "info")
        return
    picked, ok = QInputDialog.getItem(
        _dialog_parent(win), tr("maint.uninstall"), tr("maint.choose_game"),
        sorted(choices, key=str.casefold), 0, False,
    )
    if ok and picked in choices and not win._busy_count and not win._closing_pending:
        if win._shortcuts_req_id != generation:
            win.notify(tr("maint.library_changed"), "info")
            return
        win._review_game_removal(*choices[picked])


def _show_maintenance_history(win: MainWindow) -> None:
    kinds = {
        "install": tr("maint.history_install"),
        "cleanup": tr("maint.history_cleanup"),
        "uninstall": tr("maint.history_uninstall"),
    }
    actions = {
        "moved": tr("maint.history_moved"),
        "registered": tr("maint.history_registered"),
        "removed": tr("maint.history_removed"),
        "removed_directly": tr("maint.history_removed_directly"),
        "source_not_removed": tr("maint.history_source_not_removed"),
    }
    sections = []
    try:
        receipts, corrupt = read_receipts()
        for receipt in receipts:
            kind = kinds[receipt["type"]]
            title = receipt["title"] if receipt["type"] != "cleanup" else kind
            label = title if receipt["type"] == "cleanup" else tr("maint.history_game", kind=kind, title=title)
            lines = [tr("maint.history_entry", label=label, date=receipt["date"],
                        size=format_size_bytes(receipt["total_bytes"], small_units=True))]
            lines.extend(tr(
                "maint.history_item", path=item["path"], action=actions[item["action"]],
                size=format_size_bytes(item["bytes"], small_units=True),
            ) for item in receipt["items"])
            sections.append("\n".join(lines))
        details = tr("maint.history_corrupt") if corrupt else "\n\n".join(sections) or tr("maint.history_empty")
    except (OSError, ValueError, TypeError, KeyError) as exc:
        details = tr("maint.history_error", err=str(exc))
    show_text_dialog(win, tr("maint.history"), tr("maint.history_summary"), details)


def refresh_maintenance_health(win: MainWindow) -> None:
    """Refresh the runtime health (Runtimes tab) and the disk usage line asynchronously."""
    win._maint_health_req_id += 1
    req_id = win._maint_health_req_id
    paths_snapshot = win.paths
    caches_bytes = sum(c.size_bytes for c in win._maint_candidates)

    def _on_health_ready(r_id: int, data: dict) -> None:
        if win._closing_pending or r_id != win._maint_health_req_id:
            return
        win.lbl_maint_umu.setText(tr("maint.health_umu", status=data["umu_status"]))
        win.lbl_maint_proton.setText(
            tr("maint.health_proton", status=data["proton_status"])
        )
        win.lbl_maint_steamrt4.setText(
            tr("maint.health_steamrt4", status=data["rt4_status"])
        )
        win.lbl_maint_mangohud.setText(tr("maint.health_mangohud", status=data.get("mangohud_status", "-")))
        show_runtime_health(win, data)
        win.lbl_maint_disk.setText(
            tr(
                "maint.health_disk",
                prefixes=format_size_bytes(data["prefixes_bytes"]),
                runtimes=format_size_bytes(data["runtimes_bytes"]),
            )
        )
        win.lbl_maint_disk.setVisible(True)

    ui_mod = sys.modules.get("home2play.ui")
    find_steam_fn = getattr(ui_mod, "find_steam_root", None) if ui_mod is not None else None
    worker = MaintHealthWorker(
        req_id,
        paths_snapshot,
        caches_bytes,
        find_steam_root_fn=find_steam_fn,
    )
    win._track_worker(worker)
    worker.ready.connect(_on_health_ready)
    worker.failed.connect(lambda _rid, err: win._on_background_failed(err))
    worker.start()


def on_maint_filter_changed(win: MainWindow, key: str) -> None:
    """Update active maintenance filter and repopulate the candidate list."""
    win._maint_active_filter = key
    if key == "shaders":
        title, hint = tr("cleanup.group_shaders"), tr("maint.shader_review_hint")
    else:
        title, hint = tr("settings.free_space_title"), tr("maint.cleanup_hint")
    win.maint_title.setText(title)
    win.maint_hint.setText(hint)
    _populate_maint_list(win)


def on_maint_item_changed(win: MainWindow, item: QTableWidgetItem) -> None:
    """Sync check-state changes for a cleanup candidate item."""
    cand = item.data(Qt.ItemDataRole.UserRole)
    if isinstance(cand, CleanupCandidate):
        win._maint_checked[cand.path] = item.checkState() == Qt.CheckState.Checked
        _update_maint_summary(win)


def _visible_maint_candidates(win: MainWindow) -> list[CleanupCandidate]:
    """Keep saves and installed game shaders out of the general file list."""
    key = win._maint_active_filter
    cands = [c for c in win._maint_candidates if c.group != "saves"
             and (c.group == key or (key == "all" and c.group != "shaders"))]
    return sorted(cands, key=lambda c: (-c.size_bytes, _GROUP_RANK.get(c.group, len(GROUP_ORDER)), str(c.path)))


def toggle_maint_filter_selection(win: MainWindow) -> None:
    """Toggle selection for all candidates visible in the active filter."""
    if win._maint_active_filter == "shaders":
        return
    visible = [cand for cand in _visible_maint_candidates(win) if not cand.review_only]
    if not visible:
        return
    all_checked = all(win._maint_checked.get(c.path, False) for c in visible)
    new_state = not all_checked
    for cand in visible:
        win._maint_checked[cand.path] = new_state
    _populate_maint_list(win)


def _populate_maint_list(win: MainWindow) -> None:
    visible = _visible_maint_candidates(win)
    win.maint_list.blockSignals(True)
    win.maint_list.setSortingEnabled(False)
    win.maint_list.clearSpans()
    win.maint_list.setRowCount(0)
    if not visible:
        if not win._maint_scanned:
            if win._maint_active_filter == "shaders":
                msg = tr("maint.shader_prompt")
            else:
                msg = tr("maint.empty_prompt")
        elif not win._maint_candidates:
            msg = tr("cleanup.none_found")
        else:
            msg = tr("maint.filter_empty")
        win.maint_list.setRowCount(1)
        win.maint_list.setSpan(0, 0, 1, 3)
        placeholder = QTableWidgetItem(msg)
        placeholder.setFlags(Qt.ItemFlag.NoItemFlags)
        win.maint_list.setItem(0, 0, placeholder)
    else:
        for row, cand in enumerate(visible):
            win.maint_list.insertRow(row)
            title = _format_cleanup_candidate_label(cand)
            item = QTableWidgetItem(title)
            tip = f"{title}\n{cand.path}"
            if cand.category == "GPU Shader Cache" and cand.idle_prefix is not None:
                tip += "\n" + tr("maint.shader_review_hint")
            item.setToolTip(tip)
            if not cand.review_only:
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            checked = win._maint_checked.get(
                cand.path, _cleanup_candidate_auto_check(cand)
            )
            if not cand.review_only:
                item.setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, cand)
            win.maint_list.setItem(row, 0, item)
            path_item = QTableWidgetItem(mask_home_path(str(cand.path)))
            path_item.setToolTip(str(cand.path))
            win.maint_list.setItem(row, 1, path_item)
            size_item = _SortableTableItem(
                format_size_bytes(cand.size_bytes, small_units=True), cand.size_bytes
            )
            win.maint_list.setItem(row, 2, size_item)
    # Fit up to 9 rows cleanly so Cleanup shows plenty of items while keeping Saves in view.
    table = win.maint_list
    if visible:
        header = table.horizontalHeader().sizeHint().height()
        rows = sum(table.rowHeight(i) for i in range(min(len(visible), 9)))
        height = header + rows + 2 * table.frameWidth() + 4
        table.setMinimumHeight(height)
        table.setMaximumHeight(height)
    else:
        table.setMinimumHeight(220)
        table.setMaximumHeight(16777215)
    win.maint_list.setSortingEnabled(True)
    win.maint_list.blockSignals(False)
    if (cols := getattr(table, "_dynamic_columns", None)) is not None:
        cols.refit()
    _update_maint_summary(win)
    _update_maint_row_actions(win)


def _update_filter_pills(win: MainWindow) -> None:
    counts: dict[str, int] = {}
    all_count = 0
    for cand in win._maint_candidates:
        if cand.group == "saves":
            continue
        counts[cand.group] = counts.get(cand.group, 0) + 1
        if cand.group != "shaders":
            all_count += 1
    for button in win._maint_filter_group.buttons():
        key = str(button.property("cleanupGroup") or "")
        base = str(button.property("baseLabel") or button.text())
        count = all_count if key == "all" else counts.get(key, 0)
        button.setText(f"{base} ({count})" if win._maint_scanned and count > 0 else base)


def _safe_maint_selection(win: MainWindow) -> list[CleanupCandidate]:
    """The safe button must respect anything the user explicitly unchecked."""
    return [c for c in _visible_maint_candidates(win) if _cleanup_candidate_auto_check(c)
            and win._maint_checked.get(c.path, True)]


def _update_maint_summary(win: MainWindow) -> None:
    visible = _visible_maint_candidates(win)
    sel_items = [c for c in visible if not c.review_only and win._maint_checked.get(c.path, False)]
    sel_count = len(sel_items)
    sel_size = format_size_bytes(sum(c.size_bytes for c in sel_items), small_units=True)
    safe_items = _safe_maint_selection(win)
    safe_size = format_size_bytes(sum(c.size_bytes for c in safe_items))
    manual = win._maint_active_filter == "shaders"
    headline = safe_size
    if manual:
        headline = format_size_bytes(sum(c.size_bytes for c in visible if not c.review_only), small_units=True)
    if not win._maint_scanned:
        headline = tr("settings.free_space_unscanned")
    elif not manual and not safe_items:
        headline = tr("maint.no_recommended")
    win.lbl_maint_headline_size.setText(headline)
    win.btn_maint_clean_safe.setVisible(win._maint_scanned and bool(safe_items) and not manual)
    win.btn_maint_scan.setText(tr("maint.btn_scan") if win._maint_scanned else tr("settings.btn_check_now"))
    scan_role = "" if win._maint_scanned else "primaryBtn"
    if win.btn_maint_scan.objectName() != scan_role:
        win.btn_maint_scan.setObjectName(scan_role)
        style = win.btn_maint_scan.style()
        if style is not None:
            style.unpolish(win.btn_maint_scan)
            style.polish(win.btn_maint_scan)
    win._maint_filter_bar.setVisible(win._maint_scanned)
    _update_filter_pills(win)
    if win._maint_active_filter == "shaders":
        summary = tr("maint.shader_summary", count=sel_count, size=sel_size)
    else:
        summary = tr("maint.summary", sel_size=sel_size, sel_count=sel_count, safe_size=safe_size)
    win.lbl_maint_summary.setText(summary)
    win.lbl_maint_summary.setVisible(bool(sel_items) and sel_count != len(safe_items))
    win.btn_maint_backup_saves.setVisible(
        bool(visible) and not manual and any(_can_backup_saves(c) for c in visible)
    )
    win.btn_maint_toggle_filter.setVisible(bool(visible) and not manual)
    for widget in (win.maint_list, win.btn_maint_open_folder, win.btn_maint_delete_selected):
        widget.setVisible(bool(visible))
    win.btn_maint_clean_safe.setText(tr("settings.btn_clean_now", size=safe_size))
    win.btn_maint_delete_selected.setText(
        tr("maint.btn_delete_selected", size=sel_size)
    )
    idle = not hasattr(win, "_scope_busy") or not win._scope_busy("maint")
    win.btn_maint_clean_safe.setEnabled(idle and bool(safe_items))
    win.btn_maint_delete_selected.setEnabled(idle and sel_count > 0)

    selectable = [c for c in visible if not c.review_only]
    all_checked = bool(selectable) and all(win._maint_checked.get(c.path, False) for c in selectable)
    win.btn_maint_toggle_filter.setEnabled(idle and bool(selectable) and win._maint_active_filter != "shaders")
    win.btn_maint_toggle_filter.setText(
        tr("maint.btn_deselect_all_filter")
        if all_checked
        else tr("maint.btn_select_all_filter")
    )


def _apply_maint_scan_results(
    win: MainWindow,
    candidates: list[CleanupCandidate],
    *,
    preserve_checked: bool = False,
) -> None:
    prev_checked = dict(win._maint_checked) if preserve_checked else {}
    win._maint_scan_req_id = getattr(win, "_maint_scan_req_id", 0) + 1
    win._maint_scanned = True
    win._maint_candidates = candidates
    win.maint_saves.set_copies(candidates)
    win.cleanup_space.refresh()
    win._maint_checked = {
        c.path: (
            prev_checked.get(c.path, _cleanup_candidate_auto_check(c))
            if preserve_checked
            else _cleanup_candidate_auto_check(c)
        )
        for c in candidates
    }
    _populate_maint_list(win)
    refresh_maintenance_health(win)


def offer_maintenance_review(
    win: MainWindow, group: str, parent: QWidget | None = None, *, details: str = "", appids: set[int] | None = None,
) -> bool:
    if win._closing_pending:
        return False
    box = QMessageBox(parent or _dialog_parent(win))
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setIcon(QMessageBox.Icon.Information)
    box.setWindowTitle(__app_name__)
    box.setText(tr("cleanup.offer_review"))
    box.setDetailedText(details)
    review = box.addButton(tr("cleanup.review"), QMessageBox.ButtonRole.AcceptRole)
    box.addButton(QMessageBox.StandardButton.Close)
    box.exec()
    if box.clickedButton() is review:
        from .ui import PAGE_MAINT

        win._show_page(PAGE_MAINT)
        on_maint_filter_changed(win, group)
        for button in win._maint_filter_group.buttons():
            if button.property("cleanupGroup") == group:
                button.setChecked(True)
        scan_maintenance_cleanup(win, appids=appids)
        return True
    return False


def _show_old_save_notices(win: MainWindow, notices: list[OldSaveNotice]) -> None:
    win.maint_saves.set_notices(notices)


def _review_old_saves(win: MainWindow, root: Path) -> None:
    # Open the existing confirmation flow; never delete revisions via general cleanup.
    from .ui_dialogs.save_sync_dialog import open_save_sync_dialog

    open_save_sync_dialog(win, folder_override=root, review_old_versions=True)
    win.cleanup_space.refresh()


def save_review_roots(win: MainWindow) -> tuple[tuple[str, Path], ...]:
    default_sync = str(sync_dir())
    configured_sync = Path(str(win.settings.value("save_sync/folder", default_sync) or default_sync)).expanduser()
    return (("maint.old_saves_lan", saves_dir() / "lan_sync_replica"), ("maint.old_saves_folder", configured_sync))


def scan_maintenance_cleanup(
    win: MainWindow, *, appids: set[int] | None = None, interactive: bool = True,
) -> None:
    """Scan for cleanup candidates in the background."""
    if hasattr(win, "_scope_busy") and win._scope_busy("maint"):
        return
    win._maint_scan_req_id = getattr(win, "_maint_scan_req_id", 0) + 1
    req_id = win._maint_scan_req_id
    win._begin_busy("maint")
    if hasattr(win, "maint_result_bar"):
        win.maint_result_bar.setVisible(False)
    win.status_label.setText(tr("cleanup.scanning"))
    if not interactive and not win._maint_scanned:
        win.lbl_maint_headline_size.setText(tr("cleanup.scanning"))
    if win.maint_list.rowCount() == 0:
        win.maint_list.setRowCount(1)
        win.maint_list.setSpan(0, 0, 1, 3)
        loading_item = QTableWidgetItem(tr("library.loading"))
        loading_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
        win.maint_list.setItem(0, 0, loading_item)

    prog_dlg: QProgressDialog | None = None
    if interactive:
        prog_dlg = QProgressDialog(
            tr("cleanup.scanning"),
            tr("install.btn_cancel"),
            0,
            0,
            _dialog_parent(win),
        )
        prog_dlg.setWindowTitle(__app_name__)
        prog_dlg.setWindowModality(Qt.WindowModality.WindowModal)
        prog_dlg.setAutoClose(False)
        prog_dlg.setAutoReset(False)
        prog_dlg.setMinimumDuration(0)
        prog_dlg.show()

    def _close_prog() -> None:
        if prog_dlg is not None:
            prog_dlg.close()
            prog_dlg.deleteLater()

    pending_notices: list[OldSaveNotice] = []

    def _on_found(candidates: list[CleanupCandidate]) -> None:
        _close_prog()
        win._end_busy("maint")
        win.maint_list.clearSpans()
        if win._closing_pending or getattr(win, "_maint_scan_req_id", 0) != req_id:
            return
        _show_old_save_notices(win, pending_notices)
        if appids:
            names = {str(appid) for appid in appids}
            candidates = [
                item for item in candidates
                if item.category in ("Compatdata Órfão", "Orphan Shadercache", "Backup")
                and item.path.name.split(".", 1)[0] in names
            ]
        _apply_maint_scan_results(win, candidates)
        if appids:
            win.maint_saves.summary.setText(tr("maint.save_prompt"))
        win.status_label.setText(tr("status.ready") if candidates or pending_notices else tr("cleanup.none_found"))

    def _on_cancelled() -> None:
        _close_prog()
        win._end_busy("maint")
        win.maint_list.clearSpans()
        if win._closing_pending or getattr(win, "_maint_scan_req_id", 0) != req_id:
            return
        _populate_maint_list(win)
        win.status_label.setText(tr("cleanup.scan_cancelled"))

    def _on_failed(err: str) -> None:
        _close_prog()
        win._end_busy("maint")
        if win._closing_pending or getattr(win, "_maint_scan_req_id", 0) != req_id:
            return
        # Never leave checked items active behind a blank table after a failed scan.
        win._maint_scanned = False
        win._maint_candidates = []
        win._maint_checked = {}
        win.maint_saves.set_copies([])
        _show_old_save_notices(win, [])
        _populate_maint_list(win)
        msg = tr("cleanup.scan_error", err=err)
        win.status_label.setText(msg)
        if interactive:
            PlainMessageBox.critical(_dialog_parent(win), __app_name__, msg)

    roots = save_review_roots(win)
    worker = MaintScanWorker(win.paths, save_roots=roots if not appids else ())
    if not appids:
        worker.old_saves_found.connect(lambda notices: pending_notices.extend(notices))
    if prog_dlg is not None:
        prog_dlg.canceled.connect(worker.cancel)
    win._track_worker(worker)
    worker.found.connect(_on_found)
    worker.cancelled.connect(_on_cancelled)
    worker.failed.connect(_on_failed)
    worker.start()


def maint_clean_safe(win: MainWindow) -> None:
    """Confirm and delete selected safe cleanup candidates."""
    if _is_wine_game_running():
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("cleanup.wine_running"))
        return
    safe_items = _safe_maint_selection(win)
    safe_size = format_size_bytes(sum(c.size_bytes for c in safe_items))
    if not safe_items:
        win.notify(tr("maint.safe_clean_empty"), "info")
        return
    if ask_yes_no(
        _dialog_parent(win),
        tr("maint.confirm_safe_clean", count=len(safe_items), size=safe_size),
    ):
        _run_maint_delete(win, safe_items)


def maint_delete_selected(win: MainWindow) -> None:
    """Confirm and delete currently checked cleanup candidates."""
    selected = [
        c
        for c in _visible_maint_candidates(win)
        if not c.review_only and win._maint_checked.get(c.path, False)
    ]
    _confirm_maint_delete(win, selected)


def _confirm_maint_delete(win: MainWindow, selected: list[CleanupCandidate]) -> None:
    if _is_wine_game_running():
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("cleanup.wine_running"))
        return
    if not selected:
        return
    unverified = [c for c in selected if c.has_saves and not c.saves_verified_migrated]
    if unverified:
        preview_lines = "\n".join(f"• {c.label}" for c in unverified[:5])
        if len(unverified) > 5:
            preview_lines += f"\n• ... (+{len(unverified) - 5})"
        box = QMessageBox(_dialog_parent(win))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle(__app_name__)
        box.setText(
            tr(
                "maint.confirm_delete_unverified",
                count=len(unverified),
                items=preview_lines,
            )
        )
        btn_backup_del = box.addButton(
            tr("maint.btn_backup_and_delete"), QMessageBox.ButtonRole.AcceptRole
        )
        btn_del_anyway = box.addButton(
            tr("maint.btn_delete_anyway"), QMessageBox.ButtonRole.DestructiveRole
        )
        btn_cancel = box.addButton(QMessageBox.StandardButton.Cancel)
        box.setDefaultButton(btn_cancel)  # both other buttons delete
        box.exec()
        clicked = box.clickedButton()
        if clicked is btn_backup_del:
            _run_maint_delete(
                win, selected, allow_unverified_saves=True, backup_unverified=True
            )
        elif clicked is btn_del_anyway:
            _run_maint_delete(
                win, selected, allow_unverified_saves=True, backup_unverified=False
            )
        return

    sel_size = format_size_bytes(sum(c.size_bytes for c in selected), small_units=True)
    prompt = tr("maint.confirm_delete_selected", count=len(selected), size=sel_size)
    if any(c.group == "shaders" for c in selected):
        prompt += "\n\n" + tr("maint.shader_review_hint")
    if any(c.group in ("saves", "shaders") for c in selected):
        prompt += "\n\n" + "\n".join(str(c.path) for c in selected[:5])
        if len(selected) > 5:
            prompt += f"\n… (+{len(selected) - 5})"
    if ask_yes_no(_dialog_parent(win), prompt):
        _run_maint_delete(win, selected)


def _run_maint_delete(
    win: MainWindow,
    items: list[CleanupCandidate],
    *,
    allow_unverified_saves: bool = False,
    backup_unverified: bool = False,
) -> None:
    if win._scope_busy("library") or win._scope_busy("maint"):
        return
    win._begin_busy("maint_write")
    win.status_label.setText(tr("cleanup.deleting", count=len(items)))

    total_items = max(1, len(items))
    prog_dlg = QProgressDialog(
        tr("cleanup.deleting_progress", current=0, total=total_items),
        tr("install.btn_cancel"),
        0,
        total_items,
        _dialog_parent(win),
    )
    prog_dlg.setWindowTitle(__app_name__)
    prog_dlg.setWindowModality(Qt.WindowModality.WindowModal)
    prog_dlg.setAutoClose(False)
    prog_dlg.setAutoReset(False)
    prog_dlg.setMinimumDuration(0)
    prog_dlg.setValue(0)
    prog_dlg.show()

    def _close_prog() -> None:
        prog_dlg.close()
        prog_dlg.deleteLater()

    def _on_progress(cur: int, tot: int) -> None:
        prog_dlg.setMaximum(max(1, tot))
        prog_dlg.setValue(cur)
        prog_dlg.setLabelText(tr("cleanup.deleting_progress", current=cur, total=tot))

    def _on_deleted(
        deleted: int,
        freed: int,
        errs: list[str],
        new_cands: list[CleanupCandidate],
        backup_zip_str: str,
    ) -> None:
        _close_prog()
        win._end_busy("maint_write")
        if win._closing_pending:
            return
        _apply_maint_scan_results(win, new_cands, preserve_checked=True)
        msg = (
            tr("cleanup.delete_cancelled", deleted=deleted, size=format_size_bytes(freed))
            if worker.was_cancelled
            else tr("cleanup.deleted", deleted=deleted, size=format_size_bytes(freed))
        )
        if backup_zip_str:
            msg += "\n" + tr("maint.backup_created_note", path=backup_zip_str)
        if errs:
            msg += tr("cleanup.delete_warnings", errs="\n".join(errs[:10]))
        summary_line = msg.splitlines()[0]
        win.status_label.setText(summary_line)
        if hasattr(win, "lbl_maint_result") and hasattr(win, "maint_result_bar"):
            win.lbl_maint_result.setText(summary_line)
            win.maint_result_bar.setVisible(True)
        if errs:
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, msg)
        else:
            win.notify(msg, "success")

    def _on_failed(err: str) -> None:
        _close_prog()
        win._end_busy("maint_write")
        if win._closing_pending:
            return
        msg = tr("cleanup.delete_error", err=err)
        win.status_label.setText(msg)
        PlainMessageBox.critical(_dialog_parent(win), __app_name__, msg)

    worker = MaintDeleteWorker(
        win.paths,
        items,
        allow_unverified_saves,
        backup_unverified,
        cached_candidates=list(win._maint_candidates),
    )
    prog_dlg.canceled.connect(worker.cancel)
    win._track_worker(worker)
    worker.progress.connect(_on_progress)
    worker.done.connect(_on_deleted)
    worker.failed.connect(_on_failed)
    worker.start()


def _selected_maint_candidate(win: MainWindow) -> CleanupCandidate | None:
    """Return the cleanup candidate of the single selected row, if any."""
    rows = {idx.row() for idx in win.maint_list.selectionModel().selectedRows()}
    if len(rows) != 1:
        return None
    item = win.maint_list.item(next(iter(rows)), 0)
    if item is None:
        return None
    cand = item.data(Qt.ItemDataRole.UserRole)
    return cand if isinstance(cand, CleanupCandidate) else None


def _can_backup_saves(cand: CleanupCandidate) -> bool:
    """Saves backup applies to a prefix folder the scanner flagged as holding saves."""
    return cand.has_saves and cand.path.is_dir()


def _update_maint_row_actions(win: MainWindow) -> None:
    """Enable the per-row buttons according to the selected candidate."""
    if not hasattr(win, "btn_maint_open_folder"):
        return
    cand = _selected_maint_candidate(win)
    win.btn_maint_open_folder.setEnabled(cand is not None)
    win.btn_maint_backup_saves.setEnabled(cand is not None and _can_backup_saves(cand))


def maint_open_selected_folder(win: MainWindow) -> None:
    """Open the selected candidate's folder (or its parent, for files) in the file manager."""
    cand = _selected_maint_candidate(win)
    if cand is None:
        return
    target = cand.path if cand.path.is_dir() else cand.path.parent
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


def maint_backup_selected_saves(win: MainWindow) -> None:
    """Zip the saves found inside the selected prefix candidate."""
    cand = _selected_maint_candidate(win)
    if cand is None or not _can_backup_saves(cand):
        return
    win._begin_busy("maint")
    win.status_label.setText(tr("maint.backup_running"))

    def _on_backup_done(zip_str: str, files_backed: int) -> None:
        win._end_busy("maint")
        win.status_label.setText(tr("status.ready"))
        if win._closing_pending:
            return
        if files_backed > 0:
            if hasattr(win, "_refresh_saves_list"):
                win._refresh_saves_list()
            win.notify(tr("maint.backup_done", path=zip_str, files=files_backed), "success")
        else:
            win.notify(tr("maint.backup_empty"), "info")

    def _on_backup_failed(err: str) -> None:
        win._end_busy("maint")
        win.status_label.setText(tr("status.ready"))
        if win._closing_pending:
            return
        PlainMessageBox.critical(
            _dialog_parent(win), __app_name__, tr("maint.backup_error", err=err)
        )

    worker = MaintBackupWorker(cand)
    win._track_worker(worker)
    worker.done.connect(_on_backup_done)
    worker.failed.connect(_on_backup_failed)
    worker.start()


def open_uninstall_runtimes_dialog(win: MainWindow, kinds: set[str] | None = None) -> None:
    """Check the runtimes to remove (one, some or all); sizes and Proton users are shown.

    kinds: only list these runtime kinds (a Runtimes card's "Remove"); None lists everything.
    """
    from .runtime_uninstall import OPTISCALER, PROTON, RuntimeItem, affected_steam_appids, list_runtimes, uninstall
    from .steam_compat import bulk_migrate_compat_tool
    from .steam_paths import _read_compat_tool_id
    from .ui_workers import SteamOpWorker
    from .vdf_queue import QueuedVdfEdit

    if win._scope_busy("maint") or win._scope_busy("library"):
        return
    win._begin_busy("maint")
    win.status_label.setText(tr("runtime.uninstall_loading"))
    loader = SteamOpWorker(lambda: list_runtimes(win.paths))
    loader.read_only = True  # type: ignore[attr-defined]
    win._track_worker(loader)

    def _show(res: object) -> None:
        win._end_busy("maint")
        win.status_label.setText(tr("status.ready"))
        items = [i for i in res if isinstance(i, RuntimeItem)] if isinstance(res, list) else []
        if kinds is not None:
            items = [i for i in items if i.kind in kinds]
        if win._closing_pending:
            return
        if not items:
            win.notify(tr("runtime.uninstall_none"), "info")
            return
        op_state = {"busy": False}
        dlg = _BusyGuardedDialog(_dialog_parent(win), lambda: op_state["busy"])
        dlg.setWindowTitle(tr("runtime.uninstall_title"))
        dlg.resize(900, 460)
        dlg_alive = _dialog_guard(dlg)
        lay = QVBoxLayout(dlg)
        hint = QLabel(tr("runtime.uninstall_hint"))
        hint.setWordWrap(True)
        lay.addWidget(hint)
        tbl = QTableWidget(0, 3)
        tbl.setHorizontalHeaderLabels([tr("table.name"), tr("table.size"), tr("runtime.uninstall_col_users")])
        tbl.verticalHeader().setVisible(False)
        tbl.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        tbl.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        tbl.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        tbl.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        tbl.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        tbl.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        # The games using a runtime wrap onto more lines instead of ending in "...".
        tbl.setWordWrap(True)
        tbl.setTextElideMode(Qt.TextElideMode.ElideNone)
        for item in items:
            row = tbl.rowCount()
            tbl.insertRow(row)
            it = QTableWidgetItem(item.name)
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Unchecked)
            it.setData(Qt.ItemDataRole.UserRole, item)
            it.setToolTip(str(item.path))
            tbl.setItem(row, 0, it)
            tbl.setItem(row, 1, _SortableTableItem(format_size_bytes(item.size_bytes), item.size_bytes))
            users = ", ".join(item.users) if item.users else "-"
            if item.previous_of:  # nobody runs on it, but it is their one-click way back
                users = tr("runtime.previous_of", count=len(item.previous_of)) if not item.users else users
            users_item = QTableWidgetItem(users)
            users_item.setToolTip(users)
            tbl.setItem(row, 2, users_item)
        # ResizeToContents leaves out the checkbox and the theme's padding, so long names were cut.
        name_w = max((tbl.fontMetrics().horizontalAdvance(i.name) for i in items), default=0)
        tbl.setColumnWidth(0, min(name_w + 72, 360))
        tbl.horizontalHeader().sectionResized.connect(lambda *_: tbl.resizeRowsToContents())
        QTimer.singleShot(0, tbl.resizeRowsToContents)
        tbl.horizontalHeader().setSortIndicator(0, Qt.SortOrder.AscendingOrder)
        tbl.setSortingEnabled(True)
        lay.addWidget(tbl, 1)
        btn_all = QPushButton(tr("optiscaler_bulk.btn_select_all"))
        btn_none = QPushButton(tr("optiscaler_bulk.btn_select_none"))
        btn_remove = QPushButton(tr("runtime.uninstall_btn_selected"))
        btn_remove.setObjectName("dangerBtn")
        btn_close = QPushButton(tr("proton_bulk.btn_close"))
        lay.addLayout(dialog_footer(btn_remove, btn_close, left=(btn_all, btn_none)))

        def _set_all(state: Qt.CheckState) -> None:
            for r in range(tbl.rowCount()):
                cell = tbl.item(r, 0)
                if cell is not None:
                    cell.setCheckState(state)

        def _remove() -> None:
            chosen = [
                cell.data(Qt.ItemDataRole.UserRole) for r in range(tbl.rowCount())
                if (cell := tbl.item(r, 0)) is not None and cell.checkState() == Qt.CheckState.Checked
            ]
            if not chosen:
                PlainMessageBox.information(dlg, __app_name__, tr("proton_bulk.none_selected"))
                return
            if _is_wine_game_running():
                PlainMessageBox.warning(dlg, __app_name__, tr("runtime.uninstall_game_running"))
                return
            listing = "\n".join(
                f"• {i.name} ({format_size_bytes(i.size_bytes)})"
                + (f" - {tr('runtime.uninstall_used_by', games=', '.join(i.users))}" if i.users else "")
                + (f" - {tr('runtime.previous_lost', count=len(i.previous_of))}" if i.previous_of else "")
                for i in chosen
            )
            if not ask_yes_no(
                dlg, tr("runtime.uninstall_confirm", count=len(chosen), items=listing)
            ):
                return
            if win._scope_busy("library") or win._scope_busy("maint"):
                return
            op_state["busy"] = True
            for b in (btn_all, btn_none, btn_remove, btn_close):
                b.setEnabled(False)
            win._begin_busy("maint_write")

            paths_at_start = win.paths
            queued_now = win.should_queue_vdf_edits()
            prog_dlg = QProgressDialog(
                tr("runtime.uninstall_progress", current=0, total=len(chosen)),
                tr("install.btn_cancel"),
                0,
                len(chosen),
                dlg,
            )
            prog_dlg.setWindowTitle(__app_name__)
            prog_dlg.setWindowModality(Qt.WindowModality.WindowModal)
            prog_dlg.setAutoClose(False)
            prog_dlg.setAutoReset(False)
            prog_dlg.setValue(0)
            prog_dlg.show()

            relay = _MaintProgress(prog_dlg)

            def _on_prog(cur: int, tot: int) -> None:
                prog_dlg.setMaximum(max(1, tot))
                prog_dlg.setValue(cur)
                prog_dlg.setLabelText(tr("runtime.uninstall_progress", current=cur, total=tot))

            relay.progress.connect(_on_prog)

            def _uninstall() -> tuple[list[str], list[str], list[int], bool]:
                if _is_wine_game_running():
                    raise RuntimeError(tr("runtime.uninstall_game_running"))
                to_remove = []
                blocked = []
                affected_by_name: dict[str, list[int]] = {}
                was_cancelled = False
                for item in chosen:
                    if worker.is_cancelled():
                        was_cancelled = True
                        break
                    if item.kind == PROTON:
                        tool_id = _read_compat_tool_id(item.path / "compatibilitytool.vdf", item.name)
                        ids = affected_steam_appids(paths_at_start, {item.name, tool_id})
                        if 0 in ids or (queued_now and ids):
                            blocked.append(f"{item.name}: {tr('proton_mgr.remove_requires_review')}")
                            continue
                        affected_by_name[item.name] = ids
                    to_remove.append(item)
                removed_names: list[str] = []
                errs: list[str] = []
                for idx, item in enumerate(to_remove):
                    if worker.is_cancelled():
                        was_cancelled = True
                        break
                    r_names, r_errs = uninstall([item])
                    removed_names.extend(r_names)
                    errs.extend(r_errs)
                    relay.progress.emit(idx + 1, len(to_remove))
                if worker.is_cancelled():
                    was_cancelled = True
                affected = sorted({appid for name in removed_names for appid in affected_by_name.get(name, ())})
                return removed_names, blocked + errs, affected, was_cancelled

            worker = SteamOpWorker(_uninstall, op_name=tr("runtime.uninstall_title"))
            prog_dlg.canceled.connect(worker.cancel)
            win._track_worker(worker)

            def _done(result: object) -> None:
                prog_dlg.close()
                prog_dlg.deleteLater()
                op_state["busy"] = False
                win._end_busy("maint_write")
                removed, errors, affected, was_cancelled = (
                    result if isinstance(result, tuple) and len(result) == 4 else ([], [], [], False)
                )
                win.cleanup_space.refresh()
                if was_cancelled:
                    remaining_chosen = max(0, len(chosen) - len(removed))
                    msg = tr("runtime.uninstall_cancelled", removed=len(removed), remaining=remaining_chosen)
                    status_msg = msg
                else:
                    msg = tr("runtime.uninstall_done", count=len(removed))
                    status_msg = msg
                if errors:
                    msg += "\n\n" + "\n".join(errors)
                win.status_label.setText(status_msg)
                refresh_maintenance_health(win)
                win._refresh_shortcuts()

                def _cleanup_steam_mappings() -> None:
                    paths = win.paths
                    if not affected or paths is None or not removed or win._closing_pending:
                        return
                    msg_parent = _dialog_parent(win)
                    if win.should_queue_vdf_edits():
                        edit = QueuedVdfEdit(
                            f"bulk_migrate_compat::{','.join(map(str, affected))}",
                            "bulk_migrate_compat",
                            0,
                            tr("proton_bulk.queue_label", tool=tr("proton.steam_default_label")),
                            {"appids": affected, "target_tool": ""},
                        )
                        if not win.enqueue_vdf_edit(edit):
                            return
                        PlainMessageBox.information(
                            msg_parent, __app_name__, tr("runtime.uninstall_steam_queued", count=len(affected))
                        )
                        return
                    if (
                        PlainMessageBox.question(
                            msg_parent,
                            __app_name__,
                            tr("runtime.uninstall_clean_steam", count=len(affected)),
                            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                            QMessageBox.StandardButton.Yes,
                        )
                        != QMessageBox.StandardButton.Yes
                    ):
                        return

                    def _go_clean() -> None:
                        if win._closing_pending:
                            return
                        win._begin_busy()
                        cleaner = SteamOpWorker(
                            lambda: bulk_migrate_compat_tool(paths.config_vdf, affected, ""),
                            need_steam_closed=True,
                        )
                        win._track_worker(cleaner)

                        def _cleaned(cnt: object) -> None:
                            win._end_busy()
                            win._refresh_shortcuts()
                            if not win._closing_pending:
                                win.notify(
                                    tr("runtime.uninstall_steam_cleaned", count=cnt if isinstance(cnt, int) else 0),
                                    "success",
                                )

                        def _clean_err(cerr: str) -> None:
                            win._end_busy()
                            if not win._closing_pending:
                                PlainMessageBox.critical(
                                    _dialog_parent(win), __app_name__, tr("runtime.error", err=cerr)
                                )

                        cleaner.finished_ok.connect(_cleaned)
                        cleaner.failed.connect(_clean_err)
                        cleaner.start()

                    win._confirm_close_steam_async(
                        _go_clean,
                        parent=msg_parent,
                        alive_fn=lambda: not win._closing_pending,
                    )

                def _review() -> None:
                    if not removed or win._closing_pending:
                        return
                    if any(item.kind == OPTISCALER and item.name in removed for item in chosen):
                        if ask_yes_no(_dialog_parent(win), tr("runtime.offer_optiscaler_cleanup")):
                            from .ui_dialogs.optiscaler_bulk_dialog import bulk_optiscaler_dialog

                            bulk_optiscaler_dialog(win, cleanup_only=True)
                            return
                    remaining = [
                        str(item.path) for item in chosen
                        if item.path.exists() or item.path.is_symlink()
                    ]
                    offer_maintenance_review(win, "runtimes", details="\n".join(remaining))

                if not dlg_alive():
                    if not win._closing_pending:
                        PlainMessageBox.information(_dialog_parent(win), __app_name__, msg)
                        _cleanup_steam_mappings()
                        _review()
                    return
                for row in reversed(range(tbl.rowCount())):
                    cell = tbl.item(row, 0)
                    if cell is not None and cell.data(Qt.ItemDataRole.UserRole).name in removed:
                        tbl.removeRow(row)
                for b in (btn_all, btn_none, btn_remove, btn_close):
                    b.setEnabled(True)
                PlainMessageBox.information(dlg, __app_name__, msg)
                if not errors and not was_cancelled:
                    dlg.accept()
                _cleanup_steam_mappings()
                _review()

            def _fail(err: str) -> None:
                prog_dlg.close()
                prog_dlg.deleteLater()
                op_state["busy"] = False
                win._end_busy("maint_write")
                if not dlg_alive():
                    if not win._closing_pending:
                        PlainMessageBox.critical(_dialog_parent(win), __app_name__, tr("runtime.error", err=err))
                    return
                for b in (btn_all, btn_none, btn_remove, btn_close):
                    b.setEnabled(True)
                PlainMessageBox.critical(dlg, __app_name__, tr("runtime.error", err=err))

            worker.finished_ok.connect(_done)
            worker.failed.connect(_fail)
            worker.start()

        btn_all.clicked.connect(lambda: _set_all(Qt.CheckState.Checked))
        btn_none.clicked.connect(lambda: _set_all(Qt.CheckState.Unchecked))
        btn_remove.clicked.connect(_remove)
        btn_close.clicked.connect(dlg.reject)
        dlg.exec()
        dlg.deleteLater()

    def _err(err: str) -> None:
        win._end_busy("maint")
        win.status_label.setText(tr("status.ready"))
        if not win._closing_pending:
            PlainMessageBox.critical(_dialog_parent(win), __app_name__, tr("runtime.error", err=err))

    loader.finished_ok.connect(_show)
    loader.failed.connect(_err)
    loader.start()
