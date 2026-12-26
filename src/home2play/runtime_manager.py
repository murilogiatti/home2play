"""Portable umu-launcher and UMU-Proton runtime manager (execution helpers + facade)."""

from __future__ import annotations

import codecs
import logging
import os
import platform
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import requests as requests

from . import runtime_install as _inst
from .fsutil import clean_child_env
from .i18n import tr
from .modes import is_immutable_os
from .prefix_program import prefix_program_args
from .runtime_catalog import (
    _ALLOWED_UMU_DB_HOSTS as _ALLOWED_UMU_DB_HOSTS,
)
from .runtime_catalog import (
    _ALLOWED_URL_HOSTS as _ALLOWED_URL_HOSTS,
)
from .runtime_catalog import (
    _FETCH_RETRIES as _FETCH_RETRIES,
)
from .runtime_catalog import (
    _MANAGED_MARKER as _MANAGED_MARKER,
)
from .runtime_catalog import (
    _MANGOHUD_LAYERS as _MANGOHUD_LAYERS,
)
from .runtime_catalog import (
    _MANGOHUD_LIB_DIRS as _MANGOHUD_LIB_DIRS,
)
from .runtime_catalog import (
    _STALE as _STALE,
)
from .runtime_catalog import (
    _SYSTEM_COMPAT_TOOL_DIRS as _SYSTEM_COMPAT_TOOL_DIRS,
)
from .runtime_catalog import (
    _UMU_PROTON_TAG_RE as _UMU_PROTON_TAG_RE,
)
from .runtime_catalog import (
    GITHUB_TOKEN_ENV as GITHUB_TOKEN_ENV,
)
from .runtime_catalog import (
    MANGOHUD_RELEASES_API as MANGOHUD_RELEASES_API,
)
from .runtime_catalog import (
    OPTISCALER_RELEASES_API as OPTISCALER_RELEASES_API,
)
from .runtime_catalog import (
    UMU_DATABASE_TTL_SECONDS as UMU_DATABASE_TTL_SECONDS,
)
from .runtime_catalog import (
    UMU_DATABASE_URL as UMU_DATABASE_URL,
)
from .runtime_catalog import (
    UMU_PROTON_RELEASES_LATEST_URL as UMU_PROTON_RELEASES_LATEST_URL,
)
from .runtime_catalog import (
    UMU_PROTON_RELEASES_URL as UMU_PROTON_RELEASES_URL,
)
from .runtime_catalog import (
    UMU_RELEASES_LATEST_URL as UMU_RELEASES_LATEST_URL,
)
from .runtime_catalog import (
    UPDATE_CACHE_TTL_SECONDS as UPDATE_CACHE_TTL_SECONDS,
)
from .runtime_catalog import (
    USER_AGENT as USER_AGENT,
)
from .runtime_catalog import (
    GpuProfile as GpuProfile,
)
from .runtime_catalog import (
    InstalledCompatTool as InstalledCompatTool,
)
from .runtime_catalog import (
    ProgressCallback as ProgressCallback,
)
from .runtime_catalog import (
    ProgressCb as ProgressCb,
)
from .runtime_catalog import (
    ProtonIntegrityReport as ProtonIntegrityReport,
)
from .runtime_catalog import (
    _all_compat_tool_dirs as _all_compat_tool_dirs,
)
from .runtime_catalog import (
    _extract_github_asset_sha256 as _extract_github_asset_sha256,
)
from .runtime_catalog import (
    _fetch_json as _fetch_json,
)
from .runtime_catalog import (
    _fetch_latest_umu_proton_release as _fetch_latest_umu_proton_release,
)
from .runtime_catalog import (
    _find_release_asset as _find_release_asset,
)
from .runtime_catalog import (
    _find_release_checksum_asset as _find_release_checksum_asset,
)
from .runtime_catalog import (
    _get_arch as _get_arch,
)
from .runtime_catalog import (
    _github_cache_file as _github_cache_file,
)
from .runtime_catalog import (
    _has_optiscaler_dll as _has_optiscaler_dll,
)
from .runtime_catalog import (
    _is_nonempty_file as _is_nonempty_file,
)
from .runtime_catalog import (
    _is_writable_dir_candidate as _is_writable_dir_candidate,
)
from .runtime_catalog import (
    _iter_extra_compat_tool_dirs as _iter_extra_compat_tool_dirs,
)
from .runtime_catalog import (
    _load_versions as _load_versions,
)
from .runtime_catalog import (
    _mangohud_layers as _mangohud_layers,
)
from .runtime_catalog import (
    _parse_umu_proton_version as _parse_umu_proton_version,
)
from .runtime_catalog import (
    _read_github_cache as _read_github_cache,
)
from .runtime_catalog import (
    _read_versions_unlocked as _read_versions_unlocked,
)
from .runtime_catalog import (
    _request_github_with_validated_redirects as _request_github_with_validated_redirects,
)
from .runtime_catalog import (
    _request_with_validated_redirects as _request_with_validated_redirects,
)
from .runtime_catalog import (
    _resolve_system_layer_lib as _resolve_system_layer_lib,
)
from .runtime_catalog import (
    _runtime_temp_prefix as _runtime_temp_prefix,
)
from .runtime_catalog import (
    _sanitize_asset_name as _sanitize_asset_name,
)
from .runtime_catalog import (
    _unambiguous_url as _unambiguous_url,
)
from .runtime_catalog import (
    _update_versions as _update_versions,
)
from .runtime_catalog import (
    _validate_allowed_url as _validate_allowed_url,
)
from .runtime_catalog import (
    _validate_github_url as _validate_github_url,
)
from .runtime_catalog import (
    _versions_lock as _versions_lock,
)
from .runtime_catalog import (
    _write_github_cache as _write_github_cache,
)
from .runtime_catalog import (
    _write_versions_unlocked as _write_versions_unlocked,
)
from .runtime_catalog import (
    check_runtime_updates as check_runtime_updates,
)
from .runtime_catalog import (
    detect_gpu_profile as detect_gpu_profile,
)
from .runtime_catalog import (
    find_runtime_leftovers as find_runtime_leftovers,
)
from .runtime_catalog import (
    find_system_umu_run as find_system_umu_run,
)
from .runtime_catalog import (
    get_compat_tools_dir as get_compat_tools_dir,
)
from .runtime_catalog import (
    get_mangohud_dir as get_mangohud_dir,
)
from .runtime_catalog import (
    get_optiscaler_dir as get_optiscaler_dir,
)
from .runtime_catalog import (
    get_runtime_dir as get_runtime_dir,
)
from .runtime_catalog import (
    get_steamrt4_dir as get_steamrt4_dir,
)
from .runtime_catalog import (
    get_umu_database_path as get_umu_database_path,
)
from .runtime_catalog import (
    get_umu_dir as get_umu_dir,
)
from .runtime_catalog import (
    get_umu_run_path as get_umu_run_path,
)
from .runtime_catalog import (
    get_user_vulkan_layer_dir as get_user_vulkan_layer_dir,
)
from .runtime_catalog import (
    get_versions_file as get_versions_file,
)
from .runtime_catalog import (
    github_cache_dir as github_cache_dir,
)
from .runtime_catalog import (
    is_managed_compat_tool as is_managed_compat_tool,
)
from .runtime_catalog import (
    is_network_available as is_network_available,
)
from .runtime_catalog import (
    is_steamrt4_valid as is_steamrt4_valid,
)
from .runtime_catalog import (
    is_system_compat_tool as is_system_compat_tool,
)
from .runtime_catalog import (
    list_default_proton_dirs as list_default_proton_dirs,
)
from .runtime_catalog import (
    list_installed_compat_tools as list_installed_compat_tools,
)
from .runtime_catalog import (
    list_umu_proton_dirs as list_umu_proton_dirs,
)
from .runtime_catalog import (
    official_mangohud_installed as official_mangohud_installed,
)
from .runtime_catalog import (
    optiscaler_downloaded as optiscaler_downloaded,
)
from .runtime_catalog import (
    reset_stale_answers as reset_stale_answers,
)
from .runtime_catalog import (
    stale_answers_used as stale_answers_used,
)
from .runtime_catalog import (
    superseded_managed_compat_tools as superseded_managed_compat_tools,
)
from .runtime_catalog import (
    system_mangohud_installed as system_mangohud_installed,
)
from .runtime_catalog import (
    umu_proton_release_name as umu_proton_release_name,
)
from .runtime_catalog import (
    validate_proton_integrity as validate_proton_integrity,
)
from .runtime_catalog import (
    validate_steamrt4_integrity as validate_steamrt4_integrity,
)
from .runtime_install import (
    _CONTENT_RANGE_RE as _CONTENT_RANGE_RE,
)
from .runtime_install import (
    _DOWNLOAD_MAX_ATTEMPTS as _DOWNLOAD_MAX_ATTEMPTS,
)
from .runtime_install import (
    _DOWNLOAD_RETRY_DELAYS as _DOWNLOAD_RETRY_DELAYS,
)
from .runtime_install import (
    _MAX_DOWNLOAD_BYTES as _MAX_DOWNLOAD_BYTES,
)
from .runtime_install import (
    _MAX_RUNTIME_TAR_ENTRIES as _MAX_RUNTIME_TAR_ENTRIES,
)
from .runtime_install import (
    _MAX_RUNTIME_TAR_FILE_BYTES as _MAX_RUNTIME_TAR_FILE_BYTES,
)
from .runtime_install import (
    _MAX_RUNTIME_TAR_TOTAL_BYTES as _MAX_RUNTIME_TAR_TOTAL_BYTES,
)
from .runtime_install import (
    _MAX_UMU_DB_BYTES as _MAX_UMU_DB_BYTES,
)
from .runtime_install import (
    _download_file as _download_file,
)
from .runtime_install import (
    _emit_progress as _emit_progress,
)
from .runtime_install import (
    _ensure_optiscaler_payload as _ensure_optiscaler_payload,
)
from .runtime_install import (
    _ensure_umu_database_impl as _ensure_umu_database_impl,
)
from .runtime_install import (
    _parse_content_range as _parse_content_range,
)
from .runtime_install import (
    _pick_mangohud_asset as _pick_mangohud_asset,
)
from .runtime_install import (
    _pick_optiscaler_asset as _pick_optiscaler_asset,
)
from .runtime_install import (
    _publish_runtime_directory as _publish_runtime_directory,
)
from .runtime_install import (
    _remove_runtime_dir as _remove_runtime_dir,
)
from .runtime_install import (
    _runtime_publish_lock_name as _runtime_publish_lock_name,
)
from .runtime_install import (
    _safe_extract_tar as _safe_extract_tar,
)
from .runtime_install import (
    _serialize_runtime as _serialize_runtime,
)
from .runtime_install import (
    _swap_directory_atomic as _swap_directory_atomic,
)
from .runtime_install import (
    _verify_release_asset_integrity as _verify_release_asset_integrity,
)
from .runtime_install import (
    _verify_sha256 as _verify_sha256,
)
from .runtime_install import (
    _verify_sha512 as _verify_sha512,
)
from .runtime_install import (
    _write_mangohud_layers as _write_mangohud_layers,
)
from .runtime_install import (
    ensure_mangohud as ensure_mangohud,
)
from .runtime_install import (
    ensure_optiscaler as ensure_optiscaler,
)
from .runtime_install import (
    ensure_umu_database as ensure_umu_database,
)
from .runtime_install import (
    ensure_umu_proton as ensure_umu_proton,
)
from .runtime_install import (
    ensure_umu_run as ensure_umu_run,
)
from .runtime_install import (
    mangohud_versions as mangohud_versions,
)
from .runtime_install import (
    optiscaler_versions as optiscaler_versions,
)
from .runtime_install import (
    reconcile_runtime_publish as reconcile_runtime_publish,
)
from .runtime_install import (
    remove_compat_tool as remove_compat_tool,
)
from .runtime_install import (
    remove_runtime_leftover as remove_runtime_leftover,
)
from .runtime_install import (
    repair_managed_proton as repair_managed_proton,
)
from .runtime_install import (
    uninstall_mangohud as uninstall_mangohud,
)
from .runtime_install import (
    uninstall_optiscaler_package as uninstall_optiscaler_package,
)
from .runtime_install import (
    uninstall_steamrt4 as uninstall_steamrt4,
)
from .runtime_install import (
    uninstall_umu_run as uninstall_umu_run,
)
from .umu_index import (
    _GENERIC_EXE_PARENTS as _GENERIC_EXE_PARENTS,
)
from .umu_index import (
    _UMU_DB_CACHE as _UMU_DB_CACHE,
)
from .umu_index import (
    _UMU_DB_CACHE_LOCK as _UMU_DB_CACHE_LOCK,
)
from .umu_index import (
    UmuDbLookupResult as UmuDbLookupResult,
)
from .umu_index import (
    _build_umu_db_index as _build_umu_db_index,
)
from .umu_index import (
    _get_umu_db_index as _get_umu_db_index,
)
from .umu_index import (
    _normalize_umu_title as _normalize_umu_title,
)
from .umu_index import (
    _pick_store_row as _pick_store_row,
)
from .umu_index import (
    _UmuDbIndex as _UmuDbIndex,
)
from .umu_index import (
    _validate_umu_csv_header as _validate_umu_csv_header,
)
from .umu_index import (
    get_umu_protonfix_status as _get_umu_protonfix_status,
)
from .umu_index import (
    lookup_umu_codename as _lookup_umu_codename,
)
from .umu_index import (
    lookup_umu_database as _lookup_umu_database,
)

