"""Runtime installer: downloads, checksum verification, atomic publish, and removal."""

from __future__ import annotations

import contextlib
import hashlib
import inspect
import json
import logging
import os
import re
import shutil
import stat
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator
from functools import wraps
from pathlib import Path
from typing import Any, ParamSpec, TypeVar

import requests

from . import runtime_catalog as _cat
from .fsutil import atomic_write_bytes, atomic_write_text, file_lock, file_sha256
from .runtime_catalog import (
    _ALLOWED_UMU_DB_HOSTS,
    _MANAGED_MARKER,
    _MANGOHUD_LAYERS,
    MANGOHUD_RELEASES_API,
    OPTISCALER_RELEASES_API,
    UMU_DATABASE_TTL_SECONDS,
    UMU_DATABASE_URL,
    UMU_RELEASES_LATEST_URL,
    UPDATE_CACHE_TTL_SECONDS,
    USER_AGENT,
    ProgressCallback,
    ProgressCb,
    ProtonIntegrityReport,
    _all_compat_tool_dirs,
    _extract_github_asset_sha256,
    _find_release_asset,
    _find_release_checksum_asset,
    _has_optiscaler_dll,
    _mangohud_layers,
    _parse_umu_proton_version,
    _runtime_temp_prefix,
    _sanitize_asset_name,
    get_user_vulkan_layer_dir,
    is_system_compat_tool,
    validate_proton_integrity,
)
from .umu_index import _validate_umu_csv_header

_P = ParamSpec("_P")


_T = TypeVar("_T")


