"""Migrate Steam compatdata between internal storage and microSD."""

from __future__ import annotations

import logging
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

from .extractor import check_disk_space
from .fsutil import file_sha256
from .library import (
    fs_type_of,
    is_network_fs,
    is_under_mount_set,
    library_root_on_disk,
    network_mount_paths,
    supports_unix_prefixes,
)
from .steam_paths import SteamPaths, dir_size_bytes, read_library_paths
from .steam_prefixes import _raise_oserror
from .steam_vdf import _steam_transaction_lock

_MOUNT_CONTAINER_PREFIXES = frozenset({"/", "/run", "/run/media", "/media", "/mnt", "/var/mnt"})


def _is_path_on_mounted_volume(path: Path, mount_root: Path | None = None) -> bool:
    """Return True if path resides on a mounted volume distinct from mount_root/system roots."""
    try:
        if path.is_symlink() or not path.exists():
            return False
        if os.path.ismount(path):
            return True
        if mount_root is not None and mount_root.exists():
            return path.stat().st_dev != mount_root.stat().st_dev
        cur = path
        while cur != cur.parent and str(cur) not in _MOUNT_CONTAINER_PREFIXES:
            if os.path.ismount(cur):
                return True
            cur = cur.parent
    except OSError:
        return False
    return False


def list_microsd_compatdata_targets(
    media_root: Path | None = None,
    steam_root: Path | None = None,
) -> list[Path]:
    """Return candidate compatdata directories on Unix-capable mounted removable volumes."""
    search_roots = (
        [media_root]
        if media_root is not None
        else [Path("/run/media"), Path("/media"), Path("/mnt"), Path("/var/mnt")]
    )
    net_mounts = network_mount_paths()
    skip_names = {"lost+found", "System Volume Information"}
    volume_roots: list[Path] = []
    seen_roots: set[Path] = set()
    for root in search_roots:
        if is_under_mount_set(root, net_mounts):
            continue
        if not root.is_dir():
            continue
        try:
            rroot = root.resolve()
        except OSError:
            rroot = root
        if rroot in seen_roots or is_under_mount_set(rroot, net_mounts):
            continue
        seen_roots.add(rroot)
        try:
            with os.scandir(root) as it:
                names = sorted(e.name for e in it)
        except OSError:
            names = []
        for name in names:
            if name.startswith(".") or name in skip_names:
                continue
            entry = root / name
            if entry in net_mounts or (rroot / name) in net_mounts:
                continue
            if entry.is_symlink() or not entry.is_dir():
                continue
            if _is_path_on_mounted_volume(entry, mount_root=root):
                volume_roots.append(entry)
                continue
            try:
                rentry = entry.resolve()
            except OSError:
                rentry = entry
            if is_under_mount_set(rentry, net_mounts):
                continue
            try:
                with os.scandir(entry) as sub_it:
                    sub_names = sorted(e.name for e in sub_it)
            except OSError:
                continue
            for sub_name in sub_names:
                if sub_name.startswith(".") or sub_name in skip_names:
                    continue
                sub = entry / sub_name
                if sub in net_mounts or (rentry / sub_name) in net_mounts:
                    continue
                if sub.is_symlink() or not sub.is_dir():
                    continue
                if _is_path_on_mounted_volume(sub, mount_root=root):
                    volume_roots.append(sub)

    if steam_root is not None:
        steam_dev: int | None
        try:
            steam_dev = steam_root.stat().st_dev
        except OSError:
            steam_dev = None
        for lib_path in read_library_paths(steam_root):
            if is_under_mount_set(lib_path, net_mounts) or lib_path.is_symlink():
                continue
            try:
                lib_dev = lib_path.stat().st_dev
            except OSError:
                continue
            if steam_dev is None:
                continue
            if (
                lib_path.is_dir()
                and lib_dev != steam_dev
                and _is_path_on_mounted_volume(lib_path)
            ):
                volume_roots.append(lib_path)

    targets: list[Path] = []
    seen: set[Path] = set()
    for vol in volume_roots:
        if not supports_unix_prefixes(fs_type_of(vol)):
            continue
        target = (
            vol / "steamapps" / "compatdata"
            if (vol / "steamapps").is_dir()
            else library_root_on_disk(vol) / "compatdata"
        )
        try:
            key = Path(os.path.realpath(target))
        except OSError:
            key = target
        if key not in seen:
            seen.add(key)
            targets.append(target)
    targets.sort(key=lambda p: str(p))
    return targets


