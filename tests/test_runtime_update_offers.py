"""After a Proton or OptiScaler update, the bulk dialogs open only when a game is left behind."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtWidgets import QMessageBox

from home2play.optiscaler import OptiScalerCompatibility, OptiScalerState
from home2play.ui_cards import PlainMessageBox
from home2play.ui_dialogs import optiscaler_bulk_dialog as obd
from home2play.ui_dialogs import proton_bulk_dialog as pbd


class _Signal:
    def __init__(self) -> None:
        self._slots: list[Callable[..., None]] = []

    def connect(self, slot: Callable[..., None]) -> None:
        self._slots.append(slot)

    def emit(self, *args: object) -> None:
        for slot in self._slots:
            slot(*args)


def _worker(result: object) -> type:
    class _Worker:
        def __init__(self, *_a: object, **_k: object) -> None:
            self.ready, self.finished_ok, self.failed = _Signal(), _Signal(), _Signal()

        def start(self) -> None:
            self.ready.emit(result)
            self.finished_ok.emit(result)

    return _Worker


def _win() -> SimpleNamespace:
    return SimpleNamespace(paths=None, status_label=Mock(), _track_worker=Mock(), _closing_pending=False,
                           _steam_busy=False)


@pytest.fixture(autouse=True)
def _no_boxes(monkeypatch: pytest.MonkeyPatch) -> Mock:
    info = Mock(return_value=QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(PlainMessageBox, "information", info)
    return info


def _row(newest: bool) -> pbd.ProtonRow:
    return pbd.ProtonRow("Game", "deckinstall", "UMU-Proton-11.0-2e" if newest else "UMU-Proton-10.0-3", newest)


@pytest.mark.parametrize(("rows", "opens"), [([_row(True)], False), ([], False), ([_row(True), _row(False)], True)])
def test_proton_dialog_after_an_update_opens_only_for_pinned_games(
    monkeypatch: pytest.MonkeyPatch, _no_boxes: Mock, rows: list[pbd.ProtonRow], opens: bool,
) -> None:
    show, closed = Mock(), Mock()
    monkeypatch.setattr(pbd, "_LoadWorker", _worker((rows, "UMU-Proton-11.0-2e", None)))
    monkeypatch.setattr(pbd, "_show", show)
    pbd.bulk_proton_dialog(_win(), preferred_tool="UMU-Proton-11.0-2e", on_close=closed,  # type: ignore[arg-type]
                           only_if_pinned=True)
    assert show.called is opens
    assert not _no_boxes.called  # never an "empty" box in the automatic flow
    closed.assert_called_once()


def test_proton_dialog_opened_by_hand_still_says_when_empty(
    monkeypatch: pytest.MonkeyPatch, _no_boxes: Mock,
) -> None:
    monkeypatch.setattr(pbd, "_LoadWorker", _worker(([], "", None)))
    pbd.bulk_proton_dialog(_win())  # type: ignore[arg-type]
    _no_boxes.assert_called_once()


def _opti_row(version: str | None) -> tuple[object, OptiScalerCompatibility]:
    state = None if version is None else OptiScalerState("dxgi", "auto", version, Path("/g"), [], [], "dxgi=n,b")
    return (SimpleNamespace(name="Game"), OptiScalerCompatibility(True, "verified", "x64", ("FSR",),
                                                                 installed_state=state))


@pytest.mark.parametrize(("versions", "opens"), [
    ([None], False),          # no game has OptiScaler
    (["0.9"], False),         # every copy is already the new one
    (["0.9", "0.8"], True),   # one copy is older
])
def test_optiscaler_dialog_after_an_update_opens_only_for_older_copies(
    monkeypatch: pytest.MonkeyPatch, _no_boxes: Mock, versions: list[str | None], opens: bool,
) -> None:
    show, closed = Mock(), Mock()
    monkeypatch.setattr(obd, "SteamOpWorker", _worker([_opti_row(v) for v in versions]))
    monkeypatch.setattr(obd, "_show", show)
    obd.bulk_optiscaler_dialog(_win(), target_version="0.9", on_close=closed,  # type: ignore[arg-type]
                               quiet_if_current=True)
    assert show.called is opens
    assert not _no_boxes.called
    closed.assert_called_once()
