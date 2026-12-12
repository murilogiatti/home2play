"""Game libraries per disk: <disk>/home2play/{Games,Prefixes,Caches} + library.json.

The internal library defaults to ~/home2play. Legacy DeckInstall folders are reused.
Each removable disk (microSD, USB) mounted under
/run/media/$USER, /media or /mnt can hold its own library. A registry in the app data dir
remembers every library seen, so games on a disk that is not mounted are listed as unavailable.

Wine prefixes need a filesystem with Unix permissions and symlinks; on exFAT/FAT/NTFS disks
the game stays on the disk but its prefix and cache go to the internal library.
"""

from __future__ import annotations

import getpass
import json
import logging
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .app_paths import data_dir, env
from .fsutil import atomic_write_text, file_lock, is_within, unescape_mount
from .manifest import new_uid, now_iso

LIBRARY_DIRNAME = "home2play"
LIBRARY_DIRNAMES = (LIBRARY_DIRNAME, "DeckInstall")
LIBRARY_DIRNAMES_LOWER = frozenset(name.lower() for name in LIBRARY_DIRNAMES)
LIBRARY_FILE = "library.json"
GAMES = "Games"
PREFIXES = "Prefixes"
CACHES = "Caches"
NON_UNIX_FS = frozenset({"exfat", "vfat", "fat", "msdos", "ntfs", "ntfs3", "fuseblk"})
_MAX_JSON_BYTES = 4 * 1024 * 1024

INTERNAL_ROOT: Path | None = None  # tests may override


@dataclass(frozen=True)
class Library:
    """A home2play library root (the home2play folder itself)."""

    id: str
    root: Path
    label: str
    internal: bool
    available: bool
    fs_type: str = ""

    @property
    def games_dir(self) -> Path:
        return self.root / GAMES

    @property
    def prefixes_dir(self) -> Path:
        return self.root / PREFIXES

    @property
    def caches_dir(self) -> Path:
        return self.root / CACHES

    @property
    def unix_fs(self) -> bool:
        """False for exFAT/FAT/NTFS, where Wine prefixes cannot live."""
        return self.fs_type.lower() not in NON_UNIX_FS


def internal_library_root() -> Path:
    """Return the internal library root, honoring the explicit library override."""
    if INTERNAL_ROOT is not None:
        return INTERNAL_ROOT
    env_dir = env("LIBRARY_DIR").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return library_root_on_disk(Path.home())


def internal_library_roots() -> list[Path]:
    """Return the install target plus any alternate layout with a Games directory."""
    active = internal_library_root()
    roots = [active]
    home = Path.home()
    if active.parent == home and active.name in LIBRARY_DIRNAMES:
        roots.extend(
            root for name in LIBRARY_DIRNAMES
            # ~/DeckInstall left as a link to the moved library is the same library, not another one
            if (root := home / name) != active and not root.is_symlink() and (root / GAMES).is_dir()
        )
    return roots


def library_root_on_disk(mount: Path) -> Path:
    """Choose the install target, allowing a saves-only directory beside a legacy library."""
    current = mount / LIBRARY_DIRNAME
    legacy = mount / LIBRARY_DIRNAMES[1]
    if (
        not legacy.is_symlink()
        and ((legacy / GAMES).is_dir() or (legacy / LIBRARY_FILE).is_file())
        and read_library_file(current) is None
    ):
        return legacy
    return current


def disk_libraries(mount: Path) -> list[tuple[Path, dict[str, Any]]]:
    """Read both library layouts on a mounted disk."""
    roots = (mount / name for name in LIBRARY_DIRNAMES)
    return [(root, data) for root in roots if (data := read_library_file(root)) is not None]


def registry_path() -> Path:
    """Return the path of the registry of known libraries."""
    return data_dir() / "libraries.json"


def read_mount_table(mounts_file: Path = Path("/proc/self/mounts")) -> list[tuple[Path, str]]:
    """Return (mount point, fs type) pairs from the kernel mount table."""
    try:
        text = mounts_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    table: list[tuple[Path, str]] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            table.append((Path(unescape_mount(parts[1])), parts[2]))
    return table