if TYPE_CHECKING:
    from .steam_paths import SteamPaths

_WINETRICKS_VERB_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


WINETRICKS_PRESETS: dict[str, str] = {
    "vcrun2022": "Visual C++ 2015-2022 Redistributable",
    "vcrun2013": "Visual C++ 2013 Redistributable (msvcr120)",
    "d3dcompiler_47": "Direct3D Shader Compiler (d3dcompiler_47)",
    "d3dx9": "DirectX 9 Runtime (d3dx9)",
    "dotnet48": ".NET Framework 4.8 (dotnet48)",
    "xact": "XAudio / XACT Runtime (xact)",
    "physx": "NVIDIA PhysX Runtime (physx)",
    "corefonts": "Microsoft Core Fonts (Arial, Times, etc.)",
}


WINDOWS_VERSIONS: dict[str, str] = {
    "win11": "Windows 11",
    "win10": "Windows 10",
    "win81": "Windows 8.1",
    "win7": "Windows 7",
    "winxp": "Windows XP",
}


WINE_TOOLS = ("winecfg", "regedit", "taskmgr")


_NTSYNC_DEVICE = Path("/dev/ntsync")


_NTSYNC_MODULE = Path("/sys/module/ntsync")


_KERNEL_MODULES = Path("/lib/modules")


