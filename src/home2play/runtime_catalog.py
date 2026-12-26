"""Runtime catalog: paths, version metadata, GitHub release queries, and integrity checks."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import socket
import stat
import subprocess
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests

from . import __version__
from .app_paths import cache_dir, data_dir, env
from .fsutil import atomic_write_text, file_lock
from .steam_paths import dir_size_bytes as _dir_size_bytes

if TYPE_CHECKING:
    pass

UMU_RELEASES_LATEST_URL = (
    "https://api.github.com/repos/Open-Wine-Components/umu-launcher/releases/latest"
)


UMU_PROTON_RELEASES_LATEST_URL = (
    "https://api.github.com/repos/Open-Wine-Components/umu-proton/releases/latest"
)


UMU_PROTON_RELEASES_URL = (
    "https://api.github.com/repos/Open-Wine-Components/umu-proton/releases"
)


OPTISCALER_RELEASES_API = (
    "https://api.github.com/repos/optiscaler/OptiScaler/releases/latest"
)


MANGOHUD_RELEASES_API = (
    "https://api.github.com/repos/flightlessmango/MangoHud/releases/latest"
)


UPDATE_CACHE_TTL_SECONDS = 24 * 60 * 60


USER_AGENT = f"home2play/{__version__}"


_UMU_PROTON_TAG_RE = re.compile(r"^UMU-Proton-(\d+)\.(\d+)-(\d+)([A-Za-z]*)(?:-(?:x86_64|aarch64))?$")


_ALLOWED_URL_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)


_ALLOWED_UMU_DB_HOSTS = frozenset({"raw.githubusercontent.com"})


UMU_DATABASE_URL = "https://raw.githubusercontent.com/Open-Wine-Components/umu-database/main/umu-database.csv"


UMU_DATABASE_TTL_SECONDS = 7 * 24 * 60 * 60


def _runtime_temp_prefix(component: str) -> str:
    return f"deckinstall_{component}_"


ProgressCallback = Callable[[str, int], None]


ProgressCb = ProgressCallback


@dataclass(frozen=True)
class InstalledCompatTool:
    """An installed custom compatibility tool in compatibilitytools.d."""

    folder_name: str
    tool_id: str
    path: Path
    size_bytes: int


@dataclass(frozen=True)
class ProtonIntegrityReport:
    """Integrity verification result for an installed Proton directory."""

    proton_dir: Path
    valid: bool
    missing_files: tuple[str, ...]
    broken_symlinks: tuple[str, ...]
    error: str | None = None


@dataclass(frozen=True)
class GpuProfile:
    """Detected GPU hardware, driver, and display-session capabilities."""

    has_nvidia: bool
    has_amd: bool
    has_intel: bool
    is_hybrid: bool
    is_wayland: bool
    nvidia_driver_present: bool


def detect_gpu_profile() -> GpuProfile:
    """Inspect DRM sysfs vendor IDs (with lspci fallback) and session environment."""
    has_nvidia = False
    has_amd = False
    has_intel = False
    found_vendor_file = False

    gpu_cards = 0
    drm_root = Path("/sys/class/drm")
    if drm_root.is_dir():
        for vendor_file in drm_root.glob("card*/device/vendor"):
            if "-" in vendor_file.parent.parent.name:  # connector (card1-eDP-1), not a GPU
                continue
            try:
                vendor_id = vendor_file.read_text(encoding="utf-8").strip().lower()
            except OSError:
                continue
            if not vendor_id:
                continue
            found_vendor_file = True
            gpu_cards += 1
            if vendor_id == "0x10de":
                has_nvidia = True
            elif vendor_id == "0x1002":
                has_amd = True
            elif vendor_id == "0x8086":
                has_intel = True

    if not found_vendor_file:
        try:
            proc = subprocess.run(
                ["lspci", "-nn"],
                capture_output=True,
                text=True,
                timeout=2,
                check=False,
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    low = line.lower()
                    if not any(tok in low for tok in ("vga", "3d", "display")):
                        continue
                    if "[10de:" in low or "nvidia" in low:
                        has_nvidia = True
                    if "[1002:" in low or "amd" in low or "radeon" in low or re.search(r"\bati\b|\[amd/ati\]", low):
                        has_amd = True
                    if "[8086:" in low or "intel" in low:
                        has_intel = True
        except (OSError, subprocess.TimeoutExpired) as exc:
            logging.debug("GPU detection via lspci failed: %s", exc)

    # Two vendors, or two GPUs of one vendor (Ryzen iGPU + Radeon dGPU, Intel iGPU + Arc).
    is_hybrid = sum((has_nvidia, has_amd, has_intel)) >= 2 or gpu_cards >= 2
    nvidia_driver_present = (
        Path("/proc/driver/nvidia/version").exists()
        or shutil.which("nvidia-smi") is not None
    )
    is_wayland = bool(os.environ.get("WAYLAND_DISPLAY")) or (
        os.environ.get("XDG_SESSION_TYPE", "").strip().lower() == "wayland"
    )
    return GpuProfile(
        has_nvidia=has_nvidia,
        has_amd=has_amd,
        has_intel=has_intel,
        is_hybrid=is_hybrid,
        is_wayland=is_wayland,
        nvidia_driver_present=nvidia_driver_present,
    )


def get_runtime_dir() -> Path:
    """Return the portable home2play runtime root directory."""
    return data_dir() / "runtime"


def get_umu_dir() -> Path:
    """Return the directory containing the portable umu-run binary."""
    return get_runtime_dir() / "umu"


def get_umu_run_path() -> Path:
    """Return the expected path to the portable umu-run executable."""
    return get_umu_dir() / "umu-run"


def get_versions_file() -> Path:
    """Return the path to the runtime version/cache metadata JSON file."""
    return get_runtime_dir() / "versions.json"


def get_optiscaler_dir() -> Path:
    """Return the directory containing the cached OptiScaler runtime payload."""
    return get_runtime_dir() / "optiscaler" / "current"


def get_mangohud_dir() -> Path:
    """Official MangoHud build kept by home2play (lib32/, lib64/ and the layer manifests)."""
    return get_runtime_dir() / "mangohud"


def get_user_vulkan_layer_dir() -> Path:
    """User Vulkan implicit layers: searched before the system ones, also inside Steam's runtime."""
    data_home = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(data_home) / "vulkan" / "implicit_layer.d"


