"""Backup/Sync page (per-game snapshots, Ludusavi import/export) and the folder Save Sync dialog."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
import zipfile
from collections import Counter
from collections.abc import Callable, Mapping
from html import escape
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import QCloseEvent, QDesktopServices, QFont, QPalette
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__, save_sources
from .. import ludusavi as lds
from ..app_paths import saves_dir
from ..i18n import tr
from ..play_monitor import running_game_prefixes
from ..save_sources import is_nexus_running, nexus_save_sources, saves_size, steam_save_sources
from ..save_sync import (
    SNAPSHOT_KEEP_DEFAULT,
    ExtraDirs,
    SaveArchiveEntry,
    SteamCloudAppMismatch,
    StoredSyncCopy,
    SyncDryRunPreview,
    SyncGameTarget,
    SyncPlanItem,
    SyncRemoteChangedError,
    _game_slug_hashed,
    _resolve_wine_root,
    _slugify,
    archive_has_steamcloud,
    auto_snapshot,
    list_save_archives,
    list_unlinked_sync_copies,
    mark_newer_elsewhere,
    newest_save_mtime,
    plan_sync_all,
    preview_sync_operation,
    prune_all_snapshots,
    pull_game_saves,
    push_game_saves,
    remove_restored_snapshot,
    restore_snapshot_safely,
    restored_snapshot_matches,
    snapshot_after_play,
    snapshot_dir_for,
    snapshot_display_name,
    snapshot_steamcloud_appid,
    sync_dir,
)
from ..standalone import StandaloneGame, game_log_dir
from ..steam_paths import SteamPaths, invalidate_process_cache, is_steam_running
from ..steam_vdf import shutdown_steam
from ..ui_cards import (
    PlainMessageBox,
    _dialog_parent,
    _format_worker_error,
    _is_wine_game_running,
    _pick_dir_async,
    _setting_bool,
    _SortableTableItem,
    ask_yes_no,
    dialog_footer,
    format_size_bytes,
    page_layout,
    section_card,
    show_text_dialog,
)
from ..ui_kit import Banner, Collapsible, SideSplitter, UniformRowLayout, WrapCheckBox, link_button
from ..ui_kit import label as kit_label
from ..ui_workers import SteamOpWorker
from ..ui_workers_library import close_steam_for_edit

if TYPE_CHECKING:
    from ..ui import MainWindow

AUTO_SNAPSHOT_KEY = "safety/auto_snapshot"
KEEP_KEY = "saves/keep_snapshots"
AFTER_PLAY_KEY = "saves/snapshot_after_play"
LUDUSAVI_DIR_KEY = "saves/ludusavi_folder"


class SaveTarget(NamedTuple):
    """A game whose Wine prefix (and maybe extra folders) holds saves."""

    name: str
    prefix_dir: Path
    game_dir: Path | None
    steam_appid: int | None
    run_log: Path | None  # launch.sh run log (library games only)
    source: str = "deckinstall"  # deckinstall, shortcut, steam, heroic, lutris, bottles, hydra, umu, nexus
    extra_dirs: ExtraDirs = ()  # e.g. Steam's local cloud folder



def _format_version_date(ts: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts > 0 else "?"


def describe_shared_versions(heads: tuple[Any, ...]) -> str:
    """One line per shared version: device, date, size and number of files."""
    lines = []
    for head in heads:
        lines.append(tr(
            "save_sync.version_line", device=head.device_label or "?", date=_format_version_date(head.created_at),
            size=format_size_bytes(head.uncompressed_bytes or head.stored_bytes), files=head.file_count,
            version=head.app_version or "?",
        ))
    return "\n".join(lines)

def source_label(source: str) -> str:
    """Name shown in the "Origin" column."""
    labels = {
        "deckinstall": "home2play",
        "shortcut": tr("saves.source_shortcut"),
        "steam": "Steam",
        "heroic": "Heroic",
        "lutris": "Lutris",
        "bottles": "Bottles",
        "faugus": "Faugus",
        "hydra": "Hydra",
        "umu": "UMU",
        "nexus": "Nexus",
    }
    return labels.get(source, source)


def scan_external_save_targets(paths: SteamPaths | None, home: Path | None = None) -> list[SaveTarget]:
    """Steam store games, Hydra/UMU prefixes and Nexus games (read only; run off the UI thread)."""
    from ..adopt import HYDRA, UMU, find_adoption_candidates

    home = home or save_sources.default_home()
    out: list[SaveTarget] = []
    if paths is not None:
        try:
            for es in steam_save_sources(paths):
                out.append(
                    SaveTarget(es.name, es.prefix_dir, es.game_dir, es.steam_appid, None, "steam", es.extra_dirs)
                )
        except Exception as exc:  # one broken source must not hide the others
            logging.getLogger(__name__).warning("Steam save scan failed: %s", exc)
    try:
        for c in find_adoption_candidates(home=home, kinds=(HYDRA, UMU)):
            if c.prefix_dir is not None and c.runner != "linux" and c.prefix_dir.is_dir():
                out.append(SaveTarget(c.name, c.prefix_dir, c.game_dir, c.steam_appid, None, c.kind))
    except Exception as exc:
        logging.getLogger(__name__).warning("Hydra/UMU save scan failed: %s", exc)
    try:
        for es in nexus_save_sources(home):
            out.append(SaveTarget(es.name, es.prefix_dir, es.game_dir, None, None, "nexus"))
    except Exception as exc:
        logging.getLogger(__name__).warning("Nexus save scan failed: %s", exc)
    return out


class SaveRow(NamedTuple):
    """One line of the Backup/Sync table (target None: snapshots of a game no longer installed)."""

    slug: str
    name: str
    target: SaveTarget | None
    snapshots: int
    last_mtime: float
    size_bytes: int
    origin_hint: str = ""
    legacy: tuple[str, ...] = ()
    ambiguous: bool = False


def snapshot_keep(settings: QSettings) -> int:
    """Snapshots kept per game (setting saves/keep_snapshots)."""
    try:
        value = int(str(settings.value(KEEP_KEY, SNAPSHOT_KEEP_DEFAULT)))
    except (TypeError, ValueError):
        return SNAPSHOT_KEEP_DEFAULT
    return max(1, min(50, value))


def _target_size_key(target: SaveTarget) -> str:
    """Unique lookup key per game target so same-name games keep independent sizes."""
    return f"{_slugify(target.name)}|{target.prefix_dir}"


def _resolved_prefix_key(prefix_dir: Path) -> Path | None:
    if not prefix_dir.exists():
        return None
    try:
        return _resolve_wine_root(prefix_dir).resolve()
    except OSError:
        return None


def collect_save_targets(win: MainWindow) -> list[SaveTarget]:
    """Library, Steam shortcut and other-launcher games with a Wine prefix (first matching target wins)."""
    targets: list[SaveTarget] = []
    for sg in win._standalone_games:
        targets.append(
            SaveTarget(sg.name, sg.prefix_dir, sg.game_dir, sg.steam_appid, game_log_dir(sg) / "run.log")
        )
    if win.paths is not None:
        for entry in win._steam_shortcuts:
            if entry.appid_u32 in getattr(win, "_library_steam_games", {}):
                continue
            compat = win.paths.compatdata_dir / str(entry.appid_u32)
            pfx = compat / "pfx" if (compat / "pfx").is_dir() else compat
            raw_dir = entry.start_dir.strip().strip('"')
            targets.append(
                SaveTarget(entry.app_name, pfx, Path(raw_dir) if raw_dir else None, None, None, "shortcut")
            )
    for ext in win._external_games:
        if ext.prefix_dir is not None and ext.runner != "linux":
            targets.append(SaveTarget(ext.name, ext.prefix_dir, ext.game_dir, None, None, ext.source))
    targets.extend(win._external_save_targets)
    seen: set[tuple[str, Path | None]] = set()
    unique: list[SaveTarget] = []
    for t in targets:
        key = (_game_slug_hashed(t.name), _resolved_prefix_key(t.prefix_dir) or t.prefix_dir)
        if key not in seen:
            seen.add(key)
            unique.append(t)
    return unique


def build_save_rows(targets: list[SaveTarget], archives: list[SaveArchiveEntry]) -> list[SaveRow]:
    """Group snapshot archives per game; games without snapshots and orphan snapshots included."""
    stats: dict[str, list[float]] = {}  # slug -> [count, last mtime, size]
    latest_snap_name: dict[str, tuple[float, str]] = {}
    has_ludusavi: set[str] = set()
    for a in archives:
        if a.kind not in ("save_snapshot", "state_snapshot") or not a.game_slug:
            continue
        st = stats.setdefault(a.game_slug, [0, 0.0, 0])
        st[2] += a.size_bytes
        if a.kind == "save_snapshot":
            st[0] += 1
            st[1] = max(st[1], a.mtime)
            name = a.path.name
            if "ludusavi-import" in name:
                has_ludusavi.add(a.game_slug)
            prev = latest_snap_name.get(a.game_slug)
            if prev is None or a.mtime >= prev[0]:
                latest_snap_name[a.game_slug] = (a.mtime, name)

    def _hint(slug: str, *, orphan: bool) -> str:
        latest = latest_snap_name.get(slug, (0.0, ""))[1]
        if "ludusavi-import" in latest or (orphan and slug in has_ludusavi):
            return "ludusavi"
        return ""

    rows: list[SaveRow] = []
    owners: dict[str, int] = {}
    for t in targets:
        for key in {_slugify(t.name), _game_slug_hashed(t.name)}:
            owners[key] = owners.get(key, 0) + 1
    for t in targets:
        current = snapshot_dir_for(t.name, prefix_dir=t.prefix_dir, game_dir=t.game_dir).name
        aliases = (_game_slug_hashed(t.name), _slugify(t.name))
        # State snapshots and Ludusavi imports are filed under the plain game name: fold them into the
        # installed game, unless several games share that name (then they stay unlinked, never guessed).
        keys = [current] if current in stats else []
        keys.extend(k for k in dict.fromkeys(aliases) if owners[k] == 1 and k in stats)
        slug = keys[0] if keys else (_slugify(t.name) if owners[aliases[1]] == 1 else current)
        totals = [stats.pop(k) for k in keys]
        count = sum(int(v[0]) for v in totals)
        latest = max((v[1] for v in totals), default=0.0)
        size = sum(int(v[2]) for v in totals)
        hint = max(keys, key=lambda k: latest_snap_name.get(k, (0.0, ""))[0], default=slug)
        rows.append(SaveRow(
            slug, t.name, t, count, latest, size, _hint(hint, orphan=False), tuple(keys[1:]), owners[aliases[1]] > 1,
        ))
    for slug, (c, m, z) in sorted(stats.items()):
        rows.append(SaveRow(slug, snapshot_display_name(slug), None, int(c), m, int(z), _hint(slug, orphan=True)))
    return rows


def _scan_sync_origins(sync_roots: list[Path], local_device: str) -> dict[str, str]:
    """Read the latest synced device_label per game slug from LAN replica / sync folders."""
    from .. import save_sync_repo as repo

    origins: dict[str, tuple[bool, float, str]] = {}  # slug -> (is_remote, created_at, device_label)
    for root in sync_roots:
        if root.is_symlink() or not root.is_dir():
            continue
        try:
            entries = sorted(root.iterdir())
        except OSError:
            continue
        for game_dir in entries:
            if game_dir.is_symlink() or not game_dir.is_dir() or game_dir.name.startswith("."):
                continue
            revs_dir = game_dir / repo.REVS_DIR
            if revs_dir.is_symlink() or not revs_dir.is_dir():
                continue
            try:
                state = repo.scan_game_folder(game_dir)
            except Exception:
                continue
            heads = state.distinct_heads() or state.heads()
            for head in heads:
                label = (head.device_label or "").strip()
                if not label:
                    continue
                is_remote = bool(local_device and label != local_device)
                cand = (is_remote, head.created_at, label)
                for key in {game_dir.name, _slugify(head.game_name) if head.game_name else game_dir.name}:
                    prev = origins.get(key)
                    if prev is None or cand[:2] > prev[:2]:
                        origins[key] = cand
    return {slug: label for slug, (_, _, label) in origins.items()}


def _format_save_origin(row: SaveRow, sync_origins: dict[str, str], local_device: str) -> tuple[str, str]:
    """Return (display_label, tooltip) for the Saves table Origin column."""
    sync_dev = "" if row.ambiguous else sync_origins.get(row.slug, sync_origins.get(_slugify(row.name), ""))
    launcher = source_label(row.target.source) if row.target is not None else ""
    parts: list[str] = []
    if launcher:
        parts.append(launcher)
    if sync_dev:
        parts.append(f"Sync: {sync_dev}")
    if row.origin_hint == "ludusavi":
        parts.append(tr("saves.origin_ludusavi"))
    tip = " · ".join(parts)

    if sync_dev and (not local_device or sync_dev != local_device):
        return sync_dev, tip
    if row.origin_hint == "ludusavi":
        return tr("saves.origin_ludusavi"), tip
    if row.target is not None:
        if row.target.source != "deckinstall":
            return launcher, tip
        if sync_dev:
            return sync_dev, tip
        return local_device or launcher, tip
    if row.snapshots > 0:
        return tr("saves.origin_local_backup"), tip
    return "-", tip


def _snapshots_of(slug: str, legacy: tuple[str, ...] = ()) -> list[SaveArchiveEntry]:
    return [
        a for a in list_save_archives()
        if a.game_slug in (slug, *legacy) and a.kind in ("save_snapshot", "state_snapshot")
    ]


def compute_saves_banner_state(
    rows: list[SaveRow],
    sizes: Mapping[str, int],
) -> tuple[str, str, str]:
    """Return (kind, title, text) for the Saves page state banner.

    kind is "ok", "warn", or "empty" when there are no saves or copies at all.
    """
    protected = sum(1 for r in rows if r.snapshots > 0)
    needs_copy = sum(
        1
        for r in rows
        if r.target is not None
        and r.snapshots == 0
        and (sizes.get(_target_size_key(r.target), sizes.get(r.slug)) or 0) > 0
    )
    total_with_saves = protected + needs_copy
    if total_with_saves == 0:
        return ("empty", "", tr("saves.banner_empty"))
    if needs_copy > 0:
        text = (
            tr("saves.banner_warn_one")
            if needs_copy == 1
            else tr("saves.banner_warn_many", count=needs_copy)
        )
        return ("warn", tr("saves.banner_warn_title"), text)
    no_saves = len(rows) - total_with_saves
    if no_saves > 0:
        text = tr("saves.banner_ok_text_partial", protected=protected, total=len(rows), rest=no_saves)
    else:
        text = tr("saves.banner_ok_text_all", protected=protected)
    return ("ok", tr("saves.banner_ok_title"), text)


def _row_state_text(row: SaveRow, now: int | None) -> str:
    if row.snapshots > 0:
        return tr("saves.state_protected")
    if now is not None and now > 0:
        return tr("saves.state_needs_copy")
    return tr("saves.state_no_saves")


class _SavesResponsiveFilter(QObject):
    """Stack the Saves cards vertically on narrow windows and side-by-side when wide."""

    def __init__(self, page: QWidget, splitter: SideSplitter) -> None:
        super().__init__(page)
        self._splitter = splitter

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Resize and isinstance(watched, QWidget):
            self._splitter.set_stacked(watched.width() < 860)
        return super().eventFilter(watched, event)


_PREVIEW_FILES_SHOWN = 8


def show_sync_preview(
    parent: QWidget, rows: list[tuple[SyncPlanItem, SyncDryRunPreview]], action_labels: dict[str, str]
) -> None:
    """The dry-run of Sync Now as a tree: one line per game (what happens, files, size), its reason in
    grey underneath and the first files below. Nothing here changes any save."""
    dlg = QDialog(parent)
    dlg.setWindowTitle(tr("save_sync.preview_title"))
    from ..ui_cards import clamp_dialog_size

    clamp_dialog_size(dlg, 760, 520, parent)
    lay = QVBoxLayout(dlg)
    lay.setSpacing(10)
    lay.addWidget(kit_label(tr("save_sync.preview_intro"), "H2", wrap=True))
    counts: dict[str, int] = {}
    for _item, pv in rows:
        label = action_labels.get(pv.action, "")
        counts[label] = counts.get(label, 0) + 1
    if counts:
        lay.addWidget(kit_label("   ·   ".join(f"{k}: {v}" for k, v in counts.items()), "MutedText", wrap=True))
    else:
        lay.addWidget(kit_label(tr("save_sync.preview_nothing"), "MutedText", wrap=True))

    tree = QTreeWidget()
    tree.setColumnCount(4)
    tree.setHeaderLabels([
        tr("add.detected_name_column"), tr("save_sync.preview_col_what"),
        tr("save_sync.preview_col_files"), tr("maint.column_size"),
    ])
    tree.setRootIsDecorated(True)
    tree.setUniformRowHeights(False)
    tree.setSelectionMode(QTreeWidget.SelectionMode.NoSelection)
    tree.setEditTriggers(QTreeWidget.EditTrigger.NoEditTriggers)
    head = tree.header()
    head.setStretchLastSection(False)
    head.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    head.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
    for col in (2, 3):
        head.setSectionResizeMode(col, QHeaderView.ResizeMode.ResizeToContents)
    tree.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    muted = tree.palette().color(QPalette.ColorRole.PlaceholderText)
    right = Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
    bold = QFont(tree.font())
    bold.setBold(True)
    for item, pv in rows:
        top = QTreeWidgetItem([
            pv.game_name, action_labels.get(pv.action, ""), str(len(pv.files)), format_size_bytes(pv.total_bytes),
        ])
        top.setFont(0, bold)
        top.setTextAlignment(2, right)
        top.setTextAlignment(3, right)
        tree.addTopLevelItem(top)
        reason = item.reason if item.action == pv.action else pv.reason
        extra = tr("save_sync.preview_registry", count=pv.registry_entries) if pv.registry_entries else ""
        note = "  ·  ".join(t for t in (reason, extra) if t)
        if note:
            line = QTreeWidgetItem([note])
            line.setForeground(0, muted)
            top.addChild(line)
            line.setFirstColumnSpanned(True)
        for f in pv.files[:_PREVIEW_FILES_SHOWN]:
            tail = "/".join(f.rel_path.replace("\\", "/").split("/")[-3:])  # the game folder and the file
            child = QTreeWidgetItem([tail, "", "", format_size_bytes(f.size_bytes)])
            child.setToolTip(0, f.rel_path)
            child.setTextAlignment(3, right)
            top.addChild(child)
        if len(pv.files) > _PREVIEW_FILES_SHOWN:
            more = QTreeWidgetItem([tr("save_sync.preview_more_files", extra=len(pv.files) - _PREVIEW_FILES_SHOWN)])
            more.setForeground(0, muted)
            top.addChild(more)
            more.setFirstColumnSpanned(True)
        top.setExpanded(True)
    lay.addWidget(tree, 1)
    btn_ok = QPushButton(tr("proton_mgr.btn_close"))
    btn_ok.clicked.connect(dlg.accept)
    lay.addLayout(dialog_footer(btn_ok))
    dlg.exec()
    dlg.deleteLater()


def build_saves_page(win: MainWindow) -> QWidget:
    """The Saves page: protection banner, per-game table, other-devices sync, and collapsible settings."""
    page, layout = page_layout(tr("saves.page_title"), tr("saves.page_subtitle"))

    win.saves_banner = Banner("", "", "ok")
    win.btn_saves_backup_missing = QPushButton(tr("saves.btn_backup_missing"))
    win.btn_saves_backup_missing.setObjectName("primaryBtn")
    win.btn_saves_backup_missing.clicked.connect(lambda: _snapshot_missing(win))
    win.btn_saves_backup_missing.setVisible(False)
    win.saves_banner.action_row.addWidget(win.btn_saves_backup_missing)
    win.saves_banner.setVisible(False)
    layout.addWidget(win.saves_banner)
    win.lbl_saves_banner_empty = kit_label(tr("saves.banner_empty"), "Sub", wrap=True)
    layout.addWidget(win.lbl_saves_banner_empty)

    # 1. Copies of each game: local backup & restore only (sync with other devices lives in Sync).
    card, card_layout, top = section_card(tr("saves.card_games"))
    win.btn_saves_details = link_button(tr("saves.show_details"))
    win.btn_saves_details.setCheckable(True)
    win.btn_saves_details.setChecked(False)
    top.addWidget(win.btn_saves_details)

    win.chk_saves_orphans = WrapCheckBox(tr("saves.show_orphans", count=0))
    win.chk_saves_orphans.setChecked(_setting_bool(win.settings, SHOW_ORPHANS_KEY, False))

    def _toggle_orphans(on: bool) -> None:
        win.settings.setValue(SHOW_ORPHANS_KEY, bool(on))
        _apply_orphan_filter(win)

    win.chk_saves_orphans.toggled.connect(_toggle_orphans)
    top.addWidget(win.chk_saves_orphans)
    win.btn_save_refresh = QPushButton(tr("save_sync.btn_refresh"))
    win.btn_save_refresh.clicked.connect(lambda: refresh_saves_page(win))
    top.addWidget(win.btn_save_refresh)

    table = QTableWidget(0, 7)
    table.setHorizontalHeaderLabels(
        [
            tr("add.detected_name_column"),
            tr("saves.column_source"),
            tr("saves.column_now"),
            tr("saves.column_last_copy"),
            tr("saves.column_count"),
            tr("maint.column_size"),
            tr("saves.column_state"),
        ]
    )
    table.verticalHeader().setVisible(False)
    table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    for col in (1, 2, 4, 5):
        table.setColumnHidden(col, True)
    from ..ui_kit import install_dynamic_columns

    saves_cols = install_dynamic_columns(
        table,
        (0.38, 0.14, 0.10, 0.18, 0.07, 0.09, 0.14),
        min_widths=(130, 80, 64, 110, 56, 68, 86),
    )
    now_header = table.horizontalHeaderItem(2)
    if now_header is not None:
        now_header.setToolTip(tr("saves.column_now_tip"))
    table.setSortingEnabled(True)
    table.setMinimumHeight(330)
    header_h = max(32, table.horizontalHeader().sizeHint().height())
    row_h = max(30, table.verticalHeader().defaultSectionSize())
    table.setMaximumHeight(header_h + 12 * row_h + 2 * table.frameWidth() + 4)
    table.currentCellChanged.connect(lambda *_a: update_saves_action_states(win))
    win.saves_list = table
    card_layout.addWidget(table, 1)

    def _toggle_details(on: bool) -> None:
        for col in (1, 2, 4, 5):
            table.setColumnHidden(col, not on)
        saves_cols.refit()
        win.btn_saves_details.setText(tr("saves.hide_details") if on else tr("saves.show_details"))

    win.btn_saves_details.toggled.connect(_toggle_details)

    win.lbl_saves_empty = QLabel(tr("saves.empty_list"))
    win.lbl_saves_empty.setObjectName("MutedText")
    win.lbl_saves_empty.setWordWrap(True)
    card_layout.addWidget(win.lbl_saves_empty)

    row_actions = UniformRowLayout(spacing=8)  # equal sizes; wraps on a narrow window instead of widening the page
    win.btn_save_snapshot_now = QPushButton(tr("saves.btn_snapshot_now"))
    win.btn_save_snapshot_now.setObjectName("primaryBtn")
    win.btn_save_snapshot_now.clicked.connect(lambda: _snapshot_now(win))
    win.btn_save_restore_selected = QPushButton(tr("saves.btn_restore_selected"))
    win.btn_save_restore_selected.clicked.connect(lambda: _restore_selected(win))
    win.btn_save_open_folder = QPushButton(tr("saves.btn_open_folder"))
    win.btn_save_open_folder.clicked.connect(lambda: _open_folder(win))

    win.btn_save_export = QPushButton(tr("saves.btn_export"), page)
    win.btn_save_export.setToolTip(tr("saves.export_hint"))
    win.btn_save_export.clicked.connect(lambda: _ludusavi_pick(win, export=True))
    win.btn_save_export.hide()

    win.btn_save_import = QPushButton(tr("saves.btn_import"), page)
    win.btn_save_import.setToolTip(tr("saves.import_hint"))
    win.btn_save_import.clicked.connect(lambda: _ludusavi_pick(win, export=False))
    win.btn_save_import.hide()

    win.btn_games_more = QToolButton()
    win.btn_games_more.setObjectName("More")
    win.btn_games_more.setText(tr("saves.btn_ludusavi"))
    win.btn_games_more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    games_menu = QMenu(win.btn_games_more)
    win.act_save_import = games_menu.addAction(tr("saves.btn_import"))
    win.act_save_import.setToolTip(tr("saves.import_hint"))
    win.act_save_import.triggered.connect(lambda: _ludusavi_pick(win, export=False))
    win.act_save_export = games_menu.addAction(tr("saves.btn_export"))
    win.act_save_export.setToolTip(tr("saves.export_hint"))
    win.act_save_export.triggered.connect(lambda: _ludusavi_pick(win, export=True))
    win.btn_games_more.setMenu(games_menu)

    for b in (
        win.btn_save_snapshot_now,
        win.btn_save_restore_selected,
        win.btn_save_open_folder,
        win.btn_games_more,
    ):
        b.setStyleSheet("padding: 8px 10px;")
        row_actions.addWidget(b)
    card_layout.addLayout(row_actions)
    layout.addWidget(card, 1)

    # 3. Automatic copies (collapsed by default below the table).
    auto_collapsible = Collapsible(tr("saves.section_auto"))
    auto_card = QFrame()
    auto_card.setObjectName("Card")
    auto_layout = QVBoxLayout(auto_card)
    auto_layout.setContentsMargins(16, 14, 16, 14)
    auto_layout.setSpacing(8)
    chk_auto = WrapCheckBox(tr("save_sync.auto_snapshot"))
    chk_auto.setChecked(_setting_bool(win.settings, AUTO_SNAPSHOT_KEY, True))
    chk_auto.toggled.connect(lambda on: win.settings.setValue(AUTO_SNAPSHOT_KEY, bool(on)))
    chk_play = WrapCheckBox(tr("saves.after_play"))
    chk_play.setChecked(_setting_bool(win.settings, AFTER_PLAY_KEY, True))
    chk_play.toggled.connect(lambda on: win.settings.setValue(AFTER_PLAY_KEY, bool(on)))
    auto_layout.addWidget(chk_auto)
    auto_layout.addWidget(chk_play)
    keep_row = QHBoxLayout()
    keep_row.addWidget(QLabel(tr("saves.keep_label")))
    spin_keep = QSpinBox()
    spin_keep.setRange(1, 50)
    spin_keep.setValue(snapshot_keep(win.settings))

    def _on_keep_changed(value: int) -> None:
        prev = snapshot_keep(win.settings)
        new_val = int(value)
        win.settings.setValue(KEEP_KEY, new_val)
        if new_val < prev and prune_all_snapshots(new_val) > 0:
            refresh_saves_page(win, after_play=False, scan_sources=False)

    spin_keep.valueChanged.connect(_on_keep_changed)
    keep_row.addWidget(spin_keep)
    keep_row.addStretch()
    auto_layout.addLayout(keep_row)
    win.spin_save_keep = spin_keep
    folder_label = QLabel(tr("saves.default_folder", path=saves_dir()))
    folder_label.setObjectName("MutedText")
    folder_label.setWordWrap(True)
    auto_layout.addWidget(folder_label)
    auto_collapsible.body_layout.addWidget(auto_card)
    layout.addWidget(auto_collapsible)

    # Steam/Nexus sources and save sizes are looked up when the tab is opened, not at startup.
    refresh_saves_page(win, scan_sources=False)
    return page


SHOW_ORPHANS_KEY = "saves/show_orphans"


def _apply_orphan_filter(win: MainWindow) -> None:
    """Copies of games that are not installed (old installs, Ludusavi imports) stay out of the
    way unless asked for; the check box says how many there are."""
    table = win.saves_list
    show = win.chk_saves_orphans.isChecked()
    orphans = 0
    for r in range(table.rowCount()):
        item = table.item(r, 0)
        data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        orphan = isinstance(data, SaveRow) and data.target is None
        orphans += orphan
        table.setRowHidden(r, orphan and not show)
    win.chk_saves_orphans.setText(tr("saves.show_orphans", count=orphans))
    win.chk_saves_orphans.setVisible(orphans > 0)
    current = table.currentRow()
    if current >= 0 and table.isRowHidden(current):
        table.setCurrentCell(-1, -1)


def save_row_buttons(win: MainWindow) -> tuple[QPushButton, ...]:
    return (
        win.btn_save_snapshot_now,
        win.btn_save_restore_selected,
        win.btn_save_open_folder,
        win.btn_save_export,
        win.btn_save_import,
    )


def _selected_row(win: MainWindow) -> SaveRow | None:
    item = win.saves_list.item(win.saves_list.currentRow(), 0)
    data = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
    return data if isinstance(data, SaveRow) else None


def update_saves_action_states(win: MainWindow) -> None:
    row = _selected_row(win)
    idle = not win._steam_busy
    has_target = row is not None and row.target is not None
    win.btn_save_snapshot_now.setEnabled(idle and has_target)
    win.btn_save_restore_selected.setEnabled(idle and has_target and row is not None and row.snapshots > 0)
    win.btn_save_open_folder.setEnabled(row is not None)
    win.btn_save_export.setEnabled(idle and has_target)
    if hasattr(win, "act_save_export"):
        win.act_save_export.setEnabled(idle and has_target)
    if hasattr(win, "btn_games_more"):
        win.btn_games_more.setEnabled(idle)
    win.btn_save_import.setEnabled(idle)  # every game of a backup folder, installed or not
    if hasattr(win, "act_save_import"):
        win.act_save_import.setEnabled(idle)
    if hasattr(win, "btn_saves_backup_missing"):
        win.btn_saves_backup_missing.setEnabled(idle)


def refresh_saves_page(win: MainWindow, after_play: bool = True, scan_sources: bool = True) -> None:
    """Reload the per-game table; with after_play, snapshot games played since the last look.

    With scan_sources, Steam/Hydra/UMU/Nexus games and the current save sizes are looked up in a
    worker, and the table is filled again when they arrive.
    """
    if not hasattr(win, "saves_list"):
        return  # the page is not built yet
    targets = collect_save_targets(win)
    if scan_sources:
        _start_sources_scan(win)
    selected = _selected_row(win)
    rows = build_save_rows(targets, list_save_archives())
    from .. import save_sync_repo as repo

    table = win.saves_list
    sizes: dict[str, int] = win._save_sizes
    sync_origins: dict[str, str] = getattr(win, "_save_sync_origins", {})
    local_device = repo.device_label()
    table.setSortingEnabled(False)
    table.setRowCount(0)
    for r, row in enumerate(rows):
        table.insertRow(r)
        name_item = QTableWidgetItem(row.name if row.target is not None else tr("saves.orphan", name=row.name))
        name_item.setData(Qt.ItemDataRole.UserRole, row)
        last = time.strftime("%Y-%m-%d %H:%M", time.localtime(row.last_mtime)) if row.snapshots else "-"
        table.setItem(r, 0, name_item)
        source_text, source_tip = _format_save_origin(row, sync_origins, local_device)
        source_item = QTableWidgetItem(source_text)
        if source_tip:
            source_item.setToolTip(source_tip)
        table.setItem(r, 1, source_item)
        now = (
            sizes.get(_target_size_key(row.target), sizes.get(row.slug))
            if row.target is not None
            else None
        )
        now_text = format_size_bytes(now) if now is not None else ("…" if row.target is not None else "-")
        table.setItem(r, 2, _SortableTableItem(now_text, sort_key=now or 0))
        table.setItem(r, 3, _SortableTableItem(last, sort_key=row.last_mtime))
        table.setItem(r, 4, _SortableTableItem(str(row.snapshots), sort_key=row.snapshots))
        table.setItem(r, 5, _SortableTableItem(format_size_bytes(row.size_bytes), sort_key=row.size_bytes))
        table.setItem(r, 6, QTableWidgetItem(_row_state_text(row, now)))
        if selected is not None:
            same_row = (
                row.target is not None
                and selected.target is not None
                and row.target.prefix_dir == selected.target.prefix_dir
                and row.slug == selected.slug
            ) or (row.target is None and selected.target is None and row.slug == selected.slug)
            if same_row:
                table.setCurrentCell(r, 0)
    table.setSortingEnabled(True)
    _apply_orphan_filter(win)
    if (cols := getattr(table, "_dynamic_columns", None)) is not None:
        cols.refit()
    win.lbl_saves_empty.setVisible(not rows)
    if hasattr(win, "saves_banner") and hasattr(win, "lbl_saves_banner_empty"):
        kind, title, text = compute_saves_banner_state(rows, sizes)
        if kind == "empty":
            win.saves_banner.setVisible(False)
            win.lbl_saves_banner_empty.setText(text)
            win.lbl_saves_banner_empty.setVisible(True)
        else:
            win.lbl_saves_banner_empty.setVisible(False)
            win.saves_banner.set_state(title, text, kind)
            if hasattr(win, "btn_saves_backup_missing"):
                win.btn_saves_backup_missing.setVisible(kind == "warn")
            win.saves_banner.setVisible(True)
    update_saves_action_states(win)
    if after_play and _setting_bool(win.settings, AFTER_PLAY_KEY, True):
        pending = [t for t in targets if t.run_log is not None]
        if not win._steam_catchup_done:
            # Once per start: pick up Steam-mode sessions played while this app was closed.
            # Games are detected after startup, so an empty list does not use up the pass.
            steam_targets = _steam_mode_targets(win)
            win._steam_catchup_done = bool(steam_targets)
            pending.extend(steam_targets)
        _start_after_play(win, pending)


def _start_sources_scan(win: MainWindow) -> None:
    """Find Steam/Hydra/UMU/Nexus games and measure every game's saves, off the UI thread."""
    if win._closing_pending:
        return
    if win._save_sources_running:
        win._save_sources_pending = True
        return
    paths = win.paths
    base = collect_save_targets(win)
    default_sync = str(sync_dir())
    configured_sync = str(win.settings.value("save_sync/folder", default_sync) or default_sync)
    sync_roots = [saves_dir() / "lan_sync_replica", Path(configured_sync).expanduser()]

    def _job() -> object:
        from .. import save_sync_repo as repo

        extra = scan_external_save_targets(paths)
        sizes: dict[str, int] = {}
        for t in [*base, *extra]:
            skey = _target_size_key(t)
            if skey not in sizes:
                sz = saves_size(
                    t.prefix_dir,
                    t.extra_dirs,
                    game_name=t.name,
                    game_dir=t.game_dir,
                    steam_appid=t.steam_appid,
                )[0]
                sizes[skey] = sz
                sizes.setdefault(_slugify(t.name), sz)
        origins = _scan_sync_origins(sync_roots, repo.device_label())
        return extra, sizes, origins

    worker = SteamOpWorker(_job)
    win._track_worker(worker)
    win._save_sources_running = True

    def _maybe_rerun_pending() -> None:
        if getattr(win, "_save_sources_pending", False) and not win._closing_pending:
            win._save_sources_pending = False
            _start_sources_scan(win)

    def _done(res: object) -> None:
        win._save_sources_running = False
        if isinstance(res, tuple) and not win._closing_pending:
            win._external_save_targets, win._save_sizes, win._save_sync_origins = res  # type: ignore[attr-defined]
            refresh_saves_page(win, after_play=False, scan_sources=False)
        _maybe_rerun_pending()

    def _err(_e: str) -> None:
        win._save_sources_running = False
        _maybe_rerun_pending()

    worker.finished_ok.connect(_done)
    worker.failed.connect(_err)
    worker.start()


