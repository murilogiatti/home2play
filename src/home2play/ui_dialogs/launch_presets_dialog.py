"""Launch options presets dialog and library launch options editor."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

import shiboken6
from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__
from ..external_actions import load_external_launch_presets, save_external_launch_presets
from ..hardware import hardware
from ..i18n import tr
from ..launch_options import merge_winedlloverride, remove_winedlloverride
from ..launch_presets import (
    DLL_OVERRIDE_MODES,
    HIDE,
    OFF,
    OK,
    TOGGLES,
    apply_presets,
    availability,
    parse_presets,
    parse_winedlloverrides,
    proton_supports_wayland,
)
from ..launcher_scan import ExternalLauncherGame
from ..modes import feature_note, mode_of_kind
from ..optiscaler import inspect_optiscaler_state
from ..runtime_manager import (
    ensure_mangohud,
    official_mangohud_installed,
    system_mangohud_installed,
)
from ..standalone import StandaloneGame, merge_dll_overrides, update_standalone_launch_options
from ..steam_vdf import ShortcutEntry, update_shortcut_launch_options
from ..ui_cards import (
    PlainMessageBox,
    _dialog_guard,
    _dialog_parent,
    _parse_launch_preset_state,
    _resolve_game_exe_path,
    ask_yes_no,
    note_label,
    section_card,
)
from ..ui_kit import Collapsible, WrapCheckBox
from ..ui_workers import SteamOpWorker
from ..vdf_queue import QueuedVdfEdit

if TYPE_CHECKING:
    from ..ui import MainWindow


@dataclass
class LaunchOptions:
    widget: QWidget
    raw: QLineEdit
    dll: QLineEdit
    set_options: Callable[[str, str], None]
    refresh_recommendations: Callable[[], None]

    def values(self) -> tuple[str, str]:
        return self.raw.text().strip(), self.dll.text().strip()


def build_launch_options(
    win: MainWindow,
    dlg: QDialog,
    kind: str,
    initial_opts: str,
    initial_winedll: str,
    game_obj: object | None = None,
    mode: str | None = None,
    *,
    proton_control: QWidget | None = None,
    extra_options: QWidget | None = None,
    more: Callable[[QWidget, QVBoxLayout, LaunchOptions], None] | None = None,
) -> LaunchOptions:
    """Shared launch controls for a new or installed game."""
    mangohud_note = feature_note("mangohud", mode or mode_of_kind(kind))
    opts_now = initial_opts or ""
    winedll_now = initial_winedll or ""
    # Steam and external games keep WINEDLLOVERRIDES in the launch line; Standalone in its own field,
    # so a token found in a Standalone line moves to the field (the launcher would merge it anyway).
    dll_in_line = kind in ("steam", "external")
    dll_arg = None if dll_in_line else ""
    st = _parse_launch_preset_state(opts_now)
    extracted_dll = str(st.get("winedll") or "").strip()
    if not dll_in_line and extracted_dll:
        winedll_now = merge_dll_overrides(winedll_now, extracted_dll) if winedll_now.strip() else extracted_dll
    if not dll_in_line:
        try:
            opts_now = apply_presets(opts_now, winedlloverrides="")
        except ValueError:
            pass
    if mangohud_note and st["mangohud"]:  # a Steam-mode game keeps MangoHud from an older version
        try:
            opts_now = apply_presets(opts_now, mangohud=False, winedlloverrides=dll_arg)
        except ValueError:
            pass

    pane = QWidget(dlg)
    layout = QVBoxLayout(pane)
    layout.setContentsMargins(0, 0, 0, 0)
    quick = QFormLayout()
    if proton_control is not None:
        quick.addRow(tr("configure.lbl_current_proton"), proton_control)
    layout.addLayout(quick)
    # Every section is always shown, one card after another; the dialog scrolls.
    details = QWidget(pane)
    details_layout = QVBoxLayout(details)
    details_layout.setContentsMargins(0, 0, 0, 0)
    details_layout.setSpacing(10)
    layout.addWidget(details)
    current: dict[str, QVBoxLayout] = {}

    section_cards: list[tuple[QWidget, QVBoxLayout]] = []

    def _section(text: str, *, target: QVBoxLayout | None = None) -> None:
        card, card_lay, _top = section_card(text)
        card_lay.setSpacing(4)
        (target or details_layout).addWidget(card)
        current["lay"] = card_lay
        section_cards.append((card, card_lay))

    def _add(widget: QWidget) -> None:
        current["lay"].addWidget(widget)

    def _muted_hint(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("MutedText")
        lbl.setWordWrap(True)
        lbl.setContentsMargins(20, 0, 0, 4)
        return lbl

    chk_mh = WrapCheckBox(tr("opt.mangohud"))
    chk_mh.setChecked(bool(st["mangohud"]) and not mangohud_note)
    chk_mh.setEnabled(not mangohud_note)

    mh_level_row = QHBoxLayout()
    mh_level_row.setContentsMargins(20, 0, 0, 4)
    mh_level_lbl = QLabel(tr("launch.mangohud_level_label"))
    mh_level_combo = QComboBox()
    mh_level_combo.addItem(tr("launch.mangohud_level_default"), 0)
    mh_level_combo.addItem(tr("launch.mangohud_level_1"), 1)
    mh_level_combo.addItem(tr("launch.mangohud_level_2"), 2)
    mh_level_combo.addItem(tr("launch.mangohud_level_3"), 3)
    mh_level_combo.addItem(tr("launch.mangohud_level_4"), 4)
    mh_idx = mh_level_combo.findData(st["mh_level"])
    if mh_idx >= 0:
        mh_level_combo.setCurrentIndex(mh_idx)
    mh_level_combo.setEnabled(chk_mh.isChecked())
    mh_level_row.addWidget(mh_level_lbl)
    mh_level_row.addWidget(mh_level_combo, 1)

    mh_extra_row = QHBoxLayout()
    mh_extra_row.setContentsMargins(20, 0, 0, 4)
    mh_pos_lbl = QLabel(tr("launch.mangohud_position_label"))
    mh_pos_combo = QComboBox()
    mh_pos_combo.addItem(tr("launch.mangohud_pos_auto"), "")
    mh_pos_combo.addItem(tr("launch.mangohud_pos_top_center"), "top-center")
    mh_pos_combo.addItem(tr("launch.mangohud_pos_top_left"), "top-left")
    mh_pos_combo.addItem(tr("launch.mangohud_pos_top_right"), "top-right")
    mh_pos_combo.addItem(tr("launch.mangohud_pos_bottom_left"), "bottom-left")
    mh_pos_combo.addItem(tr("launch.mangohud_pos_bottom_right"), "bottom-right")
    pos_idx = mh_pos_combo.findData(st.get("mh_position", ""))
    if pos_idx >= 0:
        mh_pos_combo.setCurrentIndex(pos_idx)
    mh_pos_combo.setEnabled(chk_mh.isChecked())

    mh_extra_row.addWidget(mh_pos_lbl)
    mh_extra_row.addWidget(mh_pos_combo, 1)

    mh_opts_col = QVBoxLayout()
    mh_opts_col.setContentsMargins(0, 0, 0, 0)
    mh_opts_col.setSpacing(2)
    mh_opts_col.addLayout(mh_level_row)
    mh_opts_col.addLayout(mh_extra_row)

    profile = hardware()

    chk_debug = WrapCheckBox(tr("opt.debug_log"))
    chk_debug.setChecked(bool(st.get("debug_log")))

    chk_w3d = WrapCheckBox(tr("opt.wined3d"))
    chk_w3d.setChecked(bool(st["wined3d"]))
    chk_fsync = WrapCheckBox(tr("opt.no_fsync"))
    chk_fsync.setChecked(bool(st["no_fsync"]))
    chk_dxgi = WrapCheckBox(tr("opt.dxgi"))
    chk_dxgi.setChecked(remove_winedlloverride(winedll_now, "dxgi") != winedll_now)

    st_all = parse_presets(opts_now)
    # A plain name on the box; what it does, when to use it and the variable it sets underneath.
    toggle_texts = {  # label, caption
        "local_shader_cache": (tr("opt.local_shader_cache"), tr("opt.local_shader_cache_hint")),
        "disable_nvapi": (tr("opt.disable_nvapi"), tr("opt.disable_nvapi_hint")),
        "hide_nvidia_gpu": (tr("opt.hide_nvidia_gpu"), tr("opt.hide_nvidia_gpu_hint")),
        "vendor_amd": (tr("opt.vendor_amd"), tr("opt.vendor_amd_hint")),
        "descriptor_heap": (tr("opt.descriptor_heap"), tr("opt.descriptor_heap_hint")),
        "hdr": (tr("opt.hdr"), tr("opt.hdr_hint")),
        "no_ntsync": (tr("opt.no_ntsync"), tr("opt.no_ntsync_hint")),
        "wayland": (tr("opt.wayland"), tr("opt.wayland_hint")),
    }
    toggle_checks: dict[str, QCheckBox] = {}
    for toggle in TOGGLES:
        chk = WrapCheckBox(toggle_texts[toggle.key][0])
        chk.setChecked(bool(st_all.get(toggle.key)))
        toggle_checks[toggle.key] = chk
    # UMU-Proton 11 ignores PROTON_ENABLE_WAYLAND; disable unless compatible (or already set so user can turn off).
    proton_hint = ""
    if kind == "standalone":
        proton_hint = str(getattr(game_obj, "proton_dir", "") or "umu-proton")
    if not proton_supports_wayland(proton_hint) and not toggle_checks["wayland"].isChecked():
        toggle_checks["wayland"].setEnabled(False)
        toggle_checks["wayland"].setToolTip(tr("opt.wayland_umu_unsupported"))

    winedll_lbl = QLabel(tr("launch.winedlloverrides_label"))
    winedll_edit = QLineEdit(winedll_now)

    dll_name_input = QLineEdit()
    dll_name_input.setPlaceholderText(tr("launch.dll_add_placeholder"))
    dll_mode_labels = {
        "n,b": tr("launch.dll_mode_n_b"),
        "b,n": tr("launch.dll_mode_b_n"),
        "n": tr("launch.dll_mode_n"),
        "b": tr("launch.dll_mode_b"),
    }
    dll_mode_combo = QComboBox()
    for mode in DLL_OVERRIDE_MODES:
        dll_mode_combo.addItem(dll_mode_labels[mode], mode)
    btn_dll_add = QPushButton(tr("launch.dll_btn_add"))
    btn_dll_remove = QPushButton(tr("launch.dll_btn_remove"))

    def _add_dll_entry() -> None:
        raw_name = dll_name_input.text().strip().removesuffix(".dll").removesuffix(".DLL")
        if not raw_name or any(ch in raw_name for ch in ("=", ";", " ", "\t")):
            return
        mode = str(dll_mode_combo.currentData() or "n,b")
        winedll_edit.setText(merge_winedlloverride(winedll_edit.text(), raw_name, mode))
        dll_name_input.clear()

    def _remove_dll_entry() -> None:
        raw_name = dll_name_input.text().strip().removesuffix(".dll").removesuffix(".DLL")
        if raw_name:
            winedll_edit.setText(remove_winedlloverride(winedll_edit.text(), raw_name))
            dll_name_input.clear()
            return
        entries = parse_winedlloverrides(winedll_edit.text())
        if entries:
            winedll_edit.setText(remove_winedlloverride(winedll_edit.text(), entries[-1][0]))

    btn_dll_add.clicked.connect(_add_dll_entry)
    btn_dll_remove.clicked.connect(_remove_dll_entry)
    dll_name_input.returnPressed.connect(_add_dll_entry)
    dll_editor_widget = QWidget()
    dll_editor_row = QHBoxLayout(dll_editor_widget)
    dll_editor_row.setContentsMargins(0, 0, 0, 0)
    dll_editor_row.setSpacing(6)
    dll_editor_row.addWidget(dll_name_input, 1)
    dll_editor_row.addWidget(dll_mode_combo)
    dll_editor_row.addWidget(btn_dll_add)
    dll_editor_row.addWidget(btn_dll_remove)

    wined3d_warn = note_label(tr("launch.wined3d_vulkan_warn"), "UnavailableBanner")
    wined3d_warn.setVisible(False)

    raw_edit = QLineEdit(opts_now)
    raw_edit.setObjectName("gameLaunchOptions")

    syncing = {"active": False}

    def _update_wined3d_warning() -> None:
        if not chk_w3d.isChecked():
            wined3d_warn.setVisible(False)
            return
        wined3d_warn.setVisible(chk_dxgi.isChecked())  # DXGI/OptiScaler need DXVK, which wined3d turns off

    def _apply_optiscaler_dxgi_guard(opt_st: object | None) -> None:
        if not dlg_alive():
            return
        if opt_st is not None and getattr(opt_st, "proxy_dll", None) == "dxgi":
            chk_dxgi.setChecked(True)
            chk_dxgi.setEnabled(False)
            chk_dxgi.setToolTip(tr("launch.dxgi_optiscaler_locked"))
        else:
            chk_dxgi.setEnabled(True)
            chk_dxgi.setToolTip("")

    def _update_optiscaler_dxgi_guard() -> None:
        if game_obj is None:
            return
        exe_p = _resolve_game_exe_path(kind, game_obj)

        class _OptiStateWorker(QThread):
            ready = Signal(object)

            def run(self) -> None:
                opt_st = (
                    inspect_optiscaler_state(exe_p)
                    if exe_p is not None and exe_p.parent.is_dir()
                    else None
                )
                self.ready.emit(opt_st)

        worker = _OptiStateWorker()
        win._track_worker(worker)
        worker.ready.connect(_apply_optiscaler_dxgi_guard)
        worker.start()

    checks = {
        "mangohud": chk_mh, "wined3d": chk_w3d, "no_fsync": chk_fsync,
        "debug_log": chk_debug, **toggle_checks,
    }

    def _widget_state() -> dict[str, object]:
        return {
            **{key: chk.isChecked() for key, chk in checks.items()},
            "mh_level": mh_level_combo.currentData(),
            "mh_position": str(mh_pos_combo.currentData() or ""),
        }

    previous = _widget_state()

    def _sync_preview() -> None:
        mh_level_combo.setEnabled(chk_mh.isChecked())
        mh_pos_combo.setEnabled(chk_mh.isChecked())
        if syncing["active"]:
            return
        state = _widget_state()
        changes = {key: value for key, value in state.items() if value != previous[key]}
        if not changes:
            return
        try:
            opts = raw_edit.text()
            if mangohud_note:
                changes["mangohud"] = False
            raw_edit.setText(apply_presets(
                opts, {**parse_presets(opts), **changes}, winedlloverrides=dll_arg,
            ))
        except ValueError:
            return
        previous.update(state)
        _update_wined3d_warning()

    def _on_dxgi_toggled(checked: bool) -> None:
        if syncing["active"]:
            return
        cur_dll = winedll_edit.text()
        new_dll = (
            merge_winedlloverride(cur_dll, "dxgi", "n,b")
            if checked
            else remove_winedlloverride(cur_dll, "dxgi")
        )
        winedll_edit.setText(new_dll)

    def _on_winedll_text_changed(text: str) -> None:
        if syncing["active"]:
            return
        syncing["active"] = True
        try:
            has_dxgi = remove_winedlloverride(text, "dxgi") != text
            chk_dxgi.setChecked(has_dxgi)
            if dll_in_line:
                raw_edit.setText(apply_presets(raw_edit.text(), winedlloverrides=text.strip()))
        except ValueError:
            pass
        finally:
            syncing["active"] = False

    def _on_raw_text_changed() -> None:
        _update_wined3d_warning()

    dlg_alive = _dialog_guard(dlg)

    def _add_tool_preset(
        chk: QCheckBox, hint_text: str, bin_name: str, extra_row: QLayout | None = None, blocked_note: str = "",
    ) -> None:
        chk.toggled.connect(_sync_preview)
        _add(chk)
        _add(_muted_hint(blocked_note or hint_text))
        if extra_row is not None:
            current["lay"].addLayout(extra_row)
        if blocked_note:
            return  # the mode does not use this tool: nothing to install
        available = official_mangohud_installed() or system_mangohud_installed()
        if not available:
            warn_row = QWidget()
            warn_lay = QHBoxLayout(warn_row)
            warn_lay.setContentsMargins(20, 0, 0, 4)
            warn_lay.setSpacing(8)
            warn_lbl = note_label(tr("launch.mangohud_official_missing"), "WarningText")
            warn_lay.addWidget(warn_lbl, 1)

            install_btn = QPushButton(tr("launch.btn_install_bin", bin=bin_name))

            def _on_install_bin() -> None:
                if ask_yes_no(dlg, tr("launch.mangohud_official_confirm")):
                    _start_install(_do_install_official_mangohud)

            def _do_install_official_mangohud() -> tuple[bool, str]:
                try:
                    ensure_mangohud(force_update=True)
                except Exception as exc:
                    return False, str(exc)
                return True, ""

            def _start_install(job: Callable[[], tuple[bool, str]]) -> None:
                install_btn.setEnabled(False)
                install_btn.setText(tr("launch.installing_bin", bin=bin_name))
                win.status_label.setText(tr("launch.installing_bin", bin=bin_name))

                def _on_pkg_done(ok: bool, out: str) -> None:
                    win.status_label.setText(tr("status.ready"))
                    if dlg_alive():
                        install_btn.setEnabled(True)
                        install_btn.setText(tr("launch.btn_install_bin", bin=bin_name))
                    parent_win = dlg if dlg_alive() else win
                    if win._closing_pending:
                        return
                    if ok:
                        if dlg_alive():
                            warn_row.setVisible(False)
                        PlainMessageBox.information(
                            parent_win, __app_name__, tr("launch.install_bin_done", bin=bin_name)
                        )
                    else:
                        PlainMessageBox.warning(
                            parent_win, __app_name__, tr("launch.install_bin_error", bin=bin_name, err=out)
                        )

                def _on_pkg_err(err: str) -> None:
                    win.status_label.setText(tr("status.ready"))
                    if dlg_alive():
                        install_btn.setEnabled(True)
                        install_btn.setText(tr("launch.btn_install_bin", bin=bin_name))
                    if not win._closing_pending:
                        PlainMessageBox.warning(
                            dlg if dlg_alive() else win,
                            __app_name__,
                            tr("launch.install_bin_error", bin=bin_name, err=err),
                        )

                win._run_pkexec(
                    job,
                    on_result=_on_pkg_done,
                    on_error=_on_pkg_err,
                )

            install_btn.clicked.connect(_on_install_bin)
            warn_lay.addWidget(install_btn)
            _add(warn_row)

    def _on_opti_saved(new_opts: str) -> None:
        """OptiScaler changed the game's DLL overrides: show them here so OK keeps them."""
        if not dlg_alive():
            return
        if kind == "standalone":
            new_dll = str(getattr(game_obj, "winedlloverrides", "") or "")
        else:
            new_dll = str(parse_presets(new_opts).get("winedll") or "")
        winedll_edit.setText(new_dll)
        _update_optiscaler_dxgi_guard()

    def _add_optiscaler_card() -> None:
        """OptiScaler's own options, right in the list (an installed game only)."""
        from .prefix_tools_dialogs import build_optiscaler_panel

        _section(tr("launch.optiscaler_title"))
        _add(_muted_hint(tr("configure.optiscaler_hint")))
        usable = game_obj is not None and kind in ("steam", "standalone", "external")
        if usable:
            assert game_obj is not None
            _add(build_optiscaler_panel(win, dlg, kind, game_obj, on_saved=_on_opti_saved))
        else:
            _add(note_label(tr("launch.optiscaler_after_install")))

    _section(tr("launch.section_performance"))
    _add_tool_preset(chk_mh, tr("opt.mangohud_hint"), "mangohud", extra_row=mh_opts_col, blocked_note=mangohud_note)
    mh_level_combo.currentIndexChanged.connect(_sync_preview)
    mh_pos_combo.currentIndexChanged.connect(_sync_preview)

    # Options that depend on the hardware or the Proton: shown, greyed out with the reason, or
    # hidden (another GPU vendor), always judged for the GPU the game runs on.
    ruled: dict[str, tuple[QCheckBox, QLabel, str]] = {}
    reasons = {
        "need_nvidia_driver": tr("launch.need_nvidia_driver"),
        "need_nvidia_595": tr("launch.need_nvidia_595"),
    }

    def _ruled(key: str, chk: QCheckBox, hint_text: str) -> None:
        chk.toggled.connect(_sync_preview)
        hint = _muted_hint(hint_text)
        _add(chk)
        _add(hint)
        ruled[key] = (chk, hint, hint_text)

    def _add_toggles(section: str) -> None:
        for toggle in TOGGLES:
            if toggle.section == section:
                _ruled(toggle.key, toggle_checks[toggle.key], toggle_texts[toggle.key][1])

    def _refresh_rules() -> None:
        game_gpu = profile.game_gpu()
        for key, (chk, hint, normal) in ruled.items():
            state, reason = availability(key, game_gpu, profile)
            on = chk.isChecked()  # an option already on stays usable, so it can be turned off
            chk.setVisible(state != HIDE or on)
            hint.setVisible(state != HIDE or on)
            chk.setEnabled(state == OK or on)
            hint.setText(reasons.get(reason, normal) if state == OFF else normal)
        # A card whose every option is hidden on this GPU goes too (no empty "GPU" card).
        for card, card_lay in section_cards:
            items = (card_lay.itemAt(i) for i in range(card_lay.count()))
            boxes = [item.widget() for item in items if item is not None]
            checks_in = [w for w in boxes if isinstance(w, QCheckBox)]
            others = [w for w in boxes if w is not None and not isinstance(w, (QCheckBox, QLabel))]
            card.setVisible(bool(others) or not checks_in or any(not c.isHidden() for c in checks_in))

    _add_toggles("performance")  # still in Performance

    _section(tr("launch.section_gpu"))
    _add_toggles("gpu")

    _add_optiscaler_card()

    if extra_options is not None:
        details_layout.addWidget(extra_options)
        extra_options.show()

    compat_collapsible = Collapsible(tr("configure.section_compat_fixes"))
    compat_collapsible.setObjectName("compatCollapsible")
    _section(tr("launch.section_compat"), target=compat_collapsible.body_layout)
    for chk, hint in (
        (chk_w3d, tr("opt.wined3d_hint")),
        (chk_fsync, tr("opt.no_fsync_hint")),
    ):
        chk.toggled.connect(_sync_preview)
        _add(chk)
        _add(_muted_hint(hint))
    _add_toggles("compat")
    chk_dxgi.toggled.connect(_on_dxgi_toggled)
    _add(chk_dxgi)
    _add(_muted_hint(tr("opt.dxgi_hint")))
    _add(wined3d_warn)
    details_layout.addWidget(compat_collapsible)

    # Advanced: the debug log and the raw DLL overrides (Wine games only), plus the final launch line.
    adv_collapsible = Collapsible(tr("configure.section_advanced"))
    adv_collapsible.setObjectName("advancedCollapsible")
    _section(tr("launch.section_advanced"), target=adv_collapsible.body_layout)
    chk_debug.toggled.connect(_sync_preview)
    _add(chk_debug)
    _add(_muted_hint(tr("opt.debug_log_hint")))
    _add(winedll_lbl)
    _add(winedll_edit)
    _add(dll_editor_widget)
    _add(_muted_hint(tr("launch.dll_hint")))
    if kind == "standalone":
        _add(note_label(tr("launch.winedll_standalone_note")))
    winedll_edit.textChanged.connect(_on_winedll_text_changed)
    raw_edit.textChanged.connect(_on_raw_text_changed)
    _update_optiscaler_dxgi_guard()
    _update_wined3d_warning()
    _refresh_rules()

    result_card, result_lay, _top = section_card(tr("launch.raw_label"))
    result_lay.setSpacing(4)
    result_lay.addWidget(raw_edit)
    result_lay.addWidget(note_label(tr("launch.raw_hint")))
    if kind == "external":
        result_lay.addWidget(note_label(tr("launch.external_nondestructive_note")))
    adv_collapsible.body_layout.addWidget(result_card)
    details_layout.addWidget(adv_collapsible)

    def set_options(opts: str, dll: str) -> None:
        state = parse_presets(opts)
        syncing["active"] = True
        try:
            for key, chk in checks.items():
                chk.setChecked(bool(state.get(key)))
            mh_level_combo.setCurrentIndex(max(0, mh_level_combo.findData(state.get("mh_level"))))
            mh_pos_combo.setCurrentIndex(max(0, mh_pos_combo.findData(state.get("mh_position"))))
            chk_dxgi.setChecked(remove_winedlloverride(dll, "dxgi") != dll)
            winedll_edit.setText(dll)
            raw_edit.setText(opts)
        finally:
            syncing["active"] = False
        previous.update(_widget_state())
        _refresh_rules()
        _update_wined3d_warning()

    suggestions: QWidget | None = None

    def refresh_recommendations() -> None:
        _load_recommendations()

    def read_raw_edit() -> None:
        opts = raw_edit.text()
        typed_dll = str(parse_presets(opts).get("winedll") or "")
        if dll_in_line:
            dll = typed_dll
        else:
            dll = winedll_edit.text().strip()
            if typed_dll:
                dll = merge_dll_overrides(dll, typed_dll) if dll else typed_dll
                try:
                    opts = apply_presets(opts, winedlloverrides="")
                except ValueError:
                    pass
        set_options(opts, dll)

    raw_edit.editingFinished.connect(read_raw_edit)
    editor = LaunchOptions(pane, raw_edit, winedll_edit, set_options, refresh_recommendations)

    def _load_recommendations() -> None:
        nonlocal suggestions
        if more is None:
            return
        if suggestions is not None:
            details_layout.removeWidget(suggestions)
            suggestions.hide()
            suggestions.deleteLater()
        suggestions = QWidget(details)
        suggestions_layout = QVBoxLayout(suggestions)
        suggestions_layout.setContentsMargins(0, 0, 0, 0)
        details_layout.insertWidget(0, suggestions)
        more(suggestions, suggestions_layout, editor)

    # The Configure dialog refreshes them once the game's Proton is known (Proton changes them);
    # load them anyway if that has not happened shortly after opening (e.g. the lookup failed).
    QTimer.singleShot(3000, pane, lambda: _load_recommendations() if suggestions is None else None)
    return editor


