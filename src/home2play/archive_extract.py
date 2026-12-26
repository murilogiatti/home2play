"""Safe archive extraction (.zip, .tar.*, .7z) with zip-slip, symlink, and space guards."""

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
from collections.abc import Callable
from pathlib import Path, PurePosixPath

from . import runtime_manager
from .fsutil import (
    SleepInhibitor,
    _safe_chmod,
    atomic_copy_file,
    move_dir_safely,
    unique_dir,
)
from .i18n import tr
from .operations import extraction_workspace
from .scanner import clean_game_name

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


