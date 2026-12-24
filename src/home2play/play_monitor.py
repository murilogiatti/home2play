"""Play button state per game: Loading -> Running -> back to Play, or Error with the log tail.

Each launch is a QProcess in its own session (closing home2play never kills the game; the app
exits with os._exit, so no QProcess destructor runs). A launcher that exits 0 right away (umu,
Heroic, a launch.sh that forks) is followed through /proc: any process whose command line, cwd
or WINEPREFIX points at the game's folders counts as the game. Steam shortcuts (steam://) have
no process of ours and are only followed through /proc.
"""

from __future__ import annotations

import logging
import os
import shutil
import signal
import time
from collections.abc import Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cache, lru_cache
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal

from .i18n import tr

IDLE, LOADING, RUNNING, ERROR = "idle", "loading", "running", "error"
# System folders (whole path components): /var/home (Fedora Atomic, Bazzite) is a user folder.
_SYSTEM_ROOTS = ("/usr", "/bin", "/sbin", "/opt", "/etc", "/var", "/proc", "/sys", "/dev", "/tmp")


_NON_GAME_CWD_BINARIES = frozenset(
    {
        "bash",
        "sh",
        "dash",
        "zsh",
        "fish",
        "dolphin",
        "nautilus",
        "thunar",
        "nemo",
        "pcmanfm",
        "konsole",
        "kitty",
        "alacritty",
        "wezterm",
        "gnome-terminal",
        "xfce4-terminal",
        "kate",
        "kwrite",
        "gedit",
        "code",
        "codium",
        "vim",
        "nvim",
        "nano",
        "emacs",
        "python",
        "python3",
    }
)


def _home_roots() -> tuple[str, ...]:
    home = str(Path.home())
    try:
        resolved = str(Path.home().resolve())
    except OSError:
        resolved = home
    return (home,) if resolved == home else (home, resolved)


def _is_system_path(path: str, home: str | tuple[str, ...]) -> bool:
    homes = (home,) if isinstance(home, str) else home
    if any(path == h or path.startswith(h + "/") for h in homes):
        return False
    return any(path == root or path.startswith(root + "/") for root in _SYSTEM_ROOTS)
_ENV_KEYS = (b"WINEPREFIX=", b"STEAM_COMPAT_DATA_PATH=")
_WINE_BACKGROUND_EXES = {
    b"services.exe", b"winedevice.exe", b"plugplay.exe", b"rpcss.exe", b"svchost.exe", b"explorer.exe",
}
_READ_MAX = 256 * 1024
_LOG_TAIL_LINES = 20
# Released on close: kept referenced so nothing deletes (and so kills) them before os._exit.
_RELEASED: list[QProcess] = []


