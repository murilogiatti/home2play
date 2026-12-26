"""Maintenance cleanup: declarative rules and transactional removal (thin re-export facade)."""

from __future__ import annotations

from .cleanup_exec import (
    _cleanup_trash as _cleanup_trash,
)
from .cleanup_exec import (
    _complete_cleanup as _complete_cleanup,
)
from .cleanup_exec import (
    _finish_cleanup_item as _finish_cleanup_item,
)
from .cleanup_exec import (
    _restore_staged_cleanup_item as _restore_staged_cleanup_item,
)
from .cleanup_exec import (
    _stage_cleanup_item as _stage_cleanup_item,
)
from .cleanup_exec import (
    delete_cleanup_candidates_checked as delete_cleanup_candidates_checked,
)
from .cleanup_exec import (
    reconcile_cleanup as reconcile_cleanup,
)
from .cleanup_scan import (
    GROUP_DEFAULT_CHECKED as GROUP_DEFAULT_CHECKED,
)
from .cleanup_scan import (
    GROUP_ORDER as GROUP_ORDER,
)
from .cleanup_scan import (
    RULES as RULES,
)
from .cleanup_scan import (
    CleanupCandidate as CleanupCandidate,
)
from .cleanup_scan import (
    CleanupRule as CleanupRule,
)
from .cleanup_scan import (
    _find_compatdata_backups as _find_compatdata_backups,
)
from .cleanup_scan import (
    _find_duplicate_save_snapshots as _find_duplicate_save_snapshots,
)
from .cleanup_scan import (
    _find_imported_save_backups as _find_imported_save_backups,
)
from .cleanup_scan import (
    _find_lan_transfer_leftovers as _find_lan_transfer_leftovers,
)
from .cleanup_scan import (
    _find_launcher_prefixes as _find_launcher_prefixes,
)
from .cleanup_scan import (
    _find_library_leftovers as _find_library_leftovers,
)
from .cleanup_scan import (
    _find_library_prefixes as _find_library_prefixes,
)
from .cleanup_scan import (
    _find_managed_shader_caches as _find_managed_shader_caches,
)
from .cleanup_scan import (
    _find_old_app_logs as _find_old_app_logs,
)
from .cleanup_scan import (
    _find_old_compat_tools as _find_old_compat_tools,
)
from .cleanup_scan import (
    _find_orphan_compatdata as _find_orphan_compatdata,
)
from .cleanup_scan import (
    _find_orphan_desktop_files as _find_orphan_desktop_files,
)
from .cleanup_scan import (
    _find_orphan_game_caches as _find_orphan_game_caches,
)
from .cleanup_scan import (
    _find_orphan_shadercache as _find_orphan_shadercache,
)
from .cleanup_scan import (
    _find_prefix_caches as _find_prefix_caches,
)
from .cleanup_scan import (
    _find_rotated_game_logs as _find_rotated_game_logs,
)
from .cleanup_scan import (
    _find_runtime_leftovers as _find_runtime_leftovers,
)
from .cleanup_scan import (
    _find_steam_logs as _find_steam_logs,
)
from .cleanup_scan import (
    _find_unused_umu_database as _find_unused_umu_database,
)
from .cleanup_scan import (
    _is_orphan_desktop_file as _is_orphan_desktop_file,
)
from .cleanup_scan import (
    _ScanContext as _ScanContext,
)
from .cleanup_scan import (
    _steam_library_accessible as _steam_library_accessible,
)
from .cleanup_scan import (
    find_cleanup_candidates as find_cleanup_candidates,
)
from .cleanup_scan import (
    is_default_checked as is_default_checked,
)
from .fsutil import remove_path_or_tree as remove_path_or_tree
from .operations import record_receipt as record_receipt
from .operations import write_journal as write_journal
from .steam_prefixes import external_prefix_roots as external_prefix_roots
