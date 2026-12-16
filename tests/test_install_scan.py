"""Offscreen integration tests for Install search settings and remembered decisions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import pe_exe_bytes
from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication, QDialog, QPushButton

from home2play import scanner, ui
from home2play.i18n import tr
from home2play.ui_dialogs import configure_game_dialog


@pytest.fixture
def install_window(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    home = tmp_path / "alex"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(ui.MainWindow, "_maybe_start_initial_scan", lambda self: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_shortcuts", lambda self, **kwargs: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_libraries", lambda self: None)
    monkeypatch.setattr(ui.MainWindow, "_start_mount_poll", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    win._smoke = False
    win.settings = QSettings(str(tmp_path / "test.ini"), QSettings.Format.IniFormat)
    try:
        yield app, win, home
    finally:
        assert ui._wait_for_workers(app, win, 5)
        win._smoke = True
        win.close()


def _program(folder: Path, marker: bool = False) -> Path:
    folder.mkdir(parents=True)
    (folder / "App.exe").write_bytes(pe_exe_bytes())
    if marker:
        (folder / "goggame-1.info").write_text("{}", encoding="utf-8")
    return folder


def _names(win: ui.MainWindow) -> set[str]:
    return {game.name for game in win._detected_games}


def _choose(win: ui.MainWindow, name: str) -> None:
    table = win.games_list
    row = next(i for i in range(table.rowCount()) if table.item(i, 0).text() == name)
    table.setCurrentCell(row, 0)


def test_install_decisions_change_list_and_can_be_undone(install_window, monkeypatch) -> None:
    app, win, home = install_window
    game = _program(home / "Games" / "Adventure", marker=True)
    tool = _program(home / "Games" / "Editor")
    win._refresh_games()
    assert ui._wait_for_workers(app, win, 5)
    assert _names(win) == {"Adventure"}
    assert win.games_list.item(0, 2).text() == "GOG"
    _choose(win, "Adventure")
    assert win.btn_scan_classify.text() == tr("scan_folders.not_game")
    win.btn_scan_classify.click()
    assert _names(win) == set()
    assert win.games_list.item(0, 0).text() == tr("add.only_other_programs")
    win.chk_show_other_programs.setChecked(True)
    assert _names(win) == {"Adventure", "Editor"}
    _choose(win, "Editor")
    assert win.btn_scan_classify.text() == tr("scan_folders.game")
    win.btn_scan_classify.click()
    assert win.games_list.item(win.games_list.currentRow(), 2).text() == tr("add.marked_by_you")
    _choose(win, "Adventure")
    win.btn_scan_ignore.click()
    assert _names(win) == {"Editor"}
    game_key = f"path:{game}"
    tool_key = f"path:{tool}"
    assert json.loads(win.settings.value("scan_folders/decisions")) == {game_key: "ignore", tool_key: "game"}

    win._refresh_games()
    assert ui._wait_for_workers(app, win, 5)
    assert _names(win) == {"Editor"}

    def undo_in_dialog(dialog: QDialog) -> int:
        buttons = dialog.findChildren(QPushButton)
        undo = next(b for b in buttons if b.text() == tr("scan_folders.undo") and str(game) in b.accessibleName())
        undo.click()
        assert _names(win) == {"Adventure", "Editor"}
        assert json.loads(win.settings.value("scan_folders/decisions")) == {tool_key: "game"}
        assert json.loads(win.settings.value("scan_folders/decision_paths")) == {tool_key: str(tool)}
        return 0

    monkeypatch.setattr(QDialog, "exec", undo_in_dialog)
    configure_game_dialog.open_scan_folders_dialog(win)


def test_disk_suggestion_adds_root_and_poll_notifies_once(install_window, tmp_path, monkeypatch) -> None:
    app, win, _home = install_window
    disk = tmp_path / "External"
    _program(disk / "Adventure", marker=True)
    other = tmp_path / "Other Disk"
    other.mkdir()
    mounted: list[Path] = []
    calls = []
    monkeypatch.setattr(ui, "mounted_disks", lambda _info: mounted[:])
    monkeypatch.setattr(configure_game_dialog, "mounted_disks", lambda: mounted[:])
    monkeypatch.setattr(ui, "folder_keys", lambda paths, _info: {path: "uuid:disk-id:." for path in paths})
    monkeypatch.setattr(win, "notify", lambda msg, kind: calls.append((msg, kind)))

    def poll() -> None:
        win._poll_mounted_disks()
        assert ui._wait_for_workers(app, win, 5)

    poll()
    mounted.append(disk)
    poll()
    assert calls == [(tr("scan_folders.disk_notice", name=disk.name), "info")]
    mounted.clear()
    poll()
    mounted.append(other)
    poll()
    win._known_scan_disks.clear()  # state on startup, with saved notifications
    poll()
    win._smoke = True
    win._known_scan_disks.clear()
    win.settings.remove("scan_folders/notified_disks")
    poll()
    assert len(calls) == 1
    win._smoke = False
    mounted[:] = [disk]

    def add_in_dialog(dialog: QDialog) -> int:
        button = next(b for b in dialog.findChildren(QPushButton) if b.text() == tr("scan_folders.add_disk"))
        button.click()
        assert win._enabled_scan_roots() == [disk]
        return 0

    monkeypatch.setattr(QDialog, "exec", add_in_dialog)
    configure_game_dialog.open_scan_folders_dialog(win)
    assert ui._wait_for_workers(app, win, 5)
    assert _names(win) == {"Adventure"}
    poll()
    assert len(calls) == 1

    def covered_in_dialog(dialog: QDialog) -> int:
        assert all(b.text() != tr("scan_folders.add_disk") for b in dialog.findChildren(QPushButton))
        return 0

    monkeypatch.setattr(QDialog, "exec", covered_in_dialog)
    configure_game_dialog.open_scan_folders_dialog(win)


def test_chosen_folder_with_a_loose_installer_still_lists_its_games(tmp_path) -> None:
    from conftest import pe_exe_bytes as exe

    downloads = tmp_path / "Downloads"
    downloads.mkdir()
    (downloads / "tool-installer.exe").write_bytes(exe())  # a loose program, not a game
    _program(downloads / "Adventure", marker=True)
    found = {g.name: g.looks_like_game for g in scanner.scan_all_games([downloads])}
    assert found.get("Adventure") is True

    game = _program(tmp_path / "Racing", marker=True)  # a chosen folder that is a game itself
    (game / "Engine" / "Binaries").mkdir(parents=True)
    (game / "Engine" / "Binaries" / "Racing-Win64.exe").write_bytes(exe())
    found = [g.name for g in scanner.scan_all_games([game])]
    assert found == ["Racing"]  # one game, not its parts