_MANGOHUD_LAYERS = (("MangoHud.x86_64.json", "lib64"), ("MangoHud.x86.json", "lib32"))


_MANAGED_MARKER = ".deckinstall-managed"


def official_mangohud_installed() -> bool:
    """True when the user layers point at home2play's official MangoHud and its libraries exist."""
    for json_name, lib in _MANGOHUD_LAYERS:
        expected = get_mangohud_dir() / lib / "libMangoHud.so"
        try:
            layer = json.loads((get_user_vulkan_layer_dir() / json_name).read_text(encoding="utf-8"))
            path = Path(str(layer["layer"]["library_path"]))
        except (OSError, ValueError, KeyError, TypeError):
            return False
        if path != expected or not expected.is_file():
            return False
    return True


_MANGOHUD_LIB_DIRS = ("lib", "lib64", "lib32", "lib/x86_64-linux-gnu", "lib/i386-linux-gnu")


def _resolve_system_layer_lib(raw_path: str) -> Path | None:
    """Resolve an implicit Vulkan layer library_path (including $LIB tokens) to an existing file."""
    cleaned = raw_path.strip()
    if not cleaned:
        return None
    if "$LIB" in cleaned:
        for lib_sub in _MANGOHUD_LIB_DIRS:
            candidate = Path(cleaned.replace("$LIB", lib_sub))
            try:
                if candidate.is_absolute() and candidate.is_file():
                    return candidate
            except OSError:
                continue
        return None
    candidate = Path(cleaned)
    try:
        return candidate if candidate.is_absolute() and candidate.is_file() else None
    except OSError:
        return None


def system_mangohud_installed() -> bool:
    """Recognize a native installation from its Vulkan manifests and libraries."""
    data_dirs = os.environ.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    for base in map(Path, data_dirs.split(os.pathsep)):
        try:
            if not base.is_absolute() or base.is_relative_to(Path.home()):
                continue
        except ValueError:
            pass
        layers = base / "vulkan" / "implicit_layer.d"
        try:
            libraries = [
                _resolve_system_layer_lib(
                    str(json.loads((layers / name).read_text(encoding="utf-8"))["layer"]["library_path"])
                )
                for name, _ in _MANGOHUD_LAYERS
            ]
        except (OSError, ValueError, KeyError, TypeError):
            libraries = []
        if libraries and all(lib is not None for lib in libraries):
            return True
        single_layer = layers / "MangoHud.json"
        if single_layer.is_file():
            try:
                raw_lib = str(json.loads(single_layer.read_text(encoding="utf-8"))["layer"]["library_path"])
            except (OSError, ValueError, KeyError, TypeError):
                raw_lib = ""
            if _resolve_system_layer_lib(raw_lib) is not None:
                return True
    return False