def launch_options_of(obj: object) -> tuple[str, str]:
    """(launch options, WINEDLLOVERRIDES) a game has now."""
    if isinstance(obj, StandaloneGame):
        return obj.launch_options or "", obj.winedlloverrides or ""
    if isinstance(obj, ExternalLauncherGame):
        opts = load_external_launch_presets(obj)
    elif isinstance(obj, ShortcutEntry):
        opts = obj.launch_options or ""
    else:
        return "", ""
    return opts, str(_parse_launch_preset_state(opts)["winedll"])


def save_launch_options(
    win: MainWindow,
    sel: tuple[str, object],
    new_opts: str,
    new_dll: str,
    parent: QWidget | None = None,
    on_saved: Callable[[str], None] | None = None,
    on_failed: Callable[[], None] | None = None,
) -> None:
    """Store a game's new launch options where its mode keeps them (manifest + launch.sh, the
    external launcher, or Steam's shortcut: right away, or queued in Gaming Mode)."""
    kind, obj = sel
    fail = on_failed or (lambda: None)

    def box_parent() -> QWidget:
        if parent is not None and shiboken6.isValid(parent):
            return parent
        return _dialog_parent(win)

    title_name = obj.app_name if isinstance(obj, ShortcutEntry) else str(getattr(obj, "name", ""))
    opts_now = launch_options_of(obj)[0]

    if isinstance(obj, ExternalLauncherGame):
        try:
            save_external_launch_presets(obj, new_opts)
        except Exception as exc:
            PlainMessageBox.critical(box_parent(), __app_name__, str(exc))
            fail()
            return
        msg = tr("launch.saved", name=title_name)
        win.status_label.setText(msg)
        if on_saved is not None:
            on_saved(new_opts)
        if on_failed is None and not win._closing_pending:
            PlainMessageBox.information(box_parent(), __app_name__, msg)
        return

    if isinstance(obj, StandaloneGame):
        try:
            updated = update_standalone_launch_options(
                obj.game_dir,
                winedlloverrides=new_dll,
                launch_options=new_opts,
            )
            obj.launch_options = updated.launch_options
            obj.winedlloverrides = updated.winedlloverrides
        except Exception as exc:
            PlainMessageBox.critical(box_parent(), __app_name__, str(exc))
            fail()
            return
        win._refresh_shortcuts()
        msg = tr("launch.saved", name=title_name)
        win.status_label.setText(msg)
        if on_saved is not None:
            on_saved(new_opts)
        if on_failed is None and not win._closing_pending:
            PlainMessageBox.information(box_parent(), __app_name__, msg)
        return

    if not win.paths:
        fail()
        return
    paths = win.paths
    if not isinstance(obj, ShortcutEntry):
        fail()
        return
    entry = obj
    managed_game = win._managed_library_game(entry)

    def _sync_managed_launch_opts() -> StandaloneGame | None:
        if managed_game is None:
            return None
        return update_standalone_launch_options(
            managed_game.game_dir,
            winedlloverrides=new_dll,
            launch_options=new_opts,
        )

    def _apply_managed_result(result: object) -> None:
        if managed_game is not None and isinstance(result, StandaloneGame):
            managed_game.launch_options = result.launch_options
            managed_game.winedlloverrides = result.winedlloverrides

    if win.should_queue_vdf_edits():
        saved_opts = launch_options_of(managed_game) if managed_game is not None else ("", "")
        try:
            queued_update = _sync_managed_launch_opts()
        except Exception as exc:
            PlainMessageBox.critical(box_parent(), __app_name__, str(exc))
            fail()
            return
        if not win.enqueue_vdf_edit(
            QueuedVdfEdit(
                edit_id=f"set_launch_options:{entry.appid_u32}",
                op="set_launch_options",
                appid_u32=entry.appid_u32,
                label=title_name,
                payload={
                    "launch_options": new_opts,
                    "expected_launch_options": entry.launch_options,
                },
            )
        ):
            if managed_game is not None:
                try:
                    update_standalone_launch_options(
                        managed_game.game_dir, winedlloverrides=saved_opts[1], launch_options=saved_opts[0],
                    )
                except Exception as exc:
                    PlainMessageBox.critical(box_parent(), __app_name__, str(exc))
            fail()
            return
        _apply_managed_result(queued_update)
        win._refresh_shortcuts()
        msg = tr("vdf_queue.enqueued", name=title_name)
        win.status_label.setText(msg)
        if on_saved is not None:
            on_saved(new_opts)
        return

    def _proceed_update_steam_opts() -> None:
        if win._closing_pending:
            return
        win._begin_busy()

        def _do_update() -> StandaloneGame | None:
            if not update_shortcut_launch_options(paths, entry.appid_u32, new_opts):
                raise RuntimeError(tr("add.steam_missing"))
            try:
                return _sync_managed_launch_opts()
            except Exception:
                update_shortcut_launch_options(paths, entry.appid_u32, opts_now)
                raise

        worker = SteamOpWorker(_do_update, need_steam_closed=True)
        win._track_worker(worker)
        worker.status.connect(win.status_label.setText)

        def _ok(result: object) -> None:
            win._end_busy()
            _apply_managed_result(result)
            win._refresh_shortcuts()
            msg = tr("launch.saved", name=title_name)
            win.status_label.setText(msg)
            if on_saved is not None:
                on_saved(new_opts)
            if on_failed is None and not win._closing_pending:
                PlainMessageBox.information(box_parent(), __app_name__, msg)

        def _err(err: str) -> None:
            win._end_busy()
            if not win._closing_pending:
                PlainMessageBox.critical(box_parent(), __app_name__, err)
            fail()

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_err)
        worker.start()

    win._confirm_close_steam_async(
        _proceed_update_steam_opts,
        on_cancelled=fail,
        parent=box_parent(),
        alive_fn=lambda: bool(win and not win._closing_pending),
    )
