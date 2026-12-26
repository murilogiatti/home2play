"""Conflict resolution dialog, dry-run sync preview, and sync reason localization."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont, QPalette
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..i18n import tr
from ..play_monitor import running_game_prefixes
from ..save_sources import saves_size
from ..save_sync import SyncDryRunPreview, SyncPlanItem, newest_save_mtime
from ..ui_cards import clamp_dialog_size, dialog_footer, format_size_bytes
from ..ui_kit import label as kit_label


def format_version_date(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts > 0 else "?"


def describe_shared_versions(heads: tuple[Any, ...]) -> str:
    """One line per shared version: device, date, size and number of files."""
    lines = []
    for head in heads:
        lines.append(
            tr(
                "save_sync.version_line",
                device=head.device_label or "?",
                date=format_version_date(head.created_at),
                size=format_size_bytes(head.uncompressed_bytes or head.stored_bytes),
                files=head.file_count,
                version=head.app_version or "?",
            )
        )
    return "\n".join(lines)


_SYNC_REASON_TRANSLATORS: dict[str, Callable[[dict[str, str]], str]] = {
    "match": lambda _p: tr("save_sync.reason_match"),
    "local_only": lambda _p: tr("save_sync.reason_local_only"),
    "remote_only": lambda _p: tr("save_sync.reason_remote_only"),
    "local_changed": lambda _p: tr("save_sync.reason_local_changed"),
    "remote_changed": lambda _p: tr("save_sync.reason_remote_changed"),
    "both_changed": lambda _p: tr("save_sync.reason_both_changed"),
    "no_base": lambda _p: tr("save_sync.reason_no_base"),
    "none": lambda _p: tr("save_sync.reason_none"),
    "arriving": lambda _p: tr("save_sync.reason_arriving"),
    "diverged": lambda _p: tr("save_sync.reason_diverged"),
    "multi_heads": lambda p: tr("save_sync.reason_multi_heads", count=p.get("count", "")),
    "identity_save_id": lambda _p: tr("save_sync.reason_identity_save_id"),
    "identity_appid": lambda p: tr(
        "save_sync.reason_identity_appid",
        appids=p.get("appids", ""),
        steam_appid=p.get("steam_appid", ""),
    ),
    "sync_root_unavailable": lambda p: tr("save_sync.reason_sync_root_unavailable", detail=p.get("detail", "")),
    "excluded": lambda _p: tr("save_sync.reason_excluded"),
}


def localize_sync_reason(
    reason_or_item: SyncPlanItem | str,
    reason_code: str = "",
    reason_params: tuple[tuple[str, str], ...] = (),
) -> str:
    """Translate sync plan reasons using stable reason codes produced by save_sync."""
    if isinstance(reason_or_item, SyncPlanItem):
        code = reason_or_item.reason_code
        params = dict(reason_or_item.reason_params)
        fallback = reason_or_item.reason
    else:
        code = reason_code
        params = dict(reason_params)
        fallback = reason_or_item

    translator = _SYNC_REASON_TRANSLATORS.get(code)
    text = translator(params) if translator is not None else fallback
    if translator is not None and (waiting := params.get("waiting")):
        text = f"{text} {tr('save_sync.reason_waiting_note', count=waiting)}"
    return text


def newer_elsewhere_note(item: SyncPlanItem) -> str:
    """The LAN copies hold a newer version than the folder this plan compared with."""
    head = item.newer_elsewhere
    if head is None:
        return ""
    return tr(
        "save_sync.reason_newer_in_lan",
        device=head.device_label or "?",
        date=format_version_date(head.created_at),
    )


def local_saves_line(item: SyncPlanItem) -> str:
    """When this device's saves last changed and how big they are, to weigh against the shared ones."""
    newest = newest_save_mtime(item.prefix_dir, item.game_name, item.game_dir, item.steam_appid, item.extra_dirs)
    size, files = saves_size(
        item.prefix_dir,
        item.extra_dirs,
        game_name=item.game_name,
        game_dir=item.game_dir,
        steam_appid=item.steam_appid,
    )
    return tr(
        "save_sync.local_version_line",
        date=format_version_date(newest),
        size=format_size_bytes(size),
        files=files,
    )


