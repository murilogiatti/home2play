"""Static detection of a game's graphics API and engine (with versions) for the library table.

Nothing is executed: the game folder is walked a few levels deep for tell-tale files, and the
main binary is searched for DLL names it references (strings and the PE import tables). The
graphics result is therefore what the game supports, not what it will pick at runtime.
"""

from __future__ import annotations

import json
import logging
import mmap
import os
import re
import struct
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

from .library import LIBRARY_DIRNAMES_LOWER

_MAX_DEPTH = 4
_MAX_ENTRIES = 6000
_MAX_SCAN_BYTES = 768 * 1024 * 1024
_UNKNOWN = "-"

# Graphics DLLs as referenced by a Windows binary -> API key.
_GFX_DLLS = {
    "d3d8.dll": "dx8",
    "d3d9.dll": "dx9",
    "d3d10.dll": "dx10",
    "d3d10_1.dll": "dx10",
    "d3d11.dll": "dx11",
    "d3d12.dll": "dx12",
    "d3d12core.dll": "dx12",
    "vulkan-1.dll": "vulkan",
    "opengl32.dll": "opengl",
    "ddraw.dll": "ddraw",
    "glide.dll": "glide",
    "glide2x.dll": "glide",
    "glide3x.dll": "glide",
}

_DLL_STEM_RE = re.compile(rb"[A-Za-z0-9_\-]+$")
_MAX_DLL_STRINGS = 200_000
# Per-engine graphics backend modules: the main binary of these games imports no graphics DLL.
_BACKEND_MODULES: tuple[tuple[re.Pattern[str], dict[str, str]], ...] = (
    # CryEngine / Lumberyard: CryRenderD3D11.dll, CryRenderVulkan.dll
    (re.compile(r"^cryrender(d3d9|d3d10|d3d11|d3d12|vulkan|gl)\.dll$"),
     {"d3d9": "dx9", "d3d10": "dx10", "d3d11": "dx11", "d3d12": "dx12", "vulkan": "vulkan", "gl": "opengl"}),
    # Source 1: shaderapidx9.dll; Source 2: rendersystemdx11.dll / rendersystemvulkan.dll
    (re.compile(r"^shaderapi(dx9|dx10|dx11|vulkan)\.dll$"),
     {"dx9": "dx9", "dx10": "dx10", "dx11": "dx11", "vulkan": "vulkan"}),
    (re.compile(r"^(?:lib)?rendersystem(dx11|dx12|vulkan|gl)\.dll$"),
     {"dx11": "dx11", "dx12": "dx12", "vulkan": "vulkan", "gl": "opengl"}),
    # OGRE: RenderSystem_Direct3D11.dll, RenderSystem_GL3Plus.dll, RenderSystem_Vulkan.dll
    (re.compile(r"^rendersystem_(direct3d9|direct3d11|gl|gl3plus|glsupport|vulkan)(?:_d)?\.dll$"),
     {"direct3d9": "dx9", "direct3d11": "dx11", "gl": "opengl", "gl3plus": "opengl", "glsupport": "opengl",
      "vulkan": "vulkan"}),
)

