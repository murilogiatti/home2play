"""Library cover grid: the same games as the table, as Steam-style covers (easier on a handheld).

Virtualized via QListView + QAbstractListModel so libraries with 1,000+ games stay instant:
only visible covers are resolved and scaled, off the UI thread (QImage in a worker thread,
converted to QPixmap on the GUI thread) into a bounded LRU cache.
"""

from __future__ import annotations

import random
import zlib
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QModelIndex,
    QObject,
    QPersistentModelIndex,
    QRect,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QImage,
    QImageIOHandler,
    QImageReader,
    QLinearGradient,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import QAbstractItemView, QListView

from .memory import CachePressure, memory_stalls, physical_memory
from .theme import GRADIENT_PAPERS, contrast_ratio

if TYPE_CHECKING:
    from .steam_paths import SteamPaths
    from .ui import MainWindow

COVER = QSize(180, 270)  # decoded size: sharp up to the largest zoom (Steam's 600x900 capsule ratio)
BASE_COVER = QSize(120, 180)  # what 100 % shows
VIEW_KEY = "library/view"
_KEY_ROLE = Qt.ItemDataRole.UserRole + 1  # same role the table uses for the row key
_MAX_PIXMAP_CACHE = 112  # the same memory as 256 tiles of 120 x 180
# Every entry is a COVER-sized tile. Keep one LRU for file keys and temporary name tiles.
_TILE_BYTES = COVER.width() * COVER.height() * 4
_CACHE_BYTES = _MAX_PIXMAP_CACHE * _TILE_BYTES
_MAX_PENDING = 64
_cache: OrderedDict[str | tuple[str, int], QPixmap] = OrderedDict()
_pressure = CachePressure()
_COVER_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="deckinstall-cover")


def cover_path(kind: str, obj: object, paths: SteamPaths | None, key: str = "") -> Path | None:
    """A portrait cover already on disk for this Library row, if any."""
    from .library_art import cover_file_id, covers_dir

    candidates: list[Path] = []
    if key and kind in ("standalone", "external"):  # fetched from SteamGridDB by the Library
        own = covers_dir() / str(cover_file_id(key))
        candidates += [own.with_name(own.name + "p.jpg"), own.with_name(own.name + "p.png")]
    if paths is not None:
        appid_u32 = getattr(obj, "appid_u32", None) if kind == "steam" else None
        if isinstance(appid_u32, int):
            candidates += [paths.grid_dir / f"{appid_u32}p.jpg", paths.grid_dir / f"{appid_u32}p.png"]
        steam_appid = getattr(obj, "steam_appid", None)
        if isinstance(steam_appid, int) and steam_appid > 0:
            cache = paths.steam_root / "appcache" / "librarycache"
            candidates += [
                cache / str(steam_appid) / "library_600x900.jpg",
                cache / f"{steam_appid}_library_600x900.jpg",
            ]
    for path in candidates:
        if path.is_file() and not path.is_symlink():
            return path
    return None


