"""Export and import the user's settings as one ZIP, to move home2play to another computer.

Only an explicit allowlist travels: the settings file (a fixed set of keys), the library registry,
the external launch presets and small custom covers. Keys, certificates, paired LAN devices, the
SteamGridDB key, logs, caches, runtimes, journals, locks and saves are never read. The ZIP may come
from someone else, so the import validates every member before it writes anything.
"""

from __future__ import annotations

import json
import os
import re
import stat
import tempfile
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __app_name__, __version__
from .fsutil import atomic_write_bytes
from .save_sync_repo import _open_revision_zip

FORMAT_VERSION = 1
MANIFEST = "manifest.json"
SETTINGS = "home2play.conf"
LIBRARIES = "libraries.json"
PRESETS = "external_launch_presets.json"
COVERS = "covers/"

# QSettings keys that travel (exact names or "prefix/"); machine-bound ones (steam/, onboarding/,
# steam_sandbox/) stay out.
_SETTINGS_KEYS = frozenset({"theme", "language"})
_SETTINGS_PREFIXES = (
    "install/", "library/", "scan_folders/", "last_launch_opts/", "external_launch_presets/",
    "save_sync/", "saves/", "safety/", "updates/",
)
# Settings that hold one folder: reported when it is missing on this computer.
_FOLDER_KEYS = ("save_sync/folder", "saves/ludusavi_folder")

_COVER_RE = re.compile(r"covers/[0-9]{1,10}p\.(jpg|jpeg|png|webp)")
_COVER_MAGIC = {
    "jpg": (b"\xff\xd8",), "jpeg": (b"\xff\xd8",), "png": (b"\x89PNG\r\n\x1a\n",), "webp": (b"RIFF",),
}
_MAX_MANIFEST = 64 * 1024
_MAX_SETTINGS = 1024 * 1024
_MAX_JSON = 4 * 1024 * 1024
_MAX_COVER = 2 * 1024 * 1024
_MAX_COVERS_TOTAL = 40 * 1024 * 1024
_MAX_TOTAL = 64 * 1024 * 1024
_MAX_MEMBERS = 5000
_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
_OPTION_ITEMS = 20
_OPTION_CHARS = 200


class SettingsTransferError(Exception):
    """A refused export/import; `code` selects the translated message (the UI maps it)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class ImportPreview:
    app_version: str = ""
    created_at: str = ""
    source_home: str = ""
    home_changed: bool = False
    settings_keys: int = 0
    libraries: list[str] = field(default_factory=list)
    has_presets: bool = False
    covers: int = 0
    missing_paths: list[str] = field(default_factory=list)
    launch_options: list[str] = field(default_factory=list)  # free-text options, truncated
    launch_more: int = 0  # how many more than the ones listed
    safety_off: list[str] = field(default_factory=list)  # safety/* settings the file turns off


@dataclass
class ImportResult:
    preview: ImportPreview
    backup: Path


@dataclass
class _Bundle:
    preview: ImportPreview
    settings: dict[str, Any]
    libraries: dict[str, Any] | None
    presets: dict[str, Any] | None
    covers: dict[str, bytes]


def _key_allowed(key: str) -> bool:
    return len(key) <= 200 and (key in _SETTINGS_KEYS or key.startswith(_SETTINGS_PREFIXES))


def _read_limited(path: Path, limit: int) -> bytes | None:
    """The file's bytes, or None when it is missing, not a regular file or too big."""
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            return None
        return path.read_bytes()
    except OSError:
        return None


def _read_current(path: Path, limit: int) -> bytes | None:
    """This computer's file: None when absent, an error when it exists but cannot be used."""
    if not os.path.lexists(path):
        return None
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
            raise SettingsTransferError("bad_content", path.name)
        return path.read_bytes()
    except OSError as exc:
        raise SettingsTransferError("bad_content", f"{path.name}: {exc}") from exc


def _read_ini(data: bytes) -> dict[str, Any]:
    from PySide6.QtCore import QSettings

    if b"\0" in data:
        raise SettingsTransferError("bad_content", SETTINGS)
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SettingsTransferError("bad_content", SETTINGS) from exc
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / SETTINGS
        path.write_bytes(data)
        settings = QSettings(str(path), QSettings.Format.IniFormat)
        if settings.status() != QSettings.Status.NoError:
            raise SettingsTransferError("bad_content", SETTINGS)
        return {key: settings.value(key) for key in settings.allKeys()}