def snapshot_finished_game(win: MainWindow, game: StandaloneGame) -> None:
    if not win._closing_pending and _setting_bool(win.settings, AFTER_PLAY_KEY, True):
        target = SaveTarget(game.name, game.prefix_dir, game.game_dir, game.steam_appid, game_log_dir(game) / "run.log")
        _start_after_play(win, [target])


def _steam_mode_targets(win: MainWindow) -> list[SaveTarget]:
    """Steam-mode games as content-based targets: Steam runs them, so no run.log tells when they ended."""
    targets: list[SaveTarget] = [
        SaveTarget(sg.name, sg.prefix_dir, sg.game_dir, sg.steam_appid, None)
        for sg in getattr(win, "_library_steam_games", {}).values()
    ]
    targets.extend(t for t in collect_save_targets(win) if t.source == "shortcut")
    return targets


def snapshot_steam_session(win: MainWindow, key: str) -> None:
    """A game started through Steam is gone: snapshot its saves (content dedup skips unchanged ones)."""
    try:
        appid = int(key.split(":", 1)[1])
    except (IndexError, ValueError):
        return
    managed = getattr(win, "_library_steam_games", {}).get(appid)
    if managed is not None:
        target = SaveTarget(managed.name, managed.prefix_dir, managed.game_dir, managed.steam_appid, None)
        _start_after_play(win, [target])
        return
    if win.paths is None:
        return
    compat = win.paths.compatdata_dir / str(appid)
    pfx = compat / "pfx" if (compat / "pfx").is_dir() else compat
    _start_after_play(win, [t for t in _steam_mode_targets(win) if t.prefix_dir in (pfx, compat)])


