"""Game folder scanner, executable ranker, and Steam AppID detector."""

from __future__ import annotations

import os
import re
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path

from .app_paths import save_dir_pair
from .fsutil import open_regular_fd, unescape_mount
from .fsutil import read_mountinfo as _read_mountinfo
from .gameinfo import detect_game_tech, is_unreal_binary_name
from .library import LIBRARY_DIRNAMES_LOWER

# AppID hint files are a few bytes; a game folder from anywhere must not make the scan read gigabytes.
_HINT_FILE_MAX_BYTES = 64 * 1024


def _read_hint_text(path: Path) -> str:
    """Read a regular file of at most _HINT_FILE_MAX_BYTES without following a final symlink.

    A larger file is no hint: it reads as empty rather than truncated.
    """
    with os.fdopen(open_regular_fd(path), "rb") as fh:
        data = fh.read(_HINT_FILE_MAX_BYTES + 1)
    return "" if len(data) > _HINT_FILE_MAX_BYTES else data.decode("utf-8-sig", errors="ignore")


IGNORED_EXE_PATTERNS = (
    "unins",
    "crashhandler",
    "crashreport",
    "unitycrashhandler",
    "crs-uploader",
    "crs-handler",
    "vcredist",
    "vc_redist",
    "dxsetup",
    "dxwebsetup",
    "ueprereq",
    "ue4prereq",
    "dotnet",
    "physx",
    "directx",
    "setup",
    "redist",
    "easyanticheat",
    "battleye",
    "quicksfv",
    "notificationhelper",
    "bugreport",
)

UTILITY_EXE_PATTERNS = (
    "launcher",
    "updater",
    "config",
    "settings",
    "benchmark",
    "server",
    "dedicated",
    "editor",
    "crashpad",
    "cefprocess",
    "webview",
    "helper",
    "bootstrapper",
)

