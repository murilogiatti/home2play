"""Prefix tool dialogs: Run EXE in Prefix, Winetricks, and OptiScaler."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__
from ..classify import is_gog_installer
from ..gog_patch import gog_registration, identify_gog_patch
from ..hardware import hardware
from ..i18n import tr
from ..launch_options import merge_winedlloverride, remove_winedlloverride
from ..launch_presets import apply_presets, recommended_upscaler
from ..optiscaler import (
    OPTISCALER_BACKENDS,
    OPTISCALER_FG_MODES,
    OPTISCALER_PROXY_DLLS,
    OPTISCALER_SPOOF_MODES,
    OptiScalerConflictError,
    OptiScalerState,
    check_optiscaler_compatibility,
    inspect_optiscaler_state,
    install_optiscaler_for_game,
    optiscaler_executable,
    recommend_proxy,
    swap_proxy_override,
    uninstall_optiscaler_for_game,
)
from ..prefix_program import validate_prefix_file
from ..runtime_manager import (
    WINDOWS_VERSIONS,
    WINE_TOOLS,
    WINETRICKS_PRESETS,
    find_system_umu_run,
    get_umu_run_path,
    resolve_game_prefix,
    winetricks_proton,
)
from ..standalone import StandaloneGame, list_standalone_games, update_standalone_launch_options
from ..steam_patch import SteamPatchTarget
from ..steam_vdf import ShortcutEntry, update_shortcut_launch_options
from ..ui_cards import (
    PlainMessageBox,
    ShownWhenEnabledButton,
    _BusyGuardedDialog,
    _dialog_guard,
    _dialog_parent,
    _format_worker_error,
    _is_native_linux_game,
    _parse_launch_preset_state,
    _pick_file_async,
    _resolve_game_exe_path,
    ask_yes_no,
    dialog_footer,
    note_label,
    section_card,
)
from ..ui_kit import WrapCheckBox
from ..ui_workers import RunExeInPrefixWorker, SteamOpWorker, WinetricksWorker
from ..vdf_queue import QueuedVdfEdit

if TYPE_CHECKING:
    from ..ui import MainWindow


def run_exe_in_prefix_dialog(
    win: MainWindow,
    kind: str | None = None,
    obj: object | None = None,
    *,
    offer_patch_backup: bool = False,
) -> None:
    """Prompt for an .exe/.msi and run it inside the selected game's Wine prefix."""
    if kind is None or obj is None:
        sel = win._selected_library_item()
        if not sel:
            return
        kind, obj = sel
    if kind not in ("steam", "standalone") or _is_native_linux_game(kind, obj):
        return
    if kind == "steam" and not win.paths:
        return

    steam_target = None
    try:
        if kind == "steam" and win.paths is not None:
            appid = getattr(obj, "appid_u32", obj)
            if not isinstance(appid, int) or isinstance(appid, bool) or not (0 < appid <= 0xFFFFFFFF):
                raise ValueError(tr("run_exe.steam_prefix_missing"))
            steam_target = SteamPatchTarget(win.paths, appid, _resolve_game_exe_path(kind, obj))
            prefix_dir, proton_dir = steam_target.prefix, None
        else:
            prefix_dir, proton_dir = resolve_game_prefix(kind, obj, win.paths)
    except Exception as exc:
        PlainMessageBox.critical(_dialog_parent(win), __app_name__, str(exc))
        return

    if win._warn_if_win32_prefix(prefix_dir):
        return

    start_dir = obj.game_dir if isinstance(obj, StandaloneGame) else Path.home()
    game_exe = _resolve_game_exe_path(kind, obj)

    def _open_setup(exe_path_str: str) -> None:
        if not exe_path_str or win._closing_pending:
            return
        setup = Path(exe_path_str)
        if not is_gog_installer(setup) or identify_gog_patch(setup):
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("run_exe.gog_choose_setup"))
            return
        ans = PlainMessageBox.question(
            _dialog_parent(win), __app_name__, tr("run_exe.gog_setup_confirm"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            _launch(setup, verify_gog_setup=True)

    def _on_picked(exe_path_str: str) -> None:
        if not exe_path_str or win._closing_pending:
            return
        exe_path = Path(exe_path_str)
        try:
            validate_prefix_file(exe_path)
        except (ValueError, OSError) as exc:
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, str(exc))
            return
        patch = identify_gog_patch(exe_path)
        if patch is not None:
            registration = gog_registration(prefix_dir, game_exe)
            if registration in ("missing", "different_path"):
                dlg = QMessageBox(_dialog_parent(win))
                dlg.setTextFormat(Qt.TextFormat.PlainText)
                dlg.setIcon(QMessageBox.Icon.Warning)
                dlg.setWindowTitle(__app_name__)
                builds = {"source": patch.source_build, "target": patch.target_build}
                dlg.setText(
                    tr("run_exe.gog_missing", **builds) if registration == "missing"
                    else tr("run_exe.gog_wrong_path", **builds)
                )
                choose = dlg.addButton(tr("run_exe.gog_select_setup"), QMessageBox.ButtonRole.ActionRole)
                proceed = dlg.addButton(tr("run_exe.gog_try_patch"), QMessageBox.ButtonRole.ActionRole)
                dlg.addButton(QMessageBox.StandardButton.Cancel)
                dlg.setDefaultButton(QMessageBox.StandardButton.Cancel)
                dlg.exec()
                pressed = dlg.clickedButton()
                if pressed is choose:
                    _pick_file_async(
                        _dialog_parent(win), tr("run_exe.gog_select_setup"), exe_path.parent,
                        tr("run_exe.filter"), _open_setup,
                    )
                    return
                if pressed is not proceed:
                    return
        _launch(exe_path, refresh_version=patch is not None)

    def _launch(exe_path: Path, *, verify_gog_setup: bool = False, refresh_version: bool = False) -> None:
        if (
            steam_target is None
            and not get_umu_run_path().is_file()
            and find_system_umu_run() is None
            and (win.paths is not None or getattr(win, "_steam_root_found", False))
        ):
            ans = PlainMessageBox.question(
                _dialog_parent(win),
                __app_name__,
                tr("run_exe.confirm_umu_steamos"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if ans != QMessageBox.StandardButton.Yes:
                return

        def _start_worker() -> None:
            worker = RunExeInPrefixWorker(
                prefix_dir, exe_path, proton_dir=proton_dir, steam_target=steam_target, capture_details=True,
            )
            win._track_worker(worker)
            worker.status.connect(win.status_label.setText)

            def _ok() -> None:
                msg = tr("run_exe.done", exe=exe_path.name)
                if verify_gog_setup:
                    msg = (tr("run_exe.gog_registered") if gog_registration(prefix_dir, game_exe) == "registered"
                           else tr("run_exe.gog_not_verified"))
                win.status_label.setText(msg)
                if not win._closing_pending:
                    if refresh_version or verify_gog_setup:
                        win._refresh_shortcuts(refresh_libraries=False)
                    PlainMessageBox.information(_dialog_parent(win), __app_name__, msg)

            def _err(err: str) -> None:
                if win._closing_pending:
                    return
                dlg = QMessageBox(_dialog_parent(win))
                dlg.setIcon(QMessageBox.Icon.Critical)
                dlg.setWindowTitle(__app_name__)
                dlg.setTextFormat(Qt.TextFormat.PlainText)
                dlg.setText(tr("run_exe.error", err=err))
                if worker.exited_nonzero:
                    dlg.setInformativeText(tr("run_exe.installer_hint"))
                if worker.diagnostic_output:
                    dlg.setDetailedText(worker.diagnostic_output)
                dlg.exec()

            worker.finished_ok.connect(_ok)
            worker.failed.connect(_err)
            worker.start()

        # Offer an automatic save + prefix state snapshot before running a patch/update/installer.
        if offer_patch_backup and prefix_dir.is_dir():
            game_name = (
                obj.app_name
                if isinstance(obj, ShortcutEntry)
                else str(getattr(obj, "name", "") or exe_path.stem)
            )
            game_dir = obj.game_dir if isinstance(obj, StandaloneGame) else (game_exe.parent if game_exe else None)
            steam_appid = getattr(obj, "steam_appid", None)
            ask = QMessageBox(_dialog_parent(win))
            ask.setTextFormat(Qt.TextFormat.PlainText)
            ask.setIcon(QMessageBox.Icon.Question)
            ask.setWindowTitle(__app_name__)
            ask.setText(tr("run_exe.patch_backup_prompt", exe=exe_path.name, game=game_name))
            btn_backup = ask.addButton(tr("run_exe.patch_backup_yes"), QMessageBox.ButtonRole.AcceptRole)
            btn_skip = ask.addButton(tr("run_exe.patch_backup_skip"), QMessageBox.ButtonRole.DestructiveRole)
            ask.addButton(QMessageBox.StandardButton.Cancel)
            ask.setDefaultButton(btn_backup)
            ask.exec()
            clicked = ask.clickedButton()
            if clicked is btn_backup:
                from ..save_sync import auto_snapshot, snapshot_prefix_state
                from ..ui_workers import SteamOpWorker

                def _backup_before_patch() -> object:
                    auto_snapshot(
                        prefix_dir, game_name, "before-patch",
                        game_dir=game_dir, steam_appid=steam_appid, manual=True,
                    )
                    snap = snapshot_prefix_state(prefix_dir, game_name, reason="before-patch")
                    if snap is None:
                        raise RuntimeError("Prefix state snapshot could not be created")
                    return True

                win.status_label.setText(tr("run_exe.patch_backup_running", game=game_name))
                b_worker = SteamOpWorker(_backup_before_patch)
                win._track_worker(b_worker)
                b_worker.finished_ok.connect(lambda _r: _start_worker() if not win._closing_pending else None)
                def _backup_err(err: str) -> None:
                    if not win._closing_pending:
                        PlainMessageBox.critical(
                            _dialog_parent(win), __app_name__, tr("run_exe.patch_backup_failed", err=err)
                        )

                b_worker.failed.connect(_backup_err)
                b_worker.start()
                return
            if clicked is not btn_skip:
                return

        _start_worker()

    _pick_file_async(
        _dialog_parent(win),
        tr("run_exe.pick_title"),
        start_dir,
        tr("run_exe.filter"),
        _on_picked,
    )


def apply_game_patch_dialog(
    win: MainWindow, kind: str | None = None, obj: object | None = None
) -> None:
    """Apply a patch/update/DLC installer inside the game's prefix, offering backup + snapshot first."""
    run_exe_in_prefix_dialog(win, kind, obj, offer_patch_backup=True)


def open_winetricks_dialog(
    win: MainWindow, kind: str | None = None, obj: object | None = None
) -> None:
    """Open Winetricks verbs/presets installer dialog for the selected game's prefix."""
    if kind is None or obj is None:
        sel = win._selected_library_item()
        if not sel:
            return
        kind, obj = sel
    if _is_native_linux_game(kind, obj) or (kind == "steam" and not win.paths):
        return

    try:
        prefix_dir, proton_dir = resolve_game_prefix(kind, obj, win.paths)
    except Exception as exc:
        PlainMessageBox.critical(_dialog_parent(win), __app_name__, str(exc))
        return

    title_name = (
        obj.app_name
        if isinstance(obj, ShortcutEntry)
        else str(getattr(obj, "name", "") or "")
    )
    active_worker: dict[str, WinetricksWorker | None] = {"w": None}
    dlg = _BusyGuardedDialog(_dialog_parent(win), lambda: active_worker["w"] is not None)
    dlg.setWindowTitle(tr("winetricks.title", name=title_name))
    from ..ui_cards import clamp_dialog_size

    clamp_dialog_size(dlg, 620, 580, dlg.parentWidget())
    lay = QVBoxLayout(dlg)
    lay.setSpacing(12)
    lay.addWidget(note_label(tr("winetricks.prefix_label", path=str(prefix_dir))))

    dlg_alive = _dialog_guard(dlg)

    # Winetricks comes with UMU-Proton and runs through umu-run, in the game's own container.
    has_winetricks = winetricks_proton(proton_dir) is not None
    if not has_winetricks:
        lay.addWidget(note_label(tr("winetricks.needs_umu_proton"), "WarningText"))

    # 1. Wine's own tools: open at once, nothing to install.
    tools_card, tools_lay, _top = section_card(tr("winetricks.tools_label"), tr("winetricks.tools_hint"))
    tools_row = QHBoxLayout()
    tool_labels = {
        "winecfg": tr("winetricks.tool_winecfg"),
        "regedit": tr("winetricks.tool_regedit"),
        "taskmgr": tr("winetricks.tool_taskmgr"),
    }
    tool_buttons: list[QPushButton] = []

    def _run_tool(tool: str) -> None:
        worker = RunExeInPrefixWorker(prefix_dir, Path(tool), proton_dir=proton_dir, allow_download=False)
        win._track_worker(worker)
        worker.status.connect(win.status_label.setText)

        def _tool_err(err: str) -> None:
            if not win._closing_pending:
                PlainMessageBox.warning(dlg if dlg_alive() else _dialog_parent(win), __app_name__, err)

        worker.failed.connect(_tool_err)
        worker.start()

    for tool in WINE_TOOLS:
        btn_tool = QPushButton(tool_labels[tool])
        btn_tool.setToolTip(tool)
        btn_tool.clicked.connect(lambda _=False, t=tool: _run_tool(t))
        tool_buttons.append(btn_tool)
        tools_row.addWidget(btn_tool)
    tools_row.addStretch()
    tools_lay.addLayout(tools_row)
    lay.addWidget(tools_card)

    # 2. Dependencies: pick, then install (the log shows up once it runs).
    deps_card, deps_lay, _top = section_card(tr("winetricks.presets_label"), tr("winetricks.presets_hint"))
    deps_form = QFormLayout()
    winver_combo = QComboBox()
    winver_combo.addItem(tr("winetricks.winver_keep"), "")
    for verb, label in WINDOWS_VERSIONS.items():
        winver_combo.addItem(label, verb)
    deps_form.addRow(tr("winetricks.winver_label"), winver_combo)
    deps_lay.addLayout(deps_form)
    preset_checks: dict[str, QCheckBox] = {}
    checks_grid = QGridLayout()
    checks_grid.setHorizontalSpacing(16)
    for i, (verb, desc) in enumerate(WINETRICKS_PRESETS.items()):
        chk = WrapCheckBox(desc)
        chk.setToolTip(verb)
        preset_checks[verb] = chk
        checks_grid.addWidget(chk, i // 2, i % 2)
    deps_lay.addLayout(checks_grid)
    custom_edit = QLineEdit()
    custom_edit.setPlaceholderText(tr("winetricks.custom_placeholder"))
    deps_form_extra = QFormLayout()
    deps_form_extra.addRow(tr("winetricks.custom_label"), custom_edit)
    deps_lay.addLayout(deps_form_extra)
    lay.addWidget(deps_card)

    log_edit = QPlainTextEdit()
    log_edit.setReadOnly(True)
    log_edit.setMaximumBlockCount(500)
    log_edit.setVisible(False)
    lay.addWidget(log_edit, 1)
    lay.addStretch()

    btn_install = QPushButton(tr("winetricks.btn_install"))
    btn_install.setObjectName("primaryBtn")
    btn_install.setEnabled(has_winetricks)
    btn_cancel = ShownWhenEnabledButton(tr("winetricks.btn_cancel"))
    btn_cancel.setEnabled(False)
    btn_close = QPushButton(tr("winetricks.btn_close"))
    btn_close.clicked.connect(dlg.accept)
    lay.addLayout(dialog_footer(btn_install, btn_close, left=(btn_cancel,)))


    def _set_running(running: bool) -> None:
        if not dlg_alive():
            return
        for chk in preset_checks.values():
            chk.setEnabled(not running)
        custom_edit.setEnabled(not running)
        winver_combo.setEnabled(not running)
        for btn_tool in tool_buttons:
            btn_tool.setEnabled(not running)
        btn_install.setEnabled((not running) and has_winetricks)
        btn_cancel.setEnabled(running)
        btn_close.setEnabled(not running)

    def _on_run() -> None:
        verbs = [v for v, chk in preset_checks.items() if chk.isChecked()]
        winver = str(winver_combo.currentData() or "")
        if winver:
            verbs.insert(0, winver)
        raw_custom = custom_edit.text().replace(",", " ").strip()
        if raw_custom:
            for tok in raw_custom.split():
                if tok not in verbs:
                    verbs.append(tok)
        if not verbs:
            PlainMessageBox.information(dlg, __app_name__, tr("winetricks.no_verbs"))
            return

        log_edit.clear()
        log_edit.setVisible(True)
        log_edit.appendPlainText(tr("winetricks.running"))
        _set_running(True)

        worker = WinetricksWorker(
            prefix_dir,
            verbs,
            proton_dir=proton_dir,
            game_name=title_name,
            pre_snapshot_fn=win._make_pre_snapshot_fn(),
        )
        active_worker["w"] = worker
        win._track_worker(worker)

        def _on_log(line: str) -> None:
            if dlg_alive():
                log_edit.appendPlainText(line)

        def _on_ok() -> None:
            active_worker["w"] = None
            _set_running(False)
            if dlg_alive():
                log_edit.appendPlainText(tr("winetricks.done"))
                if not win._closing_pending:
                    PlainMessageBox.information(dlg, __app_name__, tr("winetricks.done"))

        def _on_err(err: str) -> None:
            active_worker["w"] = None
            _set_running(False)
            if dlg_alive():
                msg = tr("winetricks.error", err=err)
                log_edit.appendPlainText(msg)
                if not win._closing_pending:
                    PlainMessageBox.warning(dlg, __app_name__, msg)

        worker.log.connect(_on_log)
        worker.finished_ok.connect(_on_ok)
        worker.failed.connect(_on_err)
        worker.start()

    def _on_cancel() -> None:
        w = active_worker["w"]
        if w is not None and w.isRunning():
            btn_cancel.setEnabled(False)
            w.cancel()

    btn_install.clicked.connect(_on_run)
    btn_cancel.clicked.connect(_on_cancel)
    dlg.exec()
    dlg.deleteLater()


def optiscaler_exe(win: MainWindow, kind: str, obj: object) -> Path | None:
    """The game executable OptiScaler goes next to, or None when the game has no usable folder."""
    if _is_native_linux_game(kind, obj) or (kind == "steam" and not win.paths):
        return None
    managed = win._managed_library_game(obj) if isinstance(obj, ShortcutEntry) else None
    exe_path = managed.exe_path if managed is not None else _resolve_game_exe_path(kind, obj)
    if exe_path is None or not str(exe_path).strip() or not exe_path.parent.is_dir():
        return None
    return exe_path


def build_optiscaler_panel(
    win: MainWindow, dlg: QDialog, kind: str, obj: object, *,
    on_saved: Callable[[str], None] | None = None,
    operation: dict[str, Any] | None = None,
    on_busy: Callable[[bool], None] | None = None,
) -> QWidget:
    """OptiScaler for one game, inside `dlg` (its own dialog, or Configure game's list): the state,
    the options and Install / Remove. A game without a usable folder gets a line saying so."""
    exe_path = optiscaler_exe(win, kind, obj)
    if exe_path is None:
        return note_label(tr("launch.optiscaler_after_install"))
    managed = win._managed_library_game(obj) if isinstance(obj, ShortcutEntry) else None
    current_steam_opts = obj.launch_options if isinstance(obj, ShortcutEntry) else ""
    title_name = obj.app_name if isinstance(obj, ShortcutEntry) else str(getattr(obj, "name", "") or "")
    if operation is None:
        operation = {"busy": False, "refresh_id": 0}
    panel = QWidget()
    lay = QVBoxLayout(panel)
    lay.setContentsMargins(0, 0, 0, 0)
    lay.setSpacing(6)

    dlg_alive = _dialog_guard(dlg)

    # Whether it is there, and where it goes.
    lbl_state = QLabel()
    lbl_state.setWordWrap(True)
    lay.addWidget(lbl_state)
    lay.addWidget(note_label(tr("optiscaler.exe_dir_label", path=str(optiscaler_executable(exe_path).parent))))

    # How it runs (Automatic picks what fits this game and GPU).
    opts_widget = QWidget()
    form = QFormLayout(opts_widget)
    form.setContentsMargins(0, 0, 0, 0)
    combo_backend = QComboBox()
    backend_labels = {
        "auto": tr("optiscaler.backend_auto"),
        "fsr3": tr("optiscaler.backend_fsr3"),
        "fsr22": tr("optiscaler.backend_fsr22"),
        "fsr21": tr("optiscaler.backend_fsr21"),
        "xess": tr("optiscaler.backend_xess"),
        "dlss": tr("optiscaler.backend_dlss"),
    }
    for b in OPTISCALER_BACKENDS:
        combo_backend.addItem(backend_labels.get(b, b), b)
    form.addRow(tr("optiscaler.backend_label"), combo_backend)

    combo_proxy = QComboBox()
    for dll in OPTISCALER_PROXY_DLLS:
        label = tr("optiscaler.proxy_dxgi") if dll == "dxgi" else f"{dll}.dll"
        combo_proxy.addItem(label, dll)
    form.addRow(tr("optiscaler.proxy_label"), combo_proxy)

    fg_combo = QComboBox()
    fg_labels = {
        "auto": tr("optiscaler.fg_auto"),
        "nofg": tr("optiscaler.fg_nofg"),
        "optifg": tr("optiscaler.fg_optifg"),
        "nukems": tr("optiscaler.fg_nukems"),
    }
    for fg in OPTISCALER_FG_MODES:
        fg_combo.addItem(fg_labels.get(fg, fg), fg)
    form.addRow(tr("optiscaler.fg_label"), fg_combo)

    spoof_combo = QComboBox()
    spoof_labels = {
        "auto": tr("optiscaler.spoof_auto"),
        "true": tr("optiscaler.spoof_true"),
        "false": tr("optiscaler.spoof_false"),
    }
    for sp in OPTISCALER_SPOOF_MODES:
        spoof_combo.addItem(spoof_labels.get(sp, sp), sp)
    form.addRow(tr("optiscaler.spoof_label"), spoof_combo)

    chk_overlay_menu = WrapCheckBox(tr("optiscaler.overlay_menu_label"))
    chk_overlay_menu.setChecked(True)
    form.addRow("", chk_overlay_menu)
    lay.addWidget(opts_widget)

    lbl_progress = note_label()
    lbl_progress.setVisible(False)
    lay.addWidget(lbl_progress)

    btn_install = QPushButton(tr("optiscaler.btn_install"))
    btn_remove = QPushButton(tr("optiscaler.btn_remove"))
    btn_remove.setObjectName("dangerBtn")
    buttons = QHBoxLayout()
    buttons.addWidget(btn_install)
    buttons.addWidget(btn_remove)
    buttons.addStretch()
    lay.addLayout(buttons)


    def _on_state_refreshed(
        req_id: int,
        st_now: object,
        recommended: str = "",
        compatible: bool = True,
        tier: str = "verified",
    ) -> None:
        if (
            not dlg_alive() or win._closing_pending or operation["busy"]
            or req_id != operation["refresh_id"]
        ):
            return
        if st_now is None and not compatible:
            lbl_state.setText(
                tr("optiscaler.state_not_supported_no_upscaler")
                if tier == "no_upscaler"
                else tr("optiscaler.state_not_supported")
            )
            opts_widget.setVisible(False)
            btn_install.setVisible(False)
            btn_install.setEnabled(False)
            btn_remove.setVisible(False)
            btn_remove.setEnabled(False)
            return
        opts_widget.setVisible(True)
        btn_install.setVisible(True)
        btn_install.setEnabled(True)
        btn_remove.setVisible(True)
        if isinstance(st_now, OptiScalerState) and not st_now.complete:
            # A crash/kill left a half-done install: "Remove" undoes it and restores the originals.
            lbl_state.setText(tr("optiscaler.state_incomplete"))
            btn_remove.setEnabled(True)
        elif isinstance(st_now, OptiScalerState):
            lbl_state.setText(
                tr("optiscaler.state_needs_repair")
                if st_now.needs_repair
                else tr(
                    "optiscaler.state_installed",
                    proxy=f"{st_now.proxy_dll}.dll",
                    backend=st_now.backend,
                    version=st_now.version or "-",
                )
            )
            b_idx = combo_backend.findData(st_now.backend)
            if b_idx >= 0:
                combo_backend.setCurrentIndex(b_idx)
            p_idx = combo_proxy.findData(recommended if st_now.needs_repair else st_now.proxy_dll)
            if p_idx >= 0:
                combo_proxy.setCurrentIndex(p_idx)
            fg_raw = getattr(st_now, "fg_mode", "auto") or "auto"
            fg_norm = "auto" if fg_raw == "default" else fg_raw
            fg_idx = fg_combo.findData(fg_norm)
            if fg_idx >= 0:
                fg_combo.setCurrentIndex(fg_idx)
            sp_idx = spoof_combo.findData(getattr(st_now, "spoof_mode", "auto") or "auto")
            if sp_idx >= 0:
                spoof_combo.setCurrentIndex(sp_idx)
            chk_overlay_menu.setChecked(bool(getattr(st_now, "overlay_menu", True)))
            btn_remove.setEnabled(True)
        else:
            lbl_state.setText(tr("optiscaler.state_not_installed"))
            btn_remove.setEnabled(False)
            r_idx = combo_proxy.findData(recommended) if recommended else -1
            if r_idx >= 0:
                combo_proxy.setCurrentIndex(r_idx)
                combo_proxy.setToolTip(tr("optiscaler.proxy_recommended", proxy=f"{recommended}.dll"))
            # Not installed yet: start from the upscaler that suits the GPU this game runs on.
            game_gpu = hardware().game_gpu()
            b_idx = combo_backend.findData(recommended_upscaler(game_gpu))
            if b_idx >= 0 and combo_backend.currentData() == "auto":
                combo_backend.setCurrentIndex(b_idx)
                if game_gpu is not None:
                    combo_backend.setToolTip(tr("optiscaler.backend_for_gpu", name=game_gpu.name or game_gpu.vendor))

    def _refresh_state_ui() -> None:
        from ..optiscaler import check_optiscaler_compatibility

        game_exe = exe_path
        assert game_exe is not None
        game_root = getattr(obj, "game_dir", None)
        if game_root is None and isinstance(obj, ShortcutEntry):
            raw_dir = obj.start_dir.strip().strip('"')
            game_root = Path(raw_dir) if raw_dir else None
        operation["refresh_id"] += 1
        req_id = operation["refresh_id"]

        class _OptiRefreshWorker(QThread):
            ready = Signal(int, object, str, bool, str)

            def run(self) -> None:
                state = inspect_optiscaler_state(game_exe)
                compat = check_optiscaler_compatibility(game_exe, game_root)
                proxy = compat.recommended_proxy
                if state is not None and not compat.installed_state:
                    proxy, _notes = recommend_proxy(game_exe, game_root, state)
                self.ready.emit(
                    req_id,
                    state,
                    proxy,
                    compat.compatible or state is not None,
                    compat.tier,
                )

        refresh_worker = _OptiRefreshWorker()
        win._track_worker(refresh_worker)
        refresh_worker.ready.connect(_on_state_refreshed)
        refresh_worker.start()

    def _set_busy(busy: bool, status_text: str = "") -> None:
        operation["busy"] = busy
        if not dlg_alive():
            return
        combo_backend.setEnabled(not busy)
        combo_proxy.setEnabled(not busy)
        fg_combo.setEnabled(not busy)
        spoof_combo.setEnabled(not busy)
        chk_overlay_menu.setEnabled(not busy)
        btn_install.setEnabled(not busy)
        if on_busy is not None:
            on_busy(busy)
        if busy:
            btn_remove.setEnabled(False)
            lbl_progress.setText(status_text)
            lbl_progress.setVisible(True)
        else:
            lbl_progress.setVisible(False)
            _refresh_state_ui()

    def _current_winedll() -> str:
        if kind == "standalone":
            return str(getattr(obj, "winedlloverrides", "") or "")
        if kind == "external":
            from ..external_actions import load_external_launch_presets
            from ..launcher_scan import ExternalLauncherGame

            if isinstance(obj, ExternalLauncherGame):
                return str(_parse_launch_preset_state(load_external_launch_presets(obj))["winedll"])
        return str(_parse_launch_preset_state(current_steam_opts)["winedll"])

    def _apply_winedll_to_opts(cur_opts: str, winedll: str) -> str:
        return apply_presets(cur_opts, winedlloverrides=winedll)

    def _apply_winedll_update(
        new_winedll: str,
        done_msg: str,
        *,
        previous_proxy: str = "",
        new_proxy: str = "",
    ) -> None:
        nonlocal current_steam_opts
        parent_win = dlg if dlg_alive() else win
        if kind == "standalone" and isinstance(obj, StandaloneGame):
            cur_opts = str(obj.launch_options or "")
            try:
                updated = update_standalone_launch_options(
                    obj.game_dir,
                    winedlloverrides=new_winedll,
                    launch_options=cur_opts,
                )
            except Exception as exc:
                _set_busy(False)
                if not win._closing_pending:
                    PlainMessageBox.critical(parent_win, __app_name__, tr("optiscaler.error", err=str(exc)))
                return
            obj.winedlloverrides = updated.winedlloverrides
            if on_saved is not None:
                on_saved(updated.launch_options)
            win._refresh_shortcuts()
            _set_busy(False)
            win.status_label.setText(done_msg)
            if not win._closing_pending:
                PlainMessageBox.information(parent_win, __app_name__, done_msg)
            return

        if kind == "external":
            from ..external_actions import load_external_launch_presets, save_external_launch_presets
            from ..launcher_scan import ExternalLauncherGame

            if not isinstance(obj, ExternalLauncherGame):
                _set_busy(False)
                return
            cur_opts = load_external_launch_presets(obj)
            new_opts = _apply_winedll_to_opts(cur_opts, new_winedll)
            try:
                save_external_launch_presets(obj, new_opts)
            except Exception as exc:
                _set_busy(False)
                if not win._closing_pending:
                    PlainMessageBox.critical(parent_win, __app_name__, tr("optiscaler.error", err=str(exc)))
                return
            if on_saved is not None:
                on_saved(new_opts)
            _set_busy(False)
            win.status_label.setText(done_msg)
            if not win._closing_pending:
                PlainMessageBox.information(parent_win, __app_name__, done_msg)
            return

        if not isinstance(obj, ShortcutEntry) or win.paths is None:
            _set_busy(False)
            return
        paths = win.paths
        entry = obj

        new_opts = _apply_winedll_to_opts(current_steam_opts, new_winedll)

        def _queue_steam_winedll() -> None:
            nonlocal current_steam_opts
            if not win.enqueue_vdf_edit(
                QueuedVdfEdit(
                    f"set_launch_options:{entry.appid_u32}", "set_launch_options",
                    entry.appid_u32, entry.app_name,
                    {"launch_options": new_opts, "expected_launch_options": current_steam_opts},
                ),
                trigger_watch=win.should_queue_vdf_edits(),
            ):
                _set_busy(False)
                return
            current_steam_opts = new_opts
            if on_saved is not None:
                on_saved(new_opts)
            _set_busy(False)
            if not win._closing_pending:
                win.status_label.setText(tr("vdf_queue.enqueued", name=entry.app_name))

        if managed is not None:
            try:
                current = next((g for g in list_standalone_games() if g.game_dir == managed.game_dir), managed)
                dll = current.winedlloverrides
                if previous_proxy and previous_proxy != new_proxy:
                    dll = remove_winedlloverride(dll, previous_proxy)
                if new_proxy:
                    dll = merge_winedlloverride(dll, new_proxy, "n,b")
                update_standalone_launch_options(
                    current.game_dir, winedlloverrides=dll, launch_options=current.launch_options,
                )
            except Exception as exc:
                _set_busy(False)
                if not win._closing_pending:
                    PlainMessageBox.critical(parent_win, __app_name__, tr("optiscaler.error", err=str(exc)))
                return

        def _proceed_steam_winedll() -> None:
            if win._closing_pending:
                _queue_steam_winedll()
                return

            def _write() -> None:
                if not update_shortcut_launch_options(paths, entry.appid_u32, new_opts):
                    raise RuntimeError(tr("add.steam_missing"))

            win._begin_busy()
            steam_worker = SteamOpWorker(_write, need_steam_closed=True)
            win._track_worker(steam_worker)
            steam_worker.status.connect(win.status_label.setText)

            def _steam_ok(_res: object) -> None:
                nonlocal current_steam_opts
                win._end_busy()
                win._refresh_shortcuts()
                current_steam_opts = new_opts
                if on_saved is not None:
                    on_saved(new_opts)
                _set_busy(False)
                win.status_label.setText(done_msg)
                if not win._closing_pending:
                    PlainMessageBox.information(dlg if dlg_alive() else win, __app_name__, done_msg)

            def _steam_err(err: str) -> None:
                win._end_busy()
                _queue_steam_winedll()
                if not win._closing_pending:
                    PlainMessageBox.critical(dlg if dlg_alive() else win, __app_name__, tr("optiscaler.error", err=err))

            steam_worker.finished_ok.connect(_steam_ok)
            steam_worker.failed.connect(_steam_err)
            steam_worker.start()

        if win.should_queue_vdf_edits():
            _queue_steam_winedll()
        else:
            win._confirm_close_steam_async(
                _proceed_steam_winedll, on_cancelled=_queue_steam_winedll, parent=parent_win, alive_fn=dlg_alive,
            )

    class _OptiScalerOpWorker(QThread):
        status = Signal(str)
        finished_ok = Signal(object)
        conflict = Signal(str)
        failed = Signal(str)

        def __init__(self, fn: Callable[[Callable[[str, int | None], None]], object]) -> None:
            super().__init__()
            self._fn = fn

        def run(self) -> None:
            def _emit_status(msg: str, _pct: int | None = None) -> None:
                self.status.emit(msg)

            try:
                res = self._fn(_emit_status)
                self.finished_ok.emit(res)
            except OptiScalerConflictError as exc:
                self.conflict.emit(str(exc.existing_path))
            except Exception as exc:
                self.failed.emit(_format_worker_error(exc))

    def _snapshot_optiscaler_prefix(reason: str, auto_snap_enabled: bool) -> None:
        try:
            prefix_dir, _ = resolve_game_prefix(kind, obj, win.paths)
        except Exception:
            return
        g_dir = managed.game_dir if managed is not None else getattr(obj, "game_dir", None)
        win._auto_snapshot_if_enabled(
            prefix_dir,
            title_name,
            reason,
            "optiscaler",
            enabled=auto_snap_enabled,
            game_dir=g_dir if isinstance(g_dir, Path) else None,
        )

    def _on_operation_error(err: str) -> None:
        win.status_label.setText(tr("status.ready"))
        _set_busy(False)
        if not win._closing_pending:
            PlainMessageBox.critical(dlg if dlg_alive() else win, __app_name__, tr("optiscaler.error", err=err))

    def _start_install(overwrite_existing: bool) -> None:
        if operation["busy"]:
            return
        if not overwrite_existing:
            game_dir = managed.game_dir if managed is not None else getattr(obj, "game_dir", None)
            compat = check_optiscaler_compatibility(exe_path, game_dir if isinstance(game_dir, Path) else None)
            if not compat.compatible and compat.tier in ("no_upscaler", "unsupported_api"):
                answer = PlainMessageBox.question(
                    dlg,
                    __app_name__,
                    tr("optiscaler.confirm_no_upscaler")
                    if compat.tier == "no_upscaler"
                    else tr("optiscaler.confirm_unsupported_api"),
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No,
                )
                if answer != QMessageBox.StandardButton.Yes:
                    return
        proxy_dll = str(combo_proxy.currentData() or "dxgi")
        backend = str(combo_backend.currentData() or "auto")
        fg_mode = str(fg_combo.currentData() or "auto")
        spoof_mode = str(spoof_combo.currentData() or "auto")
        overlay_menu = chk_overlay_menu.isChecked()
        auto_snap_enabled = win._is_auto_snapshot_enabled()
        _set_busy(True, tr("optiscaler.installing"))
        win.status_label.setText(tr("optiscaler.installing"))

        def _do_install(cb: Callable[[str, int | None], None]) -> object:
            prev_state = inspect_optiscaler_state(exe_path)
            _snapshot_optiscaler_prefix("optiscaler-install", auto_snap_enabled)
            try:
                pfx_dir, _ = resolve_game_prefix(kind, obj, win.paths)
            except Exception:
                pfx_dir = None
            state = install_optiscaler_for_game(
                exe_path,
                proxy_dll=proxy_dll,
                backend=backend,
                fg_mode=fg_mode,
                spoof_mode=spoof_mode,
                overlay_menu=overlay_menu,
                overwrite_existing=overwrite_existing,
                progress_cb=cb,
                prefix_dir=pfx_dir,
                game_name=title_name,
                auto_snapshot=auto_snap_enabled,
            )
            return state, prev_state

        worker = _OptiScalerOpWorker(_do_install)
        win._track_worker(worker)

        def _on_status(msg: str) -> None:
            win.status_label.setText(msg)
            if dlg_alive():
                lbl_progress.setText(msg)

        def _on_conflict(existing_path: str) -> None:
            win.status_label.setText(tr("status.ready"))
            _set_busy(False)
            if win._closing_pending:
                return
            if ask_yes_no(
                dlg if dlg_alive() else win,
                tr("optiscaler.conflict_confirm", path=existing_path),
            ) and dlg_alive():
                _start_install(True)

        def _on_ok(res: object) -> None:
            win.status_label.setText(tr("status.ready"))
            if not isinstance(res, tuple) or len(res) != 2:
                _set_busy(False)
                return
            state, prev_state = res
            if not isinstance(state, OptiScalerState):
                _set_busy(False)
                return
            previous = prev_state.proxy_dll if isinstance(prev_state, OptiScalerState) else ""
            new_winedll = swap_proxy_override(_current_winedll(), previous, state.proxy_dll)
            done_msg = tr(
                "optiscaler.install_done",
                proxy=f"{state.proxy_dll}.dll",
                backend=state.backend,
                version=state.version or "-",
            )
            _apply_winedll_update(new_winedll, done_msg, previous_proxy=previous, new_proxy=state.proxy_dll)

        worker.status.connect(_on_status)
        worker.conflict.connect(_on_conflict)
        worker.finished_ok.connect(_on_ok)
        worker.failed.connect(_on_operation_error)
        worker.start()

    def _on_remove() -> None:
        if operation["busy"]:
            return
        if not ask_yes_no(dlg if dlg_alive() else win, tr("optiscaler.remove_confirm")):
            return
        auto_snap_enabled = win._is_auto_snapshot_enabled()
        _set_busy(True, tr("optiscaler.removing"))
        win.status_label.setText(tr("optiscaler.removing"))

        def _do_remove(_cb: Callable[[str, int | None], None]) -> object:
            _snapshot_optiscaler_prefix("optiscaler-remove", auto_snap_enabled)
            return uninstall_optiscaler_for_game(exe_path)

        worker = _OptiScalerOpWorker(_do_remove)
        win._track_worker(worker)

        def _on_ok(res: object) -> None:
            win.status_label.setText(tr("status.ready"))
            state = getattr(res, "state", None)
            new_winedll = swap_proxy_override(_current_winedll(), state.proxy_dll if state is not None else "", "")
            _apply_winedll_update(
                new_winedll, tr("optiscaler.remove_done"), previous_proxy=state.proxy_dll if state is not None else "",
            )

        worker.finished_ok.connect(_on_ok)
        worker.failed.connect(_on_operation_error)
        worker.start()

    btn_install.clicked.connect(lambda: _start_install(False))
    btn_remove.clicked.connect(_on_remove)
    _refresh_state_ui()
    return panel