def _start_after_play(win: MainWindow, targets: list[SaveTarget]) -> None:
    if win._closing_pending:
        return
    for target in targets:
        win._pending_after_play[target.prefix_dir] = target
    drain_after_play(win)


def _send_desktop_notification(title: str, body: str, *, urgency: str = "normal") -> None:
    """Fire-and-forget desktop notification via notify-send; silently skipped headless or when absent."""
    if os.environ.get("QT_QPA_PLATFORM") == "offscreen":
        return
    notify_bin = shutil.which("notify-send")
    if not notify_bin:
        return
    try:
        from ..fsutil import clean_child_env

        subprocess.Popen(
            [notify_bin, "-a", __app_name__, "-u", urgency, "--", title, body],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=clean_child_env(),
        )
    except OSError:
        pass


def drain_after_play(win: MainWindow) -> None:
    if not win._pending_after_play or win._after_play_running or win._steam_busy or win._closing_pending:
        return
    targets = list(win._pending_after_play.values())
    win._pending_after_play.clear()
    if not _setting_bool(win.settings, AFTER_PLAY_KEY, True):
        return
    keep = snapshot_keep(win.settings)

    def _job() -> object:
        made = 0
        saved_names: list[str] = []
        failures: list[str] = []
        for t in targets:
            if running_game_prefixes([t.prefix_dir]):  # per game: a long batch can outlive a game launch
                continue
            try:
                if t.run_log is None:
                    snap = auto_snapshot(
                        t.prefix_dir, t.name, "after-play", keep=keep, game_dir=t.game_dir, steam_appid=t.steam_appid
                    )
                else:
                    snap = snapshot_after_play(
                        t.prefix_dir, t.name, t.run_log, keep=keep, game_dir=t.game_dir, steam_appid=t.steam_appid
                    )
                if snap is not None:
                    made += 1
                    saved_names.append(t.name)
            except Exception as exc:  # one bad prefix must not stop the others
                failures.append(t.name)
                logging.getLogger(__name__).warning("After-play snapshot of %s failed: %s", t.name, exc)
        return made, saved_names, failures

    worker = SteamOpWorker(_job)
    win._track_worker(worker)
    win._after_play_running = True

    def _done(result: object) -> None:
        win._after_play_running = False
        if win._closing_pending:
            return
        if isinstance(result, tuple) and len(result) == 3:
            made, saved_names, failures = result
        else:
            made, saved_names, failures = 0, [], [t.name for t in targets]
        if made and hasattr(win, "saves_list") and win.saves_list.isVisible():
            refresh_saves_page(win, after_play=False, scan_sources=False)
        if failures:
            msg = tr("saves.after_play_failed", games=", ".join(failures))
            win.status_label.setText(msg)
            win.notify(msg, "warning")
            _send_desktop_notification(__app_name__, msg, urgency="critical")
        elif made:
            msg = (
                tr("saves.after_play_done_one", game=saved_names[0])
                if len(saved_names) == 1
                else tr("saves.after_play_done_many", count=made)
            )
            win.status_label.setText(msg)
            win.notify(msg, "success")
            _send_desktop_notification(__app_name__, msg)
        drain_after_play(win)

    worker.finished_ok.connect(_done)
    worker.failed.connect(lambda _err: _done(None))
    worker.start()


