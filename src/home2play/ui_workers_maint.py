"""Background QThread worker classes for the Maintenance page."""

from __future__ import annotations

import json
import shutil
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from zipfile import ZipFile

from PySide6.QtCore import QThread, Signal

from . import save_sync_repo
from .cleanup import CleanupCandidate, delete_cleanup_candidates_checked, find_cleanup_candidates
from .i18n import tr
from .library import discover_libraries
from .runtime_manager import (
    get_compat_tools_dir,
    get_mangohud_dir,
    get_optiscaler_dir,
    get_steamrt4_dir,
    get_umu_run_path,
    is_steamrt4_valid,
    list_default_proton_dirs,
)
from .steam_paths import (
    SteamPaths,
    dir_size_bytes_many,
    find_proton_binary,
    find_steam_root,
    measured_dir_size_bytes,
)
from .steam_prefixes import (
    _prefix_has_unconventional_saves,
    backup_prefix_candidates_to_zip,
)
from .ui_cards import _format_worker_error, _is_wine_game_running


class MaintHealthWorker(QThread):
    """Collect runtime health and disk usage metrics for the Maintenance page."""

    read_only = True  # only reads: closing the window never waits for it on screen

    ready = Signal(int, dict)
    failed = Signal(int, str)

    def __init__(
        self,
        req_id: int,
        paths: SteamPaths | None,
        cached_bytes: int,
        *,
        find_steam_root_fn: Callable[[], Path | None] | None = None,
    ) -> None:
        super().__init__()
        self._req_id = req_id
        self._paths = paths
        self._cached_bytes = cached_bytes
        self._find_steam_root = find_steam_root_fn or find_steam_root

    def run(self) -> None:
        try:
            self._collect()
        except Exception as exc:
            self.failed.emit(self._req_id, _format_worker_error(exc))

    def _collect(self) -> None:
        steam_root = self._find_steam_root()
        has_steam_proton = (
            steam_root is not None and find_proton_binary(steam_root) is not None
        )
        missing_status = (
            tr("maint.status_optional_steam")
            if has_steam_proton
            else tr("maint.status_missing")
        )

        from .runtime_manager import find_system_umu_run

        umu_path = find_system_umu_run() or get_umu_run_path()
        umu_status = (
            f"{tr('maint.status_ok')} ({umu_path})"
            if umu_path.is_file()
            else missing_status
        )

        proton_dirs = list_default_proton_dirs()
        proton_status = (
            f"{len(proton_dirs)} ({proton_dirs[0].name})" if proton_dirs else missing_status
        )

        steamrt4_dir = get_steamrt4_dir()
        if not steamrt4_dir.is_dir() and not steamrt4_dir.is_symlink():
            rt4_status = missing_status
        elif is_steamrt4_valid():
            rt4_status = tr("maint.status_ok")
        else:
            rt4_status = tr("maint.status_corrupted")

        from .runtime_manager import _load_versions, official_mangohud_installed, system_mangohud_installed

        if official_mangohud_installed():
            mh_ver = str(_load_versions().get("mangohud_installed_version") or "")
            mangohud_status = f"{tr('maint.status_ok')} ({mh_ver})" if mh_ver else tr("maint.status_ok")
        elif system_mangohud_installed():
            mangohud_status = tr("maint.mangohud_system")
        else:
            mangohud_status = tr("maint.status_missing")

        prefix_dirs: list[Path] = []
        seen_prefix_roots: set[Path] = set()

        def _add_prefix_root(path: Path) -> None:
            if not path.is_dir():
                return
            try:
                resolved = path.resolve()
            except OSError:
                resolved = path
            if resolved in seen_prefix_roots:
                return
            seen_prefix_roots.add(resolved)
            prefix_dirs.append(path)

        if self._paths is not None:
            _add_prefix_root(self._paths.compatdata_dir)
        games_dir = Path.home() / "Games"
        if games_dir.is_dir():
            try:
                for child in games_dir.iterdir():
                    if child.is_dir():
                        for sub_name in ("prefix", "pfx", "wineprefix"):
                            _add_prefix_root(child / sub_name)
            except OSError:
                pass
        for extra_pfx_root in (
            games_dir / "Prefixes",
            games_dir / ".prefixes",
            Path.home() / "Prefixes",
        ):
            _add_prefix_root(extra_pfx_root)
        try:
            for lib in discover_libraries():
                _add_prefix_root(lib.prefixes_dir)
        except OSError:
            pass
        prefixes_bytes = dir_size_bytes_many(prefix_dirs)

        from .runtime_manager import get_umu_dir

        raw_runtime_dirs = (
            get_umu_dir(),
            get_compat_tools_dir(),
            get_steamrt4_dir(),
            get_mangohud_dir(),
            get_optiscaler_dir().parent,
        )
        runtime_dirs: list[Path] = []
        seen_rt_dirs: list[Path] = []
        for candidate in raw_runtime_dirs:
            if not candidate.is_dir() or candidate.is_symlink():
                continue
            try:
                res = candidate.resolve()
            except OSError:
                res = candidate
            if any(res == existing or res.is_relative_to(existing) for existing in seen_rt_dirs):
                continue
            seen_rt_dirs = [p for p in seen_rt_dirs if not p.is_relative_to(res)]
            runtime_dirs = [p for p in runtime_dirs if not p.is_relative_to(res)]
            seen_rt_dirs.append(res)
            runtime_dirs.append(res)
        runtimes_bytes = dir_size_bytes_many(runtime_dirs)

        from .extractor import _find_7z_bin
        from .runtime_manager import _has_optiscaler_dll
        from .steam_paths import list_installed_protons

        if _has_optiscaler_dll(get_optiscaler_dir()):
            opti_ver = str(_load_versions().get("optiscaler_installed_version") or "")
            optiscaler_status = f"{tr('maint.status_ok')} ({opti_ver})" if opti_ver else tr("maint.status_ok")
        else:
            optiscaler_status = tr("runtimes.status_not_downloaded")
        steam_protons = [
            label for tool_id, label in (list_installed_protons(steam_root) if steam_root is not None else [])
            if not tool_id.lower().startswith(("ge-proton", "umu-proton"))
        ]
        # What home2play still calls on the system (each optional; games are never unpacked here).
        tools = {
            "7z": _find_7z_bin() is not None,  # OptiScaler's download is a .7z
            "innoextract": shutil.which("innoextract") is not None,  # GOG offline installers
        }

        self.ready.emit(
            self._req_id,
            {
                "optiscaler_status": optiscaler_status,
                "steam_protons": steam_protons,
                "tools": tools,
                "umu_status": umu_status,
                "proton_status": proton_status,
                "rt4_status": rt4_status,
                "mangohud_status": mangohud_status,
                "prefixes_bytes": prefixes_bytes,
                "runtimes_bytes": runtimes_bytes,
                "caches_bytes": self._cached_bytes,
            },
        )


