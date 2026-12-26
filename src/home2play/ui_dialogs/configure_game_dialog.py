"""Game configuration and scan-folders management dialogs."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__
from ..i18n import tr
from ..launch_presets import parse_presets
from ..launcher_scan import ExternalLauncherGame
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
    repaired_shortcut_start_dir,
)
from ..steam_compat import get_shortcut_proton, remove_compat_tool, set_shortcut_proton
from ..steam_paths import SteamPaths, list_installed_protons
from ..steam_vdf import ShortcutEntry, load_shortcuts, update_shortcut_launch_options
from ..ui_cards import (
    PlainMessageBox,
    _BusyGuardedDialog,
    _dialog_guard,
    _dialog_parent,
    _format_worker_error,
    _is_native_linux_game,
    _is_wine_game_running,
    ask_yes_no,
    clamp_dialog_size,
    dialog_footer,
    note_label,
    section_card,
)
from ..ui_kit import chip
from ..ui_kit import label as kit_label
from ..ui_workers import SteamOpWorker
from ..vdf_queue import QueuedVdfEdit
from .configure_game_sections import (
    ConfigureDialogState,
    ConfigureLoadResult,
    build_hero_header,
    build_prefix_tools_section,
    build_saves_policy_card,
    launcher_checkboxes,
    mode_switch_row,
)
from .scan_folders_dialog import ScanFoldersDialog

STEAM_DEFAULT_PROTON_ID = "__steam_default__"
_launcher_checkboxes = launcher_checkboxes
_mode_switch_row = mode_switch_row

if TYPE_CHECKING:
    from ..ui import MainWindow
    from .launch_presets_dialog import LaunchOptions


def open_scan_folders_dialog(win: MainWindow) -> None:
    """Open a dialog to enable/disable default scan roots and manage custom folders."""
    dlg = ScanFoldersDialog(
        win,
        mounted_disks_fn=mounted_disks,
        dialog_parent_fn=_dialog_parent,
        ask_yes_no_fn=ask_yes_no,
    )
    dlg.exec()
    dirty = dlg.dirty
    dlg.deleteLater()
    if dirty and not getattr(win, "_closing_pending", False):
        win._refresh_games()


class _ConfigureLoadWorker(QThread):
    read_only = True
    ready = Signal(object)

    def __init__(
        self,
        *,
        kind: str,
        obj: ShortcutEntry | StandaloneGame | ExternalLauncherGame,
        sa_obj: StandaloneGame | None,
        managed_game: StandaloneGame | None,
        is_steam: bool,
        is_standalone: bool,
        paths_snap: SteamPaths | None,
        pending_proton: str | None,
    ) -> None:
        super().__init__()
        self._kind = kind
        self._obj = obj
        self._sa_obj = sa_obj
        self._managed_game = managed_game
        self._is_steam = is_steam
        self._is_standalone = is_standalone
        self._paths_snap = paths_snap
        self._pending_proton = pending_proton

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
        detected_exes: list[Path] = []
        obj = self._obj
        sa_obj = self._sa_obj
        paths_snap = self._paths_snap
        try:
            if isinstance(obj, ShortcutEntry) and self._is_steam and paths_snap:
                raw_proton = get_shortcut_proton(paths_snap.config_vdf, obj.appid_u32)
                if self._pending_proton is not None:
                    raw_proton = self._pending_proton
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
            elif isinstance(obj, StandaloneGame) and self._is_standalone:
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
                resolved_pfx, _ = resolve_game_prefix(self._kind, obj, paths_snap)
            except Exception:
                resolved_pfx = getattr(obj, "prefix_dir", None)
            win32_flag = resolved_pfx is not None and is_win32_prefix(resolved_pfx)
            pfx_exists = resolved_pfx is not None and resolved_pfx.is_dir()

            if sa_obj is not None:
                detected = scan_game_folder(sa_obj.game_dir)
                if detected is not None:
                    detected_exes = list(detected.executables)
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

            if isinstance(obj, ShortcutEntry) and self._is_steam and paths_snap and self._managed_game is None:
                compat_state, _ = get_compatdata_migration_state(paths_snap, obj.appid_u32)
                compat_targets = list_microsd_compatdata_targets(steam_root=paths_snap.steam_root)
        except Exception as exc:
            logging.debug("Configure loader partial failure: %s", exc)

        self.ready.emit(
            ConfigureLoadResult(
                proton_text=proton_text,
                resolved_pfx=resolved_pfx,
                win32_flag=win32_flag,
                pfx_exists=pfx_exists,
                umu_text=umu_text,
                compat_state=compat_state,
                compat_targets=tuple(compat_targets),
                tools=tuple(tools),
                raw_proton=raw_proton,
                detected_exes=tuple(detected_exes),
            )
        )


class _CompatMigrateWorker(QThread):
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(
        self,
        paths: SteamPaths,
        appid: int,
        title_name: str,
        op_mode: str,
        chosen_target: Path | None,
    ) -> None:
        super().__init__()
        self._paths = paths
        self._appid = appid
        self._title_name = title_name
        self._op_mode = op_mode
        self._chosen_target = chosen_target

    def run(self) -> None:
        try:
            if _is_wine_game_running():
                raise RuntimeError(tr("cleanup.wine_running"))
            if self._op_mode == "restore":
                restore_compatdata_from_microsd(self._paths, self._appid)
                self.finished_ok.emit(tr("configure.compat_restored", name=self._title_name))
            elif self._chosen_target is not None:
                migrate_compatdata_to_microsd(self._paths, self._appid, self._chosen_target)
                self.finished_ok.emit(tr("configure.compat_migrated", name=self._title_name))
        except Exception as exc:
            self.failed.emit(_format_worker_error(exc))


class ConfigureGameDialog(_BusyGuardedDialog):
    """Unified game configuration dialog: launch settings, Proton, saves policy, prefix & tools."""

    def __init__(
        self,
        win: MainWindow,
        kind: str,
        obj: ShortcutEntry | StandaloneGame | ExternalLauncherGame,
    ) -> None:
        self._win = win
        self._kind = kind
        self._obj: ShortcutEntry | StandaloneGame | ExternalLauncherGame = obj
        self._is_steam = kind == "steam" and isinstance(obj, ShortcutEntry)
        self._is_standalone = kind == "standalone" and isinstance(obj, StandaloneGame)
        self._is_external = kind == "external" and isinstance(obj, ExternalLauncherGame)
        self._managed_game = (
            win._managed_library_game(obj) if self._is_steam and isinstance(obj, ShortcutEntry) else None
        )
        self._sa_obj: StandaloneGame | None = obj if isinstance(obj, StandaloneGame) else self._managed_game
        self._paths_snap = win.paths

        if isinstance(obj, ShortcutEntry):
            self._title_name = self._sa_obj.name if self._sa_obj is not None else obj.app_name
            self._exe_str = str(self._sa_obj.exe_path) if self._sa_obj is not None else str(obj.exe)
            self._dir_str = str(self._sa_obj.game_dir) if self._sa_obj is not None else str(obj.start_dir)
        else:
            self._title_name = obj.name
            self._exe_str = str(obj.exe_path)
            self._dir_str = str(obj.game_dir)

        self._policy_game_dir = self._sa_obj.game_dir if self._sa_obj is not None else None
        self._state = ConfigureDialogState(
            original_save_policy=get_game_save_policy(
                game_dir=self._policy_game_dir,
                game_name=self._title_name,
                settings=win.settings,
            )
        )
        super().__init__(_dialog_parent(win), lambda: self._state.is_busy)
        self.setWindowTitle(tr("configure.title", name=self._title_name))
        clamp_dialog_size(self, 760, 760, self.parentWidget())
        self._alive = _dialog_guard(self)

        self._exe_combo: QComboBox | None = None
        self._lbl_cur_proton: QLabel | None = None
        self._lbl_umu_badge: QLabel | None = None
        self._proton_combo: QComboBox | None = None
        self._btn_previous_proton: QPushButton | None = None
        self._editor: LaunchOptions | None = None

        self._build_ui()
        self._connect_signals()
        self._start_config_loader()

    def _build_ui(self) -> None:
        from .launch_presets_dialog import build_launch_options, launch_options_of

        root_lay = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        body = QWidget(scroll)
        body_layout = QVBoxLayout(body)
        scroll.setWidget(body)
        root_lay.addWidget(scroll, 1)

        self._run_group = QWidget(body)
        run_tab_lay = QVBoxLayout(self._run_group)
        run_tab_lay.setContentsMargins(0, 0, 0, 0)

        tools_group = QWidget(body)
        prefix_lay = QVBoxLayout(tools_group)
        prefix_lay.setContentsMargins(0, 0, 0, 0)

        hero = build_hero_header(
            self._win,
            body,
            kind=self._kind,
            obj=self._obj,
            title_name=self._title_name,
            exe_str=self._exe_str,
            dir_str=self._dir_str,
            is_steam=self._is_steam,
            is_standalone=self._is_standalone,
            is_external=self._is_external,
        )
        body_layout.addWidget(hero)
        body_layout.addWidget(self._run_group)
        body_layout.addWidget(tools_group)
        body_layout.addStretch(1)

        run_tab_lay.addWidget(self._build_how_it_runs_card())

        self._saves_sec = build_saves_policy_card(self._state.original_save_policy, self._update_apply)

        original_opts = launch_options_of(self._obj)
        queued_opts = self._pending_steam_edit("set_launch_options")
        if queued_opts is not None:
            opts = str(queued_opts.payload.get("launch_options") or "")
            original_opts = opts, str(parse_presets(opts).get("winedll") or "")
        self._editor = build_launch_options(
            self._win,
            self,
            self._kind,
            *original_opts,
            game_obj=self._obj,
            proton_control=None,
            extra_options=self._saves_sec.card,
            more=self._add_recommendations,
        )
        run_tab_lay.addWidget(self._editor.widget)
        self._editor.widget.setEnabled(not self._is_steam or self._win.paths is not None)
        self._state.original_opts = self._editor.values()

        self._prefix_sec = build_prefix_tools_section(
            self._win,
            self,
            kind=self._kind,
            obj=self._obj,
            sa_obj=self._sa_obj,
            managed_game=self._managed_game,
            title_name=self._title_name,
            is_steam=self._is_steam,
            is_standalone=self._is_standalone,
            get_resolved_pfx=lambda: self._state.resolved_pfx,
        )
        prefix_lay.addWidget(self._prefix_sec.collapsible)
        prefix_lay.addStretch()

        self._btn_close = QPushButton(tr("configure.btn_close"))
        self._btn_apply = QPushButton(tr("rec.apply"))
        self._btn_apply.setObjectName("primaryBtn")
        self._btn_apply.setEnabled(False)
        self._save_status = note_label(
            tr("add.steam_unavailable") if self._is_steam and self._win.paths is None else ""
        )
        self._save_status.setVisible(bool(self._save_status.text()))
        root_lay.addWidget(self._save_status)
        root_lay.addLayout(dialog_footer(self._btn_apply, self._btn_close))

    def _build_how_it_runs_card(self) -> QWidget:
        how_card, how_lay, _top = section_card(tr("configure.card_how_it_runs"))
        how_form = QFormLayout()
        how_lay.addLayout(how_form)

        if self._is_steam or self._is_standalone:
            lbl_mode = chip(tr("mode.steam") if self._is_steam else tr("mode.standalone"), "info")
            lbl_mode.setToolTip(tr("mode.desc_steam") if self._is_steam else tr("mode.desc_standalone"))
            if self._sa_obj is None:
                how_form.addRow(tr("mode.label"), lbl_mode)
            else:
                how_form.addRow(
                    tr("mode.label"),
                    mode_switch_row(self._win, self, self._sa_obj, lbl_mode, self._is_steam),
                )
        elif self._is_external and isinstance(self._obj, ExternalLauncherGame):
            how_form.addRow(
                tr("mode.label"), chip(tr("configure.via_launcher", launcher=self._obj.source.title()), "info")
            )

        if self._sa_obj is not None:
            self._exe_combo = QComboBox()
            self._exe_combo.setObjectName("gameExe")
            self._exe_combo.setToolTip(tr("configure.exe_switch_tooltip"))
            self._populate_exe_combo([self._sa_obj.exe_path])
            self._exe_combo.activated.connect(self._on_exe_activated)
            how_form.addRow(tr("configure.lbl_exe"), self._exe_combo)
        else:
            lbl_exe = QLabel(self._exe_str)
            lbl_exe.setWordWrap(True)
            how_form.addRow(tr("configure.lbl_exe"), lbl_exe)

        if self._is_steam or self._is_standalone:
            self._proton_combo = QComboBox(how_card)
            self._proton_combo.setObjectName("gameProton")
            self._proton_combo.addItem(tr("configure.loading"), "")
            self._proton_combo.setEnabled(False)
            if self._sa_obj is not None:
                self._btn_previous_proton = QPushButton(tr("configure.btn_previous_proton"))
                self._btn_previous_proton.setEnabled(False)
        else:
            self._lbl_cur_proton = QLabel(tr("configure.loading"), how_card)
        if self._sa_obj is not None:
            self._lbl_umu_badge = kit_label(tr("configure.loading"), "MutedText", wrap=True)

        proton_box = QWidget(how_card)
        proton_col = QVBoxLayout(proton_box)
        proton_col.setContentsMargins(0, 0, 0, 0)
        proton_col.setSpacing(4)
        proton_row = QHBoxLayout()
        proton_row.setContentsMargins(0, 0, 0, 0)
        proton_row.setSpacing(8)
        if self._proton_combo is not None:
            proton_row.addWidget(self._proton_combo, 1)
        elif self._lbl_cur_proton is not None:
            proton_row.addWidget(self._lbl_cur_proton, 1)
        if self._btn_previous_proton is not None:
            proton_row.addWidget(self._btn_previous_proton)
        proton_col.addLayout(proton_row)
        if self._lbl_umu_badge is not None:
            proton_col.addWidget(self._lbl_umu_badge)
        how_form.addRow(tr("configure.lbl_current_proton"), proton_box)

        if self._sa_obj is not None:
            how_form.addRow(
                tr("configure.lbl_launchers"),
                launcher_checkboxes(self._win, self, self._sa_obj, steam_mode=self._is_steam),
            )
        return how_card

    def _populate_exe_combo(self, extra_candidates: list[Path]) -> None:
        if self._exe_combo is None or self._sa_obj is None:
            return
        cur_exe = self._sa_obj.exe_path
        candidates = [cur_exe, *(e for e in extra_candidates if e != cur_exe)]
        self._exe_combo.blockSignals(True)
        self._exe_combo.clear()
        for cand in candidates[:40]:
            try:
                label = str(cand.relative_to(self._sa_obj.game_dir))
            except ValueError:
                label = str(cand)
            self._exe_combo.addItem(label, str(cand))
        idx = self._exe_combo.findData(str(cur_exe))
        if idx >= 0:
            self._exe_combo.setCurrentIndex(idx)
        self._exe_combo.blockSignals(False)

    def _connect_signals(self) -> None:
        if self._proton_combo is not None:
            self._proton_combo.currentIndexChanged.connect(self._on_proton_draft_changed)
            if self._btn_previous_proton is not None:
                self._btn_previous_proton.clicked.connect(self._apply_previous_proton)
        if (
            self._prefix_sec.btn_compat_migrate is not None
            and isinstance(self._obj, ShortcutEntry)
            and self._paths_snap is not None
        ):
            self._prefix_sec.btn_compat_migrate.clicked.connect(self._on_compat_migrate_clicked)
        self._btn_close.clicked.connect(self.accept)
        self._btn_apply.clicked.connect(self._apply)
        if self._editor is not None:
            self._editor.raw.textChanged.connect(self._update_apply)
            self._editor.dll.textChanged.connect(self._update_apply)

    def _add_recommendations(self, parent: QWidget, layout: QVBoxLayout, editor: LaunchOptions) -> None:
        from ..ui_recommendations import add_game_recommendations

        del editor
        game_dir = self._sa_obj.game_dir if self._sa_obj is not None else Path(self._dir_str.strip('"'))
        exe = self._sa_obj.exe_path if self._sa_obj is not None else Path(self._exe_str.strip('"'))
        add_game_recommendations(self._win, parent, layout, exe, game_dir)

    def _pending_steam_edit(self, op: str) -> QueuedVdfEdit | None:
        if not isinstance(self._obj, ShortcutEntry) or self._win.paths is None:
            return None
        return next(
            (
                edit
                for edit in self._win._vdf_queue.list_pending()
                if edit.op == op
                and edit.appid_u32 == self._obj.appid_u32
                and edit.payload.get("user_id") == self._win.paths.user_id
                and edit.payload.get("steam_root") == str(self._win.paths.steam_root)
            ),
            None,
        )

    def _on_exe_activated(self, idx: int) -> None:
        if self._exe_combo is None or self._sa_obj is None:
            return
        game_obj = self._sa_obj
        new_exe = Path(str(self._exe_combo.itemData(idx)))
        if new_exe == game_obj.exe_path:
            return
        if self._win._steam_busy:
            self._exe_combo.setCurrentIndex(self._exe_combo.findData(str(game_obj.exe_path)))
            return
        try:
            updated = change_standalone_exe(game_obj.game_dir, new_exe)
        except (OSError, ValueError) as exc:
            PlainMessageBox.warning(self, __app_name__, tr("configure.exe_switch_failed", err=str(exc)))
            self._exe_combo.setCurrentIndex(self._exe_combo.findData(str(game_obj.exe_path)))
            return
        game_obj.exe_path = updated.exe_path
        shortcut_repair_queued = False
        if self._is_steam and isinstance(self._obj, ShortcutEntry) and self._win.paths is not None:
            self._win.enqueue_vdf_edit(
                QueuedVdfEdit(
                    f"update_shortcut_paths:{self._win.paths.user_id}:{self._obj.appid_u32}",
                    "update_shortcut_paths",
                    self._obj.appid_u32,
                    self._obj.app_name,
                    {
                        "exe_path": str(updated.exe_path),
                        "start_dir": str(repaired_shortcut_start_dir(self._obj, updated)),
                        "expected_exe": self._obj.exe,
                        "user_id": self._win.paths.user_id,
                        "steam_root": str(self._win.paths.steam_root),
                        "allow_existing_old": True,
                    },
                )
            )
            shortcut_repair_queued = True
        msg = tr("configure.exe_switched", name=new_exe.name)
        if updated.meta.get("steam") and not shortcut_repair_queued:
            msg += " " + tr("configure.exe_switched_steam_note")
        self._win.status_label.setText(msg)
        self._win._refresh_shortcuts()

    def _proton_changed(self) -> bool:
        return bool(
            self._proton_combo is not None
            and self._proton_combo.isEnabled()
            and self._proton_combo.currentData() != self._state.active_proton
        )

    def _save_policy_changed(self) -> bool:
        return self._saves_sec.current_policy() != self._state.original_save_policy

    def _update_apply(self) -> None:
        self._btn_apply.setEnabled(
            not self._state.saving
            and not self._win._steam_busy
            and (
                bool(self._editor is not None and self._editor.values() != self._state.original_opts)
                or self._proton_changed()
                or self._save_policy_changed()
            )
        )

    def _set_saving(self, saving: bool) -> None:
        self._state.saving = saving
        self._run_group.setEnabled(not saving)
        self._saves_sec.card.setEnabled(not saving)
        self._btn_close.setEnabled(not saving)
        if not saving:
            self._update_apply()
        else:
            self._btn_apply.setEnabled(False)

    def _show_saved(self, message: str) -> None:
        self._save_status.setText(message)
        self._save_status.show()

    def _draft_options(self) -> tuple[str, str] | None:
        if self._editor is None:
            return None
        values = self._editor.values()
        return values if values != self._state.original_opts else None

    def _record_saved(self, values: tuple[str, str]) -> None:
        if isinstance(self._obj, ShortcutEntry):
            self._obj = replace(self._obj, launch_options=values[0])
        self._state.original_opts = values

    def _commit_save_policy(self) -> None:
        if not self._save_policy_changed():
            return
        new_pol = self._saves_sec.current_policy()
        set_game_save_policy(
            new_pol,
            game_dir=self._policy_game_dir,
            game_name=self._title_name,
            settings=self._win.settings,
        )
        if self._sa_obj is not None:
            from ..save_sync import serialize_game_save_policy

            serialized = serialize_game_save_policy(new_pol)
            if serialized:
                self._sa_obj.meta["saves"] = serialized
            else:
                self._sa_obj.meta.pop("saves", None)
        self._state.original_save_policy = new_pol

    def _save_options(self) -> None:
        from .launch_presets_dialog import save_launch_options

        draft = self._draft_options()
        try:
            self._commit_save_policy()
        except Exception as exc:
            PlainMessageBox.critical(self, __app_name__, tr("saves.error", err=str(exc)))
            self._set_saving(False)
            return
        if draft is None:
            self._show_saved(tr("configure.saves_saved"))
            self._set_saving(False)
            return

        def saved(_: str) -> None:
            if self._alive():
                self._record_saved(draft)
                self._show_saved(self._win.status_label.text())
                self._set_saving(False)

        save_launch_options(
            self._win,
            (self._kind, self._obj),
            *draft,
            parent=self,
            on_saved=saved,
            on_failed=lambda: self._set_saving(False) if self._alive() else None,
        )

    def _start_config_loader(self) -> None:
        pending = self._pending_steam_edit("set_proton")
        loader = _ConfigureLoadWorker(
            kind=self._kind,
            obj=self._obj,
            sa_obj=self._sa_obj,
            managed_game=self._managed_game,
            is_steam=self._is_steam,
            is_standalone=self._is_standalone,
            paths_snap=self._paths_snap,
            pending_proton=str(pending.payload.get("tool_name") or "") if pending is not None else None,
        )
        self._win._track_worker(loader)
        loader.ready.connect(self._apply_loaded)
        loader.start()

    def _apply_loaded(self, res: object) -> None:
        if not self._alive() or self._win._closing_pending or not isinstance(res, ConfigureLoadResult):
            return
        self._state.active_proton = res.raw_proton
        if self._exe_combo is not None and res.detected_exes:
            self._populate_exe_combo(list(res.detected_exes))
        if self._lbl_cur_proton is not None:
            self._lbl_cur_proton.setText(res.proton_text)
        if self._proton_combo is not None:
            self._proton_combo.blockSignals(True)
            self._proton_combo.clear()
            for tid, disp in res.tools:
                self._proton_combo.addItem(disp, tid)
            cur_idx = self._proton_combo.findData(res.raw_proton)
            if cur_idx >= 0:
                self._proton_combo.setCurrentIndex(cur_idx)
            self._proton_combo.blockSignals(False)
            has_real_tools = len(res.tools) > 1 or any(
                tid not in ("", STEAM_DEFAULT_PROTON_ID, DEFAULT_PROTON_ID) for tid, _ in res.tools
            )
            self._proton_combo.setEnabled(
                has_real_tools
                and not res.win32_flag
                and ((self._is_steam and bool(self._win.paths)) or self._is_standalone)
            )
        if self._editor is not None:
            self._editor.refresh_recommendations()
        self._update_apply()
        if self._btn_previous_proton is not None and self._sa_obj is not None:
            previous = previous_proton_name(self._sa_obj)
            self._btn_previous_proton.setEnabled(bool(previous) and not res.win32_flag)
            self._btn_previous_proton.setToolTip(
                tr("configure.previous_proton_tip", name=previous) if previous else ""
            )
        if self._lbl_umu_badge is not None:
            self._lbl_umu_badge.setText(res.umu_text or "-")

        self._prefix_sec.pfx_label.setText(str(res.resolved_pfx) if res.resolved_pfx else "-")
        if res.win32_flag and res.resolved_pfx is not None:
            self._prefix_sec.win32_warn.setText(tr("prefix.win32_unsupported", path=str(res.resolved_pfx)))
            self._prefix_sec.win32_warn.setVisible(True)
        else:
            self._prefix_sec.win32_warn.setVisible(False)
        self._prefix_sec.btn_wt.setEnabled(
            (self._is_steam and bool(self._win.paths)) or self._is_standalone or res.pfx_exists
        )
        self._state.resolved_pfx = res.resolved_pfx
        self._prefix_sec.btn_open_pfx.setEnabled(res.pfx_exists)

        self._state.compat_state = res.compat_state
        self._state.compat_targets = list(res.compat_targets)
        if self._prefix_sec.lbl_compat_storage is not None:
            state_labels = {
                "local": tr("configure.compat_state_local"),
                "microsd": tr("configure.compat_state_microsd"),
                "broken_symlink": tr("configure.compat_state_broken_symlink"),
                "symlink": tr("configure.compat_state_symlink"),
                "missing": tr("configure.compat_state_missing"),
            }
            self._prefix_sec.lbl_compat_storage.setText(
                state_labels.get(res.compat_state, tr("configure.compat_state_missing"))
            )
        if self._prefix_sec.btn_compat_migrate is not None:
            if res.compat_state in ("microsd", "symlink"):
                self._prefix_sec.btn_compat_migrate.setText(tr("configure.btn_compat_restore"))
                self._prefix_sec.btn_compat_migrate.setEnabled(True)
            elif res.compat_state == "local":
                self._prefix_sec.btn_compat_migrate.setText(tr("configure.btn_compat_migrate"))
                self._prefix_sec.btn_compat_migrate.setEnabled(bool(res.compat_targets))
            else:
                self._prefix_sec.btn_compat_migrate.setText(tr("configure.btn_compat_migrate"))
                self._prefix_sec.btn_compat_migrate.setEnabled(False)

    def _set_proton_controls_enabled(self, enabled: bool) -> None:
        if not self._alive() or self._proton_combo is None:
            return
        self._proton_combo.setEnabled(enabled)
        if self._btn_previous_proton is not None:
            self._btn_previous_proton.setEnabled(enabled)

    def _on_proton_draft_changed(self) -> None:
        if self._editor is not None:
            self._editor.refresh_recommendations()
        self._update_apply()

    def _apply_previous_proton(self) -> None:
        if self._proton_combo is None:
            return
        self._set_saving(True)
        self._on_proton_combo_activated(
            self._proton_combo.currentIndex(),
            use_previous=True,
            after_saved=lambda: self._set_saving(False),
        )

    def _on_proton_combo_activated(
        self,
        idx: int,
        use_previous: bool = False,
        after_saved: Callable[[], None] | None = None,
    ) -> None:
        if self._proton_combo is None:
            return
        tool_id = "" if use_previous else str(self._proton_combo.itemData(idx) or "")
        if use_previous and self._sa_obj is not None:
            tool_id = previous_proton_name(self._sa_obj)
        if not tool_id or tool_id == self._state.active_proton:
            if after_saved is not None:
                after_saved()
            return
        auto_snap_enabled = self._win._is_auto_snapshot_enabled()
        draft = self._draft_options() if after_saved is not None else None

        if self._is_standalone and isinstance(self._obj, StandaloneGame):
            self._save_standalone_proton(self._obj, tool_id, use_previous, auto_snap_enabled, draft, after_saved)
            return
        if self._is_steam and isinstance(self._obj, ShortcutEntry) and self._paths_snap is not None:
            self._save_steam_proton(
                self._obj, self._paths_snap, tool_id, use_previous, auto_snap_enabled, draft, after_saved
            )

    def _save_standalone_proton(
        self,
        sa: StandaloneGame,
        tool_id: str,
        use_previous: bool,
        auto_snap_enabled: bool,
        draft: tuple[str, str] | None,
        after_saved: Callable[[], None] | None,
    ) -> None:
        self._set_proton_controls_enabled(False)

        def _do_sa() -> StandaloneGame:
            self._win._auto_snapshot_if_enabled(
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
                else set_game_proton(
                    sa.game_dir,
                    "" if tool_id == DEFAULT_PROTON_ID else tool_id,
                    launch_settings=draft,
                )
            )

        worker = SteamOpWorker(_do_sa, need_steam_closed=False)
        self._win._track_worker(worker)
        worker.status.connect(self._win.status_label.setText)

        def _sa_ok(res: object) -> None:
            if isinstance(res, StandaloneGame):
                sa.proton_name = res.proton_name
                sa.meta = res.meta
                sa.launch_options = res.launch_options
                sa.winedlloverrides = res.winedlloverrides
            self._state.active_proton = sa.proton_name or DEFAULT_PROTON_ID
            self._win._refresh_shortcuts()
            msg = tr("proton.updated_standalone", name=sa.name, tool=sa.proton_name or tr("proton.default_label"))
            self._win.status_label.setText(msg)
            if self._alive():
                self._set_proton_controls_enabled(True)
                self._start_config_loader()
                self._show_saved(msg)
                if draft is not None:
                    self._record_saved(draft)
                if after_saved is not None:
                    after_saved()

        def _sa_err(err: str) -> None:
            if self._alive():
                self._set_proton_controls_enabled(True)
                self._start_config_loader()
                self._set_saving(False)
                PlainMessageBox.critical(self, __app_name__, tr("proton.error", err=err))

        worker.finished_ok.connect(_sa_ok)
        worker.failed.connect(_sa_err)
        worker.start()

    def _save_steam_proton(
        self,
        entry: ShortcutEntry,
        paths_local: SteamPaths,
        tool_id: str,
        use_previous: bool,
        auto_snap_enabled: bool,
        draft: tuple[str, str] | None,
        after_saved: Callable[[], None] | None,
    ) -> None:
        win = self._win
        managed_game = self._managed_game
        pfx_dir = paths_local.compatdata_dir / str(entry.appid_u32) / "pfx"
        target_steam_tool = "" if tool_id == STEAM_DEFAULT_PROTON_ID else tool_id
        display_tool = target_steam_tool or tr("proton.default_label")
        self._set_proton_controls_enabled(False)

        def _proceed_steam_proton() -> None:
            if not self._alive() or win._closing_pending:
                return
            queued = win.should_queue_vdf_edits()
            queued_edit_id = f"set_proton:{entry.appid_u32}"
            combined = None if queued else draft
            if queued and not win.enqueue_vdf_edit(
                QueuedVdfEdit(
                    queued_edit_id,
                    "set_proton",
                    entry.appid_u32,
                    entry.app_name,
                    {"tool_name": target_steam_tool},
                ),
                trigger_watch=False,
            ):
                self._set_proton_controls_enabled(True)
                self._set_saving(False)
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
                before = get_shortcut_proton(paths_local.config_vdf, entry.appid_u32)
                original_vdf_opts: str | None = None
                if combined is not None:
                    shortcuts = load_shortcuts(paths_local.shortcuts_vdf, strict=True)
                    current = next((item for item in shortcuts if item.appid_u32 == entry.appid_u32), None)
                    if current is None:
                        raise RuntimeError(tr("add.steam_missing"))
                    original_vdf_opts = current.launch_options
                if not queued:
                    if target_steam_tool:
                        set_shortcut_proton(paths_local.config_vdf, entry.appid_u32, target_steam_tool)
                    else:
                        remove_compat_tool(paths_local.config_vdf, entry.appid_u32)
                options_written = False
                try:
                    if combined is not None:
                        if not update_shortcut_launch_options(paths_local, entry.appid_u32, combined[0]):
                            raise RuntimeError(tr("add.steam_missing"))
                        options_written = True
                    if managed_game is None:
                        return None
                    if use_previous:
                        return use_previous_proton(managed_game.game_dir, previous_tool=before)
                    return set_game_proton(
                        managed_game.game_dir,
                        target_steam_tool,
                        previous_tool=before,
                        launch_settings=combined,
                    )
                except Exception:
                    if not queued:
                        if before:
                            set_shortcut_proton(paths_local.config_vdf, entry.appid_u32, before)
                        else:
                            remove_compat_tool(paths_local.config_vdf, entry.appid_u32)
                    if options_written and original_vdf_opts is not None:
                        update_shortcut_launch_options(paths_local, entry.appid_u32, original_vdf_opts)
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
                self._state.active_proton = tool_id
                msg = tr("proton.updated", name=entry.app_name, tool=display_tool)
                if queued:
                    msg = tr("vdf_queue.enqueued", name=entry.app_name)
                    win._vdf_watch_tick()
                win._refresh_shortcuts()
                win.status_label.setText(msg)
                if self._alive():
                    self._set_proton_controls_enabled(True)
                    self._start_config_loader()
                    self._show_saved(msg)
                    if combined is not None:
                        self._record_saved(combined)
                    if after_saved is not None:
                        after_saved()

            def _st_err(err: str) -> None:
                win._end_busy()
                if queued:
                    try:
                        win._vdf_queue.remove(queued_edit_id)
                    except OSError as exc:
                        logging.warning("Could not take back the queued Proton change: %s", exc)
                    win._update_vdf_queue_banner()
                if self._alive():
                    self._set_proton_controls_enabled(True)
                    self._start_config_loader()
                    self._set_saving(False)
                if not win._closing_pending:
                    PlainMessageBox.critical(
                        self if self._alive() else win, __app_name__, tr("proton.error", err=err),
                    )

            worker.finished_ok.connect(_st_ok)
            worker.failed.connect(_st_err)
            worker.start()

        def _cancel_steam_proton() -> None:
            if self._alive():
                self._set_proton_controls_enabled(True)
                self._start_config_loader()
                self._set_saving(False)

        win._confirm_close_steam_async(
            _proceed_steam_proton,
            on_cancelled=_cancel_steam_proton,
            parent=self,
            alive_fn=self._alive,
        )

    def _on_compat_migrate_clicked(self) -> None:
        btn = self._prefix_sec.btn_compat_migrate
        if btn is None or not isinstance(self._obj, ShortcutEntry) or self._paths_snap is None:
            return
        st_now = self._state.compat_state
        targets_now = self._state.compat_targets
        if st_now in ("microsd", "symlink"):
            if not ask_yes_no(self, tr("configure.compat_restore_confirm", name=self._title_name)):
                return
            op_mode = "restore"
            chosen_target: Path | None = None
        elif st_now == "local" and targets_now:
            if len(targets_now) == 1:
                chosen_target = targets_now[0]
            else:
                picked, ok = QInputDialog.getItem(
                    self,
                    __app_name__,
                    tr("configure.compat_pick_target"),
                    [str(p) for p in targets_now],
                    0,
                    False,
                )
                if not ok or not picked:
                    return
                chosen_target = Path(picked)
            if not ask_yes_no(
                self,
                tr("configure.compat_migrate_confirm", name=self._title_name, target=str(chosen_target)),
            ):
                return
            op_mode = "migrate"
        else:
            return

        if _is_wine_game_running():
            PlainMessageBox.warning(self, __app_name__, tr("cleanup.wine_running"))
            return
        self._state.migrating = True
        btn.setEnabled(False)
        self._btn_close.setEnabled(False)
        self._win._begin_busy()

        cm_worker = _CompatMigrateWorker(
            self._paths_snap, self._obj.appid_u32, self._title_name, op_mode, chosen_target
        )
        self._win._track_worker(cm_worker)

        def _cm_ok(msg: str) -> None:
            self._state.migrating = False
            self._win._end_busy()
            if self._alive():
                self._btn_close.setEnabled(True)
            self._win.status_label.setText(msg)
            if self._alive():
                self._start_config_loader()
                PlainMessageBox.information(self, __app_name__, msg)

        def _cm_err(err: str) -> None:
            self._state.migrating = False
            self._win._end_busy()
            if self._alive():
                self._btn_close.setEnabled(True)
                self._start_config_loader()
            if not self._win._closing_pending:
                PlainMessageBox.critical(self if self._alive() else self._win, __app_name__, err)

        cm_worker.finished_ok.connect(_cm_ok)
        cm_worker.failed.connect(_cm_err)
        cm_worker.start()

    def _apply(self) -> None:
        if self._win._steam_busy or self._state.saving:
            return
        change_proton = self._proton_changed()
        self._set_saving(True)
        if change_proton and self._proton_combo is not None:
            self._on_proton_combo_activated(self._proton_combo.currentIndex(), after_saved=self._save_options)
        else:
            self._save_options()


def open_configure_game_dialog(win: MainWindow) -> None:
    """The selected game's launch settings, then its prefix and tools, in one dialog."""
    sel = win._selected_library_item()
    if not sel:
        return
    kind, obj = sel
    if _is_native_linux_game(kind, obj):
        name = obj.app_name if isinstance(obj, ShortcutEntry) else str(getattr(obj, "name", ""))
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("library.native_not_supported", name=name))
        return
    dlg = ConfigureGameDialog(win, kind, obj)
    dlg.exec()
    dlg.deleteLater()