def get_compatdata_migration_state(paths: SteamPaths, appid_u32: int) -> tuple[str, Path | None]:
    """Return (state, target_path) for compatdata/<appid_u32>: local, microsd, symlink, broken_symlink, or missing."""
    compat_path = paths.compatdata_dir / str(appid_u32)
    if compat_path.is_symlink():
        target = Path(os.path.realpath(compat_path))
        if target.is_dir():
            state = "microsd" if _is_path_on_mounted_volume(target) else "symlink"
            return state, target
        return "broken_symlink", target
    if compat_path.is_dir():
        return "local", compat_path
    return "missing", None


def _verify_compatdata_copy(source: Path, target: Path) -> None:
    """Verify every directory, regular file and symlink before removing a prefix's original copy."""
    def fingerprint(root: Path) -> dict[str, tuple[str, str]]:
        entries: dict[str, tuple[str, str]] = {}
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise_oserror):
            for name in dirnames + filenames:
                path = Path(dirpath) / name
                rel = path.relative_to(root).as_posix()
                mode = path.lstat().st_mode
                if stat.S_ISLNK(mode):
                    entries[rel] = ("symlink", os.readlink(path))
                elif stat.S_ISDIR(mode):
                    entries[rel] = ("dir", "")
                elif stat.S_ISREG(mode):
                    entries[rel] = ("file", file_sha256(path))
                else:
                    raise RuntimeError(f"Unsupported prefix file: {path}")
        return entries

    if fingerprint(source) != fingerprint(target):
        raise RuntimeError("Prefix copy verification failed; the original prefix was preserved")


def _validate_migration_appid(appid_u32: int) -> None:
    if isinstance(appid_u32, bool) or not isinstance(appid_u32, int) or not 1 <= appid_u32 <= 0xFFFFFFFF:
        raise ValueError(f"Invalid compatdata AppID: {appid_u32!r}")