_UNITY_VERSION_RE = re.compile(rb"\d{4}\.\d+\.\d+[fpab]\d+|\d\.\d+\.\d+[fpab]\d+")
_UE_VERSION_RE = re.compile(rb"\+\+UE([45])\+Release-(\d+\.\d+)")
_UE_VERSION_W_RE = re.compile(
    rb"\+\x00\+\x00U\x00E\x00([45])\x00\+\x00R\x00e\x00l\x00e\x00a\x00s\x00e\x00-\x00"
    rb"(\d)\x00\.\x00(\d)\x00(?:(\d)\x00)?"
)
# ENGINE_VERSION_STRING is "<major>.<minor>.<patch>-<CL>+<branch>"; the branch is "++UE4+Release-4.27"
# for Epic's builds but any name for licensees ("++depot+UE4-Releases+4.27"), so the version in front
# of the "+++" is what tells it in every case.
_UE_FULL_VERSION_RE = re.compile(r"([45])\.(\d{1,2})\.\d{1,3}-\d+$")
# Stripped builds only keep the file version resource, "UE5-CL-0": the major version.
_UE_MAJOR_RE = re.compile(rb"U\x00E\x00([45])\x00-\x00C\x00L\x00")
# Crash client tag in Core of modular UE4 builds without a version string ("UE4CC-Windows-...").
_UE_CC_RE = re.compile(rb"U\x00E\x00([45])\x00C\x00C\x00-\x00")
# Unreal binaries: <Game>-Win64-Shipping.exe, Game Pass <Game>-WinGDK-Shipping.exe, Test builds,
# 32-bit builds. Development builds are just <Game>.exe.
_UE_EXE_RE = re.compile(r"-(?:win64|win32|wingdk|winarm64)-(?:shipping|test|debuggame)\.exe$")
_UE_MODULE_SUFFIX = r"(?:-(?:win64|win32|wingdk|winarm64)-(?:shipping|test|debuggame))?"
# Modular Unreal builds keep each graphics backend in its own module: <Game>-D3D12RHI-Win64-Shipping.dll.
_UE_RHI_RE = re.compile(rf"(?:^|-)(d3d11|d3d12|vulkan)rhi{_UE_MODULE_SUFFIX}\.dll$")
_UE_OPENGL_RE = re.compile(rf"(?:^|-)opengldrv{_UE_MODULE_SUFFIX}\.dll$")
_UE_CORE_RE = re.compile(r"-core-(?:win64|win32|wingdk|winarm64)-(?:shipping|test|debuggame)\.dll$")
_GODOT_VERSION_RE = re.compile(rb"Godot Engine v(\d+\.\d+(?:\.\d+)?)")
_RENPY_VERSION_RE = re.compile(rb"""version\s*=\s*u?['"](\d+\.\d+(?:\.\d+)?)""")
_RENPY_TUPLE_RE = re.compile(rb"version_tuple\s*=\s*\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)")

# Folders that hold many games: walking them as "the game" would mix the tells of all of them.
_CONTAINER_NAMES = frozenset(
    {
        "games", "jogos", "common", "steamapps", "heroic", "lutris", "faugus", "faugus-launcher",
        "downloads", "desktop", "documents", "documentos", "área de trabalho", "transferências",
        "syncthing", *LIBRARY_DIRNAMES_LOWER, "media", "mnt", "run",
    }
)

# Folders added by injected tools, not by the game: OptiScaler brings its own Agility SDK
# (D3D12_Optiscaler/D3D12Core.dll), which says nothing about the game's API.
_TOOL_DIRS = frozenset({"d3d12_optiscaler"})
# Heavy non-game trees that can sit next to an .exe (installers, dev projects, Python/Node envs).
_SKIP_DIRS = frozenset({
    "node_modules", ".git", ".hg", ".svn", "__pycache__", "site-packages",
    "dist-packages", "venv", ".venv", "virtualenv", "bower_components",
    ".cache", ".npm", ".yarn", ".pnpm-store", ".tox", ".mypy_cache",
    ".pytest_cache", ".ruff_cache",
})
# Folders where engines keep their binaries and backend modules.
_CODE_DIRS = frozenset(
    {"engine", "binaries", "bin", "bin64", "bin32", "win64", "win32", "wingdk", "winarm64", "x64",
     "x86", "plugins", "d3d12", "system", "game"}
)

_DLL_STEM_W_RE = re.compile(rb"(?:[A-Za-z0-9_\-]\x00)+$")
_DLL_EXT_RE = re.compile(rb"\.(?:[dD][lL][lL]|\x00[dD]\x00[lL]\x00[lL]\x00)")
_cache: dict[tuple[str, str, int, int, int], tuple[str, str]] = {}
# The same results on disk, so the Library does not re-read every game's files at each start.
# Keyed by the exe's path, size and mtime; a new app version starts a fresh file.
_DISK_CACHE_FORMAT = 1
_DISK_CACHE_MAX = 1000
_disk_lock = threading.Lock()
_disk_state: dict[str, object] = {"path": None, "dirty": False}
_JAVA_GAME_JARS = ("lwjgl", "gdx", "jogl", "jinput")
_JAVA_GAME_PACKAGES = ("org/lwjgl/", "com/badlogic/gdx/", "com/jogamp/")
_JAR_RE = re.compile(r"\.jar$")