def _mangohud_layers(mh_dir: Path, target: Path) -> dict[str, str]:
    layers: dict[str, str] = {}
    for json_name, lib in _MANGOHUD_LAYERS:
        library = mh_dir / lib / "libMangoHud.so"
        if not library.is_file():
            raise FileNotFoundError(f"Incomplete MangoHud library: {library}")
        layer = json.loads((mh_dir / "layers" / json_name).read_text(encoding="utf-8"))
        layer["layer"]["library_path"] = str(target / lib / "libMangoHud.so")
        layers[json_name] = json.dumps(layer, indent=4) + "\n"
    return layers






def get_umu_database_path() -> Path:
    """Return the local cache path for umu-database.csv."""
    return get_runtime_dir() / "umu-database.csv"


def _iter_extra_compat_tool_dirs() -> list[Path]:
    """Return expanded paths from STEAM_EXTRA_COMPAT_TOOLS_PATHS."""
    raw = os.environ.get("STEAM_EXTRA_COMPAT_TOOLS_PATHS", "").strip()
    if not raw:
        return []
    out: list[Path] = []
    for part in raw.split(os.pathsep):
        cleaned = part.strip()
        if cleaned:
            out.append(Path(cleaned).expanduser())
    return out


def _is_writable_dir_candidate(path: Path) -> bool:
    """Return True if path is a writable directory or can be created under a writable parent."""
    if path.exists():
        return path.is_dir() and os.access(path, os.W_OK | os.X_OK)
    parent = path.parent
    while parent != parent.parent and not parent.exists():
        parent = parent.parent
    return parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)


def get_compat_tools_dir() -> Path:
    """Return the Steam compatibilitytools.d directory home2play installs Proton into."""
    for extra_dir in _iter_extra_compat_tool_dirs():
        if _is_writable_dir_candidate(extra_dir):
            return extra_dir

    from .steam_paths import find_steam_root

    steam_root = find_steam_root()
    if steam_root is not None:
        return steam_root / "compatibilitytools.d"

    xdg_data_home = Path(
        os.environ.get("XDG_DATA_HOME", "").strip() or (Path.home() / ".local" / "share")
    ).expanduser()
    return xdg_data_home / "Steam" / "compatibilitytools.d"


def _all_compat_tool_dirs(steam_root: Path | None = None) -> list[Path]:
    """Return every compatibilitytools.d directory to search (writable one first, may contain duplicates)."""
    from .steam_paths import _iter_compat_tool_dirs, find_steam_root

    root = steam_root if steam_root is not None else find_steam_root()
    dirs: list[Path] = [get_compat_tools_dir()]
    if root is not None:
        dirs.extend(_iter_compat_tool_dirs(root))
    else:
        for sys_dir in (
            Path("/usr/share/steam/compatibilitytools.d"),
            Path("/usr/local/share/steam/compatibilitytools.d"),
        ):
            if sys_dir.is_dir():
                dirs.append(sys_dir)
    dirs.extend(_iter_extra_compat_tool_dirs())
    return dirs


def get_steamrt4_dir() -> Path:
    """Return the umu steamrt4 runtime directory."""
    xdg_data = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data:
        return Path(xdg_data).expanduser() / "umu" / "steamrt4"
    return Path.home() / ".local" / "share" / "umu" / "steamrt4"


def find_runtime_leftovers() -> dict[Path, str]:
    """Runtime installer workspaces and replaced builds with a working successor."""
    runtime = get_runtime_dir()
    compat = get_compat_tools_dir()
    opti = get_optiscaler_dir()
    mango = get_mangohud_dir()
    locations = (
        (runtime, "mangohud", (_runtime_temp_prefix("mangohud"),)),
        (runtime, "umu", (_runtime_temp_prefix("umu"),)),
        (opti.parent, "optiscaler", (_runtime_temp_prefix("optiscaler"), f".{opti.name}_stage_")),
        (compat, "compat-tools", (_runtime_temp_prefix("ge"), _runtime_temp_prefix("proton"))),
    )
    leftovers: dict[Path, str] = {}

    def children(root: Path) -> list[Path]:
        try:
            if not root.is_dir() or root.absolute() != root.resolve():
                return []
            return [
                path for path in root.iterdir()
                if not path.is_symlink() and path.is_dir() and path.stat().st_uid == os.getuid()
            ]
        except (OSError, RuntimeError):
            return []

    def matches(name: str, prefix: str) -> bool:
        return name.startswith(prefix) and bool(re.fullmatch(r"[a-z0-9_]{8}", name[len(prefix):]))

    for root, lock, prefixes in locations:
        for child in children(root):
            if any(matches(child.name, prefix) for prefix in prefixes):
                leftovers[child] = lock

    replacements = [
        (mango, "mangohud", official_mangohud_installed()),
        (opti, "optiscaler", _has_optiscaler_dll(opti)),
    ]
    replacements.extend(
        (path, "compat-tools", True) for path in children(compat)
        if is_managed_compat_tool(path) and (path / "proton").is_file()
    )
    for current, lock, valid in replacements:
        if not valid or current.is_symlink():
            continue
        prefix = f".{current.name}_old_"
        for child in children(current.parent):
            if matches(child.name, prefix):
                leftovers[child] = lock
    return leftovers


