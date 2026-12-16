"""Modern KDE-inspired Dark and Light themes with Qt6 system auto-detection."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from string import Template
from typing import Literal

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPalette, QPen
from PySide6.QtWidgets import QApplication

from .app_paths import cache_dir

ThemeMode = Literal["auto", "dark", "light"]

# Four-stop vertical gradients (top to bottom) for covers of games that have no artwork yet.
GRADIENT_PAPERS: tuple[tuple[str, str, str, str], ...] = (
    ("#5A0104", "#FC0203", "#FD9503", "#FDE9D6"), ("#FE4801", "#FC8D01", "#FDB825", "#FDD8A5"),
    ("#14002E", "#5D208F", "#B4566A", "#FFD60A"), ("#0F1C4D", "#6D4CE8", "#926267", "#FFD29D"),
    ("#0E0C1F", "#3A2A8C", "#8A434C", "#FFC58F"), ("#9D8189", "#F4ACB7", "#FFC9D3", "#FFE5D9"),
    ("#B490C8", "#FF9A9E", "#FBC2EB", "#FAD0C4"), ("#5C536A", "#B5428F", "#FD6A7F", "#FDFEF8"),
    ("#1C023E", "#8502AE", "#E551C2", "#D075FC"), ("#0A0A12", "#562EA4", "#D958A8", "#22D3EE"),
    ("#485DDA", "#FC521A", "#86ABE2", "#FEC5FF"), ("#374265", "#718698", "#9AB1BE", "#F7F0E6"),
    ("#04448C", "#5286B5", "#00B4D8", "#CAF0F8"), ("#0A0D14", "#308FD8", "#EC7A2A", "#EAC697"),
    ("#015C88", "#0BEAEE", "#8DD9EA", "#F0C0FD"), ("#081D16", "#33634D", "#52B788", "#D8F3DC"),
    ("#10221C", "#4F635C", "#2DD4A3", "#E6FFF7"), ("#024516", "#739726", "#06D4CB", "#D1E573"),
    ("#0278C2", "#7B8C0D", "#FFED03", "#F8F2E6"), ("#172108", "#637C18", "#C9F31D", "#F6FFD9"),
)


def contrast_ratio(a: QColor, b: QColor) -> float:
    """WCAG 2 contrast ratio between two colors (1.0 to 21.0)."""

    def luminance(c: QColor) -> float:
        def channel(v: float) -> float:
            return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

        return 0.2126 * channel(c.redF()) + 0.7152 * channel(c.greenF()) + 0.0722 * channel(c.blueF())

    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)

_THEME_QSS_TEMPLATE = Template("""
QWidget {
    font-size: 14px;
}
QMainWindow, QDialog, #ContentArea {
    background-color: $bg_window;
    color: $fg_text;
    font-size: 14px;
}
QFrame#Sidebar {
    background-color: $bg_sidebar;
    border: none;
    border-right: 1px solid $border_subtle;
}
QLabel#SidebarBrand {
    font-size: 20px;
    font-weight: 700;
    color: $title_fg;
}
QPushButton#NavItem {
    background-color: transparent;
    border: 1px solid transparent;
    border-radius: 10px;
    padding: 8px 12px;
    min-height: 40px;
    text-align: left;
    font-size: 15px;
    font-weight: 600;
    color: $fg_text;
}
QPushButton#NavItem:hover {
    background-color: $btn_hover_bg;
}
QPushButton#NavItem:checked {
    background-color: #1d6fa5;
    border-color: $primary_border;
    color: #ffffff;
}
QPushButton#NavItem:focus {
    border: 2px solid $focus_border;
}
QPushButton#NavItem:disabled {
    color: $disabled_fg;
    background-color: transparent;
}
QPushButton#NavItem:checked:disabled {
    background-color: $primary_disabled_bg;
    color: $primary_disabled_fg;
}
QFrame#Card, QFrame#DropZone {
    background-color: $bg_surface;
    border: 1px solid $border_subtle;
    border-radius: 14px;
}
QFrame#DropZone {
    border: 2px dashed $dropzone_border;
}
QTabWidget::pane {
    background-color: $bg_surface;
    border: 1px solid $border_subtle;
    border-radius: 6px;
}
QTabWidget > QStackedWidget > QWidget {
    background-color: $bg_surface;
}
QTabBar::tab {
    background-color: $bg_input;
    color: $fg_text;
    padding: 7px 12px;
    border: 1px solid $border_subtle;
}
QTabBar::tab:selected {
    background-color: $bg_surface;
    border-bottom: 2px solid $focus_border;
}
QTabBar::tab:focus {
    border: 2px solid $focus_border;
}
QLabel {
    color: $fg_text;
}
QLabel#PageTitle {
    font-size: 26px;
    font-weight: 700;
    color: $title_fg;
}
QLabel#MutedText {
    color: $muted_fg;
    font-size: 13px;
}
QLabel#SectionTitle {
    font-size: 17px;
    font-weight: 650;
    color: $title_fg;
}
QLineEdit, QComboBox, QListWidget, QListView, QTableWidget, QTextEdit, QPlainTextEdit, QTreeWidget {
    background-color: $bg_input;
    border: 1px solid $input_border;
    border-radius: 8px;
    padding: 7px 11px;
    color: $fg_text;
}
/* Only single-line fields: a QSS min-height on lists and tables would override their setMinimumHeight. */
QLineEdit, QComboBox {
    min-height: 20px;
}
QLineEdit:focus, QComboBox:focus, QListWidget:focus, QListView:focus, QTableWidget:focus, QTextEdit:focus,
QPlainTextEdit:focus, QTreeWidget:focus {
    border: 2px solid $focus_border;
}
QListWidget::item, QListView::item, QTableWidget::item {
    padding: 8px 10px;
    border-radius: 6px;
}
QListWidget::item:selected, QListView::item:selected, QTableWidget::item:selected {
    background-color: #1d6fa5;
    color: #ffffff;
}
QListWidget::item:focus, QListView::item:focus, QTableWidget::item:focus, QTreeWidget::item:focus {
    border: 1px solid $focus_border;
}
QHeaderView::section {
    background-color: $bg_surface;
    color: $fg_text;
    border: none;
    border-bottom: 1px solid $border_subtle;
    border-right: 1px solid $border_subtle;
    padding: 6px 10px;
    font-weight: 600;
}
QCheckBox:focus, QRadioButton:focus {
    outline: 1px solid $focus_border;
    color: $checkbox_focus_fg;
}
QLabel#PreviewBox {
    border: 1px solid $preview_border;
    border-radius: 8px;
    background-color: $bg_input;
}
QPushButton {
    background-color: $btn_bg;
    border: 1px solid $btn_border;
    border-radius: 8px;
    padding: 8px 15px;
    color: $fg_text;
    font-weight: 500;
    min-height: 36px;
}
QPushButton:hover {
    background-color: $btn_hover_bg;
}
QPushButton:focus, QToolButton:focus {
    border: 2px solid $focus_border;
}
QPushButton:disabled {
    background-color: $btn_disabled_bg;
    border-color: $disabled_border;
    color: $disabled_fg;
}
QPushButton#primaryBtn, QMessageBox QPushButton:default {
    background-color: #1d6fa5;
    border-color: $primary_border;
    color: #ffffff;
    font-weight: 600;
}
QPushButton#primaryBtn:hover, QMessageBox QPushButton:default:hover {
    background-color: #2279b5;
}
QPushButton#primaryBtn:disabled {
    background-color: $primary_disabled_bg;
    border-color: $primary_disabled_border;
    color: $primary_disabled_fg;
}
QPushButton#IntentCard {
    background-color: $bg_surface;
    border: 1px solid $border_subtle;
    border-radius: 12px;
    padding: 0;
    min-height: 120px;
    text-align: left;
}
QPushButton#IntentCard:hover {
    background-color: $btn_hover_bg;
}
QPushButton#IntentCard:focus {
    border: 2px solid $focus_border;
}
QPushButton#dangerBtn {
    background-color: $danger_bg;
    border-color: $danger_border;
    color: #ffffff;
}
QPushButton#dangerBtn:hover {
    background-color: $danger_hover_bg;
}
QPushButton#dangerBtn:disabled {
    background-color: $danger_disabled_bg;
    border-color: $danger_disabled_border;
    color: $danger_disabled_fg;
}
QTabBar#NavTabs::tab {
    font-size: 14px;
    font-weight: 600;
    padding: 9px 18px;
    min-height: 22px;
}
QPushButton#FilterPill {
    padding: 5px 12px;
    border-radius: 14px;
    min-height: 36px;
}
QPushButton#FilterPill:checked {
    background-color: #1d6fa5;
    border-color: $primary_border;
    color: #ffffff;
}
QLineEdit:disabled, QComboBox:disabled {
    background-color: $input_disabled_bg;
    border-color: $disabled_border;
    color: $disabled_fg;
}
QProgressBar {
    background-color: $progress_bg;
    border: 1px solid $progress_border;
    border-radius: 8px;
    text-align: center;
    height: 20px;
    color: $progress_fg;
}
QProgressBar::chunk {
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 $progress_fill, stop:1 $progress_fill_end);
    border-radius: 7px;
}
QFrame#BrandStrip {
    border: none;
    background-color: qlineargradient(x1:0, y1:0, x2:1, y2:0, stop:0 $brand_0,
        stop:0.333 $brand_1, stop:0.667 $brand_2, stop:1 $brand_3);
}
QLabel#SteamReady { color: $good_fg; font-size: 12px; }
QLabel#SteamWarning { color: $warning_fg; font-size: 12px; }
QLabel#WarningText { color: $warning_fg; }
QLabel#ErrorText { color: $error_fg; }
QLabel#SteamUnavailable { color: $info_fg; font-size: 12px; }
QLabel#VdfErrorBanner {
    color: $error_fg; background-color: $error_bg; border: 1px solid $error_fg;
    border-radius: 6px; padding: 8px;
}
QLabel#UnavailableBanner {
    color: $warning_fg; background-color: $warning_bg; border: 1px solid $warning_fg;
    border-radius: 6px; padding: 8px;
}
QFrame#VdfQueueBanner {
    background-color: $info_bg; border: 1px solid $info_fg; border-radius: 6px; padding: 6px;
}
QLabel#VdfQueueText { color: $info_fg; }
QFrame#MessageBar { border-radius: 8px; border: 1px solid $info_fg; background-color: $info_bg; }
QFrame#MessageBar QLabel { background: transparent; border: none; color: $info_fg; }
QFrame#MessageBar[level="success"] { border-color: $good_fg; background-color: $good_bg; }
QFrame#MessageBar[level="success"] QLabel { color: $good_fg; }
QFrame#MessageBar[level="warning"] { border-color: $warning_fg; background-color: $warning_bg; }
QFrame#MessageBar[level="warning"] QLabel { color: $warning_fg; }
QFrame#MessageBar[level="error"] { border-color: $error_fg; background-color: $error_bg; }
QFrame#MessageBar[level="error"] QLabel { color: $error_fg; }
QLabel#UpdateBadge { color: $info_fg; font-weight: 600; }
/* Redesign kit (ui_kit.py): cards, state banners, chips, the Play button, links, steps, dialog sheet. */
QLabel#Sub { color: $muted_fg; font-size: 14px; }
QLabel#Small { color: $muted_fg; font-size: 12px; }
QLabel#Big { font-size: 34px; font-weight: 700; color: $title_fg; }
QLabel#H2 { font-size: 17px; font-weight: 650; color: $title_fg; }
QLabel#Chip, QLabel#ChipOk, QLabel#ChipWarn, QLabel#ChipInfo {
    border-radius: 10px; padding: 2px 10px; font-size: 12px; font-weight: 600;
}
QLabel#Chip { background: $btn_bg; color: $muted_fg; }
QLabel#ChipOk { background: $good_bg; color: $good_fg; }
QLabel#ChipWarn { background: $warning_bg; color: $warning_fg; }
QLabel#ChipInfo { background: $info_bg; color: $info_fg; }
QFrame#BannerOk { background-color: $good_bg; border: 1px solid $good_fg; border-radius: 14px; }
QFrame#BannerWarn { background-color: $warning_bg; border: 1px solid $warning_fg; border-radius: 14px; }
QFrame#BannerOk QLabel, QFrame#BannerWarn QLabel { background: transparent; }
QFrame#Divider { background-color: $border_subtle; max-height: 1px; min-height: 1px; border: none; }
QPushButton#PlayBtn {
    background-color: #1d6fa5; border: 1px solid $primary_border; color: #ffffff;
    font-weight: 700; font-size: 16px; min-height: 46px; padding: 0 16px; border-radius: 10px;
}
QPushButton#PlayBtn:hover { background-color: #2279b5; }
QPushButton#PlayBtn:disabled {
    background-color: $primary_disabled_bg; border-color: $primary_disabled_border; color: $primary_disabled_fg;
}
QPushButton#Link {
    background: transparent; border: none; color: $section_fg; padding: 2px 4px; min-height: 0; font-weight: 600;
}
QPushButton#Link:hover { text-decoration: underline; }
QPushButton#Link:focus { border: 1px solid $focus_border; border-radius: 6px; }
QToolButton#More {
    background: $btn_bg; border: 1px solid $btn_border; border-radius: 8px; padding: 8px 15px; min-height: 20px;
    color: $fg_text; font-weight: 500;
}
QToolButton#More:hover { background-color: $btn_hover_bg; }
QToolButton#More::menu-indicator { image: none; }
QToolButton#ZoomBtn {
    background: transparent; border: 1px solid transparent; border-radius: 6px; color: $section_fg;
    font-weight: 700; font-size: 16px; min-width: 26px; min-height: 26px; padding: 0;
}
QToolButton#ZoomBtn:hover { background-color: $btn_hover_bg; }
QToolButton#ZoomBtn:focus { border: 1px solid $focus_border; }
QSlider::groove:horizontal { height: 4px; background: $btn_border; border-radius: 2px; }
QSlider::sub-page:horizontal { background: #1d6fa5; border-radius: 2px; }
QSlider::handle:horizontal {
    width: 14px; height: 14px; margin: -6px 0; border-radius: 7px; background: #2279b5;
    border: 1px solid $primary_border;
}
QSlider::handle:horizontal:focus { border: 2px solid $focus_border; }
QSplitter#SideSplitter::handle { background: transparent; }
QSplitter#SideSplitter::handle:hover { background: $btn_border; border-radius: 3px; margin: 40px 5px; }
QFrame#GameDetail { background-color: $bg_surface; border: 1px solid $border_subtle; border-radius: 14px; }
QLabel#StepNum, QLabel#StepNumOn { border-radius: 13px; font-weight: 700; }
QLabel#StepNum { background: $btn_bg; color: $muted_fg; }
QLabel#StepNumOn { background: #1d6fa5; color: #ffffff; }
QFrame#Dialog { background-color: $bg_surface; border: 1px solid $btn_border; border-radius: 16px; }
QProgressBar#Thin { max-height: 8px; min-height: 8px; border-radius: 4px; background: $progress_bg; border: none; }
QProgressBar#Thin::chunk { border-radius: 4px; background: #3daee9; }
""")

_DARK_TOKENS: dict[str, str] = {
    "bg_window": "#13161d",
    "fg_text": "#e6ebf5",
    "bg_surface": "#1a1e28",
    "bg_sidebar": "#141821",
    "border_subtle": "#282f3e",
    "dropzone_border": "#344157",
    "title_fg": "#ffffff",
    "muted_fg": "#8f9bb3",
    "section_fg": "#8ab4f8",
    "bg_input": "#11141a",
    "input_border": "#2c3445",
    "focus_border": "#3daee9",
    "checkbox_focus_fg": "#ffffff",
    "preview_border": "#344157",
    "btn_bg": "#242a38",
    "btn_border": "#343d52",
    "btn_hover_bg": "#2e3648",
    "btn_disabled_bg": "#181c26",
    "disabled_border": "#232938",
    "disabled_fg": "#8d99b2",
    "primary_border": "#3daee9",
    "primary_disabled_bg": "#173a54",
    "primary_disabled_border": "#234c6b",
    "primary_disabled_fg": "#7da3be",
    "danger_bg": "#7c242b",
    "danger_border": "#b83b44",
    "danger_hover_bg": "#962c34",
    "danger_disabled_bg": "#421b20",
    "danger_disabled_border": "#5b252b",
    "danger_disabled_fg": "#9b7377",
    "input_disabled_bg": "#151922",
    "progress_bg": "#11141a",
    "progress_border": "#2c3445",
    "progress_fg": "#ffffff",
    # home2play brand (Steam-like steel to blue); white "%" text stays >= 4.5:1 over the whole fill.
    "progress_fill": "#2A475E",
    "progress_fill_end": "#1A6FB8",
    "brand_0": "#171A21", "brand_1": "#1B2838", "brand_2": "#2A475E", "brand_3": "#66C0F4",
    "warning_fg": "#ffd180",
    "warning_bg": "#342819",
    "error_fg": "#ff9b9b",
    "error_bg": "#361e25",
    "info_fg": "#90caf9",
    "info_bg": "#1b2b3d",
    "good_fg": "#a5d6a7",
    "good_bg": "#1b2e22",
    "bg_alt": "#181c26",
    "highlight_bg": "#1d6fa5",
    "highlight_fg": "#ffffff",
    "placeholder_fg": "#7c88a0",
    "tooltip_bg": "#1c212c",
}

_LIGHT_TOKENS: dict[str, str] = {
    "bg_window": "#f3f5f9",
    "fg_text": "#1b2230",
    "bg_surface": "#ffffff",
    "bg_sidebar": "#e9eef6",
    "border_subtle": "#dde3ee",
    "dropzone_border": "#b9c5d8",
    "title_fg": "#0f141e",
    "muted_fg": "#5e6a82",
    "section_fg": "#1d6fa5",
    "bg_input": "#ffffff",
    "input_border": "#c9d3e3",
    "focus_border": "#1d6fa5",
    "checkbox_focus_fg": "#0e3a58",
    "preview_border": "#c9d3e3",
    "btn_bg": "#e9eef6",
    "btn_border": "#cbd4e3",
    "btn_hover_bg": "#dde5f0",
    "btn_disabled_bg": "#eef1f6",
    "disabled_border": "#dce2ec",
    "disabled_fg": "#5f6b80",
    "primary_border": "#155885",
    "primary_disabled_bg": "#9dc0d9",
    "primary_disabled_border": "#88aecb",
    "primary_disabled_fg": "#173a54",
    "danger_bg": "#c93b44",
    "danger_border": "#a62b33",
    "danger_hover_bg": "#df4952",
    "danger_disabled_bg": "#dfb2b5",
    "danger_disabled_border": "#d09fa3",
    "danger_disabled_fg": "#542022",
    "input_disabled_bg": "#f1f4f9",
    "progress_bg": "#e9eef6",
    "progress_border": "#cbd4e3",
    "progress_fg": "#1b2230",
    # home2play brand, light: dark "%" text stays >= 4.5:1 over the whole fill.
    "progress_fill": "#66C0F4",
    "progress_fill_end": "#1A9FFF",
    "brand_0": "#1B2838", "brand_1": "#2A475E", "brand_2": "#1A9FFF", "brand_3": "#66C0F4",
    "warning_fg": "#744000",
    "warning_bg": "#fff2d9",
    "error_fg": "#9d2128",
    "error_bg": "#fff1f1",
    "info_fg": "#155885",
    "info_bg": "#eaf5ff",
    "good_fg": "#27602b",
    "good_bg": "#ecf7ec",
    "bg_alt": "#e9eef6",
    "highlight_bg": "#1d6fa5",
    "highlight_fg": "#ffffff",
    "placeholder_fg": "#6b768d",
    "tooltip_bg": "#ffffff",
}


def build_qss(tokens: Mapping[str, str]) -> str:
    """Render the shared QSS template using the given color token mapping."""
    return _THEME_QSS_TEMPLATE.substitute(tokens)


DARK_QSS = build_qss(_DARK_TOKENS)

LIGHT_QSS = build_qss(_LIGHT_TOKENS)


def resolve_is_dark(app: QApplication, mode: ThemeMode) -> bool:
    """Determine whether dark mode should be active."""
    if mode == "dark":
        return True
    if mode == "light":
        return False
    try:
        scheme = app.styleHints().colorScheme()
        if scheme == Qt.ColorScheme.Dark:
            return True
        if scheme == Qt.ColorScheme.Light:
            return False
    except AttributeError:
        pass
    bg = app.style().standardPalette().color(QPalette.ColorRole.Window)
    return bg.lightness() < 128


_CHECKED_BG = "#1d6fa5"  # same blue as the primary button and the selection, in both themes


def _check_mark_png() -> str:
    """White check mark as a PNG in the cache, made once (QSS needs a file; PNG needs no plugin)."""
    base = cache_dir() / "ui"
    path = base / "check-v1.png"
    if path.is_file():
        return path.as_posix()
    try:
        base.mkdir(parents=True, exist_ok=True)
        img = QImage(48, 48, QImage.Format.Format_ARGB32)
        img.fill(Qt.GlobalColor.transparent)
        painter = QPainter(img)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        pen = QPen(QColor("#ffffff"), 6.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.drawPolyline([QPointF(11, 25), QPointF(20, 34), QPointF(37, 15)])
        painter.end()
        tmp = path.with_name(f".check-{os.getpid()}.png")  # the suffix picks the format
        if not img.save(str(tmp)):
            return ""
        os.replace(tmp, path)
    except OSError as exc:
        logging.warning("Could not write the check box image: %s", exc)
        return ""
    return path.as_posix()


def indicator_qss(tokens: Mapping[str, str], check_png: str) -> str:
    """Check boxes drawn by the stylesheet: the platform style drew an unchecked box with ~1.1:1
    contrast on the dark cards. The border uses the muted text color (>= 3:1 on both themes)."""
    if check_png:
        if any(ch in check_png for ch in (" ", "(", ")", '"', "'")):
            escaped = check_png.replace("\\", "\\\\").replace('"', '\\"')
            image = f'image: url("{escaped}");'
        else:
            image = f"image: url({check_png});"
    else:
        image = ""
    return f"""
QCheckBox::indicator, QAbstractItemView::indicator {{
    width: 20px; height: 20px;
    border: 1px solid {tokens["muted_fg"]};
    border-radius: 4px;
    background-color: {tokens["bg_input"]};
}}
QCheckBox::indicator:hover, QAbstractItemView::indicator:hover {{
    border-color: {tokens["focus_border"]};
}}
QCheckBox::indicator:checked, QAbstractItemView::indicator:checked {{
    background-color: {_CHECKED_BG};
    border-color: {_CHECKED_BG};
    {image}
}}
QCheckBox::indicator:disabled, QAbstractItemView::indicator:disabled {{
    border-color: {tokens["disabled_border"]};
    background-color: {tokens["input_disabled_bg"]};
}}
QCheckBox::indicator:checked:disabled, QAbstractItemView::indicator:checked:disabled {{
    background-color: {tokens["primary_disabled_bg"]};
    border-color: {tokens["primary_disabled_border"]};
}}
"""


def apply_theme(app: QApplication, mode: ThemeMode = "auto") -> bool:
    """Apply Dark or Light stylesheet to QApplication. Returns True if dark."""
    dark = resolve_is_dark(app, mode)
    tokens = _DARK_TOKENS if dark else _LIGHT_TOKENS
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(tokens["bg_window"]))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(tokens["fg_text"]))
    palette.setColor(QPalette.ColorRole.Base, QColor(tokens["bg_input"]))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(tokens["bg_alt"]))
    palette.setColor(QPalette.ColorRole.Text, QColor(tokens["fg_text"]))
    palette.setColor(QPalette.ColorRole.Button, QColor(tokens["btn_bg"]))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(tokens["fg_text"]))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(tokens["highlight_bg"]))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(tokens["highlight_fg"]))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(tokens["placeholder_fg"]))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor(tokens["tooltip_bg"]))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor(tokens["fg_text"]))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text, QColor(tokens["disabled_fg"]))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.ButtonText, QColor(tokens["disabled_fg"]))
    app.setPalette(palette)
    app.setStyleSheet((DARK_QSS if dark else LIGHT_QSS) + indicator_qss(tokens, _check_mark_png()))
    return dark