_PREVIEW_FILES_SHOWN = 8


def show_sync_preview(
    parent: QWidget, rows: list[tuple[SyncPlanItem, SyncDryRunPreview]], action_labels: dict[str, str]
) -> None:
    """The dry-run of Sync Now as a tree: one line per game (what happens, files, size), its reason in
    grey underneath and the first files below. Nothing here changes any save."""
    dlg = QDialog(parent)
    dlg.setWindowTitle(tr("save_sync.preview_title"))
    clamp_dialog_size(dlg, 760, 520, parent)
    lay = QVBoxLayout(dlg)
    lay.setSpacing(10)
    lay.addWidget(kit_label(tr("save_sync.preview_intro"), "H2", wrap=True))
    counts: dict[str, int] = {}
    for _item, pv in rows:
        label = action_labels.get(pv.action, "")
        counts[label] = counts.get(label, 0) + 1
    if counts:
        lay.addWidget(kit_label("   ·   ".join(f"{k}: {v}" for k, v in counts.items()), "MutedText", wrap=True))
    else:
        lay.addWidget(kit_label(tr("save_sync.preview_nothing"), "MutedText", wrap=True))

    tree = QTreeWidget()
    tree.setColumnCount(4)
    tree.setHeaderLabels([
        tr("add.detected_name_column"), tr("save_sync.preview_col_what"),
        tr("save_sync.preview_col_files"), tr("maint.column_size"),
    ])
    tree.setRootIsDecorated(True)
    tree.setUniformRowHeights(False)
    tree.setSelectionMode(QTreeWidget.SelectionMode.NoSelection)
    tree.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
    head = tree.header()
    head.setStretchLastSection(False)
    head.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    for col in (2, 3):
        head.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
    tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    muted = tree.palette().color(QPalette.ColorRole.PlaceholderText)
    right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
    bold = QFont(tree.font())
    bold.setBold(True)
    for item, pv in rows:
        top = QTreeWidgetItem([
            pv.game_name, action_labels.get(pv.action, ""), str(len(pv.files)), format_size_bytes(pv.total_bytes),
        ])
        top.setFont(0, bold)
        top.setTextAlignment(2, right)
        top.setTextAlignment(3, right)
        tree.addTopLevelItem(top)
        reason = item.reason if item.action == pv.action else pv.reason
        extra = tr("save_sync.preview_registry", count=pv.registry_entries) if pv.registry_entries else ""
        note = "  ·  ".join(t for t in (reason, extra) if t)
        if note:
            line = QTreeWidgetItem([note])
            line.setForeground(0, muted)
            top.addChild(line)
            line.setFirstColumnSpanned(True)
        for f in pv.files[:_PREVIEW_FILES_SHOWN]:
            tail = "/".join(f.rel_path.replace("\\", "/").split("/")[-3:])  # the game folder and the file
            child = QTreeWidgetItem([tail, "", "", format_size_bytes(f.size_bytes)])
            child.setToolTip(0, f.rel_path)
            child.setTextAlignment(3, right)
            top.addChild(child)
        if len(pv.files) > _PREVIEW_FILES_SHOWN:
            more = QTreeWidgetItem([tr("save_sync.preview_more_files", extra=len(pv.files) - _PREVIEW_FILES_SHOWN)])
            more.setForeground(0, muted)
            top.addChild(more)
            more.setFirstColumnSpanned(True)
        top.setExpanded(True)
    lay.addWidget(tree, 1)
    btn_ok = QPushButton(tr("proton_mgr.btn_close"))
    btn_ok.clicked.connect(dlg.accept)
    lay.addLayout(dialog_footer(btn_ok))
    dlg.exec()
    dlg.deleteLater()