@lru_cache(maxsize=1)
def _scope_works(systemd_run: str) -> bool:
    """True once a test scope really started (the socket alone does not prove the user manager answers)."""
    import subprocess

    try:
        done = subprocess.run(
            [systemd_run, "--user", "--scope", "--collect", "--quiet", "--", "true"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if done.returncode != 0:
        logging.warning("systemd-run --scope does not work here: games share home2play's scope")
    return done.returncode == 0


def _in_own_scope(cmd: list[str], env: dict[str, str] | None) -> list[str]:
    """cmd in a systemd scope of its own, when the user's systemd answers.

    Otherwise the game shares home2play's scope: when the kernel kills the game for lack of
    memory, systemd stops the whole scope (OOMPolicy=stop) and home2play closes with it.
    systemd-run --scope execs the command in place: same PID, session and exit code.
    A command that cannot start is left alone, so it still fails as FailedToStart.
    """
    systemd_run = shutil.which("systemd-run")
    game_path = (env or os.environ).get("PATH")
    if not cmd or systemd_run is None or shutil.which(cmd[0], path=game_path) is None:
        return cmd
    if not _scope_works(systemd_run):
        return cmd
    return [systemd_run, "--user", "--scope", "--collect", "--quiet", "--", *cmd]


# Keep the large-game warning for 16 GiB systems but scale down on smaller machines.
LOW_MEMORY_BYTES = 8 * 1024**3
_TMP_NOTE_BYTES = 512 * 1024**2


def low_memory(
    meminfo: str | None = None, mounts: str | None = None, tmp_used: int | None = None,
) -> tuple[int, int] | None:
    """Advisory only. Use physical headroom, even on hosts with abundant swap."""
    from .memory import physical_memory

    ram = physical_memory(meminfo)
    if ram is None:
        return None
    free, total = ram
    if free >= min(LOW_MEMORY_BYTES, total // 2):
        return None
    if mounts is None:
        try:
            mounts = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
        except OSError:
            mounts = ""
    tmp_in_ram = any(
        len(cols) > 2 and cols[1] == "/tmp" and cols[2] in ("tmpfs", "ramfs")
        for cols in (line.split() for line in mounts.splitlines())
    )
    tmp = 0
    if tmp_in_ram:
        if tmp_used is None:
            try:
                st = os.statvfs("/tmp")
                tmp_used = (st.f_blocks - st.f_bfree) * st.f_frsize
            except OSError:
                tmp_used = 0
        tmp = tmp_used if tmp_used >= _TMP_NOTE_BYTES else 0
    return free, tmp


def watch_paths(*candidates: object) -> tuple[str, ...]:
    """The folders that identify a game's processes (system folders and $HOME itself are left out)."""
    homes = _home_roots()
    out: list[str] = []
    for cand in candidates:
        if not cand:
            continue
        text = str(cand).strip().strip('"')
        if not text.startswith("/"):
            continue
        normalized = os.path.normpath(text)
        if normalized in homes or len(Path(normalized).parts) < 3 or _is_system_path(normalized, homes):
            continue
        resolved = os.path.realpath(normalized)
        for path in (normalized, resolved):
            if (
                path not in out and path not in homes
                and len(Path(path).parts) >= 3 and not _is_system_path(path, homes)
            ):
                out.append(path)
    return tuple(out)


def _read(path: str) -> bytes:
    try:
        with open(path, "rb") as fh:
            return fh.read(_READ_MAX)
    except OSError:
        return b""


def _cmd_has_path_prefix(raw_cmd: bytes, prefix: bytes) -> bool:
    """Match prefix inside cmdline args on a path boundary (not '/Games/Portal' inside '/Games/Portal 2')."""
    if not prefix:
        return False
    plen = len(prefix)
    for arg in raw_cmd.split(b"\0"):
        if not arg:
            continue
        alen = len(arg)
        start = 0
        while True:
            idx = arg.find(prefix, start)
            if idx < 0:
                break
            end = idx + plen
            before_ok = idx == 0 or arg[idx - 1 : idx] in (b"=", b'"', b"'", b":", b" ")
            after_ok = end == alen or arg[end : end + 1] in (b"/", b"\\", b'"', b"'")
            if before_ok and after_ok:
                return True
            start = idx + 1
    return False


def _is_interactive_host_cwd_only(raw_cmd: bytes, unix: list[bytes]) -> bool:
    first = raw_cmd.split(b"\0", 1)[0].strip(b'"').strip(b"'")
    if not first:
        return False
    if any(first == u or first.startswith(u + b"/") for u in unix):
        return False
    low = raw_cmd.lower()
    if any(tok in low for tok in (b"wine", b"proton", b"umu", b".exe", b"pressure-vessel", b"reaper")):
        return False
    base = os.path.basename(first.decode("utf-8", errors="ignore")).lower()
    return base in _NON_GAME_CWD_BINARIES


@dataclass
class _ProcessSnapshot:
    matches: dict[tuple[str, ...], set[int]]
    states: dict[bytes, list[tuple[int, bool, int]]]
    child_exes: set[int]

    def exe_pids(self, name: str) -> set[int]:
        return {pid for pid, zombie, _ in self.states.get(_exe_comm_bytes(name), ()) if not zombie}

    def exe_state(self, name: str, scope: set[int] | None = None, session_id: int = 0) -> tuple[bool, bool]:
        states = {
            zombie for pid, zombie, session in self.states.get(_exe_comm_bytes(name), ())
            if scope is None or pid in scope or (session_id != 0 and session == session_id)
        }
        return False in states, True in states


_PROC_ROOT = "/proc"
_PROC_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="deckinstall-proc")
_RELEVANT_ENV_KEYS = frozenset(key.rstrip(b"=") for key in _ENV_KEYS)


def running_game_prefixes(prefixes: Iterable[Path], proc_root: Path | str | None = None) -> set[Path]:
    """Return the supplied game prefixes referenced by a live process's Wine/Proton environment."""
    @cache
    def _resolved(path: Path) -> Path | None:
        try:
            return path.resolve()
        except (OSError, RuntimeError, ValueError):
            return None

    watched: dict[Path, set[Path]] = {}
    for prefix in prefixes:
        for candidate in (prefix, prefix / "pfx"):
            resolved = _resolved(candidate)
            if resolved is not None and resolved != Path("/"):
                watched.setdefault(resolved, set()).add(prefix)
    if not watched:
        return set()

    running: set[Path] = set()
    try:
        with os.scandir(proc_root if proc_root is not None else _PROC_ROOT) as listing:
            for entry in listing:
                if not entry.name.isascii() or not entry.name.isdigit():
                    continue
                for env_entry in _read(f"{entry.path}/environ").split(b"\0"):
                    key, _, value = env_entry.partition(b"=")
                    if key not in _RELEVANT_ENV_KEYS or not value:
                        continue
                    path = Path(os.fsdecode(value))
                    if not path.is_absolute():
                        path = Path(entry.path) / "cwd" / path
                    candidates = (path, path / "pfx") if key == b"STEAM_COMPAT_DATA_PATH" else (path,)
                    for candidate in candidates:
                        resolved = _resolved(candidate)
                        if resolved is not None and resolved in watched:
                            running.update(watched[resolved])
    except OSError as exc:
        logging.debug("Could not scan %s for running game environments: %s", proc_root, exc)
    return running


def _scan_processes(
    watches: set[tuple[str, ...]], names: set[str], proc_root: str, *, find_children: bool = False,
) -> _ProcessSnapshot:
    """Read each PID's data once, matching it to all watched folders and executable names."""
    snapshot = _ProcessSnapshot({watch: set() for watch in watches}, {}, set())
    encoded = {}
    for watch in watches:
        unix = [folder.encode() for folder in watch if folder and folder != "/"]
        if unix:
            encoded[watch] = (unix, [b"z:" + value.replace(b"/", b"\\").lower() for value in unix])
    exe_names = {_exe_comm_bytes(name) for name in names if name}
    ignored_roots = {b"", b"/", *(home.rstrip("/").encode() for home in _home_roots())}
    own_pid = os.getpid() if proc_root == "/proc" else -1
    try:
        with os.scandir(proc_root) as listing:
            pids = [entry.name for entry in listing if entry.name.isascii() and entry.name.isdigit()]
    except OSError:
        return snapshot
    for name in pids:
        pid = int(name)
        if pid == own_pid:
            continue
        base = f"{proc_root}/{name}"
        comm = b""
        zombie = False
        if exe_names or find_children:
            proc_stat = _read(f"{base}/stat")
            start, end = proc_stat.find(b"("), proc_stat.rfind(b")")
            if start >= 0 and end > start:
                comm = proc_stat[start + 1:end]
                fields = proc_stat[end + 2:].split(None, 4)
                zombie = fields[:1] == [b"Z"]
                if comm in exe_names:
                    session = int(fields[3]) if len(fields) > 3 and fields[3].isdigit() else 0
                    snapshot.states.setdefault(comm, []).append((pid, zombie, session))
        if not encoded:
            continue
        cmd = _read(f"{base}/cmdline")
        if not cmd:
            continue
        low = cmd.lower()
        if find_children and comm and not zombie and comm.lower() not in _WINE_BACKGROUND_EXES:
            if b".exe" in low and b"proton" not in low and b"wineserver" not in low:
                snapshot.child_exes.add(pid)
        cwd: bytes | None = None
        prefixes: list[bytes] | None = None
        for watch, (unix, dos) in encoded.items():
            if any(_cmd_has_path_prefix(cmd, u) for u in unix) or any(_cmd_has_path_prefix(low, d) for d in dos):
                snapshot.matches[watch].add(pid)
                continue
            if cwd is None:
                try:
                    cwd = os.fsencode(os.readlink(f"{base}/cwd"))
                except OSError:
                    cwd = b""
            if cwd and any(cwd == u or cwd.startswith(u + b"/") for u in unix):
                if not _is_interactive_host_cwd_only(cmd, unix):
                    snapshot.matches[watch].add(pid)
                    continue
            if prefixes is None:
                prefixes = []
                for env_entry in _read(f"{base}/environ").split(b"\0"):
                    key, _, raw = env_entry.partition(b"=")
                    prefix = raw.rstrip(b"/")
                    if key in _RELEVANT_ENV_KEYS and prefix not in ignored_roots:
                        prefixes.append(prefix)
            if any(p == u or p.startswith(u + b"/") or u == p + b"/pfx" for p in prefixes for u in unix):
                snapshot.matches[watch].add(pid)
    return snapshot


def _poll_processes(
    watches: set[tuple[str, ...]], names: set[str], proc_root: str, check_hangs_only: bool,
) -> _ProcessSnapshot:
    # Once our launcher is running we need folder attribution only for a suspected zombie.
    # Recheck everything together before acting, including other live children and session IDs.
    if check_hangs_only:
        states = _scan_processes(set(), names, proc_root)
        if not any(zombie for rows in states.states.values() for _, zombie, _ in rows):
            return states
    return _scan_processes(watches, names, proc_root, find_children=bool(names))


def find_game_pids(watch: tuple[str, ...], proc_root: str | None = None) -> set[int]:
    """PIDs whose cmdline, cwd or Wine prefix points inside a watched folder."""
    return _scan_processes({watch}, set(), proc_root or _PROC_ROOT).matches[watch] if watch else set()


def _exe_comm_bytes(exe_name: str) -> bytes:
    """Truncate exe_name to Linux TASK_COMM_LEN - 1 (15 bytes) on UTF-8 boundary."""
    raw = exe_name.encode("utf-8", errors="ignore")[:15]
    return raw


def exe_process_state(
    exe_name: str,
    proc_root: str | None = None,
    *,
    scope: set[int] | None = None,
    session_id: int = 0,
) -> tuple[bool, bool]:
    """(alive, zombie): processes named like the game's .exe (Wine sets comm to its first 15 bytes)."""
    comm = _exe_comm_bytes(exe_name)
    alive = zombie = False
    try:
        entries = [e.name for e in os.scandir(proc_root or _PROC_ROOT) if e.name.isdigit()]
    except OSError:
        return False, False
    for name in entries:
        stat = _read(f"{proc_root or _PROC_ROOT}/{name}/stat")
        start, end = stat.find(b"("), stat.rfind(b")")
        if start < 0 or end < 0 or stat[start + 1:end] != comm:
            continue
        if scope is not None and int(name) not in scope:
            # Exited processes lose cmdline and cwd. Their session still identifies our child.
            fields = stat[end + 2:].split(None, 4)
            if not session_id or len(fields) < 4 or fields[3] != str(session_id).encode():
                continue
        if stat[end + 2:end + 3] == b"Z":
            zombie = True
        else:
            alive = True
    return alive, zombie


def exe_pids(exe_name: str, proc_root: str | None = None) -> set[int]:
    """Live (not zombie) processes named like the game's .exe (Wine sets comm to its first 15 bytes)."""
    if not exe_name:
        return set()
    comm = _exe_comm_bytes(exe_name)
    found: set[int] = set()
    try:
        entries = [e.name for e in os.scandir(proc_root or _PROC_ROOT) if e.name.isdigit()]
    except OSError:
        return found
    for name in entries:
        stat = _read(f"{proc_root or _PROC_ROOT}/{name}/stat")
        start, end = stat.find(b"("), stat.rfind(b")")
        if start >= 0 and end >= 0 and stat[start + 1:end] == comm and stat[end + 2:end + 3] != b"Z":
            found.add(int(name))
    return found


@lru_cache(maxsize=1)
def _system_boot_time() -> int:
    return _boot_time("/proc")


def _boot_time(proc_root: str) -> int:
    return next(int(line.split()[1]) for line in _read(f"{proc_root}/stat").splitlines()
                if line.startswith(b"btime "))


def process_start_epoch(pid: int, proc_root: str = "/proc") -> float | None:
    """When a process started (seconds since the epoch), from /proc/<pid>/stat and the boot time."""
    proc_stat = _read(f"{proc_root}/{pid}/stat")
    end = proc_stat.rfind(b")")
    try:
        ticks = int(proc_stat[end + 2:].split()[19])
        btime = _system_boot_time() if proc_root == "/proc" else _boot_time(proc_root)
        return btime + ticks / os.sysconf("SC_CLK_TCK")
    except (ValueError, IndexError, StopIteration, OSError):
        return None


def stale_instance_pids(exe_name: str, watch: tuple[str, ...], proc_root: str | None = None) -> set[int]:
    """Processes of a game instance already running (its .exe alive inside the watched folders).

    Proton launches with "waitforexitandrun": a new launch waits, without any window, until the
    old instance of the same prefix exits. Empty when the game's .exe is not running.
    """
    if not exe_name or not watch:
        return set()
    snapshot = _scan_processes({watch}, {exe_name}, proc_root or _PROC_ROOT)
    alive = snapshot.exe_pids(exe_name)
    game = snapshot.matches[watch]
    return game if alive & game else set()


def log_tail(path: Path | None, lines: int = _LOG_TAIL_LINES) -> str:
    """The last lines of a run log ("" when there is none)."""
    if path is None:
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 16 * 1024))
            data = fh.read()
    except OSError:
        return ""
    return "\n".join(data.decode("utf-8", errors="replace").splitlines()[-lines:])