def fs_type_of(path: Path, table: list[tuple[Path, str]] | None = None) -> str:
    """Return the filesystem type holding path (longest matching mount point), or ''."""
    entries = table if table is not None else read_mount_table()
    try:
        target = path.resolve()
    except OSError:
        target = path
    best: tuple[int, str] = (-1, "")
    for mount, fstype in entries:
        if target == mount or mount in target.parents:
            depth = len(mount.parts)
            if depth >= best[0]:
                best = (depth, fstype)
    return best[1]


def default_mount_search_roots() -> list[Path]:
    """Return the folders whose children are removable-disk mount points."""
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USER", "")
    roots = [
        Path("/run/media") / user,
        Path("/run/media"),
        Path("/media") / user,
        Path("/media"),
        Path("/mnt"),
        Path("/var/mnt"),
    ]
    seen: set[Path] = set()
    out: list[Path] = []
    for r in roots:
        if r.name and r not in seen:
            seen.add(r)
            out.append(r)
    return out


def _is_mount(path: Path) -> bool:
    return os.path.ismount(path)


def list_mount_points(search_roots: list[Path] | None = None) -> list[Path]:
    """Return mounted removable disks (direct children of the search roots that are mount points)."""
    found: list[Path] = []
    seen_roots: set[Path] = set()
    seen_children: set[Path] = set()
    for root in search_roots if search_roots is not None else default_mount_search_roots():
        if not root.is_dir():
            continue
        try:
            rroot = root.resolve()
        except OSError:
            rroot = root
        if rroot in seen_roots:
            continue
        seen_roots.add(rroot)
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for child in children:
            if child.is_symlink() or not child.is_dir():
                continue
            try:
                rchild = child.resolve()
            except OSError:
                rchild = child
            if rchild in seen_children:
                continue
            if not _is_mount(child):
                continue
            seen_children.add(rchild)
            found.append(child)
    return found


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_JSON_BYTES:
            return None
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _write_json(path: Path, data: dict[str, Any]) -> None:
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def read_library_file(root: Path) -> dict[str, Any] | None:
    """Read <root>/library.json, or None when root is not a library."""
    data = _read_json(root / LIBRARY_FILE)
    if data is None or not isinstance(data.get("id"), str) or not data["id"]:
        return None
    return data


def _library_lock(root: Path):
    return file_lock(root / ".library.lock")


def _registry_lock():
    return file_lock(registry_path().with_suffix(".lock"))


def ensure_library(root: Path, label: str = "", internal: bool = False) -> Library:
    """Create (or open) the library at root with its Games/Prefixes/Caches folders."""
    if root.is_symlink():
        raise OSError(f"Library folder cannot be a symlink: {root}")
    if not internal and root.name == LIBRARY_DIRNAME:
        root = library_root_on_disk(root.parent)
    root.mkdir(parents=True, exist_ok=True)
    with _library_lock(root):
        lib_file = root / LIBRARY_FILE
        data = read_library_file(root)
        if data is None:
            if lib_file.exists() or lib_file.is_symlink():
                raise OSError(f"Library file is unreadable or corrupt: {lib_file}")
            data = {
                "schema": 1,
                "id": new_uid(),
                "label": label or ("Internal" if internal else root.parent.name),
                "created_at": now_iso(),
                "games": [],
            }
            _write_json(lib_file, data)
    fstype = fs_type_of(root)
    lib = Library(
        id=str(data["id"]),
        root=root,
        label=str(data.get("label") or root.parent.name),
        internal=internal,
        available=True,
        fs_type=fstype,
    )
    for sub in (GAMES, PREFIXES, CACHES) if lib.unix_fs else (GAMES,):
        (root / sub).mkdir(exist_ok=True)
    _remember(lib, data)
    return lib