def _get_arch() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "x86_64"
    if machine in ("aarch64", "arm64"):
        return "aarch64"
    return machine


def is_managed_compat_tool(path: Path) -> bool:
    """True for any compatibility tool directory recorded as installed by this app."""
    marker = path / _MANAGED_MARKER
    try:
        return (
            path.is_dir()
            and not path.is_symlink()
            and path.parent.resolve() == get_compat_tools_dir().resolve()
            and not marker.is_symlink()
            and marker.is_file()
        )
    except OSError:
        return False


def superseded_managed_compat_tools() -> list[Path]:
    """Return older owned UMU-Proton releases."""
    return [path for path in list_umu_proton_dirs()[1:] if is_managed_compat_tool(path)]


def is_network_available(timeout: float = 2.0) -> bool:
    """Check GitHub reachability with a total wait bound, including DNS."""
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
        return True  # a direct socket would bypass the download's proxy
    timeout = min(timeout, 2.0)
    connected = threading.Event()

    def _connect() -> None:
        try:
            with socket.create_connection(("api.github.com", 443), timeout=timeout):
                connected.set()
        except OSError:
            pass

    probe = threading.Thread(target=_connect, daemon=True)
    probe.start()
    probe.join(timeout)
    return connected.is_set()


def _parse_umu_proton_version(name: str) -> tuple[int, int, int, str] | None:
    """(major, minor, build, suffix) of a UMU-Proton tag or folder name, else None."""
    match = _UMU_PROTON_TAG_RE.match(name)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3)), match.group(4).lower()


def umu_proton_release_name(name: str) -> str:
    """The release tag of a UMU-Proton folder ("UMU-Proton-11.0-2e-x86_64" -> "UMU-Proton-11.0-2e")."""
    return re.sub(r"-(?:x86_64|aarch64)$", "", name)


def list_umu_proton_dirs(*, require_binary: bool = True) -> list[Path]:
    """List UMU-Proton directories newest first, optionally including incomplete installations."""
    seen: set[Path] = set()
    found: list[tuple[tuple[int, int, int, str], Path]] = []
    for compat_dir in _all_compat_tool_dirs():
        try:
            entries = list(compat_dir.iterdir()) if compat_dir.is_dir() else []
        except OSError:
            continue
        for entry in entries:
            version = _parse_umu_proton_version(entry.name)
            if version is None:
                continue
            try:
                if not entry.is_dir() or (require_binary and not (entry / "proton").is_file()):
                    continue
                resolved = entry.resolve()
            except OSError:
                continue
            if resolved not in seen:
                seen.add(resolved)
                found.append((version, entry))
    found.sort(key=lambda item: item[0], reverse=True)
    return [entry for _, entry in found]


def list_default_proton_dirs() -> list[Path]:
    """List the installed UMU-Proton builds used for the default runtime."""
    return list_umu_proton_dirs()


@contextlib.contextmanager
def _versions_lock():
    """Serialize read/write access to versions.json across threads and processes."""
    with file_lock(get_versions_file().with_suffix(".lock")):
        yield


def _read_versions_unlocked() -> dict[str, Any]:
    path = get_versions_file()
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_versions_unlocked(data: dict[str, Any]) -> None:
    path = get_versions_file()
    atomic_write_text(path, json.dumps(data, indent=2, sort_keys=True))


def _load_versions() -> dict[str, Any]:
    with _versions_lock():
        return _read_versions_unlocked()


def _update_versions(mutator: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    """Atomically read, mutate, and write versions.json under _versions_lock."""
    with _versions_lock():
        data = _read_versions_unlocked()
        mutator(data)
        _write_versions_unlocked(data)
        return data


def _validate_allowed_url(
    url: str,
    allowed_hosts: frozenset[str],
    label: str = "resource",
) -> str:
    """Validate that url uses HTTPS and points to an allowlisted host."""
    cleaned = url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or host not in allowed_hosts
        or not _unambiguous_url(cleaned, parsed)
    ):
        raise ValueError(f"Disallowed URL for {label} (must be HTTPS on allowlisted host): {url!r}")
    return cleaned