_NTSYNC_MODULE_CONF = "/etc/modules-load.d/deckinstall-ntsync.conf"


_NTSYNC_UDEV_RULE = "/etc/udev/rules.d/60-deckinstall-ntsync.rules"


_NTSYNC_MARKER = "# Written by DeckInstall to enable NTSync"


def check_ntsync() -> str:
    """NTSync for this user: "active", "no_access", "available" (can be enabled) or "unsupported".

    Reads only files (no subprocess), so the Settings page can call it on the UI thread.
    """
    try:
        is_char = stat.S_ISCHR(_NTSYNC_DEVICE.stat().st_mode)
    except OSError:
        is_char = False
    if is_char:
        return "active" if os.access(_NTSYNC_DEVICE, os.R_OK | os.W_OK) else "no_access"
    if _NTSYNC_MODULE.exists():  # loaded or built in, but no device node yet: udev can create it
        return "available"
    modules = _KERNEL_MODULES / platform.release()
    for index in ("modules.dep", "modules.builtin"):
        try:
            text = (modules / index).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if re.search(r"(^|/)ntsync\.ko(\.\w+)?(:|$)", text, re.MULTILINE):
            return "available"
    return "unsupported"


def enable_ntsync(confirmed: bool = False) -> tuple[bool, str]:
    """Configure NTSync for this boot and subsequent boots via pkexec."""
    if not confirmed:
        return False, tr("ntsync.confirm_required")
    if is_immutable_os():
        return False, tr("ntsync.immutable")

    module_conf = shlex.quote(_NTSYNC_MODULE_CONF)
    udev_rule = shlex.quote(_NTSYNC_UDEV_RULE)
    script = (
        "set -e\n"
        f"for file in {module_conf} {udev_rule}; do\n"
        '  if [ -L "$file" ] || { [ -e "$file" ] && '
        f'{{ [ ! -f "$file" ] || ! grep -Fxq {shlex.quote(_NTSYNC_MARKER)} "$file"; }}; }}; then\n'
        '    printf "%s\\n" "$file: refusing to replace a file not written by home2play" >&2\n'
        "    exit 3\n"
        "  fi\n"
        "done\n"
        f"mkdir -p {shlex.quote(str(Path(_NTSYNC_MODULE_CONF).parent))} "
        f"{shlex.quote(str(Path(_NTSYNC_UDEV_RULE).parent))}\n"
        f"cat >{module_conf} <<'EOF'\n"
        f"{_NTSYNC_MARKER}\nntsync\nEOF\n"
        f"cat >{udev_rule} <<'EOF'\n"
        f'{_NTSYNC_MARKER}\nKERNEL=="ntsync", MODE="0666"\nEOF\n'
        "udevadm control --reload && modprobe ntsync && "
        "udevadm trigger --action=add --sysname-match=ntsync --settle || exit 4\n"
    )
    pkexec = shutil.which("pkexec")
    if not pkexec:
        return False, tr("ntsync.manual", cmd=f"sudo sh -c {shlex.quote(script)}")
    try:
        proc = subprocess.run(
            [pkexec, "sh", "-c", script], capture_output=True, text=True,
            check=False, timeout=120, env=clean_child_env(),
        )
    except subprocess.TimeoutExpired:
        return False, tr("ntsync.timeout")
    except OSError as exc:
        return False, str(exc)

    # The files persist even if applying the settings to the running kernel fails.
    if proc.returncode in (0, 4):
        from .system_changes import KIND_NTSYNC, record_change

        try:
            record_change(
                KIND_NTSYNC,
                f"{_NTSYNC_MODULE_CONF}, {_NTSYNC_UDEV_RULE}",
                f"sudo rm -f -- {module_conf} {udev_rule}",
                needs_root=True,
            )
        except OSError as exc:
            return False, tr("ntsync.ledger_error", err=exc)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or str(proc.returncode)
        return False, tr("ntsync.failed", err=detail)
    return True, ""


