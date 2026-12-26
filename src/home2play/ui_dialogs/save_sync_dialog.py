"""Backup/Sync page (per-game snapshots, Ludusavi import/export) and the folder Save Sync dialog."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from PySide6.QtCore import QEvent, QObject, QSettings, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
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
    _is_wine_game_running,
    _pick_dir_async,
    _setting_bool,
    _SortableTableItem,
    ask_yes_no,
    format_size_bytes,
    page_layout,
    section_card,
    show_text_dialog,
)
from ..ui_kit import Banner, Collapsible, SideSplitter, UniformRowLayout, WrapCheckBox, link_button
from ..ui_kit import label as kit_label
from ..ui_workers import SteamOpWorker
from .save_conflict_dialog import (
    _SYNC_REASON_TRANSLATORS as _SYNC_REASON_TRANSLATORS,
)
from .save_conflict_dialog import (
    ConflictResolutionDialog as ConflictResolutionDialog,
)
from .save_conflict_dialog import (
    ask_conflict_choice,
    confirm_sync_game,
    format_version_date,
    local_saves_line,
    localize_sync_reason,
    newer_elsewhere_note,
)
from .save_conflict_dialog import (
    describe_shared_versions as describe_shared_versions,
)
from .save_conflict_dialog import (
    show_sync_preview as show_sync_preview,
)
from .save_folder_sync_dialog import FolderSaveSyncDialog, FolderSyncOps

_ask_conflict_choice = ask_conflict_choice
_format_version_date = format_version_date
_local_saves_line = local_saves_line
_localize_sync_reason = localize_sync_reason
_newer_elsewhere_note = newer_elsewhere_note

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

    prune_state: dict[str, int | bool | None] = {"running": False, "pending": None, "gen": 0}

    def _window_stopping() -> bool:
        return bool(getattr(win, "_closing_pending", False) or getattr(win, "_closed", False))

    def _launch_prune(target_keep: int) -> None:
        if _window_stopping():
            return
        if prune_state["running"]:
            prune_state["pending"] = target_keep
            return
        prune_state["running"] = True
        gen = int(prune_state["gen"] or 0) + 1
        prune_state["gen"] = gen

        def _prune_job() -> tuple[int, list[SaveArchiveEntry]]:
            removed = prune_all_snapshots(target_keep)
            return removed, (list_save_archives() if removed > 0 else [])

        def _finish_prune() -> None:
            prune_state["running"] = False
            nxt = prune_state["pending"]
            prune_state["pending"] = None
            current = snapshot_keep(win.settings)
            if isinstance(nxt, int) and current < target_keep and not _window_stopping():
                _launch_prune(current)

        def _prune_done(res: object) -> None:
            if (
                prune_state["gen"] == gen
                and isinstance(res, tuple)
                and len(res) == 2
                and res[0] > 0
                and not _window_stopping()
            ):
                win._save_archives_gen = int(getattr(win, "_save_archives_gen", 0)) + 1  # type: ignore[attr-defined]
                win._save_archives_cache = res[1]  # type: ignore[attr-defined]
                refresh_saves_page(win, after_play=False, scan_sources=False, archives=res[1])
            _finish_prune()

        worker = SteamOpWorker(_prune_job)
        win._track_worker(worker)
        worker.finished_ok.connect(_prune_done)
        worker.failed.connect(lambda _err: _finish_prune())
        worker.start()

    def _on_keep_changed(value: int) -> None:
        prev = snapshot_keep(win.settings)
        new_val = int(value)
        win.settings.setValue(KEEP_KEY, new_val)
        if prune_state["running"]:
            prune_state["pending"] = new_val
        elif new_val < prev:
            _launch_prune(new_val)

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


def refresh_saves_page(
    win: MainWindow,
    after_play: bool = True,
    scan_sources: bool = True,
    archives: list[SaveArchiveEntry] | None = None,
) -> None:
    """Reload the per-game table; with after_play, snapshot games played since the last look.

    With scan_sources, Steam/Hydra/UMU/Nexus games, save archives and current save sizes are
    looked up in a worker, and the table is filled again when they arrive.
    """
    if not hasattr(win, "saves_list"):
        return  # the page is not built yet
    targets = collect_save_targets(win)
    if scan_sources:
        _start_sources_scan(win)
    selected = _selected_row(win)
    if archives is not None:
        archive_list = archives
        win._save_archives_cache = archive_list  # type: ignore[attr-defined]
    elif scan_sources:
        cached = getattr(win, "_save_archives_cache", None)
        archive_list = list(cached) if isinstance(cached, list) else []
    else:
        archive_list = list_save_archives()
        win._save_archives_cache = archive_list  # type: ignore[attr-defined]
    rows = build_save_rows(targets, archive_list)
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
    scan_gen = int(getattr(win, "_save_archives_gen", 0))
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
        archives = list_save_archives()
        return extra, sizes, origins, archives

    worker = SteamOpWorker(_job)
    win._track_worker(worker)
    win._save_sources_running = True

    def _maybe_rerun_pending() -> None:
        if getattr(win, "_save_sources_pending", False) and not win._closing_pending:
            win._save_sources_pending = False
            _start_sources_scan(win)

    def _done(res: object) -> None:
        win._save_sources_running = False
        if isinstance(res, tuple) and len(res) == 4 and not win._closing_pending:
            extra, sizes, origins, archives = res
            win._external_save_targets = extra
            win._save_sizes = sizes
            win._save_sync_origins = origins  # type: ignore[attr-defined]
            if int(getattr(win, "_save_archives_gen", 0)) == scan_gen:
                win._save_archives_cache = archives  # type: ignore[attr-defined]
                fresh_archives: list[SaveArchiveEntry] | None = archives
            else:
                cached = getattr(win, "_save_archives_cache", None)
                fresh_archives = list(cached) if isinstance(cached, list) else archives
            refresh_saves_page(win, after_play=False, scan_sources=False, archives=fresh_archives)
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

    def _wrapped() -> tuple[object, list[SaveArchiveEntry]]:
        res = job()
        return res, list_save_archives()

    worker = SteamOpWorker(_wrapped, need_steam_closed=need_steam_closed, restart_if_was_running=False)
    win._track_worker(worker)

    def _done(payload: object) -> None:
        win._end_busy()
        win.status_label.setText(tr("status.ready"))
        if isinstance(payload, tuple) and len(payload) == 2:
            res, archives = payload
            win._save_archives_gen = int(getattr(win, "_save_archives_gen", 0)) + 1  # type: ignore[attr-defined]
            refresh_saves_page(win, after_play=False, archives=archives)
        else:
            res = payload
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



def _confirm_sync_game(
    item: SyncPlanItem,
    *,
    sending: bool,
    local_device: str,
    peer_running: Mapping[str, str],
    confirm: Callable[[str], bool],
) -> tuple[bool, bool]:
    return confirm_sync_game(
        item,
        sending=sending,
        local_device=local_device,
        peer_running=peer_running,
        confirm=confirm,
        running_prefixes_fn=running_game_prefixes,
    )


def open_save_sync_dialog(
    win: MainWindow,
    *,
    folder_override: Path | None = None,
    peer_running: Mapping[str, str] | None = None,
    review_old_versions: bool = False,
) -> None:
    """Open the folder-based Save Sync dialog, optionally starting the existing cleanup review."""
    ops = FolderSyncOps(
        collect_targets=collect_save_targets,
        snapshot_keep=snapshot_keep,
        refresh_saves_page=refresh_saves_page,
        confirm_steam_restore=_confirm_steam_restore,
        pull_targets_cloud=_pull_targets_cloud,
        steam_running_for_restore=_steam_running_for_restore,
        plan_sync_all=plan_sync_all,
        mark_newer_elsewhere=mark_newer_elsewhere,
        list_unlinked_sync_copies=list_unlinked_sync_copies,
        push_game_saves=push_game_saves,
        pull_game_saves=pull_game_saves,
        preview_sync_operation=preview_sync_operation,
        running_game_prefixes=running_game_prefixes,
        shutdown_steam=shutdown_steam,
        saves_dir=saves_dir,
        sync_dir=sync_dir,
        ask_conflict_choice=_ask_conflict_choice,
    )
    dlg = FolderSaveSyncDialog(
        win,
        ops,
        folder_override=folder_override,
        peer_running=peer_running,
        review_old_versions=review_old_versions,
    )
    dlg.exec()
    dlg.deleteLater()
