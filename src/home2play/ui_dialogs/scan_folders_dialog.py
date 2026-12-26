"""Dialog to enable/disable default scan roots and manage custom game scan folders."""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..fsutil import is_within
from ..i18n import tr
from ..scanner import mounted_disks
from ..ui_cards import _dialog_guard, _dialog_parent, _pick_dir_async, ask_yes_no

if TYPE_CHECKING:
    from ..ui import MainWindow


class ScanFoldersDialog(QDialog):
    """Manage default and custom game scan roots, connected disks, and scan decisions."""

    def __init__(
        self,
        win: MainWindow,
        *,
        mounted_disks_fn: Callable[[], list[Path]] = mounted_disks,
        dialog_parent_fn: Callable[[MainWindow], QWidget | None] = _dialog_parent,
        ask_yes_no_fn: Callable[[QWidget | None, str], bool] = ask_yes_no,
    ) -> None:
        super().__init__(dialog_parent_fn(win))
        self._win = win
        self._ask_yes_no = ask_yes_no_fn
        self._disks = mounted_disks_fn()
        self._removed_defaults = set(win._scan_folder_set("scan_folders/removed_defaults"))
        self.dirty = False
        self._alive = _dialog_guard(self)

        self.setWindowTitle(tr("scan_folders.title"))
        self.resize(680, 620)
        self._build_ui()
        self._populate()
        self._populate_disks()
        self._populate_decisions()
        self._connect_signals()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)

        sub = QLabel(tr("scan_folders.subtitle"))
        sub.setObjectName("MutedText")
        sub.setWordWrap(True)
        lay.addWidget(sub)

        self.folder_list = QTableWidget(0, 1)
        self.folder_list.setHorizontalHeaderLabels([tr("scan_folders.column_folder")])
        self.folder_list.verticalHeader().setVisible(False)
        self.folder_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.folder_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.folder_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.folder_list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.folder_list.horizontalHeader().setSectionsClickable(True)
        self.folder_list.setSortingEnabled(True)
        lay.addWidget(self.folder_list, 1)

        ctrl_row = QHBoxLayout()
        self.btn_add = QPushButton(tr("scan_folders.btn_add"))
        self.btn_remove = QPushButton(tr("scan_folders.btn_remove"))
        self.btn_remove.setEnabled(False)
        self.btn_restore = QPushButton(tr("scan_folders.btn_restore"))
        ctrl_row.addWidget(self.btn_add)
        ctrl_row.addWidget(self.btn_remove)
        ctrl_row.addWidget(self.btn_restore)
        ctrl_row.addStretch()
        lay.addLayout(ctrl_row)

        self.sections_scroll = QScrollArea()
        self.sections_scroll.setWidgetResizable(True)
        sections = QWidget()
        sections_layout = QVBoxLayout(sections)
        self.disks_group = QGroupBox(tr("scan_folders.connected_disks"))
        self.decisions_group = QGroupBox(tr("scan_folders.decisions"))
        self.disks_layout = QVBoxLayout(self.disks_group)
        self.decisions_layout = QVBoxLayout(self.decisions_group)
        sections_layout.addWidget(self.disks_group)
        sections_layout.addWidget(self.decisions_group)
        sections_layout.addStretch()
        self.sections_scroll.setWidget(sections)
        lay.addWidget(self.sections_scroll, 1)

        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        lay.addWidget(self.buttons)

    def _connect_signals(self) -> None:
        self.folder_list.currentCellChanged.connect(lambda *_args: self._update_remove_state())
        self.btn_add.clicked.connect(self._on_add_folder)
        self.btn_remove.clicked.connect(self._on_remove_folder)
        self.btn_restore.clicked.connect(self._on_restore_defaults)
        self.folder_list.itemChanged.connect(lambda _item: self._apply())
        self.buttons.rejected.connect(self.accept)

    def _add_entry(self, kind: str, path_str: str, enabled: bool) -> QTableWidgetItem:
        signals_blocked = self.folder_list.blockSignals(True)
        was_sorting = self.folder_list.isSortingEnabled()
        self.folder_list.setSortingEnabled(False)
        row = self.folder_list.rowCount()
        self.folder_list.insertRow(row)
        item = QTableWidgetItem(path_str)
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        item.setCheckState(Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked)
        item.setData(Qt.ItemDataRole.UserRole, (kind, path_str))
        self.folder_list.setItem(row, 0, item)
        self.folder_list.setSortingEnabled(was_sorting)
        self.folder_list.blockSignals(signals_blocked)
        return item

    def _populate(self) -> None:
        self.folder_list.blockSignals(True)
        self.folder_list.setRowCount(0)
        default_entries, custom_entries = self._win._load_scan_folders()
        for path, enabled in default_entries:
            self._add_entry("default", str(path), enabled)
        for entry in custom_entries:
            self._add_entry("custom", str(entry["path"]), bool(entry.get("enabled", True)))
        self.folder_list.blockSignals(False)

    def _update_remove_state(self) -> None:
        row = self.folder_list.currentRow()
        cur = self.folder_list.item(row, 0) if row >= 0 else None
        data = cur.data(Qt.ItemDataRole.UserRole) if cur is not None else None
        self.btn_remove.setEnabled(isinstance(data, tuple) and len(data) == 2)

    def _add_folder(self, chosen: Path) -> None:
        for row in range(self.folder_list.rowCount()):
            item = self.folder_list.item(row, 0)
            if item is None:
                continue
            _, path = item.data(Qt.ItemDataRole.UserRole)
            expanded = Path(path).expanduser()
            if is_within(chosen, expanded) and is_within(expanded, chosen):
                item.setCheckState(Qt.CheckState.Checked)
                self.folder_list.selectRow(self.folder_list.row(item))
                return
        item = self._add_entry("custom", str(chosen), True)
        self.folder_list.selectRow(self.folder_list.row(item))
        self._apply()

    def _on_add_folder(self) -> None:
        def _picked(chosen: str) -> None:
            if chosen and self._alive():
                self._add_folder(Path(chosen))

        _pick_dir_async(self, tr("scan_folders.pick_title"), Path.home(), _picked)

    def _on_remove_folder(self) -> None:
        row = self.folder_list.currentRow()
        if row < 0:
            return
        cur = self.folder_list.item(row, 0)
        data = cur.data(Qt.ItemDataRole.UserRole) if cur is not None else None
        if isinstance(data, tuple) and len(data) == 2:
            if data[0] == "default":
                self._removed_defaults.add(str(data[1]))
            self.folder_list.removeRow(row)
            self._apply()
            self._update_remove_state()

    def _on_restore_defaults(self) -> None:
        if not self._ask_yes_no(self, tr("scan_folders.restore_confirm")):
            return
        self._removed_defaults.clear()
        self._win._save_scan_folders([], self._win._load_scan_folders()[1], [])
        self._populate()
        self._update_remove_state()
        self._populate_disks()
        self.dirty = True

    def _apply(self) -> None:
        new_disabled: list[str] = []
        new_custom: list[dict[str, object]] = []
        for i in range(self.folder_list.rowCount()):
            it = self.folder_list.item(i, 0)
            if it is None:
                continue
            data = it.data(Qt.ItemDataRole.UserRole)
            if not (isinstance(data, tuple) and len(data) == 2):
                continue
            kind, p_str = data
            checked = it.checkState() == Qt.CheckState.Checked
            if kind == "default":
                if not checked:
                    new_disabled.append(str(p_str))
            elif kind == "custom":
                new_custom.append({"path": str(p_str), "enabled": checked})
        self._win._save_scan_folders(new_disabled, new_custom, sorted(self._removed_defaults))
        self._populate_disks()
        self.dirty = True

    @staticmethod
    def _clear_rows(layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item is not None and (widget := item.widget()) is not None:
                widget.hide()
                widget.deleteLater()

    @staticmethod
    def _action_row(layout: QVBoxLayout, text: str, action: str, callback: Callable[[], None]) -> None:
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        btn = QPushButton(action)
        btn.setAccessibleName(f"{action} · {text}")
        btn.clicked.connect(callback)
        row_layout.addWidget(label, 1)
        row_layout.addWidget(btn)
        layout.addWidget(row)

    def _populate_disks(self) -> None:
        self._clear_rows(self.disks_layout)
        roots = self._win._enabled_scan_roots()
        for disk in self._disks:
            if not any(is_within(disk, root) for root in roots):
                self._action_row(
                    self.disks_layout, str(disk), tr("scan_folders.add_disk"), partial(self._add_folder, disk)
                )
        self.disks_group.setVisible(self.disks_layout.count() > 0)
        self.sections_scroll.setVisible(self.disks_layout.count() + self.decisions_layout.count() > 0)

    def _undo(self, key: str) -> None:
        self._win._set_scan_decision(key, None)
        self._populate_decisions()

    def _populate_decisions(self) -> None:
        self._clear_rows(self.decisions_layout)
        decisions, paths = self._win._load_scan_decisions()
        labels = {
            "game": tr("scan_folders.decision_game"),
            "not_game": tr("scan_folders.decision_not_game"),
            "ignore": tr("scan_folders.decision_ignore"),
        }
        for key in sorted(decisions, key=lambda k: (paths.get(k) or k).casefold()):
            decision = labels[decisions[key]]
            text = f"{paths.get(key, key)} · {decision}"
            self._action_row(self.decisions_layout, text, tr("scan_folders.undo"), partial(self._undo, key))
        self.decisions_group.setVisible(self.decisions_layout.count() > 0)
        self.sections_scroll.setVisible(self.disks_layout.count() + self.decisions_layout.count() > 0)
