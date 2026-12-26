"""Dialogs to send a managed game to a paired device or install a game received over LAN."""

from __future__ import annotations

import logging
import socket
import threading
import weakref
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import shiboken6
from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import __app_name__, library_extras
from ..app_paths import saves_dir as saves_dir
from ..i18n import tr
from ..lan_game_transfer import (
    MIN_FREE_GAME_BYTES as MIN_FREE_GAME_BYTES,
)
from ..lan_game_transfer import (
    DestinationSpace,
    GameReceiveController,
    GameTransferOffer,
    GameTransferProgress,
    GameTransferResult,
    destination_space,
    fetch_remote_plan,
    quick_game_size,
    send_game_to_peer,
)
from ..lan_service import LanService, LanServiceLease
from ..lan_sync import format_address, get_local_ips, list_trusted_peers
from ..library import Library, discover_libraries, ensure_library, internal_library_root
from ..library_art import collect_game_artwork, cover_file_id
from ..library_art import covers_dir as art_covers_dir
from ..modes import STEAM
from ..play_monitor import running_game_prefixes
from ..standalone import StandaloneGame
from ..steam_paths import is_gamescope_session, is_steam_running
from ..ui_cards import PlainMessageBox, _dialog_parent, ask_yes_no, clamp_dialog_size, note_label, section_card
from ..ui_library_grid import cover_path
from ..ui_storage import CapacityMeter, StorageLabel, library_space
from ..ui_workers import SteamOpWorker
from ..vdf_queue import QueuedVdfEdit
from .game_transfer_service import (
    CommittedPostProcessResult,
    compute_space_plan,
    execute_send_game,
    finalize_received_game_background,
)
from .game_transfer_service import fmt_bytes as _fmt_bytes
from .game_transfer_service import fmt_speed_eta as _fmt_speed_eta

if TYPE_CHECKING:
    from ..ui import MainWindow


def _pause_button() -> QPushButton:
    btn_pause = QPushButton(tr("game_transfer.pause"))
    btn_pause.setAutoDefault(False)
    btn_pause.setCheckable(True)
    btn_pause.toggled.connect(
        lambda checked: btn_pause.setText(tr("game_transfer.resume" if checked else "game_transfer.pause"))
    )
    btn_pause.hide()
    return btn_pause


def _space_summary(
    device: str,
    space: DestinationSpace,
    sizes: Sequence[int | None],
    meter: CapacityMeter | None = None,
) -> str:
    plan = compute_space_plan(device, space, sizes)
    if meter is not None:
        meter.display(plan.line, plan.fraction, warning=plan.warning)
    return plan.line


class _TransferSignalBridge(QWidget):
    progress = Signal(object)
    offer = Signal(object)


class _CommitDispatchBridge(QObject):
    """Main-window-owned bridge that delivers all committed transfers across threads safely."""

    committed = Signal(object, object, object, str)


def _window_closed(win: MainWindow) -> bool:
    return bool(getattr(win, "_closed", False))


def _window_closing(win: MainWindow) -> bool:
    return bool(getattr(win, "_closing_pending", False) or getattr(win, "_closed", False))


def _commit_dispatch_bridge(win: MainWindow) -> _CommitDispatchBridge:
    bridge = getattr(win, "_recv_commit_bridge", None)
    if isinstance(bridge, _CommitDispatchBridge) and shiboken6.isValid(bridge):
        return bridge
    parent = win if isinstance(win, QObject) else None
    bridge = _CommitDispatchBridge(parent)
    win_ref = weakref.ref(win)

    def _deliver(dlg_ref: object, game: StandaloneGame, offer: GameTransferOffer, mode: str) -> None:
        w = win_ref()
        if w is None or _window_closed(w):
            return
        dlg = dlg_ref() if callable(dlg_ref) else None
        if isinstance(dlg, ReceiveGameDialog) and shiboken6.isValid(dlg) and dlg._state.open:
            dlg._on_committed(game, offer, mode)
        else:
            _finalize_committed_headless(w, game, offer, mode)

    bridge.committed.connect(_deliver, Qt.ConnectionType.QueuedConnection)
    win._recv_commit_bridge = bridge  # type: ignore[attr-defined]
    return bridge


@dataclass
class _SendDialogState:
    open: bool = True
    sending: bool = False
    game_size: int | None = None
    size_gen: int = 0
    probe_gen: int = 0
    peer_space: DestinationSpace | None = None
    peer_name: str = ""
    size_cache: dict[str, tuple[int, int]] = field(default_factory=dict)


@dataclass
class _ReceiveDialogState:
    open: bool = True
    lease: LanServiceLease | None = None
    current_offer: GameTransferOffer | None = None
    libraries: list[Library] = field(default_factory=list)