def check_ubuntu_bwrap_userns() -> str | None:
    """Check if AppArmor unprivileged userns restriction blocks bwrap."""
    sysctl_path = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
    if not sysctl_path.is_file():
        return None
    try:
        value = sysctl_path.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    if value != "1":
        return None

    bwrap = shutil.which("bwrap")
    if not bwrap:
        return None

    try:
        proc = subprocess.run(
            [bwrap, "--ro-bind", "/", "/", "--dev", "/dev", "true"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except subprocess.TimeoutExpired:
        logging.warning("Bubblewrap user namespace check timed out")
        return None
    except OSError:
        return (
            "AppArmor restricts unprivileged user namespaces "
            "(kernel.apparmor_restrict_unprivileged_userns=1), blocking bubblewrap (bwrap).\n"
            "Fix with: sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0"
        )

    if proc.returncode != 0:
        return (
            "AppArmor restricts unprivileged user namespaces "
            "(kernel.apparmor_restrict_unprivileged_userns=1), blocking bubblewrap (bwrap) "
            "required by umu-run.\n"
            "Fix with: sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0"
        )
    return None


def fix_bwrap_userns(confirmed: bool = False) -> tuple[bool, str]:
    """Install a persistent AppArmor userns profile for bwrap via pkexec."""
    if not confirmed:
        return (False, "User confirmation required to modify AppArmor bwrap profile.")
    pkexec = shutil.which("pkexec")
    if not pkexec:
        return (False, f"sudo apparmor_parser -r {BWRAP_PROFILE}")
    bwrap_path = _bwrap_binary_path()
    if not re.fullmatch(r"/[\w./+-]+", bwrap_path):
        return (False, f"Unexpected bwrap path: {bwrap_path!r}")
    script = (
        "set -e\n"
        "if [ ! -d /etc/apparmor.d ] || ! command -v apparmor_parser >/dev/null 2>&1; then\n"
        "  echo 'AppArmor profile directory or apparmor_parser not found.' >&2; exit 1\n"
        "fi\n"
        # Never follow symlinks or replace a profile someone else wrote.
        f"if [ -L {BWRAP_PROFILE} ] || {{ [ -e {BWRAP_PROFILE} ] && "
        f"{{ [ ! -f {BWRAP_PROFILE} ] || ! grep -q -e '{_BWRAP_MARKER}' "
        f"-e 'profile bwrap /usr/bin/bwrap flags=(unconfined)' {BWRAP_PROFILE}; }}; }}; then\n"
        f"  echo '{BWRAP_PROFILE} exists and was not written by home2play.' >&2; exit 3\n"
        "fi\n"
        "tmp=$(mktemp /etc/apparmor.d/.bwrap.XXXXXX)\n"
        "bak=''\n"
        "trap 'rm -f -- \"$tmp\"' EXIT\n"
        "cat <<'EOF' >\"$tmp\"\n"
        f"{_BWRAP_MARKER}\n"
        "abi <abi/4.0>,\n"
        "include <tunables/global>\n"
        f"profile bwrap {bwrap_path} flags=(unconfined) {{\n"
        "  userns,\n"
        "  include if exists <local/bwrap>\n"
        "}\n"
        "EOF\n"
        "chmod 644 \"$tmp\"\n"
        "apparmor_parser -p \"$tmp\" >/dev/null\n"
        f"if [ -f {BWRAP_PROFILE} ]; then\n"
        "  bak=$(mktemp /etc/apparmor.d/.bwrap.bak.XXXXXX)\n"
        f"  cp -p -- {BWRAP_PROFILE} \"$bak\"\n"
        "fi\n"
        f"mv -f -- \"$tmp\" {BWRAP_PROFILE}\n"
        f"if ! apparmor_parser -r {BWRAP_PROFILE}; then\n"
        f"  if [ -n \"$bak\" ]; then mv -f -- \"$bak\" {BWRAP_PROFILE} || true; "
        f"else rm -f -- {BWRAP_PROFILE}; fi\n"
        "  exit 1\n"
        "fi\n"
        "if [ -n \"$bak\" ]; then rm -f -- \"$bak\"; fi\n"
    )
    try:
        proc = subprocess.run(
            [pkexec, "sh", "-c", script],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            env=clean_child_env(),
        )
    except subprocess.TimeoutExpired:
        return (False, "Timed out applying AppArmor bwrap profile.")
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return (False, err)
    try:
        from .system_changes import KIND_APPARMOR, record_change

        record_change(
            KIND_APPARMOR,
            BWRAP_PROFILE,
            f"sudo apparmor_parser -R {BWRAP_PROFILE} && sudo rm {BWRAP_PROFILE}",
            needs_root=True,
            detail=f"lets {bwrap_path} create user namespaces (umu-run)",
        )
    except OSError as exc:
        logging.warning("Could not record the AppArmor change: %s", exc)
    return (True, "OK")


BWRAP_PROFILE = "/etc/apparmor.d/bwrap"


_BWRAP_MARKER = "# Written by DeckInstall"


_SYSTEM_BWRAP_CANDIDATES = ("/usr/bin/bwrap", "/bin/bwrap")


def _bwrap_binary_path() -> str:
    """Return the root-owned system bwrap binary path for AppArmor, defaulting to /usr/bin/bwrap."""
    for cand in _SYSTEM_BWRAP_CANDIDATES:
        p = Path(cand)
        try:
            resolved = p.resolve(strict=True)
            st = resolved.stat()
        except OSError:
            continue
        if (
            stat.S_ISREG(st.st_mode)
            and st.st_uid == 0
            and (st.st_mode & 0o022) == 0
            and str(resolved) in _SYSTEM_BWRAP_CANDIDATES
        ):
            return str(resolved)
    return "/usr/bin/bwrap"


def kill_proc_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Signal the subprocess group when start_new_session=True, falling back to proc."""
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        if sig == signal.SIGKILL:
            proc.kill()
        else:
            proc.terminate()


def _emit_buffered_lines(buf: str, on_line: Callable[[str], None]) -> str:
    """Emit complete newline/CR-terminated lines from buf and return the remainder."""
    while True:
        idx_n = buf.find("\n")
        idx_r = buf.find("\r")
        if idx_n == -1 and idx_r == -1:
            break
        if idx_n == -1:
            sep = idx_r
        elif idx_r == -1:
            sep = idx_n
        else:
            sep = min(idx_n, idx_r)
        line = buf[:sep]
        buf = buf[sep + 1 :]
        if line.strip():
            on_line(line)
    return buf


_STDLIB_SELECT = select.select


def drain_stream_lines(
    proc: subprocess.Popen[bytes],
    cancel_flag: Callable[[], bool] | None,
    on_line: Callable[[str], None],
    cancel_msg: str,
    *,
    idle_timeout: float | None = None,
    on_chunk: Callable[[bytes], None] | None = None,
) -> int:
    """Read subprocess stdout non-blockingly so cancel_flag is checked every <=0.2s."""
    assert proc.stdout is not None
    fd = proc.stdout.fileno()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    buf = ""
    last_output = time.monotonic()

    def read_chunk() -> bytes:
        nonlocal last_output
        chunk = os.read(fd, 4096)
        if chunk:
            last_output = time.monotonic()
            if on_chunk is not None:
                on_chunk(chunk)
        return chunk

    def check_cancelled() -> None:
        if cancel_flag and cancel_flag():
            raise RuntimeError(cancel_msg)
        if idle_timeout is not None and time.monotonic() - last_output >= idle_timeout:
            raise RuntimeError(tr("run_exe.idle_timeout"))

    use_poll = select.select is _STDLIB_SELECT and hasattr(select, "poll")
    poller = select.poll() if use_poll else None
    if poller is not None:
        poller.register(fd, select.POLLIN | select.POLLHUP | select.POLLERR)

    try:
        os.set_blocking(fd, False)
        while True:
            check_cancelled()
            if poller is not None:
                ready = bool(poller.poll(200))
            else:
                rlist, _, _ = select.select([fd], [], [], 0.2)
                ready = bool(rlist)
            if ready:
                try:
                    chunk = read_chunk()
                except BlockingIOError:
                    chunk = None
                if chunk is not None:
                    if not chunk:
                        buf += decoder.decode(b"", final=True)
                        if buf.strip():
                            on_line(buf)
                        break
                    buf += decoder.decode(chunk, final=False)
                    buf = _emit_buffered_lines(buf, on_line)
            elif proc.poll() is not None:
                while True:
                    try:
                        check_cancelled()
                        chunk = read_chunk()
                    except BlockingIOError:
                        break
                    if not chunk:
                        break
                    buf += decoder.decode(chunk, final=False)
                    buf = _emit_buffered_lines(buf, on_line)
                buf += decoder.decode(b"", final=True)
                if buf.strip():
                    on_line(buf)
                break
        # A tool can close stdout long before it exits.
        while True:
            check_cancelled()
            try:
                return proc.wait(timeout=0.2)
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        try:
            kill_proc_group(proc, signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            # Children can remain in the group after its leader exits.
            kill_proc_group(proc, signal.SIGKILL)
            proc.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            logging.warning("Could not stop process group for PID %s", proc.pid, exc_info=True)
        raise
    finally:
        try:
            proc.stdout.close()
        except OSError:
            pass


def resolve_game_prefix(
    kind: str,
    obj: object,
    paths: SteamPaths | None,
) -> tuple[Path, Path | None]:
    """Resolve (prefix_dir, proton_dir) for a Steam shortcut or standalone game."""
    kind_norm = kind.strip().lower()
    if kind_norm == "steam":
        if paths is None:
            raise ValueError("SteamPaths is required to resolve a Steam game prefix.")
        appid = getattr(obj, "appid_u32", obj)
        if not isinstance(appid, int):
            raise ValueError(f"Expected integer appid or ShortcutEntry, got {type(obj).__name__}.")
        prefix_dir = paths.compatdata_dir / str(appid) / "pfx"
        from .steam_compat import get_shortcut_proton
        from .steam_paths import find_proton_binary, resolve_proton_dir

        proton_name = get_shortcut_proton(paths.config_vdf, appid)
        proton_dir = resolve_proton_dir(proton_name, paths.steam_root) if proton_name else None
        if proton_dir is None:
            proton_bin = find_proton_binary(paths.steam_root)
            proton_dir = proton_bin.parent if proton_bin is not None else None
        return (prefix_dir, proton_dir)

    if kind_norm == "standalone":
        raw_prefix = getattr(obj, "prefix_dir", None)
        if raw_prefix is None:
            raise ValueError("Standalone game object has no prefix_dir attribute.")
        prefix_dir = Path(raw_prefix)
        inner = prefix_dir / "pfx"
        if not inner.is_symlink() and inner.is_dir() and not (prefix_dir / "drive_c").is_dir():
            prefix_dir = inner

        from .steam_paths import resolve_proton_dir

        proton_name = str(getattr(obj, "proton_name", "") or "").strip()
        proton_dir = resolve_proton_dir(proton_name) if proton_name else None
        if proton_dir is None:
            defaults = list_default_proton_dirs()
            if defaults:
                proton_dir = defaults[0]
        return (prefix_dir, proton_dir)

    if kind_norm == "external":
        raw_prefix = getattr(obj, "prefix_dir", None)
        if raw_prefix is None:
            raise ValueError("External game object has no prefix_dir attribute.")
        prefix_dir = Path(raw_prefix)
        inner = prefix_dir / "pfx"
        if not inner.is_symlink() and inner.is_dir() and not (prefix_dir / "drive_c").is_dir():
            prefix_dir = inner
        proton_dir = None
        if paths is not None:
            from .steam_paths import find_proton_binary

            proton_bin = find_proton_binary(paths.steam_root)
            if proton_bin is not None:
                proton_dir = proton_bin.parent
        return (prefix_dir, proton_dir)

    raise ValueError(f"Unsupported game kind: {kind!r}")


def winetricks_proton(proton_dir: Path | None) -> Path | None:
    """The game's Proton when it carries winetricks (UMU-Proton's protonfixes), else None.

    Winetricks only runs through `umu-run winetricks`: UMU-Proton's own copy, with its cabextract,
    inside the same Steam Runtime container as the game (its wine does not run outside it)."""
    folder = proton_dir / "protonfixes" if proton_dir is not None else None
    return proton_dir if folder is not None and (folder / "winetricks").is_file() else None


def _installed_winetricks_verbs(prefix_dir: Path) -> set[str]:
    """Verbs winetricks recorded in the prefix (umu-run refuses to run one twice)."""
    try:
        lines = (prefix_dir / "winetricks.log").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return set()
    return {line.strip().lower() for line in lines if line.strip()}


def run_winetricks_verbs(
    prefix_dir: Path,
    verbs: list[str],
    proton_dir: Path | None = None,
    on_log: Callable[[str], None] | None = None,
    cancel_flag: Callable[[], bool] | None = None,
    game_name: str = "",
    snapshot_before: bool = True,
) -> None:
    """Install winetricks verbs into prefix_dir with `umu-run winetricks` (skips installed ones)."""
    if not verbs:
        raise ValueError("At least one winetricks verb is required.")
    for verb in verbs:
        if not _WINETRICKS_VERB_RE.fullmatch(verb):
            raise ValueError(f"Invalid winetricks verb: {verb!r}")
    proton = winetricks_proton(proton_dir)
    if proton is None:
        raise RuntimeError("Winetricks comes with UMU-Proton: choose UMU-Proton for this game first.")
    todo = [verb for verb in verbs if verb.lower() not in _installed_winetricks_verbs(prefix_dir)]
    if not todo:
        if on_log:
            on_log(f"Already installed: {', '.join(verbs)}")
        return

    if snapshot_before and prefix_dir.is_dir():
        try:
            from .save_sync import snapshot_prefix_state

            label = game_name.strip() or prefix_dir.name
            snapshot_path = snapshot_prefix_state(prefix_dir, label)
            if on_log and snapshot_path is not None:
                on_log(f"Created prefix snapshot before winetricks: {snapshot_path}")
        except (ImportError, AttributeError):
            pass
        except Exception as exc:
            logging.warning("Prefix snapshot before winetricks failed: %s", exc)
            if on_log:
                on_log(f"Warning: prefix snapshot failed ({exc}); continuing winetricks.")

    if cancel_flag and cancel_flag():
        raise RuntimeError("Winetricks cancelled by user.")
    umu_run = _inst.ensure_umu_run()
    prefix_dir.mkdir(parents=True, exist_ok=True)
    # Steam keeps the prefix in compatdata/<appid>/pfx: umu-run takes the folder above it, as Steam does.
    steam_layout = prefix_dir.name == "pfx" and not prefix_dir.is_symlink()
    env = build_umu_env(prefix_dir.parent if steam_layout else prefix_dir, proton)
    if on_log:
        on_log(f"Running winetricks ({', '.join(todo)}) in {prefix_dir}...")
    proc = subprocess.Popen(
        [str(umu_run), "winetricks", *todo],  # umu-run adds -q
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    def _handle_line(line: str) -> None:
        if on_log and line.strip():
            on_log(line.strip()[:160])

    rc = drain_stream_lines(proc, cancel_flag, _handle_line, "Winetricks cancelled by user.")
    if rc != 0:
        raise RuntimeError(f"winetricks exited with code {rc} for verbs: {', '.join(todo)}")


def build_umu_env(
    prefix_dir: Path,
    proton_dir: Path,
    extra_env: dict[str, str] | None = None,
    game_id: str = "umu-default",
    store: str = "none",
) -> dict[str, str]:
    """Build environment variables for executing a Windows binary via umu-run."""
    env = clean_child_env()
    env["WINEPREFIX"] = str(prefix_dir)
    env["PROTONPATH"] = str(proton_dir)
    env["GAMEID"] = game_id or "umu-default"
    env["STORE"] = store or "none"
    if extra_env:
        env.update(extra_env)
    return env


def is_win32_prefix(prefix_dir: Path) -> bool:
    """Return True if prefix_dir/system.reg declares a 32-bit (#arch=win32) Wine prefix."""
    reg_file = prefix_dir / "system.reg"
    try:
        with reg_file.open("r", encoding="utf-8", errors="ignore") as fh:
            has_win32 = False
            has_win64 = False
            for idx, line in enumerate(fh):
                if idx >= 64:
                    break
                if "#arch=win32" in line:
                    has_win32 = True
                if "#arch=win64" in line:
                    has_win64 = True
            return has_win32 and not has_win64
    except OSError:
        return False


def run_exe_in_prefix(
    exe_path: Path,
    prefix_dir: Path,
    proton_path: Path | None = None,
    game_id: str = "umu-default",
    wait: bool = True,
    allow_download: bool = True,
    *,
    cancel_flag: Callable[[], bool] | None = None,
    idle_timeout: float | None = None,
    on_line: Callable[[str], None] | None = None,
) -> int:
    """Run a Windows executable via umu-run.

    For non-interactive calls with wait=True, idle_timeout is the maximum time in seconds
    without output. Leave it unset for graphical installers waiting for user input.
    """
    if cancel_flag and cancel_flag():
        raise RuntimeError(tr("run_exe.cancelled"))
    resolved_proton = proton_path
    if resolved_proton is None:
        candidates = list_default_proton_dirs()
        if candidates:
            resolved_proton = candidates[0]
        else:
            from .steam_paths import find_proton_binary, find_steam_root

            steam_root = find_steam_root()
            steam_proton = find_proton_binary(steam_root, include_custom=False) if steam_root is not None else None
            if steam_proton is not None:
                resolved_proton = steam_proton.parent
            else:
                raise RuntimeError(
                    tr("run_exe.runtime_proton_missing")
                )

    if allow_download:
        umu_run = _inst.ensure_umu_run()
    else:
        umu_run = find_system_umu_run() or get_umu_run_path()
        if not umu_run.is_file():
            raise RuntimeError(tr("run_exe.runtime_umu_missing"))
    prefix_dir.mkdir(parents=True, exist_ok=True)
    env = build_umu_env(prefix_dir, resolved_proton, game_id=game_id)
    builtin = str(exe_path) in WINE_TOOLS
    cmd = [str(umu_run), *prefix_program_args(exe_path)]
    # A Wine tool runs from the prefix, so a same-named file in the app's folder is never picked.
    cwd = str(prefix_dir) if builtin else (str(exe_path.parent) if exe_path.parent.is_dir() else None)

    if cancel_flag and cancel_flag():
        raise RuntimeError(tr("run_exe.cancelled"))
    if wait:
        proc = subprocess.Popen(
            cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
        return drain_stream_lines(
            proc, cancel_flag, on_line or logging.debug, tr("run_exe.cancelled"), idle_timeout=idle_timeout,
        )

    subprocess.Popen(
        cmd,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return 0


def lookup_umu_codename(codename: str, store: str, db_path: Path | None = None) -> UmuDbLookupResult | None:
    """Look up a game by its store id (e.g. the GOG product id) in umu-database.csv."""
    return _lookup_umu_codename(codename, store, db_path if db_path is not None else get_umu_database_path())


def lookup_umu_database(
    exe_path: Path | None = None,
    game_title: str = "",
    store: str = "",
    db_path: Path | None = None,
) -> UmuDbLookupResult | None:
    """Look up a game in the local umu-database.csv cache by title or executable path."""
    return _lookup_umu_database(
        exe_path=exe_path,
        game_title=game_title,
        store=store,
        db_path=db_path if db_path is not None else get_umu_database_path(),
    )


def get_umu_protonfix_status(
    game_id: str,
    store: str = "",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Return protonfix/database status for a UMU game_id from local umu-database.csv."""
    return _get_umu_protonfix_status(
        game_id,
        store=store,
        db_path=db_path if db_path is not None else get_umu_database_path(),
    )