SCENE_TAG_RE = re.compile(
    r"(?:^|[\.\-_ ])(InsaneRamZes|RUNE|CODEX|EMPRESS|FLT|TENOKE|ElAmigos|FitGirl|DODI|"
    r"GOG|Portable|Complete[.\-_ ]Edition|Ultimate[.\-_ ]Edition|Deluxe[.\-_ ]Edition)"
    r"(?=$|[\.\-_ ]).*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DetectedGame:
    """A discovered game folder with ranked candidate executables."""

    name: str
    root_dir: Path
    executables: list[Path]
    primary_exe: Path
    steam_appid: int | None
    looks_like_game: bool = True  # False: another program (a tool, an installer, a school exercise)
    reason: str = ""


_PE_GUI = 2  # IMAGE_SUBSYSTEM_WINDOWS_GUI; 3 is a console (terminal) program


def _pe_subsystem(exe: Path) -> int | None:
    """The PE subsystem of an .exe (2 = window, 3 = terminal), None when it cannot be read."""
    try:
        with exe.open("rb") as fh:
            head = fh.read(4096)
        pe = struct.unpack_from("<I", head, 0x3C)[0]
        if head[pe:pe + 4] != b"PE\0\0":
            return None
        return int(struct.unpack_from("<H", head, pe + 24 + 68)[0])
    except (OSError, struct.error):
        return None


def _only_loose_exes(folder: Path, interrupted: Callable[[], bool]) -> bool:
    """Whether a folder contains only unrelated loose executables."""
    count = 0
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if interrupted() or not entry.name.lower().endswith(".exe") or not entry.is_file():
                    return False
                count += 1
    except OSError:
        return False
    return count >= 2


# "Java" is any program bundled with its own JRE (tax returns, office tools): Java games use LWJGL.
_NOT_GAME_ENGINES = ("-", "Other", "Java")


def looks_like_game(
    game: DetectedGame,
    *,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> bool:
    """Whether the folder has a store marker or recognized game technology."""
    return _game_verdict(game, should_stop=should_stop, deadline=deadline).looks_like_game


def _game_verdict(
    game: DetectedGame,
    *,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> DetectedGame:
    if game.reason:
        return game

    def interrupted() -> bool:
        return (should_stop is not None and should_stop()) or (
            deadline is not None and time.monotonic() >= deadline
        )

    if interrupted():
        return game
    if _only_loose_exes(game.primary_exe.parent, interrupted):
        return replace(game, looks_like_game=interrupted())
    partial = False

    def _mark_partial() -> None:
        nonlocal partial
        partial = True

    for exe in [game.primary_exe, *[e for e in game.executables if e != game.primary_exe][:3]]:
        if interrupted():
            return game
        if _pe_subsystem(exe) not in (None, _PE_GUI):
            continue
        graphics, engine = detect_game_tech(
            exe,
            game.root_dir,
            should_stop=should_stop,
            deadline=deadline,
            on_partial=_mark_partial,
        )
        if graphics != "-" or engine not in _NOT_GAME_ENGINES:
            return replace(game, reason=graphics if graphics != "-" else engine)
    return replace(game, looks_like_game=partial or interrupted())


def _judged(
    game: DetectedGame | None,
    *,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> DetectedGame | None:
    if game is None:
        return None
    try:
        return _game_verdict(game, should_stop=should_stop, deadline=deadline)
    except Exception:
        return game  # never hide a folder because the check itself failed


def clean_game_name(raw_name: str) -> str:
    """Normalize a folder or archive name into a clean game title."""
    cleaned = SCENE_TAG_RE.sub("", raw_name)
    cleaned = cleaned.replace(".", " ").replace("_", " ")
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_")
    return cleaned or raw_name


def _parse_valid_appid(raw: str) -> int | None:
    s = raw.strip()
    if not s or len(s) > 10 or not (s.isascii() and s.isdigit()):
        return None
    try:
        val = int(s)
    except ValueError:
        return None
    return val if 1 <= val <= 0xFFFFFFFF else None


def detect_steam_appid(game_dir: Path) -> int | None:
    """Check common Steam emulator/appid files for an official numeric Steam AppID."""
    def _read_appid_txt(path: Path) -> int | None:
        if not path.is_file():
            return None
        try:
            text = _read_hint_text(path).strip()
        except OSError:
            return None
        return _parse_valid_appid(text)

    root_parsed = _read_appid_txt(game_dir / "steam_appid.txt")
    if root_parsed is not None:
        return root_parsed

    appid_files: list[Path] = []
    ini_files: dict[str, list[Path]] = {
        "steam_emu.ini": [],
        "rune.ini": [],
        "tenoke.ini": [],
        "flt.ini": [],
    }
    base_parts = len(game_dir.parts)
    for dirpath, dirnames, filenames in os.walk(game_dir, followlinks=False):
        cur = Path(dirpath)
        depth = len(cur.parts) - base_parts
        if depth >= 8:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        for fname in filenames:
            low = fname.lower()
            if low == "steam_appid.txt":
                appid_files.append(cur / fname)
            elif low in ini_files:
                ini_files[low].append(cur / fname)

    for appid_file in appid_files:
        parsed = _read_appid_txt(appid_file)
        if parsed is not None:
            return parsed

    for ini_name in ("steam_emu.ini", "rune.ini", "tenoke.ini", "flt.ini"):
        for match in ini_files[ini_name]:
            try:
                content = _read_hint_text(match)
            except OSError:
                continue
            pattern = (
                r"^\s*(?:AppId|id)\s*=\s*(\d+)"
                if ini_name == "tenoke.ini"
                else r"^\s*AppId\s*=\s*(\d+)"
            )
            m = re.search(pattern, content, re.MULTILINE | re.IGNORECASE)
            if m:
                parsed = _parse_valid_appid(m.group(1))
                if parsed is not None:
                    return parsed
    return None


def detect_exe_kind(exe_path: Path) -> str:
    """Inspect executable magic bytes and return windows_pe, linux_elf, or unknown."""
    try:
        with open(exe_path, "rb") as handle:
            header = handle.read(64)
            if header.startswith(b"\x7fELF"):
                return "linux_elf"
            if header.startswith(b"MZ") and len(header) == 64:
                e_lfanew = int.from_bytes(header[60:64], "little")
                if e_lfanew >= 4:
                    handle.seek(e_lfanew)
                    if handle.read(4) == b"PE\x00\x00":
                        return "windows_pe"
    except OSError:
        return "unknown"
    return "unknown"


def is_native_linux_exe(path: Path) -> bool:
    """True for Linux ELF binaries and shebang scripts (e.g. GOG's start.sh).

    home2play supports Windows games only: this only recognizes native games so they can be
    refused at install time and shown as not supported when an older version added them.
    """
    if detect_exe_kind(path) == "linux_elf":
        return True
    try:
        with open(path, "rb") as handle:
            return handle.read(2) == b"#!"
    except OSError:
        return False


def gog_product_id(game_dir: Path) -> str:
    """Return the GOG product id from goggame-<id>.info (used as STORE=gog GAMEID lookup key)."""
    for pattern in ("goggame-*.info", "*/goggame-*.info"):
        for info in sorted(game_dir.glob(pattern)):
            if not info.is_file() or info.is_symlink():
                continue
            m = re.fullmatch(r"goggame-(\d+)\.info", info.name)
            if m:
                return m.group(1)
    return ""


# DRM-free emulators/cracks that need DLL overrides under Wine/Proton.
_ONLINEFIX_OVERRIDES = "OnlineFix64=n;SteamOverlay64=n;winmm=n,b;dnet=n;steam_api64=n;winhttp=n,b"
_STEAM_API_OVERRIDES = "steam_api64=n;steam_api=n"
_STEAMCLIENT_OVERRIDES = "steamclient64=n;steamclient=n"


def _lower_names(folder: Path) -> set[str]:
    try:
        return {p.name.lower() for p in folder.iterdir()}
    except OSError:
        return set()


def detect_steam_emulator(exe_path: Path, game_dir: Path) -> tuple[str, str]:
    """Return (kind, WINEDLLOVERRIDES) for OnlineFix, Goldberg or CODEX found next to the game exe.

    kind is "onlinefix", "goldberg", "codex" or "". Goldberg's experimental steamclient(64).dll
    must be loaded as native, otherwise Proton's built-in lsteamclient replaces it.
    """
    folders = [exe_path.parent]
    if game_dir != exe_path.parent:
        folders.append(game_dir)
    names: set[str] = set()
    for folder in folders:
        names |= _lower_names(folder)
    if "onlinefix.ini" in names or "onlinefix64.dll" in names or "onlinefix.dll" in names:
        return "onlinefix", _ONLINEFIX_OVERRIDES
    has_api = "steam_api64.dll" in names or "steam_api.dll" in names
    goldberg_markers = {"steam_settings", "coldclientloader.ini", "steam_interfaces.txt", "local_save.txt"}
    if names & goldberg_markers and (has_api or "steamclient64.dll" in names):
        overrides = _STEAM_API_OVERRIDES
        if "steamclient64.dll" in names or "steamclient.dll" in names:
            overrides = f"{overrides};{_STEAMCLIENT_OVERRIDES}"
        return "goldberg", overrides
    if has_api and names & {"steam_emu.ini", "codex64.dll", "codex.ini"}:
        return "codex", _STEAM_API_OVERRIDES
    return "", ""


def detect_pe_arch(exe_path: Path) -> str:
    """Inspect executable header and return 'x64', 'x86', 'linux_elf', or 'unknown'."""
    try:
        with open(exe_path, "rb") as handle:
            header = handle.read(64)
            if header.startswith(b"\x7fELF"):
                return "linux_elf"
            if not header.startswith(b"MZ") or len(header) < 64:
                return "unknown"
            e_lfanew = int.from_bytes(header[60:64], "little")
            if e_lfanew < 4:
                return "unknown"
            handle.seek(e_lfanew)
            pe_hdr = handle.read(6)
            if len(pe_hdr) < 6 or pe_hdr[:4] != b"PE\x00\x00":
                return "unknown"
            machine = int.from_bytes(pe_hdr[4:6], "little")
            if machine == 0x8664:
                return "x64"
            if machine == 0xAA64:
                return "arm64"
            if machine == 0x014C:
                return "x86"
    except OSError:
        return "unknown"
    return "unknown"


def is_proton_exe(path: Path) -> bool:
    """True for a Windows PE x86/x64 executable (what Proton runs); DOS, ARM64 or unreadable -> False."""
    return detect_pe_arch(path) in ("x86", "x64")


def _extract_steam_appid(
    appid_files: list[Path],
    ini_files: dict[str, list[Path]],
) -> int | None:
    """Parse Steam AppID from collected steam_appid.txt or emulator .ini files."""
    for appid_file in appid_files:
        try:
            text = _read_hint_text(appid_file).strip()
        except OSError:
            continue
        parsed = _parse_valid_appid(text)
        if parsed is not None:
            return parsed

    for ini_name in ("steam_emu.ini", "rune.ini", "tenoke.ini", "flt.ini"):
        pattern = (
            r"^\s*(?:AppId|id)\s*=\s*(\d+)"
            if ini_name == "tenoke.ini"
            else r"^\s*AppId\s*=\s*(\d+)"
        )
        for match in ini_files[ini_name]:
            try:
                content = _read_hint_text(match)
            except OSError:
                continue
            m = re.search(pattern, content, re.MULTILINE | re.IGNORECASE)
            if m:
                parsed = _parse_valid_appid(m.group(1))
                if parsed is not None:
                    return parsed
    return None


CANDIDATE_SCAN_MAX_ENTRIES = 8000
DEFAULT_ROOT_SCAN_TIMEOUT_S = 10.0
DEFAULT_TOTAL_SCAN_TIMEOUT_S = 20.0


def _scan_game_tree_scandir(
    game_dir: Path,
    exe_max_depth: int = 4,
    appid_max_depth: int = 8,
    should_stop: Callable[[], bool] | None = None,
    *,
    max_entries: int = CANDIDATE_SCAN_MAX_ENTRIES,
    deadline: float | None = None,
) -> tuple[list[Path], int | None, str]:
    """Traverse game_dir once, collecting ranked exes, Steam AppID and store markers.

    should_stop: polled between folders; when it says True the walk gives up and finds nothing.
    deadline / max_entries: when hit, stop walking and decide with what was found so far.
    """
    exe_scored: list[tuple[tuple[int, int, int, int, int], Path]] = []
    appid_files: list[Path] = []
    ini_files: dict[str, list[Path]] = {
        "steam_emu.ini": [],
        "rune.ini": [],
        "tenoke.ini": [],
        "flt.ini": [],
    }
    max_dir_depth = max(exe_max_depth - 1, appid_max_depth)
    queue: deque[tuple[Path, int]] = deque([(game_dir, 0)])
    visited_entries = 0
    store = ""

    while queue:
        if should_stop is not None and should_stop():
            return [], None, ""
        if visited_entries >= max_entries:
            break
        if deadline is not None and time.monotonic() >= deadline:
            break
        cur_dir, dir_depth = queue.popleft()
        subdirs: list[Path] = []
        collect_exes = dir_depth < exe_max_depth
        collect_appid = dir_depth <= appid_max_depth
        descend = dir_depth < max_dir_depth
        rel_depth = dir_depth + 1
        budget_hit = False

        try:
            with os.scandir(cur_dir) as it:
                for entry in it:
                    visited_entries += 1
                    if visited_entries > max_entries:
                        budget_hit = True
                        break
                    if (visited_entries & 255) == 0:
                        if should_stop is not None and should_stop():
                            return [], None, ""
                        if deadline is not None and time.monotonic() >= deadline:
                            budget_hit = True
                            break
                    name = entry.name
                    low = name.lower()
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if dir_depth <= 2 and not store:
                                if low == ".egstore":
                                    store = "Epic"
                                elif low == ".itch":
                                    store = "itch"
                            if descend and not name.startswith(".") and low not in HOME_SCAN_SKIP:
                                subdirs.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue

                    if dir_depth <= 2 and not store:
                        if low == "steam_appid.txt":
                            store = "Steam"
                        elif low.startswith("goggame-") and low.endswith(".info"):
                            store = "GOG"

                    if collect_exes and low.endswith(".exe"):
                        if not any(pat in low for pat in IGNORED_EXE_PATTERNS) and is_proton_exe(Path(entry.path)):
                            try:
                                size_neg = -entry.stat(follow_symlinks=False).st_size
                            except OSError:
                                size_neg = 0
                            is_utility = 1 if any(pat in low for pat in UTILITY_EXE_PATTERNS) else 0
                            is_shipping = 0 if is_unreal_binary_name(low) else 1
                            is_root = 0 if rel_depth == 1 else 1
                            score = (is_utility, is_shipping, is_root, rel_depth, size_neg)
                            exe_scored.append((score, Path(entry.path)))
                    elif collect_appid:
                        if low == "steam_appid.txt":
                            appid_files.append(Path(entry.path))
                        elif low in ini_files:
                            ini_files[low].append(Path(entry.path))
        except OSError:
            continue

        if budget_hit:
            break

        if subdirs:
            subdirs.sort(key=lambda p: p.name)
            for sub in subdirs:
                queue.append((sub, dir_depth + 1))

    ranked_exes = [path for _, path in sorted(exe_scored)]  # Windows games only
    steam_appid = _extract_steam_appid(appid_files, ini_files)
    return ranked_exes, steam_appid, store


def scan_game_folder(
    game_dir: Path,
    should_stop: Callable[[], bool] | None = None,
    *,
    deadline: float | None = None,
) -> DetectedGame | None:
    """Inspect a single game directory and return a DetectedGame if executables exist."""
    if not game_dir.is_dir():
        return None
    exes, steam_appid, store = _scan_game_tree_scandir(game_dir, should_stop=should_stop, deadline=deadline)
    if not exes:
        return None
    return DetectedGame(
        name=clean_game_name(game_dir.name),
        root_dir=game_dir,
        executables=exes,
        primary_exe=exes[0],
        steam_appid=steam_appid,
        reason=store,
    )


# The home walk goes down until it meets each game folder, within these safety limits.
HOME_SCAN_MAX_DEPTH = 8
HOME_SCAN_MAX_DIRS = 20000
# Never walked when searching the home folder: heavy, irrelevant or full of Windows exes that are not games.
HOME_SCAN_SKIP = frozenset(
    {
        "compatdata", "prefixes", "pfx", "drive_c", "node_modules", "steamapps", "shadercache",
        *LIBRARY_DIRNAMES_LOWER, "lost+found", "system volume information", "__pycache__", "snap",
        ".git", ".hg", ".svn", "site-packages", "dist-packages", "venv", ".venv", "virtualenv",
        "bower_components", ".cache", ".npm", ".yarn", ".pnpm-store", ".tox", ".mypy_cache",
        ".pytest_cache", ".ruff_cache",
        # Repack / installer side folders (QuickSFV.exe, redistributables) are never the game.
        "md5", "_redist", "redist", "_commonredist", "commonredist", "directx", "vcredist", "__installer",
    }
)
# Folders that hold the exe but are not the game itself (Game/bin/Game.exe -> Game).
_BIN_DIR_NAMES = frozenset(
    {"bin", "bin32", "bin64", "x64", "x86", "win64", "win32", "binaries", "system", "windows", "game"}
)
# Folders right under home that hold many things (a loose setup.exe there is not a game): always walked into.
_HOME_CONTAINERS = frozenset(
    {"games", "jogos", "downloads", "desktop", "documents", "syncthing", "music", "pictures", "videos",
     "public", "templates", "área de trabalho", "documentos", "transferências"}
)


def _dir_has_game_exe(
    path: Path,
    *,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> bool:
    """True if the folder directly holds a game executable."""
    try:
        with os.scandir(path) as it:
            for index, entry in enumerate(it):
                if (index & 255) == 0 and (
                    (should_stop is not None and should_stop())
                    or (deadline is not None and time.monotonic() >= deadline)
                ):
                    return False
                low = entry.name.lower()
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    if low.endswith(".exe") and not any(pat in low for pat in IGNORED_EXE_PATTERNS):
                        if is_proton_exe(Path(entry.path)):
                            return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def _any_child_has_game_exe(
    path: Path,
    *,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> bool:
    """True if a visible subfolder directly holds a game executable (the folder holds games)."""
    try:
        with os.scandir(path) as it:
            for index, entry in enumerate(it):
                if (index & 255) == 0 and (
                    (should_stop is not None and should_stop())
                    or (deadline is not None and time.monotonic() >= deadline)
                ):
                    return False
                if entry.name.startswith(".") or entry.name.lower() in HOME_SCAN_SKIP:
                    continue
                try:
                    if entry.is_dir(follow_symlinks=False) and _dir_has_game_exe(
                        Path(entry.path), should_stop=should_stop, deadline=deadline
                    ):
                        return True
                except OSError:
                    continue
    except OSError:
        return False
    return False


def find_home_game_dirs(
    home: Path,
    max_depth: int = HOME_SCAN_MAX_DEPTH,
    max_dirs: int = HOME_SCAN_MAX_DIRS,
    should_stop: Callable[[], bool] | None = None,
    *,
    deadline: float | None = None,
    on_partial: Callable[[], None] | None = None,
) -> list[Path]:
    """Game folders under home: walks down until the first folder that holds an exe.

    Hidden folders and HOME_SCAN_SKIP are never entered, symlinks are not followed, and a folder
    that holds an exe is not walked further (the per-game scan looks inside it). The walk stops
    after max_dirs folders and never goes deeper than max_depth levels.
    """
    found: list[Path] = []
    queue: deque[tuple[Path, int]] = deque([(home, 0)])
    save_roots = save_dir_pair(home)
    visited = 0
    while queue and visited < max_dirs:
        if should_stop is not None and should_stop():
            return []
        if deadline is not None and time.monotonic() >= deadline:
            if on_partial is not None:
                on_partial()
            break
        cur, depth = queue.popleft()
        visited += 1
        subdirs: list[Path] = []
        seen_entries = 0
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if (seen_entries & 255) == 0:
                        if should_stop is not None and should_stop():
                            return []
                        if deadline is not None and time.monotonic() >= deadline:
                            if on_partial is not None:
                                on_partial()
                            return found
                    seen_entries += 1
                    if entry.name.startswith(".") or entry.name.lower() in HOME_SCAN_SKIP:
                        continue
                    try:
                        if not entry.is_symlink() and entry.is_dir(follow_symlinks=False):
                            subdirs.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
        subdirs.sort(key=lambda p: p.name)
        for sub in subdirs:
            if sub in save_roots:
                continue
            if should_stop is not None and should_stop():
                return []
            if deadline is not None and time.monotonic() >= deadline:
                if on_partial is not None:
                    on_partial()
                return found
            container = depth == 0 and sub.name.lower() in _HOME_CONTAINERS
            if not container and _dir_has_game_exe(sub):
                game_dir = sub
                while (
                    game_dir.name.lower() in _BIN_DIR_NAMES
                    and game_dir.parent != home
                    and not (game_dir.parent.parent == home and game_dir.parent.name.lower() in _HOME_CONTAINERS)
                ):
                    game_dir = game_dir.parent
                if game_dir not in found:
                    found.append(game_dir)
            elif depth + 1 < max_depth:
                queue.append((sub, depth + 1))
    if queue and visited >= max_dirs and on_partial is not None:
        on_partial()
    return found


# Filesystems that live on a real disk / card (pseudo, network and overlay mounts are ignored).
_DISK_FSTYPES = frozenset({"ext4", "btrfs", "xfs", "f2fs", "exfat", "vfat", "ntfs", "ntfs3", "fuseblk"})
# System mount points (the system disk itself, not a games disk).
_SYSTEM_MOUNTS = frozenset(
    {"/", "/home", "/boot", "/efi", "/var", "/tmp", "/usr", "/opt", "/srv", "/nix", "/snap", "/root",
     "/etc", "/sysroot", "/esp"}
)
# Nothing under these is a games disk (except /run/media and /var/mnt).
_SYSTEM_TREES = ("/proc", "/sys", "/dev", "/run", "/boot", "/efi", "/usr", "/nix", "/snap", "/var", "/sysroot", "/esp")
_DISK_TREE_EXCEPTIONS = ("/run/media", "/var/mnt")
_SKIP_DISK_CHILDREN = frozenset({"steamapps", "prefixes", "caches", "lost+found", "system volume information"})


def _mount_usable(mount: str) -> bool:
    """The mount point is a folder this user can list and enter (not e.g. root's 0750 folder)."""
    return os.path.isdir(mount) and os.access(mount, os.R_OK | os.X_OK)


def _under(path: str, tree: str) -> bool:
    return path == tree or path.startswith(tree.rstrip("/") + "/")


def mounted_disks(mountinfo: str | None = None) -> list[Path]:
    """Mount points of real disks and cards (SD, USB, extra disks), read from mountinfo."""
    text = _read_mountinfo() if mountinfo is None else mountinfo
    home = str(Path.home())
    disks: list[Path] = []
    seen_src: set[tuple[str, str]] = set()
    seen_real: set[str] = set()
    for line in text.splitlines():
        fields = line.split()
        try:
            sep = fields.index("-", 6)
        except ValueError:
            continue
        if len(fields) < sep + 2:
            continue
        fstype = fields[sep + 1].lower()
        if fstype not in _DISK_FSTYPES:
            continue
        mount = os.path.normpath(unescape_mount(fields[4]))
        if mount in _SYSTEM_MOUNTS or _under(mount, home) or _under(home, mount):
            continue
        if any(_under(mount, t) for t in _SYSTEM_TREES) and not any(
            _under(mount, e) for e in _DISK_TREE_EXCEPTIONS
        ):
            continue
        # The same btrfs subvolume (or bind mount) mounted twice is one disk.
        src = (fields[2], unescape_mount(fields[3]))
        try:
            real = os.path.realpath(mount)
        except OSError:
            real = mount
        if src in seen_src or real in seen_real:
            continue
        if not _mount_usable(mount):
            continue
        seen_src.add(src)
        seen_real.add(real)
        disks.append(Path(mount))
    disks.sort(key=str)
    return disks


def default_scan_folders(home: Path | None = None, user_dirs_text: str | None = None) -> list[Path]:
    """Return the existing XDG Downloads and Games directories."""
    home = home or Path.home()
    if user_dirs_text is None:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or home / ".config")
        try:
            user_dirs_text = (config / "user-dirs.dirs").read_text(encoding="utf-8", errors="replace")
        except OSError:
            user_dirs_text = ""
    downloads = home / "Downloads"
    match = re.search(r'^\s*XDG_DOWNLOAD_DIR\s*=\s*"((?:[^"\\]|\\.)*)"\s*(?:#.*)?$', user_dirs_text, re.M)
    if match:
        value = re.sub(r'\\(["$\\\x60])', r'\1', match[1])
        if value == "$HOME":
            downloads = home
        elif value.startswith("$HOME/"):
            downloads = home / value.removeprefix("$HOME/").lstrip("/")
        elif Path(value).is_absolute():
            downloads = Path(value)

    folders: list[Path] = []
    seen = {home.resolve()}
    for path in (downloads, home / "Games"):
        try:
            resolved = path.resolve()
            if resolved not in seen and path.is_dir():
                seen.add(resolved)
                folders.append(path)
        except (OSError, RuntimeError):
            continue
    return folders


def scan_all_games(
    roots: list[Path] | None = None,
    should_stop: Callable[[], bool] | None = None,
    *,
    root_timeout_s: float = DEFAULT_ROOT_SCAN_TIMEOUT_S,
    total_timeout_s: float = DEFAULT_TOTAL_SCAN_TIMEOUT_S,
    deadline: float | None = None,
    on_partial: Callable[[], None] | None = None,
) -> list[DetectedGame]:
    """Scan roots for installed/extracted games.

    should_stop: polled while walking; when it says True the scan ends early with no games
    (closing the window must not wait for a full disk walk).

    An explicit home root is walked recursively. Other roots with an exe are scanned as games,
    and container roots are scanned one child at a time. None uses default_scan_folders().
    """
    overall_deadline = deadline if deadline is not None else (time.monotonic() + total_timeout_s)
    partial_event = threading.Event()
    seen: set[Path] = set()
    results: list[DetectedGame] = []
    home = Path.home()
    try:
        home_res = home.resolve()
    except OSError:
        home_res = home
    save_roots = {Path(os.path.realpath(path)) for path in save_dir_pair(home_res)}
    scan_roots = roots if roots is not None else default_scan_folders()
    containers = {Path(os.path.realpath(root)) for root in scan_roots}
    max_workers = min(8, os.cpu_count() or 4)

    def _in_save_storage(path: Path) -> bool:
        return any(path.is_relative_to(save_root) for save_root in save_roots)

    def _scan_one(child: Path, root_deadline: float) -> DetectedGame | None:
        if time.monotonic() >= root_deadline:
            partial_event.set()
            return None
        found = scan_game_folder(child, should_stop, deadline=root_deadline)
        if time.monotonic() >= root_deadline:
            partial_event.set()
        return _judged(
            found,
            should_stop=should_stop,
            deadline=root_deadline,
        )

    for root in scan_roots:
        if should_stop is not None and should_stop():
            return []
        now = time.monotonic()
        if now >= overall_deadline:
            partial_event.set()
            break
        root_deadline = min(overall_deadline, now + root_timeout_s)
        root_candidates: list[Path] = []
        try:
            resolved_root = root.resolve()
        except (OSError, RuntimeError):
            continue
        if _in_save_storage(resolved_root):
            continue
        if resolved_root == home_res:
            for child in find_home_game_dirs(
                root,
                should_stop=should_stop,
                deadline=root_deadline,
                on_partial=partial_event.set,
            ):
                try:
                    resolved = child.resolve()
                except OSError:
                    continue
                if resolved not in seen and not _in_save_storage(resolved):
                    seen.add(resolved)
                    root_candidates.append(child)
            if time.monotonic() >= root_deadline:
                partial_event.set()
        else:
            # A chosen folder is one game when its own .exe is at the top and no subfolder has an .exe at
            # its top (a game keeps its parts deeper, e.g. Engine/Binaries/Win64). Otherwise it holds
            # games: a loose installer next to them (Downloads) must not hide them. Decided by the layout
            # only: judging the folder as a game would read the games inside it.
            if (
                resolved_root not in seen
                and _dir_has_game_exe(root, should_stop=should_stop, deadline=root_deadline)
                and not _any_child_has_game_exe(root, should_stop=should_stop, deadline=root_deadline)
            ):
                seen.add(resolved_root)
                root_candidates.append(root)
                containers_only = False
            else:
                containers_only = True
            raw_children: list[Path] = []
            seen_entries = 0
            try:
                # A game's own subfolders are its parts: only a folder that holds games is listed.
                with os.scandir(root) if containers_only else nullcontext(iter(())) as it:
                    for entry in it:
                        if (seen_entries & 255) == 0:
                            if should_stop is not None and should_stop():
                                return []
                            if time.monotonic() >= root_deadline:
                                partial_event.set()
                                break
                        seen_entries += 1
                        if entry.name.startswith("."):
                            continue
                        low = entry.name.lower()
                        if (
                            low in _SKIP_DISK_CHILDREN
                            or low in HOME_SCAN_SKIP
                            or low in LIBRARY_DIRNAMES_LOWER
                        ):
                            continue
                        try:
                            if not entry.is_dir(follow_symlinks=False):
                                continue
                        except OSError:
                            continue
                        raw_children.append(Path(entry.path))
            except OSError:
                continue
            raw_children.sort(key=lambda p: p.name)
            for child in raw_children:
                if should_stop is not None and should_stop():
                    return []
                if time.monotonic() >= root_deadline:
                    partial_event.set()
                    break
                try:
                    resolved = child.resolve()
                except OSError:
                    continue
                if resolved in seen or resolved in containers or _in_save_storage(resolved):
                    continue
                seen.add(resolved)
                root_candidates.append(child)

        if not root_candidates:
            continue
        if should_stop is not None and should_stop():
            return []
        if len(root_candidates) == 1:
            try:
                detected = _scan_one(root_candidates[0], root_deadline)
            except Exception:
                continue
            if detected is not None:
                results.append(detected)
            continue

        try:
            executor = ThreadPoolExecutor(max_workers=max_workers)
        except RuntimeError:
            for child in root_candidates:
                if should_stop is not None and should_stop():
                    return []
                if time.monotonic() >= root_deadline:
                    partial_event.set()
                    break
                try:
                    detected = _scan_one(child, root_deadline)
                except Exception:
                    continue
                if detected is not None:
                    results.append(detected)
            continue

        pending: set[Future[DetectedGame | None]] = {
            executor.submit(_scan_one, child, root_deadline) for child in root_candidates
        }
        timed_out_or_stopped = False
        try:
            while pending:
                if should_stop is not None and should_stop():
                    timed_out_or_stopped = True
                    for fut in pending:
                        fut.cancel()
                    return []
                rem = root_deadline - time.monotonic()
                if rem <= 0:
                    partial_event.set()
                    timed_out_or_stopped = True
                    for fut in pending:
                        fut.cancel()
                    break
                done, pending = wait(pending, timeout=min(0.1, rem), return_when=FIRST_COMPLETED)
                for fut in done:
                    try:
                        detected = fut.result()
                    except Exception:
                        continue
                    if detected is not None:
                        results.append(detected)
        finally:
            executor.shutdown(wait=not timed_out_or_stopped, cancel_futures=timed_out_or_stopped)

    if (partial_event.is_set() or time.monotonic() >= overall_deadline) and on_partial is not None:
        if not (should_stop is not None and should_stop()):
            on_partial()
    by_root = {Path(os.path.realpath(game.root_dir)): set(game.executables) for game in results}
    return [
        game for game in results
        if not any(
            game.primary_exe in by_root.get(parent, ())
            for parent in Path(os.path.realpath(game.root_dir)).parents
        )
    ]