class SendGameDialog(QDialog):
    """Modal dialog to send a managed game (and optionally its save) to a paired peer."""

    def __init__(
        self,
        win: MainWindow,
        choices: list[StandaloneGame],
        *,
        picker_mode: bool,
        row_key: str = "",
        initial_peer_id: str = "",
    ) -> None:
        super().__init__(_dialog_parent(win))
        self._win = win
        self._choices = choices
        self._picker_mode = picker_mode
        self._row_key = row_key
        self._initial_peer_id = initial_peer_id
        self._state = _SendDialogState()
        self._cancel_ev = threading.Event()
        self._pause_ev = threading.Event()
        self._bridge = _TransferSignalBridge(self)

        self.setWindowTitle(
            tr("game_transfer.send_title_picker")
            if picker_mode
            else tr("game_transfer.send_title", name=choices[0].name)
        )
        clamp_dialog_size(self, 620, 560, win)
        self._build_ui()
        self._connect_signals()
        self._load_peers()
        QTimer.singleShot(0, self, self._measure_size)

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        intro = QLabel(
            tr("game_transfer.send_intro_picker")
            if self._picker_mode
            else tr("game_transfer.send_intro", name=self._choices[0].name)
        )
        intro.setWordWrap(True)
        lay.addWidget(intro)

        game_card, g_lay, _g_top = section_card(tr("game_transfer.card_game_to_send"))
        g_form = QFormLayout()
        self.cmb_game: QComboBox | None = None
        if self._picker_mode:
            self.cmb_game = QComboBox()
            self.cmb_game.setObjectName("send_game_picker")
            for g in self._choices:
                self.cmb_game.addItem(g.name, g.uid)
            g_form.addRow(tr("game_transfer.game_label"), self.cmb_game)
        else:
            lbl_gname = QLabel(self._choices[0].name)
            lbl_gname.setWordWrap(True)
            g_form.addRow(tr("game_transfer.game_label"), lbl_gname)
        self.lbl_folder = QLabel()
        self.lbl_folder.setObjectName("MutedText")
        self.lbl_folder.setWordWrap(True)
        g_form.addRow(tr("game_transfer.folder_label"), self.lbl_folder)
        g_lay.addLayout(g_form)
        self.lbl_size = note_label(tr("game_transfer.calculating_size"))
        g_lay.addWidget(self.lbl_size)
        self.chk_include_save = QCheckBox(tr("game_transfer.include_save"))
        self.chk_include_save.setChecked(True)
        g_lay.addWidget(self.chk_include_save)
        lay.addWidget(game_card)

        peers_card, p_lay, p_top = section_card(tr("lan_sync.card_connect"))
        self.btn_manage = QPushButton(tr("devices.btn_manage"))
        self.btn_manage.setAutoDefault(False)
        p_top.addWidget(self.btn_manage)

        self.peers_list = QListWidget()
        self.peers_list.setMaximumHeight(120)
        self.peers_list.setWordWrap(True)
        p_lay.addWidget(self.peers_list)

        self.dest_meter = CapacityMeter()
        self.dest_meter.setToolTip(tr("storage.plan_tip"))
        self.dest_meter.hide()
        p_lay.addWidget(self.dest_meter)
        self.lbl_peer_space = note_label("")
        self.lbl_peer_space.hide()
        p_lay.addWidget(self.lbl_peer_space)
        lay.addWidget(peers_card)

        self.prog_bar = QProgressBar()
        self.prog_bar.setRange(0, 1000)
        self.prog_bar.setValue(0)
        self.prog_bar.hide()
        lay.addWidget(self.prog_bar)

        self.lbl_status = note_label("")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.lbl_status)

        foot = QHBoxLayout()
        self.btn_sync_saves = QPushButton(tr("game_transfer.btn_sync_saves"))
        self.btn_sync_saves.hide()
        foot.addWidget(self.btn_sync_saves)
        foot.addStretch(1)
        self.btn_pause = _pause_button()
        foot.addWidget(self.btn_pause)
        self.btn_send = QPushButton(tr("game_transfer.btn_send"))
        self.btn_send.setObjectName("primaryBtn")
        self.btn_send.setEnabled(False)
        self.btn_cancel = QPushButton(tr("configure.btn_close"))
        foot.addWidget(self.btn_send)
        foot.addWidget(self.btn_cancel)
        lay.addLayout(foot)

    def _connect_signals(self) -> None:
        self.btn_pause.toggled.connect(lambda checked: self._pause_ev.set() if checked else self._pause_ev.clear())
        self.peers_list.itemSelectionChanged.connect(self._update_send_btn)
        self.peers_list.itemSelectionChanged.connect(self._probe_selected_peer)
        if self.cmb_game is not None:
            self.cmb_game.currentIndexChanged.connect(lambda _i: self._measure_size())
        self.btn_manage.clicked.connect(self._open_manage)
        self._bridge.progress.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self.btn_send.clicked.connect(self._start_send)
        self.btn_cancel.clicked.connect(self._on_cancel_or_close)
        self.btn_sync_saves.clicked.connect(self._open_saves_sync)
        self.finished.connect(self._on_finished)

    def _current_game(self) -> StandaloneGame:
        if self.cmb_game is not None:
            idx = max(0, self.cmb_game.currentIndex())
            return self._choices[min(idx, len(self._choices) - 1)]
        return self._choices[0]

    def _current_row_key(self) -> str:
        if not self._picker_mode and self._row_key:
            return self._row_key
        return f"standalone:{self._current_game().game_dir}"

    def _selected_peer(self) -> str:
        it = self.peers_list.currentItem()
        return str(it.data(Qt.ItemDataRole.UserRole) or "") if it is not None else ""

    def _refresh_dest_meter(self) -> None:
        if self._state.peer_space is not None and self._state.peer_name:
            _space_summary(self._state.peer_name, self._state.peer_space, [self._state.game_size], self.dest_meter)
            self.dest_meter.show()
            self.lbl_peer_space.hide()

    def _measure_size(self) -> None:
        cur = self._current_game()
        self.lbl_folder.setText(str(cur.game_dir))
        self._state.size_gen += 1
        gen = self._state.size_gen
        cached = self._state.size_cache.get(cur.uid)
        if cached is not None:
            cnt, sz = cached
            self._state.game_size = sz
            self.lbl_size.setText(tr("game_transfer.size_summary", size=_fmt_bytes(sz), count=cnt))
            self._refresh_dest_meter()
            return
        self._state.game_size = None
        self.lbl_size.setText(tr("game_transfer.calculating_size"))
        self._refresh_dest_meter()

        def _calc_size(target: StandaloneGame = cur) -> tuple[int, int]:
            return quick_game_size(target)

        w = SteamOpWorker(_calc_size, read_only=True)
        self._win._track_worker(w)

        def _ok(res: object) -> None:
            if not self._state.open or not isinstance(res, tuple) or len(res) != 2:
                return
            cnt, sz = res
            self._state.size_cache[cur.uid] = (cnt, sz)
            if self._state.size_gen != gen:
                return
            self._state.game_size = sz
            self.lbl_size.setText(tr("game_transfer.size_summary", size=_fmt_bytes(sz), count=cnt))
            self._refresh_dest_meter()

        w.finished_ok.connect(_ok)
        w.start()

    def _probe_selected_peer(self) -> None:
        pid = self._selected_peer()
        self._state.probe_gen += 1
        gen = self._state.probe_gen
        self._state.peer_space = None
        self.dest_meter.hide()
        if not pid or self._state.sending:
            self.lbl_peer_space.hide()
            return
        peer = list_trusted_peers().get(pid)
        if peer is None:
            self.lbl_peer_space.hide()
            return
        pname = peer["device"]
        self._state.peer_name = pname
        self.lbl_peer_space.setText(tr("game_transfer.checking_peer_space", device=pname))
        self.lbl_peer_space.show()

        w = SteamOpWorker(lambda: fetch_remote_plan(pid), read_only=True)
        self._win._track_worker(w)

        def _ok(res: object) -> None:
            if not self._state.open or self._state.probe_gen != gen or not isinstance(res, tuple) or len(res) < 3:
                return
            if isinstance(res[2], DestinationSpace):
                self._state.peer_space = res[2]
                self._refresh_dest_meter()

        def _fail(_err: str) -> None:
            if not self._state.open or self._state.probe_gen != gen:
                return
            self.dest_meter.hide()
            self.lbl_peer_space.setText(tr("game_transfer.peer_space_unavailable", device=pname))
            self.lbl_peer_space.show()

        w.finished_ok.connect(_ok)
        w.failed.connect(_fail)
        w.start()

    def _update_send_btn(self) -> None:
        self.btn_send.setEnabled(not self._state.sending and bool(self._selected_peer()))
        self.peers_list.setEnabled(not self._state.sending)
        self.btn_manage.setEnabled(not self._state.sending)
        if self.cmb_game is not None:
            self.cmb_game.setEnabled(not self._state.sending)

    def _load_peers(self) -> None:
        prev = self._selected_peer() or self._initial_peer_id
        self.peers_list.clear()
        for pid, peer in list_trusted_peers().items():
            it = QListWidgetItem(f"{peer['device']}  ({peer['address']})")
            it.setData(Qt.ItemDataRole.UserRole, pid)
            self.peers_list.addItem(it)
            if pid == prev:
                self.peers_list.setCurrentItem(it)
        if self.peers_list.count() == 1 and self.peers_list.currentItem() is None:
            self.peers_list.setCurrentRow(0)
        if not self.peers_list.count():
            empty = QListWidgetItem(tr("lan_sync.peers_empty_item"))
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            self.peers_list.addItem(empty)
        self._update_send_btn()
        self._probe_selected_peer()

    def _open_manage(self) -> None:
        from .devices_dialog import open_devices_dialog

        open_devices_dialog(self._win, parent=self)
        self._load_peers()

    def _on_progress(self, p: GameTransferProgress) -> None:
        if not self._state.open:
            return
        self.btn_pause.setVisible(p.pausable and p.phase in ("transferring", "remote_pause", "low_battery_pause"))
        if p.phase == "reconnecting":
            self.prog_bar.setRange(0, 0)
            self.lbl_status.setText(tr("game_transfer.reconnecting"))
            return
        if p.phase == "low_battery_pause":
            self.lbl_status.setText(tr("game_transfer.low_battery_pause"))
            return
        if p.phase == "remote_pause":
            self.lbl_status.setText(tr("game_transfer.remote_pause"))
            return
        self.prog_bar.show()
        if p.phase == "waiting_approval":
            self.prog_bar.setRange(0, 0)
            self.lbl_status.setText(tr("game_transfer.status_waiting_approval"))
        elif p.phase == "hashing":
            self.prog_bar.setRange(0, 1000)
            pct = int(1000 * p.bytes_done / max(1, p.bytes_total)) if p.bytes_total else 0
            self.prog_bar.setValue(min(1000, pct))
            self.lbl_status.setText(
                tr("game_transfer.status_hashing", done=_fmt_bytes(p.bytes_done), total=_fmt_bytes(p.bytes_total))
            )
        elif p.phase == "transferring":
            self.prog_bar.setRange(0, 1000)
            pct = int(1000 * p.bytes_done / max(1, p.bytes_total)) if p.bytes_total else 1000
            self.prog_bar.setValue(min(1000, pct))
            extra = _fmt_speed_eta(p)
            fname = p.current_file.rsplit("/", 1)[-1] if p.current_file else ""
            msg = tr(
                "game_transfer.status_sending",
                done=_fmt_bytes(p.bytes_done),
                total=_fmt_bytes(p.bytes_total),
                files=p.files_done,
                total_files=p.files_total,
                extra=f" · {extra}" if extra else "",
            )
            self.lbl_status.setText(f"{msg}\n{fname}" if fname else msg)
        elif p.phase == "committing":
            self.prog_bar.setRange(0, 0)
            self.lbl_status.setText(tr("game_transfer.status_committing"))

    def _start_send(self) -> None:
        peer_id = self._selected_peer()
        if not peer_id or self._state.sending:
            return
        cur_game = self._current_game()
        if cur_game.prefix_dir in running_game_prefixes([cur_game.prefix_dir]):
            PlainMessageBox.warning(self, __app_name__, tr("game_transfer.err_game_running", name=cur_game.name))
            return
        cur_row_key = self._current_row_key()
        self._cancel_ev.clear()
        self._state.sending = True
        self.btn_sync_saves.hide()
        self.btn_cancel.setText(tr("lan_sync.pair_cancel"))
        self._update_send_btn()
        self.prog_bar.setRange(0, 0)
        self.prog_bar.show()
        self.lbl_status.setText(tr("game_transfer.status_connecting"))

        note = library_extras.game_note(self._win.settings, cur_row_key) if cur_row_key else ""
        status_code = library_extras.game_status(self._win.settings, cur_row_key) if cur_row_key else ""
        kind = "steam" if cur_row_key.startswith("steam:") else "standalone"
        art_files = collect_game_artwork(
            kind, cur_game.game_dir, self._win.paths.grid_dir if self._win.paths else None, cur_row_key,
        )
        cpath = art_files.get("p") or cover_path(kind, cur_game, self._win.paths, cur_row_key)
        include_save = self.chk_include_save.isChecked()
        send_fn = send_game_to_peer

        def _safe_emit_progress(p: GameTransferProgress) -> None:
            if self._cancel_ev.is_set():
                return
            try:
                self._bridge.progress.emit(p)
            except RuntimeError:
                pass

        worker = SteamOpWorker(
            lambda: execute_send_game(
                peer_id,
                cur_game,
                note=note,
                status_code=status_code,
                cover_file=cpath,
                artwork_files=art_files,
                include_save=include_save,
                is_cancelled=self._cancel_ev.is_set,
                is_paused=self._pause_ev.is_set,
                on_progress=_safe_emit_progress,
                send_fn=send_fn,
            )
        )
        self._win._track_worker(worker)
        worker.finished_ok.connect(self._on_send_done)
        worker.failed.connect(self._on_send_failed)
        worker.start()

    def _on_send_done(self, res: object) -> None:
        self._state.sending = False
        if not self._state.open:
            return
        self.btn_pause.hide()
        self.btn_pause.setChecked(False)
        self.btn_cancel.setText(tr("configure.btn_close"))
        self._update_send_btn()
        self.prog_bar.setRange(0, 1000)
        self.prog_bar.setValue(1000)
        if isinstance(res, GameTransferResult):
            msg = tr(
                "game_transfer.send_done",
                name=res.game_name,
                sent=_fmt_bytes(res.bytes_sent),
                files=res.files_sent,
            )
            if res.steam_pending:
                msg += "\n" + tr("game_transfer.steam_pending_note")
            self.lbl_status.setText(msg)
            self.btn_sync_saves.show()

    def _on_send_failed(self, err: str) -> None:
        self._state.sending = False
        if not self._state.open:
            return
        self.btn_pause.hide()
        self.btn_pause.setChecked(False)
        self.btn_cancel.setText(tr("configure.btn_close"))
        self._update_send_btn()
        self.prog_bar.hide()
        self.lbl_status.setText(err)

    def _on_cancel_or_close(self) -> None:
        if self._state.sending:
            if not ask_yes_no(self, tr("game_transfer.cancel_confirm")):
                return
            self._cancel_ev.set()
            self.lbl_status.setText(tr("game_transfer.status_cancelling"))
        else:
            self.reject()

    def _open_saves_sync(self) -> None:
        from .lan_sync_dialog import open_lan_sync_dialog

        peer_id = self._selected_peer()
        self.accept()
        open_lan_sync_dialog(self._win, initial_peer_id=peer_id, from_game_transfer=True)

    def _on_finished(self, _code: int) -> None:
        self._state.open = False
        self._cancel_ev.set()