def _write_ini(values: dict[str, Any]) -> bytes:
    from PySide6.QtCore import QSettings

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / SETTINGS
        settings = QSettings(str(path), QSettings.Format.IniFormat)
        for key, value in values.items():
            settings.setValue(key, value)
        settings.sync()
        del settings
        return path.read_bytes() if path.exists() else b""


def _json_dict(data: bytes, name: str) -> dict[str, Any]:
    try:
        value = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise SettingsTransferError("bad_content", name) from exc
    if not isinstance(value, dict):
        raise SettingsTransferError("bad_content", name)
    return value


def _swap_str(text: str, old: str, new: str) -> str:
    """Replace the old home prefix in a path, a "lib:<path>"/"standalone:<path>" key or JSON text of paths."""
    if text == old or text.startswith(old + "/"):
        return new + text[len(old):]
    for prefix in ("lib:", "standalone:"):
        if text.startswith(prefix):
            return prefix + _swap_str(text[len(prefix):], old, new)
    if text[:1] in ("[", "{"):
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            return text
        swapped = _swap_json(data, old, new)
        if swapped != data:
            return json.dumps(swapped, separators=(",", ":"), ensure_ascii=False)
    return text


def _swap_json(value: Any, old: str, new: str) -> Any:
    if isinstance(value, str):
        return _swap_str(value, old, new)
    if isinstance(value, list):
        return [_swap_json(item, old, new) for item in value]
    if isinstance(value, dict):
        return {_swap_str(str(k), old, new): _swap_json(v, old, new) for k, v in value.items()}
    return value


def _home_swap(source_home: str) -> tuple[str, str] | None:
    """(old, new) when the exporting user's home differs from this one."""
    old = source_home.rstrip("/")
    new = str(Path.home()).rstrip("/")
    if not old.startswith("/") or not old or old == new:
        return None
    return old, new


# --- export ---------------------------------------------------------------------------------


def _registry_file() -> Path:
    from . import library

    return library.registry_path()


def _presets_file() -> Path:
    from . import external_actions

    return external_actions._PRESETS_FALLBACK_FILE


def _collect_members() -> dict[str, bytes]:
    """What goes into the ZIP, read from this computer's files (members that do not exist are skipped)."""
    from .app_paths import settings_file
    from .library_art import covers_dir

    members: dict[str, bytes] = {}
    ini = _read_current(settings_file(), _MAX_SETTINGS)  # refuses when it exists but cannot be read
    if ini is not None:
        kept = {k: v for k, v in _read_ini(ini).items() if _key_allowed(k)}
        members[SETTINGS] = _write_ini(kept)
    for name, path in ((LIBRARIES, _registry_file()), (PRESETS, _presets_file())):
        raw = _read_limited(path, _MAX_JSON)
        if raw is None:
            continue
        try:
            data = _json_dict(raw, name)  # never ship a file the import would refuse
        except SettingsTransferError:
            continue
        if name != LIBRARIES or isinstance(data.get("libraries"), dict):
            members[name] = raw
    folder = covers_dir()
    total = 0
    try:
        covers = sorted(folder.iterdir()) if folder.is_dir() and not folder.is_symlink() else []
    except OSError:
        covers = []
    for cover in covers:
        name = COVERS + cover.name
        if not _COVER_RE.fullmatch(name) or len(members) >= _MAX_MEMBERS - 1:  # the manifest is added on export
            continue
        raw = _read_limited(cover, _MAX_COVER)
        if raw is None or total + len(raw) > _MAX_COVERS_TOTAL or not _cover_ok(name, raw):
            continue
        total += len(raw)
        members[name] = raw
    return members


def export_settings(dest_zip: Path) -> list[str]:
    """Write the settings bundle to dest_zip (mode 600); returns the member names."""
    members = _collect_members()
    manifest = {
        "format": FORMAT_VERSION,
        "app": __app_name__,
        "app_version": __version__,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "home": str(Path.home()),
    }
    dest_zip.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest_zip.name}.", suffix=".tmp", dir=dest_zip.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream, zipfile.ZipFile(stream, "w") as zf:
            zf.writestr(MANIFEST, json.dumps(manifest, indent=2), zipfile.ZIP_DEFLATED)
            for name, raw in members.items():
                zf.writestr(name, raw, zipfile.ZIP_STORED if name.startswith(COVERS) else zipfile.ZIP_DEFLATED)
        os.chmod(tmp, 0o600)
        os.replace(tmp, dest_zip)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return list(members)


# --- import ---------------------------------------------------------------------------------


