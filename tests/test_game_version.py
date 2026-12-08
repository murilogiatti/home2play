"""Versions are derived from the current local game, not a runner, folder name, or a store's latest."""

from __future__ import annotations

import json
from pathlib import Path

import vdf
from PySide6.QtWidgets import QApplication

from home2play.game_version import GameVersion, installed_game_version, steam_builds
from home2play.i18n import tr
from home2play.launcher_scan import ExternalLauncherGame
from home2play.ui_workers_library import compute_library_runner_labels
from tests.test_ui_lifecycle import _drain, _make_window


def test_steam_uses_installed_manifest_not_an_unrelated_or_incomplete_title(tmp_path: Path) -> None:
    steamapps = tmp_path / "steamapps"
    game_dir = steamapps / "common" / "Local Title"
    game_dir.mkdir(parents=True)
    exe = game_dir / "game.x86_64"
    exe.touch()

    def state(appid: str, name: str, flags: str, build: str) -> None:
        data = {"AppState": {"appid": appid, "installdir": name, "StateFlags": flags, "buildid": build}}
        (steamapps / f"appmanifest_{appid}.acf").write_text(vdf.dumps(data, pretty=True))

    state("81", "Unrelated", "4", "200")
    state("82", game_dir.name, "2", "99999")
    assert installed_game_version(exe, steam_builds([exe])) is None
    state("82", game_dir.name, "4", "84042")
    assert installed_game_version(exe, steam_builds([exe])) == GameVersion("steam", build="84042")
    state("83", game_dir.name, "4", "74327")
    assert installed_game_version(exe, steam_builds([exe])) is None


def test_gog_uses_current_info_and_never_guesses_from_setup_names(tmp_path: Path) -> None:
    game_dir = tmp_path / "GOG Game - v9"
    game_dir.mkdir()
    exe = game_dir / "game.exe"
    exe.touch()
    (game_dir / "setup_game_v9_(84042).exe").touch()
    assert installed_game_version(exe, {}, game_dir=game_dir) is None
    meta = game_dir / "goggame-12345.info"
    meta.write_text(json.dumps({"gameId": "12345", "version": "1.2", "buildId": "58465618714994950"}))
    assert installed_game_version(exe, {}) == GameVersion("gog", "1.2", "58465618714994950")
    meta.write_text(json.dumps({"gameId": "99999", "version": "2.1"}))
    assert installed_game_version(exe, {}) is None
    meta.write_text(json.dumps({"gameId": "12345", "version": "1.3.25"}))
    assert installed_game_version(exe, {}) == GameVersion("gog", "1.3.25")


def test_portable_renpy_and_external_have_local_only_versions(tmp_path: Path) -> None:
    exe = tmp_path / "game.exe"
    exe.touch()
    script = tmp_path / "game" / "options.rpy"
    script.parent.mkdir()
    script.write_text('define config.version = "1.3.25"\ndefine config.name = _("Demo")\n')
    assert installed_game_version(exe, {}, game_dir=tmp_path) == GameVersion("renpy", "1.3.25")
    script.write_text('define config.version = unknown_function()\ndefine config.version_tuple = (8, 3, 7)\n')
    assert installed_game_version(exe, {}, game_dir=tmp_path) is None
    assert installed_game_version(exe, {}, launcher_version="Live-2.5.1") == GameVersion("heroic", "Live-2.5.1")


def test_library_details_and_tooltip_show_version_or_unknown_not_the_runner(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        _drain(win, app)
        game_root = tmp_path / "game"
        game_root.mkdir()
        exe = game_root / "game.exe"
        exe.touch()
        known = ExternalLauncherGame(
            "heroic", "Epic Game", exe, game_root, None, "wine", runtime="GE-Proton11", installed_version="1.5.2",
        )
        unknown = ExternalLauncherGame("bottles", "Unknown Game", exe, game_root, None, "wine", runtime="GE-Proton11")
        detected = [known, unknown]
        labels = compute_library_runner_labels(None, [], [], detected)
        win._apply_shortcuts_data(None, [], [], detected, "", runner_labels=labels)
        for row in range(win.shortcuts_list.rowCount()):
            name = win.shortcuts_list.item(row, 0)
            win.shortcuts_list.setCurrentCell(row, 0)
            win._update_library_details()
            expected = (tr("library.game_version", value="1.5.2") + " (Heroic / Epic)"
                        if name.text() == "Epic Game" else tr("library.game_version_unknown"))
            assert expected in name.toolTip()
            assert expected in win.lbl_library_details.text()
            assert "GE-Proton11" not in win.lbl_library_details.text()
    finally:
        _drain(win, app)
        win.close()
        app.processEvents()
