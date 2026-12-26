"""launch.sh starts the game exactly once and passes its exit status through, whatever systemd-inhibit does."""

from __future__ import annotations

import os
import signal
from pathlib import Path
from unittest import mock

import pytest
from launcher_fixtures import PE, fake_umu_run

from home2play import fsutil, game_runner, standalone, standalone_launch

# A fake systemd-inhibit for each case. "works" behaves like the real one: options, then runs the command.
FAKE_INHIBIT = {
    # like the real one, a child killed by a signal comes back as exit code 1
    "works": '#!/bin/sh\nwhile [ "${1#--}" != "$1" ]; do shift; done\n"$@"\nrc=$?\n[ $rc -gt 128 ] && exit 1\nexit $rc\n',
    "refused": (
        "#!/bin/sh\necho 'Failed to inhibit: Access denied as the requested operation requires"
        " interactive authentication.' >&2\nexit 1\n"
    ),
    "no_bus": "#!/bin/sh\necho 'Failed to connect to bus: No such file or directory' >&2\nexit 1\n",
}
CODES = [0, 1, 7, 42]


def _install(
    tmp_path: Path, name: str, runner_body: str,
) -> standalone.StandaloneGame:
    src = tmp_path / "Games" / name
    src.mkdir(parents=True)
    exe = src / "Game.exe"
    exe.write_bytes(PE)
    with (
        fake_umu_run(tmp_path, runner_body),
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
    ):
        return standalone.install_standalone_game(name, exe, src)


def _game(tmp_path: Path) -> standalone.StandaloneGame:
    return _install(
        tmp_path, "Counter",
        'echo run >> "$COUNTER"\n'
        'echo "game stderr line" >&2\n'
        'if [ -n "$GAME_SIG" ]; then kill -s "$GAME_SIG" $$; fi\n'
        'exit "${GAME_RC:-0}"\n',
    )


def _run(game: standalone.StandaloneGame, tmp_path: Path, case: str, **env: str) -> tuple[int, int, str]:
    bin_dir = tmp_path / f"bin-{case}"
    bin_dir.mkdir(exist_ok=True)
    if case in FAKE_INHIBIT:
        fake = bin_dir / "systemd-inhibit"
        fake.write_text(FAKE_INHIBIT[case], encoding="utf-8")
        fake.chmod(0o755)
    counter = tmp_path / f"count-{case}-{env.get('GAME_RC', '')}{env.get('GAME_SIG', '')}"
    counter.unlink(missing_ok=True)
    # "absent": PATH without any systemd-inhibit (only the basic tools the runner/fake umu-run needs)
    tools = tmp_path / "tools"
    if not tools.exists():
        tools.mkdir()
        for name in ("bash", "sh", "rm", "tr", "head", "sleep"):
            for base in ("/usr/bin", "/bin"):
                if (Path(base) / name).exists():
                    (tools / name).symlink_to(Path(base) / name)
                    break
    umu_dir = game.exe_path.parent.parent.parent  # keep fake umu-run from _install if in tmp_path
    del umu_dir
    runtime = tmp_path / "runtime"
    runtime.mkdir(exist_ok=True)
    with mock.patch.dict(
        os.environ,
        {
            "PATH": f"{tmp_path}:{bin_dir}:{tools}",
            "HOME": str(tmp_path),
            "XDG_RUNTIME_DIR": str(runtime),
            "COUNTER": str(counter),
            **env,
        },
        clear=True,
    ):
        rc = game_runner.run_game(game.uid)
    runs = len(counter.read_text().splitlines()) if counter.exists() else 0
    assert not list(runtime.glob("deckinstall-run.*")), "marker files are cleaned up"
    log = standalone.game_run_logs(game)[0].read_text(encoding="utf-8")
    return rc, runs, log


@pytest.mark.parametrize("case", ["absent", "works", "refused", "no_bus"])
@pytest.mark.parametrize("code", CODES)
def test_game_starts_once_and_keeps_its_exit_code(tmp_path: Path, case: str, code: int) -> None:
    game = _game(tmp_path)
    rc, runs, log = _run(game, tmp_path, case, GAME_RC=str(code))
    assert runs == 1, log
    assert rc == code
    assert f"exit code {code}" in log
    assert "game stderr line" in log  # the game's own stderr still reaches the run log
    if case in ("refused", "no_bus"):
        assert "Failed to" in log  # systemd-inhibit says why, right in the log
    if case in ("refused", "no_bus"):
        assert "could not keep the PC awake" in log
    else:
        assert "could not keep the PC awake" not in log


@pytest.mark.parametrize("case", ["absent", "works", "refused"])
def test_game_killed_by_a_signal_is_not_restarted(tmp_path: Path, case: str) -> None:
    game = _game(tmp_path)
    rc, runs, _ = _run(game, tmp_path, case, GAME_SIG="TERM")
    assert runs == 1
    assert rc == 128 + signal.SIGTERM


def test_old_managed_launcher_is_upgraded_with_a_copy_and_own_script_untouched(tmp_path: Path) -> None:
    game = _game(tmp_path)
    script = game.launch_script
    old = script.read_text(encoding="utf-8").replace(
        standalone._LAUNCHER_FORMAT_LINE, "# DeckInstall launcher format 3"
    )
    script.write_text(old, encoding="utf-8")
    assert standalone.refresh_launcher_if_outdated(game)
    assert standalone._LAUNCHER_FORMAT_LINE in script.read_text(encoding="utf-8")
    assert script.with_name("launch.sh.prev").read_text(encoding="utf-8") == old

    own = "#!/bin/sh\n# my own launcher\nexec ./start.sh\n"
    script.write_text(own, encoding="utf-8")
    assert not standalone.refresh_launcher_if_outdated(game)
    assert script.read_text(encoding="utf-8") == own