def _cover_ok(name: str, raw: bytes) -> bool:
    ext = name.rsplit(".", 1)[1]
    magic = _COVER_MAGIC[ext]
    return any(raw.startswith(m) for m in magic) and (ext != "webp" or raw[8:12] == b"WEBP")


def _check_entry(info: zipfile.ZipInfo) -> int:
    """Refuse anything but a plain allowlisted file; returns its size limit."""
    name = info.filename
    if name == MANIFEST:
        limit = _MAX_MANIFEST
    elif name == SETTINGS:
        limit = _MAX_SETTINGS
    elif name in (LIBRARIES, PRESETS):
        limit = _MAX_JSON
    elif _COVER_RE.fullmatch(name):
        limit = _MAX_COVER
    else:
        raise SettingsTransferError("unsafe_entry", name[:80])
    kind = stat.S_IFMT(info.external_attr >> 16)  # 0 when the writer set no file type
    if info.is_dir() or (kind and kind != stat.S_IFREG) or info.flag_bits & 0x1:
        raise SettingsTransferError("unsafe_entry", name)
    if info.compress_type not in _METHODS:
        raise SettingsTransferError("unsafe_entry", name)
    if info.file_size > limit:
        raise SettingsTransferError("too_large", name)
    return limit


def _read_members(src_zip: Path) -> dict[str, bytes]:
    try:
        if src_zip.is_symlink() or not src_zip.is_file():
            raise SettingsTransferError("bad_zip")
        with _open_revision_zip(src_zip) as zf:
            infos = zf.infolist()
            if len(infos) > _MAX_MEMBERS:
                raise SettingsTransferError("too_large", "entries")
            if any(count > 1 for count in Counter(i.filename for i in infos).values()):
                raise SettingsTransferError("unsafe_entry", "duplicate")
            limits = {info.filename: _check_entry(info) for info in infos}
            if sum(i.file_size for i in infos) > _MAX_TOTAL:
                raise SettingsTransferError("too_large", "total")
            out: dict[str, bytes] = {}
            total = covers = 0
            for info in infos:
                with zf.open(info) as stream:
                    raw = stream.read(limits[info.filename] + 1)  # the header size may lie
                if len(raw) > limits[info.filename]:
                    raise SettingsTransferError("too_large", info.filename)
                total += len(raw)
                covers += len(raw) if info.filename.startswith(COVERS) else 0
                if total > _MAX_TOTAL or covers > _MAX_COVERS_TOTAL:
                    raise SettingsTransferError("too_large", "total")
                out[info.filename] = raw
            return out
    except SettingsTransferError:
        raise
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError, EOFError, RuntimeError, NotImplementedError) as exc:
        raise SettingsTransferError("bad_zip", str(exc)[:120]) from exc


def _missing(paths: list[str]) -> list[str]:
    return sorted({p for p in paths if p.startswith("/") and not os.path.exists(p)})


def _load_bundle(src_zip: Path) -> _Bundle:
    members = _read_members(src_zip)
    if MANIFEST not in members:
        raise SettingsTransferError("bad_format", "manifest")
    manifest = _json_dict(members[MANIFEST], MANIFEST)
    fmt = manifest.get("format")
    if manifest.get("app") != __app_name__ or not isinstance(fmt, int) or isinstance(fmt, bool) or fmt < 1:
        raise SettingsTransferError("bad_format", "manifest")
    if fmt > FORMAT_VERSION:
        raise SettingsTransferError("too_new", str(manifest.get("app_version", "")))
    preview = ImportPreview(
        app_version=str(manifest.get("app_version", ""))[:40],
        created_at=str(manifest.get("created_at", ""))[:40],
        source_home=str(manifest.get("home", ""))[:300],
    )
    swap = _home_swap(preview.source_home)
    preview.home_changed = swap is not None

    def fix(value: Any) -> Any:
        return _swap_json(value, *swap) if swap else value

    settings: dict[str, Any] = {}
    if SETTINGS in members:
        settings = {k: fix(v) for k, v in _read_ini(members[SETTINGS]).items() if _key_allowed(k)}
    preview.settings_keys = len(settings)
    libraries = presets = None
    paths = [str(settings[k]) for k in _FOLDER_KEYS if isinstance(settings.get(k), str)]
    install = settings.get("install/library")
    if isinstance(install, str) and install.startswith("lib:"):
        paths.append(install[4:])
    if LIBRARIES in members:
        libraries = _json_dict(members[LIBRARIES], LIBRARIES)
        entries = libraries.get("libraries")
        if not isinstance(entries, dict) or not all(isinstance(v, dict) for v in entries.values()):
            raise SettingsTransferError("bad_content", LIBRARIES)
        libraries = fix(libraries)
        roots = [str(v.get("root", "")) for v in libraries["libraries"].values()]
        preview.libraries = [r for r in roots if r]
        paths += preview.libraries
    if PRESETS in members:
        presets = fix(_json_dict(members[PRESETS], PRESETS))
        preview.has_presets = True
    covers = {n: raw for n, raw in members.items() if n.startswith(COVERS)}
    if not all(_cover_ok(n, raw) for n, raw in covers.items()):
        raise SettingsTransferError("bad_content", "covers")
    preview.covers = len(covers)
    preview.missing_paths = _missing(paths)
    texts = [_option_text(v) for k, v in settings.items() if k.startswith("external_launch_presets/")]
    texts += [_option_text(v) for v in (presets or {}).values()]
    texts = [t for t in texts if t.strip()]
    preview.launch_options = [
        t[:_OPTION_CHARS] + ("…" if len(t) > _OPTION_CHARS else "") for t in texts[:_OPTION_ITEMS]
    ]
    preview.launch_more = max(0, len(texts) - _OPTION_ITEMS)
    preview.safety_off = sorted(
        k for k, v in settings.items()
        if k.startswith("safety/") and str(v).strip().lower() in ("false", "0", "off", "no")
    )
    return _Bundle(preview, settings, libraries, presets, covers)


