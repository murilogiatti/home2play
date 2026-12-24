"""Shared filesystem helpers: atomic writes, hashing, slugs, containment checks, copy/move."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import logging
import os
import re
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

_NON_UNIX_PERM_ERRNOS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, errno.EINVAL})


_FILE_LOCKS_GUARD = threading.Lock()
_FILE_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCAL = threading.local()

FileIdentity = tuple[int, int, int, int, int]


def file_identity(st: os.stat_result) -> FileIdentity:
    return st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size


def open_regular_fd(path: Path, flags: int = os.O_RDONLY) -> int:
    """Open a regular file without following its final component or blocking on a FIFO."""
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"Not a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def file_lock(lock_path: Path) -> Iterator[None]:
    """Acquire both per-path intra-process RLock and cross-process flock for a lockfile path."""
    if lock_path.is_symlink():
        raise RuntimeError(f"Refusing symlink lockfile: {lock_path}")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_key = Path(os.path.realpath(lock_path))
    with _FILE_LOCKS_GUARD:
        path_lock = _FILE_LOCKS.get(lock_key)
        if path_lock is None:
            path_lock = threading.RLock()
            _FILE_LOCKS[lock_key] = path_lock
    depths: dict[Path, int] | None = getattr(_THREAD_LOCAL, "flock_depths", None)
    if depths is None:
        depths = {}
        _THREAD_LOCAL.flock_depths = depths
    depth = depths.get(lock_key, 0)
    with path_lock:
        if depth > 0:
            depths[lock_key] = depth + 1
            try:
                yield
            finally:
                depths[lock_key] = depth
            return
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"Lock path is not a regular file: {lock_path}")
            fcntl.flock(fd, fcntl.LOCK_EX)
            depths[lock_key] = 1
            try:
                yield
            finally:
                depths.pop(lock_key, None)
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _safe_chmod(path: Path, mode: int) -> None:
    """Apply mode, tolerating permission-unsupported errors on exFAT/vFAT/NTFS filesystems."""
    try:
        os.chmod(path, mode)
    except OSError as exc:
        if exc.errno not in _NON_UNIX_PERM_ERRNOS:
            raise


def _safe_copystat(src: Path, dst: Path, *, follow_symlinks: bool = False) -> None:
    """Copy metadata timestamps/mode best-effort, tolerating exFAT/vFAT/NTFS limitations."""
    try:
        shutil.copystat(src, dst, follow_symlinks=follow_symlinks)
    except OSError as exc:
        if exc.errno not in _NON_UNIX_PERM_ERRNOS:
            raise


def _rmtree_force(path: Path, *, ignore_errors: bool = False) -> None:
    """Retry removal after restoring owner permissions to read-only directories in the tree."""
    if not path.exists() and not path.is_symlink():
        return

    try:
        try:
            shutil.rmtree(path)
        except PermissionError:
            pending = [path]
            while pending:
                directory = pending.pop()
                try:
                    mode = directory.lstat().st_mode
                    if not stat.S_ISDIR(mode):
                        continue
                    if mode & 0o700 != 0o700:
                        os.chmod(directory, stat.S_IMODE(mode) | 0o700, follow_symlinks=False)
                    with os.scandir(directory) as entries:
                        pending.extend(Path(e.path) for e in entries if e.is_dir(follow_symlinks=False))
                except FileNotFoundError:
                    continue
            shutil.rmtree(path)
    except FileNotFoundError:
        if path.exists() and not ignore_errors:
            raise
    except OSError:
        if not ignore_errors:
            raise


def atomic_write_bytes(path: Path, data: bytes, *, mode: int | None = None) -> None:
    """Write bytes to a unique temp file next to path, fsync, then atomically replace path."""
    path.parent.mkdir(parents=True, exist_ok=True)
    preserved_mode = mode
    if preserved_mode is None and not path.is_symlink() and path.is_file():
        try:
            preserved_mode = stat.S_IMODE(path.stat().st_mode)
        except OSError:
            preserved_mode = None
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        if preserved_mode is not None:
            _safe_chmod(tmp, preserved_mode)
        os.replace(tmp, path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    try:
        fsync_directory(path.parent)
    except OSError:
        pass


def fsync_directory(path: Path) -> None:
    """Flush a directory entry change where directory fsync is supported."""
    try:
        dir_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EACCES, errno.EPERM, errno.EINVAL, errno.ENOTSUP, errno.EROFS):
            raise


def atomic_write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    """Write UTF-8 text atomically (see atomic_write_bytes)."""
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def atomic_copy_file(src: Path, dst: Path) -> None:
    """Atomically copy src to dst via a temporary file in dst.parent (metadata best-effort)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=str(dst.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        try:
            shutil.copy2(src, tmp)
        except OSError as exc:
            if exc.errno not in _NON_UNIX_PERM_ERRNOS:
                raise
            shutil.copyfile(src, tmp)
            _safe_copystat(src, tmp, follow_symlinks=True)
        try:
            with tmp.open("rb") as fh:
                os.fsync(fh.fileno())
        except OSError:
            pass
        os.replace(tmp, dst)
        fsync_directory(dst.parent)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def file_sha256(path: Path) -> str:
    """Return the lowercase hex SHA-256 digest of a file."""
    with path.open("rb") as fh:
        file_digest = getattr(hashlib, "file_digest", None)
        if file_digest is not None:
            return str(file_digest(fh, "sha256").hexdigest())
        h = hashlib.sha256()
        while chunk := fh.read(65536):
            h.update(chunk)
        return h.hexdigest()


def unique_dir(target: Path, taken: set[Path] | None = None) -> Path:
    """Find an unused sibling without following a dangling symlink."""
    cand = target
    idx = 2
    while cand.exists() or cand.is_symlink() or (taken is not None and cand in taken):
        cand = target.with_name(f"{target.name} ({idx})")
        idx += 1
    return cand


def sanitize_dir_name(name: str) -> str:
    """Return a filesystem-safe folder name (illegal and control characters removed)."""
    no_ctrl = re.sub(r"[\x00-\x1f\x7f]+", " ", name)
    cleaned = re.sub(r'[\\/:*?"<>|]+', " ", no_ctrl).strip()
    if cleaned in ("", ".", ".."):
        return "Game"
    return cleaned


def symlink_points_to(link: Path, target: Path) -> bool:
    """Return True if link is a symlink whose resolved target matches target.resolve()."""
    if not link.is_symlink():
        return False
    try:
        raw = Path(os.readlink(link))
        if not raw.is_absolute():
            raw = link.parent / raw
        return raw.resolve() == target.resolve()
    except OSError:
        return False


_DESKTOP_RESERVED = frozenset(" \t\n\"'\\><~|&;$*?#()`")
_DESKTOP_STRING_ESCAPES = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


def desktop_exec_quote(path: Path) -> str:
    """Quote a path as one Exec= argument (Desktop Entry spec: %% for %, backslash escapes inside quotes)."""
    raw = str(path)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"Control character not allowed in desktop Exec= path: {raw!r}")
    s = raw.replace("%", "%%")
    needs_quotes = any(ch in _DESKTOP_RESERVED for ch in s)
    if not needs_quotes:
        return s
    for ch in ("\\", '"', "`", "$"):
        s = s.replace(ch, "\\" + ch)
    return '"' + s.replace("\\", "\\\\") + '"'


