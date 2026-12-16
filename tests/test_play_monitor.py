"""Fase 12: Play button states (Loading -> Running -> Play, or Error) with fake processes."""

from __future__ import annotations

import os
import signal
import time
from concurrent.futures import Future
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QEventLoop, QObject, QTimer
from PySide6.QtWidgets import QApplication

from home2play import play_monitor
from home2play import play_monitor as pm


@pytest.fixture(autouse=True)
def _no_real_scopes(request):
    """Launch tests run the command as is: the host's systemd is not part of what they check."""
    if request.node.name == "test_game_gets_its_own_systemd_scope":
        yield
        return
    with mock.patch.object(pm, "_in_own_scope", lambda cmd, env: cmd):
        yield


@pytest.fixture()
def mon():
    app = QApplication.instance() or QApplication([])
    owner = QObject()
    m = pm.PlayMonitor(owner)
    m.RUNNING_AFTER_S = 0.3
    m.CHILD_GRACE_S = 0.5
    m.LOADING_TIMEOUT_S = 1.0
    m.GONE_TICKS = 2
    m._timer.setInterval(50)
    events: dict[str, list] = {"failed": [], "timeout": []}
    m.failed.connect(lambda k, n, d: events["failed"].append((k, n, d)))
    m.timed_out.connect(lambda k, n, s: events["timeout"].append((k, n, s)))
    m.events = events  # type: ignore[attr-defined]
    m.app = app  # type: ignore[attr-defined]
    yield m
    m.release()
    owner.deleteLater()
    app.processEvents()