def _option_text(value: Any) -> str:
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def preview_import(src_zip: Path) -> ImportPreview:
    """Validate the ZIP and list what an import would bring (nothing is written)."""
    return _load_bundle(src_zip).preview


def _merged_registry(current: dict[str, Any], imported: dict[str, Any]) -> dict[str, Any]:
    """This computer's libraries plus the imported ones it does not know (by id or by root)."""
    have = current.get("libraries")
    libs: dict[str, Any] = dict(have) if isinstance(have, dict) else {}
    roots = {str(v.get("root")) for v in libs.values() if isinstance(v, dict)}
    for lid, entry in imported["libraries"].items():
        if lid not in libs and str(entry.get("root")) not in roots:
            libs[lid] = entry
            roots.add(str(entry.get("root")))
    return {"schema": 1, "libraries": libs}


def import_settings(src_zip: Path) -> ImportResult:
    """Import a bundle after saving the current settings to state_dir()/settings-backup-<date>.zip.

    The app must restart afterwards. Refused while another window is open or an operation is pending.
    Everything is read, validated and built before the first write.
    """
    from . import library
    from .app_paths import settings_file, state_dir
    from .library_art import covers_dir

    bundle = _load_bundle(src_zip)
    if library._another_window_open():
        raise SettingsTransferError("busy_window")
    if library._operations_pending():
        raise SettingsTransferError("busy_ops")
    covers = covers_dir()
    if covers.is_symlink():
        raise SettingsTransferError("write_failed", f"{covers} is a symlink")
    writes = _build_writes(bundle, settings_file(), covers)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = state_dir() / f"settings-backup-{stamp}.zip"
    try:
        backup.parent.mkdir(parents=True, exist_ok=True)
        export_settings(backup)  # fails when the current settings cannot be read
        for path, raw in writes:
            atomic_write_bytes(path, raw, mode=0o600)
    except OSError as exc:
        raise SettingsTransferError("write_failed", f"{exc}\n{backup}") from exc
    return ImportResult(bundle.preview, backup)


def _build_writes(bundle: _Bundle, conf: Path, covers: Path) -> list[tuple[Path, bytes]]:
    """Every file the import writes, as final bytes (settings last); reads this computer's files strictly."""
    writes = [(covers / name.removeprefix(COVERS), raw) for name, raw in bundle.covers.items()]
    if bundle.libraries is not None:
        path = _registry_file()
        current = _read_current(path, _MAX_JSON)
        merged = _merged_registry(_json_dict(current, LIBRARIES) if current is not None else {}, bundle.libraries)
        writes.append((path, (json.dumps(merged, indent=2, ensure_ascii=False) + "\n").encode()))
    if bundle.presets is not None:
        text = json.dumps(bundle.presets, indent=2, ensure_ascii=False) + "\n"
        writes.append((_presets_file(), text.encode()))
    current = _read_current(conf, _MAX_SETTINGS)
    old = _read_ini(current) if current is not None else {}
    if bundle.settings:
        # Keys of the bundle's kinds are replaced as a whole; machine-bound keys stay as they are.
        values = {k: v for k, v in old.items() if not _key_allowed(k)}
        writes.append((conf, _write_ini({**values, **bundle.settings})))
    return writes
