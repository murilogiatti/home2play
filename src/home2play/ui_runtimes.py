"""Runtimes: the updates card, then one line per component (Proton, umu + Steam Runtime, MangoHud,
OptiScaler, tools) with its status and only its own actions. What the system's mode does not
use is greyed out with the reason (SteamOS ships Proton and a performance overlay; Steam-mode games
use Steam's own Proton and runtime).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from .i18n import tr
from .runtime_uninstall import MANGOHUD, OPTISCALER, PROTON, STEAMRT4, UMU
from .ui_cards import section_card, section_page
from .ui_kit import chip, set_chip

if TYPE_CHECKING:
    from .ui import MainWindow


def _status_label() -> QLabel:
    lbl = QLabel(tr("runtimes.loading"))  # filled by the health check; never an empty gap meanwhile
    lbl.setWordWrap(True)
    lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    return lbl


def _note_label() -> QLabel:
    lbl = QLabel()
    lbl.setObjectName("MutedText")
    lbl.setWordWrap(True)
    lbl.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    lbl.setVisible(False)
    return lbl


def _component_row(
    grid: QGridLayout, row: int, title: str, about: str, state_chip: QLabel, labels: list[QLabel],
    buttons: list[QPushButton], note: QLabel,
) -> QLabel:
    """One row per component: plain name + chip on the left, one status line in the middle, one action on the right."""
    left = QWidget()
    left_lay = QVBoxLayout(left)
    left_lay.setContentsMargins(0, 0, 0, 0)
    left_lay.setSpacing(4)
    name = QLabel(f"<b>{title}</b>")
    name.setToolTip(about)
    name.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
    left_lay.addWidget(name)
    left_lay.addWidget(state_chip, 0, Qt.AlignmentFlag.AlignLeft)
    grid.addWidget(left, row, 0, Qt.AlignmentFlag.AlignTop)

    status = QWidget()
    status.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    status_lay = QVBoxLayout(status)
    status_lay.setContentsMargins(0, 0, 0, 0)
    status_lay.setSpacing(3)
    for lbl in labels:
        lbl.setToolTip(about)
        status_lay.addWidget(lbl)
    status_lay.addWidget(note)
    grid.addWidget(status, row, 1, Qt.AlignmentFlag.AlignTop)

    if buttons:
        actions = QWidget()
        actions_lay = QHBoxLayout(actions)
        actions_lay.setContentsMargins(0, 0, 0, 0)
        actions_lay.setSpacing(8)
        actions_lay.addStretch(1)
        for btn in buttons:
            btn.setToolTip(about)
            actions_lay.addWidget(btn)
        grid.addWidget(actions, row, 2, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignRight)
    return name


def build_runtimes_page(win: MainWindow) -> QWidget:
    """Build the Runtimes section and bind its labels and buttons onto ``win``."""
    from .ui_maintenance import open_uninstall_runtimes_dialog

    page, layout = section_page()

    from .ui_updates import build_updates_card

    layout.addWidget(build_updates_card(win))

    def _remove(kinds: set[str]) -> QPushButton:
        btn = QPushButton(tr("runtimes.btn_remove"))
        btn.clicked.connect(lambda: open_uninstall_runtimes_dialog(win, kinds=kinds))
        return btn

    def _update(component: str) -> QPushButton:
        """Only while the component is missing: updates are in the Updates card above."""
        btn = QPushButton(tr("runtimes.btn_download"))
        btn.clicked.connect(lambda: win._update_runtimes((component,)))
        return btn

    card, card_lay, _top = section_card(tr("runtimes.components_title"), tr("runtimes.components_hint"))
    grid = QGridLayout()
    grid.setHorizontalSpacing(16)
    grid.setVerticalSpacing(14)
    grid.setColumnStretch(1, 1)
    card_lay.addLayout(grid)

    win.chip_rt_proton = chip(tr("runtimes.loading"), "")
    win.lbl_maint_proton = _status_label()
    win.lbl_rt_steam_proton = _status_label()
    win.lbl_rt_steam_proton.setVisible(False)  # technical detail shown in tooltip
    win.btn_rt_proton_update = _update("umu_proton")
    win.btn_rt_proton_remove = _remove({PROTON})
    win.lbl_rt_proton_note = _note_label()
    win._rt_proton_name_lbl = _component_row(
        grid, 0, tr("settings.comp_proton_name"),
        f"{tr('runtimes.proton_title')} — {tr('runtimes.proton_about')}",
        win.chip_rt_proton,
        [win.lbl_maint_proton, win.lbl_rt_steam_proton],
        [win.btn_rt_proton_update, win.btn_rt_proton_remove], win.lbl_rt_proton_note,
    )

    win.chip_rt_umu = chip(tr("runtimes.loading"), "")
    win.lbl_maint_umu = _status_label()
    win.lbl_maint_steamrt4 = _status_label()
    win.lbl_maint_steamrt4.setVisible(False)  # technical detail shown in tooltip
    win.btn_rt_umu_update = _update("umu")
    win.btn_rt_umu_remove = _remove({UMU, STEAMRT4})
    win.lbl_rt_umu_note = _note_label()
    win._rt_umu_name_lbl = _component_row(
        grid, 1, tr("settings.comp_umu_name"),
        f"{tr('runtimes.umu_title')} — {tr('runtimes.umu_about')}",
        win.chip_rt_umu,
        [win.lbl_maint_umu, win.lbl_maint_steamrt4],
        [win.btn_rt_umu_update, win.btn_rt_umu_remove], win.lbl_rt_umu_note,
    )

    win.chip_rt_mangohud = chip(tr("runtimes.loading"), "")
    win.lbl_maint_mangohud = _status_label()
    win.btn_rt_mangohud_update = _update("mangohud")
    win.btn_rt_mangohud_remove = _remove({MANGOHUD})
    win.lbl_rt_mangohud_note = _note_label()
    _component_row(
        grid, 2, tr("settings.comp_mangohud_name"),
        f"{tr('runtimes.mangohud_title')} — {tr('runtimes.mangohud_about')}",
        win.chip_rt_mangohud,
        [win.lbl_maint_mangohud], [win.btn_rt_mangohud_update, win.btn_rt_mangohud_remove], win.lbl_rt_mangohud_note,
    )

    win.chip_rt_optiscaler = chip(tr("runtimes.loading"), "")
    win.lbl_rt_optiscaler = _status_label()  # downloaded with its first install in a game
    win.btn_rt_optiscaler_remove = _remove({OPTISCALER})
    _component_row(
        grid, 3, tr("settings.comp_optiscaler_name"),
        f"{tr('runtimes.optiscaler_title')} — {tr('runtimes.optiscaler_about')}",
        win.chip_rt_optiscaler,
        [win.lbl_rt_optiscaler], [win.btn_rt_optiscaler_remove], _note_label(),
    )

    win.chip_rt_tools = chip(tr("runtimes.loading"), "")
    win.lbl_rt_tools = _status_label()
    _component_row(
        grid, 4, tr("settings.comp_tools_name"),
        f"{tr('runtimes.tools_title')} — {tr('runtimes.tools_about')}",
        win.chip_rt_tools,
        [win.lbl_rt_tools], [], _note_label(),
    )
    layout.addWidget(card)
    layout.addStretch(1)
    apply_runtimes_mode(win)
    return page


def _installed(component: str) -> bool:
    from .runtime_manager import (
        find_system_umu_run,
        get_umu_run_path,
        list_default_proton_dirs,
        official_mangohud_installed,
        system_mangohud_installed,
    )

    # What a game can actually use: the managed copy or one the system already provides.
    if component == "umu":
        return get_umu_run_path().is_file() or find_system_umu_run() is not None
    if component == "umu_proton":
        return bool(list_default_proton_dirs())
    return official_mangohud_installed() or system_mangohud_installed()


def apply_runtimes_mode(win: MainWindow) -> None:
    """Grey out what this system's mode does not use, and say why; one button per row (Download or Remove)."""
    env = win.mode_env
    # Remove stays on screen for every component (as before): a leftover can exist without the main file.
    for component, button, note in (
        ("umu_proton", win.btn_rt_proton_update, win.lbl_rt_proton_note),
        ("umu", win.btn_rt_umu_update, win.lbl_rt_umu_note),
        ("mangohud", win.btn_rt_mangohud_update, win.lbl_rt_mangohud_note),
    ):
        blocked = env.component_note(component)
        installed = _installed(component)
        button.setEnabled(not blocked)
        button.setVisible(not blocked and not installed)
        text = blocked or (tr("runtimes.note_standalone_only") if env.steam else "")
        note.setText(text)
        note.setVisible(bool(text))