def open_send_game_dialog(
    win: MainWindow,
    game: StandaloneGame | None,
    *,
    row_key: str = "",
    games: Sequence[StandaloneGame] | None = None,
    initial_peer_id: str = "",
) -> None:
    """Open the Send Game over LAN dialog for a managed game (or let the user pick one)."""
    choices: list[StandaloneGame] = list(games) if games is not None else ([game] if game is not None else [])
    if not choices:
        return
    if game is not None and game.prefix_dir in running_game_prefixes([game.prefix_dir]):
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("game_transfer.err_game_running", name=game.name))
        return
    dlg = SendGameDialog(
        win,
        choices,
        picker_mode=game is None,
        row_key=row_key,
        initial_peer_id=initial_peer_id,
    )
    dlg.exec()
    dlg.deleteLater()


def _apply_received_extras(win: MainWindow, game: StandaloneGame, offer: GameTransferOffer) -> None:
    if hasattr(win, "_standalone_games") and isinstance(win._standalone_games, list):
        if all(g.uid != game.uid for g in win._standalone_games):
            win._standalone_games.append(game)
    key = f"standalone:{game.game_dir}"
    if offer.note:
        library_extras.set_game_note(win.settings, key, offer.note)
    if offer.status:
        library_extras.set_game_status(win.settings, key, offer.status)
    art_items = dict(offer.artwork)
    if offer.cover_bytes and offer.cover_ext and "p" not in art_items:
        art_items["p"] = (offer.cover_ext, offer.cover_bytes)
    if art_items:
        try:
            cdir = art_covers_dir()
            cdir.mkdir(parents=True, exist_ok=True)
            fid = cover_file_id(key)
            for suffix, (raw_ext, payload) in art_items.items():
                ext = ".jpg" if raw_ext.lower() == ".jpeg" else raw_ext.lower()
                (cdir / f"{fid}{suffix}{ext}").write_bytes(payload)
        except OSError as exc:
            logging.debug("Could not write received artwork: %s", exc)
    if hasattr(win, "saves_list"):
        from .save_sync_dialog import refresh_saves_page

        refresh_saves_page(win, after_play=False, scan_sources=True)


