"""The redesign kit's chips, state banners and muted text keep WCAG AA contrast in both themes."""

from __future__ import annotations

import pytest
from PySide6.QtGui import QColor

from home2play.theme import _DARK_TOKENS, _LIGHT_TOKENS, contrast_ratio

# (foreground token, background token): text on its own fill.
PAIRS = [
    ("good_fg", "good_bg"),  # ChipOk, BannerOk
    ("warning_fg", "warning_bg"),  # ChipWarn, BannerWarn
    ("info_fg", "info_bg"),  # ChipInfo
    ("muted_fg", "btn_bg"),  # Chip (neutral)
    ("muted_fg", "bg_surface"),  # Sub / Small text on a card
    ("muted_fg", "bg_window"),  # Sub / Small text on the page
    ("title_fg", "bg_surface"),  # H2 / Big on a card
    ("section_fg", "bg_window"),  # Link buttons
    ("fg_text", "good_bg"),  # body text inside BannerOk
    ("fg_text", "warning_bg"),  # body text inside BannerWarn
]


@pytest.mark.parametrize("tokens", [_DARK_TOKENS, _LIGHT_TOKENS], ids=["dark", "light"])
@pytest.mark.parametrize(("fg", "bg"), PAIRS)
def test_kit_text_meets_aa(tokens: dict[str, str], fg: str, bg: str) -> None:
    ratio = contrast_ratio(QColor(tokens[fg]), QColor(tokens[bg]))
    assert ratio >= 4.5, f"{fg} on {bg}: {ratio:.2f}"


@pytest.mark.parametrize("tokens", [_DARK_TOKENS, _LIGHT_TOKENS], ids=["dark", "light"])
def test_play_button_text_is_readable(tokens: dict[str, str]) -> None:
    # PlayBtn is white on the primary blue (#1d6fa5 in both themes), hover #2279b5.
    for blue in ("#1d6fa5", "#2279b5"):
        assert contrast_ratio(QColor("#ffffff"), QColor(blue)) >= 4.5, blue