def desktop_exec_tokens(value: str) -> list[str]:
    """Split an Exec= value into arguments, undoing desktop_exec_quote (and unquoted legacy values)."""
    text = re.sub(
        r"\\(.)", lambda m: _DESKTOP_STRING_ESCAPES.get(m.group(1), m.group(0)), value
    )
    tokens: list[str] = []
    cur: list[str] = []
    in_token = in_quotes = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_quotes:
            if ch == "\\" and i + 1 < len(text) and text[i + 1] in '"`$\\':
                cur.append(text[i + 1])
                i += 1
            elif ch == '"':
                in_quotes = False
            else:
                cur.append(ch)
        elif ch == '"':
            in_quotes = in_token = True
        elif ch in " \t":
            if in_token:
                tokens.append("".join(cur))
                cur, in_token = [], False
        else:
            cur.append(ch)
            in_token = True
        i += 1
    if in_token:
        tokens.append("".join(cur))
    return [tok.replace("%%", "%") for tok in tokens]


def slugify(name: str) -> str:
    """Return a lowercase hyphenated slug (used for .desktop filenames)."""
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "game"


def unescape_mount(field: str) -> str:
    """Decode the octal escapes used in proc mount tables."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), field)


def read_mountinfo() -> str:
    try:
        return Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def mount_sources(mountinfo: str) -> dict[Path, str]:
    """Map mount points to device sources from /proc/self/mountinfo."""
    sources: dict[Path, str] = {}
    for line in mountinfo.splitlines():
        fields = line.split()
        try:
            sep = fields.index("-", 6)
            sources[Path(unescape_mount(fields[4]))] = unescape_mount(fields[sep + 2])
        except (ValueError, IndexError):
            continue
    return sources


def folder_key(
    path: Path,
    mountinfo: str | None = None,
    by_uuid_dir: Path = Path("/dev/disk/by-uuid"),
) -> str:
    """Identify a folder by filesystem UUID and relative path, or by its resolved path."""
    return folder_keys([path], mountinfo, by_uuid_dir)[path]


def folder_keys(
    paths: Iterable[Path],
    mountinfo: str | None = None,
    by_uuid_dir: Path = Path("/dev/disk/by-uuid"),
) -> dict[Path, str]:
    """Resolve folder identities against a single snapshot of the mount table."""
    sources = mount_sources(read_mountinfo() if mountinfo is None else mountinfo)
    uuids: dict[Path, str] = {}
    if any(Path(source).is_absolute() for source in sources.values()):
        try:
            links = sorted(by_uuid_dir.iterdir())
        except OSError:
            links = []
        for link in links:
            try:
                if link.is_symlink():
                    uuids.setdefault(link.resolve(), link.name)
            except (OSError, RuntimeError):
                continue

    keys: dict[Path, str] = {}
    for path in paths:
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            resolved = path.absolute()
        keys[path] = f"path:{resolved}"
        for mount in (resolved, *resolved.parents):
            source = sources.get(mount)
            if source is None:
                continue
            device = Path(source)
            if uuids and device.is_absolute():
                try:
                    uuid = uuids.get(device.resolve())
                except (OSError, RuntimeError):
                    uuid = None
                if uuid is not None:
                    keys[path] = f"uuid:{uuid}:{resolved.relative_to(mount).as_posix()}"
            break
    return keys


def is_within(path: Path, parent: Path, *, strict: bool = False) -> bool:
    """Return True if path resolves inside parent (or equals it unless strict).

    With strict=True, a path equal to parent and a symlinked path both yield False.
    """
    if strict and path.is_symlink():
        return False
    try:
        resolved_path = path.resolve()
        resolved_parent = parent.resolve()
        resolved_path.relative_to(resolved_parent)
        return not strict or resolved_path != resolved_parent
    except (OSError, RuntimeError, ValueError):
        return False


def remove_path_or_tree(path: Path, *, ignore_errors: bool = True) -> None:
    """Remove a file/symlink or a whole directory tree (a symlink is unlinked, never followed)."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        _rmtree_force(path, ignore_errors=ignore_errors)


