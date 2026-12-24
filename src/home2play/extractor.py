"""Archive extraction and Windows setup.exe runner via Proton."""

from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, SSLError, Timeout

from . import library, runtime_manager
from .app_paths import data_dir
from .fsutil import (
    SleepInhibitor,
    _safe_chmod,
    atomic_copy_file,
    clean_child_env,
    copy_dir_no_symlinks,
    move_dir_safely,
    unique_dir,
)
from .i18n import tr
from .operations import extraction_workspace
from .scanner import clean_game_name
from .steam_paths import find_proton_binary, find_steam_root

ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tgz",
    ".tar.xz",
    ".txz",
    ".tar.zst",
    ".tar.bz2",
    ".tar",
    ".part1.rar",
    ".7z.001",
    ".zip.001",
    ".rar.001",
    ".001",
    ".zip",
    ".rar",
    ".7z",
)


class InsufficientSpaceError(RuntimeError):
    """Raised when the target filesystem lacks enough free space."""

    def __init__(self, target_path: Path, required_bytes: int, available_bytes: int) -> None:
        self.target_path = target_path
        self.required_bytes = required_bytes
        self.available_bytes = available_bytes
        req_mb = required_bytes / (1024 * 1024)
        avail_mb = available_bytes / (1024 * 1024)
        super().__init__(
            f"Insufficient disk space at {target_path}: "
            f"need {req_mb:.1f} MiB, only {avail_mb:.1f} MiB available."
        )


def check_disk_space(
    target_dir: Path,
    required_bytes: int,
    safety_margin: float = 1.1,
) -> tuple[int, int]:
    """Verify free space on target_dir's filesystem and return (required, available) bytes."""
    probe = target_dir
    while not probe.exists():
        parent = probe.parent
        if parent == probe:
            break
        probe = parent
    usage = shutil.disk_usage(probe)
    needed = int(required_bytes * safety_margin) if required_bytes > 0 else 0
    if usage.free < needed:
        raise InsufficientSpaceError(target_dir, needed, usage.free)
    return (needed, usage.free)




def is_archive(path: Path) -> bool:
    """Return True if path has a supported archive extension."""
    low = path.name.lower()
    return any(low.endswith(ext) for ext in ARCHIVE_SUFFIXES)


def suggest_target_name(source: Path) -> str:
    """Derive a clean destination folder name from an archive or installer file."""
    name = source.name
    for ext in ARCHIVE_SUFFIXES:
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
            break
    else:
        name = source.stem
    return clean_game_name(name)


def sanitize_folder_name(name: str) -> str:
    """Ensure folder_name is a single safe directory name without path traversal or control chars."""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise ValueError(f"Invalid folder name (control characters): {name!r}")
    cleaned = name.strip().strip("/\\")
    if not cleaned or cleaned in (".", "..") or "/" in cleaned or "\\" in cleaned:
        raise ValueError(f"Invalid folder name: {name!r}")
    return cleaned


def _find_7z_bin() -> str | None:
    """Return the first available 7-Zip CLI binary (7z, 7zz, or 7za)."""
    return shutil.which("7z") or shutil.which("7zz") or shutil.which("7za")


_MAX_ARCHIVE_ENTRIES = 50_000
_MAX_7Z_LISTING_BYTES = 128 * 1024 * 1024
_MAX_7Z_LISTING_LINES = 2_000_000
_MAX_7Z_LINE_BYTES = 64 * 1024
# Zip-bomb guard: the declared uncompressed size may be at most this many times the size of
# the archive (all its parts). Game data compresses far less; bombs go well past 1000x.
MAX_COMPRESSION_RATIO = 100
_MIN_SIZE_BUDGET = 256 * 1024 * 1024
# Fixed limits (bytes) instead of the ratio; None = derive from the archive. Tests override these.
_MAX_ARCHIVE_FILE_BYTES: int | None = None
_MAX_ARCHIVE_TOTAL_BYTES: int | None = None
_SPLIT_PART_RE = re.compile(r"^(?P<base>.+?)(?:\.part\d+\.rar|\.(?:7z|zip|rar)\.\d{3}|\.\d{3})$", re.IGNORECASE)


def archive_parts(archive: Path) -> list[Path]:
    """All volumes of a split archive (game.part1.rar, game.7z.001, ...), or just the archive."""
    m = _SPLIT_PART_RE.match(archive.name)
    if not m:
        return [archive]
    base = m.group("base")
    low = archive.name.lower()
    if re.search(r"\.part\d+\.rar$", low):
        pattern = re.compile(re.escape(base) + r"\.part\d+\.rar$", re.IGNORECASE)
    else:
        suffix = re.search(r"((?:\.(?:7z|zip|rar))?)\.\d{3}$", archive.name, re.IGNORECASE)
        ext = suffix.group(1) if suffix else ""
        pattern = re.compile(re.escape(base + ext) + r"\.\d{3}$", re.IGNORECASE)
    parts = sorted(p for p in archive.parent.iterdir() if p.is_file() and not p.is_symlink() and pattern.match(p.name))
    return parts or [archive]


def archive_set_size(archive: Path) -> int:
    """Total size of an archive and all of its split volumes."""
    return sum(p.stat().st_size for p in archive_parts(archive))


def _archive_limits(archive: Path) -> tuple[int, int]:
    """(per-file limit, total limit) for the uncompressed contents of archive."""
    ratio_budget = max(archive_set_size(archive) * MAX_COMPRESSION_RATIO, _MIN_SIZE_BUDGET)
    total = _MAX_ARCHIVE_TOTAL_BYTES if _MAX_ARCHIVE_TOTAL_BYTES is not None else ratio_budget
    per_file = _MAX_ARCHIVE_FILE_BYTES if _MAX_ARCHIVE_FILE_BYTES is not None else total
    return per_file, total


def _too_big_error(total: int) -> RuntimeError:
    return RuntimeError(
        "Archive exceeds maximum allowed total uncompressed size "
        f"({total / (1024 ** 3):.1f} GiB declared; more than {MAX_COMPRESSION_RATIO}x the archive size)."
    )
_TAR_SUFFIXES = (".tar.gz", ".tgz", ".tar.xz", ".txz", ".tar.zst", ".tar.bz2", ".tar")