@dataclass
class _Run:
    name: str
    state: str
    started: float
    watch: tuple[str, ...] = ()
    log_path: Path | None = None
    proc: QProcess | None = None
    preparing: bool = False
    steam: bool = False
    exited_at: float | None = None
    stopping: bool = False
    misses: int = 0
    pids: set[int] = field(default_factory=set)
    pid_epochs: dict[int, float] = field(default_factory=dict)
    exe_name: str = ""
    zombie_since: float | None = None
    hung: bool = False
    attempt: int = 0
    old_exe_pids: set[int] = field(default_factory=set)  # the .exe already running before this launch
    # What the wait is spent on, measured by folder growth (see PlayMonitor.activity).
    shader_dirs: tuple[Path, ...] = ()
    download_dirs: tuple[Path, ...] = ()
    phase: str = ""  # "", "download" or "shaders"
    phase_bytes: int = 0
    base_download: int = 0
    base_shader: int | None = None  # None until the first measurement
    last_shader: int = 0
    first_sample_at: float = 0.0
    shader_growth_at: float = 0.0
    shaders_done: bool = False


def dir_bytes(paths: Iterable[Path]) -> int:
    """Total size of the files under paths (missing or unreadable folders count as empty)."""
    total = 0
    for path in paths:
        for root, _dirs, files in os.walk(path):
            for name in files:
                try:
                    total += os.lstat(os.path.join(root, name)).st_size
                except OSError:
                    pass
    return total