def prune_empty_parents(path: Path, roots: list[Path]) -> None:
    """Remove the empty folders left above a deleted path, stopping at (and keeping) each root."""
    try:
        resolved_roots = [r.resolve() for r in roots]
    except OSError:
        return
    parent = path.parent
    while True:
        try:
            if (
                parent.is_symlink()
                or not parent.is_dir()
                or parent.resolve() in resolved_roots
                or not any(parent.resolve().is_relative_to(r) for r in resolved_roots)
                or any(parent.iterdir())
            ):
                return
            parent.rmdir()
        except OSError:
            return
        parent = parent.parent


class CopyCancelledError(InterruptedError):
    """Raised when a cross-device directory copy is cancelled by the user."""


_COPY_CHUNK_BYTES = 1024 * 1024


def _dir_regular_bytes(src: Path) -> int:
    total = 0
    for root_s, _dirs_s, files_s in os.walk(src, followlinks=False):
        root_p = Path(root_s)
        for name in files_s:
            fp = root_p / name
            try:
                if not fp.is_symlink():
                    total += fp.lstat().st_size
            except OSError:
                pass
    return total


def _make_copy_fn(
    total_bytes: int,
    progress_cb: Callable[[int, int], None] | None,
    cancel_cb: Callable[[], bool] | None,
    *,
    with_stat: bool,
) -> Callable[[str | os.PathLike[str], str | os.PathLike[str]], None]:
    copied = 0

    def _copy_file(src_f: str | os.PathLike[str], dst_f: str | os.PathLike[str]) -> None:
        nonlocal copied
        if cancel_cb is not None and cancel_cb():
            raise CopyCancelledError("Copy cancelled")
        st = os.lstat(src_f)
        if stat.S_ISLNK(st.st_mode):
            os.symlink(os.readlink(src_f), dst_f)
            return
        if not stat.S_ISREG(st.st_mode):
            logging.warning("Skipping special file during copy: %s", src_f)
            return
        with open(src_f, "rb") as fin, open(dst_f, "wb") as fout:
            while True:
                if cancel_cb is not None and cancel_cb():
                    raise CopyCancelledError("Copy cancelled")
                buf = fin.read(_COPY_CHUNK_BYTES)
                if not buf:
                    break
                fout.write(buf)
                copied += len(buf)
                if progress_cb is not None:
                    progress_cb(copied, total_bytes)
        if with_stat:
            shutil.copystat(src_f, dst_f, follow_symlinks=True)

    return _copy_file