def _unambiguous_url(cleaned: str, parsed: urllib.parse.ParseResult) -> bool:
    """False when HTTP clients could read the URL's host differently from urlparse.

    A backslash, a control/space character or user:password@ in the authority is parsed one way
    here and another way by urllib3 or a redirect target, so such URLs are refused outright.
    """
    return not (
        "\\" in cleaned
        or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned)
        or parsed.username is not None
        or parsed.password is not None
    )


def _validate_github_url(url: str) -> str:
    """Validate that url uses HTTPS and points to an allowlisted GitHub/CDN host."""
    return _validate_allowed_url(url, _ALLOWED_URL_HOSTS, label="GitHub")


def _request_with_validated_redirects(
    url: str,
    *,
    allowed_hosts: frozenset[str],
    headers: dict[str, str],
    timeout: float | tuple[float, float],
    stream: bool = False,
    max_redirects: int = 5,
    label: str = "resource",
) -> requests.Response:
    """Perform a GET request validating every redirect hop against allowed_hosts."""
    current_url = _validate_allowed_url(url, allowed_hosts, label=label)
    req_headers = dict(headers)
    for _ in range(max_redirects + 1):
        resp = requests.get(
            current_url,
            headers=req_headers,
            timeout=timeout,
            stream=stream,
            allow_redirects=False,
        )
        status = getattr(resp, "status_code", 200)
        is_redir = (getattr(resp, "is_redirect", False) is True) or (
            isinstance(status, int) and status in (301, 302, 303, 307, 308)
        )
        if is_redir:
            location = (getattr(resp, "headers", None) or {}).get("Location") or ""
            resp.close()
            if not location:
                raise RuntimeError("Redirect response missing Location header.")
            prev_parsed = urllib.parse.urlparse(current_url)
            next_url = _validate_allowed_url(
                urllib.parse.urljoin(current_url, location),
                allowed_hosts,
                label=label,
            )
            next_parsed = urllib.parse.urlparse(next_url)
            if (prev_parsed.scheme, prev_parsed.hostname, prev_parsed.port) != (
                next_parsed.scheme,
                next_parsed.hostname,
                next_parsed.port,
            ):
                for k in list(req_headers):
                    if k.lower() == "authorization":
                        req_headers.pop(k, None)
            current_url = next_url
            continue
        return resp
    raise RuntimeError(f"Too many redirects while fetching {label}.")


def _request_github_with_validated_redirects(
    url: str,
    *,
    headers: dict[str, str],
    timeout: float | tuple[float, float],
    stream: bool = False,
    max_redirects: int = 5,
) -> requests.Response:
    """Perform a GET request validating every redirect hop against _ALLOWED_URL_HOSTS."""
    return _request_with_validated_redirects(
        url,
        allowed_hosts=_ALLOWED_URL_HOSTS,
        headers=headers,
        timeout=timeout,
        stream=stream,
        max_redirects=max_redirects,
        label="GitHub resource",
    )


def _sanitize_asset_name(name: str) -> str:
    """Ensure a release asset filename is a single safe basename."""
    raw = name.strip()
    if not raw or "/" in raw or "\\" in raw:
        raise ValueError(f"Unsafe asset filename: {name!r}")
    cleaned = Path(raw).name
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"Unsafe asset filename: {name!r}")
    return cleaned


GITHUB_TOKEN_ENV = "HOME2PLAY_GITHUB_TOKEN"


_FETCH_RETRIES = 2  # extra attempts after a network error or a 5xx answer


_STALE = threading.local()  # per thread: did a GitHub call answer from the cache (offline/rate limit)?


def reset_stale_answers() -> None:
    """Start counting cached (stale) GitHub answers on this thread."""
    _STALE.used = False


def stale_answers_used() -> bool:
    """True when a GitHub call on this thread fell back to its cached answer since the reset."""
    return bool(getattr(_STALE, "used", False))


def github_cache_dir() -> Path:
    """Where GitHub API answers are kept with their ETag (re-asked with If-None-Match)."""
    return cache_dir() / "github"


def _github_cache_file(url: str) -> Path:
    return github_cache_dir() / (hashlib.sha256(url.encode("utf-8")).hexdigest()[:32] + ".json")


