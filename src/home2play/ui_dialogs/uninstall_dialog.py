"""Uninstall dialog: one checkbox per thing the game left on disk, with the space it frees."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QGridLayout,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import uninstall as un
from ..i18n import tr
from ..ui_cards import clamp_dialog_size, format_size_bytes
from ..ui_kit import WrapCheckBox, chip, label


def _item_label(item_id: str) -> str:
    return {
        un.SHORTCUTS: tr("uninstall.item_shortcuts"),
        un.GAME_FILES: tr("uninstall.item_game_files"),
        un.SAVES: tr("uninstall.item_saves"),
        un.PREFIX: tr("uninstall.item_prefix"),
        un.STEAM: tr("uninstall.item_steam"),
        un.ICONS: tr("uninstall.item_icons"),
        un.OPTISCALER: tr("uninstall.item_optiscaler"),
        un.CACHE: tr("uninstall.item_cache"),
        un.LOGS: tr("uninstall.item_logs"),
    }.get(item_id, item_id)


def _short_item_label(item_id: str) -> str:
    return {
        un.SHORTCUTS: tr("uninstall.short_shortcuts"),
        un.GAME_FILES: tr("uninstall.short_game_files"),
        un.PREFIX: tr("uninstall.short_prefix"),
        un.STEAM: tr("uninstall.short_steam"),
        un.ICONS: tr("uninstall.short_icons"),
        un.OPTISCALER: tr("uninstall.short_optiscaler"),
        un.CACHE: tr("uninstall.short_cache"),
        un.LOGS: tr("uninstall.short_logs"),
    }.get(item_id, item_id)


def _reason_text(reason: str) -> str:
    return {
        un.REASON_REQUIRED: tr("uninstall.reason_required"),
        un.REASON_SHARED_PREFIX: tr("uninstall.reason_shared_prefix"),
        un.REASON_OUTSIDE_ROOTS: tr("uninstall.reason_outside_roots"),
        un.REASON_SYMLINK: tr("uninstall.reason_symlink"),
        un.REASON_PROTECTED: tr("uninstall.reason_protected"),
    }.get(reason, reason)


class UninstallDialog(QDialog):
    """Pick what to remove from an UninstallPlan; the total updates as boxes change."""

    def __init__(self, plan: un.UninstallPlan, also_steam: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.plan = plan
        self._also_steam = also_steam
        if plan.leftovers:
            self.setWindowTitle(tr("uninstall.leftovers_title", name=plan.game.name))
            heading_text = tr("uninstall.leftovers_heading", name=plan.game.name)
            action_text = tr("uninstall.btn_remove_leftovers")
        else:
            self.setWindowTitle(tr("uninstall.title", name=plan.game.name))
            heading_text = tr("uninstall.heading", name=plan.game.name)
            action_text = tr("uninstall.btn_remove_game")
        lay = QVBoxLayout(self)
        lay.setSpacing(10)
        lay.addWidget(label(heading_text, "H2", wrap=True))
        if also_steam:
            lay.addWidget(label(tr("uninstall.also_steam_note"), "Sub", wrap=True))

        self.removed_frame = QFrame()
        self.removed_frame.setObjectName("Card")
        removed_lay = QVBoxLayout(self.removed_frame)
        removed_lay.setContentsMargins(14, 10, 14, 10)
        removed_lay.setSpacing(3)
        removed_lay.addWidget(label(tr("dialog.will_remove"), "Small"))
        self.removed_summary = label("", wrap=True)
        removed_lay.addWidget(self.removed_summary)
        lay.addWidget(self.removed_frame)

        self.kept_frame = QFrame()
        self.kept_frame.setObjectName("BannerOk")
        kept_lay = QVBoxLayout(self.kept_frame)
        kept_lay.setContentsMargins(14, 10, 14, 10)
        kept_lay.setSpacing(3)
        self.kept_tag = chip(tr("dialog.will_kept"), "ok")
        kept_lay.addWidget(self.kept_tag, 0, Qt.AlignmentFlag.AlignLeft)
        self.kept_summary = label("", wrap=True)
        kept_lay.addWidget(self.kept_summary)
        lay.addWidget(self.kept_frame)

        grid_host = QWidget()
        grid = QGridLayout(grid_host)
        grid.setContentsMargins(0, 0, 0, 0)
        self.boxes: dict[str, QCheckBox] = {}
        for row, item in enumerate(plan.items):
            box = WrapCheckBox(_item_label(item.id))
            box.setChecked(item.checked)
            box.setToolTip("\n".join(str(p) for p in item.paths))
            if item.locked:
                box.setEnabled(False)
            box.toggled.connect(self._refresh)
            self.boxes[item.id] = box
            grid.addWidget(box, row, 0)
            if plan.leftovers:
                location = QLabel("\n".join(str(path) for path in item.paths))
                location.setWordWrap(True)
                location.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                grid.addWidget(location, row, 3)
            size = QLabel(format_size_bytes(item.size_bytes) if item.size_bytes else "")
            grid.addWidget(size, row, 1)
            if item.reason:
                why = QLabel(_reason_text(item.reason))
                why.setWordWrap(True)
                why.setEnabled(False)
                grid.addWidget(why, row, 2)
        grid.setColumnStretch(3 if plan.leftovers else 2, 1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(grid_host)
        lay.addWidget(scroll, 1)

        self.total_label = label("", "MutedText")
        lay.addWidget(self.total_label)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.btn_uninstall = buttons.addButton(
            action_text,
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.btn_uninstall.setObjectName("dangerBtn")
        self.btn_uninstall.setAutoDefault(False)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setObjectName("primaryBtn")
        cancel.setDefault(True)
        cancel.setFocus()
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        clamp_dialog_size(self, 620, 460, parent)
        self._refresh()

    def selected_ids(self) -> set[str]:
        return {i for i, box in self.boxes.items() if box.isChecked() and box.isEnabled()}

    def _update_summary(self, chosen: set[str]) -> None:
        removed_parts: list[str] = []
        for item in self.plan.items:
            if item.id == un.SAVES or item.id not in chosen:
                continue
            name = _short_item_label(item.id)
            removed_parts.append(f"{name} ({format_size_bytes(item.size_bytes)})" if item.size_bytes else name)
        if self._also_steam and un.STEAM not in chosen:
            removed_parts.append(_short_item_label(un.STEAM))
        self.removed_summary.setText(", ".join(removed_parts) if removed_parts else tr("dialog.nothing_selected"))

        kept_items = [
            _short_item_label(item.id)
            for item in self.plan.items
            if item.id != un.SAVES and item.id not in chosen
        ]
        removing_data = un.GAME_FILES in chosen or un.PREFIX in chosen
        saves_box = self.boxes.get(un.SAVES)
        if not removing_data:
            saves_text = tr("uninstall.kept_saves_safe")
            banner_name = "BannerOk"
        elif saves_box is not None and saves_box.isChecked():
            saves_text = tr("uninstall.kept_saves_backed_up")
            banner_name = "BannerOk"
        else:
            saves_text = tr("uninstall.kept_saves_no_backup")
            banner_name = "BannerWarn"
        if self.kept_frame.objectName() != banner_name:
            self.kept_frame.setObjectName(banner_name)
            self.kept_frame.style().unpolish(self.kept_frame)
            self.kept_frame.style().polish(self.kept_frame)
        if kept_items:
            self.kept_summary.setText(tr("uninstall.kept_with_items", items=", ".join(kept_items), saves=saves_text))
        else:
            self.kept_summary.setText(saves_text)

    def _refresh(self) -> None:
        for item in self.plan.items:
            if item.locked:
                continue
            if item.id == un.SAVES:
                self.boxes[item.id].setEnabled(
                    any(self.boxes[key].isChecked() for key in (un.PREFIX, un.GAME_FILES) if key in self.boxes)
                )
                continue
            parent = item.covered_by or item.requires
            if not parent or parent not in self.boxes:
                continue
            parent_on = self.boxes[parent].isChecked()
            # Covered items go with their parent; dependent ones only make sense with it.
            self.boxes[item.id].setEnabled(not parent_on if item.covered_by else parent_on)
        chosen = self.selected_ids()
        if self.plan.leftovers:
            self.btn_uninstall.setEnabled(bool(chosen))
        freed = self.plan.freed_bytes(chosen)
        self.total_label.setText(tr("uninstall.total", size=format_size_bytes(freed)))
        self._update_summary(chosen)


def ask_uninstall(parent: QWidget | None, plan: un.UninstallPlan, also_steam: bool = False) -> set[str] | None:
    """Show the dialog; return the chosen item ids, or None when cancelled."""
    dlg = UninstallDialog(plan, also_steam=also_steam, parent=parent)
    try:
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.selected_ids()
    finally:
        dlg.deleteLater()