def _copytree_portable(
    src: Path,
    dst: Path,
    *,
    copy_fn: Callable[[str | os.PathLike[str], str | os.PathLike[str]], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
) -> None:
    """Copy a directory tree cross-device, tolerating non-Unix chmod/copystat/symlink limits."""
    src_resolved = src.resolve()
    visited: set[Path] = {src_resolved}
    do_copy = copy_fn or shutil.copyfile

    def _copy_dir(cur_src: Path, cur_dst: Path) -> None:
        if cancel_cb is not None and cancel_cb():
            raise CopyCancelledError("Copy cancelled")
        cur_dst.mkdir(parents=True, exist_ok=True)
        for item in cur_src.iterdir():
            if cancel_cb is not None and cancel_cb():
                raise CopyCancelledError("Copy cancelled")
            target = cur_dst / item.name
            if item.is_symlink():
                try:
                    os.symlink(os.readlink(item), target)
                except OSError as exc:
                    if exc.errno not in _NON_UNIX_PERM_ERRNOS:
                        raise
                    try:
                        resolved = item.resolve()
                    except OSError:
                        logging.warning("Skipping broken symlink %s on non-Unix filesystem", item)
                        continue
                    if not resolved.is_relative_to(src_resolved) or resolved in visited:
                        logging.warning("Skipping external/cyclic symlink %s on non-Unix filesystem", item)
                        continue
                    if resolved.is_file():
                        do_copy(resolved, target)
                        _safe_copystat(resolved, target, follow_symlinks=True)
                    elif resolved.is_dir():
                        visited.add(resolved)
                        try:
                            _copy_dir(resolved, target)
                        finally:
                            visited.discard(resolved)
            elif item.is_dir():
                try:
                    r_dir = item.resolve()
                except OSError:
                    r_dir = item
                if r_dir in visited:
                    continue
                visited.add(r_dir)
                try:
                    _copy_dir(item, target)
                finally:
                    visited.discard(r_dir)
                _safe_copystat(item, target, follow_symlinks=False)
            elif stat.S_ISREG(item.lstat().st_mode):
                do_copy(item, target)
                _safe_copystat(item, target, follow_symlinks=False)
            else:
                logging.warning("Skipping special file during copy: %s", item)
        _safe_copystat(cur_src, cur_dst, follow_symlinks=False)

    _copy_dir(src, dst)


def sync_filesystem(path: Path) -> None:
    """Flush dirty buffers of the filesystem containing *path* (Linux syncfs with os.sync fallback)."""
    import ctypes

    fd = os.open(str(path), os.O_RDONLY)
    try:
        try:
            libc = ctypes.CDLL("libc.so.6", use_errno=True)
            rc = libc.syncfs(fd)
            if rc != 0:
                err = ctypes.get_errno()
                raise OSError(err, os.strerror(err), str(path))
            return
        except (OSError, AttributeError) as exc:
            if isinstance(exc, OSError) and exc.errno not in (None, errno.ENOSYS):
                raise
        os.sync()
    finally:
        os.close(fd)


def move_dir_safely(
    src: Path,
    dst: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    total_bytes: int | None = None,
    stage_dir: Path | None = None,
    before_publish: Callable[[Path], None] | None = None,
) -> None:
    """Move a directory without ever leaving the only full copy at risk.

    Same filesystem: atomic rename. Across filesystems: copy everything first, publish
    the destination, flush the target filesystem via syncfs(), and only then delete the
    source. A copy or flush failure leaves the source untouched. A failure while deleting
    the source is only logged: the destination is already complete, so leftovers are
    preferable to data loss. With before_publish, the caller records the staged copy
    and owns removal of the cross-device source.
    """
    if cancel_cb is not None and cancel_cb():
        raise CopyCancelledError("Copy cancelled")
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    if stage_dir is None:
        # On-disk name shared with earlier releases.
        stage_dir = Path(tempfile.mkdtemp(prefix=".deckinstall-move-", dir=dst.parent))
    else:
        stage_dir.mkdir(mode=0o700)
    try:
        staged = stage_dir / "tree"
        use_chunked = progress_cb is not None or cancel_cb is not None
        expected_bytes = (
            total_bytes
            if total_bytes is not None
            else (_dir_regular_bytes(src) if progress_cb is not None else 0)
        )
        if progress_cb is not None:
            progress_cb(0, expected_bytes)
        try:
            if use_chunked:
                copy_with_stat = _make_copy_fn(expected_bytes, progress_cb, cancel_cb, with_stat=True)
                shutil.copytree(src, staged, symlinks=True, copy_function=copy_with_stat)
            else:
                shutil.copytree(src, staged, symlinks=True)
        except OSError as exc:
            if isinstance(exc, CopyCancelledError):
                raise
            if exc.errno not in _NON_UNIX_PERM_ERRNOS and not isinstance(exc, shutil.Error):
                raise
            _rmtree_force(staged)
            copy_no_stat = (
                _make_copy_fn(expected_bytes, progress_cb, cancel_cb, with_stat=False)
                if use_chunked
                else None
            )
            _copytree_portable(src, staged, copy_fn=copy_no_stat, cancel_cb=cancel_cb)
        if cancel_cb is not None and cancel_cb():
            raise CopyCancelledError("Copy cancelled")
        if before_publish is not None:
            before_publish(staged)
        # Point of no return: publishing dst commits the move; never cancel or leave src deleted after this.
        os.replace(staged, dst)
    finally:
        _rmtree_force(stage_dir, ignore_errors=True)
    sync_filesystem(dst.parent)
    if before_publish is not None:
        return  # The journal owns retirement of the original after commit.
    try:
        _rmtree_force(src)
    except OSError:
        logging.warning("Moved %s to %s but could not fully remove the source", src, dst, exc_info=True)


def move_file_safely(
    src: Path,
    dst: Path,
    *,
    progress_cb: Callable[[int, int], None] | None = None,
    cancel_cb: Callable[[], bool] | None = None,
    stage_dir: Path | None = None,
    before_publish: Callable[[Path], None] | None = None,
) -> None:
    """Move a single regular file with the same staging semantics as move_dir_safely."""
    if cancel_cb is not None and cancel_cb():
        raise CopyCancelledError("Copy cancelled")
    try:
        os.rename(src, dst)
        return
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
    total_bytes = src.lstat().st_size
    if progress_cb is not None:
        progress_cb(0, total_bytes)
    if stage_dir is not None:
        stage_dir.mkdir(mode=0o700)
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", suffix=".tmp", dir=stage_dir or dst.parent)
    tmp_path = Path(tmp_name)
    copied = 0
    try:
        with os.fdopen(tmp_fd, "wb", closefd=False) as fout, open(src, "rb") as fin:
            while True:
                if cancel_cb is not None and cancel_cb():
                    raise CopyCancelledError("Copy cancelled")
                buf = fin.read(_COPY_CHUNK_BYTES)
                if not buf:
                    break
                fout.write(buf)
                copied += len(buf)
                if progress_cb is not None:
                    progress_cb(copied, total_bytes)
            fout.flush()
            os.fsync(fout.fileno())
        _safe_copystat(src, tmp_path, follow_symlinks=True)
        if cancel_cb is not None and cancel_cb():
            raise CopyCancelledError("Copy cancelled")
        if before_publish is not None:
            before_publish(tmp_path)
        # Point of no return: once dst is replaced, finish without cancelling and unlink src.
        os.replace(tmp_path, dst)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    finally:
        os.close(tmp_fd)
        if stage_dir is not None:
            stage_dir.rmdir()
    sync_filesystem(dst.parent)
    if before_publish is not None:
        return  # The journal owns retirement of the original after commit.
    try:
        src.unlink()
    except OSError:
        logging.warning("Moved %s to %s but could not remove the source", src, dst, exc_info=True)


def copy_dir_no_symlinks(src_dir: Path, dst_dir: Path) -> None:
    """Copy a directory tree skipping symlinks."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for root_s, dirs_s, files_s in os.walk(src_dir, followlinks=False):
        rel = Path(root_s).relative_to(src_dir)
        target_sub = dst_dir / rel
        target_sub.mkdir(parents=True, exist_ok=True)
        for d in list(dirs_s):
            if (Path(root_s) / d).is_symlink():
                dirs_s.remove(d)
        for f in files_s:
            sf = Path(root_s) / f
            if not sf.is_symlink() and sf.is_file():
                shutil.copyfile(sf, target_sub / f)
                _safe_copystat(sf, target_sub / f, follow_symlinks=True)


def copy_or_move_dir_contents(src_dir: Path, dst_dir: Path, move: bool) -> None:
    """Copy or move all entries from src_dir into dst_dir, merging existing directories."""
    if src_dir.resolve() == dst_dir.resolve():
        return
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in src_dir.iterdir():
        target = dst_dir / item.name
        if move:
            if item.is_dir() and not item.is_symlink() and target.is_dir() and not target.is_symlink():
                copy_or_move_dir_contents(item, target, move=True)
                try:
                    item.rmdir()
                except OSError:
                    pass
                continue
            backup_path: Path | None = None
            if target.exists() or target.is_symlink():
                fd, bak_name = tempfile.mkstemp(
                    prefix=f".{target.name}.", suffix=".movebak", dir=str(dst_dir)
                )
                os.close(fd)
                backup_path = Path(bak_name)
                backup_path.unlink(missing_ok=True)
                os.rename(target, backup_path)
            try:
                if item.is_dir() and not item.is_symlink():
                    move_dir_safely(item, target)
                else:
                    try:
                        os.rename(item, target)
                    except OSError as exc:
                        if exc.errno != errno.EXDEV:
                            raise
                        if item.is_symlink():
                            try:
                                os.symlink(os.readlink(item), target)
                            except OSError as link_exc:
                                if link_exc.errno not in _NON_UNIX_PERM_ERRNOS:
                                    raise
                                logging.warning("Skipping symlink %s on non-Unix filesystem", item)
                        else:
                            atomic_copy_file(item, target)
                        item.unlink()
            except BaseException:
                if backup_path is not None and (backup_path.exists() or backup_path.is_symlink()):
                    try:
                        if not target.exists() and not target.is_symlink():
                            os.rename(backup_path, target)
                    except OSError as rb_exc:
                        logging.warning("Could not restore %s from %s during rollback: %s", target, backup_path, rb_exc)
                raise
            if backup_path is not None:
                remove_path_or_tree(backup_path)
        else:
            if item.is_symlink():
                if not target.exists() and not target.is_symlink():
                    try:
                        target.symlink_to(item.readlink())
                    except OSError as exc:
                        if exc.errno not in _NON_UNIX_PERM_ERRNOS:
                            raise
                        logging.warning("Skipping symlink %s on non-Unix filesystem %s", item, target)
            elif item.is_dir():
                if target.is_symlink() or (target.exists() and not target.is_dir()):
                    remove_path_or_tree(target)
                copy_or_move_dir_contents(item, target, move=False)
                _safe_copystat(item, target, follow_symlinks=False)
            else:
                if target.is_symlink() or target.is_dir():
                    remove_path_or_tree(target)
                atomic_copy_file(item, target)


_APPIMAGE_ENV_KEYS = ("APPIMAGE", "APPDIR", "ARGV0", "OWD", "APPIMAGE_EXTRACT_AND_RUN")
_PATH_ENV_KEYS = ("PATH", "LD_LIBRARY_PATH", "QT_PLUGIN_PATH")
# Set for home2play's own interpreter/Qt or API tokens; a game, installer or Steam must never inherit them.
_APP_ONLY_ENV_KEYS = (
    "PYTHONHOME",
    "PYTHONPATH",
    "PYTHONNOUSERSITE",
    "HOME2PLAY_STEAMGRIDDB_KEY",
    "DECKINSTALL_STEAMGRIDDB_KEY",
    "HOME2PLAY_GITHUB_TOKEN",
    "DECKINSTALL_GITHUB_TOKEN",
)


_INHIBIT_PROBE: list[str] = []  # the answer for this session (it does not change while the app runs)


# zipfile needs ZIP64 records, decided when an entry is opened for writing, for entries of 2 GiB or more.
ZIP64_ENTRY_BYTES = (1 << 31) - (64 << 20)


def needs_zip64(size: int) -> bool:
    """True when a ZIP entry of this size must be written with ZIP64 records (force_zip64)."""
    return size >= ZIP64_ENTRY_BYTES


def sleep_inhibit_problem_cached() -> str:
    """sleep_inhibit_problem(), asked once per session."""
    if not _INHIBIT_PROBE:
        _INHIBIT_PROBE.append(sleep_inhibit_problem())
    return _INHIBIT_PROBE[0]


def sleep_inhibit_problem(timeout: float = 5.0) -> str:
    """Why the PC cannot be kept awake while a game runs ("" when systemd-inhibit works).

    Runs the same request the game launcher makes, around a no-op command, so the answer
    matches what will happen when the game starts.
    """
    import shutil
    import subprocess

    exe = shutil.which("systemd-inhibit")
    if exe is None:
        return "systemd-inhibit is not installed"
    try:
        proc = subprocess.run(
            [exe, "--what=idle", "--mode=block", "--who=home2play", "--why=check", "true"],
            capture_output=True, text=True, timeout=timeout, check=False, env=clean_child_env(),
        )
    except subprocess.TimeoutExpired:
        return f"systemd-inhibit did not answer within {timeout:g} s"
    except OSError as exc:
        return str(exc)
    if proc.returncode == 0:
        return ""
    text = (proc.stderr or proc.stdout or "").strip()
    return text.splitlines()[0][:300] if text else f"systemd-inhibit exited with code {proc.returncode}"


_ACTIVE_INHIBITORS: set[Any] = set()
_INHIBITORS_LOCK = threading.Lock()
_INHIBITORS_ATEXIT = False


def _terminate_inhibitor_proc(proc: Any) -> None:
    import signal

    try:
        if proc.poll() is not None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            proc.terminate()
        try:
            proc.wait(timeout=1.0)
        except Exception:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                proc.wait(timeout=1.0)
            except Exception:
                pass
    except OSError:
        pass


def _cleanup_all_inhibitors() -> None:
    with _INHIBITORS_LOCK:
        procs = list(_ACTIVE_INHIBITORS)
        _ACTIVE_INHIBITORS.clear()
    for proc in procs:
        _terminate_inhibitor_proc(proc)


class SleepInhibitor:
    """Hold a systemd-logind sleep lock while allowing the screen to turn off naturally.

    Uses ``--what=sleep`` (not ``idle``), mirroring SteamOS Display-Off Downloads:
    Wi-Fi and storage stay active during long transfers while the desktop may still
    dim or turn off the display.
    """

    def __init__(self, reason: str = "LAN game transfer") -> None:
        self._reason = reason
        self._lock = threading.Lock()
        self._proc: Any = None

    @property
    def active(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def acquire(self) -> bool:
        import atexit
        import shutil
        import subprocess

        global _INHIBITORS_ATEXIT
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return True
            exe = shutil.which("systemd-inhibit")
            sleep_exe = shutil.which("sleep")
            if exe is None or sleep_exe is None:
                return False
            try:
                proc = subprocess.Popen(
                    [
                        exe,
                        "--what=sleep",
                        "--mode=block",
                        "--who=home2play",
                        f"--why={self._reason}",
                        sleep_exe,
                        "infinity",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    env=clean_child_env(),
                )
            except OSError:
                return False
            self._proc = proc
            with _INHIBITORS_LOCK:
                _ACTIVE_INHIBITORS.add(proc)
                if not _INHIBITORS_ATEXIT:
                    atexit.register(_cleanup_all_inhibitors)
                    _INHIBITORS_ATEXIT = True
            return True

    def release(self) -> None:
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is None:
            return
        with _INHIBITORS_LOCK:
            _ACTIVE_INHIBITORS.discard(proc)
        _terminate_inhibitor_proc(proc)

    def __enter__(self) -> SleepInhibitor:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def battery_percent_discharging(power_supply_dir: Path | None = None) -> int | None:
    """Return lowest discharging battery percentage (0-100), or None on AC / desktop."""
    root = power_supply_dir or Path("/sys/class/power_supply")
    if not root.is_dir():
        return None
    lowest: int | None = None
    try:
        entries = list(root.iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.startswith("BAT"):
            continue
        try:
            status = (entry / "status").read_text(encoding="utf-8").strip()
            if status != "Discharging":
                continue
            cap = int((entry / "capacity").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            continue
        if 0 <= cap <= 100 and (lowest is None or cap < lowest):
            lowest = cap
    return lowest


def is_battery_low(threshold: int = 20, power_supply_dir: Path | None = None) -> bool:
    """True when running on battery at or below *threshold* percent."""
    pct = battery_percent_discharging(power_supply_dir)
    return pct is not None and pct <= threshold


def clean_child_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for programs home2play starts (games, installers, Steam, the new AppImage).

    Drops the AppImage variables and home2play's own interpreter settings, and removes the
    AppImage mount from PATH/LD_LIBRARY_PATH/QT_PLUGIN_PATH, so children use the system's libraries.
    """
    env = dict(os.environ if base is None else base)
    appdir = env.get("APPDIR", "")
    for key in (*_APPIMAGE_ENV_KEYS, *_APP_ONLY_ENV_KEYS):
        env.pop(key, None)
    if appdir:
        appdir_clean = appdir.rstrip("/")
        appdir_prefix = appdir_clean + "/"
        for key in _PATH_ENV_KEYS:
            raw_val = env.get(key)
            if not raw_val:
                continue
            kept = [e for e in raw_val.split(":") if e != appdir_clean and not e.startswith(appdir_prefix)]
            if kept:
                env[key] = ":".join(kept)
            else:
                env.pop(key, None)
    return env
