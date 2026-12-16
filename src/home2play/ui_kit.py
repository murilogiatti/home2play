"""Small building blocks of the redesign: labels, chips, state banners, link buttons, a collapsible
section, a stepper and rounded covers. Styling lives in theme.py (object names), not here."""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSettings, Qt, Signal
from PySide6.QtGui import QPainter, QPainterPath, QPixmap, QShowEvent
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)


def label(text: str = "", name: str = "", *, wrap: bool = False) -> QLabel:
    w = QLabel(text)
    if name:
        w.setObjectName(name)
    w.setWordWrap(wrap)
    return w


def chip(text: str, kind: str = "") -> QLabel:
    """A small status pill. kind: "" (neutral), "ok", "warn" or "info"."""
    w = QLabel(text)
    w.setObjectName({"ok": "ChipOk", "warn": "ChipWarn", "info": "ChipInfo"}.get(kind, "Chip"))
    return w


def set_chip(w: QLabel, text: str, kind: str = "") -> None:
    w.setText(text)
    w.setObjectName({"ok": "ChipOk", "warn": "ChipWarn", "info": "ChipInfo"}.get(kind, "Chip"))
    w.style().unpolish(w)
    w.style().polish(w)


def link_button(text: str) -> QPushButton:
    b = QPushButton(text)
    b.setObjectName("Link")
    b.setCursor(Qt.CursorShape.PointingHandCursor)
    b.setFlat(True)
    return b


def divider() -> QFrame:
    d = QFrame()
    d.setObjectName("Divider")
    return d


class Banner(QFrame):
    """A state strip: a title, an optional line under it and room for one action on the right."""

    def __init__(self, title: str = "", text: str = "", kind: str = "ok") -> None:
        super().__init__()
        self.setObjectName("BannerWarn" if kind == "warn" else "BannerOk")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 14, 20, 14)
        col = QVBoxLayout()
        col.setSpacing(2)
        self.title = label(title, "H2")
        self.text = label(text, "Sub", wrap=True)
        col.addWidget(self.title)
        col.addWidget(self.text)
        lay.addLayout(col, 1)
        self.action_row = QHBoxLayout()
        lay.addLayout(self.action_row)

    def set_state(self, title: str, text: str, kind: str) -> None:
        self.title.setText(title)
        self.text.setText(text)
        self.setObjectName("BannerWarn" if kind == "warn" else "BannerOk")
        self.style().unpolish(self)
        self.style().polish(self)