def _jars_hold_game_library(tree: _Tree) -> bool:
    """Whether one of the biggest jars (at most 4, names only: the zip directory) holds LWJGL,
    libGDX or JOGL classes."""
    import zipfile

    jars = []
    for _m, path in tree.matching(_JAR_RE):
        try:
            jars.append((path.stat().st_size, path))
        except OSError:
            continue
    for _size, path in sorted(jars, reverse=True)[:4]:
        try:
            with zipfile.ZipFile(path) as zf:
                if any(name.startswith(_JAVA_GAME_PACKAGES) for name in zf.namelist()):
                    return True
        except (OSError, zipfile.BadZipFile, ValueError):
            continue
    return False


def is_unreal_binary_name(name: str) -> bool:
    """True for a Windows Unreal game binary name such as <Game>-Win64-Shipping.exe."""
    return bool(_UE_EXE_RE.search(name.lower()))


def _pe_imports(mm: mmap.mmap) -> set[str]:
    """Lowercase DLL names from the import and delay-import tables of a PE (empty when not one)."""
    names: set[str] = set()
    try:
        if mm[:2] != b"MZ":
            return names
        pe = struct.unpack_from("<I", mm, 0x3C)[0]
        if mm[pe:pe + 4] != b"PE\x00\x00":
            return names
        n_sections, = struct.unpack_from("<H", mm, pe + 6)
        opt_size, = struct.unpack_from("<H", mm, pe + 20)
        opt = pe + 24
        magic, = struct.unpack_from("<H", mm, opt)
        dirs = opt + (96 if magic == 0x10B else 112)
        n_dirs, = struct.unpack_from("<I", mm, dirs - 4)
        sections = []
        for i in range(n_sections):
            off = opt + opt_size + 40 * i
            vsize, vaddr, rsize, raw = struct.unpack_from("<IIII", mm, off + 8)
            sections.append((vaddr, max(vsize, rsize), raw))

        def to_off(rva: int) -> int | None:
            for vaddr, size, raw in sections:
                if vaddr <= rva < vaddr + size:
                    return rva - vaddr + raw
            return None

        def read_name(rva: int) -> None:
            off = to_off(rva)
            if off is None:
                return
            end = mm.find(b"\x00", off, off + 256)
            if end > off:
                names.add(mm[off:end].decode("ascii", "ignore").lower())

        # Import directory (index 1): 20-byte descriptors, name RVA at +12.
        # Delay-import directory (index 13): 32-byte descriptors, name RVA at +4.
        for index, size, name_at in ((1, 20, 12), (13, 32, 4)):
            if index >= n_dirs:
                continue
            rva, _ = struct.unpack_from("<II", mm, dirs + 8 * index)
            start = to_off(rva) if rva else None
            if start is None:
                continue
            off = start
            for _ in range(512):
                desc = mm[off:off + size]
                if len(desc) < size or desc == b"\x00" * size:
                    break
                name_rva, = struct.unpack_from("<I", desc, name_at)
                if name_rva:
                    read_name(name_rva)
                off += size
    except (struct.error, ValueError, IndexError):
        pass
    return names


def _scan_mmap_gfx(mm: mmap.mmap) -> set[str]:
    """Extract graphics APIs from an already-opened binary (PE imports, ASCII and UTF-16LE DLL names)."""
    found: set[str] = {api for dll in _pe_imports(mm) if (api := _GFX_DLLS.get(dll))}
    for idx, ext in enumerate(_DLL_EXT_RE.finditer(mm)):
        if idx >= _MAX_DLL_STRINGS:
            break
        pos = ext.start()
        wide = ext.end() - pos == 8
        window = mm[max(0, pos - (48 if wide else 24)):pos]
        if wide and len(window) % 2:
            window = window[1:]
        stem = (_DLL_STEM_W_RE if wide else _DLL_STEM_RE).search(window)
        if stem:
            encoding = "utf-16-le" if wide else "ascii"
            api = _GFX_DLLS.get(stem.group(0).decode(encoding, "ignore").lower() + ".dll")
            if api:
                found.add(api)
    return found


_MapBinary = Callable[[Path], mmap.mmap | None]


def _read_head(path: Path | None, size: int = 1 << 16) -> bytes:
    if path is None:
        return b""
    try:
        with open(path, "rb") as fh:
            return fh.read(size)
    except OSError:
        return b""