def _extract_zip_safe(
    archive: Path,
    dest_dir: Path,
    on_progress: Callable[[int, str], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
) -> None:
    """Extract a .zip archive using Python zipfile with strict path-traversal and size limits."""
    dest_resolved = dest_dir.resolve()
    total_written = 0
    max_file, max_total = _archive_limits(archive)
    with zipfile.ZipFile(archive, "r") as zf:
        infos = zf.infolist()
        if len(infos) > _MAX_ARCHIVE_ENTRIES:
            raise RuntimeError("Archive exceeds maximum allowed entry count.")
        declared = sum(max(0, info.file_size) for info in infos)
        if declared > max_total:
            raise _too_big_error(declared)
        total_entries = max(len(infos), 1)
        for idx, info in enumerate(infos):
            if cancel_flag and cancel_flag():
                raise RuntimeError("Extraction cancelled by user.")
            member_name = info.filename.replace("\\", "/")
            if not member_name:
                continue
            member_path = Path(member_name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise RuntimeError(f"Unsafe archive member path: {info.filename}")
            if stat.S_ISLNK(info.external_attr >> 16):
                continue
            raw_target = dest_resolved / member_path
            if raw_target.is_symlink():
                raw_target.unlink()
            target_path = raw_target.resolve()
            if target_path != dest_resolved and dest_resolved not in target_path.parents:
                raise RuntimeError(f"Archive member escapes destination: {info.filename}")
            if info.is_dir():
                if target_path.is_symlink():
                    raise RuntimeError(f"Unsafe symlink at destination directory: {info.filename}")
                target_path.mkdir(parents=True, exist_ok=True)
            else:
                if info.file_size > max_file:
                    raise RuntimeError(f"Archive member exceeds maximum allowed size: {info.filename}")
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if target_path.is_symlink():
                    target_path.unlink()
                file_written = 0
                with zf.open(info, "r") as src, open(target_path, "wb") as dst:
                    while True:
                        if cancel_flag and cancel_flag():
                            raise RuntimeError("Extraction cancelled by user.")
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        file_written += len(chunk)
                        total_written += len(chunk)
                        if file_written > max_file or file_written > info.file_size:
                            raise RuntimeError(
                                f"Archive member exceeds maximum allowed size: {info.filename}"
                            )
                        if total_written > max_total:
                            raise _too_big_error(total_written)
                        dst.write(chunk)
                mode = info.external_attr >> 16
                if info.create_system == 3 and mode & 0o111:
                    _safe_chmod(target_path, (target_path.stat().st_mode & 0o666) | (mode & 0o111))
            if on_progress:
                pct = min(95, 10 + int(((idx + 1) * 85) / total_entries))
                on_progress(pct, f"Extracting {archive.name}...")


def _is_tar_archive(name_lower: str) -> bool:
    return any(name_lower.endswith(ext) for ext in _TAR_SUFFIXES)


def _extract_tar_safe(
    archive: Path,
    dest_dir: Path,
    on_progress: Callable[[int, str], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
) -> None:
    """Extract a tar archive streamingly with size/count limits, skipping symlinks/hardlinks/specials."""
    dest_resolved = dest_dir.resolve()
    total_bytes = 0
    max_file, max_total = _archive_limits(archive)
    has_data_filter = hasattr(tarfile, "data_filter")
    with tarfile.open(archive, "r:*") as tf:
        for idx, member in enumerate(tf):
            if cancel_flag and cancel_flag():
                raise RuntimeError("Extraction cancelled by user.")
            if idx >= _MAX_ARCHIVE_ENTRIES:
                raise RuntimeError("Archive exceeds maximum allowed entry count.")
            norm_name = member.name.replace("\\", "/")
            member_path = PurePosixPath(norm_name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise RuntimeError(f"Unsafe archive member path: {member.name}")
            target_path = (dest_resolved / member.name).resolve()
            if target_path != dest_resolved and dest_resolved not in target_path.parents:
                raise RuntimeError(f"Archive member escapes destination: {member.name}")
            if (
                member.issym()
                or member.islnk()
                or member.isdev()
                or member.isfifo()
                or member.ischr()
                or member.isblk()
            ):
                continue
            if member.isfile():
                if member.size > max_file:
                    raise RuntimeError(f"Archive member exceeds maximum allowed size: {member.name}")
                total_bytes += max(0, int(member.size))
                if total_bytes > max_total:
                    raise _too_big_error(total_bytes)
            if has_data_filter:
                tf.extract(member, dest_dir, filter="data")
            else:
                tf.extract(member, dest_dir)
            if on_progress and (idx % 50 == 0):
                on_progress(50, f"Extracting {archive.name}...")

        if on_progress:
            on_progress(95, f"Extracting {archive.name}...")


def _check_unsafe_member_path(raw_path: str) -> None:
    norm = raw_path.replace("\\", "/").strip()
    if not norm:
        return
    p = PurePosixPath(norm)
    if p.is_absolute() or (len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha()) or ".." in p.parts:
        raise RuntimeError(f"Unsafe archive member path: {raw_path}")


def _precheck_7z_archive(seven_z_bin: str, archive: Path) -> int:
    """List .7z/.rar archive via 7z l -slt and abort if symlinks or traversal paths are present."""
    max_file, max_total = _archive_limits(archive)
    deadline = time.monotonic() + 60
    listing_bytes = 0
    listing_lines = 0
    line_bytes = 0
    in_entries = False
    after_path = False
    entry_count = 0
    total_bytes = 0
    detail = ""
    diagnostics = ""

    def check_output(chunk: bytes) -> None:
        nonlocal listing_bytes, listing_lines, line_bytes
        listing_bytes += len(chunk)
        parts = chunk.split(b"\n")
        listing_lines += len(parts) - 1
        longest = max(line_bytes + len(parts[0]), max(map(len, parts[1:]), default=0))
        line_bytes = len(parts[-1]) if len(parts) > 1 else longest
        if (
            listing_bytes > _MAX_7Z_LISTING_BYTES
            or listing_lines > _MAX_7Z_LISTING_LINES
            or longest > _MAX_7Z_LINE_BYTES
        ):
            raise RuntimeError(tr("archive.listing_limit", name=archive.name))

    def inspect_line(raw_line: str) -> None:
        nonlocal in_entries, after_path, entry_count, total_bytes, detail, diagnostics
        detail = raw_line.strip()[:300]
        if len(diagnostics) < 300 and re.search(r"\berror\b|\bcan ?not open\b", detail, re.IGNORECASE):
            diagnostics = "\n".join(filter(None, (diagnostics, detail)))[:300]
        if not in_entries:
            if raw_line.strip().startswith("----------"):
                in_entries = True
            return
        if not raw_line.strip():
            after_path = False
            return
        if "=" not in raw_line:
            if after_path:
                raise RuntimeError(f"Malformed 7z listing entry in {archive.name}")
            return
        key, _, val = raw_line.partition("=")
        key_low = key.strip().lower()
        val_str = val.strip()
        after_path = key_low == "path"
        if key_low == "path":
            entry_count += 1
            if entry_count > _MAX_ARCHIVE_ENTRIES:
                raise RuntimeError(tr("archive.entry_limit"))
            _check_unsafe_member_path(val_str)
        elif key_low == "size" and val_str.isdigit():
            size = int(val_str)
            if size > max_file:
                raise RuntimeError(tr("archive.member_size_limit", size=size))
            total_bytes += size
            if total_bytes > max_total:
                raise _too_big_error(total_bytes)
        elif key_low in ("symbolic link", "hard link") and val_str:
            raise RuntimeError(tr("archive.unsafe_link", name=archive.name, target=val_str))
        elif key_low == "mode" and val_str.startswith("l"):
            raise RuntimeError(tr("archive.unsafe_symlink", name=archive.name))
        elif key_low == "attributes":
            tokens = val_str.split()
            if any(
                ("L" in tok and not tok.startswith("l")) or (len(tok) == 10 and tok.startswith("l"))
                for tok in tokens
            ):
                raise RuntimeError(tr("archive.unsafe_symlink_attribute", name=archive.name))
    proc = subprocess.Popen(
        [seven_z_bin, "l", "-slt", "-p-", "--", str(archive)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    rc = runtime_manager.drain_stream_lines(
        proc, lambda: time.monotonic() >= deadline, inspect_line,
        tr("archive.inspection_timeout", name=archive.name), on_chunk=check_output,
    )
    if rc != 0:
        raise RuntimeError(tr("archive.inspection_failed", name=archive.name, code=rc, detail=diagnostics or detail))
    return total_bytes


def _raise_walk_error(err: OSError) -> None:
    raise err


def _remove_empty_tree(root: Path) -> None:
    """Remove directories under root bottom-up only if every file has been moved out."""
    for current, _dirs, files in os.walk(root, topdown=False, followlinks=False, onerror=_raise_walk_error):
        if files:
            raise OSError(f"Refusing to remove non-empty directory after merge: {current}")
        Path(current).rmdir()


def _merge_staging_dir(stage_dir: Path, dest_dir: Path) -> None:
    """Move files/directories from stage_dir into dest_dir without following symlinks."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_resolved = dest_dir.resolve()
    for root_s, dirs_s, files_s in os.walk(stage_dir, followlinks=False, onerror=_raise_walk_error):
        rel = Path(root_s).relative_to(stage_dir)
        target_sub = dest_dir / rel
        if target_sub.is_symlink():
            target_sub.unlink()
        target_sub.mkdir(parents=True, exist_ok=True)
        if not target_sub.resolve().is_relative_to(dest_resolved):
            raise RuntimeError(f"Destination escapes target folder: {target_sub}")
        dirs_s[:] = [d for d in dirs_s if not (Path(root_s) / d).is_symlink()]
        for fname in files_s:
            src_f = Path(root_s) / fname
            if src_f.is_symlink():
                continue
            dst_f = target_sub / fname
            _move_file_replace(src_f, dst_f)


_SUPPORTED_GAME_ARCHIVE_EXTS = (".zip", ".7z")
_ARCHIVE_FREE_MARGIN_BYTES = 256 * 1024 * 1024


def is_supported_game_archive(path: Path) -> bool:
    """Return True for single-file .zip and .7z archives supported directly in Add."""
    if not path.is_file() or path.is_symlink():
        return False
    low = path.name.lower()
    return low.endswith(_SUPPORTED_GAME_ARCHIVE_EXTS)


def _estimate_archive_uncompressed_bytes(archive: Path) -> int:
    low = archive.name.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            return sum(max(0, info.file_size) for info in zf.infolist())
    if low.endswith(".7z"):
        seven_z = _find_7z_bin()
        if not seven_z:
            raise RuntimeError(
                "No 7-Zip extraction tool found (tried 7z, 7zz, 7za). Install 7zip/p7zip to extract .7z archives."
            )
        return _precheck_7z_archive(seven_z, archive)
    raise RuntimeError(f"Unsupported archive: {archive.name}")


def extract_game_archive(
    archive: Path,
    dest_root: Path,
    folder_name: str,
    *,
    on_progress: Callable[[int, str], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
) -> Path:
    """Safely extract a .zip or .7z game archive into dest_root/<folder_name> with disk-space checks."""
    if not is_supported_game_archive(archive):
        raise RuntimeError(tr("install.archive_extract_first"))
    if cancel_flag is not None and cancel_flag():
        raise RuntimeError(tr("install.cancelled"))
    dest_root.mkdir(parents=True, exist_ok=True)
    needed = _estimate_archive_uncompressed_bytes(archive)
    free = shutil.disk_usage(dest_root).free
    if free < needed + _ARCHIVE_FREE_MARGIN_BYTES:
        raise RuntimeError(tr("install.archive_no_space", name=archive.name))
    target_dir = dest_root / sanitize_folder_name(folder_name or archive.stem)
    if target_dir.is_symlink():
        raise RuntimeError(f"Destination folder cannot be a symlink: {target_dir}")
    if target_dir.exists() and (not target_dir.is_dir() or any(target_dir.iterdir())):
        target_dir = unique_dir(target_dir)
    if on_progress is not None:
        on_progress(15, tr("install.archive_extracting", name=archive.name))
    with SleepInhibitor("Extracting game archive"), extraction_workspace(
        dest_root, ".deckinstall_stage_"
    ) as stage_dir:
        extract_archive_to_dir(archive, stage_dir)
        if cancel_flag is not None and cancel_flag():
            raise RuntimeError(tr("install.cancelled"))
        if on_progress is not None:
            on_progress(85, tr("install.archive_finalizing"))
        _unwrap_single_folder(stage_dir, target_dir)
    if on_progress is not None:
        on_progress(100, tr("install.installer_done", out=target_dir))
    return target_dir


def extract_archive_to_dir(archive: Path, dest_dir: Path) -> None:
    """Extract a downloaded runtime archive safely into dest_dir: .zip and .tar.* in Python, .7z
    (OptiScaler's only format) with the system's 7-Zip after a listing check, through a staging folder."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    low = archive.name.lower()
    if low.endswith(".zip"):
        _extract_zip_safe(archive, dest_dir)
        return
    if _is_tar_archive(low):
        _extract_tar_safe(archive, dest_dir)
        return
    if not low.endswith(".7z"):
        raise RuntimeError(f"Unsupported archive: {archive.name}")
    seven_z = _find_7z_bin()
    if not seven_z:
        raise RuntimeError(
            "No 7-Zip extraction tool found (tried 7z, 7zz, 7za). Install 7zip/p7zip to extract .7z archives."
        )

    # On-disk name shared with earlier releases.
    with tempfile.TemporaryDirectory(prefix=".deckinstall_stage_", dir=str(dest_dir.parent)) as tmp_str:
        stage_dir = Path(tmp_str)
        cmd = [seven_z, "x", "-y", "-p-", f"-o{stage_dir}", "--", str(archive)]
        _precheck_7z_archive(seven_z, archive)

        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Extraction timed out for {archive.name}.") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise RuntimeError(
                f"Failed to extract {archive.name} (code {proc.returncode})"
                + (f": {detail}" if detail else ".")
            )
        _strip_symlinks_and_specials(stage_dir)
        _merge_staging_dir(stage_dir, dest_dir)


def _strip_symlinks_and_specials(root: Path) -> None:
    """Remove symlinks and special files from extracted staging directory before move."""
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        dp = Path(dirpath)
        for name in filenames:
            p = dp / name
            try:
                st = p.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                p.unlink(missing_ok=True)
        for name in dirnames:
            p = dp / name
            try:
                st = p.lstat()
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                p.unlink(missing_ok=True)


def _set_aside(path: Path) -> Path:
    """Rename an existing file/folder to '<name>.deckinstall-old[.N]' instead of deleting it."""
    # On-disk name shared with earlier releases.
    candidate = path.with_name(f"{path.name}.deckinstall-old")
    idx = 1
    while candidate.exists() or candidate.is_symlink():
        idx += 1
        candidate = path.with_name(f"{path.name}.deckinstall-old.{idx}")
    os.replace(path, candidate)
    logging.warning("Kept existing %s as %s (type clash with archive content)", path, candidate)
    return candidate


def _move_file_replace(src_f: Path, dst_f: Path) -> None:
    """Atomically replace dst_f with src_f on same filesystem, falling back to move."""
    if dst_f.is_symlink():
        dst_f.unlink()
    elif dst_f.is_dir():
        _set_aside(dst_f)
    try:
        os.replace(src_f, dst_f)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            atomic_copy_file(src_f, dst_f)
            src_f.unlink()
        else:
            raise


def _unwrap_single_folder(temp_dir: Path, final_dir: Path, *, unwrap: bool = True) -> None:
    """Move extracted contents to final_dir, merging safely without following symlinks."""
    entries = list(temp_dir.iterdir())
    source_root = (
        entries[0]
        if unwrap and len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink()
        else temp_dir
    )
    if final_dir.is_symlink():
        raise RuntimeError(f"Destination folder cannot be a symlink: {final_dir}")
    final_dir.mkdir(parents=True, exist_ok=True)
    final_resolved = final_dir.resolve()
    for item in source_root.iterdir():
        if item.is_symlink():
            item.unlink(missing_ok=True)
            continue
        dest = final_dir / item.name
        if dest.is_symlink():
            dest.unlink()
        elif dest.exists() and not dest.resolve().is_relative_to(final_resolved):
            raise RuntimeError(f"Destination escapes target folder: {dest}")
        if dest.exists():
            if item.is_dir() and dest.is_dir():
                for root_s, dirs_s, files_s in os.walk(item, followlinks=False, onerror=_raise_walk_error):
                    rel = Path(root_s).relative_to(item)
                    target_sub = dest / rel
                    if target_sub.is_symlink():
                        target_sub.unlink()
                    elif target_sub.is_file():
                        _set_aside(target_sub)
                    target_sub.mkdir(parents=True, exist_ok=True)
                    if not target_sub.resolve().is_relative_to(final_resolved):
                        raise RuntimeError(f"Destination escapes target folder: {target_sub}")
                    for d in list(dirs_s):
                        src_d = Path(root_s) / d
                        if src_d.is_symlink():
                            dirs_s.remove(d)
                            src_d.unlink(missing_ok=True)
                    for f in files_s:
                        src_f = Path(root_s) / f
                        if src_f.is_symlink():
                            src_f.unlink(missing_ok=True)
                            continue
                        _move_file_replace(src_f, target_sub / f)
                _remove_empty_tree(item)
                continue
            if dest.is_dir() or item.is_dir():
                # File/folder type clash: never delete existing user data, rename it aside.
                _set_aside(dest)
            else:
                _move_file_replace(item, dest)
                continue
        if item.is_dir():
            move_dir_safely(item, dest)
        else:
            _move_file_replace(item, dest)


def _drain_stream_lines(
    proc: subprocess.Popen[bytes],
    cancel_flag: Callable[[], bool] | None,
    on_line: Callable[[str], None],
    cancel_msg: str,
) -> int:
    """Read subprocess stdout non-blockingly so cancel_flag is checked every <=0.2s."""
    try:
        return runtime_manager.drain_stream_lines(proc, cancel_flag, on_line, cancel_msg)
    finally:
        if proc.poll() is None and isinstance(getattr(proc, "pid", None), int):
            runtime_manager.kill_proc_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                runtime_manager.kill_proc_group(proc, signal.SIGKILL)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    logging.warning("Installer or extractor did not exit after SIGKILL (PID=%s)", proc.pid)
        if proc.stdout is not None and hasattr(proc.stdout, "close"):
            proc.stdout.close()




def _collect_regular_files(root: Path) -> set[Path]:
    """Return regular non-symlink files under root without following symlinks."""
    found: set[Path] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for d in list(dirnames):
            if (dp / d).is_symlink():
                dirnames.remove(d)
        for f in filenames:
            p = dp / f
            if not p.is_symlink() and p.is_file():
                found.add(p)
    return found


_NON_GAME_EXE_PREFIXES = (
    "unins",
    "vcredist",
    "dxsetup",
    "ueprereq",
    "prereq",
    "crashreport",
    "crashpad",
    "crash",
    "unitycrashhandler",
    "crs-",
    "redist",
    "setup",
    "updater",
    "bootstrapper",
    "autorun",
    "bugreport",
    "notificationhelper",
)  # keep in step with classify._SKIP_NAME_WORDS and scanner.IGNORED_EXE_PATTERNS


def _is_non_game_helper_exe(path: Path) -> bool:
    """Return True if an executable stem matches known installer/redist/crash helpers."""
    stem = path.stem.lower()
    return any(stem.startswith(prefix) for prefix in _NON_GAME_EXE_PREFIXES)


class UnarcError(RuntimeError):
    """A repack's unarc.dll / ISDone.dll failed while unpacking its data."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"unarc.dll failed (code {code or '?'}): {detail}".strip())


_UNARC_RE = re.compile(r"(unarc\.dll|isdone\.dll).*?\b(error|failed|returned\s+-[1-9]\d*)\b", re.IGNORECASE)
_UNARC_CODE_RE = re.compile(r"(?:code|returned)\s*:?\s*(-?\d+)", re.IGNORECASE)
_SYSTEM_DIRS = {"common files", "internet explorer", "windows media player", "windows nt", "uninstall information"}


# Drive letters of the throwaway installer prefix. Proton manages s: (game drive) and
# t: (Steam drive) itself on every run, so the installer gets letters Proton never touches.
INSTALLER_SOURCE_DRIVE = "i:"
INSTALLER_TARGET_DRIVE = "d:"
# On-disk name shared with earlier releases.
_NO_ROOT_DIR = ".deckinstall_no_root"
_DRIVE_RE = re.compile(r"^[a-z]:$")


class InstallerIsolationError(RuntimeError):
    """The throwaway installer prefix could not be cut off from / and the home folder."""


def installer_drives(installer_exe: Path, target_dir: Path) -> dict[str, Path]:
    """Drives the installer sees: its own folder (with setup-N.bin/.7z/MD5 parts) and the library."""
    return {
        INSTALLER_SOURCE_DRIVE: installer_exe.parent.resolve(),
        INSTALLER_TARGET_DRIVE: target_dir.parent.resolve(),
    }


def to_wine_path(path: Path, drives: dict[str, Path]) -> str:
    """Map a Linux path to the most specific installer drive holding it (D:\\Game, I:\\setup.exe)."""
    resolved = path.resolve()
    for letter, root in sorted(drives.items(), key=lambda kv: len(kv[1].parts), reverse=True):
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        return letter.upper() + "\\" + "\\".join(rel.parts)
    raise InstallerIsolationError(f"{path} is outside the installer drives")


def installer_arguments(installer_exe: Path, target_dir: Path) -> list[str]:
    """Command-line switches for the installer: Inno Setup (/DIR=), NSIS (/D=), and MSI (TARGETDIR=).

    Not used for repacks: FitGirl/DODI unpackers (ISDone/unarc) fail with "Unable to write
    data to disk" (-11) when the folder comes from /DIR=, but work when picked in the installer.
    """
    from .classify import is_inno_setup, is_nsis_installer

    drives = installer_drives(installer_exe, target_dir)
    if installer_exe.suffix.lower() == ".msi":
        return [f"TARGETDIR={to_wine_path(target_dir, drives)}"]
    if is_inno_setup(installer_exe):
        return [f"/DIR={to_wine_path(target_dir, drives)}"]
    if is_nsis_installer(installer_exe):
        wine_target = to_wine_path(target_dir, drives)
        # Wine quotes argv entries containing spaces, which breaks NSIS /D= parsing;
        # when target_dir has spaces, let NSIS use drive_c and _adopt_from_drive_c() will move it.
        return [] if " " in wine_target else [f"/D={wine_target}"]
    return []


def _exposes_home(path: Path, home: Path) -> bool:
    """True if a drive pointing at path would show / or the home folder (or one of its parents)."""
    return path == Path("/") or home == path or home.is_relative_to(path)


def _drive_target(entry: Path) -> Path:
    return Path(os.path.realpath(entry))


def unsafe_prefix_drives(wine_pfx: Path, home: Path | None = None) -> list[str]:
    """Drive letters in wine_pfx/dosdevices that reach / or the home folder."""
    home_r = (home or Path.home()).resolve()
    dosdevices = wine_pfx / "dosdevices"
    try:
        entries = sorted(dosdevices.iterdir())
    except OSError:
        return []
    return [
        e.name for e in entries
        if _DRIVE_RE.match(e.name.lower()) and _exposes_home(_drive_target(e), home_r)
    ]


def isolate_installer_prefix(wine_pfx: Path, drives: dict[str, Path], home: Path | None = None) -> None:
    """Take the drive letters reaching / and the home folder away from the throwaway installer prefix.

    Every drive letter (except c:) reaching / or home, plus z:, is removed; z: is then pointed at
    an empty folder inside the prefix, because Proton recreates z: -> / on every run when it is
    missing but leaves an existing one alone. The installer folder and the library get their own
    letters (drives). Done before the installer starts, so its file dialogs and default paths
    never offer the rest of the disk. This stops mistakes, not a hostile installer: Wine programs
    still reach host files through \\\\?\\unix\\ paths or Linux system calls. The UMU path adds a
    confined container (_sandbox_umu_installer).
    """

    home_r = (home or Path.home()).resolve()
    for root in drives.values():
        if _exposes_home(root, home_r):
            raise InstallerIsolationError(tr("install.isolation_unsafe_folder", path=str(root)))
    dosdevices = wine_pfx / "dosdevices"
    empty_root = wine_pfx / _NO_ROOT_DIR
    try:
        dosdevices.mkdir(parents=True, exist_ok=True)
        (wine_pfx / "drive_c").mkdir(parents=True, exist_ok=True)
        empty_root.mkdir(exist_ok=True)
        c_drive = dosdevices / "c:"
        if not c_drive.exists() and not c_drive.is_symlink():
            c_drive.symlink_to("../drive_c")
        for entry in list(dosdevices.iterdir()):
            name = entry.name.lower()
            if not _DRIVE_RE.match(name) or name == "c:":
                continue
            if name == "z:" or name in drives or _exposes_home(_drive_target(entry), home_r):
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
        (dosdevices / "z:").symlink_to(empty_root)
        for letter, root in drives.items():
            (dosdevices / letter).symlink_to(root)
    except OSError as exc:
        raise InstallerIsolationError(tr("install.isolation_failed", err=str(exc))) from exc
    left = unsafe_prefix_drives(wine_pfx, home_r)
    if left:
        raise InstallerIsolationError(tr("install.isolation_failed", err=", ".join(left)))


def _installer_prefix_parent(target_dir: Path) -> Path:
    """Folder for the throwaway installer prefix; never on exFAT/FAT/NTFS, where Wine cannot run."""
    parent = target_dir.parent
    if library.fs_type_of(parent).lower() in library.NON_UNIX_FS:
        parent = library.internal_library_root() / library.PREFIXES
    parent.mkdir(parents=True, exist_ok=True)
    return parent


def _repack_data_size(installer_exe: Path) -> int:
    total = 0
    for p in installer_exe.parent.iterdir():
        if p.is_file() and not p.is_symlink():
            total += p.stat().st_size
    return total


def _installer_command(
    installer_exe: Path,
    args: list[str],
    tmp_pfx: Path,
    on_log: Callable[[str], None] | None,
    cancel_flag: Callable[[], bool] | None,
    *,
    sandbox: InstallerSandbox | None = None,
) -> tuple[list[str], dict[str, str], Path]:
    """Prefer Steam Proton, then UMU, with system Wine as a fallback if UMU is absent and offline.

    With sandbox, the UMU run gets throwaway copies of Proton and the runtime and a container
    confined to the installer drives (see _sandbox_umu_installer).
    """
    is_msi = installer_exe.suffix.lower() == ".msi"
    run_target = (
        ["msiexec", "/i", f"{INSTALLER_SOURCE_DRIVE.rstrip(':').upper()}:\\{installer_exe.name}"]
        if is_msi
        else [str(installer_exe)]
    )
    steam_root = find_steam_root()
    proton = find_proton_binary(steam_root) if steam_root is not None else None
    if steam_root is not None and proton is not None:
        env = clean_child_env()
        env["STEAM_COMPAT_CLIENT_INSTALL_PATH"] = str(steam_root)
        env["STEAM_COMPAT_DATA_PATH"] = str(tmp_pfx)
        if on_log:
            on_log(tr("install.running_installer", name=installer_exe.name))
        return [str(proton), "run", *run_target, *args], env, tmp_pfx / "pfx"
    if cancel_flag and cancel_flag():
        raise RuntimeError(tr("install.cancelled"))
    try:
        umu_run = runtime_manager.ensure_umu_run()
        resolved_proton = runtime_manager.ensure_umu_proton()
    except Exception as exc:
        logging.warning("Could not prepare UMU for the installer: %s", exc)
        if isinstance(exc, SSLError) or not isinstance(exc, (HTTPError, RequestsConnectionError, Timeout)):
            raise RuntimeError(tr("install.umu_verification_failed")) from exc
        if runtime_manager.list_umu_proton_dirs(require_binary=False):
            raise RuntimeError(tr("install.umu_verification_failed")) from exc
        if isinstance(exc, HTTPError):
            raise RuntimeError(tr("install.umu_download_failed")) from exc

        wine = shutil.which("wine")
        if wine is None:
            raise RuntimeError(tr("install.umu_offline")) from exc
        logging.warning("umu-run/UMU-Proton unavailable (%s); using system wine", exc)
        env = clean_child_env()
        env["WINEPREFIX"] = str(tmp_pfx)
        if on_log:
            on_log(tr("install.umu_offline_wine", name=installer_exe.name))
        return [wine, *run_target, *args], env, tmp_pfx

    steamrt4_dir = runtime_manager.get_steamrt4_dir()
    had_runtime = steamrt4_dir.is_dir()
    try:
        valid = runtime_manager.validate_steamrt4_integrity()
    except Exception as exc:
        logging.warning("Could not verify Steam Runtime 4 for the installer: %s", exc)
        raise RuntimeError(tr("install.umu_verification_failed")) from exc
    if not valid:
        if had_runtime and not steamrt4_dir.exists() and not steamrt4_dir.is_symlink():
            raise RuntimeError(tr("install.steamrt4_removed"))
        raise RuntimeError(tr("install.umu_verification_failed"))

    if sandbox is None:
        env = runtime_manager.build_umu_env(tmp_pfx, resolved_proton)
    else:
        env = _sandbox_umu_installer(sandbox, tmp_pfx, Path(resolved_proton), steamrt4_dir.parent, on_log, cancel_flag)
        # pressure-vessel mounts the working directory read-write, so umu runs from the empty
        # folder (see installer_workdir) and start /d gives the installer I:\ as its working
        # directory, where repacks look for setup-N.bin and MD5\ by relative path.
        source_root = f"{INSTALLER_SOURCE_DRIVE.upper()}\\"
        exe = run_target if is_msi else [to_wine_path(installer_exe, sandbox.drives)]
        run_target = ["start", "/wait", "/d", source_root, *exe]
    if on_log:
        on_log(tr("install.starting_umu", name=installer_exe.name))
    return [str(umu_run), *run_target, *args], env, tmp_pfx


def installer_workdir(installer_exe: Path, env: dict[str, str], sandbox: InstallerSandbox) -> Path:
    """Where to start the installer: the empty folder for a sandboxed UMU run, else its own folder."""
    return sandbox.empty_dir if env.get("STEAM_COMPAT_INSTALL_PATH") == str(sandbox.empty_dir) else installer_exe.parent


class InstallerSandbox(NamedTuple):
    """Folders the UMU installer run is confined to."""

    drives: dict[str, Path]  # installer_drives()
    tools_root: Path  # throwaway workspace for the Proton and runtime copies
    empty_dir: Path  # empty folder outside the library, given to umu as the game folder


def _tree_bytes(root: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except OSError:
                pass
    return total


def _disposable_copy(src: Path, dst: Path, cancel_flag: Callable[[], bool] | None) -> None:
    """Copy a tree with cp -a (reflinked where the filesystem allows it), stopping on cancel."""
    proc = subprocess.Popen(
        ["cp", "-a", "--reflink=auto", "--", str(src), str(dst)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    while proc.poll() is None:
        if cancel_flag and cancel_flag():
            proc.kill()
            proc.wait()
            raise RuntimeError(tr("install.cancelled"))
        time.sleep(0.2)
    if proc.returncode != 0:
        logging.error("Copying %s for the installer failed (cp exit %s)", src, proc.returncode)
        raise RuntimeError(tr("install.sandbox_copy_failed"))


def _sandbox_umu_installer(
    sandbox: InstallerSandbox,
    tmp_pfx: Path,
    proton: Path,
    umu_dir: Path,
    on_log: Callable[[str], None] | None,
    cancel_flag: Callable[[], bool] | None,
) -> dict[str, str]:
    """UMU environment for an installer that cannot touch the real Proton, runtime or home folder.

    pressure-vessel always mounts Proton, the runtime (STEAM_COMPAT_TOOL_PATHS) and the game
    folder (STEAM_COMPAT_INSTALL_PATH, plus the whole mount holding it) read-write, and a
    read-only request does not lower that. So the installer gets throwaway copies of Proton and
    of umu's folder (runtime, umu-shim), deleted with tools_root, and an empty game folder in the
    temp directory instead of the installer folder. Code planted in a copy never runs again.
    """
    if on_log:
        on_log(tr("install.preparing_sandbox"))
    proton_src, umu_src = proton.resolve(), umu_dir.resolve()  # cp -a would copy a symlink as a link
    check_disk_space(sandbox.tools_root, _tree_bytes(proton_src) + _tree_bytes(umu_src))
    proton_copy = sandbox.tools_root / "proton" / proton.name
    proton_copy.parent.mkdir()
    _disposable_copy(proton_src, proton_copy, cancel_flag)
    if umu_src.is_dir():
        _disposable_copy(umu_src, sandbox.tools_root / "umu", cancel_flag)
    else:  # no runtime yet: umu downloads one into the copy, thrown away with it
        (sandbox.tools_root / "umu").mkdir()
    env = runtime_manager.build_umu_env(tmp_pfx, proton_copy)
    # umu reads its folder from UMU_FOLDERS_PATH; older umu-run builds from XDG_DATA_HOME.
    env["UMU_FOLDERS_PATH"] = env["XDG_DATA_HOME"] = str(sandbox.tools_root)
    env["UMU_RUNTIME_UPDATE"] = "0"  # an update would land in the throwaway copy
    env["STEAM_COMPAT_INSTALL_PATH"] = str(sandbox.empty_dir)
    # umu 1.4.1+ re-enters an existing container by prefix bus name when "1"; the installer must get its own.
    env["UMU_CONTAINER_NSENTER"] = "0"
    _confine_umu_container(
        env,
        writable=(tmp_pfx, sandbox.drives[INSTALLER_TARGET_DRIVE], sandbox.tools_root),
        readonly=(sandbox.drives[INSTALLER_SOURCE_DRIVE],),
    )
    return env


def _confine_umu_container(env: dict[str, str], *, writable: tuple[Path, ...], readonly: tuple[Path, ...]) -> None:
    """Keep the installer's Steam Runtime container out of the home folder.

    Removing drive letters is not enough: Wine programs open any host file through \\\\?\\unix\\ paths.
    pressure-vessel shares the whole home folder by default; with SHARE_HOME=0 it gets a private
    one, and only the given folders are shared. Network, display and sound are not changed, and
    folders outside home that the container shares by default (/tmp, /media, /run/media) stay
    visible. Steam's Proton and system Wine run without such a container.
    """
    home = Path.home().resolve()

    def refuse(path: Path) -> InstallerIsolationError:
        return InstallerIsolationError(tr("install.isolation_colon_folder", path=str(path)))

    # pressure-vessel splits these lists on ":" with no escaping. A read-only folder can be
    # shared through the closest folder above the ":" (unless that shows home); a writable one
    # cannot, since the folder above would expose other games. Never fall back to no container.
    for path in writable:
        if ":" in str(path):
            raise refuse(path)
    ro: list[Path] = []
    for path in readonly:
        shared = path
        while ":" in str(shared):
            shared = shared.parent
        if _exposes_home(shared, home):
            if shared == path:  # no ":" at all: the usual unsafe-folder refusal
                raise InstallerIsolationError(tr("install.isolation_unsafe_folder", path=str(path)))
            raise refuse(path)
        ro.append(shared)
    env["PRESSURE_VESSEL_SHARE_HOME"] = "0"
    env["PRESSURE_VESSEL_FILESYSTEMS_RW"] = ":".join(dict.fromkeys(str(p) for p in writable))
    env["PRESSURE_VESSEL_FILESYSTEMS_RO"] = ":".join(dict.fromkeys(str(p) for p in ro))


DRIVE_C_GAME_PARENTS = ("Games", "GOG Games", "Program Files", "Program Files (x86)")
_APPDATA_SKIP_DIRS = frozenset(
    {
        "microsoft",
        "temp",
        "windows",
        "wine",
        "squirreltemp",
        "packages",
        "connecteddevicesplatform",
        "crashdumps",
        "d3dscache",
        "publishers",
        "programs",
    }
)


def _drive_c_search_bases(drive_c: Path) -> tuple[list[Path], list[Path]]:
    primary = [drive_c / sub for sub in DRIVE_C_GAME_PARENTS]
    appdata: list[Path] = []
    users_dir = drive_c / "users"
    if users_dir.is_dir() and not users_dir.is_symlink():
        try:
            for user_dir in sorted(users_dir.iterdir(), key=lambda p: p.name):
                if user_dir.is_symlink() or not user_dir.is_dir():
                    continue
                app_data = user_dir / "AppData"
                if app_data.is_symlink() or not app_data.is_dir():
                    continue
                local_app = app_data / "Local"
                if local_app.is_dir() and not local_app.is_symlink():
                    appdata.append(local_app)
                    progs = local_app / "Programs"
                    if progs.is_dir() and not progs.is_symlink():
                        appdata.append(progs)
        except OSError as exc:
            logging.debug("Could not scan prefix AppData under %s: %s", users_dir, exc)
    return primary, appdata


def _scan_drive_c_bases(
    bases: list[Path], skip: set[str] | frozenset[str] = frozenset()
) -> tuple[list[Path], list[Path]]:
    picked: list[Path] = []
    fallback: list[Path] = []
    for base in bases:
        if not base.is_dir() or base.is_symlink():
            continue
        try:
            children = sorted(base.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for cand in children:
            low_name = cand.name.lower()
            if (
                cand.is_symlink()
                or not cand.is_dir()
                or low_name in _SYSTEM_DIRS
                or low_name in _APPDATA_SKIP_DIRS
                or low_name in skip
            ):
                continue
            new_exes = [p for p in _collect_regular_files(cand) if p.suffix.lower() == ".exe"]
            if not new_exes:
                continue
            if any(not _is_non_game_helper_exe(p) for p in new_exes):
                picked.append(cand)
            else:
                fallback.append(cand)
    return picked, fallback


def find_games_in_drive_c(drive_c: Path) -> tuple[list[Path], list[Path]]:
    """Return (game folders, helper-only folders) found under drive_c's Games/Program Files/AppData dirs.

    Windows system folders and symlinks are skipped; a folder counts as a game when it holds
    an .exe that is not a known helper (redist, crash handler, ...). AppData/Local is only used
    when standard Program Files/Games/root folders contain no game.
    """
    if drive_c.is_symlink() or not drive_c.is_dir():
        return [], []
    primary, appdata = _drive_c_search_bases(drive_c)
    picked, fallback = _scan_drive_c_bases(primary)
    # Also check custom folders created directly at drive_c/<Game> (e.g. NSIS with spaces).
    reserved = {p.lower() for p in DRIVE_C_GAME_PARENTS} | {"windows", "users", "programdata"} | _SYSTEM_DIRS
    root_picked, root_fallback = _scan_drive_c_bases([drive_c], skip=reserved)
    picked.extend(root_picked)
    fallback.extend(root_fallback)
    if picked:
        return picked, fallback
    app_picked, _app_fallback = _scan_drive_c_bases(appdata)
    return app_picked, fallback


def _adopt_from_drive_c(drive_c: Path, target_dir: Path) -> bool:
    """Move a game the installer put inside the prefix (ignoring /DIR=) into target_dir."""
    picked, fallback = find_games_in_drive_c(drive_c)
    try:
        drive_c_resolved = drive_c.resolve()
    except OSError:
        return False
    adopted = False
    placed: set[Path] = set()
    candidates = picked or fallback
    for cand in candidates:
        try:
            if not cand.resolve().is_relative_to(drive_c_resolved):
                continue
        except OSError:
            continue
        if (len(candidates) == 1 and cand.name.casefold() == target_dir.name.casefold()
                and target_dir.is_dir() and not target_dir.is_symlink() and not any(target_dir.iterdir())):
            _unwrap_single_folder(cand, target_dir, unwrap=False)
            return True
        dest = target_dir / cand.name
        if dest in placed:
            # Two different folders from this install share a name: never overwrite the first one.
            idx = 2
            while (target_dir / f"{cand.name} ({idx})").exists():
                idx += 1
            dest = target_dir / f"{cand.name} ({idx})"
        _strip_symlinks_and_specials(cand)
        if dest.is_symlink():
            dest.unlink(missing_ok=True)
        if dest.exists():
            copy_dir_no_symlinks(cand, dest)  # merge into the folder that was already there
        else:
            move_dir_safely(cand, dest)
        placed.add(dest)
        adopted = True
    return adopted


def _installed_elsewhere_roots(target_dir: Path) -> list[Path]:
    """Folders where a user-picked install folder usually ends up (outside the prefix)."""
    home = Path.home()
    roots = [target_dir.parent, home / "Games", home]
    out: list[Path] = []
    for r in roots:
        if r.is_dir() and not r.is_symlink() and r not in out:
            out.append(r)
    return out


def _adopt_installed_elsewhere(
    new_dirs: set[Path], target_dir: Path, started: float | None, on_log: Callable[[str], None] | None
) -> bool:
    """Move the one game folder an installer created outside target_dir into target_dir."""
    games: list[Path] = []
    for cand in sorted(new_dirs):
        try:
            if cand.is_symlink() or (started is not None and cand.stat().st_mtime < started - 5):
                continue
        except OSError:
            continue
        if any(not _is_non_game_helper_exe(p) for p in _collect_regular_files(cand) if p.suffix.lower() == ".exe"):
            games.append(cand)
    if len(games) != 1:
        return False  # none, or ambiguous: never guess between several new folders
    found = games[0]
    if any(target_dir.iterdir()):
        return False
    if on_log:
        on_log(tr("install.moving_installed", source=str(found), target=str(target_dir)))
    _strip_symlinks_and_specials(found)
    target_dir.rmdir()
    move_dir_safely(found, target_dir)
    return True


@contextmanager
def _installer_trace(
    enabled: bool, env: dict[str, str], on_log: Callable[[str], None] | None,
) -> Iterator[Callable[..., None] | None]:
    """Keep Wine traces out of the GUI and clipboard. A logging failure must not abort setup."""
    if not enabled:
        yield None
        return
    try:
        folder = data_dir() / "logs" / "installers"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        if folder.is_symlink() or folder.stat().st_mode & 0o077:
            raise PermissionError("Installer log directory is not private")
        stream = tempfile.NamedTemporaryFile(dir=folder, prefix="installer-", suffix=".log", delete=False)
    except OSError:
        if on_log:
            on_log(tr("install.debug_unavailable"))
        yield None
        return

    remaining = 16 * 1024 * 1024
    failed = False

    def record(line: str, *, final: bool = False) -> None:
        nonlocal remaining, failed
        if failed or (remaining <= 256 and not final):
            return
        data = (time.strftime("%Y-%m-%d %H:%M:%S ") + line[:16384] + "\n").encode("utf-8", "replace")
        if remaining < len(data) + 256 and not final:
            data = b"[trace truncated]\n"
            remaining = 256
        try:
            stream.write(data[:remaining])
            stream.flush()
            remaining -= len(data)
        except OSError:
            failed = True
            if on_log:
                on_log(tr("install.debug_unavailable"))

    try:
        if on_log:
            on_log(tr("install.debug_path", path=stream.name))
        env["WINEDEBUG"] = "-all,err+all,+timestamp,+pid,+tid,+process,+seh"
        record("BEGIN")
        yield record
    finally:
        try:
            stream.close()
        except OSError:
            logging.warning("Could not close installer trace")


def run_windows_installer(
    installer_exe: Path,
    target_dir: Path,
    on_log: Callable[[str], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
    *,
    repack: bool = False,
    keep_prefix: bool | None = None,
    debug: bool = False,
) -> Path:
    """Run a Windows installer in a throwaway prefix and return the folder holding the game.

    The installer prefix sees no Z: (/) and no drive reaching the home folder: only C:, I:
    (installer folder, with its setup-N.bin/.7z/MD5 parts) and D: (target_dir's parent).
    Inno Setup installers (GOG) get /DIR=D:\\<target_dir name>, so the game lands in the
    library directly. Repacks (FitGirl/DODI) run as they are, with no /DIR=
    (their unarc unpacker fails with /DIR=): the user picks the folder, and a folder created
    elsewhere is moved into target_dir afterwards. If an installer ignores /DIR=, the game is
    moved out of the prefix's drive_c. Repacks get twice their size checked,
    WINE_LARGE_ADDRESS_AWARE=0 while installing, a specific error when unarc.dll fails, and
    their installer prefix is discarded. Other installers keep it as .deckinstall_installer_pfx
    (adopted when added to Steam).
    """
    data_size = _repack_data_size(installer_exe) if repack else _installer_data_size(installer_exe)
    check_disk_space(target_dir, max(data_size * 2, 512 * 1024 * 1024))
    keep = (not repack) if keep_prefix is None else keep_prefix

    target_dir.parent.mkdir(parents=True, exist_ok=True)
    target_dir.mkdir(parents=True, exist_ok=True)
    pre_existing = _collect_regular_files(target_dir)
    watch_roots = _installed_elsewhere_roots(target_dir)
    dirs_before = _child_dirs(watch_roots)
    started = time.time()
    prefix_parent = _installer_prefix_parent(target_dir)
    if prefix_parent.stat().st_dev != target_dir.stat().st_dev:
        check_disk_space(prefix_parent, 512 * 1024 * 1024)
    # Map D: to a fresh per-install staging folder instead of target_dir.parent so a buggy installer
    # never sees, overwrites, or deletes sibling games in the library through its drive letters.
    # A hostile one is held back only by the UMU sandbox (see _sandbox_umu_installer).
    with (
        extraction_workspace(target_dir.parent, ".deckinstall_stage_") as stage_root,
        # On-disk name shared with earlier releases.
        extraction_workspace(prefix_parent, "deckinstall_pfx_") as tmp_pfx,
        extraction_workspace(prefix_parent, "home2play_tools_") as tools_root,
        # /tmp, never TMPDIR: umu shares the whole mount above this folder read-write, and /tmp
        # is shared by the container anyway (TMPDIR could sit on a separate /home).
        tempfile.TemporaryDirectory(prefix="home2play-installer-", dir="/tmp") as empty_dir,
    ):
        stage_target = stage_root / target_dir.name
        stage_target.mkdir(parents=True, exist_ok=True)
        args = [] if repack else installer_arguments(installer_exe, stage_target)
        drives = installer_drives(installer_exe, stage_target)
        sandbox = InstallerSandbox(drives, tools_root, Path(empty_dir))
        cmd, env, inst_pfx = _installer_command(installer_exe, args, tmp_pfx, on_log, cancel_flag, sandbox=sandbox)
        if repack:
            env["WINE_LARGE_ADDRESS_AWARE"] = "0"
        # Proton must not map s: (game drive) / t: (Steam drive) to a mount above the installer.
        env["PROTON_SET_GAME_DRIVE"] = "0"
        env["PROTON_SET_STEAM_DRIVE"] = "0"
        try:
            isolate_installer_prefix(inst_pfx, drives)
        except InstallerIsolationError as exc:
            logging.error("Installer prefix isolation failed: %s", exc)
            if on_log:
                on_log(str(exc))
            raise
        if on_log:
            on_log(
                f"Isolated installer prefix: {INSTALLER_SOURCE_DRIVE.upper()} = {drives[INSTALLER_SOURCE_DRIVE]}, "
                f"{INSTALLER_TARGET_DRIVE.upper()} = {drives[INSTALLER_TARGET_DRIVE]}"
            )
            on_log(f"Destination: {to_wine_path(stage_target, drives)}")
        unarc_hits: list[str] = []

        def _handle_inst_line(line: str) -> None:
            text = line.strip()
            if not text:
                return
            if trace:
                trace(text)
                if ":trace:seh:" in text or ":trace:process:" in text:
                    return
            if _UNARC_RE.search(text):
                code = _UNARC_CODE_RE.search(text)
                if not code or code.group(1) != "0":
                    unarc_hits.append(code.group(1) if code else "")
            if on_log:
                on_log(text if len(text) <= 4096 else text[:2048] + " … " + text[-2048:])

        with _installer_trace(debug, env, on_log) as trace:
            proc = subprocess.Popen(
                cmd,
                cwd=str(installer_workdir(installer_exe, env, sandbox)),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            rc = _drain_stream_lines(proc, cancel_flag, _handle_inst_line, "Installer cancelled by user.")
            if trace:
                trace(f"END rc={rc}", final=True)
        leaked = unsafe_prefix_drives(inst_pfx)
        if leaked:
            logging.warning("Installer prefix drives reached / or home after the run: %s", ", ".join(leaked))
        if unarc_hits:
            code = next((c for c in unarc_hits if c), "")
            raise UnarcError(code, f"installer exit code {rc}")
        if rc != 0:
            raise RuntimeError(tr("install.process_exit", code=rc))

        # Publish files written inside the isolated D: staging root into target_dir (preserving layout).
        if not stage_target.is_symlink() and stage_target.is_dir() and _collect_regular_files(stage_target):
            _strip_symlinks_and_specials(stage_target)
            _unwrap_single_folder(stage_target, target_dir, unwrap=False)
        else:
            stage_other = {
                d for d in stage_root.iterdir()
                if d.is_dir() and not d.is_symlink() and d != stage_target
            }
            if stage_other:
                # A repack may default to D:\Games\Title. Strip only an unambiguous wrapper
                # in our disposable staging area, never a folder from the user's home.
                if repack and len(stage_other) == 1:
                    wrapper = next(iter(stage_other))
                    try:
                        children = list(wrapper.iterdir()) if wrapper.name.casefold() == "games" else []
                    except OSError:
                        children = []
                    if (len(children) == 1
                            and children[0].name.casefold() == target_dir.name.casefold()
                            and not children[0].is_symlink() and children[0].is_dir()):
                        stage_other = {children[0]}
                # Only the fresh staging tree can contain restored, older directory timestamps.
                _adopt_installed_elsewhere(stage_other, target_dir, None, on_log)

        if not (_collect_regular_files(target_dir) - pre_existing):
            new_dirs = {
                d for d in _child_dirs(watch_roots) - dirs_before
                if d not in (target_dir, tmp_pfx, stage_root, tools_root)
                and not d.name.startswith(("deckinstall_pfx_", ".deckinstall_stage_", "home2play_tools_"))
            }
            moved = _adopt_installed_elsewhere(new_dirs, target_dir, started, on_log)
            if not moved and not _adopt_from_drive_c(inst_pfx / "drive_c", target_dir):
                raise RuntimeError(f"No files were installed in {target_dir}.")
        game_root = game_root_from_new_files(target_dir, _collect_regular_files(target_dir) - pre_existing)
        # On-disk name shared with earlier releases.
        saved_pfx = game_root / ".deckinstall_installer_pfx"
        if (
            keep
            and (inst_pfx / "drive_c").is_dir()
            and not inst_pfx.is_symlink()
            and library.fs_type_of(game_root).lower() not in library.NON_UNIX_FS
        ):
            if not saved_pfx.exists() and not saved_pfx.is_symlink():
                # On-disk name shared with earlier releases.
                with extraction_workspace(game_root, ".deckinstall-prefix-") as staging:
                    staged = staging / "prefix"
                    copy_dir_no_symlinks(inst_pfx, staged)
                    os.rename(staged, saved_pfx)
    return game_root


def game_root_from_new_files(target_dir: Path, new_files: set[Path]) -> Path:
    """Folder holding what an installer just wrote: target_dir, or its only new subfolder."""
    tops: set[str] = set()
    for f in new_files:
        try:
            parts = f.relative_to(target_dir).parts
        except ValueError:
            continue
        if len(parts) == 1:
            return target_dir  # files at the top level: target_dir is the game folder
        tops.add(parts[0])
    if len(tops) == 1:
        only = target_dir / next(iter(tops))
        if only.is_dir() and not only.is_symlink():
            return only
    return target_dir


def _child_dirs(roots: list[Path]) -> set[Path]:
    out: set[Path] = set()
    for root in roots:
        try:
            out.update(p for p in root.iterdir() if p.is_dir() and not p.is_symlink())
        except OSError:
            continue
    return out


class ToolMissingError(RuntimeError):
    """Raised when an optional external tool (e.g. innoextract) is not installed."""


def _installer_data_size(installer: Path) -> int:
    """Size of an installer plus the setup-N.bin parts that ship next to it."""
    total = installer.stat().st_size
    stem = installer.stem.lower()
    for part in installer.parent.glob("*.bin"):
        if part.is_file() and not part.is_symlink() and part.name.lower().startswith(stem):
            total += part.stat().st_size
    return total


def extract_gog_installer(
    installer: Path,
    dest_root: Path,
    game_folder_name: str,
    on_progress: Callable[[int, str], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
) -> Path:
    """Unpack a GOG Inno Setup installer with innoextract (no Wine needed) into dest_root/<name>."""
    tool = shutil.which("innoextract")
    if tool is None:
        raise ToolMissingError("innoextract is not installed")
    check_disk_space(dest_root, _installer_data_size(installer) * 2)
    base_name = sanitize_folder_name(game_folder_name)
    final_dir = dest_root / base_name
    # Never silently overwrite files in an existing non-empty game directory.
    if final_dir.exists() and (not final_dir.is_dir() or any(final_dir.iterdir())):
        idx = 2
        while True:
            cand = dest_root / f"{base_name} ({idx})"
            if not cand.exists():
                final_dir = cand
                break
            idx += 1
    dest_root.mkdir(parents=True, exist_ok=True)
    with extraction_workspace(dest_root, "deckinstall_gog_") as tmp_path:
        if on_progress:
            on_progress(5, tr("install.inno_unpacking", name=installer.name))
        cmd = [tool, "--gog", "--exclude-temp", "--silent", "--output-dir", str(tmp_path), str(installer.resolve())]
        proc = subprocess.Popen(
            cmd,
            cwd=str(installer.parent),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

        def _line(line: str) -> None:
            if on_progress and line.strip():
                on_progress(50, line.strip()[:120])

        rc = _drain_stream_lines(proc, cancel_flag, _line, "Extraction cancelled by user.")
        if rc != 0:
            raise RuntimeError(tr("install.inno_failed", name=installer.name, code=rc))
        root = tmp_path / "app" if (tmp_path / "app").is_dir() else tmp_path
        for junk in ("tmp", "__redist", "commonappdata"):
            junk_dir = root / junk
            if junk_dir.is_dir() and not junk_dir.is_symlink():
                shutil.rmtree(junk_dir, ignore_errors=True)
        if not any(root.iterdir()):
            raise RuntimeError(tr("install.inno_no_files", name=installer.name))
        if on_progress:
            on_progress(96, tr("install.inno_organizing"))
        _strip_symlinks_and_specials(root)
        _unwrap_single_folder(root, final_dir)
    if on_progress:
        on_progress(100, tr("install.inno_done", path=str(final_dir)))
    return final_dir
