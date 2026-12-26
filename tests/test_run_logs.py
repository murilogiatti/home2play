"""Fase 3.4: every run writes a log from launch.sh; the log folder is recorded in the manifest."""

from __future__ import annotations

import json
import stat
import subprocess
from pathlib import Path
from unittest import mock

import pytest
from launcher_fixtures import PE, fake_umu_run

from home2play import game_runner, standalone, standalone_launch
from home2play.i18n import tr
from home2play.manifest import MANIFEST_V2, decode_path


def _install(
    tmp_path: Path, name: str, runner_body: str = "exit 0\n",
) -> standalone.StandaloneGame:
    src = tmp_path / "Downloads" / name
    src.mkdir(parents=True)
    exe = src / "Game.exe"
    exe.write_bytes(PE)
    with (
        fake_umu_run(tmp_path, runner_body),
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
    ):
        return standalone.install_standalone_game(name, exe, src)


def test_windows_runs_are_logged_rotated_and_recorded(tmp_path: Path) -> None:
    game = _install(tmp_path, "Windows Game", 'echo "hello from $1"\necho oops >&2\nexit 3\n')
    script = game.launch_script.read_text(encoding="utf-8")
    assert f"exec \"$PY\" -m home2play run {game.uid}" in script or f"exec \"$BIN\" run {game.uid}" in script

    with fake_umu_run(tmp_path, 'echo "hello from $1"\necho oops >&2\nexit 3\n'):
        for _ in range(7):
            rc = game_runner.run_game(game.uid)
            assert rc == 3  # the game's exit code is passed through
    logs = standalone.game_run_logs(game)
    assert [p.name for p in logs] == ["run.log", "run.1.log", "run.2.log", "run.3.log", "run.4.log"]
    text = logs[0].read_text(encoding="utf-8")
    assert "== home2play: starting Windows Game" in text
    assert "oops" in text and "exit code 3" in text

    data = json.loads((game.game_dir / MANIFEST_V2).read_text(encoding="utf-8"))
    assert data["logs"]["keep"] == standalone.LOG_KEEP
    assert decode_path(data["logs"]["dir"], None) == standalone.game_log_dir(game)
    assert standalone.game_log_dir(game).name == game.uid


def test_windows_launcher_logs_and_keeps_args(tmp_path: Path) -> None:
    game = _install(tmp_path, "Win Game")
    with fake_umu_run(tmp_path, "exit 0\n"):
        updated = standalone.update_standalone_launch_options(game.game_dir, launch_options="%command% -dx11")
        assert subprocess.run(["bash", "-n", str(updated.launch_script)]).returncode == 0
        cmd, env, header = game_runner.build_run_plan(updated, log_dir=standalone.game_log_dir(updated))
        assert Path(cmd[0]).name == "umu-run"
        assert "-dx11" in cmd
        assert any(line.startswith("== home2play: command: ") and "-dx11" in line for line in header)
        assert "STEAM_COMPAT_LIBRARY_PATHS" in env
        assert env["PROTON_LOG_DIR"] == str(standalone.game_log_dir(updated))
        assert env["PROTON_LOCAL_SHADER_CACHE"] == "1"  # on by default
        # second run with fresh stamp sets UMU_RUNTIME_UPDATE=0
        _, env2, _ = game_runner.build_run_plan(updated, log_dir=standalone.game_log_dir(updated))
        assert env2["UMU_RUNTIME_UPDATE"] == "0"

        off = _install(tmp_path, "Off Game")
        off_updated = standalone.update_standalone_launch_options(
            off.game_dir, launch_options="PROTON_LOCAL_SHADER_CACHE=0 %command%",
        )
        _, off_env, _ = game_runner.build_run_plan(off_updated, log_dir=standalone.game_log_dir(off_updated))
        assert off_env["PROTON_LOCAL_SHADER_CACHE"] == "0"


def test_old_launcher_is_rewritten_once_and_foreign_one_kept(tmp_path: Path) -> None:
    game = _install(tmp_path, "Old Game")
    script = game.launch_script
    old = script.read_text(encoding="utf-8").replace(
        standalone._LAUNCHER_FORMAT_LINE, "# DeckInstall launcher format 8",
    )
    script.write_text(old, encoding="utf-8")
    assert standalone.refresh_launcher_if_outdated(game) is True
    assert script.with_name("launch.sh.prev").read_text() == old
    assert standalone.refresh_launcher_if_outdated(game) is False

    script.write_text("#!/bin/sh\nexec wine Game.exe\n", encoding="utf-8")  # the user's own launcher
    assert standalone.refresh_launcher_if_outdated(game) is False
    assert script.read_text(encoding="utf-8") == "#!/bin/sh\nexec wine Game.exe\n"


def test_current_launcher_tries_chmod_without_rewriting(tmp_path: Path, monkeypatch) -> None:
    game = _install(tmp_path, "Public Launcher")
    script = game.launch_script
    script.chmod(0o755)
    prev = script.with_name("launch.sh.prev")
    prev.write_bytes(b"original backup")
    inode = script.stat().st_ino
    chmod = mock.Mock()  # exFAT reports success without changing the mode
    monkeypatch.setattr(standalone.os, "chmod", chmod)
    for _ in range(2):
        assert not standalone.refresh_launcher_if_outdated(game)
    assert chmod.call_args_list == [mock.call(script, 0o700)] * 2
    assert script.stat().st_ino == inode
    assert stat.S_IMODE(script.stat().st_mode) == 0o755
    assert prev.read_bytes() == b"original backup"