def _ue_full_version_mm(mm: mmap.mmap) -> tuple[str, str] | None:
    """(major, minor) from ENGINE_VERSION_STRING ("4.27.2-18319896+++<branch>"), ASCII or UTF-16."""
    for marker, enc in ((b"+++", "ascii"), ("+++".encode("utf-16-le"), "utf-16-le")):
        width = 1 if enc == "ascii" else 2
        pos = mm.find(marker)
        for _ in range(16):
            if pos == -1:
                break
            window = mm[max(0, pos - 32 * width):pos]
            if width == 2 and len(window) % 2:
                window = window[1:]
            m = _UE_FULL_VERSION_RE.search(window.decode(enc, "ignore"))
            if m:
                return m.group(1), m.group(2)
            pos = mm.find(marker, pos + len(marker))
    return None


def _ue_fixed_file_version_mm(mm: mmap.mmap) -> tuple[int, int] | None:
    """(major, minor) of the VS_FIXEDFILEINFO of an Unreal binary: Epic stamps the engine version."""
    try:
        pos = mm.rfind(b"\xbd\x04\xef\xfe")  # the resource section sits at the end
        if pos == -1:
            return None
        struc, ms = struct.unpack_from("<II", mm, pos + 4)
    except (ValueError, struct.error):
        return None
    if struc != 0x00010000:
        return None
    major, minor = ms >> 16, ms & 0xFFFF
    if (major == 4 and minor <= 27) or (major == 5 and minor <= 20):
        return major, minor
    return None