def _run(
    win: MainWindow, status: str, job: Callable[[], object], on_ok: Callable[[object], None],
    *, need_steam_closed: bool = False,
) -> None:
    """Run job() in a worker with the window busy; on_ok(result) on the UI thread."""
    win._begin_busy()
    win.status_label.setText(status)
    worker = SteamOpWorker(job, need_steam_closed=need_steam_closed, restart_if_was_running=False)
    win._track_worker(worker)

    def _done(res: object) -> None:
        win._end_busy()
        win.status_label.setText(tr("status.ready"))
        refresh_saves_page(win, after_play=False)
        if not win._closing_pending:
            on_ok(res)

    def _err(err: str) -> None:
        win._end_busy()
        win.status_label.setText(tr("status.ready"))
        refresh_saves_page(win, after_play=False)
        if not win._closing_pending:
            PlainMessageBox.critical(_dialog_parent(win), __app_name__, tr("saves.error", err=err))

    worker.finished_ok.connect(_done)
    worker.failed.connect(_err)
    worker.status.connect(win.status_label.setText)
    worker.start()
def _info(win: MainWindow, msg: str) -> None:
    win.status_label.setText(msg.splitlines()[0])
    PlainMessageBox.information(_dialog_parent(win), __app_name__, msg)


def _snapshot_missing(win: MainWindow) -> None:
    """Create a local copy for every installed game that currently has saves without a backup."""
    if win._steam_busy or not hasattr(win, "saves_list"):
        return
    sizes: dict[str, int] = getattr(win, "_save_sizes", {})
    missing: list[SaveTarget] = []
    table = win.saves_list
    for r in range(table.rowCount()):
        item = table.item(r, 0)
        row = item.data(Qt.ItemDataRole.UserRole) if item is not None else None
        if not isinstance(row, SaveRow) or row.target is None or row.snapshots > 0:
            continue
        now = sizes.get(_target_size_key(row.target), sizes.get(row.slug))
        if now is not None and now > 0:
            missing.append(row.target)
    if not missing:
        return
    keep = snapshot_keep(win.settings)

    def _job() -> object:
        created = 0
        for t in missing:
            res = auto_snapshot(
                t.prefix_dir, t.name, "manual", keep=keep, game_dir=t.game_dir,
                steam_appid=t.steam_appid, extra_dirs=t.extra_dirs, manual=True,
            )
            if isinstance(res, Path):
                created += 1
        return created

    def _ok(res: object) -> None:
        count = int(res) if isinstance(res, int) else 0
        if count > 0:
            win.notify(tr("saves.backup_missing_done", count=count), "success")
        else:
            _info(win, tr("saves.no_saves", name=missing[0].name))

    _run(win, tr("saves.backup_missing_running", count=len(missing)), _job, _ok)


def _snapshot_now(win: MainWindow) -> None:
    row = _selected_row(win)
    if row is None or row.target is None or win._steam_busy:
        return
    t, keep = row.target, snapshot_keep(win.settings)
    before = {a.path for a in _snapshots_of(row.slug, row.legacy)}

    def _ok(res: object) -> None:
        if not isinstance(res, Path):
            _info(win, tr("saves.no_saves", name=t.name))
        elif res in before:
            _info(win, tr("saves.snapshot_unchanged", name=t.name))
        else:
            _info(win, tr("saves.snapshot_done", name=t.name, path=res))

    _run(
        win,
        tr("saves.snapshot_running", name=t.name),
        lambda: auto_snapshot(
            t.prefix_dir, t.name, "manual", keep=keep, game_dir=t.game_dir, steam_appid=t.steam_appid,
            extra_dirs=t.extra_dirs, manual=True,
        ),
        _ok,
    )


def _restore_selected(win: MainWindow) -> None:
    row = _selected_row(win)
    if row is None or row.target is None or win._steam_busy:
        return
    t = row.target
    snaps = _snapshots_of(row.slug, row.legacy)
    if not snaps:
        return
    kinds = {"save_snapshot": tr("saves.type_save_snapshot"), "state_snapshot": tr("saves.type_state_snapshot")}
    labels = [
        f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(a.mtime))}  {a.path.stem}  "
        f"({kinds.get(a.kind, a.kind)}, {format_size_bytes(a.size_bytes)})"
        for a in snaps
    ]
    picked, ok = QInputDialog.getItem(
        _dialog_parent(win), __app_name__, tr("saves.pick_snapshot", name=t.name), labels, 0, False
    )
    if not ok or picked not in labels:
        return
    entry = snaps[labels.index(picked)]
    question = tr("saves.confirm_restore", name=t.name, snap=entry.path.name)
    if entry.kind == "save_snapshot":
        try:
            current = newest_save_mtime(
                t.prefix_dir, t.name, t.game_dir, steam_appid=t.steam_appid, extra_dirs=t.extra_dirs
            )
        except OSError:
            current = 0.0
        if current > entry.mtime + 60:  # the saves on disk are newer than the snapshot
            fmt = "%Y-%m-%d %H:%M"
            question += "\n\n" + tr(
                "saves.restore_older_warning",
                current=time.strftime(fmt, time.localtime(current)),
                snap=time.strftime(fmt, time.localtime(entry.mtime)),
            )
    if t.source == "nexus":
        if is_nexus_running():
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("saves.nexus_running"))
            return
        question += "\n\n" + tr("saves.nexus_cloud_warning")
    if not ask_yes_no(_dialog_parent(win), question):
        return

    def _ok(res: object) -> None:
        data = res if isinstance(res, tuple) else ()
        count, safety, _ = data[:3] if len(data) >= 3 else (0, None, 0)
        msg = tr("saves.snapshot_restored", name=t.name, count=count, safety=safety or "-")
        _info(win, msg)
        _offer_snapshot_cleanup(win, t, entry, data)

    _run_snapshot_restore(win, t, entry, _ok)