def empty_state_art(dpr: float = 1.0, *, faded: bool = False) -> QPixmap:
    """Three fanned gradient covers, for the empty and no-results states of the Library."""
    size = QSize(180, 120)
    pix = QPixmap(size * dpr)
    pix.setDevicePixelRatio(dpr)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setOpacity(0.45 if faded else 1.0)
    w, h = 56, 84
    for angle, dx, paper in ((-12, -38, 0), (12, 38, 12), (0, 0, 9)):  # Flame, Contours, Nighttime on top
        painter.save()
        painter.translate(size.width() / 2 + dx, size.height() / 2 + 6)
        painter.rotate(angle)
        gradient = QLinearGradient(0, -h / 2, 0, h / 2)
        stops = GRADIENT_PAPERS[paper]
        for i, color in enumerate(stops):
            gradient.setColorAt(i / (len(stops) - 1), QColor(color))
        painter.setPen(QColor(0, 0, 0, 40))
        painter.setBrush(gradient)
        painter.drawRoundedRect(-w // 2, -h // 2, w, h, 6, 6)
        painter.restore()
    painter.end()
    return pix


_NOISE_PIXMAPS: dict[tuple[int, int], QPixmap] = {}


def _noise_overlay(size: QSize) -> QPixmap:
    key = (size.width(), size.height())
    cached = _NOISE_PIXMAPS.get(key)
    if cached is not None:
        return cached
    pix = QPixmap(size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    rnd = random.Random(0x483250)  # fixed dither pattern generated once per cover size
    light, dark = QColor(255, 255, 255, 22), QColor(0, 0, 0, 22)
    for y in range(0, size.height(), 2):
        for x in range(0, size.width(), 2):
            if rnd.random() < 0.10:
                painter.fillRect(x, y, 2, 2, light if rnd.random() < 0.5 else dark)
    painter.end()
    _NOISE_PIXMAPS[key] = pix
    return pix


def _initials_tile(name: str) -> QPixmap:
    """Cover for a game without artwork: one of the gradient papers (always the same for a name),
    a 2 px dither, the initials on the top color in white or black, whichever reads better."""
    cached = _cache.get(name)
    if cached is not None:
        _cache.move_to_end(name)
        return cached
    seed = zlib.crc32(name.encode("utf-8"))
    stops = GRADIENT_PAPERS[seed % len(GRADIENT_PAPERS)]
    pix = QPixmap(COVER)
    painter = QPainter(pix)
    gradient = QLinearGradient(0, 0, 0, COVER.height())
    for i, color in enumerate(stops):
        gradient.setColorAt(i / (len(stops) - 1), QColor(color))
    painter.fillRect(pix.rect(), gradient)
    painter.drawPixmap(0, 0, _noise_overlay(COVER))
    painter.setPen(QColor(0, 0, 0, 40))  # keeps the pale end of a paper apart from a light page
    painter.drawRect(pix.rect().adjusted(0, 0, -1, -1))
    top = QColor(stops[0])
    white, black = QColor("#ffffff"), QColor("#111111")
    painter.setPen(white if contrast_ratio(top, white) >= contrast_ratio(top, black) else black)
    font = QFont()
    font.setPixelSize(round(40 * COVER.width() / BASE_COVER.width()))
    font.setBold(True)
    painter.setFont(font)
    words = [w for w in name.replace("★", "").split() if w[:1].isalnum()]
    text = "".join(w[0] for w in words[:2]).upper() or "?"
    painter.drawText(pix.rect().adjusted(18, 12, -12, 0), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, text)
    painter.end()
    _cache_put(name, pix)
    return pix


def _trim_cache(limit: int) -> None:
    while len(_cache) > limit:
        _cache.popitem(last=False)


def _cache_put(key: str | tuple[str, int], pix: QPixmap) -> None:
    if pix.isNull():
        return
    _cache[key] = pix
    _cache.move_to_end(key)
    budget = _CACHE_BYTES // 4 if _pressure.reduced else _CACHE_BYTES
    _trim_cache(budget // _TILE_BYTES)


def trim_idle_covers() -> None:
    """Keep the most recent few screens on hide or confirmed game start."""
    _trim_cache(_MAX_PIXMAP_CACHE // 4)


def check_cache_pressure() -> None:
    """Called on the GUI thread by the existing five-second maintenance timer."""
    if _cache and _pressure.update(physical_memory(), memory_stalls()):
        trim_idle_covers()


def _load_scaled_image(path: Path) -> tuple[tuple[str, int], QImage] | None:
    """Thread-safe cover decode + scale into a QImage (called on background pool)."""
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None
    reader = QImageReader(str(path))
    size = reader.size()
    if size.isValid() and not size.isEmpty():
        # Crop extreme aspect ratios before scaling: a very thin strip must never
        # expand to a multi-gigabyte intermediate. Qt falls back to clipping in RAM.
        w, h = size.width(), size.height()
        if w > 2 * h or h > 3 * w:
            cw, ch = min(w, max(1, h * 2 // 3)), min(h, max(1, w * 3 // 2))
            reader.setClipRect(QRect((w - cw) // 2, (h - ch) // 2, cw, ch))
            size = QSize(cw, ch)
        options = QImageIOHandler.ImageOption
        can_clip = not reader.clipRect().isValid() or reader.supportsOption(options.ClipRect)
        if can_clip and reader.supportsOption(options.ScaledSize) and size.width() > COVER.width():
            reader.setScaledSize(size.scaled(COVER, Qt.AspectRatioMode.KeepAspectRatioByExpanding))
    image = reader.read()
    if image.isNull():
        return None
    if image.size() != COVER:
        image = image.scaled(
            COVER, Qt.AspectRatioMode.KeepAspectRatioByExpanding, Qt.TransformationMode.SmoothTransformation,
        )
    if image.size() != COVER:
        x = (image.width() - COVER.width()) // 2
        y = (image.height() - COVER.height()) // 2
        image = image.copy(x, y, COVER.width(), COVER.height())
    if image.depth() > 32:
        image = image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    return (str(path), mtime), image


@dataclass(frozen=True)
class _GridEntry:
    key: str
    name: str
    tooltip: str
    kind: str
    obj: object


class _GridItemProxy:
    """Minimal compatibility shim for callers/tests inspecting grid.item(row)."""

    def __init__(self, entry: _GridEntry) -> None:
        self._entry = entry

    def text(self) -> str:
        return self._entry.name

    def data(self, role: int) -> Any:
        if role == _KEY_ROLE:
            return self._entry.key
        if role == Qt.ItemDataRole.DisplayRole:
            return self._entry.name
        if role == Qt.ItemDataRole.ToolTipRole:
            return self._entry.tooltip
        return None


class _CoverBridge(QObject):
    """Marshals decoded QImages from background threads back to the GUI thread."""

    loaded = Signal(int, str, object, object)  # (generation, key, cache_key_or_none, QImage_or_none)


_INVALID_INDEX = QModelIndex()


class LibraryGridModel(QAbstractListModel):
    """Virtualized list model for the Library cover grid."""

    retry_visible = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._entries: list[_GridEntry] = []
        self._row_by_key: dict[str, int] = {}
        self._resolved_cache_key: dict[str, tuple[str, int] | None] = {}
        self._pending: dict[str, Future[None]] = {}
        self._overflow = False
        self._paths: SteamPaths | None = None
        self._generation = 0
        self._bridge = _CoverBridge(self)
        self._bridge.loaded.connect(self._on_cover_loaded)

    def cancel_pending(self) -> None:
        self._generation += 1
        for task in self._pending.values():
            task.cancel()
        self._pending.clear()
        self._overflow = False

    def set_entries(self, entries: list[_GridEntry], paths: SteamPaths | None) -> None:
        self.beginResetModel()
        self.cancel_pending()
        self._entries = entries
        self._row_by_key = {e.key: idx for idx, e in enumerate(entries)}
        self._paths = paths
        self._resolved_cache_key.clear()
        self.endResetModel()

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = _INVALID_INDEX) -> int:  # noqa: N802
        if parent.isValid():
            return 0
        return len(self._entries)

    def entry_at(self, row: int) -> _GridEntry | None:
        if 0 <= row < len(self._entries):
            return self._entries[row]
        return None

    def row_for_key(self, key: str) -> int:
        return self._row_by_key.get(key, -1)

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        if row < 0 or row >= len(self._entries):
            return None
        entry = self._entries[row]
        if role == Qt.ItemDataRole.DisplayRole:
            return entry.name
        if role == Qt.ItemDataRole.ToolTipRole:
            return entry.tooltip
        if role == _KEY_ROLE:
            return entry.key
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        if role == Qt.ItemDataRole.DecorationRole:
            cache_key = self._resolved_cache_key.get(entry.key)
            if cache_key is not None:
                pix = _cache.get(cache_key)
                if pix is not None:
                    _cache.move_to_end(cache_key)
                    return QIcon(pix)
                # The cover was loaded once but the cache dropped it (LRU): load it again.
                # (None means "this game has no cover", which is never retried.)
                del self._resolved_cache_key[entry.key]
            if entry.key not in self._resolved_cache_key and entry.key not in self._pending:
                self._schedule_load(entry)
            return QIcon(_initials_tile(entry.name))
        return None

    def _schedule_load(self, entry: _GridEntry) -> None:
        if len(self._pending) >= _MAX_PENDING:
            self._overflow = True
            return
        gen = self._generation
        paths = self._paths
        bridge = self._bridge

        def _emit(ck: tuple[str, int] | None, img: QImage | None) -> None:
            try:
                bridge.loaded.emit(gen, entry.key, ck, img)
            except RuntimeError:
                pass  # bridge/model destroyed while pool task was in flight

        def _worker() -> None:
            result = None
            try:
                path = cover_path(entry.kind, entry.obj, paths, entry.key)
                if path is not None:
                    result = _load_scaled_image(path)
            finally:
                _emit(*result if result is not None else (None, None))

        self._pending[entry.key] = _COVER_POOL.submit(_worker)

    def _on_cover_loaded(
        self, gen: int, key: str, cache_key: tuple[str, int] | None, image: QImage | None
    ) -> None:
        if gen != self._generation:
            return
        self._pending.pop(key, None)
        if self._overflow and not self._pending:
            self._overflow = False
            self.retry_visible.emit()
        if cache_key is not None and isinstance(image, QImage) and not image.isNull():
            pix = QPixmap.fromImage(image)
            if not pix.isNull():
                row = self._row_by_key.get(key)
                if row is not None:
                    _cache.pop(self._entries[row].name, None)
                _cache_put(cache_key, pix)
                self._resolved_cache_key[key] = cache_key
                if row is not None:
                    idx = self.index(row, 0)
                    self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])
                return
        self._resolved_cache_key[key] = None


class LibraryGridView(QListView):
    """Virtualized QListView with small compatibility helpers (count, item, setCurrentRow)."""

    def __init__(self, model: LibraryGridModel) -> None:
        super().__init__()
        self._grid_model = model
        self.setModel(model)
        model.retry_visible.connect(self.viewport().update)


    def _chrome(self) -> int:
        return max(2 * self.frameWidth(), self.height() - self.viewport().height()) + 2

    def minimumSizeHint(self) -> QSize:  # noqa: N802
        """Room for one row of covers."""
        hint = super().minimumSizeHint()
        row = min(self.gridSize().height(), BASE_COVER.height() + 52)
        return QSize(hint.width(), max(hint.height(), row + self._chrome()))

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(super().sizeHint().width(), self.gridSize().height() * 2 + self._chrome())

    def _max_height(self) -> int:
        return 16_777_215  # fills the room beside the detail panel; the scroll bar takes over past it

    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.Hide:
            self._grid_model.cancel_pending()
            trim_idle_covers()
        if e.type() in (QEvent.Type.Polish, QEvent.Type.StyleChange, QEvent.Type.Show):
            # The frame (theme padding) is only known once styled.
            self.setMaximumHeight(self._max_height())
            self.updateGeometry()
        return super().event(e)

    def count(self) -> int:
        return self._grid_model.rowCount()

    def item(self, row: int) -> _GridItemProxy | None:
        entry = self._grid_model.entry_at(row)
        return _GridItemProxy(entry) if entry is not None else None

    def setCurrentRow(self, row: int) -> None:  # noqa: N802
        if 0 <= row < self._grid_model.rowCount():
            self.setCurrentIndex(self._grid_model.index(row, 0))
        else:
            self.clearSelection()


def apply_cover_size(grid: QListView) -> None:
    """Cover size in the grid: the icon is the base cover, the cell adds room for the name."""
    icon = QSize(BASE_COVER)
    grid.setIconSize(icon)
    grid.setGridSize(QSize(icon.width() + 28, icon.height() + 52))
    grid.updateGeometry()


def build_library_grid(win: MainWindow) -> LibraryGridView:
    model = LibraryGridModel(win)
    win._play.game_started.connect(trim_idle_covers)
    grid = LibraryGridView(model)
    grid.setObjectName("LibraryGrid")
    grid.setViewMode(QListView.ViewMode.IconMode)
    apply_cover_size(grid)
    grid.setResizeMode(QListView.ResizeMode.Adjust)
    grid.setMovement(QListView.Movement.Static)
    grid.setWordWrap(True)
    grid.setUniformItemSizes(True)
    grid.setLayoutMode(QListView.LayoutMode.Batched)
    grid.setBatchSize(48)
    grid.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    grid.setVisible(False)
    grid.selectionModel().currentChanged.connect(lambda cur, _prev: _select_row(win, cur))
    grid.activated.connect(lambda _idx: win._open_configure_game_dialog())  # double-click / Enter / A button
    win.library_grid = grid
    return grid


def _select_row(win: MainWindow, index: QModelIndex) -> None:
    if not index.isValid():
        return
    key = index.data(_KEY_ROLE)
    table = win.shortcuts_list
    row_by_key: dict[object, int] = getattr(win, "_library_row_by_key", {})
    cached_row = row_by_key.get(key)
    if cached_row is not None and 0 <= cached_row < table.rowCount():
        cell = table.item(cached_row, 0)
        if cell is not None and cell.data(_KEY_ROLE) == key:
            if table.currentRow() != cached_row:
                table.setCurrentCell(cached_row, 0)
            return
    for row in range(table.rowCount()):
        cell = table.item(row, 0)
        if cell is not None and cell.data(_KEY_ROLE) == key:
            if table.currentRow() != row:
                table.setCurrentCell(row, 0)
            return


def grid_mode(win: MainWindow) -> bool:
    return str(win.settings.value(VIEW_KEY, "grid")) == "grid"


def set_view(win: MainWindow, view: str) -> None:
    win.settings.setValue(VIEW_KEY, view)
    win._filter_library_list()
    target = win.library_grid if view == "grid" else win.shortcuts_list
    if target.isVisible() and target.isEnabled():
        target.setFocus()


def sync_views(win: MainWindow, empty: bool, *, skip_grid: bool = False) -> None:
    """Show the table or the grid (none when the Library is empty) and update the virtual model."""
    as_grid = grid_mode(win) and not empty
    win.shortcuts_list.setVisible(not empty and not as_grid)
    win.library_grid.setVisible(as_grid)
    win.game_detail.setVisible(win.shortcuts_list.rowCount() > 0)
    for btn, view in ((win.btn_view_list, "list"), (win.btn_view_grid, "grid")):
        btn.setChecked(("grid" if grid_mode(win) else "list") == view)
    if as_grid and not skip_grid:
        rebuild_grid(win)


def rebuild_grid(win: MainWindow) -> None:
    table = win.shortcuts_list
    grid = win.library_grid
    model = grid._grid_model
    current_key: str | None = None
    cur = table.item(table.currentRow(), 0) if table.currentRow() >= 0 else None
    if cur is not None:
        raw_key = cur.data(_KEY_ROLE)
        current_key = str(raw_key) if raw_key is not None else None
    entries: list[_GridEntry] = []
    row_by_key: dict[object, int] = {}
    for row in range(table.rowCount()):
        cell = table.item(row, 0)
        if cell is not None:
            row_by_key[cell.data(_KEY_ROLE)] = row
        if table.isRowHidden(row):
            continue
        if cell is None:
            continue
        data = cell.data(Qt.ItemDataRole.UserRole)
        kind, obj = data if isinstance(data, tuple) and len(data) == 2 else ("", None)
        entries.append(
            _GridEntry(
                key=str(cell.data(_KEY_ROLE) or ""),
                name=cell.text(),
                tooltip=cell.toolTip(),
                kind=kind,
                obj=obj,
            )
        )
    win._library_row_by_key = row_by_key  # type: ignore[attr-defined]
    sel_model = grid.selectionModel()
    sel_model.blockSignals(True)
    try:
        model.set_entries(entries, win.paths)
        if current_key is not None:
            row_idx = model.row_for_key(current_key)
            if row_idx >= 0:
                grid.setCurrentRow(row_idx)
    finally:
        sel_model.blockSignals(False)
