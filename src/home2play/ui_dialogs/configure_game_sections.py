"""Modular UI sections and typed state models for ConfigureGameDialog."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices, QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__
from ..i18n import tr
from ..launcher_scan import ExternalLauncherGame
from ..modes import STANDALONE, STEAM, feature_note
from ..save_sync import SNAPSHOT_KEEP_MAX, SNAPSHOT_KEEP_MIN, GameSavePolicy
from ..standalone import StandaloneGame, find_game_launchers, game_run_logs, set_game_launcher
from ..steam_vdf import ShortcutEntry
from ..ui_cards import (
    PlainMessageBox,
    action_grid,
    action_row,
    dialog_footer,
    get_game_log_path,
    note_label,
    section_card,
)
from ..ui_kit import Collapsible, WrapCheckBox, chip, link_button, rounded
from ..ui_kit import label as kit_label
from ..ui_library_grid import _initials_tile, cover_path

if TYPE_CHECKING:
    from ..ui import MainWindow


@dataclass(frozen=True)
class ConfigureLoadResult:
    proton_text: str
    resolved_pfx: Path | None
    win32_flag: bool
    pfx_exists: bool
    umu_text: str
    compat_state: str
    compat_targets: tuple[Path, ...]
    tools: tuple[tuple[str, str], ...]
    raw_proton: str
    detected_exes: tuple[Path, ...] = ()


@dataclass
class ConfigureDialogState:
    migrating: bool = False
    saving: bool = False
    active_proton: str = ""
    resolved_pfx: Path | None = None
    compat_state: str = "missing"
    compat_targets: list[Path] = field(default_factory=list)
    original_opts: tuple[str, str] = ("", "")
    original_save_policy: GameSavePolicy = field(default_factory=GameSavePolicy)

    @property
    def is_busy(self) -> bool:
        return self.migrating or self.saving


@dataclass
class SavesPolicySection:
    card: QWidget
    snap_mode_combo: QComboBox
    snap_keep_spin: QSpinBox
    chk_sync_excluded: QCheckBox

    def current_policy(self) -> GameSavePolicy:
        mode = str(self.snap_mode_combo.currentData() or "default")
        keep_val = int(self.snap_keep_spin.value()) if mode == "keep" else None
        return GameSavePolicy(
            snapshot_mode=mode,
            snapshot_keep=keep_val,
            sync_excluded=self.chk_sync_excluded.isChecked(),
        )


@dataclass
class PrefixToolsSection:
    collapsible: Collapsible
    pfx_label: QLabel
    btn_open_pfx: QPushButton
    win32_warn: QLabel
    btn_wt: QPushButton
    lbl_compat_storage: QLabel | None
    btn_compat_migrate: QPushButton | None
    btn_view_log: QPushButton


def read_log_tail(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 65536))
            return fh.read().decode("utf-8", errors="replace")
    except OSError as exc:
        return str(exc)


def with_button(label: QLabel, button: QPushButton) -> QWidget:
    box = QWidget()
    row = QHBoxLayout(box)
    row.setContentsMargins(0, 0, 0, 0)
    row.addWidget(label, 1)
    row.addWidget(button)
    return box


def launcher_checkboxes(win: MainWindow, dlg: QDialog, game: StandaloneGame, steam_mode: bool = False) -> QWidget:
    """Desktop / app-menu launcher boxes, checked by what really exists; toggling creates or removes."""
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


def mode_switch_row(win: MainWindow, dlg: QDialog, game: StandaloneGame, label: QLabel, is_steam: bool) -> QWidget:
    """The game's mode and one button that moves it to the other mode."""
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


def build_hero_header(
    win: MainWindow,
    parent: QWidget,
    *,
    kind: str,
    obj: ShortcutEntry | StandaloneGame | ExternalLauncherGame,
    title_name: str,
    exe_str: str,
    dir_str: str,
    is_steam: bool,
    is_standalone: bool,
    is_external: bool,
) -> QWidget:
    """Hero header: cover, H2 title, mode/size chips, muted one-line folder path + Open folder link."""
    hero_widget = QWidget(parent)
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
    return hero_widget


def build_saves_policy_card(
    original_save_policy: GameSavePolicy,
    on_changed: Callable[[], None],
) -> SavesPolicySection:
    """Build the per-game save snapshot and sync exclusion card."""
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

    def _on_mode_changed() -> None:
        snap_keep_spin.setEnabled(snap_mode_combo.currentData() == "keep")
        on_changed()

    snap_mode_combo.currentIndexChanged.connect(_on_mode_changed)
    snap_keep_spin.valueChanged.connect(on_changed)
    chk_sync_excluded.toggled.connect(on_changed)

    return SavesPolicySection(
        card=saves_card,
        snap_mode_combo=snap_mode_combo,
        snap_keep_spin=snap_keep_spin,
        chk_sync_excluded=chk_sync_excluded,
    )


