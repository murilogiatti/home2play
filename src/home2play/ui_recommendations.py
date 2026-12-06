"""Detect and show applicable launch suggestions in the game editor."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QVBoxLayout, QWidget
from shiboken6 import isValid

from .hardware import hardware
from .i18n import tr
from .ui_cards import note_label, section_card

if TYPE_CHECKING:
    from .ui import MainWindow


def gather(exe: Path | None, game_dir: Path | None) -> bool:
    """Whether to suggest OptiScaler for this game (runs in a worker)."""
    return _optiscaler_helps(game_dir, _game_upscalers(exe, game_dir), hardware().game_gpu())


def _game_upscalers(exe: Path | None, game_dir: Path | None) -> tuple[str, ...] | None:
    """Upscalers the game ships ("DLSS", "FSR", "XeSS"), None when the game is not on disk yet."""
    if exe is None or not exe.is_file():
        return None
    from .optiscaler import check_optiscaler_compatibility

    return check_optiscaler_compatibility(exe, game_dir).upscalers


def _optiscaler_helps(game_dir: Path | None, upscalers: tuple[str, ...] | None, gpu: object) -> bool:
    """Only DLSS inside and a GPU that cannot run it: OptiScaler gives it FSR/XeSS instead.
    Never with an anti-cheat (it would see OptiScaler's DLL as cheating)."""
    if not upscalers or upscalers != ("DLSS",) or getattr(gpu, "generation", "") == "rtx":
        return False
    from .classify import detect_anticheat

    return not (game_dir is not None and detect_anticheat(game_dir))


def add_game_recommendations(
    win: MainWindow,
    parent: QWidget,
    layout: QVBoxLayout,
    exe: Path | None,
    game_dir: Path | None,
) -> None:
    """Load suggestions when Configure opens. Each change is explicit."""
    from .ui_workers import SteamOpWorker

    card, actions, _ = section_card(tr("rec.fixes_title"))
    layout.insertWidget(0, card)
    status = note_label(tr("rec.loading"))
    actions.addWidget(status)
    empty_count = actions.count()

    def loaded(found: object) -> None:
        if not isValid(parent):
            return
        status.hide()
        if found is True:
            actions.addWidget(note_label(tr("rec.optiscaler")))
        card.setVisible(actions.count() > empty_count)  # no suggestion: no card

    def failed(err: str) -> None:
        if isValid(parent):
            status.setText(tr("rec.error", err=err))

    worker = SteamOpWorker(lambda: gather(exe, game_dir))
    worker.read_only = True  # type: ignore[attr-defined]
    win._track_worker(worker)
    worker.finished_ok.connect(loaded)
    worker.failed.connect(failed)
    worker.start()