class _Tree:
    """File names collected from a bounded walk, prioritizing the executable and code folders."""

    def __init__(
        self,
        root: Path,
        must_list: Path | None = None,
        *,
        max_depth: int = _MAX_DEPTH,
        max_entries: int = _MAX_ENTRIES,
        should_stop: Callable[[], bool] | None = None,
        deadline: float | None = None,
    ) -> None:
        self.files: dict[str, Path] = {}  # lowercase name -> first path seen (shallowest)
        self.dirs: dict[str, Path] = {}
        self.truncated = False
        count = 0
        queue: deque[tuple[Path, int]] = deque([(root, 0)])
        code_queue: deque[tuple[Path, int]] = deque()
        if must_list is not None and must_list != root:
            try:
                code_queue.append((must_list, len(must_list.resolve().relative_to(root.resolve()).parts)))
            except (OSError, ValueError):
                pass
        # Code folders found while listing go to code_queue, which is always drained first. They also get a
        # small reserve beyond the budget, so a root with thousands of loose files cannot hide Engine/Binaries.
        listed: set[Path] = set()
        while code_queue or queue:
            from_code = bool(code_queue)
            cur, depth = (code_queue or queue).popleft()
            if cur in listed:
                continue
            limit = max_entries + (max_entries // 4 if from_code else 0)  # code folders: +25% reserve
            if (
                count >= limit
                or (should_stop is not None and should_stop())
                or (deadline is not None and time.monotonic() >= deadline)
            ):
                self.truncated = True
                break
            listed.add(cur)
            count += self._list(
                cur, queue, code_queue, depth, max_depth,
                remaining=limit - count, should_stop=should_stop, deadline=deadline,
            )
            if cur == root and self.truncated and max_depth > 0:
                # Only when the root alone used up the budget: look for the usual code folders by name
                # (listing order is arbitrary, so they may not have been seen).
                for name in sorted(_CODE_DIRS):
                    for spelling in dict.fromkeys((name, name.capitalize(), name.upper())):
                        path = root / spelling
                        try:
                            if path not in listed and not path.is_symlink() and path.is_dir():
                                self.dirs.setdefault(name, path)
                                code_queue.append((path, 1))
                        except OSError:
                            continue

    def _list(
        self,
        cur: Path,
        queue: deque[tuple[Path, int]],
        code_queue: deque[tuple[Path, int]],
        depth: int,
        max_depth: int,
        *,
        remaining: int,
        should_stop: Callable[[], bool] | None = None,
        deadline: float | None = None,
    ) -> int:
        n = 0
        subdirs: list[tuple[str, Path]] = []
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    if n >= remaining:
                        self.truncated = True
                        break
                    if (n & 255) == 0:
                        if should_stop is not None and should_stop():
                            self.truncated = True
                            break
                        if deadline is not None and time.monotonic() >= deadline:
                            self.truncated = True
                            break
                    n += 1
                    low = entry.name.lower()
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if low in _TOOL_DIRS or low in _SKIP_DIRS or entry.name.startswith("."):
                                continue
                            path = Path(entry.path)
                            self.dirs.setdefault(low, path)
                            if depth < max_depth:
                                subdirs.append((low, path))
                        elif entry.is_file(follow_symlinks=False):
                            self.files.setdefault(low, Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            pass
        for name, path in sorted(subdirs):
            (code_queue if name in _CODE_DIRS else queue).append((path, depth + 1))
        return n

    def any_suffix(self, *suffixes: str) -> bool:
        return any(name.endswith(suffixes) for name in self.files)

    def matching(self, pattern: re.Pattern[str]) -> list[tuple[re.Match[str], Path]]:
        return [(m, p) for n, p in self.files.items() if (m := pattern.search(n))]


def _unity(tree: _Tree) -> str | None:
    """Unity version like '2021.3.5f1', '' when it is Unity of unknown version, None when not Unity."""
    marker = tree.files.get("unityplayer.dll")
    # globalgamemanagers (5.x+), data.unity3d (compressed build), mainData (4.x and older).
    managers = [tree.files.get(n) for n in ("globalgamemanagers", "data.unity3d", "maindata")]
    if marker is None and not any(managers):
        return None
    # Every serialized file carries the editor version in its header.
    extra = [tree.files.get(n) for n in ("level0", "sharedassets0.assets", "resources.assets")]
    for source in [*managers, *extra]:
        m = _UNITY_VERSION_RE.search(_read_head(source))
        if m:
            return m.group(0).decode("ascii")
    return ""


def _unreal(tree: _Tree, exe: Path, map_binary: _MapBinary) -> tuple[str, Path | None] | None:
    """('UE4 4.27'/'UE5'/'UE3'..., the binary that carries the graphics imports); None when not Unreal."""
    shipping_bins = [p for _, p in tree.matching(_UE_EXE_RE)]
    if is_unreal_binary_name(exe.name):
        shipping: Path | None = exe
    elif shipping_bins:
        # The game is the biggest one (servers, -Cmd and tool binaries are smaller).
        shipping = max(shipping_bins, key=lambda p: p.stat().st_size if p.is_file() else -1)
    else:
        shipping = None
    has_engine_dir = "engine" in tree.dirs and ("content" in tree.dirs or shipping is not None
                                               or any(n.endswith(".pak") for n in tree.files))
    if shipping is None and not has_engine_dir:
        return _legacy_unreal(tree)
    probes = [p for p in (shipping, exe) if p is not None and p.is_file()]
    crash = tree.files.get("crashreportclient.exe")
    if crash is not None:
        probes.append(crash)
    core = next((p for _, p in tree.matching(_UE_CORE_RE)), None)
    if core is not None:  # modular build: the engine version lives in Core, not in the .exe
        probes.append(core)
    probes = list(dict.fromkeys(probes))
    fixed_versions = []
    major_versions = []
    for probe in probes:
        mm = map_binary(probe)
        if mm is None:
            continue
        if m := _UE_VERSION_RE.search(mm):
            return f"UE{m.group(1).decode()} {m.group(2).decode()}", shipping
        if w := _UE_VERSION_W_RE.search(mm):
            minor = w.group(3).decode() + (w.group(4).decode() if w.group(4) else "")
            return f"UE{w.group(1).decode()} {w.group(2).decode()}.{minor}", shipping
        if full := _ue_full_version_mm(mm):
            return f"UE{full[0]} {full[0]}.{full[1]}", shipping
        if (probe != exe or probe == shipping) and (fixed := _ue_fixed_file_version_mm(mm)):
            fixed_versions.append(fixed)
        if major := _UE_MAJOR_RE.search(mm) or _UE_CC_RE.search(mm):
            major_versions.append(major.group(1).decode())
    if fixed_versions:
        major_num, minor_num = fixed_versions[0]
        return f"UE{major_num} {major_num}.{minor_num}", shipping
    if major_versions:
        return f"UE{major_versions[0]}", shipping
    return "Unreal Engine", shipping


def _legacy_unreal(tree: _Tree) -> tuple[str, Path | None] | None:
    """UE3 (cooked .upk packages) and UE1/UE2 (System/Core.u); None when neither."""
    if tree.any_suffix(".upk") or any(d.startswith("cookedpc") for d in tree.dirs):
        return "UE3", None
    if "core.u" in tree.files and "engine.u" in tree.files:
        return ("UE2" if tree.any_suffix(".ukx", ".usx", ".upx") else "UE1"), None
    return None


def _godot_pck(tree: _Tree) -> Path | None:
    """A real Godot pack (GDPC magic): Wwise sound banks are .pck files too (AKPK)."""
    for name, p in tree.files.items():
        if name.endswith(".pck") and _read_head(p, 4) == b"GDPC":
            return p
    return None


def _renpy_version(tree: _Tree) -> str:
    base = tree.dirs.get("renpy")
    if base is None:
        return ""
    m = _RENPY_VERSION_RE.search(_read_head(base / "vc_version.py", 4096))
    if m:
        return m.group(1).decode()
    t = _RENPY_TUPLE_RE.search(_read_head(base / "__init__.py", 1 << 17))
    return ".".join(g.decode() for g in t.groups()) if t else ""


def _rpg_maker(files: dict[str, Path]) -> str | None:
    names = files.keys()
    if "rmmz_core.js" in files:
        return "RPG Maker MZ"
    if "rpg_core.js" in files:
        return "RPG Maker MV"
    if any(n.startswith("rgss3") for n in names) or "game.rgss3a" in files:
        return "RPG Maker VX Ace"
    if any(n.startswith("rgss2") for n in names) or "game.rgss2a" in files:
        return "RPG Maker VX"
    if any(n.startswith("rgss1") for n in names) or "game.rgssad" in files:
        return "RPG Maker XP"
    if "rpg_rt.exe" in files or "rpg_rt.ldb" in files:
        return "RPG Maker 2000/2003"
    return None


def _engine(tree: _Tree, exe: Path, map_binary: _MapBinary) -> tuple[str, Path | None]:
    """(engine label with version when known, the binary that carries the graphics imports)."""
    unity = _unity(tree)
    if unity is not None:
        return (f"Unity {unity}" if unity else "Unity"), None
    unreal = _unreal(tree, exe, map_binary)
    if unreal is not None:
        return unreal[0], unreal[1]
    f, d = tree.files, tree.dirs
    if "data.win" in f or "game.droid" in f or "game.unx" in f or "game.ios" in f:
        return "GameMaker", None
    rpg = _rpg_maker(f)
    if rpg:
        return rpg, None
    if "renpy" in d:
        ver = _renpy_version(tree)
        return (f"Ren'Py {ver}" if ver else "Ren'Py"), None
    if "crysystem.dll" in f:
        return "CryEngine", None
    if "engine2.dll" in f:
        return "Source 2", None
    if "tier0.dll" in f and "vstdlib.dll" in f:
        return "Source", None
    if "hw.dll" in f and ("sw.dll" in f or "valve" in d):
        return "GoldSrc", None
    if any(n.startswith("re_chunk_000.pak") for n in f):
        return "RE Engine", None
    if "layout.toc" in f and ("cas.cat" in f or "initfs_win32" in f or "initfs_win64" in f):
        return "Frostbite", None
    if tree.any_suffix(".ba2") or "skyrim.esm" in f or "starfield.esm" in f:
        return "Creation Engine", None
    if tree.any_suffix(".esm") and tree.any_suffix(".bsa"):
        return "Gamebryo", None
    if "meta.resources" in f:
        return "id Tech", None
    if "packed_dx12" in d:
        return "Decima", None
    if "ogremain.dll" in f:
        return "OGRE", None
    if "flaxengine.dll" in f:
        return "Flax", None
    if "stride.engine.dll" in f or "xenko.engine.dll" in f:
        return "Stride", None
    if any(n.startswith("unigine") and n.endswith(".dll") for n in f):
        return "UNIGINE", None
    if "monogame.framework.dll" in f:
        return "MonoGame", None
    if "fna.dll" in f:
        return "FNA", None
    if "microsoft.xna.framework.dll" in f:
        return "XNA", None
    if "libcocos2d.dll" in f or "cocos2d.dll" in f:
        return "Cocos2d-x", None
    if "love.dll" in f:
        return "LÖVE", None
    if "libhl.dll" in f or "hlboot.dat" in f:
        return "HashLink", None
    if "data.xp3" in f:
        return "KiriKiri", None
    if tree.any_suffix(".wolf"):
        return "WOLF RPG Editor", None
    if "lwjgl.dll" in f or "lwjgl64.dll" in f or any(n.startswith(_JAVA_GAME_JARS) for n in f if n.endswith(".jar")):
        return "LWJGL", None  # the Java game library (Minecraft-style games)
    if tree.any_suffix(".jar") and "jre" in d:
        # A Java program with its own JRE (tax returns, office tools) is not a game unless a game
        # library is packed inside one of its jars (libGDX/LWJGL games bundled with packr).
        return ("LWJGL" if _jars_hold_game_library(tree) else "Java"), None
    if "nw.dll" in f or "package.nw" in f:
        return "NW.js", None
    if "app.asar" in f or ("v8_context_snapshot.bin" in f and "libcef.dll" not in f):
        return "Electron", None
    pck = _godot_pck(tree)
    for probe in (exe, pck):
        if probe is not None and (mm := map_binary(probe)) is not None:
            if match := _GODOT_VERSION_RE.search(mm):
                return f"Godot {match.group(0).decode()}", None
    if pck is not None:
        return "Godot", None
    return "Other", None


def _format_graphics(apis: set[str]) -> str:
    parts: list[str] = []
    dx = sorted({a[2:] for a in apis if a.startswith("dx")}, key=int)
    if dx:
        parts.append("DirectX " + "/".join(dx))
    if "vulkan" in apis:
        parts.append("Vulkan")
    if not parts:
        # Fallbacks only shown alone: almost every Direct3D game also mentions these.
        for key, label in (("opengl", "OpenGL"), ("ddraw", "DirectDraw"), ("glide", "Glide")):
            if key in apis:
                parts.append(label)
                break
    return " + ".join(parts) if parts else _UNKNOWN


def _is_container(path: Path) -> bool:
    """A folder that holds many games or the user's files, never one game."""
    try:
        resolved = path.resolve()
        home = Path.home().resolve()
    except OSError:
        return True
    # "/", "/home" and the home folder itself.
    if home.is_relative_to(resolved):
        return True
    # A library or user folder (~/Games, steamapps/common, <disk>/DeckInstall/Games): the name only
    # counts where such folders live, so a game called "Run" or "Games" is still walked.
    name = resolved.name.lower()
    if name in _CONTAINER_NAMES and (
        resolved.parent == home or resolved.parent.name.lower() in ("steamapps", "heroic", *LIBRARY_DIRNAMES_LOWER)
        or os.path.ismount(resolved.parent) or name in ("common", "steamapps")
    ):
        return True
    try:
        return os.path.ismount(resolved)
    except OSError:
        return True


def safe_scan_root(exe_path: Path, game_dir: Path | None) -> Path:
    """game_dir when it is a real game folder above the exe, else the exe's own folder."""
    root = exe_path.parent
    if game_dir is None or not game_dir.is_dir() or game_dir.is_symlink() or _is_container(game_dir):
        return root
    try:
        if root.resolve().is_relative_to(game_dir.resolve()):
            return game_dir
    except OSError:
        pass
    return root


def _disk_cache_path() -> Path:
    from .app_paths import cache_dir

    return cache_dir() / "game-tech.json"


def _disk_cache_stamp() -> str:
    from . import __version__

    return f"{_DISK_CACHE_FORMAT}:{__version__}"


def _load_disk_cache() -> None:
    """Fill the in-memory cache from disk once per cache file (cheap after the first call)."""
    path = _disk_cache_path()
    if _disk_state["path"] == path:
        return
    with _disk_lock:
        if _disk_state["path"] == path:
            return
        _disk_state["path"] = path
        try:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
                return
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logging.debug("Could not read the game tech cache %s: %s", path, exc)
            return
        if not isinstance(data, dict) or data.get("version") != _disk_cache_stamp():
            return
        entries = data.get("entries")
        for item in entries if isinstance(entries, list) else ():
            if (
                isinstance(item, list) and len(item) == 7
                and all(isinstance(v, str) for v in (item[0], item[1], item[5], item[6]))
                and all(type(v) is int for v in (item[2], item[3], item[4]))
            ):
                _cache.setdefault((item[0], item[1], item[2], item[3], item[4]), (item[5], item[6]))


def save_tech_cache() -> None:
    """Write new detection results to disk (the newest _DISK_CACHE_MAX entries)."""
    from .fsutil import atomic_write_text

    with _disk_lock:
        if not _disk_state["dirty"]:
            return
        _disk_state["dirty"] = False
        try:
            items = list(_cache.items())[-_DISK_CACHE_MAX:]
        except RuntimeError:  # another worker added a result meanwhile: save next time
            _disk_state["dirty"] = True
            return
        payload = {"version": _disk_cache_stamp(), "entries": [[*key, *value] for key, value in items]}
        path = _disk_cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(path, json.dumps(payload, ensure_ascii=False), mode=0o600)
        except OSError as exc:
            logging.debug("Could not save the game tech cache %s: %s", path, exc)


def detect_game_tech(
    exe_path: Path,
    game_dir: Path | None = None,
    *,
    max_depth: int = _MAX_DEPTH,
    max_entries: int = _MAX_ENTRIES,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
    on_partial: Callable[[], None] | None = None,
) -> tuple[str, str]:
    """(graphics API text, engine text) for a game. Cheap to call again: results are cached."""
    try:
        st = exe_path.stat()
    except OSError:
        return _UNKNOWN, _UNKNOWN
    root = safe_scan_root(exe_path, game_dir)
    key = (str(exe_path), str(root), st.st_size, st.st_mtime_ns, max_depth)
    _load_disk_cache()
    hit = _cache.get(key)
    if hit is not None:
        return hit

    with ExitStack() as mappings:
        by_path: dict[Path, mmap.mmap | None] = {}

        def map_binary(path: Path) -> mmap.mmap | None:
            if path not in by_path:
                by_path[path] = None
                try:
                    with path.open("rb") as fh:
                        size = os.fstat(fh.fileno()).st_size
                        if 0 < size <= _MAX_SCAN_BYTES:
                            by_path[path] = mappings.enter_context(
                                mmap.mmap(fh.fileno(), size, access=mmap.ACCESS_READ)
                            )
                except (OSError, ValueError):
                    pass
            return by_path[path]

        result, truncated = _detect_game_tech(
            exe_path,
            root,
            map_binary,
            max_depth=max_depth,
            max_entries=max_entries,
            should_stop=should_stop,
            deadline=deadline,
        )
    if (
        not truncated
        and (should_stop is None or not should_stop())
        and (deadline is None or time.monotonic() < deadline)
    ):
        _cache[key] = result
        _disk_state["dirty"] = True
    elif on_partial is not None:
        on_partial()
    return result


def _detect_game_tech(
    exe_path: Path,
    root: Path,
    map_binary: _MapBinary,
    *,
    max_depth: int = _MAX_DEPTH,
    max_entries: int = _MAX_ENTRIES,
    should_stop: Callable[[], bool] | None = None,
    deadline: float | None = None,
) -> tuple[tuple[str, str], bool]:
    tree = _Tree(
        root,
        must_list=exe_path.parent,
        max_depth=max_depth,
        max_entries=max_entries,
        should_stop=should_stop,
        deadline=deadline,
    )
    engine, engine_binary = _engine(tree, exe_path, map_binary)

    apis: set[str] = set()
    # Loose DLLs in the game folder: Agility SDK (D3D12/D3D12Core.dll), bundled Vulkan loader,
    # wrappers (dgVoodoo, DXVK, ReShade) only ever installed for the API the game uses.
    for name in tree.files:
        api = _GFX_DLLS.get(name)
        if api is not None and api != "opengl":  # a loose opengl32.dll is a wrapper, not a tell
            apis.add(api)
    for pattern, mapping in _BACKEND_MODULES:
        for m, _ in tree.matching(pattern):
            apis.add(mapping[m.group(1)])
    rhis = {m.group(1) for m, _ in tree.matching(_UE_RHI_RE)}
    if rhis - {"vulkan"}:  # every UE build ships Vulkan/OpenGL too: on Windows the game runs on Direct3D
        apis |= {"dx" + r[3:] for r in rhis if r != "vulkan"}
    elif rhis:
        apis.add("vulkan")
    elif tree.matching(_UE_OPENGL_RE):
        apis.add("opengl")
    if engine.startswith("Unity"):
        # Unity's Windows player carries every backend, so only the default (Direct3D 11) is claimed.
        apis = apis or {"dx11"}
    elif engine.startswith("Ren'Py"):
        apis = apis or {"opengl"}  # the launcher exe is Python; the renderer is OpenGL (ANGLE on Windows)
    elif (mm := map_binary(engine_binary or exe_path)) is not None:
        apis |= _scan_mmap_gfx(mm)
    return (_format_graphics(apis), engine), tree.truncated