def show_runtime_health(win: MainWindow, data: dict) -> None:
    """Fill the Runtimes cards from MaintHealthWorker's result."""
    from .runtime_manager import optiscaler_downloaded

    apply_runtimes_mode(win)  # something may have been installed or removed meanwhile
    protons = [str(p) for p in data.get("steam_protons") or []]
    steam_proton_text = (
        tr("runtimes.steam_protons", names=", ".join(protons)) if protons else tr("runtimes.steam_protons_none")
    )
    win.lbl_rt_steam_proton.setText(steam_proton_text)
    if hasattr(win, "lbl_maint_proton"):
        proton_tip = f"{tr('runtimes.proton_about')}\n{steam_proton_text}"
        win.lbl_maint_proton.setToolTip(proton_tip)
        if hasattr(win, "_rt_proton_name_lbl"):
            win._rt_proton_name_lbl.setToolTip(proton_tip)
    if hasattr(win, "lbl_maint_umu"):
        umu_tip = f"{tr('runtimes.umu_about')}\n{tr('maint.health_steamrt4', status=data.get('rt4_status', '-'))}"
        win.lbl_maint_umu.setToolTip(umu_tip)
        if hasattr(win, "_rt_umu_name_lbl"):
            win._rt_umu_name_lbl.setToolTip(umu_tip)

    win.lbl_rt_optiscaler.setText(tr("runtimes.optiscaler_status", status=data.get("optiscaler_status", "-")))
    tools = data.get("tools") or {}
    uses = {
        "7z": tr("runtimes.tool_7z"),
        "innoextract": tr("runtimes.tool_innoextract"),
    }
    messages = []
    for name, ok in tools.items():
        if name == "innoextract" and not ok:
            messages.append(tr("runtimes.inno_optional"))
        else:
            messages.append(f"{'✓' if ok else '✗'} {name} ({uses.get(name, '')})")
    win.lbl_rt_tools.setText("  ·  ".join(messages))

    # On SteamOS Steam provides these: an absent copy is not a problem, so it is not "Missing".
    env = win.mode_env
    not_needed = tr("settings.comp_not_needed")
    if hasattr(win, "chip_rt_proton"):
        has_proton = _installed("umu_proton") or bool(protons)
        if not has_proton and env.component_note("umu_proton"):
            set_chip(win.chip_rt_proton, not_needed, "")
            win.lbl_maint_proton.setText(env.component_note("umu_proton"))
        else:
            set_chip(win.chip_rt_proton, tr("settings.comp_ok") if has_proton else tr("settings.comp_missing"),
                     "ok" if has_proton else "warn")
    if hasattr(win, "chip_rt_umu"):
        has_umu = _installed("umu")
        if not has_umu and env.component_note("umu"):
            set_chip(win.chip_rt_umu, not_needed, "")
            win.lbl_maint_umu.setText(env.component_note("umu"))
        else:
            set_chip(win.chip_rt_umu, tr("settings.comp_ok") if has_umu else tr("settings.comp_missing"),
                     "ok" if has_umu else "warn")
    if hasattr(win, "chip_rt_mangohud"):
        has_mh = _installed("mangohud")
        if not has_mh and env.component_note("mangohud"):
            set_chip(win.chip_rt_mangohud, not_needed, "")
            win.lbl_maint_mangohud.setText(env.component_note("mangohud"))
        else:
            set_chip(win.chip_rt_mangohud, tr("settings.comp_ok") if has_mh else tr("settings.comp_optional"),
                     "ok" if has_mh else "")
    opti_ok = optiscaler_downloaded()
    if hasattr(win, "chip_rt_optiscaler"):
        set_chip(win.chip_rt_optiscaler, tr("settings.comp_ok") if opti_ok else tr("settings.comp_optional"),
                 "ok" if opti_ok else "")
    if hasattr(win, "chip_rt_tools"):
        tools_ok = bool(tools.get("7z", True))
        set_chip(win.chip_rt_tools, tr("settings.comp_ok") if tools_ok else tr("settings.comp_missing"),
                 "ok" if tools_ok else "warn")
