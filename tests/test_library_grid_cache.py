"""Library cover grid: covers dropped by the LRU cache come back; a missing cover is never retried."""

from __future__ import annotations

import time
from pathlib import Path
from unittest import mock

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from home2play import ui_library_grid as g


def _wait(app: QApplication, cond, timeout: float = 20.0) -> None:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return
        time.sleep(0.005)
    raise AssertionError("timed out")


def _is_cover(model: g.LibraryGridModel, row: int) -> bool:
    key = model.entry_at(row).key  # type: ignore[union-attr]
    ck = model._resolved_cache_key.get(key)
    return ck is not None and ck in g._cache


def test_evicted_covers_reload_once_and_missing_ones_are_not_retried(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    n = g._MAX_PIXMAP_CACHE + 44
    covers: dict[str, Path] = {}
    for i in range(n):
        img = QImage(20, 30, QImage.Format.Format_RGB32)
        img.fill(QColor(i % 256, 50, 50))
        path = tmp_path / f"{i}.png"
        img.save(str(path))
        covers[f"k{i}"] = path
    no_cover = "k-none"
    entries = [g._GridEntry(f"k{i}", f"Game {i}", "", "standalone", object()) for i in range(n)]
    entries.append(g._GridEntry(no_cover, "No Cover", "", "standalone", object()))
    loads: list[str] = []

    def fake_cover_path(_kind: str, _obj: object, _paths: object, key: str = "") -> Path | None:
        loads.append(key)
        return covers.get(key)

    g._cache.clear()
    model = g.LibraryGridModel()
    with mock.patch.object(g, "cover_path", fake_cover_path):
        model.set_entries(entries, None)
        role = Qt.ItemDataRole.DecorationRole
        for row in range(n + 1):  # scroll to the end...
            model.data(model.index(row, 0), role)
            _wait(app, lambda: not model._pending)
        assert len(g._cache) == g._MAX_PIXMAP_CACHE
        assert not _is_cover(model, 0)  # the first covers were dropped from the cache
        first_round = len(loads)
        for row in range(10):  # ...and back to the top
            model.data(model.index(row, 0), role)
            model.data(model.index(row, 0), role)  # a repaint while loading schedules nothing new
        _wait(app, lambda: not model._pending)
        for row in range(10):
            assert _is_cover(model, row), row
        assert len(loads) == first_round + 10  # each dropped cover loaded exactly once more
        model.data(model.index(n, 0), role)  # the game without a cover
        _wait(app, lambda: not model._pending)
        assert loads.count(no_cover) == 1

        # results of an older list (generation) are ignored
        model.set_entries(entries[:5], None)
        stale = model._generation - 1
        model._on_cover_loaded(stale, "k1", ("x", 1), QImage(4, 4, QImage.Format.Format_RGB32))
        assert "k1" not in model._resolved_cache_key
    g._cache.clear()


def test_gradient_cover_is_stable_per_name_and_initials_stay_readable() -> None:
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QApplication

    from home2play import ui_library_grid as grid
    from home2play.theme import GRADIENT_PAPERS, contrast_ratio

    QApplication.instance() or QApplication([])
    grid._cache.clear()
    first = grid._initials_tile("Hollow Spire").toImage()
    grid._cache.clear()
    assert grid._initials_tile("Hollow Spire").toImage() == first  # same paper and dither every time
    assert grid._initials_tile("Riftwalker Saga").toImage() != first
    white, black = QColor("#ffffff"), QColor("#111111")
    for stops in GRADIENT_PAPERS:  # the initials sit on the top color
        top = QColor(stops[0])
        assert max(contrast_ratio(top, white), contrast_ratio(top, black)) >= 4.5, stops


def test_progress_text_stays_readable_over_the_gradient_fill() -> None:
    """The centered "%" text can sit over any point of the fill."""
    from PySide6.QtGui import QColor

    from home2play.theme import _DARK_TOKENS, _LIGHT_TOKENS, contrast_ratio

    for tokens in (_DARK_TOKENS, _LIGHT_TOKENS):
        a, b, fg = QColor(tokens["progress_fill"]), QColor(tokens["progress_fill_end"]), QColor(tokens["progress_fg"])
        for step in range(21):
            t = step / 20
            mid = QColor(
                round(a.red() + (b.red() - a.red()) * t),
                round(a.green() + (b.green() - a.green()) * t),
                round(a.blue() + (b.blue() - a.blue()) * t),
            )
            assert contrast_ratio(fg, mid) >= 4.5, (tokens["progress_fill"], t)


def test_empty_state_art_is_drawn_at_the_screen_scale() -> None:
    from PySide6.QtWidgets import QApplication

    from home2play.ui_library_grid import empty_state_art

    QApplication.instance() or QApplication([])
    pix = empty_state_art(2.0)
    assert (pix.width(), pix.height(), pix.devicePixelRatio()) == (360, 240, 2.0)
    img = pix.toImage()
    assert img.pixelColor(180, 140).alpha() == 255  # the middle cover
    assert img.pixelColor(2, 2).alpha() == 0  # transparent around the fan
    faded = empty_state_art(2.0, faded=True).toImage()
    assert faded.pixelColor(180, 140).alpha() < 200


def test_cache_pressure_ignores_spikes_and_requires_recovery() -> None:
    from home2play.memory import CachePressure

    pressure = CachePressure()
    assert not pressure.update((1, 16), None)
    assert not pressure.update(None, None)
    assert not pressure.update((1, 16), None)
    assert pressure.update((1, 16), None)
    assert pressure.update((3, 16), None)
    assert pressure.update((8, 16), 0.8)
    assert pressure.update((8, 16), 0)
    assert not pressure.update((8, 16), 0)
    assert not pressure.update((8, 16), 2)
    assert pressure.update((8, 16), 2)


def test_scaled_decode_keeps_center_and_rejects_invalid_data(tmp_path: Path) -> None:
    from PySide6.QtGui import QPainter

    for w, h, ext in ((2400, 3600, "jpg"), (2000, 300, "jpg"), (100, 4000, "png"), (1, 5000, "png")):
        path = tmp_path / f"{w}.{ext}"
        image = QImage(w, h, QImage.Format.Format_RGB32)
        image.fill(QColor("red"))
        painter = QPainter(image)
        painter.fillRect(w // 4, h // 4, max(1, w // 2), h // 2, QColor("blue"))
        painter.end()
        assert image.save(str(path))
        result = g._load_scaled_image(path)
        assert result is not None
        assert result[1].size() == g.COVER
        assert result[1].pixelColor(60, 90).blue() > 240
    for data in (b"", b"not a picture", b"\x89PNG\r\n\x1a\ntruncated"):
        path.write_bytes(data)
        assert g._load_scaled_image(path) is None
    assert g._load_scaled_image(tmp_path / "absent") is None


def test_cache_shrinks_and_grows_without_losing_recent_covers(monkeypatch) -> None:
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(g, "_cache", g.OrderedDict())
    monkeypatch.setattr(g, "_pressure", g.CachePressure())
    monkeypatch.setattr(g, "memory_stalls", lambda: None)
    monkeypatch.setattr(g, "physical_memory", lambda: (1, 16))
    for i in range(g._MAX_PIXMAP_CACHE):
        g._initials_tile(str(i))
    g._initials_tile("0")
    g.check_cache_pressure()
    assert len(g._cache) == g._MAX_PIXMAP_CACHE
    g.check_cache_pressure()
    assert len(g._cache) == g._MAX_PIXMAP_CACHE // 4 and "0" in g._cache and "1" not in g._cache
    g._initials_tile("more")
    assert len(g._cache) == g._MAX_PIXMAP_CACHE // 4
    monkeypatch.setattr(g, "physical_memory", lambda: (8, 16))
    g.check_cache_pressure()
    g.check_cache_pressure()
    g._initials_tile("recovered")
    assert len(g._cache) == g._MAX_PIXMAP_CACHE // 4 + 1


def test_hiding_grid_cancels_backlog_and_reopening_loads_current_rows(tmp_path: Path, monkeypatch) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    app = QApplication.instance() or QApplication([])
    model = g.LibraryGridModel()
    view = g.LibraryGridView(model)
    path = tmp_path / "cover.png"
    image = QImage(30, 45, QImage.Format.Format_RGB32)
    image.fill(QColor("green"))
    assert image.save(str(path))
    calls = []
    gate = threading.Event()

    def resolve(kind, obj, paths, key):
        calls.append(key)
        gate.wait(5)
        return path

    monkeypatch.setattr(g, "cover_path", resolve)
    monkeypatch.setattr(g, "_cache", g.OrderedDict())
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(g, "_COVER_POOL", pool)
        try:
            view.show()
            model.set_entries([g._GridEntry(str(i), str(i), "", "steam", None) for i in range(500)], None)
            for i in range(100):
                model.data(model.index(i, 0), Qt.ItemDataRole.DecorationRole)
            assert len(model._pending) <= 64
            _wait(app, lambda: bool(calls))
            view.hide()
            gate.set()
            assert not model._pending
            for i in range(3):
                key = f"new{i}"
                model.set_entries([g._GridEntry(key, key, "", "steam", None)], None)
                view.show()
                _wait(app, lambda: _is_cover(model, 0))
                assert key not in g._cache
                view.hide()
            assert calls == ["0", "new0", "new1", "new2"]
        finally:
            gate.set()
            view.close()