def _confirm_steam_restore(parent: QWidget | None) -> bool:
    box = QMessageBox(QMessageBox.Icon.Warning, __app_name__, tr("saves.steam_running"), parent=parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    close = box.addButton(tr("saves.close_steam_and_continue"), QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    box.exec()
    return box.clickedButton() == close


def _pull_targets_cloud(item: SyncPlanItem, rev_id: str) -> bool:
    if not any(name == "steamcloud" for name, _ in item.extra_dirs):
        return False
    candidates = [head for head in item.heads if not rev_id or head.rev_id == rev_id]
    try:
        return not candidates or any(archive_has_steamcloud(head.path) for head in candidates)
    except zipfile.BadZipFile as exc:
        raise RuntimeError(tr("lan_sync.failure_invalid_zip")) from exc
    except (OSError, ValueError, RuntimeError) as exc:
        raise SyncRemoteChangedError("Cannot inspect the reviewed copy") from exc


def _steam_running_for_restore() -> bool:
    invalidate_process_cache()
    return is_steam_running()


def _run_snapshot_restore(
    win: MainWindow, t: SaveTarget, entry: SaveArchiveEntry, on_ok: Callable[[object], None],
) -> None:
    need_steam_closed = _restores_steam_cloud(t, entry) and _steam_running_for_restore()
    if need_steam_closed and not _confirm_steam_restore(_dialog_parent(win)):
        return
    if not need_steam_closed and _is_wine_game_running():
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("saves.game_running"))
        return
    _run(
        win, tr("saves.restore_running", name=t.name), lambda: _restore_and_verify_job(t, entry), on_ok,
        need_steam_closed=need_steam_closed,
    )


def _restores_steam_cloud(t: SaveTarget, entry: SaveArchiveEntry) -> bool:
    """True when restoring entry would write into the game's Steam cloud folder."""
    if entry.kind == "state_snapshot" or not any(name == "steamcloud" for name, _ in t.extra_dirs):
        return False
    try:
        return archive_has_steamcloud(entry.path)
    except (OSError, zipfile.BadZipFile):
        return False


def _restore_job(t: SaveTarget, entry: SaveArchiveEntry) -> object:
    if t.source == "nexus" and is_nexus_running():  # checked again right before writing
        raise RuntimeError(tr("saves.nexus_running"))
    if _restores_steam_cloud(t, entry) and _steam_running_for_restore():
        raise RuntimeError(tr("saves.steam_running"))
    if _is_wine_game_running():
        raise RuntimeError(tr("saves.game_running"))
    try:
        count, safety = restore_snapshot_safely(
            entry.path, t.prefix_dir, t.name, state=entry.kind == "state_snapshot",
            game_dir=t.game_dir, steam_appid=t.steam_appid, extra_dirs=t.extra_dirs,
        )
    except SteamCloudAppMismatch as exc:
        raise RuntimeError(
            tr("saves.steamcloud_appid_mismatch", snap=exc.snap_appid or "?", target=exc.target_appid or "?")
        ) from exc
    return count, safety, 0


def _restore_and_verify_job(t: SaveTarget, entry: SaveArchiveEntry) -> object:
    result = _restore_job(t, entry)
    if not isinstance(result, tuple):
        return result
    restored, _, skipped = result
    verified = entry.kind == "save_snapshot" and restored > 0 and not skipped and restored_snapshot_matches(
        entry.path, t.prefix_dir, t.game_dir, steam_appid=t.steam_appid, extra_dirs=t.extra_dirs,
        game_name=t.name,
    )
    return (*result, verified)


def _offer_snapshot_cleanup(win: MainWindow, t: SaveTarget, entry: SaveArchiveEntry, result: tuple) -> None:
    if len(result) != 4 or not result[3] or win._closing_pending:
        return
    win._offer_imported_backup_cleanup(
        entry.path,
        remove=lambda: remove_restored_snapshot(
            entry.path, t.prefix_dir, t.game_dir, steam_appid=t.steam_appid, extra_dirs=t.extra_dirs,
            game_name=t.name,
        ),
    )


def _open_folder(win: MainWindow) -> None:
    row = _selected_row(win)
    if row is None:
        return
    folder = snapshot_dir_for(row.name).parent / row.slug
    if row.target is not None and not row.snapshots:
        folder = snapshot_dir_for(row.name, prefix_dir=row.target.prefix_dir, game_dir=row.target.game_dir)
    folder.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


def _import_to_snapshots(win: MainWindow, root: Path) -> None:
    """Ludusavi backup of games that are not installed: keep it as snapshots to restore later."""
    if win._steam_busy or win._closing_pending:
        return

    def _scan_job() -> object:
        return lds.list_backup_games(root)

    win._begin_busy()
    win.status_label.setText(tr("saves.import_scanning"))
    scan_worker = SteamOpWorker(_scan_job)
    win._track_worker(scan_worker)

    def _on_scanned(res: object) -> None:
        win._end_busy()
        win.status_label.setText(tr("status.ready"))
        if win._closing_pending or win._steam_busy:
            return
        games: list[tuple[str, Path]] = res if isinstance(res, list) else []
        if not games:
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("saves.import_none_found", path=root))
            return
        if len(games) > 1:
            labels = [tr("saves.import_all", count=len(games))] + [name for name, _ in games]
            picked, ok = QInputDialog.getItem(
                _dialog_parent(win), __app_name__, tr("saves.import_pick_game"), labels, 0, False
            )
            if not ok or picked not in labels:
                return
            if picked != labels[0]:
                games = [games[labels.index(picked) - 1]]

        def _job() -> object:
            done: list[tuple[str, int, int, bool]] = []
            for name, folder in games:
                _snap, stored, skipped, already = lds.import_ludusavi_to_snapshot(folder, name)
                done.append((name, stored, skipped, already))
            return done

        def _ok(import_res: object) -> None:
            win.chk_saves_orphans.setChecked(True)  # show what was just imported, installed or not
            show_import_result(win, import_res if isinstance(import_res, list) else [])

        _run(win, tr("saves.import_running", name=root.name), _job, _ok)

    def _on_scan_err(err: str) -> None:
        win._end_busy()
        win.status_label.setText(tr("status.ready"))
        if not win._closing_pending:
            PlainMessageBox.critical(_dialog_parent(win), __app_name__, tr("saves.error", err=err))

    scan_worker.finished_ok.connect(_on_scanned)
    scan_worker.failed.connect(_on_scan_err)
    scan_worker.start()


def import_result_text(results: list[tuple[str, int, int, bool]]) -> tuple[str, str]:
    """(summary with the 3 counters, one line per game) of a Ludusavi import; summary only when all was there."""
    new = sum(1 for _n, stored, _s, already in results if stored and not already)
    old = sum(1 for *_x, already in results if already)
    empty = sum(1 for _n, stored, _s, already in results if not stored and not already)
    if results and old == len(results):
        return tr("saves.import_all_already"), ""
    lines = []
    for name, stored, skipped, already in results:
        if already:
            lines.append(tr("saves.import_line_already", name=name))
        elif stored:
            lines.append(tr("saves.import_snapshot_line", name=name, stored=stored, skipped=skipped))
        else:
            lines.append(tr("saves.import_line_empty", name=name, skipped=skipped))
    return tr("saves.import_summary", new=new, already=old, empty=empty), "\n".join(lines)


def show_import_result(win: MainWindow, results: list[tuple[str, int, int, bool]]) -> None:
    """Import result inside the window: counters on top, scrollable per-game list (sized to the screen)."""
    summary, details = import_result_text(results)
    win.status_label.setText(summary.splitlines()[0])
    if not details:
        PlainMessageBox.information(_dialog_parent(win), __app_name__, summary)
        return
    show_text_dialog(win, tr("saves.import_result_title"), summary, tr("saves.import_snapshot_done") + "\n\n" + details)


def existing_snapshots_for(name: str, archives: list[SaveArchiveEntry]) -> list[SaveArchiveEntry]:
    """Save snapshots kept for a game with this name (same folder, or same name ignoring case/symbols)."""
    slug, key = _slugify(name), lds._norm_key(name)
    return sorted(
        (
            a for a in archives
            if a.kind == "save_snapshot"
            and (a.game_slug == slug or (key and lds._norm_key(snapshot_display_name(a.game_slug)) == key))
        ),
        key=lambda a: a.mtime,
        reverse=True,
    )


def _find_ludusavi_backup(saved: str, name: str) -> Path | None:
    """Locate the game's backup folder inside saved or Ludusavi's configured backup root."""
    for root in (Path(saved) if saved else None, lds.ludusavi_backup_path()):
        if root is None or not root.is_dir():
            continue
        folder = lds.find_game_folder(root, name)
        if folder is None:
            continue
        found = lds.read_mapping_name(folder)
        if found is None:
            try:
                found = str(lds.load_mapping(folder).get("name") or folder.name)
            except (lds.LudusaviError, OSError):
                continue
        if lds._norm_key(found) == lds._norm_key(name):  # root may itself be another game's backup
            return folder
    return None


def _import_ludusavi_checked(target: SaveTarget, folder: Path) -> lds.ImportResult:
    if target.source == "nexus" and is_nexus_running():
        raise RuntimeError(tr("saves.nexus_running"))
    if _is_wine_game_running():
        raise RuntimeError(tr("saves.game_running"))
    return lds.import_ludusavi(
        folder,
        target.prefix_dir,
        target.name,
        game_dir=target.game_dir,
        steam_appid=target.steam_appid,
    )


_SNAPSHOT_NAME_RE = re.compile(r"^\d{8}-\d{6}-(?P<reason>[a-z0-9-]+?)(?:-\d+)?\.zip$")


def snapshot_origin_label(file_name: str) -> str:
    """Why a snapshot was made, from its file name (20260101-120000-after-play.zip)."""
    m = _SNAPSHOT_NAME_RE.match(file_name)
    reason = m.group("reason") if m else ""
    labels = {
        "after-play": tr("saves.origin.after-play"),
        "remove-game": tr("saves.origin.remove-game"),
        "remove": tr("saves.origin.remove"),
        "uninstall": tr("saves.origin.uninstall"),
        "relocate": tr("saves.origin.relocate"),
        "proton-change": tr("saves.origin.proton-change"),
        "proton-bulk-migrate": tr("saves.origin.proton-bulk-migrate"),
        "winetricks": tr("saves.origin.winetricks"),
        "pre-restore": tr("saves.origin.pre-restore"),
        "pre-import": tr("saves.origin.pre-import"),
        "pre-sync-pull": tr("saves.origin.pre-sync-pull"),
        "manual": tr("saves.origin.manual"),
        "migration": tr("saves.origin.migration"),
        "ludusavi-import": tr("saves.origin.ludusavi-import"),
        "adopt": tr("saves.origin.adopt"),
    }
    return labels.get(reason) or reason or "?"


