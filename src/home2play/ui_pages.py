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
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from . import __app_name__
from .i18n import available_languages, tr
from .modes import is_immutable_os
from .runtime_manager import check_ntsync, enable_ntsync
from .standalone import (
    uses_library_layout,
)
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
    action_grid,
    action_row,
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

if TYPE_CHECKING:
    from .ui import MainWindow


def _intent_card(title: str, desc: str, tip: str = "") -> QPushButton:
    """A big clickable card: what the person has (title) and what happens next (desc)."""
    btn = QPushButton()
    btn.setObjectName("IntentCard")
    btn.setAccessibleName(title)
    btn.setAccessibleDescription(desc)
    btn.setToolTip(tip or desc)
    btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
    btn.setMinimumHeight(132)
    lay = QVBoxLayout(btn)
    lay.setContentsMargins(18, 14, 18, 14)
    lay.setSpacing(6)
    for text, name in ((title, "SectionTitle"), (desc, "MutedText")):
        lbl = QLabel(text)
        lbl.setObjectName(name)
        lbl.setWordWrap(True)
        lbl.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        lay.addWidget(lbl)
    lay.addStretch(1)
    return btn


def build_extract_page(win: MainWindow) -> QWidget:
    page, layout = page_layout(tr("install.page_title"), tr("install.page_subtitle"))
    win._install_stage = STAGE_CHOICE
    win._install_gen = 0
    win._extract_src_ok = ""
    win._extract_src_dirty = False
    win._install_mismatch_path = ""
    win._install_mismatch_target = ""
    win.install_stack = QStackedWidget()

    # Start screen: what do you have? Dropping a file or folder here opens the right step.
    choice = DropZoneFrame()
    choice.file_dropped.connect(win._set_extract_source)
    win.install_choice_page = choice
    choice_lay = QVBoxLayout(choice)
    choice_lay.setContentsMargins(18, 16, 18, 16)
    choice_lay.setSpacing(12)
    choice_title = QLabel(tr("install.choice_title"))
    choice_title.setObjectName("SectionTitle")
    choice_lay.addWidget(choice_title)
    cards_row = QHBoxLayout()
    cards_row.setSpacing(12)
    win.btn_choice_installer = _intent_card(
        tr("install.choice_installer_title"), tr("install.choice_installer_desc")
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
    for card in (win.btn_choice_installer, win.btn_choice_folder, win.btn_adopt_games):
        cards_row.addWidget(card, 1)
    choice_lay.addLayout(cards_row)
    choice_lay.addWidget(note_label(tr("install.choice_footer")))
    choice_lay.addStretch(1)
    win.install_stack.addWidget(choice)

    # Steps: back to the cards, a warning when the chosen path fits the other step, then the step itself.
    work = DropZoneFrame()
    work.setObjectName("InstallWork")  # accepts drops, without the dashed card look
    work.file_dropped.connect(win._set_extract_source)
    work_lay = QVBoxLayout(work)
    work_lay.setContentsMargins(0, 0, 0, 0)
    work_lay.setSpacing(12)
    top_row = QHBoxLayout()
    win.btn_install_back = QPushButton(tr("install.back"))
    win.btn_install_back.setAccessibleName(tr("install.back"))
    win.btn_install_back.setAccessibleDescription(tr("install.back_desc"))
    win.btn_install_back.clicked.connect(lambda _=False: win._set_install_stage(STAGE_CHOICE))
    win.lbl_install_stage = QLabel()
    win.lbl_install_stage.setObjectName("SectionTitle")
    top_row.addWidget(win.btn_install_back)
    top_row.addWidget(win.lbl_install_stage, 1)
    work_lay.addLayout(top_row)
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


    btn_row = FlowLayout(spacing=8)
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
    run_box_lay.addLayout(btn_row)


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
    work_lay.addStretch(0)  # the installer step stays at the top; the folder step fills the page
    win.install_stack.addWidget(work)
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
    scan_row.addStretch()
    scan_row.addWidget(win.btn_scan_folders)
    scan_row.addWidget(win.btn_pick_folder)
    scan_row.addWidget(btn_browse_exe)
    # The folder step's list (header, table, decisions) sits in one box so the installer step can hide it.
    win.install_list_box = QWidget()
    list_box_lay = QVBoxLayout(win.install_list_box)
    list_box_lay.setContentsMargins(0, 0, 0, 0)
    list_box_lay.setSpacing(10)
    list_box_lay.addLayout(scan_row)

    win.games_list = QTableWidget(1, 3)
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
    win.games_list.horizontalHeader().setSectionResizeMode(
        0, QHeaderView.ResizeMode.ResizeToContents
    )
    win.games_list.horizontalHeader().setSectionResizeMode(
        1, QHeaderView.ResizeMode.Stretch
    )
    win.games_list.horizontalHeader().setSectionResizeMode(
        2, QHeaderView.ResizeMode.ResizeToContents
    )
    win.games_list.horizontalHeader().setSectionsClickable(True)
    win.games_list.currentCellChanged.connect(
        lambda row, _column, _previous_row, _previous_column: win._on_game_selected(row)
    )
    list_box_lay.addWidget(win.games_list, 1)
    # Only games are listed; other programs found (tools, installers...) stay one tick away.
    win.chk_show_other_programs = QCheckBox()
    win.chk_show_other_programs.setVisible(False)
    win.chk_show_other_programs.toggled.connect(lambda _on: win._show_detected_games())
    decisions_row = QHBoxLayout()
    decisions_row.addWidget(win.chk_show_other_programs)
    decisions_row.addStretch()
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

    # Step 2 (Game): which folder and exe, its name, the Steam match and the cover preview.
    cfg_split = QSplitter(Qt.Orientation.Horizontal)
    cfg_split.setChildrenCollapsible(False)

    form_widget = QWidget()
    form = QFormLayout(form_widget)
    form.setContentsMargins(0, 0, 8, 0)
    form.setSpacing(10)

    win._match_install_timer = QTimer(win)
    win._match_install_timer.setSingleShot(True)
    win._match_install_timer.setInterval(180)
    win._match_install_timer.timeout.connect(win._update_remove_existing_state)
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

    win.add_name = QLineEdit()
    win.add_name.setPlaceholderText(tr("install.dest_placeholder"))
    win.add_name.setAccessibleName(tr("install.folder_label"))
    win.add_name.setAccessibleDescription(tr("install.dest_placeholder"))
    win.add_name.textChanged.connect(lambda: win._match_install_timer.start())
    win.add_name.textEdited.connect(win._on_add_name_edited)
    form.addRow(tr("install.folder_label"), win.add_name)

    win.steam_match_combo = QComboBox()
    win.steam_match_combo.setAccessibleName(tr("add.match_label"))
    win.steam_match_combo.setAccessibleDescription(tr("add.match_desc"))
    win.steam_match_combo.setSizeAdjustPolicy(
        QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
    )
    win.steam_match_combo.setMinimumContentsLength(24)
    win.steam_match_combo.currentIndexChanged.connect(win._on_steam_match_changed)
    # One line for the Steam match: the result picked, and the search that fills it.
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
    form.addRow(tr("add.match_label"), art_row)
    win._add_form = form
    win._steam_art_row = art_row

    # Step 3 (where and how it runs) has its own card: library, mode, presets, shortcuts.
    run_form = QFormLayout()
    run_form.setSpacing(10)

    win.add_library_combo = QComboBox()
    win.add_library_combo.setToolTip(tr("add.library_tooltip"))
    win.add_library_combo.setAccessibleName(tr("add.library"))
    win.add_library_combo.setAccessibleDescription(tr("add.library_tooltip"))
    win.add_library_combo.currentIndexChanged.connect(win._remember_library_choice)
    run_form.addRow(tr("add.library"), win.add_library_combo)
    if not uses_library_layout():
        win.add_library_combo.setVisible(False)
        label_item = run_form.labelForField(win.add_library_combo)
        if label_item is not None:
            label_item.setVisible(False)

    win.chk_keep_in_place = QCheckBox(tr("add.keep_in_place"))
    win.chk_keep_in_place.setChecked(False)
    win.chk_keep_in_place.setAccessibleName(tr("add.keep_in_place"))
    win.chk_keep_in_place.setAccessibleDescription(tr("add.keep_in_place_desc"))
    run_form.addRow("", win.chk_keep_in_place)

    # Who runs the game: Steam (Steam mode) or home2play itself (Standalone mode).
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
    mode_col.setSpacing(4)
    mode_col.addWidget(win.install_mode_choices)
    mode_col.addWidget(win.lbl_install_mode)
    mode_col.addWidget(win.lbl_mode_note)
    run_form.addRow(tr("mode.label"), mode_box)

    win._add_launch_options = ""
    # New games start with the options used last; they are changed in the Library's Configure.
    win.lbl_add_presets = QLabel()
    win.lbl_add_presets.setObjectName("MutedText")
    win.lbl_add_presets.setWordWrap(True)
    run_form.addRow(tr("add.presets_label"), win.lbl_add_presets)

    # Standalone mode: where to find the game besides the Library.
    targets_row = FlowLayout(spacing=16)
    # Standalone launchers start as they were left last time.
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
    # Shows where a Steam-mode game goes; follows the mode, never clicked on its own.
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
    run_form.addRow(tr("add.shortcuts_label"), targets_box)
    # Steam mode: Steam closes to write the shortcut.
    win.chk_restart = QCheckBox(tr("add.reopen_steam"))
    win.chk_restart.setChecked(True)
    win.chk_restart.setToolTip(tr("add.reopen_steam_tooltip"))
    win.chk_restart.setAccessibleName(tr("add.reopen_steam"))
    win.chk_restart.setAccessibleDescription(tr("add.reopen_steam_tooltip"))
    run_form.addRow("", win.chk_restart)
    # The installer step only needs the library; these rows belong to adding the game.
    win._add_run_form = run_form
    win._run_extra_rows = (win.chk_keep_in_place, mode_box, win.lbl_add_presets, targets_box)

    cfg_split.addWidget(form_widget)

    preview_wrap = win.install_preview_box = QWidget()
    preview_lay = QVBoxLayout(preview_wrap)
    preview_lay.setContentsMargins(8, 0, 0, 0)
    win.preview_label = QLabel(tr("install.art_preview_empty"))
    win.preview_label.setObjectName("PreviewBox")
    win.preview_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    win.preview_label.setWordWrap(True)
    win.preview_label.setMinimumSize(180, 108)
    preview_lay.addWidget(win.preview_label)
    preview_lay.addStretch()
    cfg_split.addWidget(preview_wrap)
    cfg_split.setStretchFactor(0, 1)
    cfg_split.setStretchFactor(1, 0)
    cfg_split.setSizes([700, 240])
    list_layout.addWidget(cfg_split)
    layout.addWidget(list_card)

    run_card, run_layout, _top = section_card(tr("install.run_title"))
    run_layout.addLayout(run_form)
    actions_row = FlowLayout(spacing=8)
    win.btn_install = QPushButton(tr("install.btn_install"))
    win.btn_install.setObjectName("primaryBtn")
    win.btn_install.setAccessibleName(tr("install.btn_install"))
    win.btn_install.setAccessibleDescription(tr("install.btn_install_desc"))
    win.btn_install.clicked.connect(win._install_selected)
    actions_row.addWidget(win.btn_install)
    win.chk_keep_in_place.toggled.connect(win._update_install_label)
    win._update_install_label()

    win.btn_remove_existing = QPushButton(tr("add.btn_remove_existing"))
    win.btn_remove_existing.setObjectName("dangerBtn")
    win.btn_remove_existing.setAccessibleName(tr("add.btn_remove_existing"))
    win.btn_remove_existing.setAccessibleDescription(tr("add.btn_remove_existing_desc"))
    win.btn_remove_existing.clicked.connect(win._remove_existing_from_add)
    win.btn_remove_existing.setVisible(False)
    actions_row.addWidget(win.btn_remove_existing)
    win.install_actions_box = QWidget()
    actions_box_lay = QVBoxLayout(win.install_actions_box)
    actions_box_lay.setContentsMargins(0, 0, 0, 0)
    actions_box_lay.addLayout(actions_row)
    run_layout.addWidget(win.install_actions_box)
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


_LIBRARY_MIN_WIDTHS = (220, 130, 150, 100, 120, 95, 220)
_LIBRARY_HIDDEN_COLS = (3, 4, 6)  # Graphics, Engine, Executable: kept searchable + in row tooltips


def fit_library_columns(table: QTableWidget, *, columns: tuple[int, ...] | None = None) -> None:
    """Size visible library list columns to fit headers and cell text without ellipsis truncation."""
    cols = columns if columns is not None else tuple(range(table.columnCount()))
    for col in cols:
        if table.isColumnHidden(col) or col == 0:
            continue
        table.resizeColumnToContents(col)
        min_w = _LIBRARY_MIN_WIDTHS[col] if col < len(_LIBRARY_MIN_WIDTHS) else 80
        # Extra buffer accounts for QSS cell/header padding and the sort indicator arrow.
        table.setColumnWidth(col, max(table.columnWidth(col) + 20, min_w))


def build_library_page(win: MainWindow) -> QWidget:
    page = QWidget()
    layout = QVBoxLayout(page)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)

    my_lib_page, my_lib_layout = page_layout(tr("library.page_title"), tr("library.page_subtitle"))


    # 1. The games: pick one, then act on it (the everyday part).
    lib_card, lib_layout, top = section_card(tr("library.shortcuts_title"))
    win.btn_reload = QPushButton(tr("save_sync.btn_refresh"))
    win.btn_reload.setToolTip(tr("library.btn_reload_tip"))
    win.btn_reload.setAccessibleName(tr("save_sync.btn_refresh"))
    win.btn_reload.setAccessibleDescription(tr("library.btn_reload_tip"))
    win.btn_reload.clicked.connect(win._refresh_shortcuts)
    top.addWidget(win.btn_reload)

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
    source_row = QHBoxLayout()
    source_row.setSpacing(6)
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
    source_row.addStretch()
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

    win.shortcuts_list = QTableWidget(0, 7)
    win.shortcuts_list.setHorizontalHeaderLabels(
        [
            tr("table.name"),
            tr("table.source"),
            tr("table.runner"),
            tr("table.graphics"),
            tr("table.engine"),
            tr("table.size"),
            tr("table.executable"),
        ]
    )
    win.shortcuts_list.verticalHeader().setVisible(False)
    win.shortcuts_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
    win.shortcuts_list.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
    win.shortcuts_list.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
    header = win.shortcuts_list.horizontalHeader()
    header.setMinimumSectionSize(70)
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for col in range(1, win.shortcuts_list.columnCount()):
        header.setSectionResizeMode(col, QHeaderView.ResizeMode.Interactive)
    for col in _LIBRARY_HIDDEN_COLS:
        win.shortcuts_list.setColumnHidden(col, True)
    header.setStretchLastSection(False)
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
    lib_layout.addWidget(win.shortcuts_list, 1)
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
    lib_layout.addWidget(grid_widget, 1)
    lib_layout.addWidget(_build_library_loading_state(win), 1)
    lib_layout.addWidget(_build_library_empty_state(win), 1)
    lib_layout.addWidget(_build_library_no_results_state(win), 1)

    win.btn_play_game = QPushButton(tr("library.btn_play"))
    win.btn_play_game.setObjectName("primaryBtn")
    win.btn_play_game.setAccessibleName(tr("library.btn_play"))
    win.btn_play_game.setAccessibleDescription(tr("library.btn_play_desc"))
    win.btn_play_game.clicked.connect(win._play_selected_game)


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
    lib_layout.addWidget(win.lbl_library_details)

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
    lib_layout.addWidget(win.launch_status_row)
    footer = QHBoxLayout()
    footer.setSpacing(8)
    lib_layout.addLayout(footer)
    footer.addWidget(win.btn_play_game)
    footer.addWidget(win.btn_configure_game)
    action_descs = {
        win.act_favorite: tr("library.btn_favorite_desc"),
        win.act_game_art: tr("art.btn_selected_desc"),
        win.act_move_game: tr("library.btn_move_disk_desc"),
        win.act_ext_to_steam: tr("library.btn_ext_to_steam_desc"),
        win.act_ext_import_saves: tr("library.btn_ext_import_saves_desc"),
        win.act_remove_game: tr("library.btn_uninstall_desc"),
    }
    win.game_action_buttons = {}
    for action in (
        win.act_favorite, win.act_game_art, win.act_move_game,
        win.act_ext_to_steam, win.act_ext_import_saves, win.act_remove_game,
    ):
        btn = action_button(action, "dangerBtn" if action is win.act_remove_game else "")
        btn.setAccessibleDescription(action_descs[action])
        footer.addWidget(btn)
        win.game_action_buttons[action] = btn
    footer.addStretch(1)
    # Takes the room the Covers view leaves (it is capped at a row and a half), keeping the buttons
    # right under the covers; the List view (stretch 1) still fills the card.
    lib_layout.addStretch(0)
    win.shortcuts_list.setVisible(False)
    win.shortcuts_list.setMinimumHeight(160)
    # The grid's own minimumSizeHint keeps one full row of covers visible.

    # 2. Every game at once (games are added on the Install tab).
    all_card, all_layout, _all_top = section_card(tr("library.section_all"))
    win.btn_all_art = QPushButton(tr("art.btn_missing"))
    win.btn_all_art.clicked.connect(lambda: fetch_missing_art(win))
    all_grid = action_grid()
    action_row(all_grid, 0, action_button(win.act_bulk_proton), tr("library.bulk_proton_hint"))
    action_row(all_grid, 1, action_button(win.act_bulk_optiscaler), tr("library.bulk_optiscaler_hint"))
    action_row(all_grid, 2, win.btn_all_art, tr("art.btn_missing_hint"))
    all_layout.addLayout(all_grid)
    my_lib_layout.addWidget(lib_card, 1)
    my_lib_layout.addWidget(all_card)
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


