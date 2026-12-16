""""Remove everything home2play added" (before deleting the AppImage).

Games, prefixes and save contents stay on disk: each game has its own guided uninstall.
What goes: the runtimes home2play downloaded, its settings, caches and logs, and the changes
it recorded in system-changes.json that can be undone without root (Flatpak Steam access).
Changes that need root are listed with the command that undoes them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from .app_paths import cache_dir, config_dir, data_dir, state_dir
from .fsutil import remove_path_or_tree
from .i18n import tr

if TYPE_CHECKING:
    from .runtime_uninstall import RuntimeItem

RUNTIMES = "runtimes"
APP_DATA = "app_data"
SYSTEM_CHANGES = "system_changes"


@dataclass
class RemovalPart:
    key: str
    paths: list[Path] = field(default_factory=list)
    default_on: bool = True


@dataclass
class RemovalResult:
    removed: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    root_commands: list[str] = field(default_factory=list)


def _has_linked_parent(path: Path) -> bool:
    return any(parent.is_symlink() for parent in path.absolute().parents)


def data_dirs() -> list[Path]:
    """Return real data directories."""
    d = data_dir()
    if not _has_linked_parent(d) and not d.is_symlink() and d.is_dir():
        return [d]
    return []


# What home2play itself writes in its data folder. Anything else there (a backup someone put
# there by hand, files of a newer version) is left alone and listed by unknown_data_entries().
_OWN_DATA_ENTRIES = (
    "logs",
    "runtime",
    "covers",
    "libraries.json",
    "libraries.lock",
    "vdf_queue.json",
    "vdf_queue.lock",
    "vdf_queue.apply.lock",
    "cleanup.lock",
    "receipts.json",
    "receipts.lock",
    "restore.lock",
    "home2play.log",
    "home2play.log.1",
    "home2play.log.2",
    "home2play-faults.log",
    "home2play-faults.log.1",
)
_LEDGER_ENTRIES = ("system-changes.json", "system-changes.json.lock")


def unknown_data_entries() -> list[Path]:
    """Files in home2play's data folder that "Remove everything" does not manage."""
    known = {*_OWN_DATA_ENTRIES, *_LEDGER_ENTRIES}
    out: list[Path] = []
    for data in data_dirs():
        try:
            out += [p for p in data.iterdir() if p.name not in known]
        except OSError:
            continue
    return sorted(out)


def _removable_runtimes() -> list[RuntimeItem]:
    from .runtime_manager import get_user_vulkan_layer_dir
    from .runtime_uninstall import MANGOHUD, list_runtimes

    layers = get_user_vulkan_layer_dir()
    linked_layers = layers.is_symlink() or _has_linked_parent(layers)
    return [
        item for item in list_runtimes()
        if not item.path.is_symlink() and not _has_linked_parent(item.path)
        and not (item.kind == MANGOHUD and linked_layers)
    ]


def plan() -> list[RemovalPart]:
    """What "Remove everything" would remove, by part (only parts that have something)."""
    from .system_changes import ledger_path, list_changes

    parts: list[RemovalPart] = []
    runtimes = [item.path for item in _removable_runtimes()]
    if runtimes:
        parts.append(RemovalPart(RUNTIMES, runtimes))
    app_paths = [
        d / name for d in data_dirs() for name in _OWN_DATA_ENTRIES if (d / name).exists() or (d / name).is_symlink()
    ]
    for path in (config_dir(), state_dir(), cache_dir()):
        if not _has_linked_parent(path) and (path.is_symlink() or path.is_dir()):
            app_paths.append(path)
    if app_paths:
        parts.append(RemovalPart(APP_DATA, app_paths))
    ledger = ledger_path()
    if not _has_linked_parent(ledger) and not ledger.is_symlink() and list_changes():
        parts.append(RemovalPart(SYSTEM_CHANGES, []))
    return parts


def execute(parts: list[RemovalPart]) -> RemovalResult:
    """Remove the chosen parts. Runtimes first (they read app data), the ledger last."""
    from .system_changes import KIND_FLATPAK_ACCESS, forget_change, ledger_path, list_changes

    result = RemovalResult()
    keys = {p.key for p in parts}
    data_roots = data_dirs()
    ledger = ledger_path()
    if RUNTIMES in keys:
        from .runtime_uninstall import uninstall

        removed, errors = uninstall(_removable_runtimes())
        result.removed += removed
        result.errors += errors
    if SYSTEM_CHANGES in keys and not _has_linked_parent(ledger) and not ledger.is_symlink():
        for change in list_changes():
            kind, target = str(change.get("kind")), str(change.get("target"))
            if kind == KIND_FLATPAK_ACCESS:
                from .steam_sandbox import revoke_flatpak_access

                ok, out = revoke_flatpak_access([Path(target)])
                if ok:
                    forget_change(kind, target)
                    result.removed.append(f"Flatpak Steam: {target}")
                else:
                    result.errors.append(f"Flatpak Steam {target}: {out}")
            elif change.get("needs_root"):
                result.root_commands.append(str(change.get("undo")))
    data_root = data_dir()
    for part in parts:
        if part.key != APP_DATA:
            continue
        for path in part.paths:
            try:
                if _has_linked_parent(path):
                    raise OSError(tr("remove_all.error_symlink_parent"))
                if path.is_symlink():
                    path.unlink()
                elif path != data_root:
                    remove_path_or_tree(path, ignore_errors=False)
                else:
                    continue
                result.removed.append(str(path))
            except OSError as exc:
                result.errors.append(f"{path}: {exc}")
    if APP_DATA in keys and not result.root_commands and not result.errors and not _has_linked_parent(ledger):
        for leftover in (ledger, ledger.with_name(_LEDGER_ENTRIES[1])):
            leftover.unlink(missing_ok=True)
    if APP_DATA in keys:
        for data in data_roots:
            try:
                if not _has_linked_parent(data) and not data.is_symlink():
                    data.rmdir()
            except OSError:
                pass
    logging.info("Remove everything: %d removed, %d errors", len(result.removed), len(result.errors))
    return result


def running_appimage_hint() -> str:
    """The AppImage file to delete last, when running from one."""
    from .app_updater import get_running_appimage

    appimage = get_running_appimage()
    return str(appimage) if appimage is not None else ""