def offer_existing_saves(win: MainWindow, game: StandaloneGame) -> None:
    """Right after an install: offer the saves home2play already has (snapshot or Ludusavi backup)."""
    if win._steam_busy or win._closing_pending:
        return
    parent = _dialog_parent(win)
    target = SaveTarget(game.name, game.prefix_dir, game.game_dir, game.steam_appid, game_log_dir(game) / "run.log")
    snaps = existing_snapshots_for(game.name, list_save_archives())
    if len({a.game_slug for a in snaps}) > 1:
        return  # Multiple independent histories. Never suggest one based on modification time alone.
    if snaps:
        newest = snaps[0]
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(newest.mtime))
        appid = snapshot_steamcloud_appid(newest.path) or (str(game.steam_appid) if game.steam_appid else "")
        text = tr(
            "saves.offer_restore", name=game.name, count=len(snaps), date=when,
            origin=snapshot_origin_label(newest.path.name), size=format_size_bytes(newest.size_bytes),
            file=newest.path.name, appid=tr("saves.offer_appid", appid=appid) if appid else "",
        )
        if PlainMessageBox.question(
            parent, __app_name__, text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,  # never restore on a stray press
        ) != QMessageBox.StandardButton.Yes:
            return

        def _restored(res: object) -> None:
            data = res if isinstance(res, tuple) else ()
            count, safety, _ = data[:3] if len(data) >= 3 else (0, None, 0)
            msg = tr("saves.snapshot_restored", name=game.name, count=count, safety=safety or "-")
            _info(win, msg)
            _offer_snapshot_cleanup(win, target, newest, data)

        _run_snapshot_restore(win, target, newest, _restored)
        return

    saved = str(win.settings.value(LUDUSAVI_DIR_KEY, "") or "")
    lookup_worker = SteamOpWorker(lambda: _find_ludusavi_backup(saved, game.name))
    if hasattr(win, "_track_worker"):
        win._track_worker(lookup_worker)

    def _on_found(res: object) -> None:
        if not isinstance(res, Path) or win._closing_pending or win._steam_busy:
            return
        folder = res
        if not ask_yes_no(
            _dialog_parent(win), tr("saves.offer_ludusavi", name=game.name, path=folder)
        ):
            return

        def _imported(imp_res: object) -> None:
            if isinstance(imp_res, lds.ImportResult):
                _info(win, tr(
                    "saves.import_done", name=game.name, restored=imp_res.restored, unchanged=imp_res.unchanged,
                    kept=imp_res.kept, skipped=imp_res.skipped, safety=imp_res.snapshot or "-",
                ))

        _run(
            win,
            tr("saves.import_running", name=game.name),
            lambda: _import_ludusavi_checked(target, folder),
            _imported,
        )

    def _on_lookup_err(err: str) -> None:
        logging.getLogger(__name__).debug("Ludusavi backup lookup skipped for %s: %s", game.name, err)

    lookup_worker.finished_ok.connect(_on_found)
    lookup_worker.failed.connect(_on_lookup_err)
    lookup_worker.start()


def _ludusavi_start_dir(win: MainWindow) -> Path:
    """Last folder used, else the backup folder from Ludusavi's own config, else ~/ludusavi-backup."""
    saved = str(win.settings.value(LUDUSAVI_DIR_KEY, "") or "")
    for cand in (Path(saved) if saved else None, lds.ludusavi_backup_path(), Path.home() / "ludusavi-backup"):
        if cand is not None and cand.is_dir():
            return cand
    return Path.home()


def _ludusavi_import_setting_dir(root: Path) -> str:
    """Store the Ludusavi backup root (root.parent when user picked a single game subfolder)."""
    return str(root.parent if (root / lds.MAPPING_FILE).is_file() else root)


def _ludusavi_pick(win: MainWindow, *, export: bool) -> None:
    """Export works on the selected game; import takes every game of a Ludusavi backup folder (as
    copies: each game is then restored from its own copies)."""
    row = _selected_row(win)
    if win._steam_busy or win._closing_pending or (export and (row is None or row.target is None)):
        return
    if not export:
        start_dir = _ludusavi_start_dir(win)

        def _picked_root(chosen: str) -> None:
            if not chosen or win._closing_pending or win._steam_busy:
                return
            root = Path(chosen)
            win.settings.setValue(LUDUSAVI_DIR_KEY, _ludusavi_import_setting_dir(root))
            _import_to_snapshots(win, root)

        _pick_dir_async(_dialog_parent(win), tr("saves.pick_import"), start_dir, _picked_root)
        return
    assert row is not None and row.target is not None
    t = row.target
    start = _ludusavi_start_dir(win)

    def _picked(chosen: str) -> None:
        if not chosen or win._closing_pending or win._steam_busy:
            return
        root = Path(chosen)
        win.settings.setValue(LUDUSAVI_DIR_KEY, str(root))
        target_dir = root / lds.escape_folder_name(t.name)
        if (target_dir / lds.MAPPING_FILE).is_file():
            box = QMessageBox(
                QMessageBox.Icon.Question,
                __app_name__,
                tr("saves.confirm_export_overwrite", name=t.name, path=target_dir),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                _dialog_parent(win),
            )
            box.setTextFormat(Qt.TextFormat.PlainText)
            box.setDefaultButton(QMessageBox.StandardButton.No)
            answer = box.exec()
            box.deleteLater()
            if answer != QMessageBox.StandardButton.Yes:
                return

        def _exported(res: object) -> None:
            if isinstance(res, tuple):
                path, count, left = res
                _info(win, tr("saves.export_done", name=t.name, count=count, left=left, path=path))

        _run(
            win,
            tr("saves.export_running", name=t.name),
            lambda: lds.export_ludusavi(t.prefix_dir, t.name, root, game_dir=t.game_dir, steam_appid=t.steam_appid),
            _exported,
        )

    _pick_dir_async(_dialog_parent(win), tr("saves.pick_export"), start, _picked)


_SYNC_REASON_TRANSLATORS: dict[str, Callable[[dict[str, str]], str]] = {
    "match": lambda _p: tr("save_sync.reason_match"),
    "local_only": lambda _p: tr("save_sync.reason_local_only"),
    "remote_only": lambda _p: tr("save_sync.reason_remote_only"),
    "local_changed": lambda _p: tr("save_sync.reason_local_changed"),
    "remote_changed": lambda _p: tr("save_sync.reason_remote_changed"),
    "both_changed": lambda _p: tr("save_sync.reason_both_changed"),
    "no_base": lambda _p: tr("save_sync.reason_no_base"),
    "none": lambda _p: tr("save_sync.reason_none"),
    "arriving": lambda _p: tr("save_sync.reason_arriving"),
    "diverged": lambda _p: tr("save_sync.reason_diverged"),
    "multi_heads": lambda p: tr("save_sync.reason_multi_heads", count=p.get("count", "")),
    "identity_save_id": lambda _p: tr("save_sync.reason_identity_save_id"),
    "identity_appid": lambda p: tr(
        "save_sync.reason_identity_appid",
        appids=p.get("appids", ""),
        steam_appid=p.get("steam_appid", ""),
    ),
    "sync_root_unavailable": lambda p: tr("save_sync.reason_sync_root_unavailable", detail=p.get("detail", "")),
    "excluded": lambda _p: tr("save_sync.reason_excluded"),
}


def _localize_sync_reason(
    reason_or_item: SyncPlanItem | str,
    reason_code: str = "",
    reason_params: tuple[tuple[str, str], ...] = (),
) -> str:
    """Translate sync plan reasons using stable reason codes produced by save_sync."""
    if isinstance(reason_or_item, SyncPlanItem):
        code = reason_or_item.reason_code
        params = dict(reason_or_item.reason_params)
        fallback = reason_or_item.reason
    else:
        code = reason_code
        params = dict(reason_params)
        fallback = reason_or_item

    translator = _SYNC_REASON_TRANSLATORS.get(code)
    text = translator(params) if translator is not None else fallback
    if translator is not None and (waiting := params.get("waiting")):
        text = f"{text} {tr('save_sync.reason_waiting_note', count=waiting)}"
    return text


def _newer_elsewhere_note(item: SyncPlanItem) -> str:
    """The LAN copies hold a newer version than the folder this plan compared with."""
    head = item.newer_elsewhere
    if head is None:
        return ""
    return tr(
        "save_sync.reason_newer_in_lan", device=head.device_label or "?", date=_format_version_date(head.created_at),
    )


def _local_saves_line(item: SyncPlanItem) -> str:
    """When this device's saves last changed and how big they are, to weigh against the shared ones."""
    newest = newest_save_mtime(item.prefix_dir, item.game_name, item.game_dir, item.steam_appid, item.extra_dirs)
    size, files = saves_size(
        item.prefix_dir, item.extra_dirs, game_name=item.game_name, game_dir=item.game_dir,
        steam_appid=item.steam_appid,
    )
    return tr(
        "save_sync.local_version_line", date=_format_version_date(newest), size=format_size_bytes(size), files=files,
    )


def _ask_conflict_choice(parent: QWidget, item: SyncPlanItem, local_line: str = "") -> str:
    """Show a vertical conflict-resolution dialog so long device labels never clip inside buttons.

    Returns ``"PUSH_RESOLVE"``, ``"PULL:<rev_id>"``, or ``""`` when skipped/cancelled.
    """
    from ..ui_cards import clamp_dialog_size

    box = QDialog(parent)
    box.setWindowTitle(tr("save_sync.conflict_title"))
    clamp_dialog_size(box, 580, 440, parent)
    box.setMinimumWidth(460)

    lay = QVBoxLayout(box)
    lay.setContentsMargins(16, 14, 16, 14)
    lay.setSpacing(10)

    prompt = QLabel(tr("save_sync.conflict_prompt", name=item.game_name, reason=_localize_sync_reason(item)))
    prompt.setWordWrap(True)
    lay.addWidget(prompt)
    if item.newer_elsewhere is not None:
        newer = QLabel(_newer_elsewhere_note(item))
        newer.setWordWrap(True)
        lay.addWidget(newer)

    choose_lbl = QLabel(tr("save_sync.conflict_choose"))
    choose_lbl.setObjectName("MutedText")
    lay.addWidget(choose_lbl)

    choice = [""]

    def _pick(val: str) -> None:
        choice[0] = val
        box.accept()

    heads: list[Any] = list(item.heads)
    for head in heads:
        label = (
            tr(
                "save_sync.conflict_use_version",
                device=head.device_label or "?",
                date=_format_version_date(head.created_at),
            )
            if (len(heads) > 1 or head.device_label)
            else tr("save_sync.conflict_use_remote")
        )
        btn = QPushButton(label)
        btn.clicked.connect(lambda _checked=False, rid=head.rev_id: _pick(f"PULL:{rid}"))
        lay.addWidget(btn)
        detail = QLabel(describe_shared_versions((head,)))
        detail.setObjectName("MutedText")
        detail.setWordWrap(True)
        detail.setContentsMargins(12, 0, 0, 4)
        lay.addWidget(detail)

    btn_push = QPushButton(tr("save_sync.conflict_keep_local"))
    btn_push.clicked.connect(lambda _checked=False: _pick("PUSH_RESOLVE"))
    lay.addWidget(btn_push)
    local_detail = QLabel(local_line or _local_saves_line(item))
    local_detail.setObjectName("MutedText")
    local_detail.setWordWrap(True)
    local_detail.setContentsMargins(12, 0, 0, 4)
    lay.addWidget(local_detail)

    lay.addStretch(1)
    foot = QHBoxLayout()
    foot.addStretch(1)
    btn_skip = QPushButton(tr("save_sync.conflict_skip"))
    btn_skip.setDefault(True)
    btn_skip.clicked.connect(box.reject)
    foot.addWidget(btn_skip)
    lay.addLayout(foot)

    box.adjustSize()
    box.exec()
    box.deleteLater()
    return choice[0]


def _confirm_sync_game(
    item: SyncPlanItem, *, sending: bool, local_device: str, peer_running: Mapping[str, str],
    confirm: Callable[[str], bool],
) -> tuple[bool, bool]:
    """Return whether to sync and whether the local game was already confirmed open."""
    peer_device = peer_running.get(item.slug)
    if not sending and peer_device is not None:
        if not confirm(tr("lan_sync.peer_running", name=item.game_name, device=peer_device)):
            return False, False
    if running_game_prefixes((item.prefix_dir,)):
        accepted = confirm(tr("save_sync.local_running", name=item.game_name, device=local_device))
        return accepted, accepted
    return True, False


