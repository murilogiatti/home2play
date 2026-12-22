"""Event-driven storage meters for local libraries and transfer plans."""

from __future__ import annotations

import shutil
from pathlib import Path

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QShowEvent
from PySide6.QtWidgets import QApplication, QComboBox, QHBoxLayout, QLabel, QMenu, QToolButton, QVBoxLayout, QWidget

from .i18n import tr
from .library import Library, internal_library_root
from .ui_cards import format_size_bytes


def disk_space(path: Path) -> tuple[int, int] | None:
    try:
        # A missing removable drive must never fall back to the parent filesystem.
        if path == internal_library_root():
            while path.parent != path and not path.exists():
                path = path.parent
        usage = shutil.disk_usage(path)
        return usage.free, usage.total
    except OSError:
        return None


def free_text(free: int | None) -> str:
    if free is None:
        return tr("storage.unknown")
    return tr("storage.free", size=format_size_bytes(free, small_units=True))


def library_space(lib: Library) -> str:
    name = tr("storage.internal") if lib.internal else lib.label
    space = disk_space(lib.root)
    return f"{name} · {free_text(space[0] if space else None)}"


class CapacityMeter(QLabel):
    """Plain, accessible text with a proportional bar painted under the caption."""

    def __init__(self) -> None:
        super().__init__()
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setWordWrap(True)
        self.fraction: float | None = None
        self.warning = False

    def display(self, caption: str, fraction: float | None, *, warning: bool = False) -> None:
        self.fraction = fraction
        self.warning = warning
        self.setContentsMargins(0, 0, 0, 10 if fraction is not None else 0)
        self.setText(caption)
        self.setAccessibleName(caption)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if self.fraction is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        track = self.palette().windowText().color()
        track.setAlpha(37)
        painter.setBrush(track)
        bar = QRectF(0, self.height() - 7, self.width(), 6)
        painter.drawRoundedRect(bar, 3, 3)
        bar.setWidth(bar.width() * min(1.0, max(0.0, self.fraction)))
        dark = self.palette().window().color().lightness() < 128
        if self.warning:
            color = "#ff796c" if dark else "#be3729"
        elif self.fraction >= 0.80:
            color = "#ffc266" if dark else "#ab6200"
        else:
            color = "#47cbb3" if dark else "#087f73"
        painter.setBrush(QColor(color))
        painter.drawRoundedRect(bar, 3, 3)
        painter.end()


class StorageLabel(QWidget):
    def __init__(self, combo: QComboBox | None = None, *, compact: bool = False) -> None:
        super().__init__()
        self.combo = combo
        self.compact = compact
        if compact:
            self.setMinimumWidth(210)
        self.targets = {internal_library_root(): tr("storage.internal")}
        self.selected: Path | None = None
        line = QHBoxLayout(self)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(4)
        self.rows = QVBoxLayout()
        line.addLayout(self.rows, 1)
        self.picker = QToolButton()
        self.picker.setArrowType(Qt.ArrowType.DownArrow)
        self.picker.setAccessibleName(tr("storage.choose"))
        self.picker.setToolTip(tr("storage.choose"))
        self.picker.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.menu = QMenu(self.picker)
        self.menu.aboutToShow.connect(self._populate_menu)
        self.picker.setMenu(self.menu)
        self.picker.hide()
        line.addWidget(self.picker)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(6)
        self.meters: list[CapacityMeter] = []
        if combo is not None:
            combo.currentIndexChanged.connect(self.refresh)
        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.applicationStateChanged.connect(self._on_app_state_changed)

    def _populate_menu(self) -> None:
        self.menu.clear()
        for path, name in self.targets.items():
            space = disk_space(path)
            label = f"{name} · {free_text(space[0] if space else None)}"
            action = self.menu.addAction(label.replace("&", "&&"))
            action.setCheckable(True)
            action.setChecked(self.selected == path)
            action.triggered.connect(lambda _checked=False, p=path: self._select(p))

    def _select(self, path: Path) -> None:
        self.selected = path
        self.refresh()

    def _on_app_state_changed(self, state: Qt.ApplicationState) -> None:
        if state == Qt.ApplicationState.ApplicationActive:
            self.refresh()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.refresh()

    def refresh(self) -> None:
        if not self.isVisible():
            return
        targets = self.targets
        self.picker.setVisible(self.compact and len(targets) > 1)
        if self.compact and targets:
            if self.selected not in targets:
                self.selected = next(iter(targets))
            targets = {self.selected: targets[self.selected]}
        if self.combo is not None:
            raw = str(self.combo.currentData() or "").partition(":")[2]
            path = Path(raw) if raw else internal_library_root()
            targets = {path: targets.get(path, path.name)}
        while len(self.meters) > len(targets):
            meter = self.meters.pop()
            self.rows.removeWidget(meter)
            meter.hide()
            meter.deleteLater()
        for i, (path, name) in enumerate(targets.items()):
            if i == len(self.meters):
                self.meters.append(CapacityMeter())
                self.rows.addWidget(self.meters[-1])
            meter = self.meters[i]
            space = disk_space(path)
            free, total = space if space else (None, 0)
            text = f"{name} · {free_text(free)}"
            ratio = None
            detail = ""
            if total > 0 and free is not None:
                ratio = max(0.0, min(1.0, 1 - free / total))
                detail = tr("storage.usage", percent=round(100 * ratio), total=format_size_bytes(total))
                if not self.compact:
                    text += f" · {detail}"
            meter.display(text, ratio, warning=ratio is not None and ratio >= 0.9)
            meter.setToolTip(f"{path}\n{detail}".strip())
            meter.setAccessibleDescription(detail)