def _load_registry() -> dict[str, Any]:
    data = _read_json(registry_path()) or {}
    libs = data.get("libraries")
    return {"schema": 1, "libraries": libs if isinstance(libs, dict) else {}}


def _remember(lib: Library, data: dict[str, Any]) -> None:
    """Store/refresh a library (and its game list) in the registry."""
    try:
        with _registry_lock():
            reg = _load_registry()
            games = data.get("games") if isinstance(data.get("games"), list) else []
            entry = {
                "root": str(lib.root),
                "label": lib.label,
                "internal": lib.internal,
                "games": games,
            }
            if reg["libraries"].get(lib.id) == entry:
                return
            reg["libraries"][lib.id] = entry
            _write_json(registry_path(), reg)
    except OSError as exc:
        logging.warning("Could not update library registry: %s", exc)


def discover_libraries(
    search_roots: list[Path] | None = None, *, mount_points: list[Path] | None = None,
) -> list[Library]:
    """Return the internal library, libraries on mounted disks, and known unmounted ones."""
    table = read_mount_table()
    libs: list[Library] = []
    seen_ids: set[str] = set()

    for internal_root in internal_library_roots():
        internal_data = read_library_file(internal_root)
        if internal_data is None or str(internal_data["id"]) in seen_ids:
            continue
        lib = Library(
            id=str(internal_data["id"]),
            root=internal_root,
            label=str(internal_data.get("label") or "Internal"),
            internal=True,
            available=True,
            fs_type=fs_type_of(internal_root, table),
        )
        _remember(lib, internal_data)
        libs.append(lib)
        seen_ids.add(lib.id)

    mounts = mount_points if mount_points is not None else list_mount_points(search_roots)
    for mount in mounts:
        for root, disk_data in disk_libraries(mount):
            if str(disk_data["id"]) in seen_ids:
                continue
            lib = Library(
                id=str(disk_data["id"]),
                root=root,
                label=str(disk_data.get("label") or mount.name),
                internal=False,
                available=True,
                fs_type=fs_type_of(root, table),
            )
            _remember(lib, disk_data)
            libs.append(lib)
            seen_ids.add(lib.id)

    mount_roots = search_roots if search_roots is not None else default_mount_search_roots()
    for lib_id, entry in _load_registry()["libraries"].items():
        if lib_id in seen_ids or not isinstance(entry, dict):
            continue
        raw_root = str(entry.get("root") or "").strip()
        if not raw_root:
            continue
        root = Path(raw_root)
        external_mount_gone = (
            not entry.get("internal")
            and root.name in LIBRARY_DIRNAMES
            and root.parent.parent in mount_roots
            and root.parent not in mounts
        )
        data = None if external_mount_gone else read_library_file(root)
        available = data is not None and str(data["id"]) == lib_id
        libs.append(
            Library(
                id=lib_id,
                root=root,
                label=str(entry.get("label") or root.parent.name),
                internal=bool(entry.get("internal", False)),
                available=available,
                fs_type=fs_type_of(root, table) if available else "",
            )
        )
    return libs


def disks_without_library(search_roots: list[Path] | None = None) -> list[Path]:
    """Return mounted disks that do not hold a home2play library yet."""
    return [m for m in list_mount_points(search_roots) if not disk_libraries(m)]


def find_library_root(path: Path) -> Path | None:
    """Return the library root whose Games folder contains path, if any."""
    try:
        resolved = path.resolve()
    except OSError:
        return None
    for ancestor in resolved.parents:
        if (ancestor / LIBRARY_FILE).is_file() and is_within(resolved, ancestor / GAMES, strict=True):
            return ancestor if read_library_file(ancestor) is not None else None
    return None


