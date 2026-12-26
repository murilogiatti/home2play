"""Tests for Deck 1280x800 library layout, details label, accessibility, sync reason codes, mount polling, and offline runtime checks."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QScrollArea, QTableWidgetItem, QWidget

from home2play import (
    extractor,
    i18n,
    installer_runner,
    library,
    library_extras,
    save_sync,
    ui,
    ui_flow_install,
    ui_flow_library,
    ui_workers,
)
from home2play.standalone import StandaloneGame
from home2play.ui_cards import _SortableTableItem
from home2play.ui_dialogs import save_sync_dialog


def _make_offscreen_window(tmp_path: Path, monkeypatch) -> ui.MainWindow:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(ui.MainWindow, "_maybe_start_initial_scan", lambda self: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_shortcuts", lambda self, **_kwargs: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_libraries", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    win._closing_pending = False
    return win


def test_library_action_buttons_visible_at_1024x640(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        win.resize(1024, 640)
        win.nav_tabs.setCurrentIndex(ui.NAV_PAGES.index(ui.PAGE_LIBRARY))
        win.shortcuts_list.setRowCount(1)
        win.shortcuts_list.setItem(0, 0, QTableWidgetItem("Test Game"))
        win.shortcuts_list.setItem(0, 1, QTableWidgetItem("Standalone"))
        win.shortcuts_list.setItem(0, 2, QTableWidgetItem("UMU-Proton"))
        win.shortcuts_list.setItem(0, 3, QTableWidgetItem("DirectX 11"))
        win.shortcuts_list.setItem(0, 6, QTableWidgetItem("/games/test.exe"))
        win.shortcuts_list.setCurrentCell(0, 0)
        win._filter_library_list()
        win._update_library_action_states()
        win.show()
        app.processEvents()
        app.processEvents()
        win.game_detail.show()  # the panel is only up while the Library has games; this test is about its size

        scroll_area: QScrollArea | None = None
        parent = win.btn_play_game.parentWidget()
        while parent is not None:
            if isinstance(parent, QScrollArea):
                scroll_area = parent
                break
            parent = parent.parentWidget()
        assert scroll_area is not None
        assert scroll_area.verticalScrollBar().value() == 0

        viewport = scroll_area.viewport()
        vp_rect = viewport.rect()
        action_buttons = [
            win.btn_play_game,
            win.btn_configure_game,
            win.btn_game_saves,
            win.btn_more_actions,
        ]
        for btn in action_buttons:
            assert btn.isVisible()
            top_left = btn.mapTo(viewport, QPoint(0, 0))
            bottom_right = btn.mapTo(viewport, QPoint(btn.width() - 1, btn.height() - 1))
            assert top_left.y() >= 0, f"{btn.text()} clipped above viewport"
            vis = [(type(c).__name__, c.objectName(), c.y(), c.height()) for c in win.btn_play_game.parentWidget().children() if isinstance(c, QWidget) and not c.isHidden()]
            assert bottom_right.y() <= vp_rect.height(), (
                f"{btn.text()} pushed below viewport fold ({bottom_right.y()} > {vp_rect.height()}); "
                f"vis={vis} card_h={win.btn_play_game.parentWidget().height()}"
            )
    finally:
        win.close()


def test_library_selected_game_details_label(tmp_path: Path, monkeypatch) -> None:
    _ = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        exe = tmp_path / "Games" / "CoolGame" / "<b>CoolGame</b>.exe"
        game = StandaloneGame(
            name="Cool Game",
            game_dir=exe.parent,
            exe_path=exe,
            prefix_dir=exe.parent / "pfx",
            proton_name="UMU-Proton",
            steam_appid=None,
            winedlloverrides="",
            launch_options="",
            launch_script=exe.parent / "launch.sh",
            desktop_file=exe.parent / "cool.desktop",
        )
        key = f"standalone:{game.game_dir}"
        library_extras.add_session(win.settings, win._play_key("standalone", game), 3660.0)

        table = win.shortcuts_list
        table.setRowCount(1)
        item0 = QTableWidgetItem("Cool Game")
        item0.setData(Qt.ItemDataRole.UserRole, ("standalone", game))
        item0.setData(Qt.ItemDataRole.UserRole + 1, key)
        table.setItem(0, 0, item0)
        table.setItem(0, 1, QTableWidgetItem("Standalone"))
        table.setItem(0, 2, QTableWidgetItem("UMU-Proton"))
        table.setItem(0, 3, QTableWidgetItem("DirectX 11"))
        table.setItem(0, 4, QTableWidgetItem("Unreal Engine 4"))
        table.setItem(0, 5, _SortableTableItem("1.0 GB", 1024))
        table.setItem(0, 6, QTableWidgetItem(str(exe)))

        table.setCurrentCell(0, 0)
        win._update_library_action_states()

        assert not win.lbl_library_details.isHidden()
        details = win.lbl_library_details.text()
        assert "DirectX 11" not in details
        assert "Unreal Engine 4" not in details
        assert str(exe) not in details
        assert win.lbl_library_details.textFormat() == Qt.TextFormat.PlainText
        assert "1 h 01 min" in details
        assert win.btn_favorite.isCheckable()

        table.setCurrentCell(-1, -1)
        win._update_library_action_states()
        assert win.lbl_library_details.isHidden()
        assert win.lbl_library_details.text() == ""
    finally:
        win.close()


def test_accessibility_names_and_descriptions(tmp_path: Path, monkeypatch) -> None:
    _ = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        assert win.nav_tabs.accessibleName()
        assert win.nav_tabs.accessibleDescription()
        for idx in range(win.nav_tabs.count()):
            assert win.nav_tabs.accessibleTabName(idx)

        for pill in win._lib_filter_group.buttons():
            assert pill.accessibleName()
            assert pill.accessibleDescription()

        for btn in (win.btn_view_list, win.btn_view_grid):
            assert btn.accessibleName()
            assert btn.accessibleDescription()

        assert win.shortcuts_list.accessibleName()
        assert win.library_grid.accessibleName()
        assert win.shortcuts_list.accessibleName() != win.library_grid.accessibleName()
        assert win.shortcuts_list.accessibleName() != i18n.tr("nav.library")
        assert win.shortcuts_list.accessibleDescription()
        assert win.library_grid.accessibleDescription()

        for w in (
            win.btn_reload,
            win.btn_play_game,
            win.btn_configure_game,
            win.btn_game_saves,
            win.btn_more_actions,
            win.btn_all_games,
            win.extract_src,
            win.btn_extract,
            win.games_list,
            win.add_exe_combo,
            win.add_name,
            win.steam_match_combo,
            win.steam_search_input,
            win.add_library_combo,
            win.chk_keep_in_place,
            win.btn_mode_steam,
            win.btn_mode_standalone,
            win.btn_shortcut_menu,
            win.btn_shortcut_desktop,
            win.chk_restart,
            win.btn_install,
        ):
            assert w.accessibleName(), f"Missing accessibleName on {w}"
            assert w.accessibleDescription(), f"Missing accessibleDescription on {w}"
    finally:
        win.close()


def test_save_sync_reason_codes_have_translations_in_both_languages(tmp_path: Path) -> None:
    orig_lang = i18n.get_language()
    sample_params: dict[str, tuple[tuple[str, str], ...]] = {
        "multi_heads": (("count", "3"),),
        "identity_appid": (("appids", "100"), ("steam_appid", "200")),
        "sync_root_unavailable": (("detail", "missing marker"),),
    }
    try:
        for lang in ("en", "pt_BR"):
            i18n.set_language(lang)
            for code in save_sync.SYNC_REASON_CODES:
                item = save_sync.SyncPlanItem(
                    game_name="TestGame",
                    slug="testgame",
                    prefix_dir=tmp_path / "pfx",
                    action="CONFLICT",
                    reason="ENGLISH_FALLBACK_SENTINEL",
                    reason_code=code,
                    reason_params=sample_params.get(code, ()),
                )
                translated = save_sync_dialog._localize_sync_reason(item)
                assert translated
                assert translated != "ENGLISH_FALLBACK_SENTINEL", f"{code} untranslated in {lang}"

        sync_root = tmp_path / "sync"
        pfx = tmp_path / "pfx"
        pfx.mkdir()
        plan = save_sync.plan_sync_all([("EmptyGame", pfx)], sync_root)
        assert len(plan) == 1
        assert plan[0].action == "NO_SAVES"
        assert plan[0].reason_code == "none"
        assert "No local or remote saves found" in plan[0].reason
    finally:
        i18n.set_language(orig_lang)


def test_mount_poll_refreshes_on_library_changes_without_overlapping(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    assert ui._wait_for_workers(app, win, 5)
    win._known_mounted_disks = None
    win._known_external_libraries = None
    sd_mount = tmp_path / "sd"
    sd_mount.mkdir()
    win._mount_search_roots = [tmp_path]
    mounted = True
    started = threading.Event()
    release = threading.Event()
    calls = []
    refreshes = []
    notices = []

    def is_mount(path: Path) -> bool:
        calls.append(threading.current_thread())
        started.set()
        assert release.wait(5)
        return mounted and path == sd_mount

    monkeypatch.setattr(library, "_is_mount", is_mount)
    monkeypatch.setattr(win, "_refresh_shortcuts", lambda **kw: refreshes.append((kw, threading.current_thread())))
    monkeypatch.setattr(win, "notify", lambda msg, kind="info": notices.append((msg, kind)))
    try:
        win._poll_mounted_disks()
        assert started.wait(2)
        worker = win._mount_poll_worker
        assert worker is not None
        win._poll_mounted_disks()
        assert win._mount_poll_worker is worker
        assert calls and all(t is not threading.current_thread() for t in calls)
        release.set()
        assert ui._wait_for_workers(app, win, 5)
        assert not refreshes and not notices

        # A library is created while the mount set stays the same.
        lib = library.ensure_library(sd_mount / library.LIBRARY_DIRNAME)
        win._poll_mounted_disks()
        assert ui._wait_for_workers(app, win, 5)
        assert refreshes == [({"refresh_libraries": False}, threading.current_thread())]
        assert [kind for _, kind in notices] == ["info"]

        # Leave the old mount directory and library marker visible after unmounting.
        mounted = False
        win._poll_mounted_disks()
        assert ui._wait_for_workers(app, win, 5)
        assert len(refreshes) == 2
        assert [kind for _, kind in notices] == ["info", "warning"]
        assert not next(item for item in library.discover_libraries([tmp_path]) if item.id == lib.id).available
    finally:
        release.set()
        assert ui._wait_for_workers(app, win, 5)
        win.close()


def test_standalone_offline_warning_defaults_to_cancel_and_allows_play(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        assert ui._wait_for_workers(app, win, 5)
        monkeypatch.setattr(ui_flow_library, "find_steam_root", lambda: None)
        monkeypatch.setattr(ui, "list_umu_proton_dirs", lambda: [])
        monkeypatch.setattr(ui_flow_library, "list_default_proton_dirs", lambda: [])
        probe_off_ui: list[bool] = []
        main_thread = app.thread()

        def _offline_probe() -> bool:
            from PySide6.QtCore import QThread

            probe_off_ui.append(QThread.currentThread() is not main_thread)
            return False

        monkeypatch.setattr(ui, "is_network_available", _offline_probe)
        monkeypatch.setattr(win, "_confirm_play_with_low_memory", lambda _name: True)
        monkeypatch.setattr(win, "_close_stale_instance", lambda _key, _obj, start: start())
        exe = tmp_path / "game.exe"
        game = StandaloneGame(
            "Offline Game", tmp_path, exe, tmp_path / "pfx", "", None, "", "",
            tmp_path / "launch.sh", tmp_path / "game.desktop",
        )
        launched = []
        warnings = []
        monkeypatch.setattr(win, "_selected_library_item", lambda: ("standalone", game))
        monkeypatch.setattr(win, "_launch_library_game", lambda *a: launched.append(a))

        def answer_warning() -> None:
            box = app.activeModalWidget()
            if not isinstance(box, QMessageBox):
                QTimer.singleShot(10, answer_warning)
                return
            warnings.append(box.text())
            assert box.defaultButton() is box.button(QMessageBox.StandardButton.Cancel)
            if len(warnings) == 1:
                QTest.keyClick(box, Qt.Key.Key_Return)
            else:
                next(b for b in box.buttons() if b.text() == i18n.tr("standalone.offline_continue")).click()

        QTimer.singleShot(0, answer_warning)
        win._play_selected_game()
        assert not launched
        QTimer.singleShot(0, answer_warning)
        win._play_selected_game()
        assert len(launched) == 1 and len(warnings) == 2
        assert probe_off_ui == [True, True]
        assert all("UMU-Proton" in text for text in warnings)
    finally:
        win.close()


def test_play_with_pinned_or_local_proton_skips_offline_probe(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        assert ui._wait_for_workers(app, win, 5)
        probe = mock.Mock(side_effect=AssertionError("network should not be needed"))
        monkeypatch.setattr(ui, "is_network_available", probe)
        monkeypatch.setattr("home2play.runtime_manager.find_system_umu_run", lambda: tmp_path / "umu-run")
        monkeypatch.setattr(win, "_confirm_play_with_low_memory", lambda _name: True)
        monkeypatch.setattr(win, "_close_stale_instance", lambda _key, _obj, start: start())
        launched = []
        monkeypatch.setattr(win, "_launch_library_game", lambda *a: launched.append(a))
        game = StandaloneGame(
            "Local Game", tmp_path, tmp_path / "game.exe", tmp_path / "pfx", "GE-Proton10-1", None, "", "",
            tmp_path / "launch.sh", tmp_path / "game.desktop",
        )
        monkeypatch.setattr(win, "_selected_library_item", lambda: ("standalone", game))
        monkeypatch.setattr(ui_flow_library, "list_default_proton_dirs", lambda: [])
        win._play_selected_game()
        game.proton_name = "Proton 10.0"
        win._play_selected_game()
        game.proton_name = ""
        monkeypatch.setattr(ui_flow_library, "list_default_proton_dirs", lambda: [tmp_path / "UMU-Proton"])
        monkeypatch.setattr(ui, "list_umu_proton_dirs", lambda: [tmp_path / "UMU-Proton"])
        win._play_selected_game()
        assert win._check_standalone_runtime_online()
        assert len(launched) == 3
        probe.assert_not_called()
    finally:
        win.close()


@pytest.mark.parametrize("use_wine", [False, True])
def test_gog_probes_network_only_on_wine_fallback(tmp_path: Path, monkeypatch, use_wine: bool) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    src = tmp_path / "setup_game.exe"
    src.touch()
    probed = mock.Mock(return_value=False)
    wine = mock.Mock(return_value=tmp_path)
    monkeypatch.setattr(win, "_selected_library", lambda: (True, None))
    monkeypatch.setattr(win, "_check_standalone_runtime_online", probed)
    monkeypatch.setattr(win, "_refresh_games", lambda: None)
    monkeypatch.setattr(ui_flow_install.classify, "is_gog_installer", lambda _: True)
    unpack = mock.Mock(return_value=tmp_path, side_effect=extractor.ToolMissingError() if use_wine else None)
    monkeypatch.setattr(ui_workers, "extract_gog_installer", unpack)
    monkeypatch.setattr(ui_workers, "run_windows_installer", wine)
    monkeypatch.setattr(installer_runner, "find_steam_root", lambda: None)
    try:
        assert ui._wait_for_workers(app, win, 5)
        win.extract_src.setText(str(src))
        win._start_extract()
        assert ui._wait_for_workers(app, win, 5)
        unpack.assert_called_once()
        assert probed.call_count == int(use_wine)
        wine.assert_not_called()
    finally:
        win.close()


def test_library_configure_ignores_single_click_activation(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        assert ui._wait_for_workers(app, win, 5)
        configure = mock.Mock()
        monkeypatch.setattr(win, "_open_configure_game_dialog", configure)
        win.nav_tabs.setCurrentIndex(ui.NAV_PAGES.index(ui.PAGE_LIBRARY))
        win.btn_view_list.click()
        win.show()
        table = win.shortcuts_list
        table.setRowCount(1)
        table.setItem(0, 0, QTableWidgetItem("Game"))
        table.setCurrentCell(0, 0)
        win._filter_library_list()
        win.activateWindow()
        table.setFocus()
        app.processEvents()
        assert table.isVisible() and table.hasFocus()
        index = table.model().index(0, 0)
        table.activated.emit(index)  # also emitted on a single click with KDE's single-click style
        configure.assert_not_called()
        table.doubleClicked.emit(index)
        assert configure.call_count == 1
        QTest.keyClick(table, Qt.Key.Key_Return)
        QTest.keyClick(table, Qt.Key.Key_Enter)
        assert configure.call_count == 3
    finally:
        win.close()


def test_removed_hooks_warning_is_nonmodal_and_plain_text(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        win._warn_legacy_hooks(["<b>Example</b>"])
        app.processEvents()
        box = win.findChild(QMessageBox)
        assert box is not None and box.isVisible() and not box.isModal()
        assert box.textFormat() == Qt.TextFormat.PlainText
        assert box.text() == i18n.tr("standalone.hooks_removed_notice", name="<b>Example</b>")
        box.close()
    finally:
        win.close()


def test_mount_poll_waits_for_the_librarys_first_load(tmp_path: Path, monkeypatch) -> None:
    # A full library discovery alongside the first Library load slowed 3,000 games by ~1 s.
    app = QApplication.instance() or QApplication([])
    polls: list[int] = []
    monkeypatch.setattr(ui.MainWindow, "_poll_mounted_disks", lambda self: polls.append(1))
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        assert not win._mount_poll_timer.isActive() and polls == []
        win._start_mount_poll()  # what the end of the first load (success or failure) calls
        assert win._mount_poll_timer.isActive() and polls == [1]
        win._start_mount_poll()  # a later load does not start a second poll
        assert polls == [1]
    finally:
        win._mount_poll_timer.stop()
        win._closing_pending = True
        win.close()
        app.processEvents()


def test_tech_walk_does_not_stat_code_folder_names_per_game(tmp_path: Path, monkeypatch) -> None:
    # Probing every conventional code-folder name (15 names x 3 spellings) for each game cost ~1 s at 3,000 games.
    from home2play import gameinfo

    game = tmp_path / "game"
    (game / "Binaries" / "Win64").mkdir(parents=True)
    exe = game / "Binaries" / "Win64" / "Game.exe"
    exe.write_bytes(b"MZ")
    probed: list[str] = []
    real_is_dir = Path.is_dir

    def spy(self: Path, *a, **kw) -> bool:
        probed.append(self.name)
        return real_is_dir(self, *a, **kw)

    monkeypatch.setattr(Path, "is_dir", spy)
    gameinfo._cache.clear()
    gameinfo.detect_game_tech(exe, game)
    assert not {"bin64", "BIN64", "Bin64", "wingdk", "WINGDK"} & set(probed)


def test_library_list_uses_the_screen_at_1280x800(tmp_path: Path, monkeypatch) -> None:
    # At the Deck's 1280x800 the Games card fills the view: the list shows many rows and Play stays visible.
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        win.resize(1280, 800)
        win.nav_tabs.setCurrentIndex(ui.NAV_PAGES.index(ui.PAGE_LIBRARY))
        win.shortcuts_list.setRowCount(30)
        for r in range(30):
            win.shortcuts_list.setItem(r, 0, QTableWidgetItem(f"Game {r}"))
        win.shortcuts_list.setCurrentCell(0, 0)
        win._filter_library_list()
        win._update_library_action_states()
        win.show()
        for _ in range(5):
            app.processEvents()
        rows = win.shortcuts_list.viewport().height() // win.shortcuts_list.verticalHeader().defaultSectionSize()
        assert rows >= 7, f"only {rows} rows visible"
        area = win.stack.currentWidget()
        assert isinstance(area, QScrollArea)
        # The Games card reaches the bottom of the view whatever sits below it (in the full app the
        # "All games at once" card used to squeeze the list to ~5 rows).
        card_bottom = win.library_card.mapTo(area.viewport(), QPoint(0, win.library_card.height())).y()
        assert card_bottom >= area.viewport().height() - 8, (card_bottom, area.viewport().height())
        bottom = win.btn_play_game.mapTo(area.viewport(), QPoint(0, win.btn_play_game.height() - 1)).y()
        assert bottom <= area.viewport().height()
    finally:
        win._closing_pending = True
        win.close()
        app.processEvents()


def test_tech_walk_reaches_code_folders_past_a_huge_root(tmp_path: Path) -> None:
    # Thousands of loose files at the root used to use up the budget before Engine/Binaries was read.
    from home2play import gameinfo

    game = tmp_path / "game"
    code = game / "Engine" / "Binaries"
    code.mkdir(parents=True)
    for i in range(80):
        (game / f"loose{i:03}.dat").touch()
    (code / "UnityPlayer.dll").touch()
    exe = game / "Game.exe"
    exe.write_bytes(b"MZ")
    tree = gameinfo._Tree(game, max_depth=3, max_entries=60)
    assert "unityplayer.dll" in tree.files


@pytest.mark.parametrize("gaming_mode", [True, False])
def test_desktop_only_notice_shows_only_in_gaming_mode(tmp_path: Path, monkeypatch, gaming_mode: bool) -> None:
    from home2play import ui_pages

    monkeypatch.setattr(ui_pages, "is_gamescope_session", lambda: gaming_mode)
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        assert win.desktop_only_banner.isHidden() is not gaming_mode
        assert "Desktop Mode" in win.desktop_only_banner.text()
    finally:
        win.close()
        win.deleteLater()


def test_cover_grid_asks_for_a_full_row_of_covers(tmp_path: Path, monkeypatch) -> None:
    """The layout never squeezes the grid below one row, so the first row needs no scroll bar."""
    app = QApplication.instance() or QApplication([])
    win = _make_offscreen_window(tmp_path, monkeypatch)
    try:
        win.resize(1024, 640)
        win.show()
        app.processEvents()
        grid = win.library_grid
        assert grid.minimumSizeHint().height() >= grid.gridSize().height() + 2 * grid.frameWidth()
        assert grid.maximumHeight() > 4 * grid.gridSize().height()  # fills the room beside the game panel
    finally:
        win.close()


def test_folder_sync_dialog_does_not_claim_another_device_synced(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QTableWidget

    from home2play import save_sync_repo

    win = _make_offscreen_window(tmp_path, monkeypatch)
    prefix = tmp_path / "deck-prefix"
    save = prefix / "drive_c/users/steamuser/Documents/NewGame/save.dat"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"Only saved on the Deck")
    folder = tmp_path / "deck-copy"
    monkeypatch.setattr(save_sync_repo, "device_label", lambda: "Steam Deck")
    assert save_sync.push_game_saves("New Game", prefix, folder) is not None
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets",
                        lambda _win: [save_sync_dialog.SaveTarget("New Game", prefix, None, None, None)])
    previous = i18n.get_language()
    rendered = []

    def inspect_dialog(dialog: QDialog) -> int:
        table = dialog.findChild(QTableWidget)
        assert table is not None
        for _ in range(500):  # up to 10 s: the plan runs in a worker and CI machines are slow
            if table.rowCount() and table.item(0, 3) is not None:
                break
            QTest.qWait(20)
        assert table.rowCount() == 1
        assert table.horizontalHeaderItem(1).text() == "Origem da cópia"
        assert table.item(0, 1).text() == "Steam Deck"
        assert table.item(0, 2).text() == "✓ Cópia pronta na pasta"
        assert table.item(0, 3).text() == "Os saves deste aparelho correspondem à cópia da pasta."
        assert any("não confirma se outro aparelho recebeu" in label.text() for label in dialog.findChildren(QLabel))
        sync = next(b for b in dialog.findChildren(QPushButton) if b.text() == i18n.tr("save_sync.btn_sync_now"))
        assert not sync.isEnabled()
        rendered.append(True)
        return 0

    monkeypatch.setattr(QDialog, "exec", inspect_dialog)
    try:
        i18n.set_language("pt_BR")
        save_sync_dialog.open_save_sync_dialog(win, folder_override=folder)
        assert rendered == [True]
    finally:
        i18n.set_language(previous)
        win.close()


def test_folder_sync_shows_received_backup_without_a_local_game(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QDialog, QLabel, QPushButton, QTableWidget

    from home2play import save_sync_repo

    win = _make_offscreen_window(tmp_path, monkeypatch)
    prefix = tmp_path / "only-on-deck"
    save = prefix / "drive_c/users/steamuser/Documents/NewGame/save.dat"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"Keep a copy without installing this game")
    folder = tmp_path / "replica"
    monkeypatch.setattr(save_sync_repo, "device_label", lambda: "Steam Deck")
    assert save_sync.push_game_saves("Only on Deck", prefix, folder) is not None
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _win: [])
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    previous = i18n.get_language()
    rendered = []

    def inspect_dialog(dialog: QDialog) -> int:
        table = dialog.findChild(QTableWidget)
        assert table is not None
        for _ in range(500):
            if table.rowCount() and table.item(0, 3) is not None:
                break
            QTest.qWait(20)
        assert table.rowCount() == 1
        assert table.item(0, 0).text() == "Only on Deck"
        assert table.item(0, 1).text() == "Steam Deck"
        assert table.item(0, 2).text() == "Backup guardado"
        assert "não foi aplicada" in table.item(0, 3).text()
        assert any("1 jogo(s) com backup guardado" in label.text() for label in dialog.findChildren(QLabel))
        for key in ("save_sync.btn_sync_now", "save_sync.btn_preview"):
            btn = next(b for b in dialog.findChildren(QPushButton) if b.text() == i18n.tr(key))
            assert not btn.isEnabled()
        rendered.append(True)
        return 0

    monkeypatch.setattr(QDialog, "exec", inspect_dialog)
    try:
        i18n.set_language("pt_BR")
        save_sync_dialog.open_save_sync_dialog(win, folder_override=folder)
        assert rendered == [True]
        assert before == {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    finally:
        i18n.set_language(previous)
        win.close()


def test_saves_can_open_existing_network_backups_without_starting_a_share(tmp_path: Path, monkeypatch) -> None:
    win = _make_offscreen_window(tmp_path, monkeypatch)
    open_review = mock.Mock()
    monkeypatch.setattr(save_sync_dialog, "open_save_sync_dialog", open_review)
    monkeypatch.setattr("home2play.ui_sync_page.saves_dir", lambda: tmp_path)
    share = mock.Mock()
    monkeypatch.setattr("home2play.ui_dialogs.lan_sync_dialog.open_lan_sync_dialog", share)
    try:
        win.sync_page.act_network_backups.trigger()
        open_review.assert_called_once_with(win, folder_override=tmp_path / "lan_sync_replica")
        share.assert_not_called()
        assert not (tmp_path / "lan_sync_replica").exists()
    finally:
        win.close()