def test_current_launcher_with_old_log_permissions_is_regenerated(tmp_path: Path) -> None:
    game = _install(tmp_path, "Old Log Permissions")
    script = game.launch_script
    text = script.read_text().replace(standalone._LAUNCHER_FORMAT_LINE, "# DeckInstall launcher format 9")
    script.write_text(text)
    script.chmod(0o700)
    assert standalone.refresh_launcher_if_outdated(game)
    assert not standalone.refresh_launcher_if_outdated(game)


@pytest.mark.parametrize("failing_mode", [0o700, 0o600])
def test_launcher_runs_when_log_chmod_fails(tmp_path: Path, monkeypatch, failing_mode: int) -> None:
    import os

    game = _install(tmp_path, "Non-Unix Logs", 'echo "the game ran"\nexit 17\n')
    log_dir = standalone.game_log_dir(game)
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / "run.log").write_text("previous run")
    real_chmod = os.chmod

    def _failing_chmod(path, mode, *a, **kw):
        if mode == failing_mode and str(log_dir) in str(path):
            raise PermissionError("Operation not permitted")
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(game_runner.os, "chmod", _failing_chmod)
    with fake_umu_run(tmp_path, 'echo "the game ran"\nexit 17\n'):
        rc = game_runner.run_game(game.uid)
    assert rc == 17
    assert "the game ran" in (log_dir / "run.log").read_text()


def test_legacy_hooks_survive_rewrites_and_worker_notifies_once(tmp_path: Path) -> None:
    from home2play.ui_workers_library import ShortcutsRefreshWorker

    game = _install(tmp_path, "Legacy Hooks")
    manifest = game.game_dir / MANIFEST_V2
    payload = json.loads(manifest.read_text())
    hooks = {"pre": "echo legacy-before", "post": "echo legacy-after", "future": {"keep": [1, 2]}}
    payload["runtime"]["hooks"] = hooks
    manifest.write_text(json.dumps(payload))
    game.launch_script.write_text(game.launch_script.read_text().replace(
        standalone._LAUNCHER_FORMAT_LINE, "# DeckInstall launcher format 6",
    ))
    notices: list[str] = []

    def scan() -> list[standalone.StandaloneGame]:
        loaded = standalone._load_manifest(manifest)
        assert loaded is not None
        return [loaded]

    for _ in range(2):
        worker = ShortcutsRefreshWorker(
            1, None, list_standalone_games_fn=scan, scan_external_launcher_games_fn=list,
        )
        worker.hooks_removed.connect(notices.extend)
        worker.run()
        assert json.loads(manifest.read_text())["runtime"]["hooks"] == hooks
    assert notices == ["Legacy Hooks"]
    assert "legacy-before" not in game.launch_script.read_text()
    assert "legacy-after" not in game.launch_script.read_text()
    standalone.update_standalone_launch_options(game.game_dir, launch_options="%command% -dx11")
    assert json.loads(manifest.read_text())["runtime"]["hooks"] == hooks


def test_windows_launcher_makes_existing_logs_private_before_rotation(tmp_path: Path) -> None:
    game = _install(tmp_path, "Existing Logs")
    log_dir = standalone.game_log_dir(game)
    log_dir.mkdir(parents=True, exist_ok=True)
    log_dir.chmod(0o755)
    for name in ["run.log", "run.1.log", "run.old.log"]:
        path = log_dir / name
        path.write_text(name)
        path.chmod(0o644)

    with fake_umu_run(tmp_path, "exit 0\n"):
        assert game_runner.run_game(game.uid) == 0

    assert stat.S_IMODE(game.launch_script.stat().st_mode) == 0o700
    assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
    for name, previous in [("run.1.log", "run.log"), ("run.2.log", "run.1.log"), ("run.old.log", "run.old.log")]:
        path = log_dir / name
        assert path.read_text() == previous
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((log_dir / "run.log").stat().st_mode) == 0o600


def test_windows_launcher_ignores_whitespace_only_dll_overrides(tmp_path: Path) -> None:
    game = _install(tmp_path, "Whitespace Overrides")
    game.winedlloverrides = "   "
    _, env, _ = game_runner.build_run_plan(game, log_dir=standalone.game_log_dir(game))
    assert "WINEDLLOVERRIDES" not in env


def test_windows_run_log_is_private_and_masks_launch_environment(tmp_path: Path) -> None:
    import os

    body = """[ "$MY_TOKEN" = 'a log secret' ] &&
[ "$PROTON_LOCAL_SHADER_CACHE" = 'custom-cache-value' ] &&
[ "$WINEDLLOVERRIDES" = 'special-dll=n' ] || exit 9
echo 'game received launch options'
"""
    game = _install(tmp_path, "Private Game", body)
    with fake_umu_run(tmp_path, body):
        standalone.update_standalone_launch_options(
            game.game_dir,
            launch_options="MY_TOKEN='a log secret' PROTON_LOCAL_SHADER_CACHE=custom-cache-value "
                           "WINEDLLOVERRIDES=special-dll=n %command% -dx11",
        )
        old_umask = os.umask(0)
        try:
            assert game_runner.run_game(game.uid) == 0
        finally:
            os.umask(old_umask)
    log = standalone.game_log_dir(game) / "run.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    text = log.read_text()
    command = next(line for line in text.splitlines() if line.startswith("== home2play: command: "))
    for key in ["MY_TOKEN", "PROTON_LOCAL_SHADER_CACHE", "WINEDLLOVERRIDES"]:
        assignment = f"{key}={tr('launcher.env_defined')}"
        assert assignment in command
        assert f"   {assignment}" in text.splitlines()
    assert f"   WINEPREFIX={game.prefix_dir}" in text.splitlines()
    for secret in ["a log secret", "custom-cache-value", "special-dll=n"]:
        assert secret not in text
    assert "-dx11" in command and "game received launch options" in text