class ReceiveGameDialog(QDialog):
    """Modal dialog to receive and install a game pushed over LAN."""

    def __init__(self, win: MainWindow) -> None:
        super().__init__(_dialog_parent(win))
        self._win = win
        self._service: LanService = getattr(win, "lan_service", None) or LanService()
        self._state = _ReceiveDialogState()
        self._bridge = _TransferSignalBridge(self)
        self._commit_bridge = _commit_dispatch_bridge(win)
        self._controller = GameReceiveController(
            on_offer=lambda offer: self._safe_emit(self._bridge.offer, offer),
            on_progress=lambda prog: self._safe_emit(self._bridge.progress, prog),
            on_committed=self._dispatch_committed,
        )

        self.setWindowTitle(tr("game_transfer.recv_title"))
        clamp_dialog_size(self, 620, 520, win)
        self._build_ui()
        self._connect_signals()
        QTimer.singleShot(0, self, self._start)

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        intro = QLabel(tr("game_transfer.recv_intro"))
        intro.setWordWrap(True)
        lay.addWidget(intro)

        info_card, i_lay, i_top = section_card(tr("lan_sync.card_this_device"))
        self.btn_manage = QPushButton(tr("devices.btn_manage"))
        self.btn_manage.setAutoDefault(False)
        i_top.addWidget(self.btn_manage)

        lbl_device = QLabel(socket.gethostname())
        lbl_device.setObjectName("MutedText")
        self.lbl_addrs = QLabel()
        self.lbl_addrs.setObjectName("MutedText")
        self.lbl_addrs.setWordWrap(True)
        self.lbl_addrs.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_paired = QLabel()
        self.lbl_paired.setObjectName("MutedText")
        self.lbl_paired.setWordWrap(True)
        form = QFormLayout()
        form.addRow(tr("game_transfer.device_label"), lbl_device)
        form.addRow(tr("lan_sync.addr_label"), self.lbl_addrs)
        form.addRow(tr("game_transfer.paired_devices_label"), self.lbl_paired)
        i_lay.addLayout(form)

        self.storage_label = StorageLabel()
        libs_avail = [lib for lib in discover_libraries() if lib.available]
        if not libs_avail:
            libs_avail = [ensure_library(internal_library_root(), internal=True)]
        self.storage_label.targets = {
            lib.root: tr("storage.internal") if lib.internal else lib.label for lib in libs_avail
        }
        i_lay.addWidget(self.storage_label)

        self.lbl_waiting = note_label(tr("game_transfer.recv_waiting"))
        i_lay.addWidget(self.lbl_waiting)
        lay.addWidget(info_card)

        self.offer_card, o_lay, _o_top = section_card(tr("game_transfer.offer_card_title"))
        self.lbl_offer = QLabel()
        self.lbl_offer.setWordWrap(True)
        o_lay.addWidget(self.lbl_offer)

        o_form = QFormLayout()
        self.cmb_lib = QComboBox()
        self.cmb_mode = QComboBox()
        self.cmb_mode.addItem(tr("mode.standalone"), "standalone")
        if self._win.paths is not None and not self._win._vdf_corrupt:
            self.cmb_mode.addItem(tr("mode.steam"), STEAM)
        o_form.addRow(tr("game_transfer.target_library"), self.cmb_lib)
        o_form.addRow(tr("game_transfer.target_mode"), self.cmb_mode)
        o_lay.addLayout(o_form)
        self.capacity = CapacityMeter()
        self.capacity.setToolTip(tr("storage.plan_tip"))
        o_lay.addWidget(self.capacity)

        offer_btns = QHBoxLayout()
        offer_btns.addStretch(1)
        self.btn_accept = QPushButton(tr("game_transfer.btn_accept"))
        self.btn_accept.setObjectName("primaryBtn")
        self.btn_decline = QPushButton(tr("game_transfer.btn_decline"))
        offer_btns.addWidget(self.btn_accept)
        offer_btns.addWidget(self.btn_decline)
        o_lay.addLayout(offer_btns)
        self.offer_card.hide()
        lay.addWidget(self.offer_card)

        self.prog_bar = QProgressBar()
        self.prog_bar.setRange(0, 1000)
        self.prog_bar.hide()
        lay.addWidget(self.prog_bar)

        self.lbl_status = note_label("")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.lbl_status)

        foot = QHBoxLayout()
        self.btn_sync_saves = QPushButton(tr("game_transfer.btn_sync_saves"))
        self.btn_sync_saves.hide()
        foot.addWidget(self.btn_sync_saves)
        foot.addStretch(1)
        self.btn_pause = _pause_button()
        foot.addWidget(self.btn_pause)
        self.btn_close = QPushButton(tr("configure.btn_close"))
        self.btn_close.setDefault(True)
        foot.addWidget(self.btn_close)
        lay.addLayout(foot)

    def _connect_signals(self) -> None:
        self.cmb_lib.currentIndexChanged.connect(self._show_capacity)
        self.btn_pause.toggled.connect(self._controller.set_paused)
        self._bridge.offer.connect(self._on_offer, Qt.ConnectionType.QueuedConnection)
        self._bridge.progress.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self.btn_accept.clicked.connect(self._accept)
        self.btn_decline.clicked.connect(self._decline)
        self.btn_manage.clicked.connect(self._open_manage)
        self.btn_sync_saves.clicked.connect(self._open_saves_sync)
        self.btn_close.clicked.connect(self.reject)
        self.finished.connect(self._on_finished)

    def _safe_emit(self, sig: Any, *args: object) -> None:
        if not self._state.open:
            return
        try:
            sig.emit(*args)
        except RuntimeError:
            pass

    def _dispatch_committed(self, game: StandaloneGame, offer: GameTransferOffer, mode: str) -> None:
        """Deliver commit to the UI thread via the main-window bridge so dialog destruction cannot drop it."""
        if _window_closed(self._win):
            return
        try:
            self._commit_bridge.committed.emit(weakref.ref(self), game, offer, mode)
        except RuntimeError:
            pass

    def _show_capacity(self, index: int) -> None:
        offer = self._state.current_offer
        if offer is not None and 0 <= index < len(self._state.libraries):
            space = destination_space(self._state.libraries[index])
            _space_summary(tr("storage.local"), space, [offer.total_bytes], self.capacity)

    def _populate_libraries(self) -> None:
        self.cmb_lib.clear()
        self._state.libraries.clear()
        libs = [lib for lib in discover_libraries() if lib.available]
        if not libs:
            libs = [ensure_library(internal_library_root(), internal=True)]
        for lib in libs:
            self._state.libraries.append(lib)
            self.cmb_lib.addItem(library_space(lib), lib.id)

    def _queue_steam_add(self, game: StandaloneGame) -> bool:
        return bool(
            self._win.enqueue_vdf_edit(
                QueuedVdfEdit(
                    f"add_installed_game:{game.uid}",
                    "add_installed_game",
                    0,
                    game.name,
                    {"game_dir": str(game.game_dir), "uid": game.uid},
                )
            )
        )

    def _show_committed_done(
        self,
        game: StandaloneGame,
        *,
        save_applied: bool = False,
        steam_pending: bool = False,
        steam_warn: str = "",
    ) -> None:
        if not _window_closing(self._win) and hasattr(self._win, "_refresh_shortcuts"):
            self._win._refresh_shortcuts()
        if not self._state.open:
            return
        self.offer_card.hide()
        self.prog_bar.setRange(0, 1000)
        self.prog_bar.setValue(1000)
        self.btn_close.setEnabled(True)
        msg = tr("game_transfer.recv_done_with_save" if save_applied else "game_transfer.recv_done", name=game.name)
        if steam_pending:
            msg += "\n" + tr("game_transfer.steam_pending_note")
        elif steam_warn:
            msg += f"\n({steam_warn})"
        self.lbl_status.setText(msg)
        if not save_applied:
            self.btn_sync_saves.show()

    def _run_committed_worker(
        self,
        game: StandaloneGame,
        *,
        run_steam_switch: bool = False,
        need_steam_closed: bool = False,
        restart_if_was_running: bool = False,
        steam_pending: bool = False,
    ) -> None:
        paths = self._win.paths
        self.btn_close.setEnabled(False)
        self.prog_bar.setRange(0, 0)
        self.prog_bar.show()
        if run_steam_switch:
            self.lbl_status.setText(tr("game_transfer.status_applying_steam"))
        worker = SteamOpWorker(
            lambda: finalize_received_game_background(
                game,
                paths=paths,
                run_steam_switch=run_steam_switch,
            ),
            need_steam_closed=need_steam_closed,
            restart_if_was_running=restart_if_was_running,
        )
        self._win._track_worker(worker)
        worker.status.connect(lambda msg: self.lbl_status.setText(msg) if self._state.open else None)

        def _ok(res: object) -> None:
            if isinstance(res, CommittedPostProcessResult):
                warn = res.steam_warn or (tr("steam.restart_failed") if worker.restart_failed else "")
                self._show_committed_done(
                    game,
                    save_applied=res.save_applied,
                    steam_pending=steam_pending,
                    steam_warn=warn,
                )
            else:
                self._show_committed_done(game, steam_pending=steam_pending)

        def _fail(err: str) -> None:
            logging.warning("Post-transfer finalization failed: %s", err)
            self._show_committed_done(game, steam_pending=steam_pending, steam_warn=err)

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_fail)
        worker.start()

    def _apply_steam_mode_on_ui(self, game: StandaloneGame) -> None:
        """Run Steam integration + save auto-apply off the UI thread."""
        if self._win.paths is None or self._win._vdf_corrupt:
            self._run_committed_worker(game)
            return
        if is_gamescope_session():
            self._run_committed_worker(game, steam_pending=self._queue_steam_add(game))
            return
        if is_steam_running():
            if not ask_yes_no(self, tr("game_transfer.close_steam_confirm", name=game.name)):
                self._run_committed_worker(game, steam_pending=self._queue_steam_add(game))
                return
            self._run_committed_worker(
                game,
                run_steam_switch=True,
                need_steam_closed=True,
                restart_if_was_running=True,
            )
            return
        self._run_committed_worker(game, run_steam_switch=True)

    def _on_offer(self, offer: GameTransferOffer) -> None:
        if not self._state.open:
            return
        self.btn_pause.setChecked(False)
        self.btn_pause.hide()
        self._state.current_offer = offer
        self._populate_libraries()
        self.lbl_offer.setText(
            tr(
                "game_transfer.offer_summary",
                device=offer.peer_device,
                name=offer.name,
                size=_fmt_bytes(offer.total_bytes),
                count=offer.file_count,
            )
        )
        self.offer_card.show()
        self.btn_sync_saves.hide()
        self.lbl_waiting.hide()

    def _on_progress(self, p: GameTransferProgress) -> None:
        if not self._state.open:
            return
        self.btn_pause.setVisible(p.pausable and p.phase in ("transferring", "remote_pause", "low_battery_pause"))
        if p.phase == "reconnecting":
            self.prog_bar.setRange(0, 0)
            self.lbl_status.setText(tr("game_transfer.reconnecting"))
            return
        if p.phase == "low_battery_pause":
            self.lbl_status.setText(tr("game_transfer.low_battery_pause"))
            return
        if p.phase == "remote_pause":
            self.lbl_status.setText(tr("game_transfer.remote_pause"))
            return
        self.prog_bar.show()
        if p.phase == "cancelled":
            self._state.current_offer = None
            self.btn_pause.setChecked(False)
            self.prog_bar.hide()
            self.lbl_status.clear()
            self.lbl_waiting.show()
            return
        if p.phase == "hashing":
            if p.bytes_total > 0:
                self.prog_bar.setRange(0, 1000)
                pct = int(1000 * p.bytes_done / max(1, p.bytes_total))
                self.prog_bar.setValue(min(1000, pct))
                self.lbl_status.setText(
                    tr("game_transfer.status_hashing", done=_fmt_bytes(p.bytes_done), total=_fmt_bytes(p.bytes_total))
                )
            else:
                self.prog_bar.setRange(0, 0)
                self.lbl_status.setText(tr("game_transfer.status_preparing_recv"))
            return
        if p.phase == "transferring":
            self.prog_bar.setRange(0, 1000)
            pct = int(1000 * p.bytes_done / max(1, p.bytes_total)) if p.bytes_total else 1000
            self.prog_bar.setValue(min(1000, pct))
            extra = _fmt_speed_eta(p)
            self.lbl_status.setText(
                tr(
                    "game_transfer.status_receiving",
                    done=_fmt_bytes(p.bytes_done),
                    total=_fmt_bytes(p.bytes_total),
                    files=p.files_done,
                    total_files=p.files_total,
                    extra=f" · {extra}" if extra else "",
                )
            )
        elif p.phase == "committing":
            self.prog_bar.setRange(0, 0)
            self.lbl_status.setText(tr("game_transfer.status_committing"))

    def _on_committed(self, game: StandaloneGame, offer: GameTransferOffer, target_mode: str) -> None:
        if not self._state.open:
            _finalize_committed_headless(self._win, game, offer, target_mode)
            return
        _apply_received_extras(self._win, game, offer)
        if target_mode == STEAM:
            self._apply_steam_mode_on_ui(game)
            return
        self._run_committed_worker(game)

    def _accept(self) -> None:
        offer = self._state.current_offer
        idx = self.cmb_lib.currentIndex()
        if offer is None or idx < 0 or idx >= len(self._state.libraries):
            return
        lib = self._state.libraries[idx]
        mode = str(self.cmb_mode.currentData() or "standalone")
        if not self._controller.accept_offer(offer.session_id, lib, mode=mode):
            self.offer_card.hide()
            self.lbl_status.setText(tr("game_transfer.err_cannot_accept"))
            self.lbl_waiting.show()
            return
        self.offer_card.hide()
        self.prog_bar.setRange(0, 0)
        self.prog_bar.show()
        self.lbl_status.setText(tr("game_transfer.status_preparing_recv"))

    def _decline(self) -> None:
        offer = self._state.current_offer
        if offer is not None:
            self._controller.decline_offer(offer.session_id)
        self._state.current_offer = None
        self.offer_card.hide()
        self.lbl_waiting.show()

    def _refresh_paired_summary(self) -> None:
        peers = list(list_trusted_peers().values())
        self.lbl_paired.setText(
            ", ".join(f"{p['device']} ({p['address']})" for p in peers)
            if peers
            else tr("lan_sync.peers_empty_item")
        )

    def _open_manage(self) -> None:
        from .devices_dialog import open_devices_dialog

        open_devices_dialog(self._win, parent=self)
        self._refresh_paired_summary()

    def _open_saves_sync(self) -> None:
        from .lan_sync_dialog import open_lan_sync_dialog

        offer = self._state.current_offer
        peer_id = offer.peer_id if offer is not None else ""
        self.accept()
        open_lan_sync_dialog(self._win, initial_peer_id=peer_id, from_game_transfer=True)

    def _start(self) -> None:
        if not self._state.open or self._win._closing_pending:
            return
        self._refresh_paired_summary()
        self.storage_label.refresh()
        try:
            lease = self._service.acquire("game_receive", "pairing", game_transfer_handler=self._controller)
        except Exception as exc:
            self.lbl_waiting.setText(str(exc))
            return
        self._state.lease = lease
        ips = get_local_ips()
        port = lease.server.port
        self.lbl_addrs.setText(
            "\n".join(format_address(ip, port) for ip in ips)
            if ips
            else tr("lan_sync.no_address", port=port)
        )

    def _on_finished(self, _code: int) -> None:
        self._state.open = False
        self._controller.cancel_active()
        lease = self._state.lease
        if lease is not None:
            self._state.lease = None
            lease.release()


