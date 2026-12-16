"""Small building blocks of the redesign: labels, chips, state banners, link buttons, a collapsible
section, a stepper and rounded covers. Styling lives in theme.py (object names), not here."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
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