def migrate_compatdata_to_microsd(
    paths: SteamPaths,
    appid_u32: int,
    target_compat_root: Path,
    verify_mounted: bool = True,
) -> Path:
    """Move compatdata/<appid_u32> to microSD and symlink it, keeping shadercache on NVMe."""
    _validate_migration_appid(appid_u32)
    net_mounts = network_mount_paths()
    if is_under_mount_set(target_compat_root, net_mounts):
        raise ValueError(
            f"Target path is on a network mount and cannot host Steam compatdata: {target_compat_root}"
        )
    target_compat_root = target_compat_root.resolve()
    if is_under_mount_set(target_compat_root, net_mounts):
        raise ValueError(
            f"Target path is on a network mount and cannot host Steam compatdata: {target_compat_root}"
        )
    with _steam_transaction_lock(paths.shortcuts_vdf):
        src_compat = paths.compatdata_dir / str(appid_u32)
        if src_compat.is_symlink():
            raise ValueError(f"compatdata/{appid_u32} is already a symlink: {src_compat}")
        if not src_compat.is_dir():
            raise FileNotFoundError(f"compatdata/{appid_u32} does not exist: {src_compat}")
        if target_compat_root.resolve().is_relative_to(src_compat.resolve()):
            raise ValueError("Migration destination cannot be inside the source prefix")
        probe = target_compat_root
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        fstype = fs_type_of(probe)
        if not supports_unix_prefixes(fstype):
            if is_network_fs(fstype):
                raise ValueError(
                    f"Target filesystem '{fstype}' is a network mount and cannot host Steam compatdata: "
                    f"{target_compat_root}"
                )
            raise ValueError(
                f"Target filesystem '{fstype}' does not support Wine symlinks/permissions: {target_compat_root}"
            )
        if verify_mounted:
            if not _is_path_on_mounted_volume(probe):
                raise ValueError(f"Target is not on a mounted volume: {target_compat_root}")
        target_compat_root.mkdir(parents=True, exist_ok=True)
        dst_compat = target_compat_root / str(appid_u32)
        if dst_compat.exists() or dst_compat.is_symlink():
            raise FileExistsError(f"Destination already exists: {dst_compat}")

        needed_bytes = dir_size_bytes(src_compat)
        check_disk_space(target_compat_root, needed_bytes)

        stage_dir = Path(
            tempfile.mkdtemp(prefix=f".{appid_u32}.", suffix=".stage", dir=str(target_compat_root))
        )
        staged_compat = stage_dir / str(appid_u32)
        backup_local = paths.compatdata_dir / f".{appid_u32}.{int(time.time())}.{os.getpid()}.migrate.bak"
        moved_to_dst = False
        try:
            shutil.copytree(src_compat, staged_compat, symlinks=True)
            _verify_compatdata_copy(src_compat, staged_compat)
            staged_compat.rename(dst_compat)
            moved_to_dst = True
        except Exception:
            shutil.rmtree(stage_dir, ignore_errors=True)
            if moved_to_dst:
                shutil.rmtree(dst_compat, ignore_errors=True)
            raise
        try:
            stage_dir.rmdir()
        except OSError:
            pass

        try:
            src_compat.rename(backup_local)
        except Exception:
            shutil.rmtree(dst_compat, ignore_errors=True)
            raise

        try:
            src_compat.symlink_to(dst_compat)
        except Exception:
            try:
                if src_compat.is_symlink():
                    src_compat.unlink()
            except OSError:
                pass
            try:
                backup_local.rename(src_compat)
            except OSError as rb_exc:
                logging.warning(
                    "Could not restore %s from %s during compatdata rollback: %s",
                    src_compat, backup_local, rb_exc,
                )
            shutil.rmtree(dst_compat, ignore_errors=True)
            raise

        shutil.rmtree(backup_local, ignore_errors=True)
        return dst_compat


def restore_compatdata_from_microsd(
    paths: SteamPaths,
    appid_u32: int,
    remove_microsd_copy: bool = True,
) -> Path:
    """Restore a symlinked compatdata/<appid_u32> back to local NVMe storage atomically."""
    _validate_migration_appid(appid_u32)
    with _steam_transaction_lock(paths.shortcuts_vdf):
        compat_link = paths.compatdata_dir / str(appid_u32)
        if not compat_link.is_symlink():
            raise ValueError(f"compatdata/{appid_u32} is not a migrated symlink: {compat_link}")
        src_microsd = Path(os.path.realpath(compat_link))
        if not src_microsd.is_dir():
            raise FileNotFoundError(f"Migrated compatdata target not found: {src_microsd}")
        if (
            src_microsd.name != str(appid_u32)
            or paths.compatdata_dir.resolve().is_relative_to(src_microsd)
            or not ((src_microsd / "pfx" / "drive_c").is_dir() or (src_microsd / "drive_c").is_dir())
        ):
            raise ValueError(f"Symlink target is not a migrated game prefix: {src_microsd}")

        needed_bytes = dir_size_bytes(src_microsd)
        check_disk_space(paths.compatdata_dir, needed_bytes)

        stage_dir = Path(
            tempfile.mkdtemp(prefix=f".{appid_u32}.", suffix=".restore", dir=str(paths.compatdata_dir))
        )
        staged_local = stage_dir / str(appid_u32)
        try:
            shutil.copytree(src_microsd, staged_local, symlinks=True)
            _verify_compatdata_copy(src_microsd, staged_local)
        except Exception:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        compat_link.unlink()
        try:
            staged_local.rename(compat_link)
        except Exception:
            try:
                compat_link.symlink_to(src_microsd)
            except OSError as rb_exc:
                logging.warning(
                    "Could not restore symlink %s -> %s during compatdata rollback: %s",
                    compat_link, src_microsd, rb_exc,
                )
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

        try:
            stage_dir.rmdir()
        except OSError:
            pass

        if remove_microsd_copy:
            shutil.rmtree(src_microsd, ignore_errors=True)
        return compat_link