def _wait(m: pm.PlayMonitor, cond, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        m.app.processEvents()  # type: ignore[attr-defined]
        time.sleep(0.01)
    assert cond()


def test_running_game_prefixes_matches_wine_and_steam_paths(tmp_path: Path) -> None:
    proc = tmp_path / "proc"
    standalone = tmp_path / "Prefixes" / "uid"
    compat = tmp_path / "compatdata" / "42"
    steam = compat / "pfx"
    standalone.mkdir(parents=True)
    steam.mkdir(parents=True)
    alias = tmp_path / "alias"
    alias.symlink_to(standalone, target_is_directory=True)
    for pid, key, path in [("1", b"WINEPREFIX", alias), ("2", b"STEAM_COMPAT_DATA_PATH", compat)]:
        (proc / pid).mkdir(parents=True)
        (proc / pid / "environ").write_bytes(b"HOME=/home/user\0" + key + b"=" + os.fsencode(path) + b"\0")
    (proc / "3").mkdir()  # PID gone before environ can be read

    assert pm.running_game_prefixes([standalone], proc_root=proc) == {standalone}
    assert pm.running_game_prefixes([standalone, steam, compat / "pfx-other"], proc) == {standalone, steam}
    (proc / "1" / "environ").unlink()
    assert pm.running_game_prefixes([standalone, steam], proc) == {steam}


def test_running_then_stop_returns_to_play(mon: pm.PlayMonitor) -> None:
    mon.launch("g", "Game", ["sleep", "30"])
    assert mon.state("g") == pm.LOADING
    _wait(mon, lambda: mon.state("g") == pm.RUNNING)
    mon.stop("g")
    _wait(mon, lambda: mon.state("g") == pm.IDLE)
    assert mon.events["failed"] == []  # type: ignore[attr-defined]


def test_quick_error_exit_shows_log_tail(mon: pm.PlayMonitor, tmp_path: Path) -> None:
    log = tmp_path / "run.log"
    mon.launch("g", "Game", ["sh", "-c", "echo bad exe here >&2; exit 3"], log_file=log)
    _wait(mon, lambda: mon.state("g") == pm.ERROR)
    (_k, name, diag), = mon.events["failed"]  # type: ignore[attr-defined]
    assert name == "Game" and "3" in diag and "bad exe here" in diag
    mon.acknowledge("g")
    assert mon.state("g") == pm.IDLE


def test_command_that_cannot_start_is_an_error(mon: pm.PlayMonitor, tmp_path: Path) -> None:
    mon.launch("g", "Game", [str(tmp_path / "missing.exe")])
    _wait(mon, lambda: mon.state("g") == pm.ERROR)


def test_quick_exit_zero_follows_child_processes(mon: pm.PlayMonitor) -> None:
    alive = {"on": True}
    mon.scan = lambda watch: {4242} if alive["on"] else set()
    mon.launch("g", "Game", ["true"], watch=("/games/x",))
    _wait(mon, lambda: mon.state("g") == pm.RUNNING)
    alive["on"] = False
    _wait(mon, lambda: mon.state("g") == pm.IDLE)
    assert mon.events["failed"] == []  # type: ignore[attr-defined]


def test_quick_exit_zero_without_children_is_an_error(mon: pm.PlayMonitor) -> None:
    mon.scan = lambda watch: set()
    mon.launch("g", "Game", ["true"], watch=("/games/x",))
    _wait(mon, lambda: mon.state("g") == pm.ERROR)


def test_steam_shortcut_waits_for_process_or_times_out(mon: pm.PlayMonitor) -> None:
    found = {"on": False}
    mon.scan = lambda watch: {7} if found["on"] else set()
    mon.watch_only("s", "Steam Game", ("/games/s",))
    assert mon.state("s") == pm.LOADING
    found["on"] = True
    _wait(mon, lambda: mon.state("s") == pm.RUNNING)
    found["on"] = False
    _wait(mon, lambda: mon.state("s") == pm.IDLE)
    mon.watch_only("t", "Other", ("/games/t",))
    _wait(mon, lambda: mon.state("t") == pm.IDLE)
    assert mon.events["timeout"] == [("t", "Other", True)]  # type: ignore[attr-defined]


def test_steam_session_end_is_reported_without_counting_playtime(mon: pm.PlayMonitor) -> None:
    ended: list[str] = []
    timed: list[tuple[str, float]] = []
    mon.steam_session_ended.connect(ended.append)
    mon.session_ended.connect(lambda k, sec: timed.append((k, sec)))
    found = {"on": True}
    mon.scan = lambda watch: {7} if found["on"] else set()
    mon.watch_only("s", "Steam Game", ("/games/s",))
    _wait(mon, lambda: mon.state("s") == pm.RUNNING)
    found["on"] = False
    _wait(mon, lambda: mon.state("s") == pm.IDLE)
    assert ended == ["s"] and timed == []
    mon.watch_only("never", "Never started", ("/games/n",))
    _wait(mon, lambda: mon.state("never") == pm.IDLE)
    assert ended == ["s"]  # a game that was never seen running has nothing new to protect


def test_two_games_run_together_and_release_keeps_them(mon: pm.PlayMonitor) -> None:
    mon.launch("a", "A", ["sleep", "30"])
    mon.launch("b", "B", ["sleep", "30"])
    _wait(mon, lambda: mon.state("a") == pm.RUNNING and mon.state("b") == pm.RUNNING)
    procs = [r.proc for r in mon._runs.values()]
    pids = [int(p.processId()) for p in procs if p is not None]
    mon.release()
    assert mon.state("a") == pm.IDLE
    for pid in pids:
        os.kill(pid, 0)  # still alive: closing the app does not kill the games
        os.kill(pid, 15)
    for p in procs:
        if p is not None:
            p.waitForFinished(3000)
    pm._RELEASED.clear()


def test_prepare_and_cancel(mon: pm.PlayMonitor) -> None:
    mon.prepare("g", "Game")
    assert mon.state("g") == pm.LOADING
    mon.cancel("g")
    assert mon.state("g") == pm.IDLE


def test_find_game_pids_matches_cmdline_cwd_and_prefix(tmp_path: Path) -> None:
    root = tmp_path / "proc"
    game = "/home/deck/Games/Hollow"
    first_pid = os.getpid() + 1
    for pid, cmd, env in (
        (first_pid, f"bash\0{game}/launch.sh\0", b""),
        (first_pid + 1, "Z:\\home\\deck\\Games\\Hollow\\game.exe\0", b""),
        (first_pid + 2, "wineserver\0", b"WINEPREFIX=/home/deck/Games/Hollow/pfx\0"),
        (first_pid + 3, "bash\0", b"PWD=/home/deck/Games/Hollow\0"),
    ):
        proc = root / str(pid)
        proc.mkdir(parents=True)
        (proc / "cmdline").write_text(cmd)
        (proc / "environ").write_bytes(env)
    assert pm.find_game_pids((game,), str(root)) == {first_pid, first_pid + 1, first_pid + 2}


def test_watch_paths_skip_system_and_home() -> None:
    assert pm.watch_paths("/usr/bin", str(Path.home()), None, '"/home/deck/Games/X"') == ("/home/deck/Games/X",)


def test_play_button_follows_selected_game_state(tmp_path: Path) -> None:
    from unittest import mock

    from PySide6.QtCore import QSettings

    from home2play import ui
    from home2play.i18n import tr
    from home2play.standalone import StandaloneGame

    app = QApplication.instance() or QApplication([])
    with (
        mock.patch.object(ui, "QSettings", return_value=QSettings(str(tmp_path / "p.ini"), QSettings.Format.IniFormat)),
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_redetect_steam"),
    ):
        win = ui.MainWindow(app)
        try:
            game = mock.Mock(spec=StandaloneGame)
            game.game_dir = tmp_path / "G"
            sel = ("standalone", game)
            key = win._play_key(*sel)
            win._update_play_button(sel)
            assert win.btn_play_game.text() == tr("library.btn_play") and win.btn_play_game.isEnabled()
            win._play.prepare(key, "G")
            win._update_play_button(sel)
            assert win.btn_play_game.text().startswith(tr("play.btn_loading"))
            assert not win.btn_play_game.isEnabled()
            win._play._runs[key].state = pm.RUNNING
            win._update_play_button(sel)
            assert win.btn_play_game.text() == tr("play.btn_stop") and win.btn_play_game.isEnabled()
            other = mock.Mock(spec=StandaloneGame)
            other.game_dir = tmp_path / "H"
            win._update_play_button(("standalone", other))  # another game selected: its own state
            assert win.btn_play_game.text() == tr("library.btn_play")
            win._play._runs[key].state = pm.ERROR
            win._update_play_button(sel)
            assert win.btn_play_game.text() == tr("play.btn_error")
        finally:
            win._play.release()
            for worker in list(win._active_workers):
                worker.wait(5000)
            win.close()
            win.deleteLater()
            app.processEvents()


def test_exe_process_state_reads_comm_and_zombie(tmp_path: Path) -> None:
    root = tmp_path / "proc"
    for pid, stat in (("20", "20 (Returnal-Win64-) Z 1 1"), ("21", "21 (bash) S 1 1"), ("22", "22 (Other (x)) S 1")):
        (root / pid).mkdir(parents=True)
        (root / pid / "stat").write_text(stat)
    assert pm.exe_process_state("Returnal-Win64-Shipping.exe", str(root)) == (False, True)
    (root / "23").mkdir()
    (root / "23" / "stat").write_text("23 (Returnal-Win64-) S 1 1")
    assert pm.exe_process_state("Returnal-Win64-Shipping.exe", str(root)) == (True, True)
    assert pm.exe_process_state("Nope.exe", str(root)) == (False, False)


def test_game_dead_but_proton_hung_is_an_error_and_cleaned_up(mon: pm.PlayMonitor) -> None:
    mon.HUNG_AFTER_S = 0.3
    dead = {"on": False}
    mon.exe_state = lambda name: (False, True) if dead["on"] else (True, False)
    mon.scan = lambda watch: set()
    mon.launch("g", "Game", ["sleep", "30"], exe_name="Game.exe")
    _wait(mon, lambda: mon.state("g") == pm.RUNNING)
    pid = int(mon._runs["g"].proc.processId())
    dead["on"] = True  # the game crashed; its launcher (sleep here) stays up like a hung Proton
    _wait(mon, lambda: mon.state("g") == pm.ERROR)
    (_k, _n, diag), = mon.events["failed"]  # type: ignore[attr-defined]
    assert diag.startswith(pm.tr("play.hung"))
    assert not os.path.exists(f"/proc/{pid}") or open(f"/proc/{pid}/stat").read().split(") ")[1][0] == "Z"


def test_watch_paths_keep_var_home(monkeypatch) -> None:
    """Fedora Atomic / Bazzite keep home in /var/home: those games are followed too."""
    monkeypatch.setenv("HOME", "/var/home/deck")
    assert pm.watch_paths("/var/home/deck/Games/X", "/var/lib/foo", "/optical/G", "/usr/share/x") == (
        "/var/home/deck/Games/X",
        "/optical/G",
    )


def test_late_prepare_answer_is_not_a_launch(mon: pm.PlayMonitor) -> None:
    first = mon.prepare("g", "Game")
    assert mon.is_preparing("g", first)
    mon.cancel("g")
    second = mon.prepare("g", "Game")
    assert not mon.is_preparing("g", first) and mon.is_preparing("g", second)


def test_compat_data_path_after_another_wineprefix(tmp_path: Path) -> None:
    proc = tmp_path / "proc" / "4242"
    proc.mkdir(parents=True)
    (proc / "cmdline").write_bytes(b"wine\0game.exe\0")
    (proc / "environ").write_bytes(b"WINEPREFIX=/elsewhere/pfx\0STEAM_COMPAT_DATA_PATH=/data/compat/1\0")
    assert pm.find_game_pids(("/data/compat/1",), str(tmp_path / "proc")) == {4242}


def test_stale_instance_needs_the_exe_alive_in_the_game_folders(tmp_path: Path) -> None:
    root = tmp_path / "proc"
    game = "/home/deck/Games/Returnal"
    procs = {
        "30": ("30 (Returnal-Win64-) S 1 1", "X:\\Games\\Returnal-Win64-Shipping.exe", f"WINEPREFIX={game}/pfx\0".encode()),
        "31": ("31 (wineserver) S 1 1", "wineserver", f"WINEPREFIX={game}/pfx\0".encode()),
        "32": ("32 (Returnal-Win64-) Z 1 1", "", b""),
    }
    for pid, (stat, cmd, env) in procs.items():
        (root / pid).mkdir(parents=True)
        (root / pid / "stat").write_text(stat)
        (root / pid / "cmdline").write_text(cmd)
        (root / pid / "environ").write_bytes(env)
    assert pm.exe_pids("Returnal-Win64-Shipping.exe", str(root)) == {30}  # the zombie does not count
    assert pm.stale_instance_pids("Returnal-Win64-Shipping.exe", (game,), str(root)) == {30, 31}
    (root / "30" / "stat").write_text("30 (Returnal-Win64-) Z 1 1")
    # Only a leftover wineserver (it lingers a few seconds after a normal exit): no stale instance.
    assert pm.stale_instance_pids("Returnal-Win64-Shipping.exe", (game,), str(root)) == set()


def test_process_start_epoch_of_this_process() -> None:
    started = pm.process_start_epoch(os.getpid())
    assert started is not None and started <= time.time() + 1


def test_running_only_when_a_new_exe_process_appears(mon: pm.PlayMonitor) -> None:
    pids = {"set": {50}}
    mon.exe_pids = lambda name: set(pids["set"])
    mon.scan = lambda watch: set()
    mon.LOADING_TIMEOUT_S = 30.0
    mon.launch("g", "Game", ["sleep", "30"], exe_name="Game.exe")
    time.sleep(0.6)
    mon.app.processEvents()  # type: ignore[attr-defined]
    assert mon.state("g") == pm.LOADING  # launcher alive, but only the old .exe exists
    pids["set"] = {50, 51}
    _wait(mon, lambda: mon.state("g") == pm.RUNNING)
    mon.stop("g")


def test_launch_blocked_by_old_instance_is_an_error(mon: pm.PlayMonitor) -> None:
    mon.exe_pids = lambda name: {50}  # the old instance never goes away; no new .exe appears
    mon.scan = lambda watch: set()
    mon.LOADING_TIMEOUT_S = 0.5
    mon.launch("g", "Game", ["sleep", "30"], exe_name="Game.exe")
    _wait(mon, lambda: mon.state("g") == pm.ERROR)
    (_k, _n, diag), = mon.events["failed"]  # type: ignore[attr-defined]
    assert diag.startswith(pm.tr("play.blocked_by_old", pids="50"))


def test_session_length_reported_when_a_running_game_ends(mon: pm.PlayMonitor) -> None:
    sessions: list[tuple[str, float]] = []
    mon.session_ended.connect(lambda k, s: sessions.append((k, s)))
    mon.launch("g", "Game", ["sleep", "30"])
    _wait(mon, lambda: mon.state("g") == pm.RUNNING)
    mon.stop("g")
    _wait(mon, lambda: mon.state("g") == pm.IDLE)
    assert len(sessions) == 1 and sessions[0][0] == "g" and sessions[0][1] > 0


def test_game_gets_its_own_systemd_scope() -> None:
    """A game killed for lack of memory must not take DeckInstall's scope (and the app) with it."""
    which = lambda name, path=None: None if name == "/missing.exe" else f"/usr/bin/{name}"  # noqa: E731
    with mock.patch.object(pm.shutil, "which", side_effect=which), \
            mock.patch.object(pm, "_scope_works", return_value=True):
        wrapped = pm._in_own_scope(["/g/launch.sh", "-x"], {})
        assert wrapped[0] == "/usr/bin/systemd-run" and wrapped[-3:] == ["--", "/g/launch.sh", "-x"]
        assert "--scope" in wrapped and "--user" in wrapped
        assert pm._in_own_scope(["/missing.exe"], {}) == ["/missing.exe"]  # still FailedToStart
    with mock.patch.object(pm.shutil, "which", side_effect=which), \
            mock.patch.object(pm, "_scope_works", return_value=False):
        assert pm._in_own_scope(["/g/launch.sh"], {}) == ["/g/launch.sh"]  # systemd does not answer


def test_low_memory_names_a_ram_tmp_only_when_it_helps() -> None:
    """On 16 GiB, Play warns below 8 GiB of available RAM; /tmp is named only when it lives in memory and is big."""
    gib = 1024**3

    def meminfo(avail: int, swap_free: int) -> str:
        return f"MemTotal: {16 * gib // 1024} kB\nMemAvailable: {avail // 1024} kB\nSwapFree: {swap_free // 1024} kB\n"

    tmpfs = "tmpfs /tmp tmpfs rw 0 0\n"
    disk = "/dev/nvme0n1p2 / ext4 rw 0 0\n"
    assert pm.low_memory(meminfo(2 * gib, 32 * gib), disk) == (2 * gib, 0)
    assert pm.low_memory("MemTotal: 4194304 kB\nMemAvailable: 3145728 kB", disk) is None
    assert pm.low_memory("MemTotal: 6 kB\nMemAvailable: broken", disk) is None
    assert pm.low_memory(meminfo(10 * gib, 2 * gib), tmpfs, 5 * gib) is None  # plenty: no warning
    assert pm.low_memory(meminfo(6 * gib, 0), tmpfs, 5 * gib) == (6 * gib, 5 * gib)  # the Stellar Blade case
    assert pm.low_memory(meminfo(6 * gib, 0), tmpfs, 100 * 1024**2) == (6 * gib, 0)  # small /tmp: not named
    assert pm.low_memory(meminfo(6 * gib, 0), disk, 5 * gib) == (6 * gib, 0)  # /tmp on disk costs no RAM
    assert pm.low_memory("MemTotal: 1 kB\n", tmpfs, 0) is None  # unknown: never block Play


def test_play_asks_before_starting_with_low_memory() -> None:
    from PySide6.QtWidgets import QMessageBox

    from home2play import ui, ui_flow_library
    from home2play.i18n import tr

    QApplication.instance() or QApplication([])
    gib = 1024**3
    seen: list[str] = []

    def answer(box: QMessageBox) -> int:
        seen.append(box.text())
        assert box.defaultButton() is box.button(QMessageBox.StandardButton.Cancel)  # safe default
        return int(QMessageBox.StandardButton.Yes if len(seen) == 2 else QMessageBox.StandardButton.Cancel)

    win = mock.Mock(spec=[])
    with mock.patch.object(ui_flow_library, "_dialog_parent", return_value=None), \
            mock.patch.object(QMessageBox, "exec", answer):
        with mock.patch.object(ui_flow_library, "low_memory", return_value=None):
            assert ui.MainWindow._confirm_play_with_low_memory(win, "Game")  # enough memory: no question
        with mock.patch.object(ui_flow_library, "low_memory", return_value=(6 * gib, 5 * gib)):
            assert not ui.MainWindow._confirm_play_with_low_memory(win, "Game")  # Cancel
            assert ui.MainWindow._confirm_play_with_low_memory(win, "Game")  # Play anyway
    assert len(seen) == 2 and "6.00 GB" in seen[0] and "/tmp" in seen[0] and "5.00 GB" in seen[0]
    assert tr("play.low_memory_play")


def test_play_monitor_scopes_game_processes_and_recognizes_owned_zombies(tmp_path: Path) -> None:
    for pid, status, session in ((123, "Z", 10), (456, "S", 20)):
        proc = tmp_path / str(pid)
        proc.mkdir()
        (proc / "stat").write_text(f"{pid} (Game.exe) {status} 1 {session} {session} 0\n", encoding="utf-8")
    assert play_monitor.exe_process_state("Game.exe", str(tmp_path), scope=set(), session_id=10) == (False, True)
    assert play_monitor.exe_process_state("Game.exe", str(tmp_path), scope={456}, session_id=10) == (True, True)


def test_proc_batch_reads_each_pid_once_and_skips_kernel_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    one = ("/games/game-a",)
    two = ("/games/game-b",)
    base = tmp_path / "123"
    base.mkdir()
    (base / "cmdline").write_bytes(b"wine\0")
    (base / "stat").write_bytes(b"123 (game.exe) S 1 1 123")
    (base / "environ").write_bytes(b"WINEPREFIX=/games/game-a/pfx\0STEAM_COMPAT_DATA_PATH=/games/game-b\0")
    kernel = tmp_path / "124"
    kernel.mkdir()
    (kernel / "cmdline").touch()
    read = Mock(wraps=play_monitor._read)
    monkeypatch.setattr(play_monitor, "_read", read)

    snapshot = play_monitor._scan_processes({one, two}, {"game.exe"}, str(tmp_path))

    assert snapshot.matches == {one: {123}, two: {123}}
    assert snapshot.exe_pids("game.exe") == {123}
    reads = [call.args[0] for call in read.call_args_list]
    assert reads.count(str(base / "environ")) == 1
    assert str(kernel / "environ") not in reads


def test_play_monitor_prefix_boundaries_cwd_and_bootstrapper(tmp_path: Path) -> None:
    root = tmp_path / "proc"
    watch = ("/home/deck/Games/Portal",)
    for pid, cmd, env, cwd in (
        ("101", "wine\0/home/deck/Games/Portal 2/portal2.exe\0", b"", "/"),
        ("102", "bash\0", b"WINEPREFIX=\0", "/"),
        ("103", "dolphin\0", b"", "/home/deck/Games/Portal"),
        ("104", "wine\0/home/deck/Games/Portal/hl2.exe\0", b"", "/home/deck/Games/Portal"),
    ):
        p = root / pid
        p.mkdir(parents=True)
        (p / "cmdline").write_text(cmd)
        (p / "environ").write_bytes(env)
        (p / "cwd").symlink_to(cwd)
    assert play_monitor.find_game_pids(watch, str(root)) == {104}


def test_play_monitor_recovers_after_scan_exception() -> None:
    from PySide6.QtWidgets import QApplication

    _app = QApplication.instance() or QApplication([])
    mon = play_monitor.PlayMonitor(None)
    bad: Future = Future()
    bad.set_exception(RuntimeError("proc glitch"))
    mon._proc_poll = bad
    mon._tick()
    assert mon._proc_poll is None


def test_kill_pids_never_sigkills_when_initial_epoch_unknown() -> None:
    app = QApplication.instance() or QApplication([])
    mon = play_monitor.PlayMonitor(app)
    kills: list[tuple[int, int]] = []
    try:
        with (
            mock.patch.object(play_monitor, "process_start_epoch", return_value=None),
            mock.patch.object(os, "kill", side_effect=lambda pid, sig: kills.append((pid, sig))),
        ):
            mon.kill_pids({987654}, grace_ms=10)
            loop = QEventLoop()
            QTimer.singleShot(50, loop.quit)
            loop.exec()
    finally:
        mon.deleteLater()

    assert (987654, signal.SIGKILL) not in kills


# --- What a launch is waiting on (download, shaders) --------------------------------------
MIB = 1 << 20


def _phase_run(mon: pm.PlayMonitor, state: str = pm.RUNNING) -> pm._Run:
    run = pm._Run("Game", state, 0.0, shader_dirs=(Path("/shaders"),), download_dirs=(Path("/umu"),))
    mon._runs["g"] = run
    return run


def test_dir_bytes_counts_nested_files_and_ignores_missing_folders(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "cache.bin").write_bytes(b"x" * 300)
    (tmp_path / "a" / "index").write_bytes(b"x" * 20)
    assert pm.dir_bytes([tmp_path / "a", tmp_path / "missing"]) == 320


def test_shader_building_shows_while_the_cache_grows_then_ends_for_this_run(mon) -> None:
    run = _phase_run(mon)
    mon._apply_sizes("g", run, 0.0, 10 * MIB, 0)  # baseline
    assert mon.activity("g") == ("", 0)
    mon._apply_sizes("g", run, 2.0, 40 * MIB, 0)
    assert mon.activity("g") == ("shaders", 30 * MIB)
    mon._apply_sizes("g", run, 4.0, 40 * MIB + 10, 0)  # small writes keep it going once started
    assert mon.activity("g") == ("shaders", 30 * MIB + 10)
    mon._apply_sizes("g", run, 4.0 + mon.SHADER_QUIET_S, 40 * MIB + 10, 0)
    assert mon.activity("g") == ("", 0) and run.shaders_done
    mon._apply_sizes("g", run, 30.0, 90 * MIB, 0)  # in-game stutter later on is not announced
    assert mon.activity("g") == ("", 0)


def test_index_bookkeeping_is_not_shader_building_and_stops_being_measured(mon) -> None:
    run = _phase_run(mon)
    mon._apply_sizes("g", run, 0.0, 10 * MIB, 0)
    mon._apply_sizes("g", run, 2.0, 10 * MIB + 4096, 0)
    assert mon.activity("g") == ("", 0)
    mon._apply_sizes("g", run, mon.SHADER_START_S, 10 * MIB + 4096, 0)
    assert run.shaders_done


def test_runtime_download_shows_only_while_loading(mon) -> None:
    run = _phase_run(mon, pm.LOADING)
    mon._apply_sizes("g", run, 0.0, 0, 5 * MIB)
    assert mon.activity("g") == ("prepare", 0)
    mon._apply_sizes("g", run, 2.0, 0, 85 * MIB)
    assert mon.activity("g") == ("download", 80 * MIB)
    run.state = pm.RUNNING
    mon._apply_sizes("g", run, 4.0, 0, 85 * MIB)
    assert mon.activity("g") == ("", 0)


def test_sizes_are_measured_off_the_gui_thread_and_old_results_are_dropped(mon) -> None:
    def measure_once(now: float, value: int) -> None:
        mon.measure = lambda jobs: {key: (value, 0) for key in jobs}
        mon.frame = 0  # a measuring tick: asks for one
        mon._poll_sizes(now)
        _wait(mon, lambda: mon._size_poll is not None and mon._size_poll.done())

    def collect(now: float) -> None:
        mon.frame = 1  # not a measuring tick: only collects the answer
        mon._poll_sizes(now)
        assert mon._size_poll is None

    run = _phase_run(mon)
    measure_once(0.0, 1 * MIB)
    collect(0.0)
    measure_once(2.0, 9 * MIB)
    collect(2.0)
    assert mon.activity("g") == ("shaders", 8 * MIB) and run.base_shader == 1 * MIB

    measure_once(4.0, 50 * MIB)
    newer = _phase_run(mon)  # the game was launched again before the answer came
    collect(4.0)
    assert newer.base_shader is None and mon.activity("g") == ("", 0)


def test_external_play_identity(tmp_path: Path) -> None:
    from home2play.launcher_scan import ExternalLauncherGame
    from home2play.ui_flow_library import LibraryFlow

    for source, exe in (("heroic", "a"), ("lutris", "a"), ("lutris", "b")):
        game = ExternalLauncherGame(source, "Game", tmp_path / exe, tmp_path, None, "linux")
        assert LibraryFlow._play_key("external", game) == f"external:{source}:Game:{game.exe_path}"


def test_running_monitor_checks_folders_only_for_zombies_or_handoffs(tmp_path: Path) -> None:
    watch = ("/games/example",)
    for pid in ("11", "12"):
        folder = tmp_path / pid
        folder.mkdir()
        (folder / "stat").write_text(f"{pid} (game.exe) S 1 1 11 0")
        (folder / "cmdline").write_bytes(b"/games/example/game.exe")
    with mock.patch.object(pm, "_read", wraps=pm._read) as reads:
        snap = pm._poll_processes({watch}, {"game.exe"}, str(tmp_path), True)
        assert snap.exe_pids("game.exe") == {11, 12}
        assert all(call.args[0].endswith("/stat") for call in reads.call_args_list)
    assert pm._poll_processes({watch}, {"game.exe"}, str(tmp_path), False).matches[watch] == {11, 12}
    (tmp_path / "11/stat").write_text("11 (game.exe) Z 1 1 11 0")
    snap = pm._poll_processes({watch}, {"game.exe"}, str(tmp_path), True)
    assert snap.exe_state("game.exe", snap.matches[watch]) == (True, True)
    assert snap.child_exes == {12}


def test_release_cancels_queued_measurements(mon) -> None:
    size = mon._size_poll = Future()
    scan = mon._proc_poll = Future()
    mon.release()
    assert size.cancelled() and scan.cancelled()


def test_quick_handoff_ignores_inflight_state_only_poll(mon, tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "proc"
    child = root / "12"
    child.mkdir(parents=True)
    (child / "cmdline").write_bytes(b"/games/example/child.exe")
    (child / "stat").write_bytes(b"12 (child.exe) S 1 1 12 0")
    monkeypatch.setattr(pm, "_PROC_ROOT", str(root))
    monkeypatch.setattr(mon, "scan", lambda watch: pm.find_game_pids(watch, str(root)))
    proc = pm.QProcess(mon)
    run = pm._Run("Game", pm.RUNNING, mon.clock(), ("/games/example",), proc=proc, exe_name="game.exe")
    mon._runs["g"] = run
    mon._polled_runs = {"g": run}
    mon._proc_poll = Future()
    mon._proc_poll.set_result(pm._ProcessSnapshot({}, {}, set()))
    mon._on_finished("g", proc, 0, pm.QProcess.ExitStatus.NormalExit)
    assert run.pids == {12}
    monkeypatch.setattr(mon, "scan", pm.find_game_pids)
    mon.GONE_TICKS = 1
    mon._tick()
    assert mon.state("g") == pm.RUNNING
    _wait(mon, lambda: mon._proc_poll.done())
    mon._tick()
    assert run.pids == {12} and mon.state("g") == pm.RUNNING
