"""Bulk OptiScaler for Steam shortcuts and Steam store games, plus Steam restart and Gaming Mode guards."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest
import vdf

from home2play import optiscaler as opti
from home2play import standalone, standalone_launch, steam_compat, steam_vdf
from home2play.steam_paths import SteamPaths
from home2play.ui_dialogs import optiscaler_bulk_dialog
from home2play.ui_dialogs import optiscaler_bulk_dialog as bulk
from home2play.vdf_queue import QueuedVdfEdit, VdfEditQueue

PE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40


def _payload(root: Path) -> Path:
    payload = root / "payload"
    (payload / "D3D12_Optiscaler").mkdir(parents=True)
    (payload / "OptiScaler.dll").write_bytes(b"OPTI")
    (payload / "OptiScaler.ini").write_text("[Upscalers]\n", encoding="utf-8")
    (payload / "nvngx.dll").write_bytes(b"NV")
    (payload / "D3D12_Optiscaler" / "D3D12Core.dll").write_bytes(b"D3D")
    return payload


def _steam(tmp_path: Path) -> SteamPaths:
    root = tmp_path / "steam"
    user = root / "userdata" / "1"
    (user / "config").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    paths = SteamPaths(
        steam_root=root,
        user_id="1",
        userdata_dir=user,
        shortcuts_vdf=user / "config" / "shortcuts.vdf",
        grid_dir=user / "config" / "grid",
        config_vdf=root / "config" / "config.vdf",
        compatdata_dir=root / "steamapps" / "compatdata",
    )
    paths.localconfig_vdf.write_text(
        vdf.dumps({"UserLocalConfigStore": {"Software": {"Valve": {"Steam": {"apps": {"10": {"x": "1"}}}}}}}),
        encoding="utf-8",
    )
    return paths


def _store_game(paths: SteamPaths, appid: int = 500, name: str = "Store Game") -> Path:
    sa = paths.steam_root / "steamapps"
    game = sa / "common" / "StoreGame"
    game.mkdir(parents=True)
    (game / "StoreGame.exe").write_bytes(PE)
    (sa / f"appmanifest_{appid}.acf").write_text(
        vdf.dumps({"AppState": {"appid": str(appid), "name": name, "installdir": "StoreGame"}}), encoding="utf-8"
    )
    (sa / "compatdata" / str(appid) / "pfx").mkdir(parents=True)
    return game


def _shortcut_game(tmp_path: Path, paths: SteamPaths) -> Path:
    game = tmp_path / "Shortcut Game"
    game.mkdir()
    (game / "Game.exe").write_bytes(PE)
    data = {
        "shortcuts": {
            "0": {
                "appid": steam_vdf.compute_shortcut_appid(f'"{game / "Game.exe"}"', "Shortcut Game")[1],
                "AppName": "Shortcut Game",
                "Exe": f'"{game / "Game.exe"}"',
                "StartDir": f'"{game}"',
                "icon": "",
                "LaunchOptions": "gamemoderun %command%",
            },
            "1": {"appid": 1, "AppName": "Linux thing", "Exe": "/usr/bin/foo", "StartDir": "/", "LaunchOptions": ""},
        }
    }
    paths.shortcuts_vdf.write_bytes(vdf.binary_dumps(data))
    return game


def test_localconfig_launch_options_roundtrip(tmp_path: Path) -> None:
    paths = _steam(tmp_path)
    assert steam_compat.get_steam_app_launch_options(paths, 500) == ""
    assert steam_compat.set_steam_app_launch_options(paths, 500, 'WINEDLLOVERRIDES="dxgi=n,b" %command%')
    assert steam_compat.get_steam_app_launch_options(paths, 500) == 'WINEDLLOVERRIDES="dxgi=n,b" %command%'
    assert list(paths.localconfig_vdf.parent.glob("localconfig.vdf.*.deckinstall.bak"))  # backup first
    text = paths.localconfig_vdf.read_text(encoding="utf-8")
    assert '"x"' in text  # other apps untouched


def test_list_steam_library_games_needs_prefix_and_exe(tmp_path: Path) -> None:
    paths = _steam(tmp_path)
    _store_game(paths)
    sa = paths.steam_root / "steamapps"
    (sa / "common" / "NativeGame").mkdir(parents=True)
    (sa / "appmanifest_600.acf").write_text(
        vdf.dumps({"AppState": {"appid": "600", "name": "Native", "installdir": "NativeGame"}}), encoding="utf-8"
    )
    games = steam_compat.list_steam_library_games(paths)
    assert [(g.appid, g.name, g.exe_path.name) for g in games] == [(500, "Store Game", "StoreGame.exe")]


def test_bulk_lists_shortcuts_and_store_games_and_writes_all_at_once(tmp_path: Path) -> None:
    paths = _steam(tmp_path)
    _store_game(paths)
    sc_game = _shortcut_game(tmp_path, paths)
    targets = bulk._collect_targets(paths)
    assert sorted((t.source, t.name) for t in targets) == [("shortcut", "Shortcut Game"), ("steam", "Store Game")]

    with mock.patch.object(opti, "ensure_optiscaler", return_value=_payload(tmp_path)):
        outcomes, writes = bulk._install_files(targets, remove=False, backend="auto")
    assert {o.status for o in outcomes} == {"installed"}
    assert (sc_game / "dxgi.dll").is_file()
    assert all('WINEDLLOVERRIDES="dxgi=n,b"' in w[3] for w in writes)
    assert any("gamemoderun" in w[3] for w in writes if w[0] == "shortcut")  # existing options kept

    assert bulk._write_vdf(paths, writes) == []
    shortcut = steam_vdf.load_shortcuts(paths.shortcuts_vdf)[0]
    assert "dxgi=n,b" in shortcut.launch_options
    assert "dxgi=n,b" in steam_compat.get_steam_app_launch_options(paths, 500)


def test_queue_applies_store_game_launch_options(tmp_path: Path) -> None:
    paths = _steam(tmp_path)
    paths.shortcuts_vdf.write_bytes(vdf.binary_dumps({"shortcuts": {}}))
    q = VdfEditQueue()
    q.enqueue(QueuedVdfEdit("set_app_launch_options:500", "set_app_launch_options", 500, "G", {"launch_options": "a"}))
    q.enqueue(QueuedVdfEdit("set_app_launch_options:500", "set_app_launch_options", 500, "G", {"launch_options": "b"}))
    assert q.pending_count() == 1
    assert q.apply_all(paths).errors == []
    assert steam_compat.get_steam_app_launch_options(paths, 500) == "b"


def test_shutdown_refuses_in_gaming_mode() -> None:
    with (
        mock.patch.object(steam_vdf, "is_steam_running", return_value=True),
        mock.patch.object(steam_vdf, "is_gamescope_session", return_value=True),
        mock.patch.object(steam_vdf.subprocess, "run") as run,
        pytest.raises(steam_vdf.SteamGamingModeError),
    ):
        steam_vdf.shutdown_steam()
    run.assert_not_called()


def test_start_steam_uses_clean_env_and_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APPDIR", "/tmp/.mount_X")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/.mount_X/usr/lib:/usr/lib")
    monkeypatch.setenv("QT_QPA_PLATFORMTHEME", "xdgdesktopportal")
    monkeypatch.setenv("PYTHONHOME", "/tmp/.mount_X/usr")
    states = iter([False, False])  # then running for good
    ticks = iter(range(0, 1000, 2))
    with (
        mock.patch.object(steam_vdf, "is_steam_running", side_effect=lambda: next(states, True)),
        mock.patch.object(steam_vdf, "is_gamescope_session", return_value=False),
        mock.patch.object(steam_vdf, "steam_command", return_value=["/usr/bin/steam"]),
        mock.patch.object(steam_vdf.subprocess, "Popen") as popen,
        mock.patch.object(steam_vdf.time, "sleep"),
        mock.patch.object(steam_vdf.time, "monotonic", side_effect=lambda: float(next(ticks))),
    ):
        assert steam_vdf.start_steam() is True
    kwargs = popen.call_args.kwargs
    env = kwargs["env"]
    assert kwargs["start_new_session"] is True
    assert "APPDIR" not in env and "PYTHONHOME" not in env and "QT_QPA_PLATFORMTHEME" not in env
    assert env["LD_LIBRARY_PATH"] == "/usr/lib"


def test_start_steam_reports_failure_and_skips_gaming_mode() -> None:
    with (
        mock.patch.object(steam_vdf, "is_steam_running", return_value=False),
        mock.patch.object(steam_vdf, "is_gamescope_session", return_value=True),
        mock.patch.object(steam_vdf.subprocess, "Popen") as popen,
    ):
        assert steam_vdf.start_steam() is False
    popen.assert_not_called()
    with (
        mock.patch.object(steam_vdf, "is_steam_running", return_value=False),
        mock.patch.object(steam_vdf, "is_gamescope_session", return_value=False),
        mock.patch.object(steam_vdf.subprocess, "Popen"),
        mock.patch.object(steam_vdf.time, "sleep"),
    ):
        assert steam_vdf.start_steam(wait_seconds=0.0) is False


def test_qt_environment_no_portal_in_gaming_mode() -> None:
    from home2play.steam_paths import configure_qt_environment

    env = {"XDG_CURRENT_DESKTOP": "gamescope", "DISPLAY": ":0", "QT_QPA_PLATFORMTHEME": "xdgdesktopportal"}
    configure_qt_environment(env)
    assert "QT_QPA_PLATFORMTHEME" not in env and env["QT_QPA_PLATFORM"] == "xcb;wayland"

    env = {"GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0", "QT_QPA_PLATFORM": "wayland"}
    configure_qt_environment(env)
    assert env == {"GAMESCOPE_WAYLAND_DISPLAY": "gamescope-0", "QT_QPA_PLATFORM": "wayland"}  # user choice wins

    env = {"XDG_CURRENT_DESKTOP": "KDE", "DBUS_SESSION_BUS_ADDRESS": "unix:path=/x"}
    configure_qt_environment(env)
    assert env["QT_QPA_PLATFORMTHEME"] == "xdgdesktopportal" and "QT_QPA_PLATFORM" not in env

    env = {"XDG_CURRENT_DESKTOP": "KDE"}
    configure_qt_environment(env)
    assert "QT_QPA_PLATFORMTHEME" not in env  # no D-Bus: no portal



def test_start_steam_ignores_bootstrap_that_dies() -> None:
    states = iter([False, True, False])  # not running, bootstrap appears, then exits
    clock = iter([0.0, 1.0, 2.0, 30.0])
    with (
        mock.patch.object(steam_vdf, "is_steam_running", side_effect=lambda: next(states, False)),
        mock.patch.object(steam_vdf, "is_gamescope_session", return_value=False),
        mock.patch.object(steam_vdf, "steam_command", return_value=["/usr/bin/steam"]),
        mock.patch.object(steam_vdf.subprocess, "Popen"),
        mock.patch.object(steam_vdf.time, "sleep"),
        mock.patch.object(steam_vdf.time, "monotonic", side_effect=lambda: next(clock, 99.0)),
    ):
        assert steam_vdf.start_steam() is False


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


def test_optiscaler_bulk_attaches_owned_shortcut_to_managed_game(tmp_path: Path) -> None:
    paths = _steam_paths(tmp_path)
    sa_dir = tmp_path / "src_opti"
    sa_dir.mkdir(parents=True)
    exe = sa_dir / "game.exe"
    exe.write_bytes(PE)
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        sa = standalone.install_standalone_game("OptiGame", exe, sa_dir)
    appid = steam_vdf.add_or_update_shortcut(
        paths, "OptiGame", sa.exe_path, sa.game_dir, launch_options="gamemoderun %command%"
    )

    with mock.patch.object(optiscaler_bulk_dialog, "list_standalone_games", return_value=[sa]):
        targets = optiscaler_bulk_dialog._collect_targets(paths)
    assert len(targets) == 1
    assert targets[0].source == "deckinstall"
    assert targets[0].steam_shortcut is not None and targets[0].steam_shortcut.appid_u32 == appid

    payload = tmp_path / "opti_payload"
    (payload / "D3D12_Optiscaler").mkdir(parents=True)
    (payload / "OptiScaler.dll").write_bytes(b"OPTI")
    (payload / "OptiScaler.ini").write_text("[Upscalers]\n", encoding="utf-8")
    (payload / "nvngx.dll").write_bytes(b"NV")
    (payload / "D3D12_Optiscaler" / "D3D12Core.dll").write_bytes(b"D3D")

    with mock.patch.object(opti, "ensure_optiscaler", return_value=payload):
        outcomes, writes = optiscaler_bulk_dialog._install_files(targets, remove=False, backend="auto")
    assert len(outcomes) == 1 and outcomes[0].status == "installed"
    assert len(writes) == 1 and writes[0][0] == "shortcut" and writes[0][1] == appid
    assert "dxgi=n,b" in writes[0][3] and "gamemoderun" in writes[0][3]