def open_save_sync_dialog(
    win: MainWindow, *, folder_override: Path | None = None, peer_running: Mapping[str, str] | None = None,
    review_old_versions: bool = False,
) -> None:
    """Open the folder-based Save Sync dialog, optionally starting the existing cleanup review."""
    dlg_alive = {"open": True}
    syncing = {"active": False}

    class _BusySyncDialog(QDialog):
        def reject(self) -> None:
            if syncing["active"]:
                return
            super().reject()

        def closeEvent(self, event: QCloseEvent) -> None:
            if syncing["active"]:
                event.ignore()
                return
            super().closeEvent(event)

    dlg = _BusySyncDialog(_dialog_parent(win))
    dlg.setWindowTitle(tr("save_sync.title"))
    from .. import save_sync_repo as repo
    from ..ui_cards import clamp_dialog_size

    clamp_dialog_size(dlg, 780, 540, dlg.parentWidget())
    local_device = repo.device_label()
    running_on_peer = dict(peer_running or {})
    lay = QVBoxLayout(dlg)

    def _on_finished(_r: int) -> None:
        dlg_alive["open"] = False

    dlg.finished.connect(_on_finished)

    folder_row = QHBoxLayout()
    folder_row.addWidget(QLabel(tr("save_sync.folder_label")))
    if folder_override is not None:
        saved_dir = str(folder_override)
    else:
        default_sync = str(sync_dir())
        saved_dir = str(win.settings.value("save_sync/folder", default_sync) or default_sync)
    sync_dir_edit = QLineEdit(saved_dir)
    btn_browse = QPushButton(tr("install.browse"))
    folder_row.addWidget(sync_dir_edit, 1)
    folder_row.addWidget(btn_browse)
    lay.addLayout(folder_row)

    plan_top = QHBoxLayout()
    plan_top.addWidget(QLabel(tr("save_sync.plan_label")))
    plan_top.addStretch()
    btn_refresh = QPushButton(tr("save_sync.btn_refresh"))
    btn_cleanup = QPushButton(tr("save_sync.btn_cleanup"))
    btn_cleanup.setToolTip(tr("save_sync.cleanup_tip"))
    plan_top.addWidget(btn_cleanup)
    plan_top.addWidget(btn_refresh)
    lay.addLayout(plan_top)

    plan_list = QTableWidget(0, 4)
    plan_list.setHorizontalHeaderLabels(
        [
            tr("add.detected_name_column"),
            tr("save_sync.table_origin"),
            tr("save_sync.table_action"),
            tr("save_sync.table_reason"),
        ]
    )
    plan_list.verticalHeader().setVisible(False)
    plan_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    plan_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    plan_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    plan_list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
    plan_list.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
    plan_list.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
    plan_list.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
    plan_list.horizontalHeader().setStretchLastSection(True)
    plan_list.horizontalHeader().setSectionsClickable(True)
    plan_list.setSortingEnabled(True)
    lay.addWidget(plan_list, 1)

    lbl_status = QLabel(tr("status.ready"))
    lbl_status.setObjectName("MutedText")
    lbl_status.setWordWrap(True)
    lay.addWidget(lbl_status)

    btn_preview = QPushButton(tr("save_sync.btn_preview"))
    btn_preview.setEnabled(False)
    btn_sync = QPushButton(tr("save_sync.btn_sync_now"))
    btn_sync.setObjectName("primaryBtn")
    btn_close = QPushButton(tr("proton_mgr.btn_close"))
    btn_close.clicked.connect(dlg.reject)
    lay.addLayout(dialog_footer(btn_sync, btn_close, left=(btn_preview,)))

    no_saves_label = tr("save_sync.action_skip")
    action_labels = {
        "PUSH": tr("save_sync.action_push"),
        "PULL": tr("save_sync.action_pull"),
        "CONFLICT": tr("save_sync.action_conflict"),
        "IN_SYNC": tr("save_sync.action_in_sync"),
        "SKIP": no_saves_label,
        "NO_SAVES": no_saves_label,
        "EXCLUDED": tr("save_sync.action_excluded"),
        "UNAVAILABLE": tr("save_sync.action_unavailable"),
    }
    action_order = {"CONFLICT": 0, "PULL": 1, "PUSH": 2}
    current_plan: list[SyncPlanItem] = []
    planned_root: Path | None = None
    plan_summary = ""
    local_lines: dict[tuple[str, str], str] = {}  # conflicts: this device's saves, read off the UI thread

    def _collect_games_for_sync() -> list[SyncGameTarget]:
        return [
            SyncGameTarget(
                game_name=t.name,
                prefix_dir=t.prefix_dir,
                game_dir=t.game_dir,
                steam_appid=t.steam_appid,
                extra_dirs=t.extra_dirs,
                source=t.source,
            )
            for t in collect_save_targets(win)
        ]

    def _current_sync_root() -> Path:
        raw = sync_dir_edit.text().strip() or str(sync_dir())
        if folder_override is None:
            win.settings.setValue("save_sync/folder", raw)
        return Path(raw).expanduser()

    plan_req = {"id": 0}

    class _PlanSyncWorker(QThread):
        ready = Signal(int, list, list, object)  # tuple keys cannot pass through QVariantMap
        failed = Signal(int, str)

        def __init__(
            self, req_id: int, games: list[SyncGameTarget], sync_root: Path
        ) -> None:
            super().__init__()
            self._req_id = req_id
            self._games = games
            self._sync_root = sync_root

        def run(self) -> None:
            try:
                if self.isInterruptionRequested():
                    return
                items = plan_sync_all(self._games, self._sync_root)
                if self.isInterruptionRequested():
                    return
                items = mark_newer_elsewhere(items, self._sync_root, saves_dir() / "lan_sync_replica")
                if self.isInterruptionRequested():
                    return
                copies = list_unlinked_sync_copies(self._sync_root, items)
                lines = {
                    (item.slug, str(item.prefix_dir)): _local_saves_line(item)
                    for item in items if item.action == "CONFLICT"
                }
                if not self.isInterruptionRequested():
                    self.ready.emit(self._req_id, items, copies, lines)
            except Exception as exc:
                self.failed.emit(self._req_id, _format_worker_error(exc))

    def _plan_item_origin(item: SyncPlanItem | StoredSyncCopy) -> str:
        devices = list(
            dict.fromkeys((h.device_label or "").strip() for h in item.heads if (h.device_label or "").strip())
        )
        return " / ".join(devices) if devices else "—"

    def _apply_plan_items(items: list[SyncPlanItem], copies: list[StoredSyncCopy]) -> None:
        nonlocal plan_summary
        plan_list.setSortingEnabled(False)
        plan_list.clearSpans()
        plan_list.setRowCount(0)
        current_plan.clear()
        current_plan.extend(items)
        counts = Counter(item.action for item in items)
        plan_summary = tr(
            "save_sync.plan_summary",
            pull=counts["PULL"], push=counts["PUSH"], conflict=counts["CONFLICT"], ok=counts["IN_SYNC"],
        ) + "\n" + tr("save_sync.plan_safety")
        if copies:
            plan_summary += "\n" + tr("save_sync.backups_without_install", count=len(copies))
        lbl_status.setText(plan_summary)
        if not items and not copies:
            plan_list.setRowCount(1)
            plan_list.setSpan(0, 0, 1, 4)
            empty = QTableWidgetItem(tr("save_sync.no_games"))
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            plan_list.setItem(0, 0, empty)
            btn_sync.setEnabled(False)
            btn_preview.setEnabled(False)
            return
        rows: list[SyncPlanItem | StoredSyncCopy] = [*items, *copies]
        for row, item in enumerate(rows):
            plan_list.insertRow(row)
            it = QTableWidgetItem(item.game_name)
            it.setData(Qt.ItemDataRole.UserRole, item)
            plan_list.setItem(row, 0, it)
            origin_text = _plan_item_origin(item)
            origin_cell = QTableWidgetItem(origin_text)
            origin_cell.setToolTip(f"<qt>{escape(origin_text)}</qt>")
            plan_list.setItem(row, 1, origin_cell)
            if isinstance(item, StoredSyncCopy):
                order = len(action_order) + 1
                action = tr("save_sync.action_backup_only")
                localized_reason = tr("save_sync.reason_backup_only")
            else:
                order = action_order.get(item.action, len(action_order))
                action = action_labels.get(item.action, "")
                localized_reason = _localize_sync_reason(item)
                if item.newer_elsewhere is not None:
                    localized_reason += " " + _newer_elsewhere_note(item)
            plan_list.setItem(row, 2, _SortableTableItem(action, sort_key=order))
            reason = QTableWidgetItem(localized_reason)
            reason.setToolTip(localized_reason)
            plan_list.setItem(row, 3, reason)
        plan_list.horizontalHeader().setSortIndicator(2, Qt.SortOrder.AscendingOrder)
        plan_list.setSortingEnabled(True)
        btn_sync.setEnabled(any(counts[action] for action in action_order))
        btn_preview.setEnabled(bool(items))

    def _refresh_plan() -> None:
        nonlocal planned_root
        if not dlg_alive["open"] or win._closing_pending or syncing["active"]:
            return
        plan_req["id"] += 1
        req_id = plan_req["id"]
        sync_root = _current_sync_root()
        games = _collect_games_for_sync()
        planned_root = None
        btn_sync.setEnabled(False)
        btn_preview.setEnabled(False)
        btn_refresh.setEnabled(False)
        lbl_status.setText(tr("save_sync.loading_plan"))

        worker = _PlanSyncWorker(req_id, games, sync_root)
        win._track_worker(worker)

        def _on_plan_ready(
            r_id: int, items: list[SyncPlanItem], copies: list[StoredSyncCopy], lines: dict[tuple[str, str], str],
        ) -> None:
            nonlocal planned_root
            if not dlg_alive["open"] or win._closing_pending or syncing["active"] or r_id != plan_req["id"]:
                return
            local_lines.clear()
            local_lines.update(lines)
            btn_refresh.setEnabled(True)
            planned_root = sync_root
            _apply_plan_items(items, copies)

        def _on_plan_err(r_id: int, err: str) -> None:
            if not dlg_alive["open"] or win._closing_pending or syncing["active"] or r_id != plan_req["id"]:
                return
            btn_refresh.setEnabled(True)
            lbl_status.setText(tr("save_sync.error", err=err))

        worker.ready.connect(_on_plan_ready)
        worker.failed.connect(_on_plan_err)
        worker.start()

    def _on_browse() -> None:
        def _picked(picked: str) -> None:
            if picked and dlg_alive["open"] and not win._closing_pending and not syncing["active"]:
                sync_dir_edit.setText(picked)
                _refresh_plan()

        _pick_dir_async(dlg, tr("save_sync.pick_folder"), _current_sync_root(), _picked)

    class _FolderSaveSyncWorker(QThread):
        status = Signal(str)
        confirmation = Signal(str, bool, object)
        finished_ok = Signal(int, int, list)
        failed = Signal(str)

        def __init__(
            self,
            ops: list[tuple[SyncPlanItem, str]],
            sync_root: Path,
            max_keep: int,
        ) -> None:
            super().__init__()
            self._ops = ops
            self._sync_root = sync_root
            self._max_keep = max_keep
            self.closed_steam = False

        def _confirm(self, message: str, *, close_steam: bool = False) -> bool:
            answer: list[bool] = [False]
            self.confirmation.emit(message, close_steam, answer)
            return answer[0] and not self.isInterruptionRequested()

        def run(self) -> None:
            try:
                pushed = 0
                pulled = 0
                errors: list[str] = []
                for item, action in self._ops:
                    if self.isInterruptionRequested():
                        break
                    sending = action in ("PUSH", "PUSH_RESOLVE")
                    proceed, confirmed_open = _confirm_sync_game(
                        item, sending=sending, local_device=local_device, peer_running=running_on_peer,
                        confirm=self._confirm,
                    )
                    if not proceed:
                        continue
                    self.status.emit(
                        tr("save_sync.syncing_game", name=item.game_name,
                           action=action_labels["PUSH" if sending else "PULL"])
                    )
                    try:
                        expected_heads = frozenset(h.rev_id for h in item.heads)
                        pull_rev = action.split(":", 1)[1] if action.startswith("PULL:") else ""
                        if sending:
                            if (
                                push_game_saves(
                                    item.game_name,
                                    item.prefix_dir,
                                    self._sync_root,
                                    game_dir=item.game_dir,
                                    steam_appid=item.steam_appid,
                                    extra_dirs=item.extra_dirs,
                                    resolve_heads=action == "PUSH_RESOLVE",
                                    expected_heads=expected_heads,
                                )
                                is not None
                            ):
                                pushed += 1
                        elif action == "PULL" or pull_rev:
                            if item.source == "nexus" and is_nexus_running():
                                raise RuntimeError(tr("saves.nexus_running"))
                            has_cloud = _pull_targets_cloud(item, pull_rev)
                            if has_cloud and _steam_running_for_restore():
                                if not self._confirm("", close_steam=True):
                                    continue
                                if close_steam_for_edit(_steam_running_for_restore, shutdown_steam, self.status.emit):
                                    self.closed_steam = True
                                if not confirmed_open:
                                    proceed, _ = _confirm_sync_game(
                                        item, sending=False, local_device=local_device, peer_running={},
                                        confirm=self._confirm,
                                    )
                                    if not proceed:
                                        continue
                            if has_cloud and _steam_running_for_restore():
                                raise RuntimeError(tr("saves.steam_running"))
                            restored, _ = pull_game_saves(
                                item.game_name,
                                item.prefix_dir,
                                self._sync_root,
                                game_dir=item.game_dir,
                                steam_appid=item.steam_appid,
                                max_keep=self._max_keep,
                                extra_dirs=item.extra_dirs,
                                rev_id=pull_rev,
                                steam_running=_steam_running_for_restore,
                                expected_heads=expected_heads,
                            )
                            if restored > 0:
                                pulled += 1
                            if pull_rev and len(item.heads) > 1:
                                # Publish the chosen saves only if the reviewed versions are still current.
                                push_game_saves(
                                    item.game_name, item.prefix_dir, self._sync_root,
                                    game_dir=item.game_dir, steam_appid=item.steam_appid,
                                    extra_dirs=item.extra_dirs, resolve_heads=True,
                                    expected_heads=expected_heads,
                                )
                    except SyncRemoteChangedError:
                        errors.append(tr("save_sync.remote_changed", name=item.game_name))
                    except Exception as exc:
                        errors.append(f"{item.game_name}: {_format_worker_error(exc)}")
                self.finished_ok.emit(pushed, pulled, errors)
            except Exception as exc:
                self.failed.emit(_format_worker_error(exc))

    def _on_sync_now() -> None:
        if syncing["active"] or win._steam_busy or win._closing_pending:
            return
        sync_root = _current_sync_root()
        if sync_root != planned_root:
            _refresh_plan()
            return
        req_id = plan_req["id"]
        ops: list[tuple[SyncPlanItem, str]] = []
        for item in list(current_plan):
            if not dlg_alive["open"] or win._closing_pending:
                return
            if item.action in ("PUSH", "PULL"):
                ops.append((item, item.action))
            elif item.action == "CONFLICT":
                choice = _ask_conflict_choice(dlg, item, local_lines.get((item.slug, str(item.prefix_dir)), ""))
                if choice:
                    ops.append((item, choice))

        if not dlg_alive["open"] or win._closing_pending or req_id != plan_req["id"]:
            return
        if not ops:
            PlainMessageBox.information(dlg, __app_name__, tr("save_sync.nothing_to_sync"))
            return

        keep = snapshot_keep(win.settings)
        syncing["active"] = True
        win._begin_busy()
        for w in (btn_sync, btn_preview, btn_refresh, btn_browse, btn_close, sync_dir_edit):
            w.setEnabled(False)
        lbl_status.setText(tr("save_sync.syncing"))
        worker = _FolderSaveSyncWorker(ops, sync_root, keep)
        win._track_worker(worker)

        def _finish_sync_state() -> None:
            syncing["active"] = False
            win._end_busy()
            if not win._closing_pending:
                refresh_saves_page(win, after_play=False)

        def _ok(pushed: int, pulled: int, errors: list[str]) -> None:
            _finish_sync_state()
            if not dlg_alive["open"] or win._closing_pending:
                return
            for w in (btn_refresh, btn_browse, btn_close, sync_dir_edit):
                w.setEnabled(True)
            msg = tr("save_sync.done", pushed=pushed, pulled=pulled)
            if errors:
                msg += tr("save_sync.partial_errors", errs="\n".join(errors))
            lbl_status.setText(msg.splitlines()[0])
            _refresh_plan()
            if errors:
                PlainMessageBox.warning(dlg, __app_name__, msg)
            else:
                PlainMessageBox.information(dlg, __app_name__, msg)

        def _err(err: str) -> None:
            _finish_sync_state()
            if not dlg_alive["open"] or win._closing_pending:
                return
            for w in (btn_sync, btn_refresh, btn_browse, btn_close, sync_dir_edit):
                w.setEnabled(True)
            btn_preview.setEnabled(bool(current_plan))
            lbl_status.setText(tr("save_sync.error", err=err))
            PlainMessageBox.critical(dlg, __app_name__, tr("save_sync.error", err=err))

        def _on_sync_status(m: str) -> None:
            if dlg_alive["open"]:
                lbl_status.setText(m)

        def _confirm_operation(message: str, close_steam: bool, answer: list[bool]) -> None:
            if dlg_alive["open"] and not win._closing_pending:
                answer[0] = _confirm_steam_restore(dlg) if close_steam else ask_yes_no(dlg, message)

        worker.status.connect(_on_sync_status)
        # Wait for the UI's answer before the worker reads or writes the game's saves.
        worker.confirmation.connect(_confirm_operation, Qt.ConnectionType.BlockingQueuedConnection)
        worker.finished_ok.connect(_ok)
        worker.failed.connect(_err)
        worker.start()

    def _on_preview() -> None:
        if syncing["active"]:
            return
        sync_root = _current_sync_root()
        if sync_root != planned_root:
            _refresh_plan()
            return
        req_id = plan_req["id"]
        cur_item = plan_list.item(plan_list.currentRow(), 0)
        selected_plan = cur_item.data(Qt.ItemDataRole.UserRole) if cur_item is not None else None
        if isinstance(selected_plan, StoredSyncCopy):
            PlainMessageBox.information(dlg, __app_name__, tr("save_sync.reason_backup_only"))
            return
        if isinstance(selected_plan, SyncPlanItem):
            targets = [selected_plan]
        else:
            targets = [it for it in current_plan if it.action in action_order]
            if not targets:
                targets = list(current_plan)
        if not targets:
            PlainMessageBox.information(dlg, __app_name__, tr("save_sync.nothing_to_sync"))
            return

        btn_preview.setEnabled(False)
        lbl_status.setText(tr("save_sync.preview_loading"))

        class _PreviewSyncWorker(QThread):
            ready = Signal(list)
            failed = Signal(str)

            def run(self) -> None:
                try:
                    previews: list[SyncDryRunPreview] = []
                    for item in targets:
                        if self.isInterruptionRequested():
                            return
                        action_arg = item.action if item.action in ("PUSH", "PULL") else None
                        previews.append(
                            preview_sync_operation(
                                item.game_name,
                                item.prefix_dir,
                                sync_root,
                                action=action_arg,
                                game_dir=item.game_dir,
                                steam_appid=item.steam_appid,
                                extra_dirs=item.extra_dirs,
                            )
                        )
                    if self.isInterruptionRequested():
                        return
                    self.ready.emit(previews)
                except Exception as exc:
                    self.failed.emit(_format_worker_error(exc))

        p_worker = _PreviewSyncWorker()
        win._track_worker(p_worker)

        def _on_prev_ok(previews: list[SyncDryRunPreview]) -> None:
            if not dlg_alive["open"] or win._closing_pending or syncing["active"] or req_id != plan_req["id"]:
                return
            btn_preview.setEnabled(True)
            lbl_status.setText(plan_summary)
            show_sync_preview(dlg, list(zip(targets, previews, strict=True)), action_labels)

        def _on_prev_err(err: str) -> None:
            if not dlg_alive["open"] or win._closing_pending or syncing["active"] or req_id != plan_req["id"]:
                return
            btn_preview.setEnabled(True)
            lbl_status.setText(tr("save_sync.error", err=err))
            PlainMessageBox.critical(dlg, __app_name__, tr("save_sync.error", err=err))

        p_worker.ready.connect(_on_prev_ok)
        p_worker.failed.connect(_on_prev_err)
        p_worker.start()

    btn_browse.clicked.connect(_on_browse)
    btn_refresh.clicked.connect(_refresh_plan)

    def _cleanup_old_versions() -> None:
        """Show what a cleanup of old shared versions frees, and do it only when confirmed."""
        from .. import save_sync_repo as repo

        if syncing["active"] or win._closing_pending:
            return
        root = _current_sync_root()

        def _plan() -> object:
            try:
                games = sorted(
                    p for p in root.iterdir()
                    if not p.is_symlink() and p.is_dir() and not p.name.startswith(".")
                )
            except OSError:
                games = []
            plans = [repo.plan_cleanup(g) for g in games]
            return sum(pl.used_bytes for pl in plans), [pl for pl in plans if pl.remove]

        def _planned(result: object) -> None:
            if not dlg_alive["open"] or not isinstance(result, tuple):
                return
            used, plans = result
            freed = sum(pl.freed_bytes for pl in plans)
            count = sum(len(pl.remove) for pl in plans)
            if not count:
                PlainMessageBox.information(
                    dlg, __app_name__, tr("save_sync.cleanup_nothing", used=format_size_bytes(used))
                )
                return
            ans = PlainMessageBox.question(
                dlg, __app_name__,
                tr("save_sync.cleanup_confirm", used=format_size_bytes(used), count=count,
                   games=len(plans), freed=format_size_bytes(freed), keep=repo.KEEP_ANCESTORS),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return
            from ..ui_maintenance import _show_old_save_notices, save_review_roots
            from ..ui_workers_maint import find_old_save_notices

            roots = save_review_roots(win) if win._maint_scanned else ()

            def _apply() -> object:
                released = sum(repo.apply_cleanup(pl) for pl in plans)
                notices = find_old_save_notices(roots, cancelled=lambda: False) if roots else None
                return released, notices

            def _finished(result: object) -> None:
                if win._closing_pending or not isinstance(result, tuple):
                    return
                released, notices = result
                if notices is not None:
                    _show_old_save_notices(win, notices)
                win.cleanup_space.refresh()
                if dlg_alive["open"]:
                    lbl_status.setText(tr("save_sync.cleanup_done", freed=format_size_bytes(released)))

            def _cleanup_err(err: str) -> None:
                if dlg_alive["open"]:
                    lbl_status.setText(tr("worker.failed", err=err))

            worker2 = SteamOpWorker(_apply)
            win._track_worker(worker2)
            worker2.finished_ok.connect(_finished)
            worker2.failed.connect(_cleanup_err)
            worker2.start()

        def _plan_err(err: str) -> None:
            if dlg_alive["open"]:
                lbl_status.setText(tr("worker.failed", err=err))

        worker = SteamOpWorker(_plan)
        win._track_worker(worker)
        worker.finished_ok.connect(_planned)
        worker.failed.connect(_plan_err)
        worker.start()

    btn_cleanup.clicked.connect(_cleanup_old_versions)
    btn_preview.clicked.connect(_on_preview)
    btn_sync.clicked.connect(_on_sync_now)
    sync_dir_edit.editingFinished.connect(_refresh_plan)
    _refresh_plan()
    if review_old_versions:
        QTimer.singleShot(0, dlg, _cleanup_old_versions)
    dlg.exec()
    dlg.deleteLater()
