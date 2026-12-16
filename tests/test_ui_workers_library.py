"""Tests for home2play.ui_workers_library."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import vdf

from home2play import steam_vdf, ui_workers_library
from home2play.steam_paths import SteamPaths


def _steam_paths(tmp_path: Path) -> SteamPaths:
    root = tmp_path / "steam"
    user = root / "userdata" / "1"
    (user / "config").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "steamapps" / "compatdata").mkdir(parents=True)
    paths = SteamPaths(
        steam_root=root,
        user_id="1",
        userdata_dir=user,
        shortcuts_vdf=user / "config" / "shortcuts.vdf",
        grid_dir=user / "config" / "grid",
        config_vdf=root / "config" / "config.vdf",
        compatdata_dir=root / "steamapps" / "compatdata",
    )
    paths.shortcuts_vdf.write_bytes(vdf.binary_dumps({"shortcuts": {}}))
    return paths


def test_remove_shortcut_worker_restarts_before_done(tmp_path: Path) -> None:
    events: list[str] = []
    paths = _steam_paths(tmp_path)
    appid = steam_vdf.add_or_update_shortcut(paths, "RM", tmp_path / "rm.exe", tmp_path)
    sc = steam_vdf.load_shortcuts(paths.shortcuts_vdf)[0]
    worker = ui_workers_library.RemoveShortcutWorker(paths, sc)
    assert worker.restart_failed is False and worker.restart_if_was_running is True
    worker.done.connect(lambda ok: events.append(f"done:{ok}"))
    with (
        mock.patch.object(ui_workers_library, "is_steam_running", side_effect=[True, False]),
        mock.patch.object(ui_workers_library, "shutdown_steam", return_value=True),
        mock.patch.object(ui_workers_library, "start_steam", side_effect=lambda: (events.append("start"), False)[1]),
    ):
        worker.run()
    assert events == ["start", "done:True"]
    assert worker.restart_failed is True
    assert steam_vdf.load_shortcuts(paths.shortcuts_vdf) == []
    assert appid


def test_extracted_appimage_keeps_nested_launcher_off_fuse(tmp_path: Path, monkeypatch) -> None:
    from home2play.fsutil import clean_child_env

    monkeypatch.setenv("APPIMAGE", str(tmp_path / "home2play.AppImage"))
    monkeypatch.delenv("APPIMAGE_EXTRACT_AND_RUN", raising=False)
    monkeypatch.setenv("APPDIR", "/tmp/.mount_home2play")
    assert "APPIMAGE_EXTRACT_AND_RUN" not in ui_workers_library._standalone_launcher_env()
    monkeypatch.setenv("APPDIR", "/tmp/appimage_extracted_123")
    env = ui_workers_library._standalone_launcher_env()
    assert env["APPIMAGE_EXTRACT_AND_RUN"] == "1"
    assert "APPDIR" not in env and "APPIMAGE" not in env
    assert "APPIMAGE_EXTRACT_AND_RUN" not in clean_child_env(env)
