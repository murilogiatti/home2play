"""Game configuration and scan-folders management dialogs."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__
from ..fsutil import is_within
from ..i18n import tr
from ..launch_presets import parse_presets
from ..launcher_scan import ExternalLauncherGame
from ..modes import STANDALONE, STEAM, feature_note
from ..proton_policy import (
    DEFAULT_PROTON_ID,
    newest_default_proton,
    previous_proton_name,
    set_game_proton,
    use_previous_proton,
)
from ..runtime_manager import (
    get_umu_protonfix_status,
    is_win32_prefix,
    list_installed_compat_tools,
    resolve_game_prefix,
)
from ..save_sync import (
    SNAPSHOT_KEEP_MAX,
    SNAPSHOT_KEEP_MIN,
    GameSavePolicy,
    get_game_save_policy,
    set_game_save_policy,
)
from ..scanner import mounted_disks, scan_game_folder
from ..sdcard_compat import (
    get_compatdata_migration_state,
    list_microsd_compatdata_targets,
    migrate_compatdata_to_microsd,
    restore_compatdata_from_microsd,
)
from ..standalone import (
    StandaloneGame,
    change_standalone_exe,
    find_game_launchers,
    game_run_logs,
    repaired_shortcut_start_dir,
    set_game_launcher,
)
from ..steam_compat import get_shortcut_proton, remove_compat_tool, set_shortcut_proton
from ..steam_paths import list_installed_protons
from ..steam_vdf import ShortcutEntry, load_shortcuts, update_shortcut_launch_options
from ..ui_cards import (
    PlainMessageBox,
    _BusyGuardedDialog,
    _dialog_guard,
    _dialog_parent,
    _format_worker_error,
    _is_native_linux_game,
    _is_wine_game_running,
    _pick_dir_async,
    action_grid,
    action_row,
    ask_yes_no,
    dialog_footer,
    get_game_log_path,
    note_label,
    section_card,
)
from ..ui_kit import Collapsible, WrapCheckBox, chip, link_button, rounded
from ..ui_kit import label as kit_label
from ..ui_library_grid import _initials_tile, cover_path
from ..ui_workers import SteamOpWorker
from ..vdf_queue import QueuedVdfEdit

STEAM_DEFAULT_PROTON_ID = "__steam_default__"

if TYPE_CHECKING:
    from ..ui import MainWindow


def open_scan_folders_dialog(win: MainWindow) -> None:
    """Open a dialog to enable/disable default scan roots and manage custom folders."""
    dlg = QDialog(_dialog_parent(win))
    dlg.setWindowTitle(tr("scan_folders.title"))
    dlg.resize(680, 620)  # folders, connected drives and decisions without scrolling on 1280x800
    lay = QVBoxLayout(dlg)

    sub = QLabel(tr("scan_folders.subtitle"))
    sub.setObjectName("MutedText")
    sub.setWordWrap(True)
    lay.addWidget(sub)

    folder_list = QTableWidget(0, 1)
    folder_list.setHorizontalHeaderLabels([tr("scan_folders.column_folder")])
    folder_list.verticalHeader().setVisible(False)
    folder_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    folder_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    folder_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    folder_list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    folder_list.horizontalHeader().setSectionsClickable(True)
    folder_list.setSortingEnabled(True)
    removed_defaults = set(win._scan_folder_set("scan_folders/removed_defaults"))

    def _add_entry(kind: str, path_str: str, enabled: bool) -> QTableWidgetItem:
        signals_blocked = folder_list.blockSignals(True)
        was_sorting = folder_list.isSortingEnabled()
        folder_list.setSortingEnabled(False)
        row = folder_list.rowCount()
        folder_list.insertRow(row)
        item = QTableWidgetItem(path_str)
        item.setFlags(
            Qt.ItemFlag.ItemIsEnabled
            | Qt.ItemFlag.ItemIsSelectable
            | Qt.ItemFlag.ItemIsUserCheckable
        )
        item.setCheckState(
            Qt.CheckState.Checked if enabled else Qt.CheckState.Unchecked
        )
        item.setData(Qt.ItemDataRole.UserRole, (kind, path_str))
        folder_list.setItem(row, 0, item)
        folder_list.setSortingEnabled(was_sorting)
        folder_list.blockSignals(signals_blocked)
        return item

    def _populate() -> None:
        folder_list.blockSignals(True)
        folder_list.setRowCount(0)
        default_entries, custom_entries = win._load_scan_folders()
        for path, enabled in default_entries:
            _add_entry("default", str(path), enabled)
        for entry in custom_entries:
            _add_entry("custom", str(entry["path"]), bool(entry.get("enabled", True)))
        folder_list.blockSignals(False)

    _populate()

    lay.addWidget(folder_list, 1)

    ctrl_row = QHBoxLayout()
    btn_add = QPushButton(tr("scan_folders.btn_add"))
    btn_remove = QPushButton(tr("scan_folders.btn_remove"))
    btn_remove.setEnabled(False)
    btn_restore = QPushButton(tr("scan_folders.btn_restore"))
    ctrl_row.addWidget(btn_add)
    ctrl_row.addWidget(btn_remove)
    ctrl_row.addWidget(btn_restore)
    ctrl_row.addStretch()
    lay.addLayout(ctrl_row)

    def _update_remove_state() -> None:
        row = folder_list.currentRow()
        cur = folder_list.item(row, 0) if row >= 0 else None
        data = cur.data(Qt.ItemDataRole.UserRole) if cur is not None else None
        btn_remove.setEnabled(isinstance(data, tuple) and len(data) == 2)

    folder_list.currentCellChanged.connect(lambda *_args: _update_remove_state())

    def _add_folder(chosen: Path) -> None:
        for row in range(folder_list.rowCount()):
            item = folder_list.item(row, 0)
            if item is None:
                continue
            _, path = item.data(Qt.ItemDataRole.UserRole)
            if is_within(chosen, Path(path).expanduser()) and is_within(Path(path).expanduser(), chosen):
                item.setCheckState(Qt.CheckState.Checked)
                folder_list.selectRow(folder_list.row(item))
                return
        item = _add_entry("custom", str(chosen), True)
        folder_list.selectRow(folder_list.row(item))
        _apply()

    def _on_add_folder() -> None:
        def _picked(chosen: str) -> None:
            if chosen and dlg_alive_sf():
                _add_folder(Path(chosen))

        _pick_dir_async(dlg, tr("scan_folders.pick_title"), Path.home(), _picked)

    dlg_alive_sf = _dialog_guard(dlg)

    def _on_remove_folder() -> None:
        row = folder_list.currentRow()
        if row < 0:
            return
        cur = folder_list.item(row, 0)
        data = cur.data(Qt.ItemDataRole.UserRole) if cur is not None else None
        if isinstance(data, tuple) and len(data) == 2:
            if data[0] == "default":
                removed_defaults.add(str(data[1]))
            folder_list.removeRow(row)
            _apply()
            _update_remove_state()

    # Save edits as they happen and rescan once on close.
    dirty = [False]

    def _on_restore_defaults() -> None:
        if not ask_yes_no(dlg, tr("scan_folders.restore_confirm")):
            return
        removed_defaults.clear()
        win._save_scan_folders([], win._load_scan_folders()[1], [])
        _populate()
        _update_remove_state()
        _populate_disks()
        dirty[0] = True

    btn_add.clicked.connect(_on_add_folder)
    btn_remove.clicked.connect(_on_remove_folder)
    btn_restore.clicked.connect(_on_restore_defaults)

    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)

    def _apply() -> None:
        new_disabled: list[str] = []
        new_custom: list[dict[str, object]] = []
        for i in range(folder_list.rowCount()):
            it = folder_list.item(i, 0)
            if it is None:
                continue
            data = it.data(Qt.ItemDataRole.UserRole)
            if not (isinstance(data, tuple) and len(data) == 2):
                continue
            kind, p_str = data
            checked = it.checkState() == Qt.CheckState.Checked
            if kind == "default":
                if not checked:
                    new_disabled.append(str(p_str))
            elif kind == "custom":
                new_custom.append({"path": str(p_str), "enabled": checked})
        win._save_scan_folders(new_disabled, new_custom, sorted(removed_defaults))
        _populate_disks()
        dirty[0] = True

    scroll = QScrollArea()
    scroll.setWidgetResizable(True)
    sections = QWidget()
    sections_layout = QVBoxLayout(sections)
    disks_group = QGroupBox(tr("scan_folders.connected_disks"))
    decisions_group = QGroupBox(tr("scan_folders.decisions"))
    disks_layout = QVBoxLayout(disks_group)
    decisions_layout = QVBoxLayout(decisions_group)
    sections_layout.addWidget(disks_group)
    sections_layout.addWidget(decisions_group)
    sections_layout.addStretch()
    scroll.setWidget(sections)
    lay.addWidget(scroll, 1)

    disks = mounted_disks()

    def _clear_rows(layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item is not None and (widget := item.widget()) is not None:
                widget.hide()
                widget.deleteLater()

    def _action_row(layout: QVBoxLayout, text: str, action: str, callback: Callable[[], None]) -> None:
        row = QWidget()
        row_layout = QHBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setWordWrap(True)
        btn = QPushButton(action)
        btn.setAccessibleName(f"{action} · {text}")
        btn.clicked.connect(callback)
        row_layout.addWidget(label, 1)
        row_layout.addWidget(btn)
        layout.addWidget(row)

    def _populate_disks() -> None:
        _clear_rows(disks_layout)
        roots = win._enabled_scan_roots()
        for disk in disks:
            if not any(is_within(disk, root) for root in roots):
                _action_row(disks_layout, str(disk), tr("scan_folders.add_disk"), partial(_add_folder, disk))
        disks_group.setVisible(disks_layout.count() > 0)
        scroll.setVisible(disks_layout.count() + decisions_layout.count() > 0)

    def _undo(key: str) -> None:
        win._set_scan_decision(key, None)
        _populate_decisions()

    def _populate_decisions() -> None:
        _clear_rows(decisions_layout)
        decisions, paths = win._load_scan_decisions()
        labels = {
            "game": tr("scan_folders.decision_game"),
            "not_game": tr("scan_folders.decision_not_game"),
            "ignore": tr("scan_folders.decision_ignore"),
        }
        for key in sorted(decisions, key=lambda k: (paths.get(k) or k).casefold()):
            decision = labels[decisions[key]]
            text = f"{paths.get(key, key)} · {decision}"
            _action_row(decisions_layout, text, tr("scan_folders.undo"), partial(_undo, key))
        decisions_group.setVisible(decisions_layout.count() > 0)
        scroll.setVisible(disks_layout.count() + decisions_layout.count() > 0)

    _populate_disks()
    _populate_decisions()
    folder_list.itemChanged.connect(lambda _item: _apply())
    buttons.rejected.connect(dlg.accept)
    lay.addWidget(buttons)

    dlg.exec()
    dlg.deleteLater()
    if dirty[0] and not getattr(win, "_closing_pending", False):
        win._refresh_games()


def _launcher_checkboxes(win: MainWindow, dlg: QDialog, game: StandaloneGame, steam_mode: bool = False) -> QWidget:
    """Desktop / app-menu launcher boxes, checked by what really exists; toggling creates or removes.

    steam_mode: the game opens from Steam, so a launcher can only be removed (left over from before).
    """
    box = QWidget()
    outer = QVBoxLayout(box)
    outer.setContentsMargins(0, 0, 0, 0)
    lay = QHBoxLayout()
    outer.addLayout(lay)
    if steam_mode:
        note = QLabel(feature_note("app_shortcuts", STEAM))
        note.setObjectName("MutedText")
        note.setWordWrap(True)
        outer.addWidget(note)
    try:
        found = find_game_launchers(game)
    except OSError:
        found = {"menu": [], "desktop": []}
    for where, label in (
        ("desktop", tr("configure.chk_desktop_launcher")),
        ("menu", tr("configure.chk_menu_launcher")),
    ):
        chk = WrapCheckBox(label)
        chk.setChecked(bool(found.get(where)))
        if steam_mode and not chk.isChecked():
            chk.setEnabled(False)

        def _toggled(checked: bool, w: str = where, c: QCheckBox = chk) -> None:
            try:
                set_game_launcher(game, w, checked)
            except (OSError, ValueError) as exc:
                PlainMessageBox.warning(dlg, __app_name__, tr("configure.launcher_failed", err=str(exc)))
                c.blockSignals(True)
                c.setChecked(not checked)
                c.blockSignals(False)
                return
            win.status_label.setText(
                tr("configure.launcher_created", name=game.name)
                if checked
                else tr("configure.launcher_removed", name=game.name)
            )

        chk.toggled.connect(_toggled)
        lay.addWidget(chk)
    lay.addStretch()
    return box


def _mode_switch_row(win: MainWindow, dlg: QDialog, game: StandaloneGame, label: QLabel, is_steam: bool) -> QWidget:
    """The game's mode and one button that moves it to the other mode (greyed out, with the
    reason, when this system does not offer that mode)."""
    target = STANDALONE if is_steam else STEAM
    box = QWidget()
    lay = QHBoxLayout(box)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.addWidget(label)
    btn = link_button(tr("mode.btn_switch_standalone") if is_steam else tr("mode.btn_switch_steam"))
    blocked = win.mode_env.mode_note(target)
    btn.setEnabled(not blocked and not win._steam_busy)
    btn.setToolTip(blocked or (tr("mode.desc_standalone") if is_steam else tr("mode.desc_steam")))
    btn.clicked.connect(lambda: win._switch_game_mode(game, target, on_done=dlg.accept))
    lay.addWidget(btn)
    lay.addStretch()
    return box


def open_configure_game_dialog(win: MainWindow) -> None:
    """The selected game's launch settings, then its prefix and tools, in one dialog."""
    from .launch_presets_dialog import (
        LaunchOptions,
        build_launch_options,
        launch_options_of,
        save_launch_options,
    )
    sel = win._selected_library_item()
    if not sel:
        return
    kind, obj = sel
    if _is_native_linux_game(kind, obj):
        name = obj.app_name if isinstance(obj, ShortcutEntry) else str(getattr(obj, "name", ""))
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("library.native_not_supported", name=name))
        return
    is_steam = kind == "steam" and isinstance(obj, ShortcutEntry)
    is_standalone = kind == "standalone" and isinstance(obj, StandaloneGame)
    is_external = kind == "external" and isinstance(obj, ExternalLauncherGame)
    managed_game = (
        win._managed_library_game(obj) if is_steam and isinstance(obj, ShortcutEntry) else None
    )
    sa_obj: StandaloneGame | None = obj if isinstance(obj, StandaloneGame) else managed_game
    if isinstance(obj, ShortcutEntry):
        title_name = sa_obj.name if sa_obj is not None else obj.app_name
        exe_str = str(sa_obj.exe_path) if sa_obj is not None else str(obj.exe)
        dir_str = str(sa_obj.game_dir) if sa_obj is not None else str(obj.start_dir)
    else:
        title_name = obj.name
        exe_str = str(obj.exe_path)
        dir_str = str(obj.game_dir)

    operation = {"migrating": False, "saving": False}
    dlg = _BusyGuardedDialog(_dialog_parent(win), lambda: any(operation.values()))
    dlg.setWindowTitle(tr("configure.title", name=title_name))
    from ..ui_cards import clamp_dialog_size

    clamp_dialog_size(dlg, 760, 760, dlg.parentWidget())  # wider than tall; scrolls at 640x480
    dlg_alive = _dialog_guard(dlg)
    root_lay = QVBoxLayout(dlg)

    scroll = QScrollArea(dlg)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QFrame.Shape.NoFrame)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    body = QWidget(scroll)
    body_layout = QVBoxLayout(body)
    scroll.setWidget(body)
    root_lay.addWidget(scroll, 1)

    def _group() -> tuple[QWidget, QVBoxLayout]:
        group = QWidget(body)
        layout = QVBoxLayout(group)
        layout.setContentsMargins(0, 0, 0, 0)
        return group, layout

    run_group, run_tab_lay = _group()
    tools_group, prefix_lay = _group()

    # Hero header: cover, H2 title, mode/size chips, muted one-line folder path + Open folder link.
    hero_widget = QWidget(body)
    hero_lay = QHBoxLayout(hero_widget)
    hero_lay.setContentsMargins(0, 0, 0, 4)
    hero_lay.setSpacing(16)
    lbl_cover = QLabel()
    lbl_cover.setFixedSize(88, 132)
    row_key = getattr(win, "_selected_row_key", lambda: None)() or ""
    cover_file = cover_path(kind, obj, win.paths, row_key)
    pix = QPixmap(str(cover_file)) if cover_file is not None else QPixmap()
    if pix.isNull():
        pix = _initials_tile(title_name)
    lbl_cover.setPixmap(rounded(pix, 88, 132))
    hero_lay.addWidget(lbl_cover, 0, Qt.AlignmentFlag.AlignTop)

    hero_info = QVBoxLayout()
    hero_info.setContentsMargins(0, 0, 0, 0)
    hero_info.setSpacing(6)
    hero_info.addWidget(kit_label(title_name, "H2", wrap=True))

    chips_row = QHBoxLayout()
    chips_row.setContentsMargins(0, 0, 0, 0)
    chips_row.setSpacing(6)
    if is_steam:
        mode_chip_text = tr("mode.steam")
    elif is_standalone:
        mode_chip_text = tr("mode.standalone")
    elif is_external and isinstance(obj, ExternalLauncherGame):
        mode_chip_text = tr("configure.via_launcher", launcher=obj.source.title())
    else:
        mode_chip_text = ""
    if mode_chip_text:
        chips_row.addWidget(chip(mode_chip_text, "info"))
    size_text = ""
    shortcuts_list = getattr(win, "shortcuts_list", None)
    if shortcuts_list is not None:
        cur_row = shortcuts_list.currentRow()
        if cur_row >= 0:
            size_item = shortcuts_list.item(cur_row, 5)
            if size_item is not None:
                cand = size_item.text().strip()
                if cand and cand != "-":
                    size_text = cand
    if size_text:
        chips_row.addWidget(chip(size_text, ""))
    chips_row.addStretch(1)
    hero_info.addLayout(chips_row)

    folder_row = QHBoxLayout()
    folder_row.setContentsMargins(0, 0, 0, 0)
    folder_row.setSpacing(8)
    lbl_dir = kit_label(dir_str, "MutedText")
    lbl_dir.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    lbl_dir.setToolTip(dir_str)
    btn_open_dir = link_button(tr("configure.btn_open_folder"))
    btn_open_dir.setEnabled(Path(dir_str).is_dir())
    btn_open_dir.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(dir_str)))
    folder_row.addWidget(lbl_dir, 1)
    folder_row.addWidget(btn_open_dir)
    hero_info.addLayout(folder_row)

    tech_parts: list[str] = []
    if shortcuts_list is not None and shortcuts_list.currentRow() >= 0:
        cur_row = shortcuts_list.currentRow()
        for col in (3, 4):
            it = shortcuts_list.item(cur_row, col)
            txt = it.text().strip() if it is not None else ""
            if txt and txt != "-":
                head = shortcuts_list.horizontalHeaderItem(col)
                tech_parts.append(f"{head.text()}: {txt}" if head is not None and head.text() else txt)
    if tech_parts:
        lbl_tech = kit_label(" · ".join(tech_parts), "MutedText")
        lbl_tech.setTextFormat(Qt.TextFormat.PlainText)
        lbl_tech.setWordWrap(True)
        hero_info.addWidget(lbl_tech)
    if exe_str:
        lbl_exe = kit_label(f"{tr('table.executable')}: {exe_str}", "MutedText")
        lbl_exe.setTextFormat(Qt.TextFormat.PlainText)
        lbl_exe.setWordWrap(True)
        lbl_exe.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        lbl_exe.setToolTip(exe_str)
        hero_info.addWidget(lbl_exe)
    hero_info.addStretch(1)
    hero_lay.addLayout(hero_info, 1)

    body_layout.addWidget(hero_widget)
    body_layout.addWidget(run_group)
    body_layout.addWidget(tools_group)
    body_layout.addStretch(1)

    def _with_button(label: QLabel, button: QPushButton) -> QWidget:
        box = QWidget()
        row = QHBoxLayout(box)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(label, 1)
        row.addWidget(button)
        return box

    # --- Card: How it runs (mode + switch, executable, Proton + rollback + umu, shortcuts) ---
    how_card, how_lay, _top = section_card(tr("configure.card_how_it_runs"))
    how_form = QFormLayout()
    how_lay.addLayout(how_form)
    lbl_exe = QLabel(exe_str)
    lbl_exe.setWordWrap(True)
    if is_steam or is_standalone:
        lbl_mode = chip(tr("mode.steam") if is_steam else tr("mode.standalone"), "info")
        lbl_mode.setToolTip(tr("mode.desc_steam") if is_steam else tr("mode.desc_standalone"))
        if sa_obj is None:
            how_form.addRow(tr("mode.label"), lbl_mode)
        else:
            how_form.addRow(tr("mode.label"), _mode_switch_row(win, dlg, sa_obj, lbl_mode, is_steam))
    elif is_external and isinstance(obj, ExternalLauncherGame):
        how_form.addRow(
            tr("mode.label"), chip(tr("configure.via_launcher", launcher=obj.source.title()), "info")
        )
    if sa_obj is not None:
        # One click switches the game to another executable found in its folder.
        exe_combo = QComboBox()
        exe_combo.setObjectName("gameExe")
        exe_combo.setToolTip(tr("configure.exe_switch_tooltip"))
        detected = scan_game_folder(sa_obj.game_dir)
        candidates = [sa_obj.exe_path, *(e for e in (detected.executables if detected else []) if e != sa_obj.exe_path)]
        for cand in candidates[:40]:
            try:
                label = str(cand.relative_to(sa_obj.game_dir))
            except ValueError:
                label = str(cand)
            exe_combo.addItem(label, str(cand))
        game_obj = sa_obj

        def _on_exe_activated(idx: int) -> None:
            new_exe = Path(str(exe_combo.itemData(idx)))
            if new_exe == game_obj.exe_path:
                return
            if win._steam_busy:
                exe_combo.setCurrentIndex(exe_combo.findData(str(game_obj.exe_path)))
                return
            try:
                updated = change_standalone_exe(game_obj.game_dir, new_exe)
            except (OSError, ValueError) as exc:
                PlainMessageBox.warning(dlg, __app_name__, tr("configure.exe_switch_failed", err=str(exc)))
                exe_combo.setCurrentIndex(exe_combo.findData(str(game_obj.exe_path)))
                return
            game_obj.exe_path = updated.exe_path
            shortcut_repair_queued = False
            if is_steam and isinstance(obj, ShortcutEntry) and win.paths is not None:
                win.enqueue_vdf_edit(
                    QueuedVdfEdit(
                        f"update_shortcut_paths:{win.paths.user_id}:{obj.appid_u32}",
                        "update_shortcut_paths",
                        obj.appid_u32,
                        obj.app_name,
                        {
                            "exe_path": str(updated.exe_path),
                            "start_dir": str(repaired_shortcut_start_dir(obj, updated)),
                            "expected_exe": obj.exe,
                            "user_id": win.paths.user_id,
                            "steam_root": str(win.paths.steam_root),
                            "allow_existing_old": True,
                        },
                    )
                )
                shortcut_repair_queued = True
            msg = tr("configure.exe_switched", name=new_exe.name)
            # Only ask to re-add to Steam when the shortcut is NOT already being repaired.
            if updated.meta.get("steam") and not shortcut_repair_queued:
                msg += " " + tr("configure.exe_switched_steam_note")
            win.status_label.setText(msg)
            win._refresh_shortcuts()

        exe_combo.activated.connect(_on_exe_activated)
        how_form.addRow(tr("configure.lbl_exe"), exe_combo)
    else:
        how_form.addRow(tr("configure.lbl_exe"), lbl_exe)

    # --- Proton + rollback + umu badge (in How it runs) ---
    lbl_cur_proton: QLabel | None = None
    lbl_umu_badge: QLabel | None = None
    proton_combo: QComboBox | None = None
    btn_previous_proton: QPushButton | None = None
    active_proton_ref: list[str] = [""]

    if is_steam or is_standalone:
        proton_combo = QComboBox(how_card)
        proton_combo.setObjectName("gameProton")
        proton_combo.addItem(tr("configure.loading"), "")
        proton_combo.setEnabled(False)
        if sa_obj is not None:
            btn_previous_proton = QPushButton(tr("configure.btn_previous_proton"))
            btn_previous_proton.setEnabled(False)
    else:
        lbl_cur_proton = QLabel(tr("configure.loading"), how_card)
    if sa_obj is not None:
        lbl_umu_badge = kit_label(tr("configure.loading"), "MutedText", wrap=True)

    proton_box = QWidget(how_card)
    proton_col = QVBoxLayout(proton_box)
    proton_col.setContentsMargins(0, 0, 0, 0)
    proton_col.setSpacing(4)
    proton_row = QHBoxLayout()
    proton_row.setContentsMargins(0, 0, 0, 0)
    proton_row.setSpacing(8)
    if proton_combo is not None:
        proton_row.addWidget(proton_combo, 1)
    elif lbl_cur_proton is not None:
        proton_row.addWidget(lbl_cur_proton, 1)
    if btn_previous_proton is not None:
        proton_row.addWidget(btn_previous_proton)
    proton_col.addLayout(proton_row)
    if lbl_umu_badge is not None:
        proton_col.addWidget(lbl_umu_badge)  # the umu id protonfixes uses for this game
    how_form.addRow(tr("configure.lbl_current_proton"), proton_box)

    if sa_obj is not None:
        how_form.addRow(tr("configure.lbl_launchers"), _launcher_checkboxes(win, dlg, sa_obj, steam_mode=is_steam))
    run_tab_lay.addWidget(how_card)

    launch_grid = action_grid()

    if sa_obj is not None:
        run_logs = game_run_logs(sa_obj)
    else:
        log_path = get_game_log_path(title_name)
        run_logs = [log_path] if log_path.is_file() else []
    btn_view_log = QPushButton(tr("configure.btn_view_log"))
    btn_view_log.setEnabled(bool(run_logs))

    def _read_tail(path: Path) -> str:
        try:
            with path.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                return fh.read().decode("utf-8", errors="replace")
        except OSError as exc:
            return str(exc)

    def _on_view_log() -> None:
        log_dlg = QDialog(dlg)
        log_dlg.setWindowTitle(tr("configure.log_title", name=title_name))
        log_dlg.resize(700, 480)
        log_lay = QVBoxLayout(log_dlg)
        run_combo = QComboBox()
        for i, path in enumerate(run_logs):
            label = tr("configure.log_run_last") if i == 0 else tr("configure.log_run_older", n=i)
            run_combo.addItem(label, str(path))
        viewer = QPlainTextEdit()
        viewer.setReadOnly(True)

        def _show_run(_idx: int = 0) -> None:
            viewer.setPlainText(_read_tail(Path(str(run_combo.currentData()))))

        run_combo.currentIndexChanged.connect(_show_run)
        _show_run()
        log_lay.addWidget(run_combo)
        log_lay.addWidget(viewer, 1)
        btn_folder = QPushButton(tr("configure.btn_open_log_folder"))
        btn_folder.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(str(run_combo.currentData())).parent)))
        )
        close_btn = QPushButton(tr("configure.btn_close"))
        close_btn.clicked.connect(log_dlg.accept)
        log_lay.addLayout(dialog_footer(close_btn, left=(btn_folder,)))
        log_dlg.exec()

    btn_view_log.clicked.connect(_on_view_log)
    action_row(launch_grid, 2, btn_view_log, tr("configure.view_log_hint"))


    def _more(parent: QWidget, layout: QVBoxLayout, editor: LaunchOptions) -> None:
        from ..ui_recommendations import add_game_recommendations

        del editor  # the suggestions read the game's files, not the options being edited
        game_dir = sa_obj.game_dir if sa_obj is not None else Path(dir_str.strip('"'))
        exe = sa_obj.exe_path if sa_obj is not None else Path(exe_str.strip('"'))
        add_game_recommendations(win, parent, layout, exe, game_dir)

    def pending_steam_edit(op: str) -> QueuedVdfEdit | None:
        if not isinstance(obj, ShortcutEntry) or win.paths is None:
            return None
        return next((
            edit for edit in win._vdf_queue.list_pending()
            if edit.op == op and edit.appid_u32 == obj.appid_u32
            and edit.payload.get("user_id") == win.paths.user_id
            and edit.payload.get("steam_root") == str(win.paths.steam_root)
        ), None)

    policy_game_dir = sa_obj.game_dir if sa_obj is not None else None
    original_save_policy = get_game_save_policy(
        game_dir=policy_game_dir, game_name=title_name, settings=win.settings,
    )

    saves_card, saves_lay, _top = section_card(tr("configure.card_saves"))
    saves_form = QFormLayout()
    snap_row = QHBoxLayout()
    snap_mode_combo = QComboBox()
    snap_mode_combo.setObjectName("gameSnapshotMode")
    snap_mode_combo.addItem(tr("configure.snap_default"), "default")
    snap_mode_combo.addItem(tr("configure.snap_off"), "off")
    snap_mode_combo.addItem(tr("configure.snap_keep_n"), "keep")
    snap_keep_spin = QSpinBox()
    snap_keep_spin.setObjectName("gameSnapshotKeep")
    snap_keep_spin.setRange(SNAPSHOT_KEEP_MIN, SNAPSHOT_KEEP_MAX)
    snap_keep_spin.setValue(original_save_policy.snapshot_keep or 3)
    mode_idx = snap_mode_combo.findData(original_save_policy.snapshot_mode)
    snap_mode_combo.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)
    snap_keep_spin.setEnabled(snap_mode_combo.currentData() == "keep")
    snap_row.addWidget(snap_mode_combo, 1)
    snap_row.addWidget(snap_keep_spin)
    saves_form.addRow(tr("configure.lbl_snapshots"), snap_row)
    saves_lay.addLayout(saves_form)
    saves_lay.addWidget(note_label(tr("configure.snap_hint")))
    chk_sync_excluded = WrapCheckBox(tr("configure.sync_excluded"))
    chk_sync_excluded.setObjectName("gameSyncExcluded")
    chk_sync_excluded.setChecked(original_save_policy.sync_excluded)
    saves_lay.addWidget(chk_sync_excluded)
    saves_lay.addWidget(note_label(tr("configure.sync_excluded_hint")))

    editor: LaunchOptions | None = None
    original_opts = launch_options_of(obj)
    queued_opts = pending_steam_edit("set_launch_options")
    if queued_opts is not None:
        opts = str(queued_opts.payload.get("launch_options") or "")
        original_opts = opts, str(parse_presets(opts).get("winedll") or "")
    editor = build_launch_options(
        win, dlg, kind, *original_opts, game_obj=obj,
        proton_control=None,
        extra_options=saves_card, more=_more,
    )
    run_tab_lay.addWidget(editor.widget)
    editor.widget.setEnabled(not is_steam or win.paths is not None)
    original_opts = editor.values()

    def _proton_changed() -> bool:
        return bool(proton_combo is not None and proton_combo.isEnabled()
                    and proton_combo.currentData() != active_proton_ref[0])

    def _current_save_policy() -> GameSavePolicy:
        mode = str(snap_mode_combo.currentData() or "default")
        keep_val = int(snap_keep_spin.value()) if mode == "keep" else None
        return GameSavePolicy(
            snapshot_mode=mode,
            snapshot_keep=keep_val,
            sync_excluded=chk_sync_excluded.isChecked(),
        )

    def _save_policy_changed() -> bool:
        return _current_save_policy() != original_save_policy

    def _update_apply() -> None:
        btn_apply.setEnabled(
            not operation["saving"] and not win._steam_busy
            and (
                bool(editor is not None and editor.values() != original_opts)
                or _proton_changed()
                or _save_policy_changed()
            )
        )

    def _on_snap_mode_changed() -> None:
        snap_keep_spin.setEnabled(snap_mode_combo.currentData() == "keep")
        _update_apply()

    snap_mode_combo.currentIndexChanged.connect(_on_snap_mode_changed)
    snap_keep_spin.valueChanged.connect(_update_apply)
    chk_sync_excluded.toggled.connect(_update_apply)

    def _set_saving(saving: bool) -> None:
        operation["saving"] = saving
        run_group.setEnabled(not saving)
        saves_card.setEnabled(not saving)
        btn_close.setEnabled(not saving)
        if not saving:
            _update_apply()
        else:
            btn_apply.setEnabled(False)

    def draft_options() -> tuple[str, str] | None:
        if editor is None:
            return None
        values = editor.values()
        return values if values != original_opts else None

    def record_saved(values: tuple[str, str]) -> None:
        nonlocal obj, original_opts
        if isinstance(obj, ShortcutEntry):
            obj = replace(obj, launch_options=values[0])
        original_opts = values

    def _commit_save_policy() -> None:
        nonlocal original_save_policy
        if not _save_policy_changed():
            return
        new_pol = _current_save_policy()
        set_game_save_policy(
            new_pol, game_dir=policy_game_dir, game_name=title_name, settings=win.settings,
        )
        if sa_obj is not None:
            from ..save_sync import serialize_game_save_policy

            serialized = serialize_game_save_policy(new_pol)
            if serialized:
                sa_obj.meta["saves"] = serialized
            else:
                sa_obj.meta.pop("saves", None)
        original_save_policy = new_pol

    def _save_options() -> None:
        draft = draft_options()
        try:
            _commit_save_policy()
        except Exception as exc:
            PlainMessageBox.critical(dlg, __app_name__, tr("saves.error", err=str(exc)))
            _set_saving(False)
            return
        if draft is None:
            _show_saved(tr("configure.saves_saved"))
            _set_saving(False)
            return

        def saved(_: str) -> None:
            if dlg_alive():
                record_saved(draft)
                _show_saved(win.status_label.text())
                _set_saving(False)

        save_launch_options(
            win, (kind, obj), *draft, parent=dlg, on_saved=saved,
            on_failed=lambda: _set_saving(False) if dlg_alive() else None,
        )

    pfx_label: QLabel | None = None
    win32_warn: QLabel | None = None
    btn_wt: QPushButton | None = None
    btn_open_pfx: QPushButton | None = None
    lbl_compat_storage: QLabel | None = None
    btn_compat_migrate: QPushButton | None = None
    compat_state_ref: dict[str, object] = {"state": "missing", "targets": []}
    resolved_pfx_ref: list[Path | None] = [None]
    pfx_card, pfx_card_lay, _top = section_card(tr("configure.card_prefix"), tr("configure.card_prefix_hint"))
    pfx_label = QLabel(tr("configure.loading"))
    pfx_label.setWordWrap(True)
    btn_open_pfx = link_button(tr("configure.btn_open_folder"))
    btn_open_pfx.setEnabled(False)
    btn_open_pfx.clicked.connect(
        lambda: resolved_pfx_ref[0] is not None
        and QDesktopServices.openUrl(QUrl.fromLocalFile(str(resolved_pfx_ref[0])))
    )
    pfx_form = QFormLayout()
    pfx_form.addRow(tr("configure.lbl_prefix_path"), _with_button(pfx_label, btn_open_pfx))
    if is_steam and win.paths and isinstance(obj, ShortcutEntry) and managed_game is None:
        lbl_compat_storage = QLabel(tr("configure.loading"))
        lbl_compat_storage.setWordWrap(True)
        btn_compat_migrate = QPushButton(tr("configure.btn_compat_migrate"))
        btn_compat_migrate.setEnabled(False)
        pfx_form.addRow(tr("configure.lbl_compat_storage"), _with_button(lbl_compat_storage, btn_compat_migrate))
    pfx_card_lay.addLayout(pfx_form)
    win32_warn = note_label(kind="WarningText")
    win32_warn.setVisible(False)
    pfx_card_lay.addWidget(win32_warn)

    tools_card, tools_lay, _top = section_card(tr("configure.card_tools"))
    btn_wt = QPushButton(tr("library.btn_winetricks"))
    btn_wt.setEnabled((is_steam and bool(win.paths)) or is_standalone)
    btn_wt.clicked.connect(lambda: win._open_winetricks_dialog(kind, obj))

    btn_run_exe = QPushButton(tr("library.btn_run_exe_in_prefix"))
    btn_run_exe.setEnabled((is_steam and bool(win.paths)) or is_standalone)
    btn_run_exe.clicked.connect(lambda: win._run_exe_in_prefix_dialog(kind, obj))
    btn_apply_patch = QPushButton(tr("configure.btn_apply_patch"))
    btn_apply_patch.setEnabled((is_steam and bool(win.paths)) or is_standalone)
    btn_apply_patch.clicked.connect(
        lambda: __import__(
            "home2play.ui_dialogs.prefix_tools_dialogs", fromlist=["apply_game_patch_dialog"]
        ).apply_game_patch_dialog(win, kind, obj)
    )
    tools_grid = action_grid()
    action_row(tools_grid, 0, btn_wt, tr("configure.winetricks_hint"))
    action_row(tools_grid, 1, btn_run_exe, tr("configure.run_exe_hint"))
    action_row(tools_grid, 2, btn_apply_patch, tr("configure.apply_patch_hint"))
    tools_lay.addLayout(tools_grid)
    tools_lay.addLayout(launch_grid)  # commands around the game and its last log

    prefix_collapsible = Collapsible(tr("configure.section_prefix_tools"))
    prefix_collapsible.setObjectName("prefixToolsCollapsible")
    prefix_collapsible.body_layout.addWidget(pfx_card)
    prefix_collapsible.body_layout.addWidget(tools_card)
    prefix_lay.addWidget(prefix_collapsible)

    prefix_lay.addStretch()

    paths_snap = win.paths

    class _ConfigureLoadWorker(QThread):
        read_only = True
        ready = Signal(str, object, bool, bool, str, str, object, list, str)

        def __init__(self, pending_proton: str | None) -> None:
            super().__init__()
            self.pending_proton = pending_proton  # read on the GUI thread, which owns the queue

        def run(self) -> None:
            raw_proton = ""
            tools: list[tuple[str, str]] = []
            seen_ids: set[str] = set()
            proton_text = tr("proton.default_label")
            resolved_pfx: Path | None = None
            win32_flag = False
            pfx_exists = False
            umu_text = ""
            compat_state = "missing"
            compat_targets: list[Path] = []
            try:
                if isinstance(obj, ShortcutEntry) and is_steam and paths_snap:
                    raw_proton = get_shortcut_proton(paths_snap.config_vdf, obj.appid_u32)
                    if self.pending_proton is not None:
                        raw_proton = self.pending_proton
                    proton_text = raw_proton or tr("proton.default_label")
                    tools.append((STEAM_DEFAULT_PROTON_ID, tr("proton.default_label")))
                    seen_ids.add(STEAM_DEFAULT_PROTON_ID)
                    for tid, disp in list_installed_protons(paths_snap.steam_root):
                        if tid not in seen_ids:
                            seen_ids.add(tid)
                            tools.append((tid, disp))
                    if raw_proton and raw_proton not in seen_ids:
                        tools.insert(1, (raw_proton, raw_proton))
                    raw_proton = raw_proton or STEAM_DEFAULT_PROTON_ID
                elif isinstance(obj, StandaloneGame) and is_standalone:
                    newest = newest_default_proton()
                    raw_proton = obj.proton_name or DEFAULT_PROTON_ID
                    proton_text = obj.proton_name or tr("proton.default_label")
                    tools.append((
                        DEFAULT_PROTON_ID,
                        tr("proton.default_newest", name=newest.name if newest else "UMU-Proton"),
                    ))
                    seen_ids.add(DEFAULT_PROTON_ID)
                    for ct in list_installed_compat_tools():
                        if ct.tool_id not in seen_ids:
                            seen_ids.add(ct.tool_id)
                            tools.append((ct.tool_id, ct.folder_name or ct.tool_id))
                    if paths_snap:
                        for tid, disp in list_installed_protons(paths_snap.steam_root):
                            if tid not in seen_ids:
                                seen_ids.add(tid)
                                tools.append((tid, disp))
                    if raw_proton and raw_proton not in seen_ids:
                        tools.insert(0, (raw_proton, raw_proton))
                else:
                    proton_text = (obj.runtime or obj.runner) if isinstance(obj, ExternalLauncherGame) else ""
                    proton_text = proton_text or tr("proton.default_label")

                try:
                    resolved_pfx, _ = resolve_game_prefix(kind, obj, paths_snap)
                except Exception:
                    resolved_pfx = getattr(obj, "prefix_dir", None)
                win32_flag = resolved_pfx is not None and is_win32_prefix(resolved_pfx)
                pfx_exists = resolved_pfx is not None and resolved_pfx.is_dir()

                if sa_obj is not None:
                    game_id = f"umu-{sa_obj.steam_appid}" if sa_obj.steam_appid else "umu-default"
                    st_umu = get_umu_protonfix_status(game_id)
                    if st_umu.get("has_protonfix"):
                        umu_text = tr(
                            "configure.umu_protonfix_active",
                            game_id=str(st_umu.get("umu_id") or game_id),
                        )
                    elif st_umu.get("found"):
                        umu_text = tr(
                            "configure.umu_db_found",
                            game_id=str(st_umu.get("umu_id") or game_id),
                        )
                    else:
                        umu_text = tr("configure.umu_default", game_id=game_id)

                if isinstance(obj, ShortcutEntry) and is_steam and paths_snap and managed_game is None:
                    compat_state, _ = get_compatdata_migration_state(paths_snap, obj.appid_u32)
                    compat_targets = list_microsd_compatdata_targets(steam_root=paths_snap.steam_root)
            except Exception:
                pass

            self.ready.emit(
                proton_text,
                resolved_pfx,
                win32_flag,
                pfx_exists,
                umu_text,
                compat_state,
                compat_targets,
                tools,
                raw_proton,
            )

    def _apply_loaded(
        proton_text: str,
        resolved_pfx: Path | None,
        win32_flag: bool,
        pfx_exists: bool,
        umu_text: str,
        compat_state: str,
        compat_targets: list[Path],
        tools: list[tuple[str, str]],
        raw_proton: str,
    ) -> None:
        if not dlg_alive() or win._closing_pending:
            return
        active_proton_ref[0] = raw_proton
        if lbl_cur_proton is not None:
            lbl_cur_proton.setText(proton_text)
        if proton_combo is not None:
            proton_combo.blockSignals(True)
            proton_combo.clear()
            for tid, disp in tools:
                proton_combo.addItem(disp, tid)
            cur_idx = proton_combo.findData(raw_proton)
            if cur_idx >= 0:
                proton_combo.setCurrentIndex(cur_idx)
            proton_combo.blockSignals(False)
            has_real_tools = len(tools) > 1 or any(
                tid not in ("", STEAM_DEFAULT_PROTON_ID, DEFAULT_PROTON_ID) for tid, _ in tools
            )
            proton_combo.setEnabled(
                has_real_tools
                and not win32_flag
                and ((is_steam and bool(win.paths)) or is_standalone)
            )
        if editor is not None:
            editor.refresh_recommendations()
        _update_apply()
        if btn_previous_proton is not None and sa_obj is not None:
            previous = previous_proton_name(sa_obj)
            btn_previous_proton.setEnabled(bool(previous) and not win32_flag)
            btn_previous_proton.setToolTip(
                tr("configure.previous_proton_tip", name=previous) if previous else ""
            )
        if lbl_umu_badge is not None:
            lbl_umu_badge.setText(umu_text or "-")
        if pfx_label is not None:
            pfx_label.setText(str(resolved_pfx) if resolved_pfx else "-")
        if win32_warn is not None:
            if win32_flag and resolved_pfx is not None:
                win32_warn.setText(tr("prefix.win32_unsupported", path=str(resolved_pfx)))
                win32_warn.setVisible(True)
            else:
                win32_warn.setVisible(False)
        if btn_wt is not None:
            btn_wt.setEnabled((is_steam and bool(win.paths)) or is_standalone or pfx_exists)
        resolved_pfx_ref[0] = resolved_pfx
        if btn_open_pfx is not None:
            btn_open_pfx.setEnabled(pfx_exists)

        compat_state_ref["state"] = compat_state
        compat_state_ref["targets"] = compat_targets
        if lbl_compat_storage is not None:
            state_labels = {
                "local": tr("configure.compat_state_local"),
                "microsd": tr("configure.compat_state_microsd"),
                "broken_symlink": tr("configure.compat_state_broken_symlink"),
                "symlink": tr("configure.compat_state_symlink"),
                "missing": tr("configure.compat_state_missing"),
            }
            lbl_compat_storage.setText(
                state_labels.get(compat_state, tr("configure.compat_state_missing"))
            )
        if btn_compat_migrate is not None:
            if compat_state in ("microsd", "symlink"):
                btn_compat_migrate.setText(tr("configure.btn_compat_restore"))
                btn_compat_migrate.setEnabled(True)
            elif compat_state == "local":
                btn_compat_migrate.setText(tr("configure.btn_compat_migrate"))
                btn_compat_migrate.setEnabled(bool(compat_targets))
            else:
                btn_compat_migrate.setText(tr("configure.btn_compat_migrate"))
                btn_compat_migrate.setEnabled(False)

    def _start_config_loader() -> None:
        pending = pending_steam_edit("set_proton")
        loader = _ConfigureLoadWorker(
            str(pending.payload.get("tool_name") or "") if pending is not None else None
        )
        win._track_worker(loader)
        loader.ready.connect(_apply_loaded)
        loader.start()

    if proton_combo is not None:

        def _set_proton_controls_enabled(enabled: bool) -> None:
            if not dlg_alive():
                return
            proton_combo.setEnabled(enabled)
            if btn_previous_proton is not None:
                btn_previous_proton.setEnabled(enabled)

        def _on_proton_combo_activated(
            idx: int, use_previous: bool = False, after_saved: Callable[[], None] | None = None,
        ) -> None:
            tool_id = "" if use_previous else str(proton_combo.itemData(idx) or "")
            if use_previous and sa_obj is not None:
                tool_id = previous_proton_name(sa_obj)
            if not tool_id or tool_id == active_proton_ref[0]:
                if after_saved is not None:
                    after_saved()
                return
            auto_snap_enabled = win._is_auto_snapshot_enabled()
            draft = draft_options() if after_saved is not None else None

            if is_standalone and isinstance(obj, StandaloneGame):
                sa = obj
                _set_proton_controls_enabled(False)

                def _do_sa() -> StandaloneGame:
                    win._auto_snapshot_if_enabled(
                        sa.prefix_dir,
                        sa.name,
                        "proton-change",
                        "proton",
                        enabled=auto_snap_enabled,
                        game_dir=sa.game_dir,
                        steam_appid=sa.steam_appid,
                    )
                    return (
                        use_previous_proton(sa.game_dir)
                        if use_previous
                        else set_game_proton(sa.game_dir, "" if tool_id == DEFAULT_PROTON_ID else tool_id,
                                             launch_settings=draft)
                    )

                worker = SteamOpWorker(_do_sa, need_steam_closed=False)
                win._track_worker(worker)
                worker.status.connect(win.status_label.setText)

                def _sa_ok(res: object) -> None:
                    if isinstance(res, StandaloneGame):
                        sa.proton_name = res.proton_name
                        sa.meta = res.meta
                        sa.launch_options = res.launch_options
                        sa.winedlloverrides = res.winedlloverrides
                    active_proton_ref[0] = sa.proton_name or DEFAULT_PROTON_ID
                    win._refresh_shortcuts()
                    msg = tr(
                        "proton.updated_standalone",
                        name=sa.name,
                        tool=sa.proton_name or tr("proton.default_label"),
                    )
                    win.status_label.setText(msg)
                    if dlg_alive():
                        _set_proton_controls_enabled(True)
                        _start_config_loader()
                        _show_saved(msg)
                        if draft is not None:
                            record_saved(draft)
                        if after_saved is not None:
                            after_saved()

                def _sa_err(err: str) -> None:
                    if dlg_alive():
                        _set_proton_controls_enabled(True)
                        _start_config_loader()
                        _set_saving(False)
                        PlainMessageBox.critical(dlg, __app_name__, tr("proton.error", err=err))

                worker.finished_ok.connect(_sa_ok)
                worker.failed.connect(_sa_err)
                worker.start()
                return

            if is_steam and isinstance(obj, ShortcutEntry) and paths_snap is not None:
                entry = obj
                paths_local_p = paths_snap
                pfx_dir = paths_local_p.compatdata_dir / str(entry.appid_u32) / "pfx"
                target_steam_tool = "" if tool_id == STEAM_DEFAULT_PROTON_ID else tool_id
                display_tool = target_steam_tool or tr("proton.default_label")
                _set_proton_controls_enabled(False)

                def _proceed_steam_proton() -> None:
                    if not dlg_alive() or win._closing_pending:
                        return

                    queued = win.should_queue_vdf_edits()  # Gaming Mode: save it for when Steam closes
                    queued_edit_id = f"set_proton:{entry.appid_u32}"
                    combined = None if queued else draft
                    # Queue first: when the edit cannot be saved nothing else changes (the manifest
                    # keeps its Proton too); enqueue_vdf_edit already told the user why.
                    if queued and not win.enqueue_vdf_edit(
                        QueuedVdfEdit(
                            queued_edit_id, "set_proton", entry.appid_u32, entry.app_name,
                            {"tool_name": target_steam_tool},
                        ),
                        trigger_watch=False,
                    ):
                        _set_proton_controls_enabled(True)
                        _set_saving(False)
                        return
                    win._begin_busy()

                    def _do_steam() -> StandaloneGame | None:
                        win._auto_snapshot_if_enabled(
                            pfx_dir,
                            entry.app_name,
                            "proton-change",
                            "proton",
                            enabled=auto_snap_enabled,
                            game_dir=managed_game.game_dir if managed_game is not None else None,
                        )
                        before = get_shortcut_proton(paths_local_p.config_vdf, entry.appid_u32)
                        original_vdf_opts: str | None = None
                        if combined is not None:
                            shortcuts = load_shortcuts(paths_local_p.shortcuts_vdf, strict=True)
                            current = next((item for item in shortcuts if item.appid_u32 == entry.appid_u32), None)
                            if current is None:
                                raise RuntimeError(tr("add.steam_missing"))
                            original_vdf_opts = current.launch_options
                        if not queued:
                            if target_steam_tool:
                                set_shortcut_proton(paths_local_p.config_vdf, entry.appid_u32, target_steam_tool)
                            else:
                                remove_compat_tool(paths_local_p.config_vdf, entry.appid_u32)
                        options_written = False
                        try:
                            if combined is not None:
                                if not update_shortcut_launch_options(paths_local_p, entry.appid_u32, combined[0]):
                                    raise RuntimeError(tr("add.steam_missing"))
                                options_written = True
                            if managed_game is None:
                                return None
                            if use_previous:
                                return use_previous_proton(managed_game.game_dir, previous_tool=before)
                            return set_game_proton(
                                managed_game.game_dir, target_steam_tool, previous_tool=before,
                                launch_settings=combined,
                            )
                        except Exception:
                            if not queued:
                                if before:
                                    set_shortcut_proton(paths_local_p.config_vdf, entry.appid_u32, before)
                                else:
                                    remove_compat_tool(paths_local_p.config_vdf, entry.appid_u32)
                            if options_written and original_vdf_opts is not None:
                                update_shortcut_launch_options(paths_local_p, entry.appid_u32, original_vdf_opts)
                            raise

                    worker = SteamOpWorker(_do_steam, need_steam_closed=not queued)
                    win._track_worker(worker)
                    worker.status.connect(win.status_label.setText)

                    def _st_ok(res: object) -> None:
                        win._end_busy()
                        if managed_game is not None and isinstance(res, StandaloneGame):
                            managed_game.proton_name = res.proton_name
                            managed_game.meta = res.meta
                            managed_game.launch_options = res.launch_options
                            managed_game.winedlloverrides = res.winedlloverrides
                        active_proton_ref[0] = tool_id
                        msg = tr("proton.updated", name=entry.app_name, tool=display_tool)
                        if queued:
                            msg = tr("vdf_queue.enqueued", name=entry.app_name)
                            win._vdf_watch_tick()
                        win._refresh_shortcuts()
                        win.status_label.setText(msg)
                        if dlg_alive():
                            _set_proton_controls_enabled(True)
                            _start_config_loader()
                            _show_saved(msg)
                            if combined is not None:
                                record_saved(combined)
                            if after_saved is not None:
                                after_saved()

                    def _st_err(err: str) -> None:
                        win._end_busy()
                        if queued:  # the game's own setting failed: do not change Steam's alone
                            try:
                                win._vdf_queue.remove(queued_edit_id)
                            except OSError as exc:
                                logging.warning("Could not take back the queued Proton change: %s", exc)
                            win._update_vdf_queue_banner()
                        if dlg_alive():
                            _set_proton_controls_enabled(True)
                            _start_config_loader()
                            _set_saving(False)
                        if not win._closing_pending:
                            PlainMessageBox.critical(
                                dlg if dlg_alive() else win, __app_name__, tr("proton.error", err=err),
                            )

                    worker.finished_ok.connect(_st_ok)
                    worker.failed.connect(_st_err)
                    worker.start()

                def _cancel_steam_proton() -> None:
                    if dlg_alive():
                        _set_proton_controls_enabled(True)
                        _start_config_loader()
                        _set_saving(False)

                win._confirm_close_steam_async(
                    _proceed_steam_proton,
                    on_cancelled=_cancel_steam_proton,
                    parent=dlg,
                    alive_fn=dlg_alive,
                )

        def _proton_draft_changed() -> None:
            if editor is not None:
                editor.refresh_recommendations()
            _update_apply()

        proton_combo.currentIndexChanged.connect(_proton_draft_changed)
        if btn_previous_proton is not None:
            def _apply_previous_proton() -> None:
                _set_saving(True)
                _on_proton_combo_activated(
                    proton_combo.currentIndex(),
                    use_previous=True,
                    after_saved=lambda: _set_saving(False),
                )

            btn_previous_proton.clicked.connect(_apply_previous_proton)

    if btn_compat_migrate is not None and isinstance(obj, ShortcutEntry) and paths_snap is not None:
        paths_local = paths_snap
        appid = obj.appid_u32

        def _on_compat_migrate_clicked() -> None:
            st_now = str(compat_state_ref.get("state") or "missing")
            raw_targets = compat_state_ref.get("targets")
            targets_now: list[Path] = (
                [p for p in raw_targets if isinstance(p, Path)]
                if isinstance(raw_targets, list)
                else []
            )
            if st_now in ("microsd", "symlink"):
                if not ask_yes_no(dlg, tr("configure.compat_restore_confirm", name=title_name)):
                    return
                op_mode = "restore"
                chosen_target: Path | None = None
            elif st_now == "local" and targets_now:
                if len(targets_now) == 1:
                    chosen_target = targets_now[0]
                else:
                    items = [str(p) for p in targets_now]
                    picked, ok = QInputDialog.getItem(
                        dlg,
                        __app_name__,
                        tr("configure.compat_pick_target"),
                        items,
                        0,
                        False,
                    )
                    if not ok or not picked:
                        return
                    chosen_target = Path(picked)
                if not ask_yes_no(
                    dlg,
                    tr("configure.compat_migrate_confirm", name=title_name, target=str(chosen_target)),
                ):
                    return
                op_mode = "migrate"
            else:
                return

            if _is_wine_game_running():
                PlainMessageBox.warning(dlg, __app_name__, tr("cleanup.wine_running"))
                return
            operation["migrating"] = True
            btn_compat_migrate.setEnabled(False)
            btn_close.setEnabled(False)
            win._begin_busy()

            class _CompatMigrateWorker(QThread):
                finished_ok = Signal(str)
                failed = Signal(str)

                def run(self) -> None:
                    try:
                        if _is_wine_game_running():
                            raise RuntimeError(tr("cleanup.wine_running"))
                        if op_mode == "restore":
                            restore_compatdata_from_microsd(paths_local, appid)
                            self.finished_ok.emit(tr("configure.compat_restored", name=title_name))
                        elif chosen_target is not None:
                            migrate_compatdata_to_microsd(paths_local, appid, chosen_target)
                            self.finished_ok.emit(tr("configure.compat_migrated", name=title_name))
                    except Exception as exc:
                        self.failed.emit(_format_worker_error(exc))

            cm_worker = _CompatMigrateWorker()
            win._track_worker(cm_worker)

            def _cm_ok(msg: str) -> None:
                operation["migrating"] = False
                win._end_busy()
                if dlg_alive():
                    btn_close.setEnabled(True)
                win.status_label.setText(msg)
                if dlg_alive():
                    _start_config_loader()
                    PlainMessageBox.information(dlg, __app_name__, msg)

            def _cm_err(err: str) -> None:
                operation["migrating"] = False
                win._end_busy()
                if dlg_alive():
                    btn_close.setEnabled(True)
                if dlg_alive():
                    _start_config_loader()
                if not win._closing_pending:
                    PlainMessageBox.critical(dlg if dlg_alive() else win, __app_name__, err)

            cm_worker.finished_ok.connect(_cm_ok)
            cm_worker.failed.connect(_cm_err)
            cm_worker.start()

        btn_compat_migrate.clicked.connect(_on_compat_migrate_clicked)

    _start_config_loader()

    btn_close = QPushButton(tr("configure.btn_close"))
    btn_close.clicked.connect(dlg.accept)
    btn_apply = QPushButton(tr("rec.apply"))
    btn_apply.setObjectName("primaryBtn")
    btn_apply.setEnabled(False)
    save_status = note_label(tr("add.steam_unavailable") if is_steam and win.paths is None else "")
    save_status.setVisible(bool(save_status.text()))
    root_lay.addWidget(save_status)

    def _show_saved(message: str) -> None:
        save_status.setText(message)
        save_status.show()

    def apply() -> None:
        if win._steam_busy or operation["saving"]:
            return
        change_proton = _proton_changed()
        _set_saving(True)
        if change_proton and proton_combo is not None:
            _on_proton_combo_activated(proton_combo.currentIndex(), after_saved=_save_options)
        else:
            _save_options()

    btn_apply.clicked.connect(apply)
    if editor is not None:
        editor.raw.textChanged.connect(_update_apply)
        editor.dll.textChanged.connect(_update_apply)
    root_lay.addLayout(dialog_footer(btn_apply, btn_close))

    dlg.exec()
    dlg.deleteLater()
