"""Dialogs to send a managed game to a paired device or install a game received over LAN."""

from __future__ import annotations

import logging
import threading
from collections.abc import Sequence
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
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
from ..i18n import tr
from ..lan_game_transfer import (
    MIN_FREE_GAME_BYTES,
    DestinationSpace,
    GameReceiveController,
    GameTransferOffer,
    GameTransferProgress,
    GameTransferResult,
    destination_space,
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
from ..ui_storage import CapacityMeter, free_text, library_space
from ..ui_workers import SteamOpWorker
from ..vdf_queue import QueuedVdfEdit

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


def _fmt_bytes(num: int) -> str:
    value = float(max(0, num))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TB"


def _space_summary(
    device: str, space: DestinationSpace, sizes: Sequence[int | None], meter: CapacityMeter | None = None,
) -> str:
    known = all(size is not None for size in sizes)
    total = sum(size for size in sizes if size is not None)
    line = tr(
        "storage.plan", device=device, free=free_text(space.free),
        size=_fmt_bytes(total) if known else tr("storage.unknown_size"),
    )
    insufficient = space.free is not None and total + MIN_FREE_GAME_BYTES > space.free
    if insufficient:
        line += " " + tr("storage.insufficient", reserve=_fmt_bytes(MIN_FREE_GAME_BYTES))
    if space.internal_low:
        line += " " + tr("game_transfer.err_disk_full_internal")
    if meter is not None:
        fraction = None
        if known and space.free is not None:
            fraction = total / space.free if space.free else 1.0
        meter.display(line, fraction, warning=insufficient or space.internal_low)
    return line


def _fmt_speed_eta(progress: GameTransferProgress) -> str:
    if progress.speed_bps <= 1.0:
        return ""
    speed_txt = f"{_fmt_bytes(int(progress.speed_bps))}/s"
    remaining = max(0, progress.bytes_total - progress.bytes_done)
    if remaining <= 0:
        return speed_txt
    eta_s = int(remaining / progress.speed_bps)
    mins, secs = divmod(eta_s, 60)
    eta_txt = f"{mins}m {secs:02d}s" if mins else f"{secs}s"
    return f"{speed_txt} · {eta_txt}"


class _TransferSignalBridge(QWidget):
    progress = Signal(object)
    offer = Signal(object)
    committed = Signal(object, object, str)


def open_send_game_dialog(win: MainWindow, game: StandaloneGame, *, row_key: str = "") -> None:
    """Open the Send Game over LAN dialog for a managed game."""
    if game.prefix_dir in running_game_prefixes([game.prefix_dir]):
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("game_transfer.err_game_running", name=game.name))
        return

    dlg = QDialog(_dialog_parent(win))
    dlg.setWindowTitle(tr("game_transfer.send_title", name=game.name))
    clamp_dialog_size(dlg, 560, 440, win)

    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(16, 14, 16, 14)
    lay.setSpacing(10)

    intro = QLabel(tr("game_transfer.send_intro", name=game.name))
    intro.setWordWrap(True)
    lay.addWidget(intro)

    lbl_size = note_label(tr("game_transfer.calculating_size"))
    lay.addWidget(lbl_size)

    peers_card, p_lay, p_top = section_card(tr("lan_sync.card_connect"))
    btn_manage = QPushButton(tr("devices.btn_manage"))
    btn_manage.setAutoDefault(False)
    p_top.addWidget(btn_manage)

    peers_list = QListWidget()
    peers_list.setMaximumHeight(120)
    peers_list.setWordWrap(True)
    p_lay.addWidget(peers_list)
    lay.addWidget(peers_card)

    prog_bar = QProgressBar()
    prog_bar.setRange(0, 1000)
    prog_bar.setValue(0)
    prog_bar.hide()
    lay.addWidget(prog_bar)

    lbl_status = note_label("")
    lbl_status.setTextFormat(Qt.TextFormat.PlainText)
    lay.addWidget(lbl_status)

    foot = QHBoxLayout()
    btn_sync_saves = QPushButton(tr("game_transfer.btn_sync_saves"))
    btn_sync_saves.hide()
    foot.addWidget(btn_sync_saves)
    foot.addStretch(1)
    btn_pause = _pause_button()
    foot.addWidget(btn_pause)
    btn_send = QPushButton(tr("game_transfer.btn_send"))
    btn_send.setObjectName("primaryBtn")
    btn_send.setEnabled(False)
    btn_cancel = QPushButton(tr("configure.btn_close"))
    foot.addWidget(btn_send)
    foot.addWidget(btn_cancel)
    lay.addLayout(foot)

    bridge = _TransferSignalBridge(dlg)
    cancel_ev = threading.Event()
    pause_ev = threading.Event()
    btn_pause.toggled.connect(lambda checked: pause_ev.set() if checked else pause_ev.clear())
    state = {"open": True, "sending": False}

    def _selected_peer() -> str:
        it = peers_list.currentItem()
        return str(it.data(Qt.ItemDataRole.UserRole) or "") if it is not None else ""

    def _update_send_btn() -> None:
        btn_send.setEnabled(not state["sending"] and bool(_selected_peer()))
        peers_list.setEnabled(not state["sending"])
        btn_manage.setEnabled(not state["sending"])

    def _load_peers() -> None:
        prev = _selected_peer()
        peers_list.clear()
        for pid, peer in list_trusted_peers().items():
            it = QListWidgetItem(f"{peer['device']}  ({peer['address']})")
            it.setData(Qt.ItemDataRole.UserRole, pid)
            peers_list.addItem(it)
            if pid == prev:
                peers_list.setCurrentItem(it)
        if peers_list.count() == 1 and peers_list.currentItem() is None:
            peers_list.setCurrentRow(0)
        if not peers_list.count():
            empty = QListWidgetItem(tr("lan_sync.peers_empty_item"))
            empty.setFlags(Qt.ItemFlag.NoItemFlags)
            peers_list.addItem(empty)
        _update_send_btn()

    def _open_manage() -> None:
        from .devices_dialog import open_devices_dialog

        open_devices_dialog(win, parent=dlg)
        _load_peers()

    peers_list.itemSelectionChanged.connect(_update_send_btn)
    btn_manage.clicked.connect(_open_manage)

    def _on_progress(p: GameTransferProgress) -> None:
        if not state["open"]:
            return
        btn_pause.setVisible(p.pausable and p.phase in ("transferring", "remote_pause"))
        if p.phase == "remote_pause":
            lbl_status.setText(tr("game_transfer.remote_pause"))
            return
        prog_bar.show()
        if p.phase == "waiting_approval":
            prog_bar.setRange(0, 0)
            lbl_status.setText(tr("game_transfer.status_waiting_approval"))
        elif p.phase == "hashing":
            prog_bar.setRange(0, 1000)
            pct = int(1000 * p.bytes_done / max(1, p.bytes_total)) if p.bytes_total else 0
            prog_bar.setValue(min(1000, pct))
            lbl_status.setText(
                tr("game_transfer.status_hashing", done=_fmt_bytes(p.bytes_done), total=_fmt_bytes(p.bytes_total))
            )
        elif p.phase == "transferring":
            prog_bar.setRange(0, 1000)
            pct = int(1000 * p.bytes_done / max(1, p.bytes_total)) if p.bytes_total else 1000
            prog_bar.setValue(min(1000, pct))
            extra = _fmt_speed_eta(p)
            lbl_status.setText(
                tr(
                    "game_transfer.status_sending",
                    done=_fmt_bytes(p.bytes_done),
                    total=_fmt_bytes(p.bytes_total),
                    files=p.files_done,
                    total_files=p.files_total,
                    extra=f" · {extra}" if extra else "",
                )
            )
        elif p.phase == "committing":
            prog_bar.setRange(0, 0)
            lbl_status.setText(tr("game_transfer.status_committing"))

    bridge.progress.connect(_on_progress, Qt.ConnectionType.QueuedConnection)

    def _start_send() -> None:
        peer_id = _selected_peer()
        if not peer_id or state["sending"]:
            return
        cancel_ev.clear()
        state["sending"] = True
        btn_sync_saves.hide()
        btn_cancel.setText(tr("lan_sync.pair_cancel"))
        _update_send_btn()
        prog_bar.setRange(0, 0)
        prog_bar.show()
        lbl_status.setText(tr("game_transfer.status_connecting"))

        note = library_extras.game_note(win.settings, row_key) if row_key else ""
        status_code = library_extras.game_status(win.settings, row_key) if row_key else ""
        kind = "steam" if row_key.startswith("steam:") else "standalone"
        art_files = collect_game_artwork(kind, game.game_dir, win.paths.grid_dir if win.paths else None, row_key)
        cpath = art_files.get("p") or cover_path(kind, game, win.paths, row_key)

        worker = SteamOpWorker(
            lambda: send_game_to_peer(
                peer_id,
                game,
                note=note,
                status_code=status_code,
                cover_file=cpath,
                artwork_files=art_files,
                cancelled=cancel_ev.is_set,
                paused=pause_ev.is_set,
                on_progress=bridge.progress.emit,
            )
        )
        win._track_worker(worker)

        def _done(res: object) -> None:
            state["sending"] = False
            btn_pause.hide()
            btn_pause.setChecked(False)
            btn_cancel.setText(tr("configure.btn_close"))
            _update_send_btn()
            if not state["open"]:
                return
            prog_bar.setRange(0, 1000)
            prog_bar.setValue(1000)
            if isinstance(res, GameTransferResult):
                msg = tr(
                    "game_transfer.send_done",
                    name=res.game_name,
                    sent=_fmt_bytes(res.bytes_sent),
                    files=res.files_sent,
                )
                if res.steam_pending:
                    msg += "\n" + tr("game_transfer.steam_pending_note")
                lbl_status.setText(msg)
                btn_sync_saves.show()

        def _fail(err: str) -> None:
            state["sending"] = False
            btn_pause.hide()
            btn_pause.setChecked(False)
            btn_cancel.setText(tr("configure.btn_close"))
            _update_send_btn()
            if not state["open"]:
                return
            prog_bar.hide()
            lbl_status.setText(err)

        worker.finished_ok.connect(_done)
        worker.failed.connect(_fail)
        worker.start()

    def _on_cancel_or_close() -> None:
        if state["sending"]:
            cancel_ev.set()
            lbl_status.setText(tr("game_transfer.status_cancelling"))
        else:
            dlg.reject()

    def _open_saves_sync() -> None:
        from .lan_sync_dialog import open_lan_sync_dialog

        peer_id = _selected_peer()
        dlg.accept()
        open_lan_sync_dialog(win, initial_peer_id=peer_id, from_game_transfer=True)

    btn_send.clicked.connect(_start_send)
    btn_cancel.clicked.connect(_on_cancel_or_close)
    btn_sync_saves.clicked.connect(_open_saves_sync)

    def _measure_size() -> None:
        w = SteamOpWorker(lambda: quick_game_size(game))
        w.read_only = True  # type: ignore[attr-defined]
        win._track_worker(w)

        def _ok(res: object) -> None:
            if state["open"] and isinstance(res, tuple) and len(res) == 2:
                cnt, sz = res
                lbl_size.setText(tr("game_transfer.size_summary", size=_fmt_bytes(sz), count=cnt))

        w.finished_ok.connect(_ok)
        w.start()

    def _on_finished(_code: int) -> None:
        state["open"] = False
        cancel_ev.set()

    dlg.finished.connect(_on_finished)
    _load_peers()
    QTimer.singleShot(0, _measure_size)
    dlg.exec()


