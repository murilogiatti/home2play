""""Remove everything home2play added": one checkbox per part, games and saves never included."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import remove_all as ra
from ..i18n import tr
from ..ui_cards import clamp_dialog_size
from ..ui_kit import WrapCheckBox, chip, label


def _part_label(part: ra.RemovalPart) -> str:
    if part.key == ra.RUNTIMES:
        return tr("remove_all.part_runtimes", count=len(part.paths))
    if part.key == ra.APP_DATA:
        return tr("remove_all.part_app_data")
    if part.key == ra.SYSTEM_CHANGES:
        return tr("remove_all.part_system_changes")
    return part.key


def _short_part_label(part: ra.RemovalPart) -> str:
    if part.key == ra.RUNTIMES:
        return tr("remove_all.summary_runtimes", count=len(part.paths))
    if part.key == ra.APP_DATA:
        return tr("remove_all.summary_app_data")
    if part.key == ra.SYSTEM_CHANGES:
        return tr("remove_all.summary_system_changes")
    return part.key


class RemoveAllDialog(QDialog):
    def __init__(self, parts: list[ra.RemovalPart], games: int, kept: list[str], parent: QWidget | None = None):
        super().__init__(parent)
        self._games = games
        self._kept = kept
        self.setWindowTitle(tr("remove_all.title"))
        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        heading = label(tr("remove_all.heading"), "H2", wrap=True)
        lay.addWidget(heading)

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

        body = QWidget()
        body_lay = QVBoxLayout(body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        self._boxes: list[tuple[WrapCheckBox, ra.RemovalPart]] = []
        for part in parts:
            box = WrapCheckBox(_part_label(part))
            box.setChecked(part.default_on)
            if part.paths:
                box.setToolTip("\n".join(str(p) for p in part.paths))
            body_lay.addWidget(box)
            self._boxes.append((box, part))
        if kept:
            note = QLabel(tr("remove_all.kept", files="\n".join(kept)))
            note.setObjectName("MutedText")
            note.setWordWrap(True)
            body_lay.addWidget(note)
        body_lay.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        lay.addWidget(scroll, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        cancel = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        cancel.setObjectName("primaryBtn")
        cancel.setDefault(True)
        cancel.setFocus()
        self._ok = buttons.addButton(tr("remove_all.btn_confirm"), QDialogButtonBox.ButtonRole.DestructiveRole)
        self._ok.setObjectName("dangerBtn")
        self._ok.setAutoDefault(False)
        self._ok.clicked.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        clamp_dialog_size(self, 560, 440, parent)
        for box, _ in self._boxes:
            box.toggled.connect(self._sync)
        self._sync()

    def _sync(self) -> None:
        self._ok.setEnabled(any(box.isChecked() for box, _ in self._boxes))
        removed_parts = [_short_part_label(part) for box, part in self._boxes if box.isChecked()]
        self.removed_summary.setText(", ".join(removed_parts) if removed_parts else tr("dialog.nothing_selected"))
        kept_parts = [_short_part_label(part) for box, part in self._boxes if not box.isChecked()]
        if self._kept:
            kept_parts.extend(self._kept)
        if kept_parts:
            self.kept_summary.setText(
                tr("remove_all.summary_games_and_unchecked", games=self._games, items=", ".join(kept_parts))
            )
        else:
            self.kept_summary.setText(tr("remove_all.summary_games_kept", games=self._games))

    def chosen(self) -> list[ra.RemovalPart]:
        return [part for box, part in self._boxes if box.isChecked()]
