"""On-demand LAN save sync for saved devices."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QHideEvent, QKeyEvent, QShowEvent
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..app_paths import saves_dir
from ..i18n import tr
from ..lan_service import LanService, LanServiceLease
from ..lan_sync import (
    DEFAULT_PORT,
    PAIR_TIMEOUT_SECS,
    DiscoveredPeer,
    LanSyncActivity,
    LanSyncResult,
    LanSyncServer,
    NetworkInterface,
    discover_peers,
    edit_trusted_peer_address,
    forget_trusted_peer,
    format_address,
    get_local_ips,
    lan_interfaces,
    list_network_interfaces,
    list_trusted_peers,
    pair_with_peer,
    parse_address,
    prepare_lan_replica,
    replica_prepare_lock,
    sync_with_peer,
)
from ..play_monitor import running_game_prefixes
from ..save_sync import SyncGameTarget, _game_sync_folder, get_game_save_policy
from ..save_sync_repo import device_label
from ..ui_cards import _dialog_parent, ask_yes_no, clamp_dialog_size, note_label, section_card
from ..ui_workers import SteamOpWorker

if TYPE_CHECKING:
    from ..ui import MainWindow

# Between requests the other device may hash a 2 GiB save (well over a minute on slow storage).
SYNC_IDLE_SECS = 120.0


def _running_target_slugs(targets: list[SyncGameTarget], replica_root: Path) -> list[str]:
    running = running_game_prefixes(target.prefix_dir for target in targets)
    return list(dict.fromkeys(
        _game_sync_folder(replica_root, target.game_name, target.prefix_dir, target.game_dir)[0]
        for target in targets if target.prefix_dir in running
    ))


class _DiscoveryList(QListWidget):
    keyboard_selected = Signal(object)
    pair_requested = Signal(object)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        previous = self.currentItem()
        if previous is not None and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.pair_requested.emit(previous)
            event.accept()
            return
        super().keyPressEvent(event)
        current = self.currentItem()
        if current is not None and current is not previous:
            self.keyboard_selected.emit(current)


class _PairPrompt(QWidget):
    decided = Signal(bool)
    visibility = Signal(bool)  # lets the dialog hide the other card while a code is being compared

    def __init__(self) -> None:
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.message = QLabel()
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setWordWrap(True)
        layout.addWidget(self.message)
        self.source = QLabel()
        self.source.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.source)
        self.code = QLabel()
        self.code.setObjectName("PageTitle")
        layout.addWidget(self.code)
        buttons = QHBoxLayout()
        self.accept = QPushButton(tr("lan_sync.pair_accept"))
        self.cancel = QPushButton(tr("lan_sync.pair_cancel"))
        self.accept.setAutoDefault(False)
        self.cancel.setAutoDefault(False)
        self.accept.clicked.connect(lambda: self.decided.emit(True))
        self.cancel.clicked.connect(lambda: self.decided.emit(False))
        buttons.addWidget(self.accept)
        buttons.addWidget(self.cancel)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.hide()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.cancel.setDefault(True)
        self.cancel.setFocus()
        self.visibility.emit(True)

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self.visibility.emit(False)

    def show_code(self, device: str, sas: str, source_ip: str = "") -> None:
        self.message.setText(
            tr("lan_sync.pair_compare", device=device) if sas else tr("lan_sync.pair_verifying", device=device)
        )
        self.source.setText(tr("lan_sync.pair_source", ip=source_ip) if source_ip else "")
        self.source.setVisible(bool(source_ip))
        self.code.setText(sas)
        self.code.setVisible(bool(sas))
        self.accept.setVisible(bool(sas))
        self.cancel.show()
        self.show()

    def show_waiting(self) -> None:
        self.message.setText(tr("lan_sync.pair_waiting"))
        self.accept.hide()
        self.show()


@dataclass
class _PairDecision:
    device: str
    sas: str
    ready: threading.Event = field(default_factory=threading.Event)
    accepted: bool = False


class _ClientPairPrompt(_PairPrompt):
    requested = Signal(object)
    dismissed = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self._closed = threading.Event()
        self._decision: _PairDecision | None = None
        self.requested.connect(self._show_request, Qt.ConnectionType.QueuedConnection)
        self.dismissed.connect(self._hide_request, Qt.ConnectionType.QueuedConnection)
        self.decided.connect(self._finish_request)

    def confirm_sas(self, device: str, sas: str) -> bool:
        if self._closed.is_set():
            return False
        decision = _PairDecision(device, sas)
        try:
            self.requested.emit(decision)
            if decision.ready.wait(PAIR_TIMEOUT_SECS):
                return decision.accepted
            decision.ready.set()
            self.dismissed.emit(decision)
        except RuntimeError:
            # The dialog may have been destroyed while the worker was preparing the request.
            return False
        return False

    @Slot(object)
    def _show_request(self, decision: _PairDecision) -> None:
        if self._closed.is_set() or decision.ready.is_set():
            decision.ready.set()
            return
        self._decision = decision
        self.show_code(decision.device, decision.sas)

    @Slot(object)
    def _hide_request(self, decision: _PairDecision) -> None:
        if self._decision is decision:
            self._decision = None
            self.hide()

    @Slot(bool)
    def _finish_request(self, accepted: bool) -> None:
        decision = self._decision
        if decision is not None:
            self._decision = None
            if accepted:
                self.cancel.hide()
                self.cancel.setDefault(False)
                self.show_waiting()
            else:
                self.hide()
            decision.accepted = accepted
            decision.ready.set()

    def cancel_on_close(self) -> None:
        self._closed.set()
        self._finish_request(False)

    def reset(self) -> None:
        """Re-enable the prompt for a persistent tab after a previous on_leave()."""
        self._closed.clear()
        self._decision = None
        self.hide()


def open_lan_sync_dialog(
    win: MainWindow, *, initial_peer_id: str = "", from_game_transfer: bool = False,
) -> None:
    """Open the on-demand LAN P2P Save Sync dialog."""
    from .save_sync_dialog import collect_save_targets, open_save_sync_dialog

    replica_dir = saves_dir() / "lan_sync_replica"

    def _sync_targets() -> list[SyncGameTarget]:
        return [
            SyncGameTarget(t.name, t.prefix_dir, t.game_dir, t.steam_appid, t.extra_dirs)
            for t in collect_save_targets(win)
        ]

    def _target_names(targets: list[SyncGameTarget]) -> dict[str, str]:
        return {
            _game_sync_folder(replica_dir, target.game_name, target.prefix_dir, target.game_dir)[0]:
            target.game_name
            for target in targets
        }

    def _refresh_replica(targets: list[SyncGameTarget], session: int) -> tuple[tuple[str, str], ...]:
        """Runs on the server thread when a peer syncs: copy the saves as they are now."""
        asked = time.monotonic()
        with replica_prepare_lock:
            if not state["open"] or state["share_session"] != session:
                raise RuntimeError("the LAN sync window was closed or restarted")
            if refreshed["at"] >= asked:  # another request copied them while this one waited
                return refreshed["failures"]
            to_prepare, _running = _targets_to_prepare(targets)  # under the lock: no game starts unseen
            _, failures = prepare_lan_replica(to_prepare, replica_dir)
            refreshed.update(at=time.monotonic(), failures=failures)
            state["share_refreshed"] = True  # the failures from opening the window are outdated now
            return failures

    def _prep_failures() -> tuple[tuple[str, str], ...]:
        return () if state["share_refreshed"] else share_prep_failures

    def _targets_to_prepare(targets: list[SyncGameTarget]) -> tuple[list[SyncGameTarget], list[str]]:
        running = running_game_prefixes(target.prefix_dir for target in targets)
        return (
            [target for target in targets if target.prefix_dir not in running],
            list(dict.fromkeys(target.game_name for target in targets if target.prefix_dir in running)),
        )

    def _failure_list() -> QListWidget:
        widget = QListWidget()
        widget.setMaximumHeight(115)
        widget.setWordWrap(True)
        widget.setVisible(False)
        return widget

    def _show_failures(
        widget: QListWidget, failures: tuple[tuple[str, str], ...], names: dict[str, str],
    ) -> None:
        reasons = {
            "too_large": tr("lan_sync.failure_too_large"),
            "invalid_zip": tr("lan_sync.failure_invalid_zip"),
            "hash_mismatch": tr("lan_sync.failure_hash_mismatch"),
            "missing": tr("lan_sync.failure_missing"),
            "disk_full": tr("lan_sync.failure_disk_full"),
            "quota": tr("lan_sync.failure_quota"),
            "peer_limit": tr("lan_sync.failure_peer_limit"),
            "prepare": tr("lan_sync.failure_prepare"),
            "transfer": tr("lan_sync.failure_transfer"),
        }
        rows = [
            tr(
                "lan_sync.failure_item", game=names.get(slug) or slug,
                reason=reasons.get(reason, reasons["transfer"]),
            )
            for slug, reason in dict.fromkeys(failures)
        ]
        if rows != [widget.item(i).text() for i in range(widget.count())]:
            widget.clear()
            widget.addItems(rows)
        widget.setVisible(bool(rows))

    dlg = QDialog(_dialog_parent(win))
    dlg.setWindowTitle(tr("lan_sync.title"))
    clamp_dialog_size(dlg, 640, 560, win)

    layout = QVBoxLayout(dlg)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(10)
    intro_lbl = QLabel(tr("lan_sync.intro"))
    intro_lbl.setWordWrap(True)
    layout.addWidget(intro_lbl)

    lbl_transfer_notice = note_label(tr("lan_sync.transfer_sync_notice"), kind="WarningText")
    lbl_transfer_notice.setVisible(from_game_transfer)
    layout.addWidget(lbl_transfer_notice)

    share_card, s_lay, s_top = section_card(tr("lan_sync.card_this_device"))
    btn_pair_mode = QPushButton(tr("lan_sync.btn_pair_mode"))
    btn_pair_mode.setEnabled(False)
    s_top.addWidget(btn_pair_mode)

    lbl_addrs = QLabel()
    lbl_addrs.setObjectName("MutedText")
    lbl_addrs.setWordWrap(True)
    lbl_addrs.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    s_form = QFormLayout()
    s_form.addRow(tr("lan_sync.addr_label"), lbl_addrs)
    s_lay.addLayout(s_form)
    lbl_pair_mode = note_label(tr("lan_sync.pair_mode_open", seconds=int(PAIR_TIMEOUT_SECS)))
    lbl_pair_mode.hide()
    s_lay.addWidget(lbl_pair_mode)
    lbl_share_stats = note_label(tr("lan_sync.preparing"))
    lbl_share_stats.setTextFormat(Qt.TextFormat.PlainText)
    s_lay.addWidget(lbl_share_stats)
    lbl_share_running = note_label("", kind="WarningText")
    lbl_share_running.setTextFormat(Qt.TextFormat.PlainText)
    lbl_share_running.hide()
    s_lay.addWidget(lbl_share_running)
    share_failures = _failure_list()
    s_lay.addWidget(share_failures)
    host_prompt = _PairPrompt()
    s_lay.addWidget(host_prompt)
    btn_apply_received = QPushButton(tr("lan_sync.btn_apply_received"))
    btn_apply_received.setObjectName("primaryBtn")
    btn_apply_received.setVisible(False)
    s_lay.addWidget(btn_apply_received, 0, Qt.AlignmentFlag.AlignRight)
    layout.addWidget(share_card)

    connect_card, c_lay, c_top = section_card(tr("lan_sync.card_connect"))
    btn_connect = QPushButton(tr("lan_sync.btn_connect"))
    btn_connect.setObjectName("primaryBtn")
    btn_edit = QPushButton(tr("lan_sync.btn_edit"))
    btn_forget = QPushButton(tr("lan_sync.btn_forget"))
    for button in (btn_connect, btn_edit, btn_forget):
        button.setEnabled(False)
        button.setAutoDefault(False)
        c_top.addWidget(button)

    peers_list = QListWidget()
    peers_list.setObjectName("lan_peers")
    peers_list.setAccessibleName(tr("lan_sync.card_connect"))
    peers_list.setMaximumHeight(100)
    peers_list.setWordWrap(True)
    peers_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    c_lay.addWidget(peers_list)

    btn_toggle_pair = QPushButton(tr("lan_sync.btn_pair_another"))
    btn_toggle_pair.setAutoDefault(False)
    btn_toggle_pair.setCheckable(True)
    btn_toggle_pair.hide()
    c_lay.addWidget(btn_toggle_pair, 0, Qt.AlignmentFlag.AlignLeft)

    pair_section = QWidget()
    pair_section_lay = QVBoxLayout(pair_section)
    pair_section_lay.setContentsMargins(0, 0, 0, 0)
    pair_section_lay.setSpacing(6)

    discovery_panel = QWidget()
    discovery_layout = QVBoxLayout(discovery_panel)
    discovery_layout.setContentsMargins(0, 0, 0, 0)
    discovery_title = tr("lan_sync.discovered_title")
    discovery_layout.addWidget(QLabel(discovery_title))
    discovery_list = _DiscoveryList()
    discovery_list.setObjectName("lan_discovered_peers")
    discovery_list.setAccessibleName(discovery_title)
    discovery_list.setMaximumHeight(100)
    discovery_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    discovery_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
    discovery_list.hide()
    discovery_layout.addWidget(discovery_list)
    discovery_hint = note_label(tr("lan_sync.discovered_empty"))
    discovery_layout.addWidget(discovery_hint)
    pair_section_lay.addWidget(discovery_panel)

    pair_row = QHBoxLayout()
    inp_addr = QLineEdit()
    inp_addr.setObjectName("lan_address")
    inp_addr.setAccessibleName(tr("lan_sync.addr_label"))
    inp_addr.setPlaceholderText(tr("lan_sync.addr_placeholder"))
    pair_row.addWidget(inp_addr, 1)
    btn_pair = QPushButton(tr("lan_sync.btn_pair"))
    btn_pair.setAutoDefault(False)
    pair_row.addWidget(btn_pair)
    pair_section_lay.addLayout(pair_row)
    c_lay.addWidget(pair_section)

    lbl_connect_status = note_label("")
    lbl_connect_status.setTextFormat(Qt.TextFormat.PlainText)
    c_lay.addWidget(lbl_connect_status)
    connect_failures = _failure_list()
    c_lay.addWidget(connect_failures)
    btn_review_partial = QPushButton(tr("lan_sync.btn_apply_received"))
    btn_review_partial.setVisible(False)
    c_lay.addWidget(btn_review_partial, 0, Qt.AlignmentFlag.AlignRight)
    client_prompt = _ClientPairPrompt()
    c_lay.addWidget(client_prompt)

    # While a code is being compared, show only that card: nothing else needs attention, and on a
    # small screen (Steam Deck) the prompt would otherwise be squeezed between the other widgets.
    def _fit_height() -> None:
        # Shrink/grow with the cards shown, keeping the width the user chose.
        if state["open"]:
            dlg.resize(dlg.width(), dlg.sizeHint().height())

    def _host_prompt_visible(shown: bool) -> None:
        if not state["open"]:
            return
        connect_card.setVisible(not shown)
        if not shown:
            btn_close.setDefault(True)
        QTimer.singleShot(0, dlg, _fit_height)

    def _sync_pair_section_visibility() -> None:
        has_peers = bool(list_trusted_peers())
        btn_toggle_pair.setVisible(has_peers)
        show_pair = (not has_peers) or btn_toggle_pair.isChecked()
        pair_section.setVisible(show_pair)
        btn_toggle_pair.setText(
            tr("lan_sync.btn_hide_pair" if btn_toggle_pair.isChecked() else "lan_sync.btn_pair_another")
        )

    def _on_toggle_pair(checked: bool) -> None:
        _sync_pair_section_visibility()
        if checked:
            _refresh_discovery()
        QTimer.singleShot(0, dlg, _fit_height)

    btn_toggle_pair.toggled.connect(_on_toggle_pair)

    def _client_prompt_visible(shown: bool) -> None:
        if not state["open"]:
            return
        share_card.setVisible(not shown)
        peers_list.setVisible(not shown)
        if shown:
            btn_toggle_pair.hide()
            pair_section.hide()
        else:
            _sync_pair_section_visibility()
            btn_close.setDefault(True)
        lbl_connect_status.setVisible(not shown)
        connect_failures.setVisible(not shown and connect_failures.count() > 0)
        QTimer.singleShot(0, dlg, _fit_height)

    host_prompt.visibility.connect(_host_prompt_visible)

    client_prompt.visibility.connect(_client_prompt_visible)

    layout.addWidget(connect_card, 1)

    # Footer
    foot = QHBoxLayout()
    foot.addStretch(1)
    btn_close = QPushButton(tr("configure.btn_close"))
    btn_close.clicked.connect(dlg.reject)
    btn_close.setDefault(True)
    foot.addWidget(btn_close)
    layout.addLayout(foot)

    lan_service: LanService = getattr(win, "lan_service", None) or LanService()
    lease_box: list[LanServiceLease | None] = [None]
    server_box: list[LanSyncServer | None] = [None]
    local_ips: list[str] | None = None
    displayed_pair = ("", "", False)
    state = {
        "open": True,
        "preparing": False,
        "review_open": False,
        "reviewed_received": 0,
        "auto_review_scheduled": False,
        "share_refreshed": False,
        "share_session": 0,
    }
    refreshed: dict = {"at": 0.0, "failures": ()}
    share_prep_failures: tuple[tuple[str, str], ...] = ()
    share_game_names: dict[str, str] = {}
    peer_running: dict[str, str] = {}
    stats_timer = QTimer(dlg)
    stats_timer.setInterval(300)
    discovery_timer = QTimer(dlg)
    discovery_timer.setInterval(3000)

    def _stop_server() -> None:
        nonlocal displayed_pair
        displayed_pair = ("", "", False)
        host_prompt.hide()
        stats_timer.stop()
        server_box[0] = None
        lease = lease_box[0]
        if lease is not None:
            lease_box[0] = None
            lease.release()

    def _open_received_review() -> None:
        if not state["open"] or state["review_open"] or state["preparing"] or win._closing_pending or _receiving_sync():
            return
        srv = server_box[0]
        if srv is not None:
            state["reviewed_received"] = srv.activity.recv
        state["review_open"] = True
        try:
            open_save_sync_dialog(win, folder_override=replica_dir, peer_running=peer_running)
        finally:
            state["review_open"] = False

    btn_apply_received.clicked.connect(_open_received_review)
    btn_review_partial.clicked.connect(_open_received_review)

    def _interrupted(act: LanSyncActivity) -> bool:
        # The client never sent /sync-complete. Only call it abandoned when no request is in
        # flight (long transfers keep one open) and the server has been quiet for a while.
        return (
            act.state == "syncing" and act.active_requests == 0
            and time.monotonic() - act.updated_at >= SYNC_IDLE_SECS
        )

    def _receiving_sync() -> bool:
        srv = server_box[0]
        if srv is None:
            return False
        act = srv.activity
        return act.state == "syncing" and not _interrupted(act)

    def _auto_review_received() -> None:
        srv = server_box[0]
        if srv is not None and not _prep_failures() and not state["preparing"] and not state["review_open"]:
            activity = srv.activity
            if activity.recv > state["reviewed_received"] and (
                (activity.state == "completed" and not activity.failures) or _interrupted(activity)
            ):
                state["auto_review_scheduled"] = False
                _open_received_review()
                return
        state["auto_review_scheduled"] = False

    def _update_stats() -> None:
        nonlocal displayed_pair
        srv = server_box[0]
        if srv is None or not state["open"]:
            return
        act = srv.activity
        lbl_pair_mode.setVisible(act.pairing_open)
        btn_pair_mode.setText(
            tr("lan_sync.btn_close_pair_mode") if act.pairing_open else tr("lan_sync.btn_pair_mode")
        )
        pending = (act.pending_pair_id, act.pending_sas, act.pending_pair_accepted)
        if pending != displayed_pair:
            displayed_pair = pending
            if act.pending_pair_accepted:
                host_prompt.show_waiting()
            elif act.pending_pair_id:
                host_prompt.show_code(act.pending_peer_device, act.pending_sas, act.pending_peer_ip)
            else:
                host_prompt.hide()
                _load_peers()
        peer = act.peer_device or tr("lan_sync.unknown_peer")
        _on_peer_selected()
        btn_apply_received.setVisible(act.recv > 0)
        failures = _prep_failures() + act.failures
        _show_failures(share_failures, failures, dict(act.game_names) | share_game_names)
        if act.state == "completed":
            if failures:
                lbl_share_stats.setText(
                    tr("lan_sync.partial", device=peer, pulled=act.recv, pushed=act.sent)
                )
                return
            if act.recv > 0:
                lbl_share_stats.setText(
                    tr("lan_sync.share_completed_recv", device=peer, recv=act.recv, sent=act.sent)
                )
                if (
                    act.recv > state["reviewed_received"] and not state["auto_review_scheduled"]
                    and not state["review_open"] and not state["preparing"] and not act.pending_pair_id
                ):
                    state["auto_review_scheduled"] = True
                    QTimer.singleShot(450, dlg, _auto_review_received)
            else:
                lbl_share_stats.setText(
                    tr("lan_sync.share_completed_sent", device=peer, sent=act.sent)
                )
        elif _interrupted(act):
            lbl_share_stats.setText(tr("lan_sync.interrupted", recv=act.recv))
            if (
                act.recv > state["reviewed_received"] and not state["auto_review_scheduled"]
                and not state["review_open"] and not state["preparing"] and not act.pending_pair_id
            ):
                state["auto_review_scheduled"] = True
                QTimer.singleShot(450, dlg, _auto_review_received)
        elif act.state == "syncing":
            lbl_share_stats.setText(
                tr("lan_sync.share_syncing", device=peer, sent=act.sent, recv=act.recv)
            )
        elif act.sent or act.recv:
            lbl_share_stats.setText(tr("lan_sync.share_stats", sent=act.sent, recv=act.recv))
        elif act.pending_pair_id:
            lbl_share_stats.setText("")  # the pairing prompt below says what is happening
        else:
            lbl_share_stats.setText(
                tr("lan_sync.prepare_partial") if failures else tr("lan_sync.share_waiting")
            )

    stats_timer.timeout.connect(_update_stats)

    def _decide_host_pair(accepted: bool) -> None:
        srv = server_box[0]
        pair_id, _sas, _accepted = displayed_pair
        if srv is not None and pair_id:
            srv.confirm_pairing(pair_id, accepted)
            _update_stats()

    host_prompt.decided.connect(_decide_host_pair)

    def _set_preparing(busy: bool) -> None:
        # The connect job also writes the replica; never run both preparations at once.
        state["preparing"] = busy
        btn_pair_mode.setEnabled(not busy and server_box[0] is not None)
        inp_addr.setEnabled(not busy)
        btn_pair.setEnabled(not busy)
        discovery_list.setEnabled(not busy)
        _on_peer_selected()

    def _show_local_addresses() -> None:
        if (srv := server_box[0]) is not None and local_ips is not None:
            lbl_addrs.setText("\n".join(format_address(ip, srv.port) for ip in local_ips)
                             if local_ips else tr("lan_sync.no_address", port=srv.port))

    def _start_share() -> None:
        nonlocal share_game_names, share_prep_failures
        if state["preparing"] or not state["open"]:
            return
        _stop_server()
        share_prep_failures = ()
        share_game_names = {}
        _show_failures(share_failures, (), {})
        btn_apply_received.setVisible(False)
        state["auto_review_scheduled"] = False
        state["share_refreshed"] = False
        state["reviewed_received"] = 0
        state["share_session"] += 1
        session = state["share_session"]
        lbl_addrs.setText("")
        lbl_share_stats.setText(tr("lan_sync.preparing"))
        lbl_share_running.hide()
        _set_preparing(True)
        targets = _sync_targets()

        def _prepare() -> tuple[tuple[tuple[str, str], ...], list[str]]:
            to_prepare, running = _targets_to_prepare(targets)
            _, failures = prepare_lan_replica(to_prepare, replica_dir)
            return failures, running

        prep_worker = SteamOpWorker(_prepare)
        win._track_worker(prep_worker)

        def _start_after_prep(result: tuple[tuple[tuple[str, str], ...], list[str]]) -> None:
            nonlocal share_prep_failures, share_game_names
            if not state["open"] or win._closing_pending:
                return
            _set_preparing(False)
            share_prep_failures, running = result
            lbl_share_running.setText("\n".join(tr("lan_sync.share_game_running", name=name) for name in running))
            lbl_share_running.setVisible(bool(running))
            share_game_names = _target_names(targets)
            _show_failures(share_failures, share_prep_failures, share_game_names)
            try:
                lease = lan_service.acquire(
                    "saves", "pairing",
                    repo_root=replica_dir,
                    running_slugs=lambda: _running_target_slugs(targets, replica_dir),
                    refresh_replica=lambda: _refresh_replica(targets, session),
                    server_cls=LanSyncServer,
                )
                srv = lease.server
                if hasattr(srv, "reset_saves_activity"):
                    srv.reset_saves_activity()
            except Exception as exc:
                lbl_share_stats.setText(str(exc))
                return
            lease_box[0] = lease
            server_box[0] = srv
            btn_pair_mode.setEnabled(True)
            if not list_trusted_peers():
                srv.open_pairing()
            _show_local_addresses()
            _fit_height()
            _update_stats()
            stats_timer.start()

        def _prep_failed(err: str) -> None:
            if not state["open"]:
                return
            _set_preparing(False)
            lbl_share_stats.setText(str(err))

        prep_worker.finished_ok.connect(_start_after_prep)
        prep_worker.failed.connect(_prep_failed)
        prep_worker.start()

    def _toggle_pair_mode() -> None:
        srv = server_box[0]
        if srv is not None:
            if srv.activity.pairing_open:
                srv.close_pairing()
            else:
                srv.open_pairing()
            _update_stats()
            _fit_height()

    btn_pair_mode.clicked.connect(_toggle_pair_mode)

    def _selected_peer_id() -> str:
        item = peers_list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""

    def _on_peer_selected() -> None:
        available = not state["preparing"] and not _receiving_sync()
        btn_apply_received.setEnabled(available)
        btn_review_partial.setEnabled(available)
        enabled = available and bool(_selected_peer_id())
        for button in (btn_connect, btn_edit, btn_forget):
            button.setEnabled(enabled)

    def _load_peers(selected_id: str = "") -> None:
        selected_id = selected_id or _selected_peer_id()
        peers_list.clear()
        trusted = list_trusted_peers()
        for peer_id, peer in trusted.items():
            item = QListWidgetItem(f"{peer['device']}  ({peer['address']})")
            item.setData(Qt.ItemDataRole.UserRole, peer_id)
            peers_list.addItem(item)
            if peer_id == selected_id:
                peers_list.setCurrentItem(item)
        if not peers_list.count():
            item = QListWidgetItem(tr("lan_sync.peers_empty_item"))
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            peers_list.addItem(item)
        elif peers_list.currentItem() is None and len(trusted) == 1:
            peers_list.setCurrentRow(0)
        if not client_prompt.isVisible():
            _sync_pair_section_visibility()
        _on_peer_selected()

    def _edit_selected() -> None:
        peer_id = _selected_peer_id()
        peer = list_trusted_peers().get(peer_id)
        if peer is None:
            return
        address, accepted = QInputDialog.getText(
            dlg, tr("lan_sync.btn_edit"), tr("lan_sync.addr_label"), text=peer["address"],
        )
        if accepted:
            try:
                if edit_trusted_peer_address(peer_id, address):
                    _load_peers(peer_id)
                    lbl_connect_status.clear()
            except (RuntimeError, OSError) as exc:
                lbl_connect_status.setText(str(exc))

    def _forget_selected() -> None:
        peer_id = _selected_peer_id()
        peer = list_trusted_peers().get(peer_id)
        if peer is not None and ask_yes_no(dlg, tr("lan_sync.forget_confirm", device=peer["device"])):
            try:
                if forget_trusted_peer(peer_id):
                    _load_peers()
                    if (server := server_box[0]) is not None:
                        if not server.activity.pending_pair_id:
                            server.open_pairing()
                            _update_stats()
                    lbl_connect_status.setText(tr("lan_sync.forgotten", device=peer["device"]))
            except (RuntimeError, OSError) as exc:
                lbl_connect_status.setText(str(exc))

    peers_list.itemSelectionChanged.connect(_on_peer_selected)
    btn_edit.clicked.connect(_edit_selected)
    btn_forget.clicked.connect(_forget_selected)

    def _pair() -> None:
        if state["preparing"]:
            return
        address = inp_addr.text()
        try:
            parse_address(address)
        except RuntimeError as exc:
            lbl_connect_status.setText(str(exc))
            return
        srv = server_box[0]
        local_port = srv.port if srv is not None else DEFAULT_PORT
        _set_preparing(True)
        _show_failures(connect_failures, (), {})
        btn_review_partial.hide()
        lbl_connect_status.setText(tr("lan_sync.pair_connecting"))
        worker = SteamOpWorker(lambda: pair_with_peer(address, client_prompt.confirm_sas, local_port=local_port))
        win._track_worker(worker)

        def _finish() -> None:
            client_prompt.hide()
            _set_preparing(False)
            _fit_height()

        def _ok(peer_id: str) -> None:
            if state["open"]:
                _finish()
                _load_peers(peer_id)
                inp_addr.clear()
                lbl_connect_status.setText(tr("lan_sync.pair_saved"))

        def _fail(err: str) -> None:
            if state["open"]:
                _finish()
                lbl_connect_status.setText(err)

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_fail)
        worker.start()

    btn_pair.clicked.connect(_pair)
    inp_addr.returnPressed.connect(_pair)

    def _select_discovered(item: QListWidgetItem | None) -> None:
        if item is not None:
            inp_addr.setText(str(item.data(Qt.ItemDataRole.UserRole)))

    def _pair_discovered(item: QListWidgetItem) -> None:
        _select_discovered(item)
        _pair()

    discovery_list.itemClicked.connect(_select_discovered)
    discovery_list.keyboard_selected.connect(_select_discovered)
    discovery_list.itemDoubleClicked.connect(_pair_discovered)
    discovery_list.pair_requested.connect(_pair_discovered)
    discovered: list[DiscoveredPeer] = []
    discovering = False

    def _show_discovered(peers: list[DiscoveredPeer]) -> None:
        nonlocal discovering, discovered
        discovering = False
        if not state["open"]:
            return
        peers = sorted(peers, key=lambda peer: (peer.name.casefold(), peer.host, peer.port, peer.device_id))
        if peers == discovered:
            return
        discovered = peers
        previous = discovery_list.currentItem()
        selected_address = previous.data(Qt.ItemDataRole.UserRole) if previous is not None else None
        with QSignalBlocker(discovery_list):
            discovery_list.clear()
            for peer in peers:
                address = format_address(peer.host, peer.port)
                item = QListWidgetItem(f"{peer.name}  ({address})")
                item.setData(Qt.ItemDataRole.UserRole, address)
                discovery_list.addItem(item)
                if address == selected_address:
                    discovery_list.setCurrentItem(item)
            if peers:
                rows_height = sum(discovery_list.sizeHintForRow(row) for row in range(min(3, len(peers))))
                discovery_list.setFixedHeight(min(100, rows_height + 2 * discovery_list.frameWidth()))
            discovery_list.setVisible(bool(peers))
            if (selected := discovery_list.currentItem()) is not None:
                discovery_list.scrollToItem(selected)
        discovery_hint.setVisible(not peers)
        _fit_height()

    def _refresh_discovery() -> None:
        nonlocal discovering
        if discovering or not state["open"] or state["preparing"] or win._closing_pending:
            return
        if (srv := server_box[0]) is not None:
            activity = srv.activity
            if activity.pending_pair_id or (activity.state == "syncing" and not _interrupted(activity)):
                return
        discovering = True

        def _read_addresses() -> tuple[list[NetworkInterface], list[str]]:
            try:
                interfaces = lan_interfaces(list_network_interfaces())
            except Exception as exc:
                logging.debug("Could not read LAN sync addresses: %s", exc)
                interfaces = []
            ips = list(dict.fromkeys(interface.ip for interface in interfaces)) if interfaces else get_local_ips()
            return interfaces, ips

        def _addresses_ready(result: tuple[list[NetworkInterface], list[str]]) -> None:
            nonlocal local_ips, discovering
            if not state["open"] or win._closing_pending:
                discovering = False
                return
            interfaces, ips = result
            if ips != local_ips:
                local_ips = ips
                _show_local_addresses()
                _fit_height()
            if not pair_section.isVisible():
                discovering = False
                return
            worker = SteamOpWorker(lambda: discover_peers(interfaces=interfaces), read_only=True)
            win._track_worker(worker)
            worker.finished_ok.connect(_show_discovered)
            worker.failed.connect(lambda _err: _show_discovered([]))
            worker.start()

        worker = SteamOpWorker(_read_addresses, read_only=True)
        win._track_worker(worker)
        worker.finished_ok.connect(_addresses_ready)
        worker.failed.connect(lambda _err: _addresses_ready(([], [])))
        worker.start()

    discovery_timer.timeout.connect(_refresh_discovery)

    def _connect_and_sync() -> None:
        if state["preparing"] or _receiving_sync():
            return
        peer_id = _selected_peer_id()
        if not peer_id:
            return
        _set_preparing(True)
        _show_failures(connect_failures, (), {})
        btn_review_partial.setVisible(False)
        lbl_connect_status.setText(tr("lan_sync.syncing"))
        targets = _sync_targets()

        prep_failures: tuple[tuple[str, str], ...] = ()

        def _job(to_prepare: list[SyncGameTarget]) -> LanSyncResult:
            nonlocal prep_failures
            excluded = frozenset(
                _game_sync_folder(replica_dir, t.game_name, t.prefix_dir, t.game_dir)[0]
                for t in targets
                if get_game_save_policy(game_dir=t.game_dir, game_name=t.game_name).sync_excluded
            )
            _published, prep_failures = prepare_lan_replica(to_prepare, replica_dir)
            if excluded:
                return sync_with_peer(peer_id, replica_dir, excluded_slugs=excluded)
            return sync_with_peer(peer_id, replica_dir)

        def _ok(res: object) -> None:
            if not state["open"]:
                return
            _set_preparing(False)
            if not isinstance(res, LanSyncResult):
                return
            for slug, device in list(peer_running.items()):
                if device == res.peer_device:
                    del peer_running[slug]
            peer_running.update((slug, res.peer_device) for slug in res.peer_running)
            failures = prep_failures + res.failures
            if failures:
                lbl_connect_status.setText(
                    tr("lan_sync.partial", device=res.peer_device, pulled=res.pulled, pushed=res.pushed)
                )
                _show_failures(connect_failures, failures, dict(res.peer_game_names) | _target_names(targets))
                btn_review_partial.setVisible(res.pulled > 0)
                _fit_height()
                return
            if res.pulled:
                lbl_connect_status.setText(
                    tr("lan_sync.share_completed_recv", device=res.peer_device, recv=res.pulled, sent=res.pushed)
                )
                btn_review_partial.setVisible(True)
                _fit_height()
                _open_received_review()
            else:
                lbl_connect_status.setText(tr("lan_sync.share_completed_sent", device=res.peer_device, sent=res.pushed))
                _fit_height()

        def _fail(err: str) -> None:
            if not state["open"]:
                return
            _set_preparing(False)
            lbl_connect_status.setText(err)
            _show_failures(connect_failures, prep_failures, _target_names(targets))
            _fit_height()

        def _after_check(result: tuple[list[SyncGameTarget], list[str]]) -> None:
            if not state["open"] or win._closing_pending:
                return
            to_prepare, running = result
            if running and not ask_yes_no(
                dlg, tr("lan_sync.local_running", games="\n".join(running), device=device_label()),
            ):
                _set_preparing(False)
                lbl_connect_status.setText(tr("lan_sync.prepare_cancelled"))
                return
            if not state["open"] or win._closing_pending:
                return
            if _receiving_sync():
                _set_preparing(False)
                lbl_connect_status.setText(tr("lan_sync.err.busy"))
                return
            srv = server_box[0]

            def _exchange() -> LanSyncResult:
                if srv is None:
                    return _job(to_prepare)  # The local listener could not start.
                if not srv.begin_outgoing(SYNC_IDLE_SECS):
                    raise RuntimeError(tr("lan_sync.err.busy"))
                try:
                    return _job(to_prepare)
                finally:
                    srv.end_outgoing()

            worker = SteamOpWorker(_exchange)
            win._track_worker(worker)
            worker.finished_ok.connect(_ok)
            worker.failed.connect(_fail)
            worker.start()

        check = SteamOpWorker(lambda: _targets_to_prepare(targets))
        win._track_worker(check)
        check.finished_ok.connect(_after_check)
        check.failed.connect(_fail)
        check.start()

    btn_connect.clicked.connect(_connect_and_sync)

    def _on_finished(_result: int) -> None:
        state["open"] = False
        discovery_timer.stop()
        client_prompt.cancel_on_close()
        srv = server_box[0]
        recv = srv.stats[1] if srv is not None else 0
        _stop_server()
        if recv > state["reviewed_received"] and not state["review_open"] and not win._closing_pending:
            QTimer.singleShot(
                0,
                win,
                lambda: (
                    open_save_sync_dialog(win, folder_override=replica_dir, peer_running=peer_running)
                    if not win._closing_pending and not win._closed
                    else None
                ),
            )

    dlg.finished.connect(_on_finished)
    QTimer.singleShot(0, dlg, _start_share)
    _load_peers(initial_peer_id)
    _refresh_discovery()
    discovery_timer.start()
    dlg.exec()
    dlg.deleteLater()
