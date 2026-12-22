"""Left navigation bar. The hidden QTabBar stays the model (index, labels, enabled state), so the
keyboard cycling, the update badge and the tests keep using it; these buttons only mirror it."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QButtonGroup, QFrame, QHBoxLayout, QLabel, QPushButton, QTabBar, QVBoxLayout

ICON_PX = 20
LOGO_PX = 36


def _paint(draw: Callable[[QPainter], None], color: QColor) -> QPixmap:
    pm = QPixmap(ICON_PX * 2, ICON_PX * 2)  # drawn at 2x so it stays sharp on HiDPI screens
    pm.setDevicePixelRatio(2.0)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    pen = QPen(color, 1.8)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    draw(painter)
    painter.end()
    return pm


def _library(p: QPainter) -> None:
    for x in (3.0, 11.0):
        for y in (3.0, 11.0):
            p.drawRoundedRect(QRectF(x, y, 6, 6), 1.8, 1.8)


def _install(p: QPainter) -> None:
    p.drawEllipse(QRectF(2.5, 2.5, 15, 15))
    p.drawLine(QPointF(10, 6.5), QPointF(10, 13.5))
    p.drawLine(QPointF(6.5, 10), QPointF(13.5, 10))


def _saves(p: QPainter) -> None:  # a shield: the saves are protected
    path = QPainterPath()
    path.moveTo(10, 2.5)
    path.lineTo(16.5, 5)
    path.lineTo(16.5, 10)
    path.cubicTo(16.5, 13.5, 13.5, 16, 10, 17.5)
    path.cubicTo(6.5, 16, 3.5, 13.5, 3.5, 10)
    path.lineTo(3.5, 5)
    path.closeSubpath()
    p.drawPath(path)
    p.drawPolyline([QPointF(7, 10), QPointF(9.2, 12.2), QPointF(13, 8)])


def _sync(p: QPainter) -> None:
    p.drawPolyline([QPointF(3, 6), QPointF(17, 6), QPointF(13, 2)])
    p.drawPolyline([QPointF(17, 14), QPointF(3, 14), QPointF(7, 18)])


def _cleanup(p: QPainter) -> None:
    p.drawLine(QPointF(16, 2), QPointF(10, 9))
    p.drawPolyline([QPointF(8, 7), QPointF(13, 11), QPointF(10, 18),
                    QPointF(2, 12), QPointF(8, 7)])
    p.drawLine(QPointF(6, 15), QPointF(8, 13))


def _settings(p: QPainter) -> None:  # three sliders
    for y, knob in ((5.0, 7.0), (10.0, 13.0), (15.0, 8.5)):
        p.drawLine(QPointF(3, y), QPointF(17, y))
        p.drawEllipse(QPointF(knob, y), 2.0, 2.0)


_DRAWERS: tuple[Callable[[QPainter], None], ...] = (
    _library, _install, _saves, _sync, _cleanup, _settings,
)


def nav_icon(index: int, normal: QColor) -> QIcon:
    icon = QIcon()
    draw = _DRAWERS[index % len(_DRAWERS)]
    icon.addPixmap(_paint(draw, normal), QIcon.Mode.Normal, QIcon.State.Off)
    icon.addPixmap(_paint(draw, QColor("#ffffff")), QIcon.Mode.Normal, QIcon.State.On)
    return icon


class NavSidebar(QFrame):
    """Brand + one button per tab of `tabs`, kept in step with it in both directions."""

    def __init__(self, tabs: QTabBar, brand: str, version: str, logo: QPixmap | None = None) -> None:
        super().__init__()
        self.setObjectName("Sidebar")
        self.setFixedWidth(208)
        self._tabs = tabs
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 18, 12, 14)
        layout.setSpacing(4)
        title = QLabel(brand)
        title.setObjectName("SidebarBrand")
        caption = QLabel(version)
        caption.setObjectName("MutedText")
        header = QHBoxLayout()
        header.setSpacing(10)
        if logo is not None and not logo.isNull():
            mark = QLabel()
            mark.setFixedSize(LOGO_PX, LOGO_PX)
            size = LOGO_PX * 2
            mark.setPixmap(
                logo.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            )
            mark.setScaledContents(True)  # drawn at 2x so it stays sharp on HiDPI screens
            mark.setAccessibleName(brand)
            header.addWidget(mark)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(title)
        names.addWidget(caption)
        header.addLayout(names, 1)
        layout.addLayout(header)
        layout.addSpacing(16)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: list[QPushButton] = []
        for idx in range(tabs.count()):
            button = QPushButton(tabs.tabText(idx))
            button.setObjectName("NavItem")
            button.setCheckable(True)
            button.setIcon(nav_icon(idx, self.palette().windowText().color()))
            button.setIconSize(QSize(ICON_PX, ICON_PX))
            button.setAccessibleName(tabs.accessibleTabName(idx) or tabs.tabText(idx))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self._group.addButton(button, idx)
            self._buttons.append(button)
            layout.addWidget(button)
        layout.addStretch(1)
        self._group.idClicked.connect(self._on_clicked)
        tabs.currentChanged.connect(self.sync)
        tabs.installEventFilter(self)  # the model is disabled while a background operation runs
        self.sync()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange:
            color = self.palette().windowText().color()
            for idx, button in enumerate(getattr(self, "_buttons", ())):
                button.setIcon(nav_icon(idx, color))

    def _on_clicked(self, idx: int) -> None:
        if self._tabs.isEnabled():
            self._tabs.setCurrentIndex(idx)
        self.sync()  # a refused click puts the highlight back on the current page

    def sync(self, *_args: object) -> None:
        """Mirror the model: highlight, labels (the update badge changes one) and enabled state."""
        enabled = self._tabs.isEnabled()
        for idx, button in enumerate(self._buttons):
            button.setChecked(idx == self._tabs.currentIndex())
            button.setText(self._tabs.tabText(idx))
            button.setEnabled(enabled)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt name
        if obj is self._tabs and event.type() in (QEvent.Type.EnabledChange, QEvent.Type.ToolTipChange):
            self.sync()
        return False