class Collapsible(QWidget):
    """A "More options" row that shows or hides the widgets put in `body`. Closed by default."""

    def __init__(self, text: str, *, opened: bool = False) -> None:
        super().__init__()
        self._text = text
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.toggle = QToolButton()
        self.toggle.setObjectName("Link")
        self.toggle.setCheckable(True)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        lay.addWidget(self.toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(8)
        lay.addWidget(self.body)
        self.toggle.toggled.connect(self._apply)
        self.toggle.setChecked(opened)
        self._apply(opened)

    def _apply(self, opened: bool) -> None:
        self.toggle.setText(f"{self._text}  {'▾' if opened else '▸'}")
        self.body.setVisible(opened)
        self.toggle.setAccessibleName(self._text)


def stepper(labels: tuple[str, ...], active: int) -> QHBoxLayout:
    h = QHBoxLayout()
    h.setSpacing(8)
    for i, text in enumerate(labels):
        n = label(str(i + 1), "StepNumOn" if i == active else "StepNum")
        n.setFixedSize(26, 26)
        n.setAlignment(Qt.AlignmentFlag.AlignCenter)
        h.addWidget(n)
        h.addWidget(label(text, "H2" if i == active else "Sub"))
        if i < len(labels) - 1:
            h.addWidget(label("›", "Sub"))
    h.addStretch(1)
    return h


def rounded(pix: QPixmap, w: int, h: int, radius: int = 10) -> QPixmap:
    """`pix` cropped to w x h with rounded corners, drawn at 2x so it stays sharp on HiDPI screens."""
    scaled = pix.scaled(
        w * 2, h * 2, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation
    )
    out = QPixmap(w * 2, h * 2)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(QRectF(0, 0, w * 2, h * 2), radius * 2, radius * 2)
    p.setClipPath(path)
    p.drawPixmap((w * 2 - scaled.width()) // 2, (h * 2 - scaled.height()) // 2, scaled)
    p.end()
    out.setDevicePixelRatio(2.0)
    return out


class SideSplitter(QSplitter):
    """A main area and a side column separated by a handle the user can drag; the column keeps its width
    when the window is resized and the width is remembered in the settings."""

    def __init__(self, settings: QSettings, key: str, default: int, minimum: int, maximum: int) -> None:
        super().__init__(Qt.Orientation.Horizontal)
        self.setObjectName("SideSplitter")
        self.setChildrenCollapsible(False)
        self.setHandleWidth(14)
        self._settings = settings
        self._key = key
        self._min, self._max = minimum, maximum
        try:
            stored = int(str(settings.value(key, default)))
        except (TypeError, ValueError):
            stored = default
        self._width = max(minimum, min(maximum, stored))
        self._placed = False
        self.splitterMoved.connect(self._remember)

    def add_main(self, widget: QWidget) -> None:
        self.insertWidget(0, widget)
        self.setStretchFactor(0, 1)

    def add_side(self, widget: QWidget) -> None:
        widget.setMinimumWidth(self._min)
        widget.setMaximumWidth(self._max)
        self.insertWidget(1, widget)
        self.setStretchFactor(1, 0)

    def set_stacked(self, stacked: bool) -> None:
        """Narrow windows: the side column goes under the main area at full width."""
        if stacked == (self.orientation() == Qt.Orientation.Vertical):
            return
        side = self.widget(1)
        if side is not None:
            side.setMinimumWidth(0 if stacked else self._min)
            side.setMaximumWidth(16777215 if stacked else self._max)
        self.setOrientation(Qt.Orientation.Vertical if stacked else Qt.Orientation.Horizontal)
        self.setStretchFactor(0, 1)
        self.setStretchFactor(1, 0 if not stacked else 1)
        if not stacked:
            self._place()

    def side_width(self) -> int:
        return self._width

    def set_side_width(self, width: int) -> None:
        self._width = max(self._min, min(self._max, int(width)))
        self._settings.setValue(self._key, self._width)
        self._place()

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802
        super().showEvent(event)
        if not self._placed:
            self._placed = True
            self._place()

    def _place(self) -> None:
        if self.count() == 2 and self.orientation() == Qt.Orientation.Horizontal:
            total = self.width()
            if total > 0:
                self.setSizes([max(1, total - self._width - self.handleWidth()), self._width])

    def _remember(self, _pos: int, _index: int) -> None:
        if self.count() == 2 and self.orientation() == Qt.Orientation.Horizontal:
            width = self.sizes()[1]
            if width > 0:
                self._width = max(self._min, min(self._max, width))
                self._settings.setValue(self._key, self._width)


class ZoomControl(QWidget):
    """A small  -  slider  +  control (percent). Stores its value in the settings and emits valueChanged."""

    valueChanged = Signal(int)

    def __init__(self, settings: QSettings, key: str, name: str, *, low: int = 70, high: int = 150, step: int = 10,
                 default: int = 100, smaller: str = "", larger: str = "") -> None:
        super().__init__()
        self.setObjectName("ZoomControl")
        self._settings = settings
        self._key = key
        self._step = step
        try:
            stored = int(str(settings.value(key, default)))
        except (TypeError, ValueError):
            stored = default
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(low, high)
        self.slider.setSingleStep(step)
        self.slider.setPageStep(step)
        self.slider.setFixedWidth(110)
        self.slider.setValue(max(low, min(high, stored)))
        self.slider.setToolTip(name)
        self.slider.setAccessibleName(name)
        self.setAccessibleName(name)
        self.btn_smaller = QToolButton()
        self.btn_smaller.setText("\u2212")
        self.btn_smaller.setObjectName("ZoomBtn")
        self.btn_smaller.setToolTip(smaller or name)
        self.btn_smaller.setAccessibleName(smaller or name)
        self.btn_larger = QToolButton()
        self.btn_larger.setText("+")
        self.btn_larger.setObjectName("ZoomBtn")
        self.btn_larger.setToolTip(larger or name)
        self.btn_larger.setAccessibleName(larger or name)
        self.btn_smaller.clicked.connect(lambda: self.slider.setValue(self.slider.value() - self._step))
        self.btn_larger.clicked.connect(lambda: self.slider.setValue(self.slider.value() + self._step))
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(4)
        lay.addWidget(self.btn_smaller)
        lay.addWidget(self.slider)
        lay.addWidget(self.btn_larger)
        self.slider.valueChanged.connect(self._changed)

    def value(self) -> int:
        return int(self.slider.value())

    def _changed(self, value: int) -> None:
        self._settings.setValue(self._key, int(value))
        self.valueChanged.emit(int(value))