@dataclass(frozen=True)
class OldSaveNotice:
    kind: str
    root: Path
    count: int
    size_bytes: int


def find_old_save_notices(
    roots: tuple[tuple[str, Path], ...], *, cancelled: Callable[[], bool],
) -> list[OldSaveNotice]:
    """Preview prunable revisions only in existing, recognized sync folders; never write."""
    notices: list[OldSaveNotice] = []
    seen: set[Path] = set()
    for kind, root in roots:
        if cancelled():
            break
        try:
            if root.is_symlink():
                continue
            resolved = root.resolve(strict=True)
            if resolved in seen or not resolved.is_dir():
                continue
            seen.add(resolved)
            marker = resolved / save_sync_repo.ROOT_MARKER
            if not marker.is_file() or marker.is_symlink():
                continue
            with marker.open("rb") as handle:
                data = handle.read(4097)
            if len(data) > 4096:
                continue
            info = json.loads(data)
            if not isinstance(info, dict) or info.get("format") != save_sync_repo.FORMAT:
                continue
            count = size = 0
            for game in resolved.iterdir():
                if cancelled():
                    return []
                if game.name.startswith(".") or game.is_symlink() or not game.is_dir():
                    continue
                plan = save_sync_repo.plan_cleanup(game)
                count += len(plan.remove)
                size += plan.freed_bytes
            if count:
                notices.append(OldSaveNotice(kind, resolved, count, size))
        except (OSError, RuntimeError, ValueError):
            continue
    return notices


class MaintScanWorker(QThread):
    """Scan for cleanup candidates without copying saves or deleting anything."""

    found = Signal(list)
    old_saves_found = Signal(list)
    cancelled = Signal()
    failed = Signal(str)

    def __init__(self, paths: SteamPaths | None, *, save_roots: tuple[tuple[str, Path], ...] = ()) -> None:
        super().__init__()
        self._paths = paths
        self._save_roots = save_roots
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()
        self.requestInterruption()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set() or self.isInterruptionRequested()

    def run(self) -> None:
        try:
            if self.is_cancelled():
                self.cancelled.emit()
                return
            cands = find_cleanup_candidates(
                self._paths,
                include_system_caches=True,
                cancelled=self.is_cancelled,
            )
            notices = find_old_save_notices(self._save_roots, cancelled=self.is_cancelled)
            if self.is_cancelled():
                self.cancelled.emit()
                return
            self.old_saves_found.emit(notices)
            self.found.emit(cands)
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))


