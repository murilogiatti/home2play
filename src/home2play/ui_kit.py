"""Small building blocks of the redesign: labels, chips, state banners, link buttons, a collapsible
section, a stepper and rounded covers. Styling lives in theme.py (object names), not here."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, QRectF, QSettings, QSize, Qt
from PySide6.QtGui import QPainter, QPainterPath, QPixmap, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedLayout,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)


class _CurrentPageLayout(QStackedLayout):
    """QStackedLayout takes the largest size hint and height-for-width of ALL pages, hidden ones too."""

    def _page(self) -> QWidget | None:
        return self.currentWidget()

    def sizeHint(self) -> QSize:  # noqa: N802
        page = self._page()
        return page.sizeHint() if page is not None else QSize(0, 0)

    def minimumSize(self) -> QSize:
        page = self._page()
        return page.minimumSizeHint() if page is not None else QSize(0, 0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        page = self._page()
        if page is None:
            return False
        lay = page.layout()
        return lay.hasHeightForWidth() if lay is not None else page.sizePolicy().hasHeightForWidth()

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        page = self._page()
        if page is None:
            return -1
        lay = page.layout()
        return lay.totalHeightForWidth(width) if lay is not None else page.heightForWidth(width)


class CurrentPageStack(QWidget):
    """Pages shown one at a time; the stack is only as big as the page on show.

    QStackedWidget reports the largest hint of all its pages, so a short page inherits the height of
    a tall one and its scroll area gets a bar over empty space.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._pages = _CurrentPageLayout(self)

    def addWidget(self, widget: QWidget) -> int:  # noqa: N802
        return self._pages.addWidget(widget)

    def currentIndex(self) -> int:  # noqa: N802
        return self._pages.currentIndex()

    def setCurrentIndex(self, index: int) -> None:  # noqa: N802
        self._pages.setCurrentIndex(index)
        self._pages.invalidate()
        self.updateGeometry()


def make_elastic(root: QWidget) -> None:
    """Let every combo box under `root` shrink with its window.

    A combo sized to its longest entry (the Qt default) refuses to be narrower than a full path or a
    long game name, which pushes the whole page wider than the screen and brings a horizontal bar.
    """
    for combo in root.findChildren(QComboBox):
        if combo.sizeAdjustPolicy() in (
            QComboBox.SizeAdjustPolicy.AdjustToContents,
            QComboBox.SizeAdjustPolicy.AdjustToContentsOnFirstShow,
        ):
            combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            combo.setMinimumContentsLength(12)