def _apply_received_extras(win: MainWindow, game: StandaloneGame, offer: GameTransferOffer) -> None:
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


def open_receive_game_dialog(win: MainWindow) -> None:
    """Open the Install from another device (LAN receiver) dialog."""
    service: LanService = getattr(win, "lan_service", None) or LanService()

    dlg = QDialog(_dialog_parent(win))
    dlg.setWindowTitle(tr("game_transfer.recv_title"))
    clamp_dialog_size(dlg, 600, 480, win)

    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(16, 14, 16, 14)
    lay.setSpacing(10)

    intro = QLabel(tr("game_transfer.recv_intro"))
    intro.setWordWrap(True)
    lay.addWidget(intro)

    info_card, i_lay, i_top = section_card(tr("lan_sync.card_this_device"))
    btn_manage = QPushButton(tr("devices.btn_manage"))
    btn_manage.setAutoDefault(False)
    i_top.addWidget(btn_manage)

    lbl_addrs = QLabel()
    lbl_addrs.setObjectName("MutedText")
    lbl_addrs.setWordWrap(True)
    lbl_addrs.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    form = QFormLayout()
    form.addRow(tr("lan_sync.addr_label"), lbl_addrs)
    i_lay.addLayout(form)
    lbl_waiting = note_label(tr("game_transfer.recv_waiting"))
    i_lay.addWidget(lbl_waiting)
    lay.addWidget(info_card)

    offer_card, o_lay, _o_top = section_card(tr("game_transfer.offer_card_title"))
    lbl_offer = QLabel()
    lbl_offer.setWordWrap(True)
    o_lay.addWidget(lbl_offer)

    o_form = QFormLayout()
    cmb_lib = QComboBox()
    cmb_mode = QComboBox()
    cmb_mode.addItem(tr("mode.standalone"), "standalone")
    if win.paths is not None and not win._vdf_corrupt:
        cmb_mode.addItem(tr("mode.steam"), STEAM)
    o_form.addRow(tr("game_transfer.target_library"), cmb_lib)
    o_form.addRow(tr("game_transfer.target_mode"), cmb_mode)
    o_lay.addLayout(o_form)
    capacity = CapacityMeter()
    capacity.setToolTip(tr("storage.plan_tip"))
    o_lay.addWidget(capacity)

    offer_btns = QHBoxLayout()
    offer_btns.addStretch(1)
    btn_accept = QPushButton(tr("game_transfer.btn_accept"))
    btn_accept.setObjectName("primaryBtn")
    btn_decline = QPushButton(tr("game_transfer.btn_decline"))
    offer_btns.addWidget(btn_accept)
    offer_btns.addWidget(btn_decline)
    o_lay.addLayout(offer_btns)
    offer_card.hide()
    lay.addWidget(offer_card)

    prog_bar = QProgressBar()
    prog_bar.setRange(0, 1000)
    prog_bar.hide()
    lay.addWidget(prog_bar)

    lbl_status = note_label("")
    lbl_status.setTextFormat(Qt.TextFormat.PlainText)
    lay.addWidget(lbl_status)

    foot = QHBoxLayout()
    btn_sync_saves = QPushButton(tr("game_transfer.btn_sync_saves"))
    btn_sync_saves.hide()
    foot.addWidget(btn_sync_saves)
    foot.addStretch(1)
    btn_pause = _pause_button()
    foot.addWidget(btn_pause)
    btn_close = QPushButton(tr("configure.btn_close"))
    btn_close.setDefault(True)
    foot.addWidget(btn_close)
    lay.addLayout(foot)

    bridge = _TransferSignalBridge(dlg)
    lease_box: list[LanServiceLease | None] = [None]
    current_offer: list[GameTransferOffer | None] = [None]
    libraries_list: list[Library] = []
    state = {"open": True}

    def _show_capacity(index: int) -> None:
        offer = current_offer[0]
        if offer is not None and 0 <= index < len(libraries_list):
            space = destination_space(libraries_list[index])
            _space_summary(tr("storage.local"), space, [offer.total_bytes], capacity)

    cmb_lib.currentIndexChanged.connect(_show_capacity)

    def _populate_libraries() -> None:
        cmb_lib.clear()
        libraries_list.clear()
        libs = [lib for lib in discover_libraries() if lib.available]
        if not libs:
            libs = [ensure_library(internal_library_root(), internal=True)]
        for lib in libs:
            libraries_list.append(lib)
            cmb_lib.addItem(library_space(lib), lib.id)

    def _queue_steam_add(game: StandaloneGame) -> bool:
        return bool(
            win.enqueue_vdf_edit(
                QueuedVdfEdit(
                    f"add_installed_game:{game.uid}",
                    "add_installed_game",
                    0,
                    game.name,
                    {"game_dir": str(game.game_dir), "uid": game.uid},
                )
            )
        )

    def _finish_committed_ui(game: StandaloneGame, *, steam_pending: bool = False, steam_warn: str = "") -> None:
        if not state["open"]:
            return
        offer_card.hide()
        prog_bar.setRange(0, 1000)
        prog_bar.setValue(1000)
        btn_close.setEnabled(True)
        msg = tr("game_transfer.recv_done", name=game.name)
        if steam_pending:
            msg += "\n" + tr("game_transfer.steam_pending_note")
        elif steam_warn:
            msg += f"\n({steam_warn})"
        lbl_status.setText(msg)
        btn_sync_saves.show()
        win._refresh_shortcuts()

    def _apply_steam_mode_on_ui(game: StandaloneGame) -> None:
        """Run Steam integration safely on the Qt UI thread (offering to restart Steam on Desktop)."""
        if win.paths is None or win._vdf_corrupt:
            _finish_committed_ui(game)
            return
        if is_gamescope_session():
            _finish_committed_ui(game, steam_pending=_queue_steam_add(game))
            return
        if is_steam_running():
            if not ask_yes_no(dlg, tr("game_transfer.close_steam_confirm", name=game.name)):
                _finish_committed_ui(game, steam_pending=_queue_steam_add(game))
                return
            paths = win.paths
            btn_close.setEnabled(False)
            prog_bar.setRange(0, 0)
            prog_bar.show()
            lbl_status.setText(tr("game_transfer.status_applying_steam"))

            def _do_switch() -> object:
                from ..mode_switch import switch_to_steam

                return switch_to_steam(paths, game)

            worker = SteamOpWorker(_do_switch, need_steam_closed=True, restart_if_was_running=True)
            win._track_worker(worker)
            worker.status.connect(lambda msg: lbl_status.setText(msg) if state["open"] else None)

            def _ok(_res: object) -> None:
                warn = tr("steam.restart_failed") if worker.restart_failed else ""
                _finish_committed_ui(game, steam_warn=warn)

            def _fail(err: str) -> None:
                logging.warning("Steam integration after LAN transfer failed: %s", err)
                _finish_committed_ui(game, steam_warn=err)

            worker.finished_ok.connect(_ok)
            worker.failed.connect(_fail)
            worker.start()
            return
        try:
            from ..mode_switch import switch_to_steam

            switch_to_steam(win.paths, game)
            _finish_committed_ui(game)
        except Exception as exc:
            logging.warning("Steam integration after LAN transfer failed: %s", exc)
            _finish_committed_ui(game, steam_warn=str(exc))

    controller = GameReceiveController(
        on_offer=bridge.offer.emit,
        on_progress=bridge.progress.emit,
        on_committed=bridge.committed.emit,
    )

    btn_pause.toggled.connect(controller.set_paused)

    def _on_offer(offer: GameTransferOffer) -> None:
        if not state["open"]:
            return
        btn_pause.setChecked(False)
        btn_pause.hide()
        current_offer[0] = offer
        _populate_libraries()
        lbl_offer.setText(
            tr(
                "game_transfer.offer_summary",
                device=offer.peer_device,
                name=offer.name,
                size=_fmt_bytes(offer.total_bytes),
                count=offer.file_count,
            )
        )
        offer_card.show()
        btn_sync_saves.hide()
        lbl_waiting.hide()

    def _on_progress(p: GameTransferProgress) -> None:
        if not state["open"]:
            return
        btn_pause.setVisible(p.pausable and p.phase in ("transferring", "remote_pause"))
        if p.phase == "remote_pause":
            lbl_status.setText(tr("game_transfer.remote_pause"))
            return
        prog_bar.show()
        if p.phase == "cancelled":
            current_offer[0] = None
            btn_pause.setChecked(False)
            prog_bar.hide()
            lbl_status.clear()
            lbl_waiting.show()
            return
        if p.phase == "transferring":
            prog_bar.setRange(0, 1000)
            pct = int(1000 * p.bytes_done / max(1, p.bytes_total)) if p.bytes_total else 1000
            prog_bar.setValue(min(1000, pct))
            extra = _fmt_speed_eta(p)
            lbl_status.setText(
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
            prog_bar.setRange(0, 0)
            lbl_status.setText(tr("game_transfer.status_committing"))

    def _on_committed(game: StandaloneGame, offer: GameTransferOffer, target_mode: str) -> None:
        if not state["open"]:
            return
        _apply_received_extras(win, game, offer)
        if target_mode == STEAM:
            _apply_steam_mode_on_ui(game)
            return
        _finish_committed_ui(game)

    bridge.offer.connect(_on_offer, Qt.ConnectionType.QueuedConnection)
    bridge.progress.connect(_on_progress, Qt.ConnectionType.QueuedConnection)
    bridge.committed.connect(_on_committed, Qt.ConnectionType.QueuedConnection)

    def _accept() -> None:
        offer = current_offer[0]
        idx = cmb_lib.currentIndex()
        if offer is None or idx < 0 or idx >= len(libraries_list):
            return
        lib = libraries_list[idx]
        mode = str(cmb_mode.currentData() or "standalone")
        if not controller.accept_offer(offer.session_id, lib, mode=mode):
            offer_card.hide()
            lbl_status.setText(tr("game_transfer.err_cannot_accept"))
            lbl_waiting.show()
            return
        offer_card.hide()
        prog_bar.setRange(0, 0)
        prog_bar.show()
        lbl_status.setText(tr("game_transfer.status_preparing_recv"))

    def _decline() -> None:
        offer = current_offer[0]
        if offer is not None:
            controller.decline_offer(offer.session_id)
        current_offer[0] = None
        offer_card.hide()
        lbl_waiting.show()

    def _open_manage() -> None:
        from .devices_dialog import open_devices_dialog

        open_devices_dialog(win, parent=dlg)

    def _open_saves_sync() -> None:
        from .lan_sync_dialog import open_lan_sync_dialog

        offer = current_offer[0]
        peer_id = offer.peer_id if offer is not None else ""
        dlg.accept()
        open_lan_sync_dialog(win, initial_peer_id=peer_id, from_game_transfer=True)

    btn_accept.clicked.connect(_accept)
    btn_decline.clicked.connect(_decline)
    btn_manage.clicked.connect(_open_manage)
    btn_sync_saves.clicked.connect(_open_saves_sync)
    btn_close.clicked.connect(dlg.reject)

    def _start() -> None:
        if not state["open"] or win._closing_pending:
            return
        try:
            lease = service.acquire("game_receive", "pairing", game_transfer_handler=controller)
        except Exception as exc:
            lbl_waiting.setText(str(exc))
            return
        lease_box[0] = lease
        ips = get_local_ips()
        port = lease.server.port
        lbl_addrs.setText(
            "\n".join(format_address(ip, port) for ip in ips)
            if ips else tr("lan_sync.no_address", port=port)
        )

    def _on_finished(_code: int) -> None:
        state["open"] = False
        controller.cancel_active()
        lease = lease_box[0]
        if lease is not None:
            lease_box[0] = None
            lease.release()

    dlg.finished.connect(_on_finished)
    QTimer.singleShot(0, _start)
    dlg.exec()