def open_run_log_viewer(parent: QDialog, title_name: str, run_logs: list[Path]) -> None:
    log_dlg = QDialog(parent)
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
        viewer.setPlainText(read_log_tail(Path(str(run_combo.currentData()))))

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


def build_prefix_tools_section(
    win: MainWindow,
    dlg: QDialog,
    *,
    kind: str,
    obj: ShortcutEntry | StandaloneGame | ExternalLauncherGame,
    sa_obj: StandaloneGame | None,
    managed_game: StandaloneGame | None,
    title_name: str,
    is_steam: bool,
    is_standalone: bool,
    get_resolved_pfx: Callable[[], Path | None],
) -> PrefixToolsSection:
    """Build the collapsible Prefix & Tools section (prefix path, compatdata migration, winetricks, logs)."""
    pfx_card, pfx_card_lay, _top = section_card(tr("configure.card_prefix"), tr("configure.card_prefix_hint"))
    pfx_label = QLabel(tr("configure.loading"))
    pfx_label.setWordWrap(True)
    btn_open_pfx = link_button(tr("configure.btn_open_folder"))
    btn_open_pfx.setEnabled(False)
    btn_open_pfx.clicked.connect(
        lambda: (p := get_resolved_pfx()) is not None and QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))
    )
    pfx_form = QFormLayout()
    pfx_form.addRow(tr("configure.lbl_prefix_path"), with_button(pfx_label, btn_open_pfx))
    lbl_compat_storage: QLabel | None = None
    btn_compat_migrate: QPushButton | None = None
    if is_steam and win.paths and isinstance(obj, ShortcutEntry) and managed_game is None:
        lbl_compat_storage = QLabel(tr("configure.loading"))
        lbl_compat_storage.setWordWrap(True)
        btn_compat_migrate = QPushButton(tr("configure.btn_compat_migrate"))
        btn_compat_migrate.setEnabled(False)
        pfx_form.addRow(tr("configure.lbl_compat_storage"), with_button(lbl_compat_storage, btn_compat_migrate))
    pfx_card_lay.addLayout(pfx_form)
    win32_warn = note_label(kind="WarningText")
    win32_warn.setVisible(False)
    pfx_card_lay.addWidget(win32_warn)

    tools_card, tools_lay, _top = section_card(tr("configure.card_tools"))
    tools_enabled = (is_steam and bool(win.paths)) or is_standalone
    btn_wt = QPushButton(tr("library.btn_winetricks"))
    btn_wt.setEnabled(tools_enabled)
    btn_wt.clicked.connect(lambda: win._open_winetricks_dialog(kind, obj))

    btn_run_exe = QPushButton(tr("library.btn_run_exe_in_prefix"))
    btn_run_exe.setEnabled(tools_enabled)
    btn_run_exe.clicked.connect(lambda: win._run_exe_in_prefix_dialog(kind, obj))
    btn_apply_patch = QPushButton(tr("configure.btn_apply_patch"))
    btn_apply_patch.setEnabled(tools_enabled)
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

    if sa_obj is not None:
        run_logs = game_run_logs(sa_obj)
    else:
        log_path = get_game_log_path(title_name)
        run_logs = [log_path] if log_path.is_file() else []
    btn_view_log = QPushButton(tr("configure.btn_view_log"))
    btn_view_log.setEnabled(bool(run_logs))
    btn_view_log.clicked.connect(lambda: open_run_log_viewer(dlg, title_name, run_logs))
    launch_grid = action_grid()
    action_row(launch_grid, 2, btn_view_log, tr("configure.view_log_hint"))
    tools_lay.addLayout(launch_grid)

    prefix_collapsible = Collapsible(tr("configure.section_prefix_tools"))
    prefix_collapsible.setObjectName("prefixToolsCollapsible")
    prefix_collapsible.body_layout.addWidget(pfx_card)
    prefix_collapsible.body_layout.addWidget(tools_card)

    return PrefixToolsSection(
        collapsible=prefix_collapsible,
        pfx_label=pfx_label,
        btn_open_pfx=btn_open_pfx,
        win32_warn=win32_warn,
        btn_wt=btn_wt,
        lbl_compat_storage=lbl_compat_storage,
        btn_compat_migrate=btn_compat_migrate,
        btn_view_log=btn_view_log,
    )
