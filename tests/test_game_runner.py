"""Tests for game_runner, stub launch.sh, CLI `run <uid>`, and migration."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest
from launcher_fixtures import PE, fake_umu_run

from home2play import cli, game_runner, standalone
from home2play.launch_presets import apply_launch_presets
from home2play.manifest import MANIFEST_V2


def _install(
    tmp_path: Path,
    name: str,
    runner_body: str = "exit 0\n",
    *,
    launch_options: str = "",
    winedlloverrides: str = "",
    steam_appid: int | None = None,
) -> standalone.StandaloneGame:
    src = tmp_path / "Downloads" / name
    src.mkdir(parents=True, exist_ok=True)
    exe = src / "Game.exe"
    exe.write_bytes(PE)
    with (
        fake_umu_run(tmp_path, runner_body),
        mock.patch.object(standalone, "resolve_game_icon", return_value=None),
    ):
        return standalone.install_standalone_game(
            name,
            exe,
            src,
            launch_options=launch_options,
            winedlloverrides=winedlloverrides,
            steam_appid=steam_appid,
        )


def test_run_game_presets_env_args_and_clean_child_env(tmp_path: Path) -> None:
    opts = apply_launch_presets(
        launch_options="PROTON_LOCAL_SHADER_CACHE=0 %command% --windowed",
        mangohud=True,
        mangohud_position="top-right",
        gamemode=True,
    )
    game = _install(
        tmp_path,
        "Preset Game",
        launch_options=opts,
        winedlloverrides="dxgi=n,b",
        steam_appid=12345,
    )
    out_file = tmp_path / "umu_env.txt"
    body = (
        f'printf "%s\\n" "$WINEPREFIX" "$GAMEID" "$STORE" "$MANGOHUD" "$PROTON_LOCAL_SHADER_CACHE" '
        f'"$WINEDLLOVERRIDES" "${{APPDIR:-clean}}" "${{LD_LIBRARY_PATH:-clean}}" "${{PYTHONPATH:-clean}}" '
        f'> "{out_file}"\n'
        f'printf "ARGS:%s\\n" "$*" >> "{out_file}"\n'
        'exit 0\n'
    )
    dirty_env = {
        **os.environ,
        "APPDIR": "/tmp/.mount_DeckInstall",
        "LD_LIBRARY_PATH": "/tmp/.mount_DeckInstall/usr/lib:/usr/lib",
        "PYTHONPATH": "/tmp/.mount_DeckInstall/src",
    }
    gamemoderun = tmp_path / "gamemoderun"
    gamemoderun.write_text('#!/bin/sh\nexec "$@"\n', encoding="utf-8")
    gamemoderun.chmod(0o755)
    with (
        mock.patch.dict(os.environ, dirty_env, clear=True),
        fake_umu_run(tmp_path, body),
    ):
        rc = game_runner.run_game(game.uid, ["--extra-flag"])
    assert rc == 0
    lines = out_file.read_text(encoding="utf-8").splitlines()
    assert lines[0] == str(game.prefix_dir)
    assert lines[1] == "umu-12345"
    assert lines[2] == "steam"
    assert lines[3] == "1"  # MANGOHUD
    assert lines[4] == "0"  # PROTON_LOCAL_SHADER_CACHE=0
    assert lines[5] == "dxgi=n,b"
    assert lines[6] == "clean"  # APPDIR stripped
    assert lines[7] == "/usr/lib"  # AppImage dir stripped from LD_LIBRARY_PATH
    assert lines[8] == "clean"  # PYTHONPATH stripped
    assert "--windowed" in lines[9] and "--extra-flag" in lines[9]


def test_find_game_by_uid_falls_back_to_manifest_scan(tmp_path: Path) -> None:
    game = _install(tmp_path, "Unindexed")
    # Remove library.json entry to force fallback scan of .deckinstall.json
    lib_json = game.game_dir.parent.parent / "library.json"
    if lib_json.is_file():
        lib_json.unlink()
    found = game_runner.find_game_by_uid(game.uid)
    assert found is not None
    assert found.uid == game.uid
    assert (game.game_dir / MANIFEST_V2).is_file()


def test_stub_appimage_quoting_fallback_and_missing_127(tmp_path: Path) -> None:
    appimage = tmp_path / "My 'App' Folder" / "DeckInstall 1.0.AppImage"
    appimage.parent.mkdir(parents=True)
    appimage.write_text("#!/bin/sh\necho appimage \"$@\"\n", encoding="utf-8")
    appimage.chmod(0o755)

    script = tmp_path / "launch.sh"
    with mock.patch("home2play.app_updater.get_running_appimage", return_value=appimage):
        standalone._write_launch_script(
            script, tmp_path / "Game.exe", tmp_path / "pfx", "", "", "", uid="uid-123",
        )
    text = script.read_text(encoding="utf-8")
    assert standalone.LAUNCHER_MARKER in text
    assert standalone._LAUNCHER_FORMAT_LINE in text
    assert 'exec "$BIN" run uid-123 "$@"' in text
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0

    # 1) Runs the quoted AppImage path
    res1 = subprocess.run(["bash", str(script), "--arg1"], capture_output=True, text=True, timeout=15)
    assert res1.returncode == 0
    assert res1.stdout.strip() == "appimage run uid-123 --arg1"

    # 2) AppImage missing -> falls back to ~/.local/bin/deckinstall
    appimage.unlink()
    fake_home = tmp_path / "home"
    fallback = fake_home / ".local" / "bin" / "deckinstall"
    fallback.parent.mkdir(parents=True)
    fallback.write_text("#!/bin/sh\necho fallback \"$@\"\n", encoding="utf-8")
    fallback.chmod(0o755)
    res2 = subprocess.run(
        ["bash", str(script), "--arg2"],
        env={"PATH": os.defpath, "HOME": str(fake_home)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res2.returncode == 0
    assert res2.stdout.strip() == "fallback run uid-123 --arg2"

    # With both commands installed, the new one wins.
    preferred = fallback.with_name("home2play")
    preferred.write_text('#!/bin/sh\necho preferred "$@"\n', encoding="utf-8")
    preferred.chmod(0o755)
    res = subprocess.run(
        ["bash", str(script), "--arg3"],
        env={"PATH": os.defpath, "HOME": str(fake_home)},
        capture_output=True, text=True, timeout=15,
    )
    assert res.stdout.strip() == "preferred run uid-123 --arg3"

    # No available command: stderr + zenity --error + exit 127
    fallback.unlink()
    preferred.unlink()
    zenity_log = tmp_path / "zenity_called.txt"
    zenity_bin = tmp_path / "zbin"
    zenity_bin.mkdir()
    zenity = zenity_bin / "zenity"
    zenity.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" > "{zenity_log}"\n', encoding="utf-8")
    zenity.chmod(0o755)
    res3 = subprocess.run(
        ["bash", str(script)],
        env={"PATH": f"{zenity_bin}:{os.defpath}", "HOME": str(fake_home)},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert res3.returncode == 127
    assert "not found" in res3.stderr.lower()
    assert zenity_log.is_file() and "--error" in zenity_log.read_text(encoding="utf-8")


def test_legacy_stub_is_recognized_and_refreshed(tmp_path: Path) -> None:
    game = _install(tmp_path, "Legacy stub")
    stub = (
        "#!/usr/bin/env bash\n# Generated by DeckInstall\n# DeckInstall launcher format 11\n"
        'BIN="$HOME/.local/bin/deckinstall"\n'
        f'exec "$BIN" run {game.uid} "$@"\n'
    )
    game.launch_script.write_text(stub, encoding="utf-8")

    assert standalone._is_deckinstall_launcher(game.launch_script)
    assert standalone.refresh_launcher_if_outdated(game)
    assert game.launch_script.with_name("launch.sh.prev").read_text() == stub
    assert standalone._is_deckinstall_launcher(game.launch_script)
    assert not standalone.refresh_launcher_if_outdated(game)


def test_stub_non_appimage_uses_sys_executable(tmp_path: Path) -> None:
    script = tmp_path / "launch.sh"
    with mock.patch("home2play.app_updater.get_running_appimage", return_value=None):
        standalone._write_launch_script(
            script, tmp_path / "Game.exe", tmp_path / "pfx", "", "", "", uid="uid-xyz",
        )
    text = script.read_text(encoding="utf-8")
    assert 'exec "$PY" -m home2play run uid-xyz "$@"' in text
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0


def test_cli_run_missing_uid_returns_2_without_importing_pyside6(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exc:
        cli.run(["run", "nonexistent-uid-999"])
    assert exc.value.code == 2
    assert "nonexistent-uid-999" in capsys.readouterr().err

    # Subprocess check: `python -m home2play run <missing>` exits 2 and never imports PySide6
    src = str(Path(__file__).resolve().parent.parent / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from home2play import cli\n"
            "try:\n"
            "    cli.run(['run', 'missing-uid'])\n"
            "except SystemExit as e:\n"
            "    assert e.code == 2\n"
            "assert 'PySide6' not in sys.modules\n",
        ],
        env={**os.environ, "PYTHONPATH": src, "HOME2PLAY_LIBRARY_DIR": str(tmp_path / "DeckInstall")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr

    # `python -m home2play run <missing>` via __main__.py
    proc_mod = subprocess.run(
        [sys.executable, "-m", "home2play", "run", "missing-uid"],
        env={**os.environ, "PYTHONPATH": src, "HOME2PLAY_LIBRARY_DIR": str(tmp_path / "DeckInstall")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc_mod.returncode == 2
    assert "missing-uid" in proc_mod.stderr


def test_migration_and_repair_shortcuts_update_appimage_path(tmp_path: Path) -> None:
    game = _install(tmp_path, "Migrate Me")
    old_script = (
        "#!/usr/bin/env bash\n"
        "# Generated by DeckInstall\n"
        "# DeckInstall launcher format 10\n"
        f"cd {game.exe_path.parent}\n"
        f"export WINEPREFIX={game.prefix_dir}\n"
    )
    game.launch_script.write_text(old_script, encoding="utf-8")

    appimage_v1 = tmp_path / "DeckInstall-v1.AppImage"
    appimage_v1.write_text("#!/bin/sh\n", encoding="utf-8")
    appimage_v1.chmod(0o755)
    with mock.patch("home2play.app_updater.get_running_appimage", return_value=appimage_v1):
        assert standalone.refresh_launcher_if_outdated(game) is True
    assert str(appimage_v1) in game.launch_script.read_text(encoding="utf-8")
    assert game.launch_script.with_name("launch.sh.prev").read_text(encoding="utf-8") == old_script

    # "Reparar atalhos" (refresh_integration_files) updates the AppImage path and keeps .desktop pointing to launch.sh
    appimage_v2 = tmp_path / "DeckInstall-v2.AppImage"
    appimage_v2.write_text("#!/bin/sh\n", encoding="utf-8")
    appimage_v2.chmod(0o755)
    with mock.patch("home2play.app_updater.get_running_appimage", return_value=appimage_v2):
        standalone.refresh_integration_files(game)
    assert str(appimage_v2) in game.launch_script.read_text(encoding="utf-8")
    assert game.desktop_file is not None and str(game.launch_script) in game.desktop_file.read_text(encoding="utf-8")


def test_run_game_keeps_new_files_private_and_masks_wrapper_env(tmp_path: Path) -> None:
    game = _install(tmp_path, "Private Game", launch_options="env SECRET_TOKEN=hunter2 %command%")
    made = tmp_path / "made_by_game.txt"
    with fake_umu_run(tmp_path, f'echo save > "{made}"\nexit 0\n'):
        assert game_runner.run_game(game.uid) == 0
    assert made.stat().st_mode & 0o077 == 0  # umask 077 in the game's process
    log = (standalone.game_log_dir(game) / "run.log").read_text(encoding="utf-8")
    assert "hunter2" not in log and "SECRET_TOKEN=" in log


def test_run_log_symlink_is_never_written_through(tmp_path: Path) -> None:
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep me", encoding="utf-8")
    (log_dir / "run.1.log").mkdir()  # rotation of run.log fails
    (log_dir / "run.log").symlink_to(victim)
    fh = game_runner._prepare_run_log(log_dir)
    assert fh is not None
    fh.write(b"new run")
    fh.close()
    assert victim.read_text(encoding="utf-8") == "keep me"
    assert not (log_dir / "run.log").is_symlink()
    assert (log_dir / "run.log").stat().st_mode & 0o777 == 0o600


def test_stub_without_the_games_id_is_rewritten(tmp_path: Path) -> None:
    game = _install(tmp_path, "Id Game")
    text = game.launch_script.read_text(encoding="utf-8")
    assert f" run {game.uid} " in text
    game.launch_script.write_text(text.replace(f" run {game.uid} ", " run '' "), encoding="utf-8")
    assert standalone.refresh_launcher_if_outdated(game)
    assert f" run {game.uid} " in game.launch_script.read_text(encoding="utf-8")
    assert not standalone.refresh_launcher_if_outdated(game)  # now current


def test_stopping_the_runner_stops_the_game(tmp_path: Path) -> None:
    """SIGTERM to the runner (Steam, a menu, kill) reaches the game, which can end cleanly."""
    import signal
    import threading
    import time

    game = _install(tmp_path, "Stop Game")
    started = tmp_path / "started"
    stopped = tmp_path / "stopped"
    body = f'trap \'echo bye > "{stopped}"; exit 0\' TERM\ntouch "{started}"\nwhile :; do sleep 0.1; done\n'

    def stop_when_started() -> None:
        for _ in range(200):
            if started.exists():
                break
            time.sleep(0.05)
        os.kill(os.getpid(), signal.SIGTERM)  # if not forwarded, this kills the test process: a failure

    with fake_umu_run(tmp_path, body):
        threading.Thread(target=stop_when_started, daemon=True).start()
        rc = game_runner.run_game(game.uid)
    assert rc in (0, 143)  # the game's 0, or 143 from systemd-inhibit stopped with it (as launch.sh did)
    assert stopped.read_text(encoding="utf-8").strip() == "bye"  # the game got the signal and quit
    log = (standalone.game_log_dir(game) / "run.log").read_text(encoding="utf-8")
    assert f"exit code {rc}" in log  # the runner lived on to record it


@pytest.mark.parametrize("flag", ["--version", "--doctor"])
def test_run_forwards_app_flags(flag: str) -> None:
    with mock.patch.object(game_runner, "run_game", return_value=0) as run_game, mock.patch.object(os, "umask"), \
            mock.patch("home2play.doctor.main", return_value=0), pytest.raises(SystemExit):
        cli.run(["run", "game", flag])
    run_game.assert_called_once_with("game", [flag])