class UniformRowLayout(QLayout):
    """A row of buttons that all get the same size, wrapping onto more rows when the width is short.

    The cell is as wide as the widest button needs, then stretched so each row fills the width: the
    labels are never cut, and a menu button ("More") is no smaller than its neighbours.
    """

    def __init__(self, parent: QWidget | None = None, spacing: int = 8) -> None:
        super().__init__(parent)
        self._items: list = []
        self._gap = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item) -> None:  # noqa: N802
        widget = item.widget()
        if widget is not None:  # buttons and menu tool buttons differ in default policy: all take their whole cell
            widget.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def _shown(self) -> list:
        return [i for i in self._items if i.widget() is None or not i.widget().isHidden()]

    def _cell(self) -> QSize:
        shown = self._shown()
        if not shown:
            return QSize(0, 0)
        return QSize(max(i.sizeHint().width() for i in shown), max(i.sizeHint().height() for i in shown))

    def _columns(self, width: int, n: int, cell_w: int) -> int:
        return max(1, min(n, (width + self._gap) // (cell_w + self._gap))) if n else 1

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        m = self.contentsMargins()
        inner = width - m.left() - m.right()
        shown, cell = self._shown(), self._cell()
        if not shown:
            return m.top() + m.bottom()
        rows = -(-len(shown) // self._columns(inner, len(shown), cell.width()))
        return m.top() + m.bottom() + rows * cell.height() + (rows - 1) * self._gap

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802
        super().setGeometry(rect)
        m = self.contentsMargins()
        inner = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        shown, cell = self._shown(), self._cell()
        if not shown:
            return
        cols = self._columns(inner.width(), len(shown), cell.width())
        width = (inner.width() - (cols - 1) * self._gap) // cols
        for k, item in enumerate(shown):
            row, col = divmod(k, cols)
            item.setGeometry(QRect(
                inner.x() + col * (width + self._gap), inner.y() + row * (cell.height() + self._gap),
                width, cell.height(),
            ))

    def sizeHint(self) -> QSize:  # noqa: N802
        m = self.contentsMargins()
        shown, cell = self._shown(), self._cell()
        n = len(shown)
        return QSize(
            m.left() + m.right() + n * cell.width() + max(0, n - 1) * self._gap,
            m.top() + m.bottom() + cell.height(),
        )

    def minimumSize(self) -> QSize:  # noqa: N802
        m = self.contentsMargins()
        cell = self._cell()
        return QSize(cell.width() + m.left() + m.right(), cell.height() + m.top() + m.bottom())


class WrapCheckBox(QCheckBox):
    """A check box whose text wraps onto more lines instead of forcing the page wider.

    QCheckBox never wraps: a long sentence (common in Portuguese) sets the minimum width of the
    whole page, which then needs a horizontal scroll bar.
    """

    _GAP = 8

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._text = QLabel(self)
        self._text.setWordWrap(True)
        self._text.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        policy = QSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)  # Minimum (the default) would make the full sentence the least width
        self.setSizePolicy(policy)
        self.setText(text)

    def setText(self, text: str) -> None:  # noqa: N802
        self._text.setText(text.replace("&", "&&"))  # shown as typed: no mnemonic
        self.setAccessibleName(text.replace("&", ""))
        self.updateGeometry()
        self._place()

    def text(self) -> str:
        return self._text.text()

    def _indicator(self) -> QSize:
        base = QCheckBox.sizeHint(self)  # no text of its own: just the box and its padding
        return QSize(base.width() + self._GAP, base.height())

    def _place(self) -> None:
        left = self._indicator().width()
        self._text.setGeometry(left, 0, max(1, self.width() - left), self.height())

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._place()

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802
        box = self._indicator()
        return max(box.height(), self._text.heightForWidth(max(1, width - box.width())))

    def sizeHint(self) -> QSize:  # noqa: N802
        box = self._indicator()
        width = box.width() + self._text.sizeHint().width()
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        box = self._indicator()
        width = box.width() + min(self._text.minimumSizeHint().width(), 160)
        return QSize(width, self.heightForWidth(width))


class FitScrollArea(QScrollArea):
    """A scroll area whose page shrinks to the visible height whenever its minimum fits.

    With height-for-width layouts (wrapping buttons, labels) QScrollArea sizes the page by its
    preferred height, so it shows a bar for a few pixels the page could do without.
    """

    def __init__(self) -> None:
        super().__init__()
        self._fitting = False

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        handled = super().eventFilter(obj, event)
        if obj is self.widget() and event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            self._fit()
        return handled

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._fit()

    def _fit(self) -> None:
        page = self.widget()
        if page is None or self._fitting:
            return
        visible = self.viewport().height()
        # Cap the page at the visible height while its minimum fits; QScrollArea honours the maximum.
        cap = visible if page.minimumSizeHint().height() <= visible else 16_777_215
        if page.maximumHeight() != cap:
            self._fitting = True
            try:
                page.setMaximumHeight(cap)
            finally:
                self._fitting = False


class ShrinkCover(QObject):
    """Keeps a 2:3 cover label inside a panel that may be short: the cover gives up height first.

    `room` is the height the cover may take (the panel height minus what the rest of the panel
    needs); the label is scaled between `low` and `high` pixels tall and the picture follows it.
    """

    def __init__(self, panel: QWidget, cover: QLabel, rest: int, low: int = 80, high: int = 168) -> None:
        super().__init__(panel)
        self._panel, self._cover, self._rest, self._low, self._high = panel, cover, rest, low, high
        cover.setScaledContents(True)
        panel.installEventFilter(self)
        self.refit()

    def refit(self) -> None:
        height = max(self._low, min(self._high, self._panel.height() - self._rest))
        self._cover.setFixedSize(round(height * 2 / 3), height)

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Resize:
            self.refit()
        return False


class ShortTable(QTableWidget):
    """A table that asks for little height and takes the spare room through its stretch factor.

    The default hint is about 190 px even for one row, which pushes the page into a scroll bar on a
    short screen while the table sits half empty.
    """

    def sizeHint(self) -> QSize:  # noqa: N802
        hint = super().sizeHint()
        return QSize(hint.width(), min(hint.height(), self.minimumHeight() + 30))


class ScaleWithViewport(QObject):
    """Give widgets a minimum height that follows the visible height of a scroll area.

    Each rule is (widget, fraction of the viewport height, lowest, highest). On a tall screen the
    widget keeps its full size; on a short one (a Steam Deck at 150 % scale is about 530 px tall)
    it shrinks in proportion, so the page fits instead of growing a scroll bar.
    """

    def __init__(self, area: QScrollArea, rules: list[tuple[QWidget, float, int, int]]) -> None:
        super().__init__(area)
        self._area = area
        self._rules = rules
        area.viewport().installEventFilter(self)

    def refit(self) -> None:
        height = self._area.viewport().height()
        for widget, fraction, low, high in self._rules:
            widget.setMinimumHeight(max(low, min(high, round(height * fraction))))

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.Resize:
            self.refit()
        return False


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
    """A titled section whose widgets go in `body`. It is always open: nothing to click to see options."""

    def __init__(self, text: str, *, opened: bool = True) -> None:
        super().__init__()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(8)
        self.heading = QLabel(text)
        self.heading.setObjectName("SectionTitle")
        lay.addWidget(self.heading)
        self.body = QWidget()
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(8)
        lay.addWidget(self.body)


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
                side = min(self._width, max(self._min, int(total * 0.42)))  # never more than ~40 % of a narrow window
                self.setSizes([max(1, total - side - self.handleWidth()), side])

    def _remember(self, _pos: int, _index: int) -> None:
        if self.count() == 2 and self.orientation() == Qt.Orientation.Horizontal:
            width = self.sizes()[1]
            if width > 0:
                self._width = max(self._min, min(self._max, width))
                self._settings.setValue(self._key, self._width)


class DynamicColumns(QObject):
    """Distribute every visible column of a QTableWidget proportionally to its viewport width."""

    def __init__(
        self,
        table: QTableWidget,
        weights: tuple[float, ...],
        *,
        min_widths: tuple[int, ...] = (),
    ) -> None:
        super().__init__(table)
        self._table = table
        self._weights = weights
        self._min_widths = min_widths
        self._adjusting = False
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(44)
        for col in range(table.columnCount()):
            header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
        table.viewport().installEventFilter(self)

    def refit(self) -> None:
        if self._adjusting:
            return
        table = self._table
        avail = table.viewport().width()
        if avail <= 0:
            return
        visible = [c for c in range(table.columnCount()) if not table.isColumnHidden(c)]
        if not visible:
            return
        self._adjusting = True
        try:
            total_w = sum(self._weights[c] if c < len(self._weights) else 1.0 for c in visible)
            if total_w <= 0:
                return
            widths: dict[int, int] = {}
            for c in visible:
                w = self._weights[c] if c < len(self._weights) else 1.0
                floor = self._min_widths[c] if c < len(self._min_widths) else 52
                widths[c] = max(floor, int(avail * (w / total_w)))
            used = sum(widths.values())
            if used < avail:
                widths[visible[0]] += avail - used
            for c in visible:
                table.setColumnWidth(c, widths[c])
        finally:
            self._adjusting = False

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Resize:
            self.refit()
        return False


def install_dynamic_columns(
    table: QTableWidget,
    weights: tuple[float, ...],
    *,
    min_widths: tuple[int, ...] = (),
) -> DynamicColumns:
    """Attach proportional dynamic column sizing to a QTableWidget."""
    ctrl = DynamicColumns(table, weights, min_widths=min_widths)
    table._dynamic_columns = ctrl  # type: ignore[attr-defined]
    return ctrl