def _serialize_runtime(name: str) -> Callable[[Callable[_P, _T]], Callable[_P, _T]]:
    """Share a lock across installs, repairs and removal of the same runtime."""
    def decorate(fn: Callable[_P, _T]) -> Callable[_P, _T]:
        @wraps(fn)
        def locked(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            with file_lock(_cat.get_runtime_dir() / ".locks" / f"{name}.lock"):
                return fn(*args, **kwargs)

        return locked

    return decorate


def _write_mangohud_layers(layers: dict[str, str]) -> None:
    """Install both Vulkan manifests, restoring the originals if either write fails."""
    layer_dir = get_user_vulkan_layer_dir()
    layer_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.ExitStack() as rollback:
        for name, content in layers.items():
            path = layer_dir / name
            if path.is_symlink():
                raise ValueError(f"Refusing to replace a symlinked Vulkan layer: {path}")
            previous = path.read_bytes() if path.is_file() else None
            atomic_write_text(path, content)
            if previous is None:
                rollback.callback(path.unlink, missing_ok=True)
            else:
                rollback.callback(atomic_write_bytes, path, previous)
        rollback.pop_all()


def _pick_mangohud_asset(release: dict[str, Any]) -> dict[str, Any]:
    for asset in release.get("assets") or []:
        name = str(asset.get("name", "")) if isinstance(asset, dict) else ""
        if re.fullmatch(r"MangoHud-[\w.+-]+\.tar\.gz", name) and "Source" not in name:
            return asset
    raise RuntimeError("No MangoHud binary package in the latest GitHub release.")


@_serialize_runtime("mangohud")
def ensure_mangohud(force_update: bool = False, progress_cb: ProgressCb | None = None) -> Path:
    """Install (or update) the official MangoHud from GitHub for this user, on any distro, without root.

    Distro packages can be built without NVIDIA support (Debian/Ubuntu "DFSG": NVML removed), so
    home2play always uses the upstream build: libraries under runtime/mangohud and the Vulkan
    layer manifests in ~/.local/share/vulkan/implicit_layer.d, which win over a system MangoHud.
    """
    mh_dir = _cat.get_mangohud_dir()
    mh_dir.parent.mkdir(parents=True, exist_ok=True)
    if mh_dir.is_symlink():
        raise ValueError(f"Refusing a symlinked MangoHud directory: {mh_dir}")
    if not force_update:
        try:
            layers = _mangohud_layers(mh_dir, mh_dir)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            logging.debug("MangoHud cache at %s is incomplete (%s); redownloading", mh_dir, exc)
        else:
            _write_mangohud_layers(layers)
            return mh_dir
    _emit_progress(progress_cb, "Checking latest MangoHud release...", 0)
    release = _cat._fetch_json(MANGOHUD_RELEASES_API)
    if not isinstance(release, dict):
        raise RuntimeError("Unexpected GitHub release response for MangoHud.")
    tag = str(release.get("tag_name", "")).strip()
    asset = _pick_mangohud_asset(release)
    asset_name = _sanitize_asset_name(str(asset["name"]))
    with tempfile.TemporaryDirectory(prefix=_runtime_temp_prefix("mangohud"), dir=str(mh_dir.parent)) as tmp:
        tmp_path = Path(tmp)
        archive = tmp_path / asset_name
        _download_file(str(asset.get("browser_download_url", "")), archive, asset_name, progress_cb)
        _verify_release_asset_integrity(release, asset, archive, tmp_path, label="MangoHud")
        _emit_progress(progress_cb, "Extracting MangoHud...", 90)
        outer, inner = tmp_path / "outer", tmp_path / "pkg"
        outer.mkdir()
        inner.mkdir()
        _safe_extract_tar(archive, outer)
        package = next(outer.rglob("MangoHud-package.tar"), None)
        if package is None:
            raise RuntimeError("MangoHud-package.tar missing from the MangoHud release.")
        _safe_extract_tar(package, inner)
        staged = tmp_path / "mangohud"
        (staged / "layers").mkdir(parents=True)
        for json_name, lib in _MANGOHUD_LAYERS:
            src_lib = inner / "usr" / "lib" / "mangohud" / lib
            if not (src_lib / "libMangoHud.so").is_file():
                raise RuntimeError(f"MangoHud release has no {lib}/libMangoHud.so.")
            shutil.copytree(src_lib, staged / lib, symlinks=False)
            shutil.copy2(inner / "usr" / "share" / "vulkan" / "implicit_layer.d" / json_name, staged / "layers")
        layers = _mangohud_layers(staged, mh_dir)
        with _publish_runtime_directory(staged, mh_dir, lock_name="mangohud"):
            _write_mangohud_layers(layers)

    def _record(versions: dict[str, Any]) -> None:
        versions["mangohud_installed_version"] = tag
        versions["mangohud_latest_version"] = tag
        versions["mangohud_last_check"] = int(time.time())

    _cat._update_versions(_record)
    _emit_progress(progress_cb, f"MangoHud {tag} installed.", 100)
    return mh_dir


@_serialize_runtime("mangohud")
def uninstall_mangohud() -> bool:
    """Remove home2play's official MangoHud and its user layers (a layer pointing elsewhere is kept)."""
    mh_dir = _cat.get_mangohud_dir()
    mh_resolved = mh_dir.resolve()
    removed = False
    layer_names = (*[json_name for json_name, _lib in _MANGOHUD_LAYERS], "MangoHud.json")
    layer_dir = get_user_vulkan_layer_dir()
    for json_name in layer_names:
        layer = layer_dir / json_name
        if layer.is_symlink():
            continue
        try:
            data = json.loads(layer.read_text(encoding="utf-8"))
            ours = Path(str(data["layer"]["library_path"])).resolve().is_relative_to(mh_resolved)
        except (OSError, ValueError, KeyError, TypeError):
            ours = False
        if ours:
            layer.unlink(missing_ok=True)
            removed = True
    if mh_dir.is_dir() and not mh_dir.is_symlink():
        shutil.rmtree(mh_dir)
        removed = True

    def _forget(versions: dict[str, Any]) -> None:
        versions.pop("mangohud_installed_version", None)

    _cat._update_versions(_forget)
    return removed


def _remove_runtime_dir(path: Path, version_keys: tuple[str, ...] = ()) -> bool:
    """Remove a runtime folder that home2play downloaded (never a symlink)."""
    if not path.is_dir() or path.is_symlink():
        return False
    shutil.rmtree(path)

    def _forget(versions: dict[str, Any]) -> None:
        for key in version_keys:
            versions.pop(key, None)

    if version_keys:
        _cat._update_versions(_forget)
    return True


@_serialize_runtime("umu")
def uninstall_umu_run() -> bool:
    """Remove the portable umu-run (installed again by "Update runtimes" or the next launch)."""
    return _remove_runtime_dir(_cat.get_umu_dir(), ("umu_installed_version",))


def uninstall_steamrt4() -> bool:
    """Remove umu's Steam Runtime 4 (umu downloads it again on the next launch)."""
    return _remove_runtime_dir(_cat.get_steamrt4_dir())


@_serialize_runtime("optiscaler")
def uninstall_optiscaler_package() -> bool:
    """Remove the downloaded OptiScaler package (games keep the copy installed in their folder)."""
    return _remove_runtime_dir(_cat.get_optiscaler_dir().parent, ("optiscaler_installed_version",))


def remove_runtime_leftover(
    path: Path, *, discard: Callable[[Callable[[Path], None]], None] | None = None,
) -> bool:
    """Serialize deletion with the installer that owns the workspace."""
    lock = _cat.find_runtime_leftovers().get(path)
    if lock is None:
        return False
    with file_lock(_cat.get_runtime_dir() / ".locks" / f"{lock}.lock"):
        if _cat.find_runtime_leftovers().get(path) != lock:
            return False
        if discard is None:
            shutil.rmtree(path)
        else:
            discard(shutil.rmtree)
        return True


def _emit_progress(
    progress_cb: ProgressCallback | None, message: str, percent: int
) -> None:
    if progress_cb is not None:
        progress_cb(message, max(0, min(100, percent)))


_MAX_DOWNLOAD_BYTES = 4 * 1024 * 1024 * 1024


_DOWNLOAD_MAX_ATTEMPTS = 3


_DOWNLOAD_RETRY_DELAYS = (1.0, 3.0)


_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", re.IGNORECASE)


def _parse_content_range(header: str | None) -> tuple[int, int, int | None] | None:
    """Parse an HTTP Content-Range header into (start, end, total_or_none)."""
    if not header:
        return None
    match = _CONTENT_RANGE_RE.match(header)
    if not match:
        return None
    start = int(match.group(1))
    end = int(match.group(2))
    total = None if match.group(3) == "*" else int(match.group(3))
    if start > end or (total is not None and end >= total):
        return None
    return start, end, total


def _download_file(
    url: str,
    dest: Path,
    label: str,
    progress_cb: ProgressCallback | None = None,
    timeout: float | tuple[float, float] = 60,
    max_bytes: int = _MAX_DOWNLOAD_BYTES,
) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.unlink(missing_ok=True)
    req_timeout: float | tuple[float, float] = (
        timeout if isinstance(timeout, tuple) else (min(10.0, float(timeout)), float(timeout))
    )
    known_total = 0
    last_exc: Exception | None = None
    _emit_progress(progress_cb, f"Downloading {label}...", 0)

    for attempt in range(_DOWNLOAD_MAX_ATTEMPTS):
        if attempt > 0:
            delay = _DOWNLOAD_RETRY_DELAYS[min(attempt - 1, len(_DOWNLOAD_RETRY_DELAYS) - 1)]
            time.sleep(delay)

        partial_size = dest.stat().st_size if attempt > 0 and dest.exists() else 0
        headers: dict[str, str] = {"User-Agent": USER_AGENT}
        if partial_size > 0:
            headers["Range"] = f"bytes={partial_size}-"

        try:
            with _cat._request_github_with_validated_redirects(
                url,
                headers=headers,
                stream=True,
                timeout=req_timeout,
            ) as resp:
                status = resp.status_code if isinstance(resp.status_code, int) else 200
                if status == 429 or 500 <= status < 600:
                    last_exc = requests.HTTPError(f"HTTP {status} for {url}", response=resp)
                    if attempt < _DOWNLOAD_MAX_ATTEMPTS - 1:
                        continue
                    resp.raise_for_status()
                    raise last_exc

                if status == 416 and partial_size > 0:
                    dest.unlink(missing_ok=True)
                    known_total = 0
                    last_exc = requests.HTTPError(f"HTTP 416 for {url}", response=resp)
                    if attempt < _DOWNLOAD_MAX_ATTEMPTS - 1:
                        continue
                    resp.raise_for_status()
                    raise last_exc

                if status >= 400:
                    resp.raise_for_status()
                    raise requests.HTTPError(f"HTTP {status} for {url}", response=resp)

                if status == 206 and partial_size > 0:
                    cr_raw = resp.headers.get("Content-Range")
                    parsed_cr = _parse_content_range(cr_raw)
                    if (
                        parsed_cr is None
                        or parsed_cr[0] != partial_size
                        or (known_total > 0 and parsed_cr[2] != known_total)
                    ):
                        dest.unlink(missing_ok=True)
                        known_total = 0
                        last_exc = RuntimeError(f"Incoherent Content-Range for {label}: {cr_raw!r}")
                        if attempt < _DOWNLOAD_MAX_ATTEMPTS - 1:
                            continue
                        raise last_exc
                    if known_total == 0 and parsed_cr[2] is not None:
                        known_total = parsed_cr[2]
                    total = known_total
                    downloaded = partial_size
                    open_mode = "ab"
                else:
                    # 200 OK (or server ignored Range): start fresh from byte 0.
                    total_raw = resp.headers.get("Content-Length")
                    total = int(total_raw) if total_raw and total_raw.isdigit() else 0
                    if total > 0:
                        known_total = total
                    downloaded = 0
                    open_mode = "wb"

                if total > max_bytes:
                    raise RuntimeError(
                        f"Download for {label} exceeds maximum size limit ({max_bytes} bytes)."
                    )

                last_pct = min(99, int((downloaded * 100) / total)) if total > 0 and downloaded > 0 else -1
                with open(dest, open_mode) as handle:
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        downloaded += len(chunk)
                        if downloaded > max_bytes:
                            raise RuntimeError(
                                f"Download for {label} exceeds maximum size limit ({max_bytes} bytes)."
                            )
                        handle.write(chunk)
                        if total > 0:
                            pct = min(99, int((downloaded * 100) / total))
                            if pct != last_pct:
                                last_pct = pct
                                _emit_progress(progress_cb, f"Downloading {label}...", pct)
            _emit_progress(progress_cb, f"Downloaded {label}.", 100)
            return
        except (
            requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.ReadTimeout,
        ) as exc:
            last_exc = exc
            if attempt >= _DOWNLOAD_MAX_ATTEMPTS - 1:
                raise

    if last_exc is not None:
        raise last_exc


_MAX_RUNTIME_TAR_ENTRIES = 50_000


_MAX_RUNTIME_TAR_FILE_BYTES = 1024 * 1024 * 1024


_MAX_RUNTIME_TAR_TOTAL_BYTES = 4 * 1024 * 1024 * 1024


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    """Safely extract a tar/tar.gz archive preventing path traversal, bombs, and special files."""
    dest_resolved = dest_dir.resolve()
    total_bytes = 0
    members: list[tarfile.TarInfo] = []
    with tarfile.open(tar_path, "r:*") as tf:
        for idx, member in enumerate(tf):
            if idx >= _MAX_RUNTIME_TAR_ENTRIES:
                raise RuntimeError("Archive exceeds maximum allowed entry count.")
            member_path = Path(member.name)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise RuntimeError(f"Unsafe archive member path: {member.name}")
            if member.isdev() or member.isfifo() or member.ischr() or member.isblk():
                raise RuntimeError(f"Unsafe archive special file: {member.name}")
            target_path = (dest_resolved / member_path).resolve()
            if target_path != dest_resolved and dest_resolved not in target_path.parents:
                raise RuntimeError(f"Archive member escapes destination: {member.name}")
            if member.issym() or member.islnk():
                link_target = Path(member.linkname)
                if link_target.is_absolute():
                    raise RuntimeError(f"Unsafe archive link target: {member.linkname}")
                base = target_path.parent if member.issym() else dest_resolved
                resolved_link = (base / link_target).resolve()
                if resolved_link != dest_resolved and dest_resolved not in resolved_link.parents:
                    raise RuntimeError(f"Unsafe archive link target: {member.linkname}")
            elif member.isfile():
                if member.size > _MAX_RUNTIME_TAR_FILE_BYTES:
                    raise RuntimeError(f"Archive member exceeds maximum allowed size: {member.name}")
                total_bytes += max(0, int(member.size))
                if total_bytes > _MAX_RUNTIME_TAR_TOTAL_BYTES:
                    raise RuntimeError("Archive exceeds maximum allowed total uncompressed size.")
            member.mode &= 0o777
            members.append(member)
        if callable(getattr(tarfile, "data_filter", None)):
            tf.extractall(dest_dir, members=members, filter="data")
        else:
            for member in members:
                # Earlier archive entries may have introduced links since the
                # initial inspection. Re-resolve every destination and link
                # target immediately before extracting on older Python builds.
                target = (dest_resolved / member.name).resolve()
                if not target.is_relative_to(dest_resolved):
                    raise RuntimeError(f"Archive member escapes destination: {member.name}")
                if member.issym() or member.islnk():
                    base = target.parent if member.issym() else dest_resolved
                    if not (base / member.linkname).resolve().is_relative_to(dest_resolved):
                        raise RuntimeError(f"Unsafe archive link target: {member.linkname}")
                if "filter" in inspect.signature(tf.extract).parameters:
                    tf.extract(member, dest_dir, filter="fully_trusted")
                else:
                    tf.extract(member, dest_dir)


def _verify_sha512(file_path: Path, checksum_text: str) -> None:
    entries: list[tuple[str, str]] = []
    for raw_line in checksum_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = re.match(r"^([0-9a-fA-F]{128})(?:\s+[* ]?(.+))?$", line)
        if match:
            digest_hex = match.group(1).lower()
            entry_name = Path((match.group(2) or "").strip()).name
            entries.append((digest_hex, entry_name))

    if not entries:
        raise RuntimeError("Invalid .sha512sum file format.")

    expected: str | None = None
    for digest_hex, entry_name in entries:
        if entry_name == file_path.name:
            expected = digest_hex
            break

    if expected is None:
        if len(entries) == 1:
            expected = entries[0][0]
        else:
            raise RuntimeError(
                f"No SHA-512 entry matching {file_path.name!r} in .sha512sum."
            )

    digest = hashlib.sha512()
    with open(file_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    actual = digest.hexdigest().lower()
    if actual != expected:
        raise RuntimeError(
            f"SHA-512 checksum mismatch for {file_path.name}: expected {expected}, got {actual}"
        )


def _verify_sha256(file_path: Path, checksum_text_or_hex: str) -> None:
    """Verify file_path against a raw 64-hex SHA-256 digest or a SHA256SUMS-formatted text."""
    text = checksum_text_or_hex.strip()
    if re.fullmatch(r"[0-9a-fA-F]{64}", text):
        expected = text.lower()
    else:
        entries: list[tuple[str, str]] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            match = re.match(r"^([0-9a-fA-F]{64})(?:\s+[* ]?(.+))?$", line)
            if match:
                digest_hex = match.group(1).lower()
                entry_name = Path((match.group(2) or "").strip()).name
                entries.append((digest_hex, entry_name))
        if not entries:
            raise RuntimeError("Invalid SHA-256 checksum format.")
        expected_opt: str | None = None
        for digest_hex, entry_name in entries:
            if entry_name == file_path.name:
                expected_opt = digest_hex
                break
        if expected_opt is None:
            if len(entries) == 1:
                expected_opt = entries[0][0]
            else:
                raise RuntimeError(f"No SHA-256 entry matching {file_path.name!r}.")
        expected = expected_opt

    actual = file_sha256(file_path).lower()
    if actual != expected:
        raise RuntimeError(
            f"SHA-256 checksum mismatch for {file_path.name}: expected {expected}, got {actual}"
        )


def _verify_release_asset_integrity(
    release: dict[str, Any],
    asset: dict[str, Any],
    downloaded_path: Path,
    tmp_dir: Path,
    *,
    label: str,
    require_checksum: bool = True,
) -> None:
    """Verify downloaded asset against GitHub digest or a published checksum file.

    A download with no SHA-256/SHA-512 to check against is refused (RuntimeError) and the
    installed version is kept: the size alone does not show the file is the published one.
    ``require_checksum=False`` exists only for a manual, explicitly confirmed exception.
    """
    raw_size = asset.get("size")
    if isinstance(raw_size, int) and not isinstance(raw_size, bool) and raw_size > 0:
        actual_size = downloaded_path.stat().st_size
        if actual_size != raw_size:
            raise RuntimeError(
                f"Downloaded {label} size mismatch: expected {raw_size} bytes, got {actual_size}."
            )

    sha256_digest = _extract_github_asset_sha256(asset)
    if sha256_digest:
        _verify_sha256(downloaded_path, sha256_digest)
        return

    found = _find_release_checksum_asset(release, downloaded_path.name)
    if found is not None:
        cs_asset, algo = found
        cs_url = str(cs_asset.get("browser_download_url", ""))
        cs_name = _sanitize_asset_name(str(cs_asset.get("name", f"{downloaded_path.name}.{algo}")))
        cs_path = tmp_dir / cs_name
        _download_file(cs_url, cs_path, cs_name)
        cs_text = cs_path.read_text(encoding="utf-8", errors="ignore")
        if algo == "sha512":
            _verify_sha512(downloaded_path, cs_text)
        else:
            _verify_sha256(downloaded_path, cs_text)
        return

    if require_checksum:
        raise RuntimeError(
            f"No checksum published for {label} ({downloaded_path.name}); not installed, "
            "the current version is kept."
        )
    logging.warning(
        "No checksum metadata published for %s (%s); verified size only (manual exception).",
        label,
        downloaded_path.name,
    )


@_serialize_runtime("umu")
def ensure_umu_run(
    force_update: bool = False,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    """Ensure portable umu-run is installed and executable, preferring system umu-run when present."""
    if not force_update:
        sys_umu = _cat.find_system_umu_run()
        if sys_umu is not None:
            return sys_umu
    umu_run = _cat.get_umu_run_path()
    if umu_run.is_file() and not force_update:
        if not os.access(umu_run, os.X_OK):
            umu_run.chmod(umu_run.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return umu_run

    _emit_progress(progress_cb, "Checking latest umu-launcher release...", 0)
    release = _cat._fetch_json(UMU_RELEASES_LATEST_URL)
    if not isinstance(release, dict):
        raise RuntimeError("Unexpected GitHub release response for umu-launcher.")
    tag = str(release.get("tag_name", "")).strip()
    assets = release.get("assets", [])
    zipapp_asset: dict[str, Any] | None = None
    if isinstance(assets, list):
        for asset in assets:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name", ""))
            if name.startswith("umu-launcher-") and name.endswith("-zipapp.tar"):
                zipapp_asset = asset
                break
    if zipapp_asset is None:
        raise RuntimeError("Could not find umu-launcher-*-zipapp.tar in latest release.")

    download_url = str(zipapp_asset.get("browser_download_url", ""))
    asset_name = _sanitize_asset_name(str(zipapp_asset.get("name", "umu-launcher-zipapp.tar")))
    if not download_url:
        raise RuntimeError("umu-launcher zipapp asset is missing download URL.")

    umu_dir = _cat.get_umu_dir()
    umu_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=_runtime_temp_prefix("umu"), dir=str(_cat.get_runtime_dir())) as tmp_dir:
        tmp_path = Path(tmp_dir)
        tar_path = tmp_path / asset_name
        _download_file(download_url, tar_path, asset_name, progress_cb=progress_cb)
        _verify_release_asset_integrity(
            release, zipapp_asset, tar_path, tmp_path, label="umu-run", require_checksum=True,
        )

        _emit_progress(progress_cb, "Extracting umu-run...", 90)
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_tar(tar_path, extract_dir)

        extracted_umu = next(
            (p for p in extract_dir.rglob("umu-run") if p.is_file() and not p.is_symlink()),
            None,
        )
        if extracted_umu is None:
            raise RuntimeError("umu-run binary not found inside downloaded zipapp archive.")

        fd, staged_name = tempfile.mkstemp(prefix=".umu-run_", dir=str(umu_dir))
        os.close(fd)
        staged_path = Path(staged_name)
        try:
            shutil.copy2(extracted_umu, staged_path)
            staged_path.chmod(0o755)
            os.replace(staged_path, umu_run)
        except Exception:
            staged_path.unlink(missing_ok=True)
            raise

    if tag:
        def _set_umu(versions: dict[str, Any]) -> None:
            versions["umu_installed_version"] = tag
            versions["umu_latest_version"] = tag

        _cat._update_versions(_set_umu)
    _emit_progress(progress_cb, "umu-run ready.", 100)
    return umu_run


def _pick_optiscaler_asset(release: dict[str, Any]) -> dict[str, Any]:
    assets = release.get("assets", [])
    if not isinstance(assets, list):
        raise RuntimeError("OptiScaler release response is missing assets list.")
    zip_asset: dict[str, Any] | None = None
    seven_z_asset: dict[str, Any] | None = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name", "")).lower()
        url = str(asset.get("browser_download_url", "")).strip()
        if not url:
            continue
        if name.endswith(".zip") and zip_asset is None:
            zip_asset = asset
        elif name.endswith(".7z") and seven_z_asset is None:
            seven_z_asset = asset
    chosen = zip_asset or seven_z_asset
    if chosen is None:
        raise RuntimeError("Could not find a .zip or .7z asset in latest OptiScaler release.")
    return chosen


def _runtime_publish_lock_name(target: Path, explicit: str | None) -> str:
    if explicit:
        return explicit
    name = target.name.lower()
    if "mangohud" in name:
        return "mangohud"
    if "optiscaler" in name:
        return "optiscaler"
    return "compat-tools"


def reconcile_runtime_publish(journal: Path, data: dict[str, object]) -> None:
    """Recover an interrupted runtime directory swap using recorded inode identities and component lock."""
    from .operations import path_identity

    target_raw = data.get("target")
    backup_raw = data.get("backup")
    lock_name = data.get("lock_name")
    step = data.get("step")
    backup_id = data.get("backup_id")
    staged_id = data.get("staged_id")
    if (
        not isinstance(target_raw, str)
        or not isinstance(lock_name, str)
        or not re.fullmatch(r"[a-z0-9_-]{1,40}", lock_name)
        or step not in ("publishing", "published")
    ):
        raise ValueError(f"Invalid runtime_publish journal: {journal}")

    with file_lock(_cat.get_runtime_dir() / ".locks" / f"{lock_name}.lock"):
        if not journal.exists():
            return
        target = Path(target_raw)
        backup = Path(backup_raw) if isinstance(backup_raw, str) else None
        target_id = None if target.is_symlink() else path_identity(target)
        has_valid_backup = (
            backup is not None
            and isinstance(backup_id, list)
            and not backup.is_symlink()
            and backup.is_dir()
            and path_identity(backup) == backup_id
        )

        if step == "published":
            if (
                has_valid_backup
                and backup is not None
                and isinstance(staged_id, list)
                and target_id == staged_id
                and target.is_dir()
            ):
                shutil.rmtree(backup, ignore_errors=True)
            journal.unlink(missing_ok=True)
            return

        # Still in "publishing": the post-swap body (e.g. Vulkan layer registration) may not have finished.
        # Roll back to the previous runtime rather than discarding the backup.
        if target_id is None and has_valid_backup and backup is not None:
            os.replace(backup, target)
        elif isinstance(staged_id, list) and target_id == staged_id and has_valid_backup and backup is not None:
            discard = Path(tempfile.mkdtemp(prefix=f".{target.name}_aborted_", dir=target.parent))
            discard.rmdir()
            os.replace(target, discard)
            os.replace(backup, target)
            shutil.rmtree(discard, ignore_errors=True)
        journal.unlink(missing_ok=True)


@contextlib.contextmanager
def _publish_runtime_directory(
    staged: Path, target: Path, *, lock_name: str | None = None,
) -> Iterator[None]:
    """Publish a complete runtime and preserve the previous directory with a durable recovery journal."""
    from .manifest import new_uid
    from .operations import journal_dir, path_identity, write_journal

    backup: Path | None = None
    if target.is_symlink() or (target.exists() and not target.is_dir()):
        raise ValueError(f"Refusing to replace a non-directory runtime: {target}")
    backup_id: list[int] | None = None
    if target.is_dir():
        backup_id = path_identity(target)
        backup = Path(tempfile.mkdtemp(prefix=f".{target.name}_old_", dir=target.parent))
        backup.rmdir()

    jpath = journal_dir("runtime_publish") / f"{new_uid()}.json"
    jdata: dict[str, object] = {
        "type": "runtime_publish",
        "lock_name": _runtime_publish_lock_name(target, lock_name),
        "target": str(target),
        "backup": str(backup) if backup is not None else None,
        "backup_id": backup_id,
        "staged": str(staged),
        "staged_id": path_identity(staged),
    }
    write_journal(jpath, jdata, "publishing")

    if backup is not None:
        os.replace(target, backup)
    published = False
    try:
        os.replace(staged, target)
        published = True
        yield
    except BaseException:
        try:
            if published:
                os.replace(target, staged)
            if backup is not None and backup.exists():
                os.replace(backup, target)
        except OSError:
            logging.exception("Runtime rollback failed for %s. Previous runtime: %s", target, backup)
        else:
            jpath.unlink(missing_ok=True)
        raise
    write_journal(jpath, jdata, "published")
    if backup is not None:
        shutil.rmtree(backup, ignore_errors=True)
    jpath.unlink(missing_ok=True)


def _swap_directory_atomic(src_dir: Path, target_dir: Path, *, lock_name: str | None = None) -> None:
    """Copy src_dir into a staging sibling and atomically swap it into target_dir."""
    parent = target_dir.parent
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=f".{target_dir.name}_stage_", dir=parent) as tmp:
        staged = Path(tmp) / "payload"
        shutil.copytree(src_dir, staged, symlinks=False)
        with _publish_runtime_directory(staged, target_dir, lock_name=lock_name):
            pass


@_serialize_runtime("optiscaler")
def ensure_optiscaler(
    force_update: bool = False,
    progress_cb: ProgressCb | None = None,
    *,
    check_update: bool = False,
) -> Path:
    """Ensure OptiScaler payload is cached under runtime/optiscaler/current."""
    opti_dir = _cat.get_optiscaler_dir()
    opti_dir.parent.mkdir(parents=True, exist_ok=True)
    return _ensure_optiscaler_payload(opti_dir, force_update, progress_cb, check_update=check_update)


def _ensure_optiscaler_payload(
    opti_dir: Path,
    force_update: bool,
    progress_cb: ProgressCb | None,
    *,
    check_update: bool = False,
) -> Path:
    """Check and populate the cache while its install lock is held."""
    has_cached = _has_optiscaler_dll(opti_dir)
    if not force_update and not check_update and has_cached:
        version = str(_cat._load_versions().get("optiscaler_installed_version") or "")
        logging.info("Using cached OptiScaler %s from %s; no download", version, opti_dir)
        _emit_progress(progress_cb, f"Using cached OptiScaler {version} (no download).".strip(), 100)
        return opti_dir

    from .extractor import extract_archive_to_dir

    _emit_progress(progress_cb, "Checking latest OptiScaler release...", 0)
    if not force_update and check_update and has_cached:
        installed_ver = str(_cat._load_versions().get("optiscaler_installed_version") or "").strip()
        try:
            release = _cat._fetch_json(OPTISCALER_RELEASES_API)
        except Exception as exc:
            logging.warning(
                "Failed checking OptiScaler updates (%s); using cached %s.",
                exc,
                installed_ver or "payload",
            )
            _emit_progress(
                progress_cb,
                f"Using cached OptiScaler {installed_ver} (offline fallback).".strip(),
                100,
            )
            return opti_dir
    else:
        release = _cat._fetch_json(OPTISCALER_RELEASES_API)

    if not isinstance(release, dict):
        raise RuntimeError("Unexpected GitHub release response for OptiScaler.")

    tag = str(release.get("tag_name", "")).strip()
    if not force_update and check_update and has_cached:
        installed_ver = str(_cat._load_versions().get("optiscaler_installed_version") or "").strip()
        if tag and installed_ver and tag == installed_ver:
            def _touch_opti(versions: dict[str, Any]) -> None:
                versions["optiscaler_latest_version"] = tag
                versions["optiscaler_last_check"] = int(time.time())

            _cat._update_versions(_touch_opti)
            _emit_progress(progress_cb, f"Using cached OptiScaler {tag} (up to date).", 100)
            return opti_dir
    asset = _pick_optiscaler_asset(release)
    download_url = str(asset.get("browser_download_url", "")).strip()
    asset_name = _sanitize_asset_name(str(asset.get("name", "OptiScaler.zip")))
    logging.info("Downloading OptiScaler %s: %s", tag, asset_name)

    opti_parent = opti_dir.parent
    opti_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=_runtime_temp_prefix("optiscaler"), dir=str(opti_parent)) as tmp_dir:
        tmp_path = Path(tmp_dir)
        archive_path = tmp_path / asset_name
        _download_file(download_url, archive_path, asset_name, progress_cb=progress_cb)
        _verify_release_asset_integrity(release, asset, archive_path, tmp_path, label="OptiScaler")

        _emit_progress(progress_cb, "Extracting OptiScaler...", 90)
        extract_dir = tmp_path / "extract"
        extract_archive_to_dir(archive_path, extract_dir)

        dll_candidates = [
            p
            for p in extract_dir.rglob("*")
            if p.is_file() and not p.is_symlink() and p.name.lower() == "optiscaler.dll"
        ]
        if not dll_candidates:
            raise RuntimeError("OptiScaler.dll not found inside downloaded OptiScaler archive.")
        payload_src = min(dll_candidates, key=lambda p: len(p.parts)).parent

        _emit_progress(progress_cb, "Installing OptiScaler runtime...", 96)
        _swap_directory_atomic(payload_src, opti_dir, lock_name="optiscaler")

    def _set_opti(versions: dict[str, Any]) -> None:
        if tag:
            versions["optiscaler_installed_version"] = tag
            versions["optiscaler_latest_version"] = tag
        versions["optiscaler_last_check"] = int(time.time())

    _cat._update_versions(_set_opti)
    _emit_progress(progress_cb, "OptiScaler ready.", 100)
    return opti_dir


@_serialize_runtime("compat-tools")
def repair_managed_proton(
    proton_dir: Path,
    progress_cb: ProgressCallback | None = None,
) -> Path:
    """Replace a broken Proton home2play installed, after the new copy is downloaded and checked."""
    if not _cat.is_managed_compat_tool(proton_dir):
        raise ValueError(f"Refusing to repair a compatibility tool installed outside home2play: {proton_dir}")
    _emit_progress(progress_cb, f"Replacing broken Proton directory {proton_dir.name}...", 0)
    return ensure_umu_proton(force_update=True, progress_cb=progress_cb)


@_serialize_runtime("compat-tools")
def ensure_umu_proton(
    force_update: bool = False,
    progress_cb: ProgressCallback | None = None,
    verify_integrity: bool = True,
) -> Path:
    """Ensure a UMU-Proton is installed in Steam's compatibilitytools.d (downloaded with its SHA-512)."""
    existing = _cat.list_umu_proton_dirs()
    if existing and not force_update:
        if not verify_integrity:
            return existing[0]
        first_report: ProtonIntegrityReport | None = None
        for candidate in existing:
            report = validate_proton_integrity(candidate)
            if first_report is None:
                first_report = report
            if report.valid:
                return candidate
        managed = next((candidate for candidate in existing if _cat.is_managed_compat_tool(candidate)), None)
        if managed is not None:
            logging.warning("Repairing broken home2play UMU-Proton: %s (%s)", managed, first_report)
            return repair_managed_proton(managed, progress_cb=progress_cb)
        logging.warning("UMU-Proton integrity check failed; preserving manually installed copies.")

    _emit_progress(progress_cb, "Checking the latest UMU-Proton release...", 0)
    release = _cat._fetch_latest_umu_proton_release()
    tag = str(release.get("tag_name", "")).strip()
    if _parse_umu_proton_version(tag) is None or ".." in tag or "/" in tag:
        raise RuntimeError(f"Unsafe UMU-Proton tag name: {tag!r}")

    arch = _cat._get_arch()
    # Newer releases name the arch ("UMU-Proton-11.0-2e-x86_64.tar.gz"); older ones are x86_64 only.
    names = [f"{tag}-{arch}"] + ([tag] if arch == "x86_64" else [])
    stem = next((n for n in names if _find_release_asset(release, f"{n}.tar.gz") is not None), None)
    if stem is None:
        raise RuntimeError(f"UMU-Proton release {tag} has no package for {arch}.")
    tar_name = _sanitize_asset_name(f"{stem}.tar.gz")
    tar_asset = _find_release_asset(release, tar_name)
    sha_asset = _find_release_asset(release, f"{stem}.sha512sum") or _find_release_asset(
        release, f"{tar_name}.sha512sum"
    )
    if tar_asset is None or sha_asset is None:
        raise RuntimeError(f"UMU-Proton checksum for {tar_name} not found in release {tag}.")
    tar_url = str(tar_asset.get("browser_download_url", ""))
    sha_url = str(sha_asset.get("browser_download_url", ""))
    if not tar_url or not sha_url:
        raise RuntimeError("UMU-Proton release asset is missing download URL.")

    compat_dir = _cat.get_compat_tools_dir()
    compat_dir.mkdir(parents=True, exist_ok=True)
    target_dir = compat_dir / stem  # the folder name umu-run uses too, so it never downloads it again
    if target_dir.resolve().parent != compat_dir.resolve():
        raise RuntimeError(f"Unsafe UMU-Proton target directory: {target_dir}")
    if (target_dir.exists() or target_dir.is_symlink()) and not _cat.is_managed_compat_tool(target_dir):
        if not target_dir.is_symlink() and validate_proton_integrity(target_dir).valid:
            return target_dir  # umu-run (or the user) installed this release already
        raise ValueError(f"Another UMU-Proton occupies {target_dir}; it was preserved.")

    with tempfile.TemporaryDirectory(prefix=_runtime_temp_prefix("proton"), dir=str(compat_dir)) as tmp_dir:
        tmp_path = Path(tmp_dir)
        tar_path = tmp_path / tar_name
        sha_path = tmp_path / _sanitize_asset_name(str(sha_asset.get("name", f"{stem}.sha512sum")))

        _download_file(sha_url, sha_path, sha_path.name)
        _download_file(tar_url, tar_path, tar_name, progress_cb=progress_cb, timeout=120)

        _emit_progress(progress_cb, f"Verifying SHA-512 for {tar_name}...", 92)
        _verify_sha512(tar_path, sha_path.read_text(encoding="utf-8", errors="ignore"))

        _emit_progress(progress_cb, f"Extracting {tag}...", 95)
        extract_dir = tmp_path / "extract"
        extract_dir.mkdir(parents=True, exist_ok=True)
        _safe_extract_tar(tar_path, extract_dir)

        extracted_root = next((extract_dir / n for n in (stem, tag) if (extract_dir / n).is_dir()), None)
        if extracted_root is None:
            subdirs = [p for p in extract_dir.iterdir() if p.is_dir()]
            extracted_root = subdirs[0] if len(subdirs) == 1 else extract_dir

        report = validate_proton_integrity(extracted_root)
        if not report.valid:
            raise RuntimeError(f"Invalid UMU-Proton package {tag}: {report.error}")
        atomic_write_text(extracted_root / _MANAGED_MARKER, f"{tag}\n")
        if (target_dir.exists() or target_dir.is_symlink()) and not _cat.is_managed_compat_tool(target_dir):
            raise ValueError(f"Refusing to overwrite a compatibility tool installed outside home2play: {target_dir}")
        with _publish_runtime_directory(extracted_root, target_dir, lock_name="compat-tools"):
            pass

    def _set_latest(versions: dict[str, Any]) -> None:
        versions["umu_proton_latest_version"] = tag

    _cat._update_versions(_set_latest)
    _emit_progress(progress_cb, f"{tag} ready.", 100)
    return target_dir


@_serialize_runtime("compat-tools")
def remove_compat_tool(
    tool_path: Path, *, managed_only: bool = False,
    discard: Callable[[Callable[[Path], None]], None] | None = None,
) -> None:
    """Safely remove a custom compatibility tool directory from compatibilitytools.d."""
    if tool_path.is_symlink():
        raise ValueError(f"Refusing to remove symlink: {tool_path}")
    if not tool_path.exists() or not tool_path.is_dir():
        raise FileNotFoundError(f"Compatibility tool directory not found: {tool_path}")
    if is_system_compat_tool(tool_path):
        raise ValueError(f"Refusing to remove system-managed compatibility tool: {tool_path}")
    parent = tool_path.parent
    if parent.resolve() not in {path.resolve() for path in _all_compat_tool_dirs()}:
        raise ValueError(
            f"Refusing to remove path outside compatibilitytools.d: {tool_path}"
        )
    if tool_path.resolve().parent != parent.resolve():
        raise ValueError(
            f"Refusing to remove non-direct child of compatibilitytools.d: {tool_path}"
        )
    if managed_only and not _cat.is_managed_compat_tool(tool_path):
        raise ValueError(f"Runtime is not managed by home2play: {tool_path}")
    if discard is None:
        shutil.rmtree(tool_path)
    else:
        discard(shutil.rmtree)


_MAX_UMU_DB_BYTES = 64 * 1024 * 1024


def _ensure_umu_database_impl(
    force_update: bool = False,
    progress_cb: ProgressCallback | None = None,
    timeout: float = 20.0,
) -> Path | None:
    """Download umu-database.csv when missing or older than a week; keep the cached copy on failure."""
    db_path = _cat.get_umu_database_path()
    has_cached = db_path.is_file() and db_path.stat().st_size > 0
    if not force_update and has_cached:
        try:
            last_check = int(_cat._load_versions().get("umu_db_last_check", 0) or 0)
        except (TypeError, ValueError):
            last_check = 0
        if (time.time() - last_check) < UMU_DATABASE_TTL_SECONDS:
            return db_path

    tmp_path: Path | None = None
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        _emit_progress(progress_cb, "Downloading umu-database.csv...", 0)
        with _cat._request_with_validated_redirects(
            UMU_DATABASE_URL,
            allowed_hosts=_ALLOWED_UMU_DB_HOSTS,
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
            stream=True,
            label="umu-database.csv",
        ) as resp:
            resp.raise_for_status()
            fd, tmp_name = tempfile.mkstemp(prefix=".umu-database_", suffix=".csv", dir=str(db_path.parent))
            tmp_path = Path(tmp_name)
            with os.fdopen(fd, "wb") as handle:
                written = 0
                for chunk in resp.iter_content(chunk_size=65536):
                    if chunk:
                        written += len(chunk)
                        if written > _MAX_UMU_DB_BYTES:
                            raise RuntimeError("umu-database.csv exceeds size limit")
                        handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        _validate_umu_csv_header(tmp_path)
        os.replace(tmp_path, db_path)
        tmp_path = None

        def _set_umu_db(versions: dict[str, Any]) -> None:
            versions["umu_db_last_check"] = int(time.time())

        _cat._update_versions(_set_umu_db)
        _emit_progress(progress_cb, "umu-database.csv ready.", 100)
        return db_path
    except Exception as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        if has_cached:
            logging.warning("Failed to update umu-database.csv (%s); using the cached copy.", exc)
            return db_path
        logging.warning("Failed to fetch umu-database.csv and no local cache exists: %s", exc)
        return None


ensure_umu_database = _ensure_umu_database_impl



@_serialize_runtime("mangohud")
def mangohud_versions(*, force: bool = False) -> tuple[str, str]:
    """(installed tag or "", latest tag on GitHub or "") of the official MangoHud."""
    versions = _cat._load_versions()
    installed = str(versions.get("mangohud_installed_version") or "") if _cat.official_mangohud_installed() else ""
    latest = str(versions.get("mangohud_latest_version") or "")
    now = int(time.time())
    last_check = versions.get("mangohud_last_check", 0)
    fresh = isinstance(last_check, int) and 0 <= now - last_check < UPDATE_CACHE_TTL_SECONDS
    if not force and latest and fresh:
        return installed, latest
    release = _cat._fetch_json(MANGOHUD_RELEASES_API)
    latest = str(release.get("tag_name", "")).strip() if isinstance(release, dict) else ""
    if latest:
        _cat._update_versions(lambda data: data.update(mangohud_latest_version=latest, mangohud_last_check=now))
    return installed, latest


def optiscaler_versions(*, force: bool = False) -> tuple[str, str]:
    """(installed tag or "", latest tag on GitHub or "") of OptiScaler, without downloading it."""
    versions = _cat._load_versions()
    installed = str(versions.get("optiscaler_installed_version") or "") if _cat.optiscaler_downloaded() else ""
    latest = str(versions.get("optiscaler_latest_version") or "")
    now = int(time.time())
    last_check = versions.get("optiscaler_last_check", 0)
    fresh = isinstance(last_check, int) and 0 <= now - last_check < UPDATE_CACHE_TTL_SECONDS
    if not force and latest and fresh:
        return installed, latest
    release = _cat._fetch_json(OPTISCALER_RELEASES_API)
    latest = str(release.get("tag_name", "")).strip() if isinstance(release, dict) else ""
    if latest:
        _cat._update_versions(lambda data: data.update(optiscaler_latest_version=latest, optiscaler_last_check=now))
    return installed, latest

