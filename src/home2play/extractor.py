"""Archive extraction and Windows setup.exe runner via Proton (thin re-export facade)."""

from __future__ import annotations

import os as os
import shutil as shutil
import subprocess as subprocess

from . import runtime_manager as runtime_manager
from .archive_extract import (
    _MAX_7Z_LINE_BYTES as _MAX_7Z_LINE_BYTES,
)
from .archive_extract import (
    _MAX_7Z_LISTING_BYTES as _MAX_7Z_LISTING_BYTES,
)
from .archive_extract import (
    _MAX_7Z_LISTING_LINES as _MAX_7Z_LISTING_LINES,
)
from .archive_extract import (
    _MAX_ARCHIVE_ENTRIES as _MAX_ARCHIVE_ENTRIES,
)
from .archive_extract import (
    _MAX_ARCHIVE_FILE_BYTES as _MAX_ARCHIVE_FILE_BYTES,
)
from .archive_extract import (
    _MAX_ARCHIVE_TOTAL_BYTES as _MAX_ARCHIVE_TOTAL_BYTES,
)
from .archive_extract import (
    _MIN_SIZE_BUDGET as _MIN_SIZE_BUDGET,
)
from .archive_extract import (
    ARCHIVE_SUFFIXES as ARCHIVE_SUFFIXES,
)
from .archive_extract import (
    MAX_COMPRESSION_RATIO as MAX_COMPRESSION_RATIO,
)
from .archive_extract import (
    InsufficientSpaceError as InsufficientSpaceError,
)
from .archive_extract import (
    _archive_limits as _archive_limits,
)
from .archive_extract import (
    _check_unsafe_member_path as _check_unsafe_member_path,
)
from .archive_extract import (
    _collect_regular_files as _collect_regular_files,
)
from .archive_extract import (
    _drain_stream_lines as _drain_stream_lines,
)
from .archive_extract import (
    _estimate_archive_uncompressed_bytes as _estimate_archive_uncompressed_bytes,
)
from .archive_extract import (
    _extract_tar_safe as _extract_tar_safe,
)
from .archive_extract import (
    _extract_zip_safe as _extract_zip_safe,
)
from .archive_extract import (
    _find_7z_bin as _find_7z_bin,
)
from .archive_extract import (
    _is_tar_archive as _is_tar_archive,
)
from .archive_extract import (
    _merge_staging_dir as _merge_staging_dir,
)
from .archive_extract import (
    _move_file_replace as _move_file_replace,
)
from .archive_extract import (
    _precheck_7z_archive as _precheck_7z_archive,
)
from .archive_extract import (
    _raise_walk_error as _raise_walk_error,
)
from .archive_extract import (
    _remove_empty_tree as _remove_empty_tree,
)
from .archive_extract import (
    _set_aside as _set_aside,
)
from .archive_extract import (
    _strip_symlinks_and_specials as _strip_symlinks_and_specials,
)
from .archive_extract import (
    _too_big_error as _too_big_error,
)
from .archive_extract import (
    _unwrap_single_folder as _unwrap_single_folder,
)
from .archive_extract import (
    archive_parts as archive_parts,
)
from .archive_extract import (
    archive_set_size as archive_set_size,
)
from .archive_extract import (
    check_disk_space as check_disk_space,
)
from .archive_extract import (
    extract_archive_to_dir as extract_archive_to_dir,
)
from .archive_extract import (
    extract_game_archive as extract_game_archive,
)
from .archive_extract import (
    is_archive as is_archive,
)
from .archive_extract import (
    is_supported_game_archive as is_supported_game_archive,
)
from .archive_extract import (
    sanitize_folder_name as sanitize_folder_name,
)
from .archive_extract import (
    suggest_target_name as suggest_target_name,
)
from .i18n import tr as tr
from .installer_runner import (
    _APPDATA_SKIP_DIRS as _APPDATA_SKIP_DIRS,
)
from .installer_runner import (
    _NO_ROOT_DIR as _NO_ROOT_DIR,
)
from .installer_runner import (
    _NON_GAME_EXE_PREFIXES as _NON_GAME_EXE_PREFIXES,
)
from .installer_runner import (
    _SYSTEM_DIRS as _SYSTEM_DIRS,
)
from .installer_runner import (
    DRIVE_C_GAME_PARENTS as DRIVE_C_GAME_PARENTS,
)
from .installer_runner import (
    INSTALLER_SOURCE_DRIVE as INSTALLER_SOURCE_DRIVE,
)
from .installer_runner import (
    INSTALLER_TARGET_DRIVE as INSTALLER_TARGET_DRIVE,
)
from .installer_runner import (
    InstallerIsolationError as InstallerIsolationError,
)
from .installer_runner import (
    InstallerSandbox as InstallerSandbox,
)
from .installer_runner import (
    ToolMissingError as ToolMissingError,
)
from .installer_runner import (
    UnarcError as UnarcError,
)
from .installer_runner import (
    _adopt_from_drive_c as _adopt_from_drive_c,
)
from .installer_runner import (
    _adopt_installed_elsewhere as _adopt_installed_elsewhere,
)
from .installer_runner import (
    _child_dirs as _child_dirs,
)
from .installer_runner import (
    _confine_umu_container as _confine_umu_container,
)
from .installer_runner import (
    _disposable_copy as _disposable_copy,
)
from .installer_runner import (
    _drive_c_search_bases as _drive_c_search_bases,
)
from .installer_runner import (
    _drive_target as _drive_target,
)
from .installer_runner import (
    _exposes_home as _exposes_home,
)
from .installer_runner import (
    _installed_elsewhere_roots as _installed_elsewhere_roots,
)
from .installer_runner import (
    _installer_command as _installer_command,
)
from .installer_runner import (
    _installer_data_size as _installer_data_size,
)
from .installer_runner import (
    _installer_prefix_parent as _installer_prefix_parent,
)
from .installer_runner import (
    _installer_trace as _installer_trace,
)
from .installer_runner import (
    _is_non_game_helper_exe as _is_non_game_helper_exe,
)
from .installer_runner import (
    _repack_data_size as _repack_data_size,
)
from .installer_runner import (
    _sandbox_umu_installer as _sandbox_umu_installer,
)
from .installer_runner import (
    _scan_drive_c_bases as _scan_drive_c_bases,
)
from .installer_runner import (
    _tree_bytes as _tree_bytes,
)
from .installer_runner import (
    extract_gog_installer as extract_gog_installer,
)
from .installer_runner import (
    find_games_in_drive_c as find_games_in_drive_c,
)
from .installer_runner import (
    game_root_from_new_files as game_root_from_new_files,
)
from .installer_runner import (
    installer_arguments as installer_arguments,
)
from .installer_runner import (
    installer_drives as installer_drives,
)
from .installer_runner import (
    installer_workdir as installer_workdir,
)
from .installer_runner import (
    isolate_installer_prefix as isolate_installer_prefix,
)
from .installer_runner import (
    run_windows_installer as run_windows_installer,
)
from .installer_runner import (
    to_wine_path as to_wine_path,
)
from .installer_runner import (
    unsafe_prefix_drives as unsafe_prefix_drives,
)
from .steam_paths import find_proton_binary as find_proton_binary
from .steam_paths import find_steam_root as find_steam_root