class MaintDeleteWorker(QThread):
    """Delete selected cleanup candidates with optional unverified save backup."""

    done = Signal(int, object, list, list, str)  # freed bytes as object (can pass 2 GiB)
    progress = Signal(int, int)
    failed = Signal(str)

    def __init__(
        self,
        paths: SteamPaths | None,
        target_items: list[CleanupCandidate],
        allow_unverified: bool,
        do_backup_unverified: bool,
        *,
        cached_candidates: list[CleanupCandidate] | None = None,
    ) -> None:
        super().__init__()
        self._paths = paths
        self._items = target_items
        self._allow_unverified = allow_unverified
        self._backup_unverified = do_backup_unverified
        self._cached_candidates = cached_candidates
        self._cancel_event = threading.Event()
        self.was_cancelled = False

    def cancel(self) -> None:
        self._cancel_event.set()
        self.requestInterruption()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set() or self.isInterruptionRequested()

    def run(self) -> None:
        try:
            if self.is_cancelled():
                self.was_cancelled = True
                self.done.emit(0, 0, [], list(self._cached_candidates or []), "")
                return
            if _is_wine_game_running():
                raise RuntimeError(tr("cleanup.wine_running"))
            backup_zip_str = ""
            backed_up_paths: set[Path] | None = None
            if self._backup_unverified:
                backed_up_paths = set()
                unverified_items = [
                    c for c in self._items if c.has_saves and not c.saves_verified_migrated
                ]
                if unverified_items:
                    if any(
                        item.path.is_symlink() or _prefix_has_unconventional_saves(item.path)
                        for item in unverified_items
                    ):
                        raise RuntimeError(tr("cleanup.backup_incomplete"))
                    try:
                        zip_path, games_backed, files_backed = backup_prefix_candidates_to_zip(
                            unverified_items, cancelled=self.is_cancelled
                        )
                    except InterruptedError:
                        self.was_cancelled = True
                        self.done.emit(0, 0, [], list(self._cached_candidates or []), "")
                        return
                    if self.is_cancelled():
                        zip_path.unlink(missing_ok=True)
                        self.was_cancelled = True
                        self.done.emit(0, 0, [], list(self._cached_candidates or []), "")
                        return
                    with ZipFile(zip_path) as archive:
                        if not files_backed or games_backed != len(unverified_items) or archive.testzip() is not None:
                            raise RuntimeError(tr("cleanup.backup_incomplete"))
                    backup_zip_str = str(zip_path)
                    backed_up_paths.update(item.path.resolve() for item in unverified_items)
            if self.is_cancelled():
                self.was_cancelled = True
                self.done.emit(0, 0, [], list(self._cached_candidates or []), backup_zip_str)
                return
            if _is_wine_game_running():
                raise RuntimeError(tr("cleanup.wine_running"))
            cancel_triggered = False

            def _check_cancel() -> bool:
                nonlocal cancel_triggered
                if self.is_cancelled():
                    cancel_triggered = True
                    return True
                return False

            removed_paths: set[Path] = set()
            deleted, freed, errs = delete_cleanup_candidates_checked(
                self._paths,
                self._items,
                include_system_caches=True,
                allow_unverified_saves=self._allow_unverified,
                backed_up_paths=backed_up_paths,
                cancelled=_check_cancel,
                progress_cb=self.progress.emit,
                removed_paths_out=removed_paths,
            )
            self.was_cancelled = cancel_triggered and deleted < len(self._items)
            cached = list(self._cached_candidates or [])
            if removed_paths:
                new_cands: list[CleanupCandidate] = []
                for c in cached:
                    if c.path not in removed_paths:
                        new_cands.append(c)
                    elif c.category == "Prefix Cache" and c.path.name.lower() == "temp" and c.path.is_dir():
                        sz = measured_dir_size_bytes(c.path) or 0
                        if sz > 0:
                            new_cands.append(replace(c, size_bytes=sz))
            elif deleted > 0:
                target_paths = {item.path for item in self._items}
                new_cands = [
                    c for c in cached
                    if c.path not in target_paths or c.path.exists() or c.path.is_symlink()
                ]
            else:
                new_cands = cached
            self.done.emit(deleted, freed, errs, new_cands, backup_zip_str)
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))


class MaintBackupWorker(QThread):
    """Back up saves from a single prefix cleanup candidate into a zip archive."""

    done = Signal(str, int)
    failed = Signal(str)

    def __init__(self, target_cand: CleanupCandidate) -> None:
        super().__init__()
        self._cand = target_cand

    def run(self) -> None:
        try:
            zip_path, _games, files_backed = backup_prefix_candidates_to_zip(
                [self._cand]
            )
            if files_backed <= 0:
                try:
                    zip_path.unlink(missing_ok=True)
                except OSError:
                    pass
            self.done.emit(str(zip_path), files_backed)
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))
