"""Tests for the redesigned single-page Settings layout, headline state, and component chips."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication

from home2play import i18n, ui, ui_maintenance, ui_runtimes
from home2play.cleanup import CleanupCandidate


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _make_win(app: QApplication, tmp: str):
    with (
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_redetect_steam"),
    ):
        return ui.MainWindow(app)


def _close(app: QApplication, win: ui.MainWindow) -> None:
    for worker in list(win._active_workers):
        worker.wait(5000)
    app.processEvents()
    win.close()
    app.processEvents()


def test_settings_tab_label_and_section_order(monkeypatch) -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("XDG_DATA_HOME", tmp)
        monkeypatch.setenv("XDG_CONFIG_HOME", tmp)
        i18n.set_language("pt_BR")
        assert i18n.tr("nav.settings") == "Ajustes"
        with mock.patch("home2play.ui.set_language", side_effect=lambda _lang: i18n.set_language("pt_BR")):
            win = _make_win(app, tmp)
        try:
            assert win.nav_tabs.tabText(ui.NAV_PAGES.index(ui.PAGE_SETTINGS)) == "Ajustes"
            win._show_page(ui.PAGE_SETTINGS)
            win.resize(1100, 900)
            win.show()
            app.processEvents()
            body = win._settings_scroll.widget()
            y_clean = win.btn_maint_clean_safe.mapTo(body, QPoint(0, 0)).y()
            y_theme = win.theme_combo.mapTo(body, QPoint(0, 0)).y()
            y_updates = win.btn_updates_check.mapTo(body, QPoint(0, 0)).y()
            y_comp = win.chip_rt_proton.mapTo(body, QPoint(0, 0)).y()
            y_diag = win.btn_copy_diag.mapTo(body, QPoint(0, 0)).y()
            y_remove = win.btn_remove_all.mapTo(body, QPoint(0, 0)).y()
            assert y_theme < y_updates < y_comp < y_clean < y_diag < y_remove
        finally:
            _close(app, win)
            i18n.set_language("en")


def test_free_space_headline_updates_before_and_after_scan(monkeypatch) -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("XDG_DATA_HOME", tmp)
        monkeypatch.setenv("XDG_CONFIG_HOME", tmp)
        i18n.set_language("en")
        win = _make_win(app, tmp)
        try:
            assert win.btn_maint_clean_safe.objectName() == "PlayBtn"
            assert win.btn_maint_delete_selected.objectName() == "dangerBtn"
            assert win.btn_remove_all.objectName() == "dangerBtn"
            assert not win.btn_maint_clean_safe.isEnabled()
            assert win.lbl_maint_headline_size.text() == i18n.tr("settings.free_space_unscanned")
            assert win.btn_maint_scan.text() == i18n.tr("settings.btn_check_now")

            safe_cand = CleanupCandidate("Orphan Shadercache", "cache", Path(tmp) / "cache", 60 * 1024 * 1024, False, group="games")
            ui_maintenance._apply_maint_scan_results(win, [safe_cand])
            assert win.lbl_maint_headline_size.text() == "60.0 MB"
            assert win.btn_maint_clean_safe.isEnabled()
            assert "60.0 MB" in win.btn_maint_clean_safe.text()
            assert win.btn_maint_scan.text() == i18n.tr("maint.btn_scan")
        finally:
            _close(app, win)


def test_component_chips_and_single_button_per_row(monkeypatch) -> None:
    app = _app()
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("XDG_DATA_HOME", tmp)
        monkeypatch.setenv("XDG_CONFIG_HOME", tmp)
        i18n.set_language("en")
        win = _make_win(app, tmp)
        try:
            with (
                mock.patch("home2play.ui_runtimes._installed", side_effect=lambda c: c == "umu"),
                mock.patch("home2play.runtime_manager.optiscaler_downloaded", return_value=False),
            ):
                ui_runtimes.show_runtime_health(
                    win,
                    {
                        "umu_status": "ok",
                        "proton_status": "missing",
                        "rt4_status": "ok",
                        "mangohud_status": "missing",
                        "steam_protons": [],
                        "optiscaler_status": "not installed",
                        "tools": {"7z": True, "innoextract": False},
                    },
                )
            assert win.chip_rt_umu.objectName() == "ChipOk"
            assert win.chip_rt_proton.objectName() == "ChipWarn"
            assert win.chip_rt_mangohud.objectName() == "Chip"
            assert win.chip_rt_optiscaler.objectName() == "Chip"
            assert win.chip_rt_tools.objectName() == "ChipOk"
            # Install/update is offered only for what is missing; Remove stays reachable (it also clears leftovers)
            assert win.btn_rt_umu_update.isHidden()
            assert not win.btn_rt_proton_update.isHidden()
            assert not win.btn_rt_umu_remove.isHidden()
            assert not win.btn_rt_proton_remove.isHidden()
            assert not win.btn_rt_optiscaler_remove.isHidden()
        finally:
            _close(app, win)
