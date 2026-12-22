"""Install and Library pages of the main window (built once, bound onto the window)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QSize,
    Qt,
    QTimer,
)
from PySide6.QtGui import (
    QAction,
    QKeySequence,
    QPaintEvent,
    QShortcut,
)
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import __app_name__, ui_kit
from .i18n import available_languages, tr
from .modes import is_immutable_os
from .runtime_manager import check_ntsync, enable_ntsync
from .steam_paths import is_gamescope_session
from .ui_cards import (
    SHORTCUT_DESKTOP_KEY,
    SHORTCUT_MENU_KEY,
    STAGE_CHOICE,
    STAGE_FOLDER,
    STAGE_INSTALLER,
    DropZoneFrame,
    FlowLayout,
    ShownWhenEnabledButton,
    _make_card,
    _setting_bool,
    ask_yes_no,
    note_label,
    page_layout,
    section_card,
    section_page,
    shortcut_check,
    shortcut_target_button,
)
from .ui_dialogs import (
    bulk_proton_dialog,
)
from .ui_storage import StorageLabel

if TYPE_CHECKING:
    from .ui import MainWindow


def _intent_card(title: str, desc: str, tip: str = "", chip_text: str = "") -> QPushButton:
    """A big clickable card: what the person has (title) and what happens next (desc)."""
    btn = QPushButton()
    btn.setObjectName("IntentCard")
    btn.setAccessibleName(title)
    btn.setAccessibleDescription(desc)
    btn.setToolTip(tip or desc)
    btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    btn.setMinimumHeight(150)
    lay = QVBoxLayout(btn)
    lay.setContentsMargins(20, 18, 20, 18)
    lay.setSpacing(8)
    for text, name in ((title, "H2"), (desc, "Sub")):
        lbl = ui_kit.label(text, name, wrap=True)
        lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay.addWidget(lbl)
    lay.addStretch(1)
    if chip_text:
        badge = ui_kit.chip(chip_text, "info")
        badge.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay.addWidget(badge, 0, Qt.AlignmentFlag.AlignLeft)
    return btn


def _make_stepper(labels: tuple[str, ...]) -> tuple[QWidget, list[tuple[QLabel, QLabel]]]:
    """Wrap ui_kit.stepper in a widget and return (widget, [(num_label, text_label), ...])."""
    bar = QWidget()
    lay = ui_kit.stepper(labels, 0)
    lay.setContentsMargins(0, 0, 0, 0)
    bar.setLayout(lay)
    items: list[tuple[QLabel, QLabel]] = []
    for idx in range(len(labels)):
        base = idx * 3
        num_item = lay.itemAt(base)
        text_item = lay.itemAt(base + 1)
        num_w = num_item.widget() if num_item is not None else None
        text_w = text_item.widget() if text_item is not None else None
        if isinstance(num_w, QLabel) and isinstance(text_w, QLabel):
            items.append((num_w, text_w))
    return bar, items


def build_extract_page(win: MainWindow) -> QWidget:
    page, layout = page_layout(tr("install.page_title"), tr("install.page_subtitle"))
    win._install_stage = STAGE_CHOICE
    win._install_gen = 0
    win._extract_src_ok = ""
    win._extract_src_dirty = False
    win._install_mismatch_path = ""
    win._install_mismatch_target = ""
    win.install_stack = ui_kit.CurrentPageStack()

    # Start screen: what do you have? Dropping a file or folder here opens the right step.
    choice = DropZoneFrame()
    choice.setObjectName("InstallWork")
    choice.file_dropped.connect(win._set_extract_source)
    win.install_choice_page = choice
    choice_lay = QVBoxLayout(choice)
    choice_lay.setContentsMargins(0, 6, 0, 0)
    choice_lay.setSpacing(16)
    cards_row = QHBoxLayout()
    cards_row.setSpacing(16)
    win.btn_choice_installer = _intent_card(
        tr("install.choice_installer_title"), tr("install.choice_installer_desc"), chip_text=tr("add.most_common")
    )
    win.btn_choice_installer.clicked.connect(lambda _=False: win._set_install_stage(STAGE_INSTALLER))
    win.btn_choice_folder = _intent_card(
        tr("install.choice_folder_title"), tr("install.choice_folder_desc")
    )
    win.btn_choice_folder.clicked.connect(lambda _=False: win._set_install_stage(STAGE_FOLDER))
    # Games already installed elsewhere (Heroic, Lutris, Bottles, Wine prefixes...) go through the adopt wizard.
    win.btn_adopt_games = _intent_card(
        tr("install.choice_adopt_title"), tr("install.choice_adopt_desc"), tr("adopt.btn_open_tip")
    )
    win.btn_adopt_games.clicked.connect(win._open_adopt_wizard)
    win.btn_install_from_device = _intent_card(
        tr("game_transfer.btn_install_from_device"), tr("game_transfer.btn_install_from_device_desc")
    )
    win.btn_install_from_device.clicked.connect(win._open_receive_game_dialog)
    for card in (win.btn_choice_installer, win.btn_choice_folder, win.btn_adopt_games, win.btn_install_from_device):
        cards_row.addWidget(card, 1)
    choice_lay.addLayout(cards_row)

    drop_zone = DropZoneFrame()
    drop_zone.file_dropped.connect(win._set_extract_source)
    drop_zone_lay = QVBoxLayout(drop_zone)
    drop_zone_lay.setContentsMargins(20, 32, 20, 32)
    drop_zone_lay.setSpacing(6)
    drop_big = ui_kit.label(tr("install.choice_title"), "H2", wrap=True)
    drop_big.setAlignment(Qt.AlignmentFlag.AlignCenter)
    drop_small = ui_kit.label(tr("install.choice_footer"), "Sub", wrap=True)
    drop_small.setAlignment(Qt.AlignmentFlag.AlignCenter)
    drop_zone_lay.addWidget(drop_big)
    drop_zone_lay.addWidget(drop_small)
    choice_lay.addWidget(drop_zone)
    choice_lay.addStretch(1)
    win.install_stack.addWidget(choice)

    # Steps: stepper, back/footer, a warning when the chosen path fits the other step, then the step itself.
    work = DropZoneFrame()
    work.setObjectName("InstallWork")  # accepts drops, without the dashed card look
    work.file_dropped.connect(win._set_extract_source)
    work_lay = QVBoxLayout(work)
    work_lay.setContentsMargins(0, 0, 0, 0)
    work_lay.setSpacing(12)
    win.install_stepper, win._install_stepper_items = _make_stepper(
        (tr("add.step_choose"), tr("add.step_confirm"))
    )
    work_lay.addWidget(win.install_stepper)
    win.lbl_install_stage = QLabel()
    win.lbl_install_stage.setObjectName("SectionTitle")
    work_lay.addWidget(win.lbl_install_stage)
    win.install_mismatch_box = QWidget()
    mismatch_lay = QHBoxLayout(win.install_mismatch_box)
    mismatch_lay.setContentsMargins(0, 0, 0, 0)
    win.lbl_install_mismatch = note_label("", "WarningText")
    win.btn_install_mismatch = QPushButton()
    win.btn_install_mismatch.clicked.connect(lambda _=False: win._switch_stage_from_mismatch())
    mismatch_lay.addWidget(win.lbl_install_mismatch, 1)
    mismatch_lay.addWidget(win.btn_install_mismatch)
    win.install_mismatch_box.setVisible(False)
    work_lay.addWidget(win.install_mismatch_box)

    drop_card = DropZoneFrame()
    win.install_source_card = drop_card
    drop_card.file_dropped.connect(win._set_extract_source)
    drop_layout = QVBoxLayout(drop_card)
    drop_layout.setContentsMargins(18, 16, 18, 16)
    drop_layout.setSpacing(10)

    src_lbl = QLabel(tr("install.source_title"))
    src_lbl.setObjectName("SectionTitle")
    drop_layout.addWidget(src_lbl)
    src_hint = QLabel(tr("install.source_hint"))
    src_hint.setObjectName("MutedText")
    src_hint.setWordWrap(True)
    drop_layout.addWidget(src_hint)

    src_row = QHBoxLayout()
    win.extract_src = QLineEdit()
    win.extract_src.setPlaceholderText(tr("install.source_placeholder"))
    win.extract_src.setAccessibleName(tr("install.source_title"))
    win.extract_src.setAccessibleDescription(tr("install.source_hint"))
    win.extract_src.textEdited.connect(win._on_extract_src_text_edited)
    win.extract_src.editingFinished.connect(win._on_extract_src_edited)
    btn_src = QPushButton(tr("install.browse"))
    btn_src.setAccessibleName(tr("install.browse"))
    btn_src.setAccessibleDescription(tr("install.source_hint"))
    btn_src.clicked.connect(win._pick_archive_or_installer)
    src_row.addWidget(win.extract_src, 1)
    src_row.addWidget(btn_src)
    drop_layout.addLayout(src_row)


    win.install_run_buttons = QWidget()  # sits in the footer, bottom right, next to Back
    btn_row = FlowLayout(win.install_run_buttons, spacing=8)
    win.btn_extract = QPushButton(tr("install.btn_extract"))
    win.btn_extract.setObjectName("primaryBtn")
    win.btn_extract.setAccessibleName(tr("install.btn_extract"))
    win.btn_extract.setAccessibleDescription(tr("install.btn_extract_desc"))
    win.btn_extract.clicked.connect(win._start_extract)
    win.btn_cancel_extract = ShownWhenEnabledButton(tr("install.btn_cancel"))
    win.btn_cancel_extract.setEnabled(False)
    win.btn_cancel_extract.setAccessibleName(tr("install.btn_cancel"))
    win.btn_cancel_extract.setAccessibleDescription(tr("install.btn_cancel_desc"))
    win.btn_cancel_extract.clicked.connect(win._cancel_extract)
    win.btn_use_extracted = ShownWhenEnabledButton(tr("install.btn_continue_add"))
    win.btn_use_extracted.setEnabled(False)
    win.btn_use_extracted.setAccessibleName(tr("install.btn_continue_add"))
    win.btn_use_extracted.setAccessibleDescription(tr("install.btn_continue_add_desc"))
    win.btn_use_extracted.clicked.connect(win._send_extracted_to_add_tab)
    btn_row.addWidget(win.btn_extract)
    btn_row.addWidget(win.btn_cancel_extract)
    btn_row.addWidget(win.btn_use_extracted)
    # The installer step ends with its button, after the name and the library (set below the source).
    win.install_run_box = QWidget()
    run_box_lay = QVBoxLayout(win.install_run_box)
    run_box_lay.setContentsMargins(0, 0, 0, 0)


    # Progress and log appear in the Source step once an extraction/setup starts.
    win.extract_details_box = QWidget()
    win.extract_details_box.setVisible(False)
    details_lay = QVBoxLayout(win.extract_details_box)
    details_lay.setContentsMargins(0, 4, 0, 0)
    details_lay.setSpacing(8)

    win.extract_progress = QProgressBar()
    details_lay.addWidget(win.extract_progress)

    win.extract_log = QTextEdit()
    win.extract_log.setReadOnly(True)
    win.extract_log.setMaximumHeight(140)
    win.extract_log.setPlaceholderText(tr("install.log_placeholder"))
    details_lay.addWidget(win.extract_log)
    run_box_lay.addWidget(win.extract_details_box)

    work_lay.addWidget(drop_card)
    win.install_add_page = win._build_add_page()
    work_lay.addWidget(win.install_add_page, 1)
    work_lay.addWidget(win.install_run_box)

    footer_row = QHBoxLayout()
    footer_row.setSpacing(10)
    win.btn_install_back = QPushButton(tr("install.back"))
    win.btn_install_back.setAccessibleName(tr("install.back"))
    win.btn_install_back.setAccessibleDescription(tr("install.back_desc"))
    win.btn_install_back.clicked.connect(lambda _=False: win._set_install_stage(STAGE_CHOICE))
    footer_row.addWidget(win.btn_install_back)
    footer_row.addStretch(1)
    footer_row.addWidget(win.install_run_buttons)
    footer_row.addWidget(win.install_actions_box)
    work_lay.addLayout(footer_row)

    work_lay.addStretch(0)  # the installer step stays at the top; the folder step fills the page
    win.install_stack.addWidget(work)
    win.install_space = StorageLabel(win.add_library_combo)
    layout.addWidget(win.install_space)
    layout.addWidget(win.install_stack, 1)
    return page


def build_add_page(win: MainWindow) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)

    list_card, list_layout = _make_card()
    scan_row = QHBoxLayout()
    lbl_det = QLabel(tr("install.detected_title"))
    lbl_det.setObjectName("SectionTitle")
    # The folders searched for games; saving them searches again.
    win.btn_scan_folders = QPushButton(tr("scan_folders.btn"))
    win.btn_scan_folders.clicked.connect(win._open_scan_folders_dialog)
    win.lbl_scan_folders_count = note_label()
    win._update_scan_folders_label()
    btn_browse_exe = QPushButton(tr("install.pick_exe"))
    btn_browse_exe.clicked.connect(win._pick_manual_exe)
    win.btn_pick_folder = QPushButton(tr("install.pick_folder"))
    win.btn_pick_folder.setAccessibleName(tr("install.pick_folder"))
    win.btn_pick_folder.setAccessibleDescription(tr("install.pick_folder_desc"))
    win.btn_pick_folder.clicked.connect(win._pick_game_folder)
    scan_row.addWidget(lbl_det)
    scan_row.addWidget(win.lbl_scan_folders_count)
    # The buttons wrap onto a second line on a narrow window instead of widening the page.
    scan_buttons = QWidget()
    scan_buttons_lay = FlowLayout(scan_buttons, spacing=8)
    scan_buttons_lay.addWidget(win.btn_scan_folders)
    scan_buttons_lay.addWidget(win.btn_pick_folder)
    scan_buttons_lay.addWidget(btn_browse_exe)
    scan_buttons.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
    scan_row.addWidget(scan_buttons, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
    # The folder step's list (header, table, decisions) sits in one box so the installer step can hide it.
    win.install_list_box = QWidget()
    list_box_lay = QVBoxLayout(win.install_list_box)
    list_box_lay.setContentsMargins(0, 0, 0, 0)
    list_box_lay.setSpacing(10)
    list_box_lay.addLayout(scan_row)

    win.games_list = ui_kit.ShortTable(1, 3)
    win.games_list.setAccessibleName(tr("install.detected_title"))
    win.games_list.setAccessibleDescription(tr("install.detected_desc"))
    win.games_list.setHorizontalHeaderLabels(
        [tr("add.detected_name_column"), tr("add.detected_folder_column"), tr("add.detected_reason_column")]
    )
    win.games_list.verticalHeader().setVisible(False)
    win.games_list.setMinimumHeight(120)
    win.games_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    win.games_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    win.games_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    win.games_list.setSpan(0, 0, 1, 3)
    games_loading = QTableWidgetItem(tr("library.loading"))
    games_loading.setFlags(Qt.ItemFlag.ItemIsEnabled)
    win.games_list.setItem(0, 0, games_loading)
    win.games_list.setSortingEnabled(True)
    ui_kit.install_dynamic_columns(win.games_list, (0.28, 0.50, 0.22), min_widths=(110, 140, 90))
    win.games_list.horizontalHeader().setSectionsClickable(True)
    win.games_list.currentCellChanged.connect(
        lambda row, _column, _previous_row, _previous_column: win._on_game_selected(row)
    )
    list_box_lay.addWidget(win.games_list, 1)
    # Only games are listed; other programs found (tools, installers...) stay one tick away.
    win.chk_show_other_programs = ui_kit.WrapCheckBox()
    win.chk_show_other_programs.setVisible(False)
    win.chk_show_other_programs.toggled.connect(lambda _on: win._show_detected_games())
    decisions_row = QHBoxLayout()
    decisions_row.addWidget(win.chk_show_other_programs, 1)  # takes the spare width, wraps only when short
    win.btn_scan_classify = QPushButton(tr("scan_folders.not_game"))
    win.btn_scan_classify.setEnabled(False)
    win.btn_scan_classify.clicked.connect(lambda: win._decide_selected_game())
    decisions_row.addWidget(win.btn_scan_classify)
    win.btn_scan_ignore = QPushButton(tr("scan_folders.ignore"))
    win.btn_scan_ignore.setEnabled(False)
    win.btn_scan_ignore.clicked.connect(lambda: win._decide_selected_game(ignore=True))
    decisions_row.addWidget(win.btn_scan_ignore)
    list_box_lay.addLayout(decisions_row)
    list_layout.addWidget(win.install_list_box, 1)

    # Card (a): What was found (artwork preview, game name, detected exe).
    cfg_split = QHBoxLayout()
    cfg_split.setSpacing(18)

    preview_wrap = win.install_preview_box = QWidget()
    preview_lay = QVBoxLayout(preview_wrap)
    preview_lay.setContentsMargins(0, 0, 0, 0)
    win.preview_label = QLabel(tr("install.art_preview_empty"))
    win.preview_label.setObjectName("PreviewBox")
    win.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    win.preview_label.setWordWrap(True)
    win.preview_label.setMinimumWidth(110)
    win.preview_label.setMaximumSize(180, 250)
    preview_lay.addWidget(win.preview_label)
    preview_lay.addStretch()
    cfg_split.addWidget(preview_wrap, 0, Qt.AlignmentFlag.AlignTop)

    form_widget = QWidget()
    form = QFormLayout(form_widget)
    form.setContentsMargins(0, 0, 0, 0)
    form.setSpacing(10)

    win._match_install_timer = QTimer(win)
    win._match_install_timer.setSingleShot(True)
    win._match_install_timer.setInterval(180)
    win._match_install_timer.timeout.connect(win._update_remove_existing_state)

    win.lbl_what_found = ui_kit.label(tr("add.what_was_found"), "H2")
    form.addRow(win.lbl_what_found)

    win.add_name = QLineEdit()
    win.add_name.setPlaceholderText(tr("install.dest_placeholder"))
    win.add_name.setAccessibleName(tr("install.folder_label"))
    win.add_name.setAccessibleDescription(tr("install.dest_placeholder"))
    win.add_name.textChanged.connect(lambda: win._match_install_timer.start())
    win.add_name.textEdited.connect(win._on_add_name_edited)
    form.addRow(tr("install.folder_label"), win.add_name)

    win.add_exe_combo = QComboBox()
    win.add_exe_combo.setEditable(True)
    win.add_exe_combo.setAccessibleName(tr("install.exe_label"))
    win.add_exe_combo.setAccessibleDescription(tr("install.exe_desc"))
    win.add_exe_combo.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    )
    win.add_exe_combo.setMinimumContentsLength(24)
    win.add_exe_combo.currentTextChanged.connect(win._on_exe_changed)
    form.addRow(tr("install.exe_label"), win.add_exe_combo)
    win._add_form = form
    cfg_split.addWidget(form_widget, 1)

    list_layout.addLayout(cfg_split)
    layout.addWidget(list_card)

    # Card (b): How it will be added (mode summary + Change, library destination, More options collapsible).
    run_card, run_layout, _top = section_card(tr("install.run_title"))
    run_form = QFormLayout()
    run_form.setSpacing(12)

    # Who runs the game: Steam (Steam mode) or home2play itself (Standalone mode).
    win._mode_expanded = False
    win.mode_summary_row = QWidget()
    mode_sum_lay = QHBoxLayout(win.mode_summary_row)
    mode_sum_lay.setContentsMargins(0, 0, 0, 0)
    mode_sum_lay.setSpacing(8)
    mode_sum_col = QVBoxLayout()
    mode_sum_col.setSpacing(2)
    win.lbl_mode_summary_title = ui_kit.label(tr("add.mode_summary_steam"), "H2")
    win.lbl_mode_summary_desc = ui_kit.label(tr("add.mode_rec_steam"), "Sub", wrap=True)
    mode_sum_col.addWidget(win.lbl_mode_summary_title)
    mode_sum_col.addWidget(win.lbl_mode_summary_desc)
    mode_sum_lay.addLayout(mode_sum_col, 1)
    win.btn_change_mode = ui_kit.link_button(tr("add.change"))
    win.btn_change_mode.setAccessibleName(tr("add.change"))
    win.btn_change_mode.setAccessibleDescription(tr("add.change_mode_desc"))
    win.btn_change_mode.clicked.connect(win._toggle_mode_choices)
    mode_sum_lay.addWidget(win.btn_change_mode, 0, Qt.AlignmentFlag.AlignTop)

    win.install_mode_choices = QWidget()
    mode_row = QHBoxLayout(win.install_mode_choices)
    mode_row.setContentsMargins(0, 0, 0, 0)
    mode_row.setSpacing(8)
    win.btn_mode_steam = shortcut_target_button(tr("mode.steam"))
    win.btn_mode_steam.setAccessibleName(tr("mode.steam"))
    win.btn_mode_steam.setAccessibleDescription(tr("mode.desc_steam"))
    win.btn_mode_standalone = shortcut_target_button(tr("mode.standalone"))
    win.btn_mode_standalone.setAccessibleName(tr("mode.standalone"))
    win.btn_mode_standalone.setAccessibleDescription(tr("mode.desc_standalone"))
    win._install_mode_group = QButtonGroup(win)
    win._install_mode_group.setExclusive(True)
    for button in (win.btn_mode_steam, win.btn_mode_standalone):
        win._install_mode_group.addButton(button)
        mode_row.addWidget(button)
        button.toggled.connect(lambda _checked: win._apply_install_mode_ui())
        button.clicked.connect(win._on_install_mode_clicked)
    win._install_mode_chosen = False  # until the user picks one, follow the system's default
    win._standalone_launchers = (  # menu, desktop: as left last time
        _setting_bool(win.settings, SHORTCUT_MENU_KEY, True),
        _setting_bool(win.settings, SHORTCUT_DESKTOP_KEY, False),
    )
    mode_row.addStretch()
    win.lbl_install_mode = QLabel()
    win.lbl_install_mode.setObjectName("SectionTitle")
    win.lbl_install_mode.setWordWrap(True)
    win.lbl_install_mode.hide()
    win.lbl_mode_note = QLabel()
    win.lbl_mode_note.setObjectName("MutedText")
    win.lbl_mode_note.setWordWrap(True)
    mode_box = QWidget()
    mode_col = QVBoxLayout(mode_box)
    mode_col.setContentsMargins(0, 0, 0, 0)
    mode_col.setSpacing(6)
    mode_col.addWidget(win.mode_summary_row)
    mode_col.addWidget(win.install_mode_choices)
    mode_col.addWidget(win.lbl_install_mode)
    mode_col.addWidget(win.lbl_mode_note)
    run_form.addRow(mode_box)

    win._mode_divider = ui_kit.divider()
    run_form.addRow(win._mode_divider)

    win.add_library_combo = QComboBox()
    win.add_library_combo.setToolTip(tr("add.library_tooltip"))
    win.add_library_combo.setAccessibleName(tr("add.library"))
    win.add_library_combo.setAccessibleDescription(tr("add.library_tooltip"))
    win.add_library_combo.currentIndexChanged.connect(win._remember_library_choice)
    run_form.addRow(tr("add.library"), win.add_library_combo)

    win.chk_keep_in_place = ui_kit.WrapCheckBox(tr("add.keep_in_place"))
    win.chk_keep_in_place.setChecked(False)
    win.chk_keep_in_place.setAccessibleName(tr("add.keep_in_place"))
    win.chk_keep_in_place.setAccessibleDescription(tr("add.keep_in_place_desc"))
    run_form.addRow("", win.chk_keep_in_place)

    win._options_divider = ui_kit.divider()
    run_form.addRow(win._options_divider)

    # Rarely changed options live behind a closed "More options" collapsible.
    win.add_more_options = ui_kit.Collapsible(tr("add.more_options"))
    more_form = QFormLayout()
    more_form.setContentsMargins(0, 4, 0, 0)
    more_form.setSpacing(10)

    win.steam_match_combo = QComboBox()
    win.steam_match_combo.setAccessibleName(tr("add.match_label"))
    win.steam_match_combo.setAccessibleDescription(tr("add.match_desc"))
    win.steam_match_combo.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    )
    win.steam_match_combo.setMinimumContentsLength(8)
    win.steam_match_combo.currentIndexChanged.connect(win._on_steam_match_changed)
    art_row = QHBoxLayout()
    win.steam_search_input = QLineEdit()
    win.steam_search_input.setPlaceholderText(tr("install.game_name_placeholder"))
    win.steam_search_input.setAccessibleName(tr("install.search_steam"))
    win.steam_search_input.setAccessibleDescription(tr("install.game_name_placeholder"))
    win.steam_search_input.returnPressed.connect(win._search_steam_art)
    btn_search = QPushButton(tr("install.search_steam"))
    btn_search.setAccessibleName(tr("install.search_steam"))
    btn_search.setAccessibleDescription(tr("install.search_steam_desc"))
    btn_search.clicked.connect(win._search_steam_art)
    art_row.addWidget(win.steam_match_combo, 3)
    art_row.addWidget(win.steam_search_input, 2)
    art_row.addWidget(btn_search)
    more_form.addRow(tr("add.match_label"), art_row)
    win._steam_art_row = art_row

    # Standalone mode: where to find the game besides the Library.
    targets_row = FlowLayout(spacing=16)
    win.btn_shortcut_menu = shortcut_check(
        tr("add.shortcut_menu"), _setting_bool(win.settings, SHORTCUT_MENU_KEY, True)
    )
    win.btn_shortcut_menu.setAccessibleName(tr("add.shortcut_menu"))
    win.btn_shortcut_menu.setAccessibleDescription(tr("add.shortcuts_label"))
    win.btn_shortcut_desktop = shortcut_check(
        tr("add.shortcut_desktop"), _setting_bool(win.settings, SHORTCUT_DESKTOP_KEY, False)
    )
    win.btn_shortcut_desktop.setAccessibleName(tr("add.shortcut_desktop"))
    win.btn_shortcut_desktop.setAccessibleDescription(tr("add.shortcuts_label"))
    for box, key in ((win.btn_shortcut_menu, SHORTCUT_MENU_KEY), (win.btn_shortcut_desktop, SHORTCUT_DESKTOP_KEY)):
        box.toggled.connect(lambda on, k=key: win._remember_shortcut_choice(k, on))
    win.btn_shortcut_steam = shortcut_check(tr("add.shortcut_steam"))
    win.btn_shortcut_steam.setEnabled(False)
    win.btn_shortcut_steam.setAccessibleName(tr("add.shortcut_steam"))
    win.btn_shortcut_steam.setAccessibleDescription(tr("mode.note_shortcuts_steam"))
    for target_box in (win.btn_shortcut_steam, win.btn_shortcut_menu, win.btn_shortcut_desktop):
        targets_row.addWidget(target_box)
    win.lbl_shortcuts_note = QLabel()
    win.lbl_shortcuts_note.setObjectName("MutedText")
    win.lbl_shortcuts_note.setWordWrap(True)
    targets_box = QWidget()
    targets_col = QVBoxLayout(targets_box)
    targets_col.setContentsMargins(0, 0, 0, 0)
    targets_col.setSpacing(4)
    targets_col.addLayout(targets_row)
    targets_col.addWidget(win.lbl_shortcuts_note)
    more_form.addRow(tr("add.shortcuts_label"), targets_box)

    win.chk_restart = ui_kit.WrapCheckBox(tr("add.reopen_steam"))
    win.chk_restart.setChecked(True)
    win.chk_restart.setToolTip(tr("add.reopen_steam_tooltip"))
    win.chk_restart.setAccessibleName(tr("add.reopen_steam"))
    win.chk_restart.setAccessibleDescription(tr("add.reopen_steam_tooltip"))
    more_form.addRow("", win.chk_restart)

    win._add_launch_options = ""
    win.lbl_add_presets = QLabel()
    win.lbl_add_presets.setObjectName("MutedText")
    win.lbl_add_presets.setWordWrap(True)
    more_form.addRow(tr("add.presets_label"), win.lbl_add_presets)

    win.add_more_options.body_layout.addLayout(more_form)
    run_form.addRow(win.add_more_options)

    # The installer step only needs the library; these rows belong to adding the game.
    win._add_run_form = run_form
    win._run_extra_rows = (
        win.chk_keep_in_place,
        mode_box,
        win._mode_divider,
        win._options_divider,
        win.add_more_options,
    )

    run_layout.addLayout(run_form)
    actions_row = QHBoxLayout()
    actions_row.setContentsMargins(0, 0, 0, 0)
    actions_row.setSpacing(8)
    win.btn_remove_existing = QPushButton(tr("add.btn_remove_existing"))
    win.btn_remove_existing.setObjectName("dangerBtn")
    win.btn_remove_existing.setAccessibleName(tr("add.btn_remove_existing"))
    win.btn_remove_existing.setAccessibleDescription(tr("add.btn_remove_existing_desc"))
    win.btn_remove_existing.clicked.connect(win._remove_existing_from_add)
    win.btn_remove_existing.setVisible(False)
    actions_row.addWidget(win.btn_remove_existing)

    win.btn_install = QPushButton(tr("install.btn_install"))
    win.btn_install.setObjectName("primaryBtn")
    win.btn_install.setAccessibleName(tr("install.btn_install"))
    win.btn_install.setAccessibleDescription(tr("install.btn_install_desc"))
    win.btn_install.clicked.connect(win._install_selected)
    actions_row.addWidget(win.btn_install)
    win.chk_keep_in_place.toggled.connect(win._update_install_label)
    win._update_install_label()

    win.install_actions_box = QWidget()
    actions_box_lay = QVBoxLayout(win.install_actions_box)
    actions_box_lay.setContentsMargins(0, 0, 0, 0)
    actions_box_lay.addLayout(actions_row)
    layout.addWidget(run_card)
    win._reset_add_launch_options()
    win._apply_install_mode_ui(follow_default=True)

    layout.addStretch(1)
    return page


def _build_library_loading_state(win: MainWindow) -> QWidget:
    """Shown while the initial library scan is running."""
    box = QWidget()
    box.setObjectName("LibraryLoadingState")
    lay = QVBoxLayout(box)
    lay.addStretch(1)
    lbl = QLabel(tr("library.loading"))
    lbl.setObjectName("MutedText")
    lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lay.addWidget(lbl)
    lay.addStretch(1)
    win.library_loading_state = box
    return box


class _EmptyArt(QLabel):
    """Decoration above an empty state. It asks for no height and takes only spare room (its
    stretch), and is drawn only when it fits whole, so the 1024x640 Deck window keeps its buttons."""

    def __init__(self, win: MainWindow, *, faded: bool) -> None:
        from .ui_library_grid import empty_state_art

        super().__init__()
        self.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        self.setPixmap(empty_state_art(win.devicePixelRatioF(), faded=faded))
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)

    def sizeHint(self) -> QSize:
        return QSize(self.pixmap().deviceIndependentSize().toSize().width(), 0)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, 0)

    def paintEvent(self, event: QPaintEvent) -> None:
        if self.height() >= self.pixmap().deviceIndependentSize().height():
            super().paintEvent(event)


def _build_library_empty_state(win: MainWindow) -> QWidget:
    """Shown instead of the table when the library has no game at all (not when a filter hides them)."""
    box = QWidget()
    box.setObjectName("LibraryEmptyState")
    lay = QVBoxLayout(box)
    lay.addWidget(_EmptyArt(win, faded=False), 2)
    title = QLabel(tr("library.empty_title"))
    title.setObjectName("SectionTitle")
    title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    body = QLabel(tr("library.empty_body"))
    body.setObjectName("MutedText")
    body.setWordWrap(True)
    body.setAlignment(Qt.AlignmentFlag.AlignCenter)
    row = QHBoxLayout()
    row.addStretch(1)
    install = QPushButton(tr("library.empty_install"))
    install.setObjectName("primaryBtn")
    install.clicked.connect(lambda: win._open_install_cards())
    adopt = QPushButton(tr("adopt.btn_open"))
    adopt.clicked.connect(win._open_adopt_wizard)
    row.addWidget(install)
    row.addWidget(adopt)
    row.addStretch(1)
    for w in (title, body):
        lay.addWidget(w)
    lay.addLayout(row)
    lay.addStretch(1)
    box.setVisible(False)
    win.library_empty_state = box
    return box


def _build_library_no_results_state(win: MainWindow) -> QWidget:
    """Shown when games exist in the library but the active search/filter hides all of them."""
    box = QWidget()
    box.setObjectName("LibraryNoResultsState")
    lay = QVBoxLayout(box)
    lay.addWidget(_EmptyArt(win, faded=True), 2)
    title = QLabel(tr("library.no_results_title"))
    title.setObjectName("SectionTitle")
    title.setAlignment(Qt.AlignmentFlag.AlignCenter)
    body = QLabel(tr("library.no_results_body"))
    body.setObjectName("MutedText")
    body.setWordWrap(True)
    body.setAlignment(Qt.AlignmentFlag.AlignCenter)
    row = QHBoxLayout()
    row.addStretch(1)
    clear_btn = QPushButton(tr("library.btn_clear_filters"))
    clear_btn.setObjectName("primaryBtn")
    clear_btn.clicked.connect(win._clear_library_filters)
    row.addWidget(clear_btn)
    row.addStretch(1)
    lay.addWidget(title)
    lay.addWidget(body)
    lay.addLayout(row)
    lay.addStretch(1)
    box.setVisible(False)
    win.library_no_results_state = box
    return box


_LIBRARY_MIN_WIDTHS = (220, 130, 150, 100, 120, 95, 220, 105, 110, 115)
_LIBRARY_HIDDEN_COLS = (3, 4, 6)  # Graphics, Engine, Executable: kept searchable + in row tooltips


def fit_library_columns(table: QTableWidget, *, columns: tuple[int, ...] | None = None) -> None:
    """Size visible library list columns dynamically to fit the available width."""
    ctrl = getattr(table, "_dynamic_columns", None)
    if ctrl is not None:
        ctrl.refit()
        return
    cols = columns if columns is not None else tuple(range(table.columnCount()))
    for col in cols:
        if table.isColumnHidden(col) or col == 0:
            continue
        table.resizeColumnToContents(col)
        min_w = _LIBRARY_MIN_WIDTHS[col] if col < len(_LIBRARY_MIN_WIDTHS) else 80
        table.setColumnWidth(col, max(table.columnWidth(col) + 20, min_w))


def build_library_page(win: MainWindow) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)

    my_lib_page, my_lib_layout = page_layout(tr("library.page_title"), tr("library.page_subtitle"))


    # 1. The games: pick one, then act on it (the everyday part).
    from PySide6.QtWidgets import QMenu, QToolButton

    from .ui_kit import chip
    from .ui_kit import label as kit_label

    lib_card = QWidget()  # plain container that fills the viewport (see fit_card_to_viewport)
    lib_layout = QVBoxLayout(lib_card)
    lib_layout.setContentsMargins(0, 0, 0, 0)
    lib_layout.setSpacing(12)
    # No visible Refresh button: the list reloads when the window is activated and on F5. The button stays as
    # the busy-state switch and the programmatic entry point (tests, shortcuts).
    win.btn_reload = QPushButton(tr("save_sync.btn_refresh"), lib_card)
    win.btn_reload.setToolTip(tr("library.btn_reload_tip"))
    win.btn_reload.setAccessibleName(tr("save_sync.btn_refresh"))
    win.btn_reload.setAccessibleDescription(tr("library.btn_reload_tip"))
    win.btn_reload.clicked.connect(win._refresh_shortcuts)
    win.btn_reload.hide()
    refresh_shortcut = QShortcut(QKeySequence(Qt.Key.Key_F5), win)
    refresh_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
    refresh_shortcut.activated.connect(win.btn_reload.click)

    win.vdf_error_banner = QLabel()
    win.vdf_error_banner.setWordWrap(True)
    win.vdf_error_banner.setObjectName("VdfErrorBanner")
    win.vdf_error_banner.setVisible(False)
    lib_layout.addWidget(win.vdf_error_banner)

    win.unavailable_banner = QLabel()
    win.unavailable_banner.setWordWrap(True)
    win.unavailable_banner.setObjectName("UnavailableBanner")
    win.unavailable_banner.setVisible(False)
    lib_layout.addWidget(win.unavailable_banner)

    # home2play is a desktop app (Desktop Mode, full screen); Gaming Mode/Big Picture is not supported.
    win.desktop_only_banner = QLabel(tr("app.desktop_only_banner"))
    win.desktop_only_banner.setWordWrap(True)
    win.desktop_only_banner.setObjectName("UnavailableBanner")
    win.desktop_only_banner.setVisible(is_gamescope_session())
    lib_layout.addWidget(win.desktop_only_banner)

    win.vdf_queue_banner = QFrame()
    win.vdf_queue_banner.setObjectName("VdfQueueBanner")
    vq_lay = QHBoxLayout(win.vdf_queue_banner)
    vq_lay.setContentsMargins(8, 4, 8, 4)
    win.lbl_vdf_queue = QLabel()
    win.lbl_vdf_queue.setObjectName("VdfQueueText")
    win.lbl_vdf_queue.setWordWrap(True)
    win.btn_vdf_apply = QPushButton(tr("vdf_queue.btn_apply"))
    win.btn_vdf_apply.setObjectName("primaryBtn")
    win.btn_vdf_apply.clicked.connect(lambda: win._apply_vdf_queue())
    win.btn_vdf_clear = QPushButton(tr("vdf_queue.btn_clear"))
    win.btn_vdf_clear.clicked.connect(win._clear_vdf_queue)
    vq_lay.addWidget(win.lbl_vdf_queue, 1)
    vq_lay.addWidget(win.btn_vdf_apply)
    vq_lay.addWidget(win.btn_vdf_clear)
    win.vdf_queue_banner.setVisible(False)
    lib_layout.addWidget(win.vdf_queue_banner)

    win._library_source_filter = "all"
    win._lib_filter_group = QButtonGroup(win)
    win._lib_filter_group.setExclusive(True)
    source_row = FlowLayout(spacing=6)  # the filter pills wrap on a narrow window
    for key, label in (
        ("all", tr("maint.filter_all")),
        ("steam", "Steam"),
        ("standalone", tr("library.filter_standalone")),
        ("external", tr("library.filter_external")),
        ("favorites", tr("library.filter_favorites")),
    ):
        pill = QPushButton(label)
        pill.setObjectName("FilterPill")
        pill.setCheckable(True)
        pill.setAccessibleName(label)
        pill.setAccessibleDescription(tr("library.filter_pill_desc", filter=label))
        if key == "all":
            pill.setChecked(True)
        pill.clicked.connect(
            lambda _checked=False, k=key: win._on_library_source_filter_changed(k)
        )
        win._lib_filter_group.addButton(pill)
        source_row.addWidget(pill)
    win.library_status_filter = QComboBox()
    win.library_status_filter.setAccessibleName(tr("library.status_filter_label"))
    for key, label in (
        ("all", tr("library.status_all")),
        ("playing", tr("library.status_playing")),
        ("completed", tr("library.status_completed")),
        ("backlog", tr("library.status_backlog")),
        ("paused", tr("library.status_paused")),
    ):
        win.library_status_filter.addItem(label, key)
    win.library_status_filter.currentIndexChanged.connect(lambda _idx=0: win._filter_library_list())
    win.library_sort_combo = QComboBox()
    win.library_sort_combo.setAccessibleName(tr("library.sort_label"))
    for key, label in (
        ("name", tr("library.sort_name")),
        ("last_played", tr("library.sort_last_played")),
        ("size", tr("library.sort_size")),
        ("protondb", tr("library.sort_protondb")),
    ):
        win.library_sort_combo.addItem(label, key)
    win.library_sort_combo.currentIndexChanged.connect(lambda _idx=0: win._on_library_sort_changed())
    source_row.addWidget(win.library_status_filter)
    source_row.addWidget(win.library_sort_combo)
    lib_layout.addLayout(source_row)

    filter_row = QHBoxLayout()
    filter_row.setSpacing(8)
    win.library_search_input = QLineEdit()
    win.library_search_input.setPlaceholderText(tr("library.search_placeholder"))
    win.library_search_input.setClearButtonEnabled(True)
    win._library_search_timer = QTimer(win)
    win._library_search_timer.setSingleShot(True)
    win._library_search_timer.setInterval(150)
    win._library_search_timer.timeout.connect(win._filter_library_list)

    def _on_search_changed(_text: str = "") -> None:
        # Instant filtering for small libraries & tests; debounced for 150+ games.
        if win.shortcuts_list.rowCount() >= 150:
            win._library_search_timer.start()
        else:
            win._library_search_timer.stop()
            win._filter_library_list()

    win.library_search_input.textChanged.connect(_on_search_changed)
    win.lbl_library_count = QLabel()
    win.lbl_library_count.setObjectName("MutedText")
    filter_row.addWidget(win.library_search_input, 1)
    filter_row.addWidget(win.lbl_library_count)
    win.library_space = StorageLabel(compact=True)
    filter_row.addWidget(win.library_space)
    from .ui_library_grid import set_view

    win.btn_view_list = QPushButton(tr("library.view_list"))
    win.btn_view_grid = QPushButton(tr("library.view_grid"))
    for btn, view, desc in (
        (win.btn_view_list, "list", tr("library.list_accessible_desc")),
        (win.btn_view_grid, "grid", tr("library.grid_accessible_desc")),
    ):
        btn.setObjectName("FilterPill")
        btn.setCheckable(True)
        btn.setAccessibleName(btn.text())
        btn.setAccessibleDescription(desc)
        btn.clicked.connect(lambda _=False, v=view: set_view(win, v))
        filter_row.addWidget(btn)
    lib_layout.addLayout(filter_row)

    win.shortcuts_list = QTableWidget(0, 10)
    win.shortcuts_list.setHorizontalHeaderLabels(
        [
            tr("table.name"),
            tr("table.source"),
            tr("table.runner"),
            tr("table.graphics"),
            tr("table.engine"),
            tr("table.size"),
            tr("table.executable"),
            tr("table.status"),
            tr("table.protondb"),
            tr("table.last_played"),
        ]
    )
    win.shortcuts_list.verticalHeader().setVisible(False)
    win.shortcuts_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    win.shortcuts_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    win.shortcuts_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    header = win.shortcuts_list.horizontalHeader()
    for col in _LIBRARY_HIDDEN_COLS:
        win.shortcuts_list.setColumnHidden(col, True)
    ui_kit.install_dynamic_columns(
        win.shortcuts_list,
        (0.28, 0.12, 0.16, 0.10, 0.10, 0.09, 0.15, 0.11, 0.11, 0.13),
        min_widths=(150, 86, 128, 86, 86, 86, 120, 82, 92, 114),
    )
    header.setSectionsClickable(True)
    fit_library_columns(win.shortcuts_list)
    win.shortcuts_list.setSortingEnabled(True)
    win.shortcuts_list.horizontalHeader().sortIndicatorChanged.connect(
        lambda *_args: QTimer.singleShot(0, win, win._filter_library_list)
    )
    win.shortcuts_list.currentCellChanged.connect(lambda *_args: win._update_library_action_states())
    win.shortcuts_list.doubleClicked.connect(lambda *_args: win._open_configure_game_dialog())
    for enter_key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        configure_shortcut = QShortcut(QKeySequence(enter_key), win.shortcuts_list)
        configure_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        configure_shortcut.setAutoRepeat(False)
        configure_shortcut.activated.connect(lambda: win._open_configure_game_dialog())
    del_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), win.shortcuts_list)
    del_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
    del_shortcut.activated.connect(win._remove_selected_shortcut)
    win.library_splitter = ui_kit.SideSplitter(win.settings, "library/detail_width", 340, 260, 560)
    left_host = QWidget()
    left = QVBoxLayout(left_host)
    left.setContentsMargins(0, 0, 0, 0)
    left.setSpacing(10)
    win.library_splitter.add_main(left_host)
    lib_layout.addWidget(win.library_splitter, 1)
    left.addWidget(win.shortcuts_list, 1)
    from .ui_library_grid import build_library_grid

    grid_widget = build_library_grid(win)
    del_grid_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Delete), win.library_grid)
    del_grid_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
    del_grid_shortcut.activated.connect(win._remove_selected_shortcut)
    win.shortcuts_list.setAccessibleName(tr("library.list_accessible_name"))
    win.shortcuts_list.setAccessibleDescription(tr("library.list_accessible_desc"))
    win.library_grid.setAccessibleName(tr("library.grid_accessible_name"))
    win.library_grid.setAccessibleDescription(tr("library.grid_accessible_desc"))
    win.library_search_input.setAccessibleName(tr("library.search_placeholder"))
    win.library_search_input.setAccessibleDescription(tr("library.search_desc"))
    left.addWidget(grid_widget, 1)
    left.addWidget(_build_library_loading_state(win), 1)
    left.addWidget(_build_library_empty_state(win), 1)
    left.addWidget(_build_library_no_results_state(win), 1)

    win.btn_play_game = QPushButton(tr("library.btn_play"))
    win.btn_play_game.setObjectName("PlayBtn")
    win.btn_play_game.setAccessibleName(tr("library.btn_play"))
    win.btn_play_game.setAccessibleDescription(tr("library.btn_play_desc"))
    win.btn_play_game.clicked.connect(win._play_selected_game)


    def action_descs_for(w: MainWindow, action: QAction) -> str:
        return {
            w.act_favorite: tr("library.btn_favorite_desc"),
            w.act_game_art: tr("art.btn_selected_desc"),
            w.act_move_game: tr("library.btn_move_disk_desc"),
            w.act_ext_to_steam: tr("library.btn_ext_to_steam_desc"),
            w.act_ext_import_saves: tr("library.btn_ext_import_saves_desc"),
            w.act_remove_game: tr("library.btn_uninstall_desc"),
        }.get(action, "")

    win.act_ext_to_steam = QAction(tr("library.btn_ext_to_steam"), win)
    win.act_ext_to_steam.triggered.connect(win._external_add_to_steam)
    win.act_ext_import_saves = QAction(tr("library.btn_ext_import_saves"), win)
    win.act_ext_import_saves.triggered.connect(win._external_import_saves)
    win.btn_configure_game = QPushButton(tr("library.btn_configure_game"))
    win.btn_configure_game.setAccessibleName(tr("library.btn_configure_game"))
    win.btn_configure_game.setAccessibleDescription(tr("library.btn_configure_desc"))
    win.btn_configure_game.clicked.connect(win._open_configure_game_dialog)
    find_shortcut = QShortcut(QKeySequence(QKeySequence.StandardKey.Find), win)
    find_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
    find_shortcut.activated.connect(win._focus_library_search)

    # The selected game's actions, all in the row under the list (one button per action; the
    # QActions keep the enabled/visible state and the Configure dialog reuses two of them).
    win.act_favorite = QAction(tr("library.btn_favorite"), win)
    win.act_favorite.setCheckable(True)
    win.act_favorite.triggered.connect(win._toggle_favorite)
    win.act_move_game = QAction(tr("library.btn_move_disk"), win)
    win.act_move_game.triggered.connect(win._move_selected_game)
    win.act_game_art = QAction(tr("art.btn_selected"), win)
    win.act_remove_game = QAction(tr("library.btn_uninstall"), win)
    win.act_remove_game.triggered.connect(win._remove_selected_shortcut)

    win.act_bulk_proton = QAction(tr("library.btn_bulk_proton"), win)
    win.act_bulk_proton.triggered.connect(lambda: bulk_proton_dialog(win))
    win.act_bulk_optiscaler = QAction(tr("library.btn_bulk_optiscaler"), win)
    win.act_bulk_optiscaler.triggered.connect(win._open_bulk_optiscaler)
    from .ui_library_art import fetch_missing_art, fetch_selected_art

    win.lbl_library_details = QLabel()
    win.lbl_library_details.setTextFormat(Qt.TextFormat.PlainText)
    win.lbl_library_details.setObjectName("MutedText")
    win.lbl_library_details.setWordWrap(True)
    win.lbl_library_details.setVisible(False)
    win.lbl_library_details.setAccessibleName(tr("library.details_accessible_name"))

    win.act_game_art.triggered.connect(lambda: fetch_selected_art(win))
    # What a launch is waiting on (Proton, a download, shaders): shown only while it lasts.
    win.launch_status_bar = QProgressBar()
    win.launch_status_bar.setRange(0, 0)
    win.launch_status_bar.setTextVisible(False)
    win.launch_status_bar.setFixedSize(96, 8)
    win.launch_status_label = QLabel()
    win.launch_status_label.setObjectName("MutedText")
    win.launch_status_label.setWordWrap(True)
    win.launch_status_row = QWidget()
    launch_row = QHBoxLayout(win.launch_status_row)
    launch_row.setContentsMargins(0, 0, 0, 0)
    launch_row.setSpacing(10)
    launch_row.addWidget(win.launch_status_bar, 0, Qt.AlignmentFlag.AlignVCenter)
    launch_row.addWidget(win.launch_status_label, 1)
    win.launch_status_row.setVisible(False)
    # The selected game: one big Play, then Configure / Saves / More. Everything the old row of buttons did is
    # still here: the less common actions live in the More menu (Uninstall last, apart from the others).
    win.game_detail = QFrame()
    win.game_detail.setObjectName("GameDetail")
    pv = QVBoxLayout(win.game_detail)
    pv.setContentsMargins(16, 12, 16, 12)
    pv.setSpacing(6)
    win.lbl_game_cover = QLabel()
    win.lbl_game_cover.setFixedSize(112, 168)
    pv.addWidget(win.lbl_game_cover, 0, Qt.AlignmentFlag.AlignHCenter)
    win.game_detail._shrink_cover = ui_kit.ShrinkCover(win.game_detail, win.lbl_game_cover, rest=300)  # type: ignore[attr-defined]
    title_row = QHBoxLayout()
    title_row.setContentsMargins(0, 0, 0, 0)
    title_row.setSpacing(6)
    win.lbl_game_name = kit_label("", "H2", wrap=True)
    win.btn_favorite = QToolButton()
    win.btn_favorite.setObjectName("FavoriteToggle")
    win.btn_favorite.setCheckable(True)
    win.btn_favorite.setAutoRaise(True)
    win.btn_favorite.setStyleSheet("padding: 2px; min-height: 0px; font-size: 15px;")
    win.btn_favorite.setFixedSize(28, 28)
    win.btn_favorite.setText("☆")
    win.btn_favorite.setAccessibleName(tr("library.btn_favorite"))
    win.btn_favorite.setAccessibleDescription(tr("library.btn_favorite_desc"))
    win.btn_favorite.setToolTip(tr("library.btn_favorite_desc"))

    def _sync_fav_button() -> None:
        checked = win.act_favorite.isChecked()
        win.btn_favorite.setChecked(checked)
        win.btn_favorite.setEnabled(win.act_favorite.isEnabled())
        win.btn_favorite.setText("★" if checked else "☆")

    win.btn_favorite.clicked.connect(win.act_favorite.trigger)
    win.act_favorite.changed.connect(_sync_fav_button)
    win.act_favorite.toggled.connect(lambda _c: _sync_fav_button())
    _sync_fav_button()
    title_row.addWidget(win.lbl_game_name, 1)
    title_row.addWidget(win.btn_favorite, 0, Qt.AlignmentFlag.AlignTop)
    pv.addLayout(title_row)
    chips = FlowLayout(spacing=6)
    win.chip_game_source = chip("", "info")
    win.chip_game_size = chip("")
    win.chip_game_status = chip("", "info")
    win.chip_game_status.hide()
    win.chip_game_protondb = chip("", "")
    win.chip_game_protondb.hide()
    chips.addWidget(win.chip_game_source)
    chips.addWidget(win.chip_game_size)
    chips.addWidget(win.chip_game_status)
    chips.addWidget(win.chip_game_protondb)
    pv.addLayout(chips)
    win.lbl_game_problem = QLabel()
    win.lbl_game_problem.setTextFormat(Qt.TextFormat.PlainText)
    win.lbl_game_problem.setObjectName("UnavailableBanner")
    win.lbl_game_problem.setWordWrap(True)
    win.lbl_game_problem.setVisible(False)
    pv.addWidget(win.lbl_game_problem)
    pv.addWidget(win.lbl_library_details)
    win.lbl_game_note = QLabel()
    win.lbl_game_note.setTextFormat(Qt.TextFormat.PlainText)
    win.lbl_game_note.setObjectName("MutedText")
    win.lbl_game_note.setWordWrap(True)
    win.lbl_game_note.setVisible(False)
    pv.addWidget(win.lbl_game_note)
    pv.addWidget(win.launch_status_row)
    pv.addSpacing(4)  # the buttons sit right under the details, so a taller page never pushes them off screen
    pv.addWidget(win.btn_play_game)
    win.btn_game_saves = QPushButton(tr("library.btn_game_saves"))
    win.btn_game_saves.setAccessibleName(tr("library.btn_game_saves"))
    win.btn_game_saves.setAccessibleDescription(tr("library.btn_game_saves_desc"))
    win.btn_game_saves.clicked.connect(win._show_saves_of_selected_game)
    win.btn_more_actions = QToolButton()
    win.btn_more_actions.setObjectName("More")
    win.btn_more_actions.setText(tr("library.btn_more"))
    win.btn_more_actions.setAccessibleName(tr("library.btn_more"))
    win.btn_more_actions.setAccessibleDescription(tr("library.btn_more_desc"))
    win.btn_more_actions.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    more_menu = QMenu(win.btn_more_actions)
    win.menu_game_status = more_menu.addMenu(tr("library.menu_status"))
    win.act_game_note = QAction(tr("library.btn_edit_note"), win)
    win.act_game_note.triggered.connect(win._edit_selected_game_note)
    more_menu.addAction(win.act_game_note)
    win.act_game_art.setToolTip(action_descs_for(win, win.act_game_art))
    more_menu.addAction(win.act_game_art)
    more_menu.addSeparator()
    for action in (win.act_ext_to_steam, win.act_ext_import_saves):
        action.setToolTip(action_descs_for(win, action))
        more_menu.addAction(action)
    more_menu.addSeparator()
    more_menu.addAction(win.act_remove_game)  # destructive: last and apart
    win.btn_more_actions.setMenu(more_menu)

    win.btn_open_folder = QToolButton()
    win.btn_open_folder.setObjectName("More")
    win.btn_open_folder.setText(tr("library.menu_open_in").rstrip("….") + " ▾")
    win.btn_open_folder.setAccessibleName(tr("library.menu_open_in"))
    win.btn_open_folder.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    win.menu_open_in = QMenu(win.btn_open_folder)
    win.btn_open_folder.setMenu(win.menu_open_in)

    win.act_send_game = QAction(tr("game_transfer.btn_send_lan"), win)
    win.act_send_game.setToolTip(tr("game_transfer.btn_send_lan_desc"))
    win.act_send_game.triggered.connect(win._send_selected_game)
    win.btn_send_game = QPushButton(tr("game_transfer.btn_send_lan"))
    win.btn_send_game.setAccessibleName(tr("game_transfer.btn_send_lan"))
    win.btn_send_game.setAccessibleDescription(tr("game_transfer.btn_send_lan_desc"))
    win.btn_send_game.setToolTip(tr("game_transfer.btn_send_lan_desc"))
    win.btn_send_game.clicked.connect(win._send_selected_game)

    win.act_move_game.setToolTip(action_descs_for(win, win.act_move_game))
    win.btn_move_game = QPushButton(tr("library.btn_move_short"))
    win.btn_move_game.setAccessibleName(tr("library.btn_move_disk"))
    win.btn_move_game.setAccessibleDescription(tr("library.btn_move_disk_desc"))
    win.btn_move_game.setToolTip(tr("library.btn_move_disk_desc"))
    win.btn_move_game.clicked.connect(win.act_move_game.trigger)

    def _sync_move_button() -> None:
        win.btn_move_game.setEnabled(win.act_move_game.isEnabled())

    win.act_move_game.changed.connect(_sync_move_button)
    _sync_move_button()

    for compact in (
        win.btn_configure_game, win.btn_game_saves, win.btn_send_game,
        win.btn_move_game, win.btn_open_folder, win.btn_more_actions,
    ):
        compact.setStyleSheet("padding: 6px 6px;")
        compact.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    actions_grid = QGridLayout()
    actions_grid.setContentsMargins(0, 0, 0, 0)
    actions_grid.setSpacing(6)
    actions_grid.addWidget(win.btn_configure_game, 0, 0)
    actions_grid.addWidget(win.btn_game_saves, 0, 1)
    actions_grid.addWidget(win.btn_send_game, 0, 2)
    actions_grid.addWidget(win.btn_move_game, 1, 0)
    actions_grid.addWidget(win.btn_open_folder, 1, 1)
    actions_grid.addWidget(win.btn_more_actions, 1, 2)
    for col in range(3):
        actions_grid.setColumnStretch(col, 1)
    pv.addLayout(actions_grid)
    pv.addStretch(1)
    win.library_splitter.add_side(win.game_detail)

    # Every game at once (Proton, OptiScaler, missing covers): a menu next to the filters, not a card.
    win.act_all_art = QAction(tr("art.btn_missing"), win)
    win.act_all_art.setToolTip(tr("art.btn_missing_hint"))
    win.act_all_art.triggered.connect(lambda: fetch_missing_art(win))
    win.act_bulk_proton.setToolTip(tr("library.bulk_proton_hint"))
    win.act_bulk_optiscaler.setToolTip(tr("library.bulk_optiscaler_hint"))
    win.btn_all_games = QToolButton()
    win.btn_all_games.setObjectName("More")
    win.btn_all_games.setStyleSheet("min-height: 20px;")  # sits among the filter pills: not as tall as an action button
    win.btn_all_games.setText(tr("library.btn_all_games"))
    win.btn_all_games.setAccessibleName(tr("library.btn_all_games"))
    win.btn_all_games.setAccessibleDescription(tr("library.btn_all_games_desc"))
    win.btn_all_games.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    all_menu = QMenu(win.btn_all_games)
    all_menu.addAction(win.act_bulk_proton)
    all_menu.addAction(win.act_bulk_optiscaler)
    all_menu.addAction(win.act_all_art)
    win.btn_all_games.setMenu(all_menu)
    source_row.addWidget(win.btn_all_games)
    win.shortcuts_list.setVisible(False)
    win.shortcuts_list.setMinimumHeight(160)
    my_lib_layout.addWidget(lib_card, 1)
    win.library_card = lib_card
    layout.addWidget(my_lib_page, 1)
    return page


class _FillViewport(QObject):
    """Keep `card` as tall as the visible part of its scroll area, so its stretchy list gets the screen
    (on a 1280x800 Deck the Games card fills the view; the "All games at once" card sits below the fold)."""

    def __init__(self, area: QScrollArea, card: QWidget) -> None:
        super().__init__(area)
        self._area = area
        self._card = card
        area.viewport().installEventFilter(self)

    def refit(self) -> None:
        page = self._area.widget()
        if page is None:
            return
        top = self._card.mapTo(page, QPoint(0, 0)).y()
        self._card.setMinimumHeight(max(0, self._area.viewport().height() - top - 4))

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Resize:
            self.refit()
            QTimer.singleShot(0, self.refit)  # again once the layout has placed the card
        return False


def fit_card_to_viewport(area: QScrollArea, card: QWidget) -> None:
    area._fill_viewport = _FillViewport(area, card)  # type: ignore[attr-defined]


def action_button(action: QAction, object_name: str = "") -> QPushButton:
    """A push button that shows and triggers `action` (text, enabled, visible and checked follow it)."""
    btn = QPushButton(action.text())
    if object_name:
        btn.setObjectName(object_name)

    def sync() -> None:
        btn.setText(action.text())
        btn.setAccessibleName(action.text().replace("&", ""))
        btn.setToolTip(action.toolTip() if action.toolTip() != action.text().replace("&", "") else "")
        btn.setEnabled(action.isEnabled())
        btn.setCheckable(action.isCheckable())
        btn.setChecked(action.isChecked())
        if not action.isVisible():
            btn.hide()
        elif btn.parentWidget() is not None:  # never show a parentless button as a window
            btn.show()

    action.changed.connect(sync)
    action.toggled.connect(lambda _on: sync())
    btn.clicked.connect(lambda _checked=False: action.trigger())
    sync()
    return btn


def update_sgdb_state(win: MainWindow) -> None:
    """Say whether a SteamGridDB key is saved (the key itself is never shown)."""
    from .steamgriddb import api_key

    win.lbl_sgdb_state.setText(tr("sgdb.state_set") if api_key() else tr("sgdb.state_unset"))


def _settings_action_row(
    title_text: str,
    desc_text: str,
    button: QPushButton,
    *,
    extra: QWidget | None = None,
) -> QWidget:
    """One settings row: plain title + description (+ optional status) on the left, button on the right."""
    from .ui_kit import label as kit_label

    row = QWidget()
    lay = QHBoxLayout(row)
    lay.setContentsMargins(0, 4, 0, 4)
    lay.setSpacing(16)
    col = QVBoxLayout()
    col.setSpacing(2)
    col.addWidget(kit_label(title_text, "H2"))
    col.addWidget(kit_label(desc_text, "Sub", wrap=True))
    if extra is not None:
        col.addWidget(extra)
    lay.addLayout(col, 1)
    lay.addWidget(button, 0, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignRight)
    return row


def build_appearance_card(win: MainWindow) -> QWidget:
    """Settings > Appearance and language card."""
    win.theme_combo = QComboBox()
    win.theme_combo.addItem(tr("header.theme.auto"), "auto")
    win.theme_combo.addItem(tr("header.theme.dark"), "dark")
    win.theme_combo.addItem(tr("header.theme.light"), "light")
    win.theme_combo.currentIndexChanged.connect(win._on_theme_changed)
    win.lang_combo = QComboBox()
    win.lang_combo.addItem(tr("header.language.auto"), "auto")
    for code, disp in available_languages():
        win.lang_combo.addItem(disp, code)
    lidx = win.lang_combo.findData(str(win.settings.value("language", "auto")))
    if lidx >= 0:
        win.lang_combo.setCurrentIndex(lidx)
    win.lang_combo.currentIndexChanged.connect(win._on_language_changed)

    prefs, prefs_layout, _top = section_card(tr("settings.appearance_title"), tr("settings.appearance_hint"))
    form = QFormLayout()
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
    form.addRow(tr("header.theme"), win.theme_combo)
    form.addRow(tr("header.language"), win.lang_combo)
    prefs_layout.addLayout(form)
    return prefs


def build_backup_diagnostics_card(win: MainWindow) -> QWidget:
    """Settings > Backup and diagnostics card: rarely used system and transfer actions."""
    from .ui_kit import divider

    system, system_layout, _system_top = section_card(
        tr("settings.backup_diag_title"), tr("settings.backup_diag_hint")
    )

    btn_export = QPushButton(tr("transfer.export_btn"))
    btn_export.setToolTip(tr("transfer.export_tip"))
    btn_export.clicked.connect(win._export_settings)
    system_layout.addWidget(
        _settings_action_row(tr("settings.row_export_title"), tr("settings.row_export_desc"), btn_export)
    )

    btn_import = QPushButton(tr("transfer.import_btn"))
    btn_import.setToolTip(tr("transfer.import_tip"))
    btn_import.clicked.connect(win._import_settings)
    system_layout.addWidget(
        _settings_action_row(tr("settings.row_import_title"), tr("settings.row_import_desc"), btn_import)
    )

    win.btn_copy_diag = QPushButton(tr("maint.copy_diagnostics"))
    win.btn_copy_diag.setToolTip(tr("maint.copy_diagnostics_tip"))
    win.btn_copy_diag.clicked.connect(win._copy_diagnostics)
    system_layout.addWidget(
        _settings_action_row(tr("settings.row_diag_title"), tr("settings.row_diag_desc"), win.btn_copy_diag)
    )

    win.chk_installer_debug = ui_kit.WrapCheckBox(tr("settings.installer_debug"))
    system_layout.addWidget(win.chk_installer_debug)
    system_layout.addWidget(note_label(tr("settings.installer_debug_hint")))

    # Artwork: the SteamGridDB key (never shown, only whether one is saved).
    win.lbl_sgdb_state = note_label()
    btn_sgdb = QPushButton(tr("sgdb.btn"))
    btn_sgdb.setToolTip(tr("sgdb.tip"))
    btn_sgdb.clicked.connect(win._set_steamgriddb_key)
    update_sgdb_state(win)
    system_layout.addWidget(
        _settings_action_row(
            tr("settings.row_sgdb_title"), tr("settings.row_sgdb_desc"),
            btn_sgdb, extra=win.lbl_sgdb_state,
        )
    )

    win.steam_status_lbl = QLabel(win._format_steam_status_text())
    win.steam_status_lbl.setWordWrap(True)
    win.btn_redetect_steam = QPushButton(tr("sidebar.redetect_steam"))
    win.btn_redetect_steam.setToolTip(tr("settings.redetect_hint"))
    win.btn_redetect_steam.clicked.connect(win._redetect_steam)
    system_layout.addWidget(
        _settings_action_row(
            tr("settings.row_steam_title"), tr("settings.row_steam_desc"),
            win.btn_redetect_steam, extra=win.steam_status_lbl,
        )
    )

    sys_form = QFormLayout()
    win.steam_account_combo = QComboBox()
    win.steam_account_combo.setToolTip(tr("settings.steam_account_hint"))
    win.steam_account_combo.currentIndexChanged.connect(win._on_steam_account_changed)
    sys_form.addRow(tr("settings.row_steam_account_title"), win.steam_account_combo)
    sys_form.setRowVisible(win.steam_account_combo, False)  # shown with more than one account
    win._settings_system_form = sys_form
    from .ui_hardware import build_hardware_rows, refresh_hardware_card

    build_hardware_rows(win, sys_form)
    refresh_hardware_card(win)
    system_layout.addLayout(sys_form)

    ntsync_status = QLabel()
    ntsync_status.setObjectName("MutedText")
    ntsync_status.setWordWrap(True)
    btn_ntsync = QPushButton(tr("ntsync.enable"))

    def refresh_ntsync() -> str:
        state = check_ntsync()
        ntsync_status.setText({
            "active": tr("ntsync.active"),
            "no_access": tr("ntsync.no_access"),
            "available": tr("ntsync.available"),
            "unsupported": tr("ntsync.unsupported"),
        }[state])
        btn_ntsync.setVisible(state in {"available", "no_access"} and not is_immutable_os())
        btn_ntsync.setEnabled(True)
        return state

    def ntsync_error(err: str) -> None:
        refresh_ntsync()
        if win._closing_pending:
            return
        box = QMessageBox(win)
        box.setWindowTitle(__app_name__)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(err)
        box.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        box.setStandardButtons(QMessageBox.StandardButton.Ok)
        box.exec()

    def ntsync_done(ok: bool, out: str) -> None:
        if not ok:
            ntsync_error(out)
        elif refresh_ntsync() != "active":
            ntsync_error(tr("ntsync.inactive"))
        elif not win._closing_pending:
            win.notify(tr("ntsync.enabled"), "success")

    def activate_ntsync() -> None:
        if not ask_yes_no(win, tr("ntsync.confirm")):
            return
        btn_ntsync.setEnabled(False)
        win._run_pkexec(lambda: enable_ntsync(confirmed=True), on_result=ntsync_done, on_error=ntsync_error)

    btn_ntsync.clicked.connect(activate_ntsync)
    refresh_ntsync()
    system_layout.addWidget(
        _settings_action_row(
            tr("settings.row_ntsync_title"), tr("settings.row_ntsync_desc"),
            btn_ntsync, extra=ntsync_status,
        )
    )

    system_layout.addWidget(divider())
    btn_about = QPushButton(tr("header.about"))
    btn_about.setToolTip(tr("settings.about_hint"))
    btn_about.clicked.connect(win._show_about_dialog)
    system_layout.addWidget(
        _settings_action_row(tr("settings.row_about_title"), tr("settings.row_about_desc"), btn_about)
    )

    win._update_steam_status_style()
    return system


def build_settings_page(win: MainWindow) -> QWidget:
    """Settings > General: Appearance and Backup/Diagnostics cards."""
    page, layout = section_page()
    layout.addWidget(build_appearance_card(win))
    layout.addWidget(build_backup_diagnostics_card(win))
    layout.addStretch(1)
    return page