def build_settings_page(win: MainWindow) -> QWidget:
    """Settings > General: preferences (look, artwork) and the system (Steam, this PC, the app)."""
    page, layout = section_page()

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
    # Artwork: the SteamGridDB key (never shown, only whether one is saved).
    win.lbl_sgdb_state = note_label()
    btn_sgdb = QPushButton(tr("sgdb.btn"))
    btn_sgdb.setToolTip(tr("sgdb.tip"))
    btn_sgdb.clicked.connect(win._set_steamgriddb_key)
    sgdb_row = QHBoxLayout()
    sgdb_row.addWidget(btn_sgdb)
    sgdb_row.addWidget(win.lbl_sgdb_state)
    sgdb_row.addStretch()
    update_sgdb_state(win)

    # Preferences: one setting per line.
    prefs, prefs_layout, _top = section_card(tr("settings.prefs_title"))
    form = QFormLayout()
    form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.FieldsStayAtSizeHint)
    form.addRow(tr("header.theme"), win.theme_combo)
    form.addRow(tr("header.language"), win.lang_combo)
    form.addRow(tr("settings.art_label"), sgdb_row)
    prefs_layout.addLayout(form)
    prefs_layout.addWidget(note_label(tr("settings.prefs_hint")))
    layout.addWidget(prefs)

    # System: the Steam in use, this computer, and the app itself.
    system, system_layout, system_top = section_card(tr("settings.system_title"))
    win.btn_redetect_steam = QPushButton(tr("sidebar.redetect_steam"))
    win.btn_redetect_steam.setToolTip(tr("settings.redetect_hint"))
    win.btn_redetect_steam.clicked.connect(win._redetect_steam)
    system_top.addWidget(win.btn_redetect_steam)
    sys_form = QFormLayout()
    win.steam_status_lbl = QLabel(win._format_steam_status_text())
    win.steam_status_lbl.setWordWrap(True)
    sys_form.addRow(tr("settings.steam_title"), win.steam_status_lbl)
    win.steam_account_combo = QComboBox()
    win.steam_account_combo.setToolTip(tr("settings.steam_account_hint"))
    win.steam_account_combo.currentIndexChanged.connect(win._on_steam_account_changed)
    sys_form.addRow(tr("settings.steam_account_label"), win.steam_account_combo)
    sys_form.setRowVisible(win.steam_account_combo, False)  # shown with more than one account
    win._settings_system_form = sys_form
    from .ui_hardware import build_hardware_rows, refresh_hardware_card

    build_hardware_rows(win, sys_form)
    refresh_hardware_card(win)
    ntsync_status = QLabel()
    btn_ntsync = QPushButton(tr("ntsync.enable"))
    ntsync_row = QHBoxLayout()
    ntsync_row.addWidget(ntsync_status)
    ntsync_row.addWidget(btn_ntsync)
    ntsync_row.addStretch()
    sys_form.addRow(tr("ntsync.label"), ntsync_row)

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
    system_layout.addLayout(sys_form)
    btn_about = QPushButton(tr("header.about"))
    btn_about.setToolTip(tr("settings.about_hint"))
    btn_about.clicked.connect(win._show_about_dialog)
    win.btn_copy_diag = QPushButton(tr("maint.copy_diagnostics"))
    win.btn_copy_diag.setToolTip(tr("maint.copy_diagnostics_tip"))
    win.btn_copy_diag.clicked.connect(win._copy_diagnostics)
    app_row = QHBoxLayout()
    app_row.addWidget(btn_about)
    app_row.addWidget(win.btn_copy_diag)
    btn_export = QPushButton(tr("transfer.export_btn"))
    btn_export.setToolTip(tr("transfer.export_tip"))
    btn_export.clicked.connect(win._export_settings)
    btn_import = QPushButton(tr("transfer.import_btn"))
    btn_import.setToolTip(tr("transfer.import_tip"))
    btn_import.clicked.connect(win._import_settings)
    app_row.addWidget(btn_export)
    app_row.addWidget(btn_import)
    app_row.addStretch()
    system_layout.addLayout(app_row)
    layout.addWidget(system)
    layout.addStretch(1)
    win._update_steam_status_style()
    return page