def _read_github_cache(url: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_github_cache_file(url).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and data.get("url") == url and isinstance(data.get("etag"), str):
        return data
    return None


def _write_github_cache(url: str, etag: str, body: Any) -> None:
    try:
        target = _github_cache_file(url)
        target.parent.mkdir(parents=True, exist_ok=True)
        with file_lock(target.parent / ".lock"):
            atomic_write_text(target, json.dumps({"url": url, "etag": etag, "body": body}))
            cutoff = time.time() - 30 * 24 * 60 * 60
            recent: list[tuple[float, Path]] = []
            for entry in target.parent.glob("*.json"):
                if entry == target:
                    continue
                try:
                    info = entry.lstat()
                    if stat.S_ISREG(info.st_mode):
                        if info.st_mtime < cutoff:
                            entry.unlink(missing_ok=True)
                        else:
                            recent.append((info.st_mtime, entry))
                except OSError as exc:
                    logging.debug("Could not prune GitHub cache entry %s: %s", entry, exc)
            for _, entry in sorted(recent, reverse=True)[199:]:
                entry.unlink(missing_ok=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        logging.debug("Could not update GitHub cache for %s: %s", url, exc)


def _fetch_json(url: str, timeout: int = 20) -> Any:
    """GET a GitHub API URL as JSON.

    Sends the cached ETag (a 304 answer costs no rate limit and returns the cached body),
    retries network errors and 5xx answers twice, uses HOME2PLAY_GITHUB_TOKEN when set, and
    falls back to the cached body when GitHub is unreachable or rate-limits us.
    """
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = env(GITHUB_TOKEN_ENV).strip()
    if token and urllib.parse.urlparse(url).hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    cached = _read_github_cache(url)
    if cached is not None:
        headers["If-None-Match"] = cached["etag"]
    last_exc: Exception | None = None
    for attempt in range(_FETCH_RETRIES + 1):
        if attempt:
            time.sleep(min(4.0, 1.0 * 2 ** (attempt - 1)))
        try:
            with _request_github_with_validated_redirects(url, headers=headers, timeout=timeout) as resp:
                status = resp.status_code if isinstance(resp.status_code, int) else 200
                if status == 304 and cached is not None:
                    try:
                        os.utime(_github_cache_file(url), None, follow_symlinks=False)
                    except OSError as exc:
                        logging.debug("Could not refresh GitHub cache timestamp for %s: %s", url, exc)
                    return cached.get("body")
                if status >= 500:
                    last_exc = requests.HTTPError(f"GitHub answered {status} for {url}")
                    continue
                if status in (403, 429) and cached is not None:
                    logging.warning("GitHub rate limit for %s; using the cached answer", url)
                    _STALE.used = True
                    return cached.get("body")
                resp.raise_for_status()
                body = resp.json()
                etag = resp.headers.get("ETag") if resp.headers else None
                if isinstance(etag, str) and etag:
                    _write_github_cache(url, etag, body)
                return body
        except (requests.ConnectionError, requests.Timeout) as exc:
            last_exc = exc
    if cached is not None:
        logging.warning("GitHub unreachable for %s (%s); using the cached answer", url, last_exc)
        _STALE.used = True
        return cached.get("body")
    assert last_exc is not None
    raise last_exc


def _fetch_latest_umu_proton_release() -> dict[str, Any]:
    latest = _fetch_json(UMU_PROTON_RELEASES_LATEST_URL)
    if isinstance(latest, dict) and not latest.get("prerelease"):
        tag = str(latest.get("tag_name", ""))
        if _parse_umu_proton_version(tag) is not None:
            return latest

    releases = _fetch_json(UMU_PROTON_RELEASES_URL)
    if not isinstance(releases, list):
        raise RuntimeError("Unexpected GitHub releases response for UMU-Proton.")
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
            continue
        tag = str(rel.get("tag_name", ""))
        if _parse_umu_proton_version(tag) is not None:
            return rel
    raise RuntimeError("No UMU-Proton release found on GitHub.")


def _find_release_asset(release: dict[str, Any], name: str) -> dict[str, Any] | None:
    assets = release.get("assets", [])
    if not isinstance(assets, list):
        return None
    for asset in assets:
        if isinstance(asset, dict) and asset.get("name") == name:
            return asset
    return None


def _extract_github_asset_sha256(asset: dict[str, Any]) -> str | None:
    raw = str(asset.get("digest") or "").strip()
    if not raw:
        return None
    if raw.lower().startswith("sha256:"):
        raw = raw.split(":", 1)[1].strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        return raw.lower()
    return None


def _find_release_checksum_asset(
    release: dict[str, Any], asset_name: str
) -> tuple[dict[str, Any], str] | None:
    assets = release.get("assets", [])
    if not isinstance(assets, list):
        return None
    candidates = [
        (f"{asset_name}.sha512sum", "sha512"),
        (f"{asset_name}.sha256sum", "sha256"),
        (f"{asset_name}.sha256", "sha256"),
        ("SHA512SUMS", "sha512"),
        ("SHA256SUMS", "sha256"),
    ]
    for target_name, algo in candidates:
        for asset in assets:
            if isinstance(asset, dict) and str(asset.get("name", "")) == target_name:
                if asset.get("browser_download_url"):
                    return asset, algo
    return None


def find_system_umu_run() -> Path | None:
    """Return a system-installed umu-run binary outside home2play's managed runtime dir, or None."""
    found = shutil.which("umu-run")
    if not found:
        return None
    candidate = Path(found)
    try:
        if candidate.resolve().is_relative_to(get_umu_dir().resolve()):
            return None
    except OSError as exc:
        logging.debug("Could not resolve system umu-run path %s: %s", candidate, exc)
    return candidate if candidate.is_file() else None


def optiscaler_downloaded() -> bool:
    """True when home2play's OptiScaler package is on disk (games use copies of it)."""
    return _has_optiscaler_dll(get_optiscaler_dir())


def _has_optiscaler_dll(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    return any(
        p.is_file() and not p.is_symlink() and p.name.lower() == "optiscaler.dll"
        for p in directory.iterdir()
    )


def _is_nonempty_file(path: Path) -> bool:
    """Return True if path exists as a regular (or symlink-resolved) non-empty file."""
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def validate_proton_integrity(proton_dir: Path) -> ProtonIntegrityReport:
    """Validate an installed Proton directory for required files and broken symlinks."""
    if proton_dir.is_symlink():
        return ProtonIntegrityReport(
            proton_dir=proton_dir,
            valid=False,
            missing_files=(),
            broken_symlinks=(),
            error="Proton directory is a symlink.",
        )
    if not proton_dir.is_dir():
        return ProtonIntegrityReport(
            proton_dir=proton_dir,
            valid=False,
            missing_files=(),
            broken_symlinks=(),
            error="Proton directory does not exist.",
        )

    missing: list[str] = []
    for rel in ("proton", "compatibilitytool.vdf", "toolmanifest.vdf"):
        if not _is_nonempty_file(proton_dir / rel):
            missing.append(rel)

    wine_candidates = ("files/bin/wine", "dist/bin/wine")
    if not any(_is_nonempty_file(proton_dir / rel) for rel in wine_candidates):
        if (proton_dir / "dist").is_dir() and not (proton_dir / "files").is_dir():
            missing.append("dist/bin/wine")
        else:
            missing.append("files/bin/wine")

    broken_symlinks: list[str] = []
    for bin_rel in ("files/bin", "dist/bin"):
        bin_dir = proton_dir / bin_rel
        if not bin_dir.is_dir():
            continue
        try:
            entries = sorted(bin_dir.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            if entry.is_symlink() and not entry.exists():
                broken_symlinks.append(f"{bin_rel}/{entry.name}")

    valid = not missing and not broken_symlinks
    errors: list[str] = []
    if missing:
        errors.append(f"Missing or empty required files: {', '.join(missing)}")
    if broken_symlinks:
        errors.append(f"Broken symlinks: {', '.join(broken_symlinks)}")
    error = "; ".join(errors) if errors else None
    return ProtonIntegrityReport(
        proton_dir=proton_dir,
        valid=valid,
        missing_files=tuple(missing),
        broken_symlinks=tuple(broken_symlinks),
        error=error,
    )


def list_installed_compat_tools() -> list[InstalledCompatTool]:
    """List all custom compatibility tools with compatibilitytool.vdf installed."""
    from .steam_paths import _read_compat_tool_id

    candidate_dirs = _all_compat_tool_dirs()

    seen_dirs: set[Path] = set()
    seen_entries: set[Path] = set()
    tools: list[InstalledCompatTool] = []

    for compat_dir in candidate_dirs:
        if not compat_dir.is_dir():
            continue
        try:
            resolved_dir = compat_dir.resolve()
        except OSError:
            resolved_dir = compat_dir
        if resolved_dir in seen_dirs:
            continue
        seen_dirs.add(resolved_dir)

        try:
            entries = list(compat_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            try:
                if not entry.is_dir():
                    continue
                resolved_entry = entry.resolve()
            except OSError:
                continue
            if resolved_entry in seen_entries:
                continue
            vdf_file = entry / "compatibilitytool.vdf"
            if not vdf_file.is_file():
                continue
            seen_entries.add(resolved_entry)
            tool_id = _read_compat_tool_id(vdf_file, entry.name)
            tools.append(
                InstalledCompatTool(
                    folder_name=entry.name,
                    tool_id=tool_id,
                    path=entry,
                    size_bytes=_dir_size_bytes(entry),
                )
            )

    tools.sort(
        key=lambda t: (
            tuple(int(n) for n in re.findall(r"\d+", t.folder_name)),
            t.folder_name.lower(),
        ),
        reverse=True,
    )
    return tools


_SYSTEM_COMPAT_TOOL_DIRS = (
    Path("/usr/share/steam/compatibilitytools.d"),
    Path("/usr/local/share/steam/compatibilitytools.d"),
)


def is_system_compat_tool(tool_path: Path) -> bool:
    """True when tool_path lives inside a system-wide compatibilitytools.d directory."""
    try:
        parent_res = tool_path.parent.resolve()
        return parent_res in {d.resolve() for d in _SYSTEM_COMPAT_TOOL_DIRS if d.exists()}
    except OSError:
        return False


def check_runtime_updates(force: bool = False) -> dict[str, Any]:
    """Check GitHub for newer umu-launcher and UMU-Proton releases (24h cache)."""
    versions = _load_versions()
    now = time.time()
    last_check = float(versions.get("last_check", 0) or 0)
    umu_path = get_umu_run_path()
    sys_umu = find_system_umu_run()
    # Same precedence as every launcher: the system umu-run wins over the managed copy.
    use_managed_umu = sys_umu is None and umu_path.is_file()
    installed_umu = (
        versions.get("umu_installed_version")
        if use_managed_umu
        else (f"system ({sys_umu.name})" if sys_umu is not None else None)
    )
    proton_dirs = list_umu_proton_dirs()
    installed_proton = umu_proton_release_name(proton_dirs[0].name) if proton_dirs else None

    def _proton_entry(latest: str | None) -> dict[str, Any]:
        newest = _parse_umu_proton_version(latest) if latest else None
        current = _parse_umu_proton_version(installed_proton) if installed_proton else None
        newer = bool(newest and current and newest > current)
        return {
            "installed": installed_proton,
            "latest": latest,
            "update_available": newer,
            "installed_path": str(proton_dirs[0]) if proton_dirs else None,
        }

    if not force and last_check > 0 and (now - last_check) < UPDATE_CACHE_TTL_SECONDS:
        latest_umu = versions.get("umu_latest_version")
        latest_proton = versions.get("umu_proton_latest_version")
        return {
            "checked_at": last_check,
            "from_cache": True,
            "umu": {
                "installed": installed_umu,
                "latest": latest_umu,
                "update_available": bool(use_managed_umu and latest_umu and installed_umu != latest_umu),
                "installed_path": str(sys_umu) if sys_umu else (str(umu_path) if umu_path.is_file() else None),
            },
            "umu_proton": _proton_entry(latest_proton),
        }

    umu_release = _fetch_json(UMU_RELEASES_LATEST_URL)
    latest_umu = str(umu_release.get("tag_name", "")).strip() or None
    proton_release = _fetch_latest_umu_proton_release()
    latest_proton = str(proton_release.get("tag_name", "")).strip() or None

    def _set_checked(v: dict[str, Any]) -> None:
        v["last_check"] = now
        if latest_umu:
            v["umu_latest_version"] = latest_umu
        if latest_proton:
            v["umu_proton_latest_version"] = latest_proton

    _update_versions(_set_checked)

    return {
        "checked_at": now,
        "from_cache": False,
        "umu": {
            "installed": installed_umu,
            "latest": latest_umu,
            "update_available": bool(use_managed_umu and latest_umu and installed_umu != latest_umu),
            "installed_path": str(sys_umu) if sys_umu else (str(umu_path) if umu_path.is_file() else None),
        },
        "umu_proton": _proton_entry(latest_proton),
    }


def is_steamrt4_valid() -> bool:
    """Read-only check whether ~/.local/share/umu/steamrt4 holds the expected runtime files."""
    steamrt4_dir = get_steamrt4_dir()
    if steamrt4_dir.is_symlink():
        return False
    if not steamrt4_dir.is_dir():
        return True
    manifest = steamrt4_dir / "toolmanifest.vdf"
    mtree = steamrt4_dir / "mtree.txt.gz"
    return manifest.is_file() and not manifest.is_symlink() and mtree.is_file() and not mtree.is_symlink()


def validate_steamrt4_integrity() -> bool:
    """Remove broken/partial ~/.local/share/umu/steamrt4 directory if required files are missing."""
    steamrt4_dir = get_steamrt4_dir()
    if steamrt4_dir.is_symlink():
        return False
    if not steamrt4_dir.is_dir():
        return True
    if not is_steamrt4_valid():
        shutil.rmtree(steamrt4_dir, ignore_errors=True)
        return False
    return True

