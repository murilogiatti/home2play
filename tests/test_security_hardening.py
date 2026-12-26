"""Security and reliability regression tests for v0.44.3 audit hardening."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest
import vdf

from home2play import extractor, installer_runner, optiscaler, steam_paths, steam_prefixes, steam_vdf, uninstall
from home2play.standalone import StandaloneGame
from home2play.vdf_queue import QueuedVdfEdit, VdfEditQueue


def test_gog_extract_does_not_overwrite_existing_non_empty_game_dir(tmp_path: Path) -> None:
    dest_root = tmp_path / "Games"
    existing = dest_root / "MyGame"
    existing.mkdir(parents=True)
    user_save = existing / "save.dat"
    user_save.write_bytes(b"precious-user-save")

    setup = tmp_path / "setup_mygame.exe"
    setup.write_bytes(b"MZ" + b"\x00" * 64)

    class _FakeProc:
        def __init__(self, out_dir: Path) -> None:
            app = out_dir / "app"
            app.mkdir(parents=True, exist_ok=True)
            (app / "save.dat").write_bytes(b"fresh-default-save")
            (app / "game.exe").write_bytes(b"MZ")
            self.stdout = mock.MagicMock()
            self.stdout.readline.return_value = b""
            self.returncode = 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _fake_popen(cmd: list[str], **_kwargs: object) -> _FakeProc:
        out_dir = Path(cmd[cmd.index("--output-dir") + 1])
        return _FakeProc(out_dir)

    with (
        mock.patch("shutil.which", return_value="/usr/bin/innoextract"),
        mock.patch.object(installer_runner, "check_disk_space"),
        mock.patch.object(installer_runner, "_drain_stream_lines", return_value=0),
        mock.patch("subprocess.Popen", side_effect=_fake_popen),
    ):
        result_dir = extractor.extract_gog_installer(setup, dest_root, "MyGame")

    assert result_dir != existing
    assert result_dir.name == "MyGame (2)"
    assert user_save.read_bytes() == b"precious-user-save"
    assert (result_dir / "game.exe").is_file()


def test_prefix_unconventional_saves_detects_drive_c_root_and_program_files(tmp_path: Path) -> None:
    # 1. File directly under drive_c/
    pfx1 = tmp_path / "pfx1"
    (pfx1 / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    assert steam_prefixes._prefix_has_unconventional_saves(pfx1) is False
    (pfx1 / "drive_c" / "save.dat").write_bytes(b"root-save")
    assert steam_prefixes._prefix_has_unconventional_saves(pfx1) is True

    # 2. Game folder under Program Files (outside standard Windows system dirs)
    pfx2 = tmp_path / "pfx2"
    (pfx2 / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    (pfx2 / "drive_c" / "Program Files" / "Common Files").mkdir(parents=True)
    (pfx2 / "drive_c" / "Program Files" / "Common Files" / "wine.dll").write_bytes(b"sys")
    assert steam_prefixes._prefix_has_unconventional_saves(pfx2) is False
    game_pf = pfx2 / "drive_c" / "Program Files" / "MyIndieGame"
    game_pf.mkdir(parents=True)
    (game_pf / "slot1.sav").write_bytes(b"portable-save")
    assert steam_prefixes._prefix_has_unconventional_saves(pfx2) is True


def test_uninstall_locks_game_files_when_protected_prefix_is_nested(tmp_path: Path) -> None:
    games_root = tmp_path / "Games"
    game_dir = games_root / "NestedPfxGame"
    nested_pfx = game_dir / "local_prefix"
    nested_pfx.mkdir(parents=True)
    exe = game_dir / "game.exe"
    exe.write_bytes(b"MZ")
    launcher = game_dir / "launch.sh"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")

    game = StandaloneGame(
        name="NestedPfxGame",
        game_dir=game_dir,
        exe_path=exe,
        prefix_dir=nested_pfx,
        proton_name="Proton",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=launcher,
        desktop_file=tmp_path / "app.desktop",
        desktop_shortcut=None,
        meta={},
    )
    with mock.patch.object(uninstall, "_games_roots", return_value=[games_root]):
        plan = uninstall.plan_uninstall(game)

    pfx_item = plan.item(uninstall.PREFIX)
    game_item = plan.item(uninstall.GAME_FILES)
    assert pfx_item is not None and pfx_item.locked is True
    assert game_item is not None and game_item.locked is True and game_item.checked is False


def test_optiscaler_removal_preserves_dll_replaced_by_game_update(tmp_path: Path) -> None:
    exe_dir = tmp_path / "game"
    exe_dir.mkdir()
    dxgi = exe_dir / "dxgi.dll"
    ini = exe_dir / "OptiScaler.ini"
    bak = exe_dir / "dxgi.dll.deckinstall.bak"
    dxgi.write_bytes(b"optiscaler-v1-proxy")
    ini.write_bytes(b"[Upscalers]\n")
    bak.write_bytes(b"old-pre-optiscaler-dll")

    state = optiscaler.OptiScalerState(
        proxy_dll="dxgi",
        backend="auto",
        version="0.7.7",
        exe_dir=exe_dir,
        installed_files=[dxgi, ini],
        backed_up_files=[dxgi],
        added_override="dxgi=n,b",
    )
    optiscaler._write_state_manifest(state)
    loaded = optiscaler._read_state_manifest(exe_dir)
    assert loaded is not None and "dxgi.dll" in loaded.installed_hashes

    # Simulate a game update replacing dxgi.dll with a newer game DLL
    dxgi.write_bytes(b"newer-game-update-dll")
    removed, restored = optiscaler._remove_state_files(loaded)

    # OptiScaler.ini was unchanged -> removed; updated dxgi.dll -> preserved and NOT overwritten by old .bak!
    assert removed == 1
    assert restored == 0
    assert not ini.exists()
    assert dxgi.read_bytes() == b"newer-game-update-dll"
    assert bak.exists()


def test_vdf_queue_detects_steam_launch_options_conflict(tmp_path: Path) -> None:
    userdata = tmp_path / "userdata" / "12345"
    cfg_dir = userdata / "config"
    cfg_dir.mkdir(parents=True)
    shortcuts_vdf = cfg_dir / "shortcuts.vdf"
    config_vdf = tmp_path / "config" / "config.vdf"
    config_vdf.parent.mkdir(parents=True)
    config_vdf.write_text('"InstallConfigStore" {}', encoding="utf-8")

    appid_u32 = 0x80001234
    appid_i32 = appid_u32 - 0x100000000
    shortcuts_vdf.write_bytes(
        vdf.binary_dumps(
            {
                "shortcuts": {
                    "0": {
                        "appid": appid_i32,
                        "AppName": "MyGame",
                        "Exe": '"/games/mygame/game.exe"',
                        "StartDir": '"/games/mygame"',
                        "LaunchOptions": "OLD_OPT=1 %command%",
                    }
                }
            }
        )
    )
    paths = steam_paths.SteamPaths(
        steam_root=tmp_path,
        user_id="12345",
        userdata_dir=userdata,
        shortcuts_vdf=shortcuts_vdf,
        grid_dir=cfg_dir / "grid",
        config_vdf=config_vdf,
        compatdata_dir=tmp_path / "compatdata",
    )

    # User changes LaunchOptions directly in Steam after DeckInstall queued an edit
    steam_vdf.update_shortcut_launch_options(paths, appid_u32, "USER_NEW_OPT=1 %command%")

    queue = VdfEditQueue(tmp_path / "queue.json")
    queue.enqueue(
        QueuedVdfEdit(
            edit_id=f"set_launch_options:{appid_u32}",
            op="set_launch_options",
            appid_u32=appid_u32,
            label="MyGame",
            payload={
                "launch_options": "DECKINSTALL_OPT=1 %command%",
                "expected_launch_options": "OLD_OPT=1 %command%",
            },
        )
    )

    with pytest.raises(steam_vdf.LaunchOptionsConflictError):
        VdfEditQueue._dispatch_edit(paths, queue.list_pending()[0])

    # Steam's newer launch options were NOT overwritten
    after = vdf.binary_loads(shortcuts_vdf.read_bytes())
    assert after["shortcuts"]["0"]["LaunchOptions"] == "USER_NEW_OPT=1 %command%"


def test_vdf_shortcut_rejects_control_chars_and_allows_unicode(tmp_path: Path) -> None:
    steam_root = tmp_path / "steam"
    cfg_dir = steam_root / "userdata" / "12345" / "config"
    cfg_dir.mkdir(parents=True)
    paths = steam_paths.SteamPaths(
        steam_root=steam_root,
        user_id="12345",
        userdata_dir=steam_root / "userdata" / "12345",
        shortcuts_vdf=cfg_dir / "shortcuts.vdf",
        config_vdf=steam_root / "config" / "config.vdf",
        compatdata_dir=steam_root / "steamapps" / "compatdata",
        grid_dir=cfg_dir / "grid",
    )
    exe = tmp_path / "game.exe"
    exe.write_bytes(b"MZ")

    appid = steam_vdf.add_or_update_shortcut(
        paths,
        app_name="Ação Épica 🎮",
        exe_path=exe,
        launch_options="MANGOHUD=1 %command%",
        enable_proton=False,
    )
    before_bytes = paths.shortcuts_vdf.read_bytes()
    loaded = vdf.binary_loads(before_bytes)
    assert loaded["shortcuts"]["0"]["AppName"] == "Ação Épica 🎮"

    for bad_name in ("Jogo\x00\x08\x00evil", "Jogo\nEvil"):
        with pytest.raises(ValueError):
            steam_vdf.add_or_update_shortcut(
                paths, app_name=bad_name, exe_path=exe, enable_proton=False
            )
        assert paths.shortcuts_vdf.read_bytes() == before_bytes

    for bad_opts in ("FOO=1\x00BAR=2 %command%", "FOO=1\nBAR=2 %command%"):
        with pytest.raises(ValueError):
            steam_vdf.add_or_update_shortcut(
                paths,
                app_name="Normal Game",
                exe_path=exe,
                launch_options=bad_opts,
                enable_proton=False,
            )
        assert paths.shortcuts_vdf.read_bytes() == before_bytes

        with pytest.raises(ValueError):
            steam_vdf.update_shortcut_launch_options(paths, appid, bad_opts)
        assert paths.shortcuts_vdf.read_bytes() == before_bytes


def test_scan_all_games_skips_root_symlinks(tmp_path: Path) -> None:
    from home2play import scanner

    disk_root = tmp_path / "sdcard"
    disk_root.mkdir()
    real_dir = disk_root / "RealGame"
    real_dir.mkdir()
    outside_dir = tmp_path / "outside_secret"
    outside_dir.mkdir()
    (disk_root / "LinkToOutside").symlink_to(outside_dir)

    scanned: list[Path] = []

    def _fake_scan(folder: Path, _should_stop: object = None, *, deadline=None) -> None:
        scanned.append(folder)
        return None

    with mock.patch.object(scanner, "scan_game_folder", side_effect=_fake_scan):
        scanner.scan_all_games(roots=[disk_root])

    assert scanned == [real_dir]