def _measure(jobs: dict[str, tuple[tuple[Path, ...], tuple[Path, ...]]]) -> dict[str, tuple[int, int]]:
    return {key: (dir_bytes(shaders), dir_bytes(downloads)) for key, (shaders, downloads) in jobs.items()}


class PlayMonitor(QObject):
    """Launches games and keeps a Play/Loading/Running/Error state per game key."""

    game_started = Signal()
    changed = Signal(str)  # key: state (or the Loading animation frame) changed
    failed = Signal(str, str, str)  # key, game name, diagnosis (message + log tail)
    timed_out = Signal(str, str, bool)  # key, game name, steam shortcut
    session_ended = Signal(str, float)  # key, seconds since launch (games home2play started itself)
    steam_session_ended = Signal(str)  # key of a Steam-started game that was seen running and is gone

    FAST_FAIL_S = 20.0  # exiting with an error before this is a failed launch
    LOADING_TIMEOUT_S = 60.0  # Loading without any sign of life
    PREPARE_TIMEOUT_S = 600.0  # launch command still being prepared (a late answer is then ignored)
    RUNNING_AFTER_S = 3.0  # our process alive this long: the game is running
    CHILD_GRACE_S = 15.0  # after a quick exit 0, how long to look for the real game process
    GONE_TICKS = 4  # consecutive empty /proc scans before a followed game counts as closed
    HUNG_AFTER_S = 10.0  # game .exe dead (zombie) but Proton/umu still up this long: it hung after a crash
    TICK_MS = 500
    SIZE_EVERY_TICKS = 4  # measure the cache folders every 2 s
    GROWTH_MIN_BYTES = 1 << 20  # less than this between two samples is index bookkeeping, not shaders
    SHADER_START_S = 60.0  # no shader growth this long after launch: nothing to show for this run
    SHADER_QUIET_S = 10.0  # shader folders still this long: building is over (later stutter is not shown)

    def __init__(self, parent: QObject) -> None:
        super().__init__(parent)
        self._runs: dict[str, _Run] = {}
        self._timer = QTimer(self)
        self._timer.setInterval(self.TICK_MS)
        self._timer.timeout.connect(self._tick)
        self.frame = 0
        self._attempt = 0
        self.clock = time.monotonic
        self.scan = find_game_pids
        self.exe_state = exe_process_state
        self.exe_pids = exe_pids
        self._proc_poll: Future[_ProcessSnapshot] | None = None
        self._polled_runs: dict[str, _Run] = {}
        self._proc_snapshot: _ProcessSnapshot | None = None
        self._size_poll: Future[dict[str, tuple[int, int]]] | None = None
        self._size_runs: dict[str, _Run] = {}
        self.measure = _measure

    def busy(self) -> bool:
        return any(r.state in (LOADING, RUNNING) for r in self._runs.values())

    def state(self, key: str) -> str:
        run = self._runs.get(key)
        return run.state if run is not None else IDLE

    def activity(self, key: str) -> tuple[str, int]:
        """What a launch is waiting on: ("download"|"shaders", bytes so far), ("prepare", 0) or ("", 0)."""
        run = self._runs.get(key)
        if run is None or run.state == ERROR:
            return "", 0
        if run.phase:
            return run.phase, run.phase_bytes
        return ("prepare", 0) if run.state == LOADING else ("", 0)

    def prepare(self, key: str, name: str) -> int:
        """Show Loading while the launch command is being prepared; returns this attempt's id."""
        self._attempt += 1
        self._runs[key] = _Run(name, LOADING, self.clock(), preparing=True, attempt=self._attempt)
        self._changed(key)
        return self._attempt

    def is_preparing(self, key: str, attempt: int) -> bool:
        """True while this prepare() attempt is still the one shown (a late result must not launch)."""
        run = self._runs.get(key)
        return run is not None and run.preparing and run.attempt == attempt

    def cancel(self, key: str) -> None:
        """The launch did not happen (prepare failed or was refused): back to Play."""
        run = self._runs.get(key)
        if run is not None and run.preparing:
            self._finish(key)

    def launch(
        self,
        key: str,
        name: str,
        cmd: list[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        log_file: Path | None = None,
        watch: tuple[str, ...] = (),
        log_path: Path | None = None,
        exe_name: str = "",
        shader_dirs: tuple[Path, ...] = (),
        download_dirs: tuple[Path, ...] = (),
    ) -> None:
        """Start cmd and follow it (log_file: where its output goes; log_path: the log shown on errors).

        exe_name: the game's .exe file name, to notice a game that died while Proton stays hung.
        """
        proc = QProcess(self)
        cmd = _in_own_scope(cmd, env)
        proc.setProgram(cmd[0])
        proc.setArguments(cmd[1:])
        if cwd is not None:
            proc.setWorkingDirectory(str(cwd))
        if env is not None:
            qenv = QProcessEnvironment()
            for k, v in env.items():
                qenv.insert(k, v)
            proc.setProcessEnvironment(qenv)
        out = os.devnull  # never leave a pipe to us: a full pipe would block the game
        if log_file is not None:
            try:
                log_file.parent.mkdir(parents=True, exist_ok=True)
                log_file.write_bytes(b"")  # this run only; both streams then append to it
                out = str(log_file)
            except OSError as exc:
                logging.debug("Could not prepare game log file %s: %s", log_file, exc)
        proc.setStandardInputFile(QProcess.nullDevice())
        proc.setStandardOutputFile(out, QProcess.OpenModeFlag.Append)
        proc.setStandardErrorFile(out, QProcess.OpenModeFlag.Append)
        proc.setUnixProcessParameters(QProcess.UnixProcessFlag.CreateNewSession)
        old_exe_pids = self.exe_pids(exe_name)
        if watch and old_exe_pids:
            old_exe_pids &= self.scan(watch)
        prev = self._runs.get(key)
        if prev is not None and prev.proc is not None and prev.proc is not proc:
            old_proc = prev.proc
            if old_proc.state() == QProcess.ProcessState.NotRunning:
                old_proc.deleteLater()
            else:
                old_proc.finished.connect(old_proc.deleteLater)
        self._runs[key] = _Run(
            name, LOADING, self.clock(), watch, log_path or log_file, proc, exe_name=exe_name,
            old_exe_pids=old_exe_pids, shader_dirs=shader_dirs, download_dirs=download_dirs,
        )
        proc.errorOccurred.connect(lambda err, k=key, p=proc: self._on_error(k, p, err))
        proc.finished.connect(lambda code, status, k=key, p=proc: self._on_finished(k, p, code, status))
        proc.started.connect(lambda k=key: self._changed(k))
        proc.start()
        self._changed(key)

    def watch_only(self, key: str, name: str, watch: tuple[str, ...]) -> None:
        """A game started by someone else (Steam): Loading until its process shows up in /proc."""
        self._runs[key] = _Run(name, LOADING, self.clock(), watch, steam=True, exited_at=self.clock())
        self._changed(key)

    def stop(self, key: str) -> None:
        """Ask the running game to close (SIGTERM to its session and the processes found for it)."""
        run = self._runs.get(key)
        if run is None or run.state != RUNNING:
            return
        run.stopping = True
        self._terminate(run)

    def _terminate(self, run: _Run) -> None:
        """SIGTERM to our session and to every currently live process found for the game."""
        pids = self.scan(run.watch)
        for pid in run.pids:
            if pid in pids:
                continue
            expected_epoch = run.pid_epochs.get(pid)
            if expected_epoch is not None and process_start_epoch(pid) == expected_epoch:
                pids.add(pid)
        if run.proc is not None and run.proc.state() != QProcess.ProcessState.NotRunning:
            pid = int(run.proc.processId())
            if pid > 0:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except OSError:
                    run.proc.terminate()
            else:
                run.proc.terminate()
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

    def kill_pids(
        self, pids: set[int], grace_ms: int = 3000, *, on_finished: Callable[[], None] | None = None,
    ) -> None:
        """SIGTERM now, SIGKILL to whatever is left after grace_ms (guarding against PID reuse)."""
        epochs = {pid: process_start_epoch(pid) for pid in pids}
        for pid, epoch in epochs.items():
            if epoch is None:
                continue
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass

        def _kill() -> None:
            for pid, orig_epoch in epochs.items():
                if orig_epoch is None:
                    continue
                cur_epoch = process_start_epoch(pid)
                if cur_epoch is None or cur_epoch != orig_epoch:
                    continue
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            if on_finished is not None:
                on_finished()

        QTimer.singleShot(grace_ms, self, _kill)

    def acknowledge(self, key: str) -> None:
        """The error was shown: back to Play."""
        if self.state(key) == ERROR:
            self._finish(key)

    def release(self) -> None:
        """Stop monitoring (the app is closing): running games keep running."""
        self._timer.stop()
        self._discard_polls()
        for run in self._runs.values():
            if run.proc is not None:
                run.proc.blockSignals(True)
                if run.proc.state() != QProcess.ProcessState.NotRunning:
                    run.proc.setParent(None)
                    _RELEASED.append(run.proc)
        self._runs.clear()

    def _discard_polls(self) -> None:
        if self._proc_poll is not None:
            self._proc_poll.cancel()
            self._proc_poll = None
        self._polled_runs.clear()
        if self._size_poll is not None:
            self._size_poll.cancel()
            self._size_poll = None
        self._size_runs.clear()

    # -- internals -------------------------------------------------------------

    def _changed(self, key: str) -> None:
        if self.state(key) == RUNNING:
            self.game_started.emit()
        busy = self.busy()
        if busy and not self._timer.isActive():
            self._timer.start()
        elif not busy and self._timer.isActive():
            self._timer.stop()
            self._discard_polls()
        self.changed.emit(key)

    def _finish(self, key: str) -> None:
        run = self._runs.pop(key, None)
        self._changed(key)
        if run is not None and run.state == RUNNING:
            if run.steam:
                self.steam_session_ended.emit(key)  # no playtime: Steam may restart the game under another pid
            else:
                self.session_ended.emit(key, max(0.0, self.clock() - run.started))

    def _fail(self, key: str, message: str) -> None:
        run = self._runs.get(key)
        if run is None:
            return
        run.state = ERROR
        tail = log_tail(run.log_path)
        diag = message + (("\n\n" + tr("play.log_tail", path=run.log_path) + "\n" + tail) if tail else "")
        self._changed(key)
        self.failed.emit(key, run.name, diag)

    def _on_error(self, key: str, proc: QProcess, err: QProcess.ProcessError) -> None:
        run = self._runs.get(key)
        if run is None or run.proc is not proc or err != QProcess.ProcessError.FailedToStart:
            return
        run.proc = None
        proc.deleteLater()
        self._fail(key, tr("play.failed_to_start", err=proc.errorString()))

    def _on_finished(self, key: str, proc: QProcess, code: int, status: QProcess.ExitStatus) -> None:
        run = self._runs.get(key)
        if run is None or run.proc is not proc:
            return
        run.proc = None
        proc.deleteLater()
        now = self.clock()
        if run.state == ERROR:  # already diagnosed (blocked by an old instance): nothing more to say
            return
        if run.hung:
            self._fail(key, tr("play.hung"))
            return
        if run.stopping:
            self._finish(key)
            return
        failed = code != 0 or status == QProcess.ExitStatus.CrashExit
        quick = now - run.started < self.FAST_FAIL_S
        if failed and quick:
            self._fail(key, tr("play.exit_error", code=code if status != QProcess.ExitStatus.CrashExit else "crash"))
        elif failed or not quick:
            self._finish(key)  # played for a while, then closed (or crashed later): back to Play
        else:
            # A scan started before handoff may contain only process states, not folder matches.
            self._polled_runs.pop(key, None)
            run.exited_at = now  # quick exit 0: look for the real game process
            self._tick_run(key, run, now)

    def _watch_pids(self, watch: tuple[str, ...]) -> set[int]:
        if self._proc_snapshot is not None:
            return self._proc_snapshot.matches.get(watch, set())
        return self.scan(watch)

    def _named_pids(self, name: str) -> set[int]:
        if self._proc_snapshot is not None:
            return self._proc_snapshot.exe_pids(name)
        return self.exe_pids(name)

    def _started(self, run: _Run, now: float) -> bool:
        """Running: without a known .exe, our process alive RUNNING_AFTER_S; with one, a new .exe process."""
        if now - run.started < self.RUNNING_AFTER_S:
            return False
        if not run.exe_name:
            return True
        pids = self._named_pids(run.exe_name) - run.old_exe_pids
        return bool(pids and (not run.watch or pids & self._watch_pids(run.watch)))

    def _has_live_child_exe(self, run: _Run, proc_root: str = "/proc") -> bool:
        """True if another live Windows .exe runs inside run.watch (bootstrapper handed off to real exe)."""
        if not run.watch:
            return False
        pids = self._watch_pids(run.watch) - run.old_exe_pids
        if self._proc_snapshot is not None:
            return bool(pids & self._proc_snapshot.child_exes)
        for pid in pids:
            stat = _read(f"{proc_root}/{pid}/stat")
            start, end = stat.find(b"("), stat.rfind(b")")
            if start < 0 or end < 0 or stat[end + 2 : end + 3] == b"Z":
                continue
            if stat[start + 1:end].lower() in _WINE_BACKGROUND_EXES:
                continue
            cmd_low = _read(f"{proc_root}/{pid}/cmdline").replace(b"\0", b" ").lower()
            if b".exe" in cmd_low and b"proton" not in cmd_low and b"wineserver" not in cmd_low:
                return True
        return False

    def _check_hung(self, run: _Run, now: float) -> None:
        """The game .exe is a zombie and nothing alive has its name: Proton hung after the game died."""
        if self._proc_snapshot is not None:
            scope = self._watch_pids(run.watch) if run.watch else None
            session = int(run.proc.processId()) if run.proc is not None else 0
            alive, zombie = self._proc_snapshot.exe_state(run.exe_name, scope, session)
        elif run.watch:
            session = int(run.proc.processId()) if run.proc is not None else 0
            alive, zombie = self.exe_state(run.exe_name, scope=self._watch_pids(run.watch), session_id=session)
        else:
            alive, zombie = self.exe_state(run.exe_name)
        if not zombie or alive or self._has_live_child_exe(run):
            run.zombie_since = None
            return
        if run.zombie_since is None:
            run.zombie_since = now
        elif now - run.zombie_since >= self.HUNG_AFTER_S:
            run.hung = True
            self._terminate(run)  # nothing of the game is left to lose; finished() then shows the error

    def _tick(self) -> None:
        self.frame += 1
        now = self.clock()
        self._poll_sizes(now)
        runs = dict(self._runs)
        if self.scan is not find_game_pids or self.exe_state is not exe_process_state or self.exe_pids is not exe_pids:
            for key, run in runs.items():
                if self._runs.get(key) is not run:
                    continue
                self._tick_run(key, run, now)
            return
        if self._proc_poll is not None and self._proc_poll.done():
            poll = self._proc_poll
            self._proc_poll = None
            try:
                self._proc_snapshot = poll.result()
            except Exception as exc:
                logging.getLogger(__name__).warning("Background process scan failed: %s", exc)
                self._proc_snapshot = None
        try:
            for key, run in runs.items():
                if self._runs.get(key) is not run:
                    continue
                needs_proc = not run.preparing and run.state != ERROR and (
                    (run.proc is None and bool(run.watch)) or bool(run.exe_name)
                )
                if not needs_proc or (self._proc_snapshot is not None and self._polled_runs.get(key) is run):
                    self._tick_run(key, run, now)
                elif run.state == LOADING:
                    self.changed.emit(key)
        finally:
            self._proc_snapshot = None
        if self._proc_poll is None:
            active = {
                key: run for key, run in self._runs.items()
                if not run.preparing and run.state != ERROR and (run.proc is None or run.exe_name)
            }
            watches = {run.watch for run in active.values() if run.watch}
            names = {run.exe_name for run in active.values() if run.exe_name}
            if watches or names:
                self._polled_runs = active
                self._proc_poll = _PROC_POOL.submit(
                    _poll_processes, watches, names, _PROC_ROOT,
                    all(run.proc is not None and run.state == RUNNING for run in active.values()),
                )

    def _poll_sizes(self, now: float) -> None:
        """Collect the last folder measurement (taken off the GUI thread) and start the next one."""
        if self._size_poll is not None:
            if not self._size_poll.done():
                return
            poll, self._size_poll = self._size_poll, None
            try:
                sizes = poll.result()
            except Exception as exc:
                logging.getLogger(__name__).debug("Cache folder measurement failed: %s", exc)
                sizes = {}
            for key, (shader, download) in sizes.items():
                run = self._runs.get(key)
                if run is not None and self._size_runs.get(key) is run:  # not a newer launch of the same game
                    self._apply_sizes(key, run, now, shader, download)
        if self.frame % self.SIZE_EVERY_TICKS:
            return
        jobs = {
            key: (run.shader_dirs if not run.shaders_done else (), run.download_dirs if run.state == LOADING else ())
            for key, run in self._runs.items()
            if run.state in (LOADING, RUNNING) and not run.preparing
            and ((run.shader_dirs and not run.shaders_done) or (run.download_dirs and run.state == LOADING))
        }
        if jobs:
            self._size_runs = {key: self._runs[key] for key in jobs}
            self._size_poll = _PROC_POOL.submit(self.measure, jobs)

    def _apply_sizes(self, key: str, run: _Run, now: float, shader: int, download: int) -> None:
        before = (run.phase, run.phase_bytes)
        if run.base_shader is None:  # first measurement of this launch: the baseline
            run.first_sample_at = now
            run.base_shader, run.last_shader, run.base_download = shader, shader, download
            return
        if run.state == LOADING and run.download_dirs:
            grown = download - run.base_download
            if grown >= self.GROWTH_MIN_BYTES and run.phase != "shaders":
                run.phase, run.phase_bytes = "download", grown
        elif run.phase == "download":
            run.phase, run.phase_bytes = "", 0
        if run.shader_dirs and not run.shaders_done:
            step = shader - run.last_shader
            run.last_shader = shader
            if step >= self.GROWTH_MIN_BYTES or (run.phase == "shaders" and step > 0):
                run.phase, run.shader_growth_at = "shaders", now
            if run.phase == "shaders":
                run.phase_bytes = max(0, shader - run.base_shader)
                if now - run.shader_growth_at >= self.SHADER_QUIET_S:
                    run.phase, run.phase_bytes, run.shaders_done = "", 0, True
            elif now - run.first_sample_at >= self.SHADER_START_S:
                run.shaders_done = True
        if (run.phase, run.phase_bytes) != before:
            self.changed.emit(key)

    def _tick_run(self, key: str, run: _Run, now: float) -> None:
        if run.state == ERROR:
            return
        if run.preparing:
            # Preparing can download (the official MangoHud): only a worker that never answered times out.
            if now - run.started >= self.PREPARE_TIMEOUT_S:
                self._finish(key)
            else:
                self.changed.emit(key)
            return
        if run.proc is not None:  # our process is alive
            if run.state == LOADING and self._started(run, now):
                run.state = RUNNING
                self._changed(key)
            elif run.state == LOADING and run.exe_name and now - run.started >= self.LOADING_TIMEOUT_S:
                old = run.old_exe_pids & self._named_pids(run.exe_name)
                if old:  # Proton is waiting for the old instance: this launch never shows anything
                    self._fail(key, tr("play.blocked_by_old", pids=", ".join(map(str, sorted(old)))))
                    if run.proc is not None and run.proc.state() != QProcess.ProcessState.NotRunning:
                        pid = int(run.proc.processId())
                        if pid > 0:
                            try:
                                os.killpg(pid, signal.SIGTERM)
                            except OSError:
                                run.proc.terminate()
                        else:
                            run.proc.terminate()
                else:  # the .exe never showed under its name (a launcher exe): trust our process
                    run.state = RUNNING
                    self._changed(key)
            elif run.state == LOADING:
                self.changed.emit(key)
            elif run.exe_name and not run.hung and not run.stopping:
                self._check_hung(run, now)
            return
        pids = self._watch_pids(run.watch)
        if pids:
            run.pids, run.misses = pids, 0
            for pid in pids:
                if pid not in run.pid_epochs:
                    ep = process_start_epoch(pid)
                    if ep is not None:
                        run.pid_epochs[pid] = ep
            if run.state == LOADING:
                run.state = RUNNING
                self._changed(key)
            return
        if run.state == RUNNING:
            run.misses += 1
            if run.misses >= self.GONE_TICKS or run.stopping:
                self._finish(key)
            return
        exited = run.exited_at if run.exited_at is not None else run.started
        if now - run.started >= self.LOADING_TIMEOUT_S or (not run.steam and now - exited >= self.CHILD_GRACE_S):
            if not run.steam and exited - run.started < self.FAST_FAIL_S:
                self._fail(key, tr("play.closed_at_once"))
                return
            self._finish(key)
            self.timed_out.emit(key, run.name, run.steam)
            return
        self.changed.emit(key)