def _same_dir(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return a == b


def library_for_path(path: Path) -> Library | None:
    """Return the available Library holding path (its game folder), if any."""
    root = find_library_root(path)
    if root is None:
        return None
    data = read_library_file(root)
    if data is None:
        return None
    return Library(
        id=str(data["id"]),
        root=root,
        label=str(data.get("label") or root.parent.name),
        internal=_same_dir(root, internal_library_root()),
        available=True,
        fs_type=fs_type_of(root),
    )


def record_game(lib_root: Path, uid: str, name: str, game_dir: Path) -> None:
    """Add/refresh a game in the library's game list (used to show it while the disk is absent)."""
    if not uid or not lib_root.is_dir():
        return
    with _library_lock(lib_root):
        data = read_library_file(lib_root)
        if data is None:
            return
        rel = game_dir.resolve().relative_to(lib_root.resolve()).as_posix()
        existing: dict[str, Any] = {}
        games: list[dict[str, Any]] = []
        for g in data.get("games") or []:
            if not isinstance(g, dict):
                continue
            if g.get("id") == uid:
                existing = dict(g)
            else:
                games.append(g)
        existing.update({"id": uid, "name": name, "dir": rel})
        games.append(existing)
        games.sort(key=lambda g: str(g.get("name", "")).lower())
        data["games"] = games
        _write_json(lib_root / LIBRARY_FILE, data)
        lib = library_for_path(game_dir)
        if lib is not None:
            _remember(lib, data)


def forget_game(lib_root: Path, uid: str) -> None:
    """Remove a game from the library's game list."""
    if not uid or not lib_root.is_dir():
        return
    with _library_lock(lib_root):
        data = read_library_file(lib_root)
        if data is None:
            return
        games = [g for g in data.get("games") or [] if isinstance(g, dict) and g.get("id") != uid]
        if len(games) == len(data.get("games") or []):
            return
        data["games"] = games
        _write_json(lib_root / LIBRARY_FILE, data)
        try:
            with _registry_lock():
                reg = _load_registry()
                entry = reg["libraries"].get(str(data["id"]))
                if isinstance(entry, dict):
                    entry["games"] = games
                    _write_json(registry_path(), reg)
        except OSError as exc:
            logging.warning("Could not update library registry: %s", exc)


def list_unavailable_games(libraries: list[Library] | None = None) -> list[dict[str, str]]:
    """Return {id, name, library} for games whose library disk is not mounted."""
    libs = libraries if libraries is not None else discover_libraries()
    absent = {lib.id: lib for lib in libs if not lib.available}
    out: list[dict[str, str]] = []
    for lib_id, entry in _load_registry()["libraries"].items():
        lib = absent.get(lib_id)
        if lib is None or not isinstance(entry, dict):
            continue
        for g in entry.get("games") or []:
            if isinstance(g, dict) and g.get("name"):
                out.append({"id": str(g.get("id") or ""), "name": str(g["name"]), "library": lib.label})
    out.sort(key=lambda g: g["name"].lower())
    return out


def exe_problem(exe: Path) -> str:
    """"" when the game file is there; "disk_missing" when it sits on a removable disk that is not
    connected now; "exe_missing" when the file itself is gone (moved or deleted)."""
    try:
        if exe.is_file():
            return ""
    except OSError:
        return "exe_missing"
    mount_bases = set(default_mount_search_roots())
    for parent in exe.parents:
        try:
            if parent.exists():
                # The nearest folder that exists is a mount base (/run/media/<user>, /mnt...):
                # the disk below it is not mounted.
                return "disk_missing" if parent in mount_bases else "exe_missing"
        except OSError:
            continue
    return "exe_missing"


# The internal library moves from ~/DeckInstall to ~/home2play (the app's old name) on the first
# start of this version, in one rename on the same disk (nothing is copied), and ~/DeckInstall is
# left as a link, so Steam shortcuts, prefixes and anything else that kept the old path still work.
_MOVE_MARKER = ".moved-from-DeckInstall"
_GAME_PATH_VARS = (b"WINEPREFIX=", b"STEAM_COMPAT_DATA_PATH=", b"STEAM_COMPAT_INSTALL_PATH=")


def _path_inside(raw: str, roots: tuple[str, ...]) -> bool:
    raw = raw.rstrip("/") or "/"
    return any(raw == root or raw.startswith(root + "/") for root in roots)


def _library_in_use(roots: tuple[str, ...], proc: Path = Path("/proc")) -> bool:
    """True when a process of this user runs from the library (cwd, exe, Wine or Proton prefix)."""
    uid, own = os.getuid(), os.getpid()
    try:
        entries = list(proc.iterdir())
    except OSError:
        return True  # cannot tell: try again next start
    for entry in entries:
        if not entry.name.isdigit() or int(entry.name) == own:
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
        except OSError:
            continue
        for link in ("cwd", "exe"):
            try:
                if _path_inside(os.readlink(entry / link), roots):
                    return True
            except OSError:
                pass
        try:
            environ = (entry / "environ").read_bytes()
        except OSError:
            continue
        for var in environ.split(b"\0"):
            for name in _GAME_PATH_VARS:
                if var.startswith(name):
                    value = os.fsdecode(var[len(name):])  # Steam's compatdata/<id> may be a link here
                    if _path_inside(value, roots) or _path_inside(os.path.realpath(value), roots):
                        return True
    return False


def _another_window_open(runtime: Path | None = None) -> bool:
    """True when another home2play window holds the single-instance lock (it may be using the library)."""
    from .app_paths import _default_runtime_dir

    if runtime is None:
        runtime = _default_runtime_dir()
    try:
        st = runtime.lstat()
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
            return False
        pid = int((runtime / "home2play.lock").read_text(encoding="utf-8", errors="replace").split()[0])
    except (OSError, ValueError, IndexError):
        return False
    return pid != os.getpid() and Path(f"/proc/{pid}").exists()


def _operations_pending() -> bool:
    """An install, extraction or cleanup that stopped midway keeps absolute paths: finish it first."""
    from .app_paths import state_dir

    for kind in ("install", "extract", "cleanup"):
        folder = state_dir() / "ops" / kind
        try:
            with os.scandir(folder) as entries:
                if any(entry.name.endswith(".json") for entry in entries):
                    return True
        except FileNotFoundError:
            continue
        except OSError:
            return True  # cannot tell: try again next start
    return False


def _regular_file(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _empty_dir(path: Path) -> bool:
    try:
        return path.is_dir() and not path.is_symlink() and not any(path.iterdir())
    except OSError:
        return False


def migrate_library_dir(home: Path | None = None, *, proc: Path = Path("/proc")) -> bool:
    """Move the internal library from ~/DeckInstall to ~/home2play; True when it moved now.

    ~/home2play may hold only the saves folder (moved there earlier): it goes into the library
    first, then the whole library is renamed in one step. Same disk only, never while a game from
    the library runs or an operation is pending, one app instance at a time. A move that stopped
    midway is finished on the next start; on any doubt it stops and leaves everything usable.
    """
    home = home or Path.home()
    legacy, current = home / LIBRARY_DIRNAMES[1], home / LIBRARY_DIRNAME
    try:
        with file_lock(data_dir() / ".library-move.lock"):
            return _move_library(legacy, current, proc)
    except Exception as exc:  # never keep the app from opening
        logging.warning("Could not move the library from %s to %s: %s", legacy, current, exc)
        return False


def _move_library(legacy: Path, current: Path, proc: Path) -> bool:
    if legacy.is_symlink():
        if _regular_file(current / _MOVE_MARKER) and os.readlink(legacy) == LIBRARY_DIRNAME:
            (current / _MOVE_MARKER).unlink()
        return False
    if not legacy.exists():
        if _regular_file(current / _MOVE_MARKER) and read_library_file(current) is not None:
            legacy.symlink_to(LIBRARY_DIRNAME)  # stopped between the rename and the link
            (current / _MOVE_MARKER).unlink()
            logging.info("Finished moving the library to %s", current)
            return True
        return False
    if not legacy.is_dir() or os.path.ismount(legacy) or read_library_file(legacy) is None:
        return False
    saves = current / "saves"
    if current.is_symlink() or (current.exists() and not current.is_dir()):
        return False
    if current.exists():
        names = {p.name for p in current.iterdir()}
        if not names <= {"saves"} or (saves.exists() and (saves.is_symlink() or not saves.is_dir())):
            logging.info("Library stays in %s: %s already holds other files", legacy, current)
            return False
        if saves.exists() and (legacy / "saves").exists():
            if not _empty_dir(saves):  # an empty saves folder made again meanwhile can go
                logging.warning("Library move stopped: %s and %s both hold saves", legacy, current)
                return False
            saves.rmdir()
        if os.stat(legacy).st_dev != os.stat(current).st_dev:
            logging.info("Library stays in %s: %s is on another disk", legacy, current)
            return False
    elif os.stat(legacy).st_dev != os.stat(current.parent).st_dev:
        return False
    roots = tuple(sorted({str(legacy), str(current), os.path.realpath(legacy)}))
    if _library_in_use(roots, proc):
        logging.info("Library move postponed: a game from %s is running", legacy)
        return False
    if _operations_pending():
        logging.info("Library move postponed: an install or cleanup has to finish first")
        return False
    if _another_window_open():
        logging.info("Library move postponed: another home2play window is open")
        return False
    marker = legacy / _MOVE_MARKER
    if os.path.lexists(marker) and not _regular_file(marker):
        return False
    os.close(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600))
    saves_moved = False
    if saves.exists():
        os.rename(saves, legacy / "saves")  # ~/Games/saves keeps pointing at ~/home2play/saves
        saves_moved = True
    try:
        if current.exists():
            current.rmdir()
        os.rename(legacy, current)
    except OSError:
        if saves_moved:  # put the saves back where the app looks for them
            current.mkdir(exist_ok=True)
            os.rename(legacy / "saves", saves)
        marker.unlink(missing_ok=True)
        raise
    legacy.symlink_to(LIBRARY_DIRNAME)
    (current / _MOVE_MARKER).unlink(missing_ok=True)
    logging.info("Moved the library from %s to %s", legacy, current)
    return True


def _play_entry(value: object) -> list[float] | None:
    """[seconds, last played] when readable, else None (a damaged entry)."""
    if not isinstance(value, list) or len(value) != 2:
        return None
    try:
        return [float(value[0]), float(value[1])]
    except (TypeError, ValueError):
        return None


def migrate_library_settings(settings: Any, home: Path | None = None) -> None:
    """Point saved paths in the old library (Install target, play time, favorites) at the new one."""
    home = home or Path.home()
    legacy, current = home / LIBRARY_DIRNAMES[1], home / LIBRARY_DIRNAME
    try:
        if not legacy.is_symlink() or legacy.resolve() != current.resolve():
            return
    except OSError:
        return
    old, new = str(legacy), str(current)

    def fix(text: str) -> str:
        for prefix in ("lib:", "standalone:", ""):
            if text == prefix + old or text.startswith(prefix + old + "/"):
                return prefix + new + text[len(prefix + old):]
        return text

    target = settings.value("install/library", "")
    if isinstance(target, str) and fix(target) != target:
        settings.setValue("install/library", fix(target))
    favs = settings.value("library/favorites", [])
    fav_list = [str(x) for x in favs] if isinstance(favs, (list, tuple)) else ([str(favs)] if favs else [])
    if any(fix(f) != f for f in fav_list):
        settings.setValue("library/favorites", [fix(f) for f in fav_list])
    raw = settings.value("library/playtime", "")
    try:
        playtime = json.loads(raw) if isinstance(raw, str) and raw else None
    except ValueError:
        playtime = None
    if isinstance(playtime, dict) and any(fix(k) != k for k in playtime):
        merged: dict[str, Any] = {}
        for key, value in playtime.items():
            other = merged.get(fix(key))
            if fix(key) in merged:  # the same game under both paths: its times add up
                a, b = _play_entry(other), _play_entry(value)
                value = [a[0] + b[0], max(a[1], b[1])] if a and b else (a or b or value)
            merged[fix(key)] = value
        settings.setValue("library/playtime", json.dumps(merged))