class ConflictResolutionDialog(QDialog):
    """Vertical conflict-resolution dialog so long device labels never clip inside buttons."""

    def __init__(self, parent: QWidget, item: SyncPlanItem, local_line: str = "") -> None:
        super().__init__(parent)
        self.choice = ""
        self.setWindowTitle(tr("save_sync.conflict_title"))
        clamp_dialog_size(self, 580, 440, parent)
        self.setMinimumWidth(460)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        prompt = QLabel(tr("save_sync.conflict_prompt", name=item.game_name, reason=localize_sync_reason(item)))
        prompt.setWordWrap(True)
        lay.addWidget(prompt)
        if item.newer_elsewhere is not None:
            newer = QLabel(newer_elsewhere_note(item))
            newer.setWordWrap(True)
            lay.addWidget(newer)

        choose_lbl = QLabel(tr("save_sync.conflict_choose"))
        choose_lbl.setObjectName("MutedText")
        lay.addWidget(choose_lbl)

        heads: list[Any] = list(item.heads)
        for head in heads:
            label = (
                tr(
                    "save_sync.conflict_use_version",
                    device=head.device_label or "?",
                    date=format_version_date(head.created_at),
                )
                if (len(heads) > 1 or head.device_label)
                else tr("save_sync.conflict_use_remote")
            )
            btn = QPushButton(label)
            btn.clicked.connect(lambda _checked=False, rid=head.rev_id: self._pick(f"PULL:{rid}"))
            lay.addWidget(btn)
            detail = QLabel(describe_shared_versions((head,)))
            detail.setObjectName("MutedText")
            detail.setWordWrap(True)
            detail.setContentsMargins(12, 0, 0, 4)
            lay.addWidget(detail)

        btn_push = QPushButton(tr("save_sync.conflict_keep_local"))
        btn_push.clicked.connect(lambda _checked=False: self._pick("PUSH_RESOLVE"))
        lay.addWidget(btn_push)
        local_detail = QLabel(local_line or local_saves_line(item))
        local_detail.setObjectName("MutedText")
        local_detail.setWordWrap(True)
        local_detail.setContentsMargins(12, 0, 0, 4)
        lay.addWidget(local_detail)

        lay.addStretch(1)
        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_skip = QPushButton(tr("save_sync.conflict_skip"))
        btn_skip.setDefault(True)
        btn_skip.clicked.connect(self.reject)
        foot.addWidget(btn_skip)
        lay.addLayout(foot)
        self.adjustSize()

    def _pick(self, val: str) -> None:
        self.choice = val
        self.accept()


def ask_conflict_choice(parent: QWidget, item: SyncPlanItem, local_line: str = "") -> str:
    """Show conflict resolution dialog; returns ``"PUSH_RESOLVE"``, ``"PULL:<rev_id>"``, or ``""``."""
    box = ConflictResolutionDialog(parent, item, local_line=local_line)
    box.exec()
    result = box.choice
    box.deleteLater()
    return result


def confirm_sync_game(
    item: SyncPlanItem,
    *,
    sending: bool,
    local_device: str,
    peer_running: Mapping[str, str],
    confirm: Callable[[str], bool],
    running_prefixes_fn: Callable[[tuple[Path, ...]], set[Path]] = running_game_prefixes,
) -> tuple[bool, bool]:
    """Return whether to sync and whether the local game was already confirmed open."""
    peer_device = peer_running.get(item.slug)
    if not sending and peer_device is not None:
        if not confirm(tr("lan_sync.peer_running", name=item.game_name, device=peer_device)):
            return False, False
    if running_prefixes_fn((item.prefix_dir,)):
        accepted = confirm(tr("save_sync.local_running", name=item.game_name, device=local_device))
        return accepted, accepted
    return True, False