def _finalize_committed_headless(
    win: MainWindow,
    game: StandaloneGame,
    offer: GameTransferOffer,
    target_mode: str,
) -> None:
    """Finalize an already-committed received game if ReceiveGameDialog closed before UI delivery."""
    if _window_closed(win):
        return
    _apply_received_extras(win, game, offer)

    def _enqueue_steam() -> None:
        win.enqueue_vdf_edit(
            QueuedVdfEdit(
                f"add_installed_game:{game.uid}",
                "add_installed_game",
                0,
                game.name,
                {"game_dir": str(game.game_dir), "uid": game.uid},
            )
        )

    want_steam = target_mode == STEAM and win.paths is not None and not getattr(win, "_vdf_corrupt", False)
    if _window_closing(win):
        if want_steam:
            _enqueue_steam()
        return

    run_steam_switch = False
    if want_steam:
        if is_gamescope_session() or is_steam_running():
            _enqueue_steam()
        else:
            run_steam_switch = True
    paths = win.paths
    worker = SteamOpWorker(
        lambda: finalize_received_game_background(game, paths=paths, run_steam_switch=run_steam_switch),
        need_steam_closed=False,
    )
    win._track_worker(worker)

    def _done(res: object) -> None:
        if _window_closed(win):
            return
        if run_steam_switch and isinstance(res, CommittedPostProcessResult) and res.steam_warn:
            logging.warning(
                "Headless Steam integration failed for %s; queueing VDF edit: %s",
                game.name,
                res.steam_warn,
            )
            _enqueue_steam()
        if not _window_closing(win) and hasattr(win, "_refresh_shortcuts"):
            win._refresh_shortcuts()

    def _failed(err: str) -> None:
        if _window_closed(win):
            return
        logging.warning("Headless post-transfer finalization failed for %s: %s", game.name, err)
        if run_steam_switch:
            _enqueue_steam()
        if not _window_closing(win) and hasattr(win, "_refresh_shortcuts"):
            win._refresh_shortcuts()

    worker.finished_ok.connect(_done)
    worker.failed.connect(_failed)
    worker.start()


def open_receive_game_dialog(win: MainWindow) -> None:
    """Open the Install from another device (LAN receiver) dialog."""
    dlg = ReceiveGameDialog(win)
    dlg.exec()
    dlg.deleteLater()
