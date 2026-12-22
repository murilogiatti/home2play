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
            assert not body.isAncestorOf(win.btn_maint_clean_safe)
            assert not body.isAncestorOf(win.chip_rt_proton)
            y_theme = win.theme_combo.mapTo(body, QPoint(0, 0)).y()
            y_updates = win.btn_updates_check.mapTo(body, QPoint(0, 0)).y()
            y_diag = win.btn_copy_diag.mapTo(body, QPoint(0, 0)).y()
            assert y_theme < y_updates < y_diag
            cleanup = win.stack.widget(ui.PAGE_MAINT)
            assert cleanup.isAncestorOf(win.btn_maint_clean_safe)
            assert cleanup.isAncestorOf(win.btn_remove_all)
            assert cleanup.isAncestorOf(win.btn_maint_components)
            assert cleanup.isAncestorOf(win.btn_maint_games)
            assert cleanup.isAncestorOf(win.chip_rt_proton)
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
            win._show_page(ui.PAGE_MAINT)
            assert win.btn_maint_components.isVisibleTo(win)
            assert win.btn_maint_scan.isVisibleTo(win)
        finally:
            _close(app, win)


def test_cleanup_keeps_saves_out_of_bulk_file_selection(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    monkeypatch.setattr(ui_maintenance, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "scan_maintenance_cleanup", lambda _win, **_kw: None)
    win = _make_win(app, str(tmp_path))
    try:
        win._show_page(ui.PAGE_MAINT)
        log = CleanupCandidate("App Logs", "log", tmp_path / "log", 900, False, group="games")
        dupe = CleanupCandidate("Duplicate Save Snapshot", "import", tmp_path / "a.zip", 1200, False, group="saves")
        from PySide6.QtCore import Qt

        ui_maintenance._show_old_save_notices(win, [ui_maintenance.OldSaveNotice("maint.old_saves_lan", tmp_path, 2, 100)])
        ui_maintenance._apply_maint_scan_results(win, [dupe, log])
        saves = win.maint_saves
        assert saves.summary.text() == i18n.tr("maint.save_total", count=3, size="1.3 KB")
        assert saves.archives.isVisibleTo(win)
        assert win.maint_list.isVisibleTo(win)
        assert win.btn_maint_games.isVisibleTo(win)
        assert ui_maintenance._visible_maint_candidates(win) == [log]
        win.btn_maint_toggle_filter.click()
        win.btn_maint_toggle_filter.click()
        assert not saves.remove.isEnabled()
        saves.items.item(0).setCheckState(Qt.CheckState.Checked)
        assert saves.remove.isEnabled()
        assert ui_maintenance._safe_maint_selection(win) == [log]
        with (
            mock.patch.object(ui_maintenance, "_is_wine_game_running", return_value=False),
            mock.patch.object(ui_maintenance, "ask_yes_no", return_value=False) as confirm,
            mock.patch.object(ui_maintenance, "_run_maint_delete") as delete,
        ):
            saves.remove.click()
            confirm.assert_called_once()
            assert str(dupe.path) in confirm.call_args.args[1]
            delete.assert_not_called()
            confirm.return_value = True
            saves.remove.click()
            delete.assert_called_once_with(win, [dupe])
        assert ui_maintenance._visible_maint_candidates(win) == [log]
    finally:
        _close(app, win)


def test_cleanup_save_versions_by_source(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QLabel, QPushButton

    app = _app()
    monkeypatch.setattr(ui_maintenance, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "scan_maintenance_cleanup", lambda _win, **_kw: None)
    win = _make_win(app, str(tmp_path))
    try:
        win._show_page(ui.PAGE_MAINT)
        lan = ui_maintenance.OldSaveNotice("maint.old_saves_lan", tmp_path / "lan", 4, int(57.2 * 1024**2))
        sync = ui_maintenance.OldSaveNotice("maint.old_saves_folder", tmp_path / "sync", 1, int(56.8 * 1024**2))
        ui_maintenance._show_old_save_notices(win, [lan, sync])
        ui_maintenance._apply_maint_scan_results(win, [])
        saves = win.maint_saves
        versions = i18n.tr("maint.old_saves_notice", count=5)
        assert saves.summary.text() == i18n.tr("maint.version_total", versions=versions, size="114.0 MB")
        assert saves.archives.isHidden()
        assert saves.sources.count() == 2
        with mock.patch.object(ui_maintenance, "_review_old_saves") as review:
            for index, notice in enumerate((lan, sync)):
                row = saves.sources.itemAt(index).widget()
                labels = [label.text() for label in row.findChildren(QLabel)]
                assert i18n.tr(notice.kind) in labels
                assert ("57.2 MB", "56.8 MB")[index] in labels
                assert (i18n.tr("maint.old_saves_notice", count=4), i18n.tr("maint.old_save_one"))[index] in labels
                row.findChild(QPushButton).click()
                review.assert_called_with(win, notice.root)
        ui_maintenance._show_old_save_notices(win, [sync])
        assert saves.summary.text() == i18n.tr("maint.version_total", versions=i18n.tr("maint.old_save_one"), size="56.8 MB")
        assert saves.sources.count() == 1
        ui_maintenance._show_old_save_notices(win, [])
        assert saves.summary.text() == i18n.tr("maint.no_save_copies")
    finally:
        _close(app, win)


def test_cleanup_uninstall_uses_managed_game_not_current_row(tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidgetItem

    from home2play.standalone import StandaloneGame

    app = _app()
    win = _make_win(app, str(tmp_path))
    try:
        game = StandaloneGame("Test", tmp_path, tmp_path / "a.exe", tmp_path / "p", "", None, "", "", tmp_path / "run", tmp_path / "a.desktop")
        win.shortcuts_list.setRowCount(2)
        for i, data in enumerate((("external", object()), ("standalone", game))):
            item = QTableWidgetItem("Test")
            item.setData(Qt.ItemDataRole.UserRole, data)
            win.shortcuts_list.setItem(i, 0, item)
        win.shortcuts_list.setCurrentCell(0, 0)
        win.shortcuts_list.setRowHidden(1, True)
        ui_maintenance.refresh_maint_games_list(win)
        assert win.maint_games_list.rowCount() == 1
        win.maint_games_list.setCurrentCell(0, 0)
        with mock.patch.object(win, "_uninstall_standalone_async") as uninstall:
            win.btn_maint_games.click()
            uninstall.assert_called_once_with(game)
            win._begin_busy("maint_write")
            assert not any(b.isEnabled() for b in (win.btn_maint_games, win.btn_maint_components, win.btn_remove_all))
            win._end_busy("maint_write")
    finally:
        _close(app, win)


def test_installed_shaders_require_individual_selection_and_warning(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import Qt

    app = _app()
    monkeypatch.setattr(ui_maintenance, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "scan_maintenance_cleanup", lambda _win, **_kw: None)
    win = _make_win(app, str(tmp_path))
    try:
        win._show_page(ui.PAGE_MAINT)
        orphan = CleanupCandidate("Orphan Shadercache", "old", tmp_path / "orphan", 42, False, group="games")
        shaders = [CleanupCandidate("GPU Shader Cache", name, tmp_path / name, size, False, group="shaders")
                   for name, size in (("mesa", 100), ("dxvk", 90))]
        ui_maintenance._apply_maint_scan_results(win, [orphan, *shaders])
        assert ui_maintenance._visible_maint_candidates(win) == [orphan]
        assert ui_maintenance._safe_maint_selection(win) == [orphan]
        buttons = {b.property("cleanupGroup"): b for b in win._maint_filter_group.buttons()}
        buttons["system"].click()
        assert not ui_maintenance._visible_maint_candidates(win)
        buttons["shaders"].click()
        assert ui_maintenance._visible_maint_candidates(win) == shaders
        assert win.btn_maint_clean_safe.isHidden()
        assert win.btn_maint_toggle_filter.isHidden()
        ui_maintenance.toggle_maint_filter_selection(win)
        assert not any(win._maint_checked[c.path] for c in shaders)
        item = win.maint_list.item(0, 0)
        chosen = item.data(Qt.ItemDataRole.UserRole)
        item.setCheckState(Qt.CheckState.Checked)
        assert not ui_maintenance._safe_maint_selection(win)
        with (
            mock.patch.object(ui_maintenance, "_is_wine_game_running", return_value=False),
            mock.patch.object(ui_maintenance, "ask_yes_no", return_value=False) as confirm,
            mock.patch.object(ui_maintenance, "_run_maint_delete") as delete,
        ):
            win.btn_maint_delete_selected.click()
            assert i18n.tr("maint.shader_review_hint") in confirm.call_args.args[1]
            delete.assert_not_called()
            confirm.return_value = True
            win.btn_maint_delete_selected.click()
            delete.assert_called_once_with(win, [chosen])
            buttons["all"].click()
            assert not win.btn_maint_toggle_filter.isHidden()
            win.btn_maint_delete_selected.click()
            delete.assert_called_with(win, [orphan])
    finally:
        _close(app, win)


def test_cleanup_ux_hierarchy_counts_and_translations(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import Qt

    app = _app()
    monkeypatch.setattr(ui_maintenance, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "scan_maintenance_cleanup", lambda _win, **_kw: None)
    win = _make_win(app, str(tmp_path))
    i18n.set_language("pt_BR")
    try:
        win._show_page(ui.PAGE_MAINT)
        assert win._maint_filter_bar.isHidden()
        assert win.btn_maint_scan.objectName() == "primaryBtn"

        cache_dir = tmp_path / "compatdata" / "10" / "Temp"
        cache_dir.mkdir(parents=True)
        cache = CleanupCandidate("Prefix Cache", "compatdata/10/Temp", cache_dir, 2048, False, group="system")
        shader = CleanupCandidate("GPU Shader Cache", "mesa", tmp_path / "mesa", 4096, False, group="shaders")
        dupe = CleanupCandidate("Duplicate Save Snapshot", "dup", tmp_path / "dup.zip", 1024, False, group="saves")

        ui_maintenance._apply_maint_scan_results(win, [cache, shader, dupe])
        assert not win._maint_filter_bar.isHidden()
        assert win.btn_maint_scan.objectName() == ""
        assert win.btn_maint_backup_saves.isHidden()
        assert win.maint_list.maximumHeight() == win.maint_list.minimumHeight()
        assert "Cache temporário do prefixo" in win.maint_list.item(0, 0).text()

        buttons = {b.property("cleanupGroup"): b for b in win._maint_filter_group.buttons()}
        assert "(1)" in buttons["all"].text()
        assert "(1)" in buttons["system"].text()
        assert "(1)" in buttons["shaders"].text()
        assert "(" not in buttons["games"].text()

        win.maint_saves.items.item(0).setCheckState(Qt.CheckState.Checked)
        assert "1.0 KB" in win.maint_saves.remove.text()
        assert "Limpeza" in i18n.tr("cleanup.offer_review")
    finally:
        _close(app, win)
        i18n.set_language("en")


def test_artwork_action_restricted_to_standalone_or_installed_steam(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTableWidgetItem

    from home2play.standalone import StandaloneGame

    app = _app()
    monkeypatch.setattr(ui_maintenance, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "scan_maintenance_cleanup", lambda _win, **_kw: None)
    win = _make_win(app, str(tmp_path))
    try:
        sg = StandaloneGame("Solo", tmp_path, tmp_path / "a.exe", tmp_path / "p", "", None, "", "", tmp_path / "r", tmp_path / "a.desktop")
        steam_entry = SimpleNamespace(appid_u32=12345, app_name="SteamGame")
        ext_entry = SimpleNamespace(name="Ext", prefix_dir=None, runner="proton")

        win.shortcuts_list.setSortingEnabled(False)
        win.shortcuts_list.setRowCount(3)
        for idx, (kind, obj, key) in enumerate((
            ("standalone", sg, f"standalone:{tmp_path}"),
            ("steam", steam_entry, "steam:12345"),
            ("external", ext_entry, "external:1"),
        )):
            it = QTableWidgetItem("Game")
            it.setData(Qt.ItemDataRole.UserRole, (kind, obj))
            it.setData(Qt.ItemDataRole.UserRole + 1, key)
            win.shortcuts_list.setItem(idx, 0, it)

        # Standalone always allows fetching artwork
        win.paths = None
        win.shortcuts_list.setCurrentCell(0, 0)
        win._update_library_action_states()
        assert win.act_game_art.isVisible() and win.act_game_art.isEnabled()

        # Steam shortcut requires Steam installed (win.paths not None)
        win.shortcuts_list.setCurrentCell(1, 0)
        win._update_library_action_states()
        assert not win.act_game_art.isVisible()

        win.paths = SimpleNamespace(grid_dir=tmp_path)  # type: ignore[assignment]
        win._update_library_action_states()
        assert win.act_game_art.isVisible() and win.act_game_art.isEnabled()
        assert win.act_game_art.text() == i18n.tr("art.btn_selected_steam")

        # External launcher games do not show artwork action
        win.shortcuts_list.setCurrentCell(2, 0)
        win._update_library_action_states()
        assert not win.act_game_art.isVisible()
    finally:
        _close(app, win)


def test_list_runtimes_reports_optiscaler_and_mangohud_users(tmp_path: Path, monkeypatch) -> None:
    import json

    from home2play import optiscaler, runtime_manager, runtime_uninstall
    from home2play.standalone import StandaloneGame

    exe_opti = tmp_path / "GameOpti" / "game.exe"
    exe_opti.parent.mkdir(parents=True)
    exe_opti.write_bytes(b"MZ")
    (exe_opti.parent / optiscaler.OPTISCALER_MANIFEST).write_text(
        json.dumps({"proxy_dll": "dxgi", "installed_files": ["dxgi.dll"]}),
        encoding="utf-8",
    )

    exe_mh = tmp_path / "GameMH" / "game.exe"
    exe_mh.parent.mkdir(parents=True)
    exe_mh.write_bytes(b"MZ")

    g_opti = StandaloneGame(
        "GameOpti", exe_opti.parent, exe_opti, tmp_path / "p1", "", None, "", "", tmp_path / "r1", tmp_path / "1.desktop",
    )
    g_mh = StandaloneGame(
        "GameMH", exe_mh.parent, exe_mh, tmp_path / "p2", "", None, "", "MANGOHUD=1 %command%", tmp_path / "r2", tmp_path / "2.desktop",
    )

    opti_dir = tmp_path / "runtimes" / "optiscaler" / "current"
    opti_dir.mkdir(parents=True)
    mh_dir = tmp_path / "runtimes" / "mangohud"
    mh_dir.mkdir(parents=True)

    monkeypatch.setattr("home2play.standalone.list_standalone_games", lambda: [g_opti, g_mh])
    monkeypatch.setattr(runtime_manager, "get_umu_dir", lambda: tmp_path / "missing_umu")
    monkeypatch.setattr(runtime_manager, "get_steamrt4_dir", lambda: tmp_path / "missing_rt4")
    monkeypatch.setattr(runtime_manager, "get_compat_tools_dir", lambda: tmp_path / "missing_compat")
    monkeypatch.setattr(runtime_manager, "get_optiscaler_dir", lambda: opti_dir)
    monkeypatch.setattr(runtime_manager, "get_mangohud_dir", lambda: mh_dir)
    monkeypatch.setattr(runtime_uninstall, "_managed_mangohud_layers", lambda: [])

    items = {item.kind: item for item in runtime_uninstall.list_runtimes(None)}
    assert items[runtime_uninstall.OPTISCALER].users == ("GameOpti",)
    assert items[runtime_uninstall.MANGOHUD].users == ("GameMH",)


def test_opening_cleanup_tab_auto_scans_once(tmp_path: Path, monkeypatch) -> None:
    app = _app()
    monkeypatch.setattr(ui_maintenance, "refresh_maintenance_health", lambda _win: None)
    monkeypatch.setattr(ui, "refresh_maintenance_health", lambda _win: None)
    calls: list[bool] = []
    monkeypatch.setattr(
        ui, "scan_maintenance_cleanup",
        lambda _win, *, interactive=True, **_kw: calls.append(interactive),
    )
    win = _make_win(app, str(tmp_path))
    try:
        win._show_page(ui.PAGE_MAINT)
        assert calls == [False]
        win._maint_scanned = True
        win._show_page(ui.PAGE_LIBRARY)
        win._show_page(ui.PAGE_MAINT)
        assert calls == [False]
    finally:
        _close(app, win)