def test_launcher_with_post_hook_beyond_8kib_is_regenerated_and_prev_kept_0600(tmp_path: Path) -> None:
    game = _game(tmp_path)
    script = game.launch_script
    padding = "# " + ("x" * 9000) + "\n"
    old = script.read_text(encoding="utf-8").replace(
        standalone._LAUNCHER_FORMAT_LINE,
        "# DeckInstall launcher format 6",
    ) + padding + 'bash -c \'echo post\' || echo "== DeckInstall: the command after the game failed"\n'
    assert len(old.encode("utf-8")) > 8192
    script.write_text(old, encoding="utf-8")
    prev = script.with_name("launch.sh.prev")
    prev.write_text("stale-prev", encoding="utf-8")
    prev.chmod(0o755)

    assert standalone.refresh_launcher_if_outdated(game)
    regenerated = script.read_text(encoding="utf-8")
    assert standalone._LAUNCHER_FORMAT_LINE in regenerated
    assert "== DeckInstall: the command after the game failed" not in regenerated
    assert prev.exists()
    assert prev.read_text(encoding="utf-8") == old
    assert (prev.stat().st_mode & 0o777) == 0o600


def test_library_worker_refreshes_outdated_launchers_in_background(tmp_path: Path) -> None:
    from home2play.ui_workers_library import ShortcutsRefreshWorker

    game = _game(tmp_path)
    script = game.launch_script
    script.write_text(
        script.read_text(encoding="utf-8").replace(
            standalone._LAUNCHER_FORMAT_LINE,
            "# DeckInstall launcher format 6",
        ),
        encoding="utf-8",
    )
    worker = ShortcutsRefreshWorker(
        1,
        None,
        load_shortcuts_fn=lambda _p: [],
        list_standalone_games_fn=lambda: [game],
        scan_external_launcher_games_fn=lambda: [],
    )
    worker._refresh()
    assert standalone._LAUNCHER_FORMAT_LINE in script.read_text(encoding="utf-8")


def test_sleep_inhibit_problem_reports_the_reason(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for case, expected in (("works", ""), ("refused", "Access denied"), ("no_bus", "Failed to connect to bus")):
        bin_dir = tmp_path / case
        bin_dir.mkdir()
        fake = bin_dir / "systemd-inhibit"
        fake.write_text(FAKE_INHIBIT[case], encoding="utf-8")
        fake.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.defpath}")
        problem = fsutil.sleep_inhibit_problem()
        assert (problem == "") if not expected else (expected in problem)
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    assert "not installed" in fsutil.sleep_inhibit_problem()


def test_run_log_is_capped_without_blocking_the_game(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(standalone, "LOG_MAX_BYTES", 64 * 1024)
    game = _install(
        tmp_path, "Chatty",
        'echo run >> "$COUNTER"\nhead -c 3000000 /dev/zero | tr "\\0" x\necho done-writing >&2\nexit 5\n',
    )
    rc, runs, log = _run(game, tmp_path, "works")
    assert (rc, runs) == (5, 1)  # the game was never blocked or killed by a full pipe
    size = standalone.game_run_logs(game)[0].stat().st_size
    assert size < 64 * 1024 + 4096
    assert "log truncated" in log
    assert log.rstrip().splitlines()[-1].startswith("== home2play: exit code 5")
    assert "x== home2play" not in log  # the game's last line had no newline


def test_uninstall_also_removes_the_kept_previous_launcher(tmp_path: Path) -> None:
    from home2play import uninstall

    game = _game(tmp_path)
    prev = game.launch_script.with_name("launch.sh.prev")
    prev.write_text("#!/bin/sh\n", encoding="utf-8")
    plan = uninstall.plan_uninstall(game)
    shortcuts = next(i for i in plan.items if i.id == uninstall.SHORTCUTS)
    assert prev in shortcuts.paths and game.launch_script in shortcuts.paths


def test_launcher_exits_even_when_a_helper_keeps_the_log_pipe_open(tmp_path: Path) -> None:
    """wineserver and friends may outlive the game with its stdout: runner must not wait for them."""
    import time as _time

    game = _install(tmp_path, "Helper", 'echo run >> "$COUNTER"\n(sleep 5; echo late) &\nexit 3\n')
    counter = tmp_path / "count-helper"
    runtime = tmp_path / "runtime-helper"
    runtime.mkdir()
    t0 = _time.monotonic()
    with mock.patch.dict(
        os.environ,
        {
            "PATH": f"{tmp_path}:{os.defpath}",
            "HOME": str(tmp_path),
            "XDG_RUNTIME_DIR": str(runtime),
            "COUNTER": str(counter),
        },
        clear=True,
    ):
        rc = game_runner.run_game(game.uid)
    assert rc == 3 and _time.monotonic() - t0 < 4.5
    assert len(counter.read_text().splitlines()) == 1
    assert "exit code 3" in standalone.game_run_logs(game)[0].read_text(encoding="utf-8")
