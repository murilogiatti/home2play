"""Generic paired-devices management dialog (shared by Save Sync and LAN Game Transfer)."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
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

from ..i18n import tr
from ..lan_service import LanService, LanServiceLease
from ..lan_sync import (
    DEFAULT_PORT,
    PAIR_TIMEOUT_SECS,
    DiscoveredPeer,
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
)
from ..ui_cards import _dialog_parent, ask_yes_no, clamp_dialog_size, note_label, section_card
from ..ui_workers import SteamOpWorker
from .lan_sync_dialog import _ClientPairPrompt, _DiscoveryList, _PairPrompt

if TYPE_CHECKING:
    from ..ui import MainWindow


@dataclass
class _DevicesState:
    open: bool = True
    busy: bool = False
    discovering: bool = False
    lease: LanServiceLease | None = None
    local_ips: list[str] | None = None
    displayed_pair: tuple[str, str, bool] = ("", "", False)
    discovered: list[DiscoveredPeer] = field(default_factory=list)


class DevicesDialog(QDialog):
    """Generic LAN paired-devices dialog (acquires only the 'pairing' capability)."""

    def __init__(self, win: MainWindow, *, parent: QWidget | None = None) -> None:
        super().__init__(parent or _dialog_parent(win))
        self._win = win
        self._service: LanService = getattr(win, "lan_service", None) or LanService()
        self._state = _DevicesState()

        self.setWindowTitle(tr("devices.title"))
        clamp_dialog_size(self, 620, 540, win)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(300)
        self._discovery_timer = QTimer(self)
        self._discovery_timer.setInterval(3000)

        self._build_ui()
        self._connect_signals()
        self._load_peers()
        QTimer.singleShot(0, self, self._start)
        self._refresh_discovery()
        self._discovery_timer.start()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        intro = QLabel(tr("devices.intro"))
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self.this_card, s_lay, s_top = section_card(tr("lan_sync.card_this_device"))
        self.btn_pair_mode = QPushButton(tr("lan_sync.btn_pair_mode"))
        self.btn_pair_mode.setEnabled(False)
        s_top.addWidget(self.btn_pair_mode)

        self.lbl_addrs = QLabel()
        self.lbl_addrs.setObjectName("MutedText")
        self.lbl_addrs.setWordWrap(True)
        self.lbl_addrs.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        s_form = QFormLayout()
        s_form.addRow(tr("lan_sync.addr_label"), self.lbl_addrs)
        s_lay.addLayout(s_form)

        self.lbl_pair_mode = note_label(tr("lan_sync.pair_mode_open", seconds=int(PAIR_TIMEOUT_SECS)))
        self.lbl_pair_mode.hide()
        s_lay.addWidget(self.lbl_pair_mode)

        self.lbl_host_status = note_label("")
        self.lbl_host_status.setTextFormat(Qt.TextFormat.PlainText)
        s_lay.addWidget(self.lbl_host_status)

        self.host_prompt = _PairPrompt()
        s_lay.addWidget(self.host_prompt)
        layout.addWidget(self.this_card)

        self.peers_card, c_lay, c_top = section_card(tr("lan_sync.card_connect"))
        self.btn_edit = QPushButton(tr("lan_sync.btn_edit"))
        self.btn_forget = QPushButton(tr("lan_sync.btn_forget"))
        for button in (self.btn_edit, self.btn_forget):
            button.setEnabled(False)
            button.setAutoDefault(False)
            c_top.addWidget(button)

        self.peers_list = QListWidget()
        self.peers_list.setObjectName("devices_saved_peers")
        self.peers_list.setAccessibleName(tr("lan_sync.card_connect"))
        self.peers_list.setMaximumHeight(110)
        self.peers_list.setWordWrap(True)
        self.peers_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        c_lay.addWidget(self.peers_list)

        self.discovery_panel = QWidget()
        discovery_layout = QVBoxLayout(self.discovery_panel)
        discovery_layout.setContentsMargins(0, 0, 0, 0)
        discovery_title = tr("lan_sync.discovered_title")
        discovery_layout.addWidget(QLabel(discovery_title))
        self.discovery_list = _DiscoveryList()
        self.discovery_list.setObjectName("devices_discovered_peers")
        self.discovery_list.setAccessibleName(discovery_title)
        self.discovery_list.setMaximumHeight(100)
        self.discovery_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.discovery_list.hide()
        discovery_layout.addWidget(self.discovery_list)
        self.discovery_hint = note_label(tr("lan_sync.discovered_empty"))
        discovery_layout.addWidget(self.discovery_hint)
        c_lay.addWidget(self.discovery_panel)

        pair_row = QHBoxLayout()
        self.inp_addr = QLineEdit()
        self.inp_addr.setObjectName("devices_manual_address")
        self.inp_addr.setAccessibleName(tr("lan_sync.addr_label"))
        self.inp_addr.setPlaceholderText(tr("lan_sync.addr_placeholder"))
        pair_row.addWidget(self.inp_addr, 1)
        self.btn_pair = QPushButton(tr("lan_sync.btn_pair"))
        self.btn_pair.setAutoDefault(False)
        pair_row.addWidget(self.btn_pair)
        c_lay.addLayout(pair_row)

        self.lbl_status = note_label("")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        c_lay.addWidget(self.lbl_status)

        self.client_prompt = _ClientPairPrompt()
        c_lay.addWidget(self.client_prompt)
        layout.addWidget(self.peers_card, 1)

        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_close = QPushButton(tr("configure.btn_close"))
        self.btn_close.setDefault(True)
        foot.addWidget(self.btn_close)
        layout.addLayout(foot)

    def _connect_signals(self) -> None:
        self.btn_close.clicked.connect(self.reject)
        self.host_prompt.visibility.connect(self._host_prompt_visible)
        self.host_prompt.decided.connect(self._decide_host_pair)
        self.client_prompt.visibility.connect(self._client_prompt_visible)
        self._poll_timer.timeout.connect(self._poll)
        self.btn_pair_mode.clicked.connect(self._toggle_pair_mode)
        self.peers_list.itemSelectionChanged.connect(self._update_buttons)
        self.btn_edit.clicked.connect(self._edit_selected)
        self.btn_forget.clicked.connect(self._forget_selected)
        self.btn_pair.clicked.connect(self._pair)
        self.inp_addr.returnPressed.connect(self._pair)
        self.discovery_list.itemClicked.connect(self._select_discovered)
        self.discovery_list.keyboard_selected.connect(self._select_discovered)
        self.discovery_list.itemDoubleClicked.connect(self._pair_discovered)
        self.discovery_list.pair_requested.connect(self._pair_discovered)
        self._discovery_timer.timeout.connect(self._refresh_discovery)
        self.finished.connect(self._on_finished)

    def _fit_height(self) -> None:
        if self._state.open:
            self.resize(self.width(), self.sizeHint().height())

    def _host_prompt_visible(self, shown: bool) -> None:
        if not self._state.open:
            return
        self.peers_card.setVisible(not shown)
        if not shown:
            self.btn_close.setDefault(True)
        QTimer.singleShot(0, self, self._fit_height)

    def _client_prompt_visible(self, shown: bool) -> None:
        if not self._state.open:
            return
        self.this_card.setVisible(not shown)
        self.peers_list.setVisible(not shown)
        self.discovery_panel.setVisible(not shown)
        self.lbl_status.setVisible(not shown)
        if not shown:
            self.btn_close.setDefault(True)
        QTimer.singleShot(0, self, self._fit_height)

    def _selected_peer_id(self) -> str:
        item = self.peers_list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""

    def _update_buttons(self) -> None:
        enabled = not self._state.busy and bool(self._selected_peer_id())
        self.btn_edit.setEnabled(enabled)
        self.btn_forget.setEnabled(enabled)
        self.btn_pair.setEnabled(not self._state.busy)
        self.inp_addr.setEnabled(not self._state.busy)
        self.discovery_list.setEnabled(not self._state.busy)
        self.btn_pair_mode.setEnabled(not self._state.busy and self._state.lease is not None)

    def _load_peers(self, selected_id: str = "") -> None:
        selected_id = selected_id or self._selected_peer_id()
        self.peers_list.clear()
        for peer_id, peer in list_trusted_peers().items():
            item = QListWidgetItem(f"{peer['device']}  ({peer['address']})")
            item.setData(Qt.ItemDataRole.UserRole, peer_id)
            self.peers_list.addItem(item)
            if peer_id == selected_id:
                self.peers_list.setCurrentItem(item)
        if not self.peers_list.count():
            item = QListWidgetItem(tr("lan_sync.peers_empty_item"))
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.peers_list.addItem(item)
        self._update_buttons()

    def _show_local_addresses(self) -> None:
        lease = self._state.lease
        ips = self._state.local_ips
        if lease is not None and ips is not None:
            port = lease.server.port
            self.lbl_addrs.setText(
                "\n".join(format_address(ip, port) for ip in ips)
                if ips
                else tr("lan_sync.no_address", port=port)
            )

    def _poll(self) -> None:
        lease = self._state.lease
        if lease is None or not self._state.open:
            return
        act = lease.server.activity
        self.lbl_pair_mode.setVisible(act.pairing_open)
        self.btn_pair_mode.setText(
            tr("lan_sync.btn_close_pair_mode") if act.pairing_open else tr("lan_sync.btn_pair_mode")
        )
        pending = (act.pending_pair_id, act.pending_sas, act.pending_pair_accepted)
        if pending != self._state.displayed_pair:
            self._state.displayed_pair = pending
            if act.pending_pair_accepted:
                self.host_prompt.show_waiting()
            elif act.pending_pair_id:
                self.host_prompt.show_code(act.pending_peer_device, act.pending_sas, act.pending_peer_ip)
            else:
                self.host_prompt.hide()
                self._load_peers()

    def _decide_host_pair(self, accepted: bool) -> None:
        lease = self._state.lease
        pair_id, _sas, _acc = self._state.displayed_pair
        if lease is not None and pair_id:
            lease.server.confirm_pairing(pair_id, accepted)
            self._poll()

    def _toggle_pair_mode(self) -> None:
        lease = self._state.lease
        if lease is None:
            return
        if lease.server.activity.pairing_open:
            lease.server.close_pairing()
        else:
            lease.server.open_pairing()
        self._poll()
        self._fit_height()

    def _edit_selected(self) -> None:
        peer_id = self._selected_peer_id()
        peer = list_trusted_peers().get(peer_id)
        if peer is None:
            return
        address, accepted = QInputDialog.getText(
            self, tr("lan_sync.btn_edit"), tr("lan_sync.addr_label"), text=peer["address"],
        )
        if accepted:
            try:
                if edit_trusted_peer_address(peer_id, address):
                    self._load_peers(peer_id)
                    self.lbl_status.clear()
            except (RuntimeError, OSError) as exc:
                self.lbl_status.setText(str(exc))

    def _forget_selected(self) -> None:
        peer_id = self._selected_peer_id()
        peer = list_trusted_peers().get(peer_id)
        if peer is not None and ask_yes_no(self, tr("lan_sync.forget_confirm", device=peer["device"])):
            try:
                if forget_trusted_peer(peer_id):
                    self._load_peers()
                    if (active := self._state.lease) is not None:
                        server = active.server
                        if not server.activity.pending_pair_id:
                            server.open_pairing()
                            self._poll()
                    self.lbl_status.setText(tr("lan_sync.forgotten", device=peer["device"]))
            except (RuntimeError, OSError) as exc:
                self.lbl_status.setText(str(exc))

    def _pair(self) -> None:
        if self._state.busy:
            return
        address = self.inp_addr.text()
        try:
            parse_address(address)
        except RuntimeError as exc:
            self.lbl_status.setText(str(exc))
            return
        lease = self._state.lease
        local_port = lease.server.port if lease is not None else DEFAULT_PORT
        self._state.busy = True
        self._update_buttons()
        self.lbl_status.setText(tr("lan_sync.pair_connecting"))
        worker = SteamOpWorker(lambda: pair_with_peer(address, self.client_prompt.confirm_sas, local_port=local_port))
        self._win._track_worker(worker)

        def _done() -> None:
            self.client_prompt.hide()
            self._state.busy = False
            self._update_buttons()
            self._fit_height()

        def _ok(peer_id: str) -> None:
            if self._state.open:
                _done()
                self._load_peers(peer_id)
                self.inp_addr.clear()
                self.lbl_status.setText(tr("lan_sync.pair_saved"))

        def _fail(err: str) -> None:
            if self._state.open:
                _done()
                self.lbl_status.setText(err)

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_fail)
        worker.start()

    def _select_discovered(self, item: QListWidgetItem | None) -> None:
        if item is not None:
            self.inp_addr.setText(str(item.data(Qt.ItemDataRole.UserRole)))

    def _pair_discovered(self, item: QListWidgetItem) -> None:
        self._select_discovered(item)
        self._pair()

    def _show_discovered(self, peers: list[DiscoveredPeer]) -> None:
        self._state.discovering = False
        if not self._state.open:
            return
        peers = sorted(peers, key=lambda peer: (peer.name.casefold(), peer.host, peer.port, peer.device_id))
        if peers == self._state.discovered:
            return
        self._state.discovered = peers
        with QSignalBlocker(self.discovery_list):
            self.discovery_list.clear()
            for peer in peers:
                address = format_address(peer.host, peer.port)
                item = QListWidgetItem(f"{peer.name}  ({address})")
                item.setData(Qt.ItemDataRole.UserRole, address)
                self.discovery_list.addItem(item)
            if peers:
                rows_height = sum(self.discovery_list.sizeHintForRow(row) for row in range(min(3, len(peers))))
                self.discovery_list.setFixedHeight(min(100, rows_height + 2 * self.discovery_list.frameWidth()))
            self.discovery_list.setVisible(bool(peers))
        self.discovery_hint.setVisible(not peers)
        self._fit_height()

    def _refresh_discovery(self) -> None:
        if self._state.discovering or not self._state.open or self._state.busy or self._win._closing_pending:
            return
        self._state.discovering = True

        def _read_addrs() -> tuple[list[NetworkInterface], list[str]]:
            try:
                interfaces = lan_interfaces(list_network_interfaces())
            except Exception as exc:
                logging.debug("Could not read local addresses: %s", exc)
                interfaces = []
            ips = list(dict.fromkeys(interface.ip for interface in interfaces)) if interfaces else get_local_ips()
            return interfaces, ips

        def _ready(result: tuple[list[NetworkInterface], list[str]]) -> None:
            if not self._state.open or self._win._closing_pending:
                self._state.discovering = False
                return
            interfaces, ips = result
            if ips != self._state.local_ips:
                self._state.local_ips = ips
                self._show_local_addresses()
                self._fit_height()
            w = SteamOpWorker(lambda: discover_peers(interfaces=interfaces), read_only=True)
            self._win._track_worker(w)
            w.finished_ok.connect(self._show_discovered)
            w.failed.connect(lambda _err: self._show_discovered([]))
            w.start()

        w = SteamOpWorker(_read_addrs, read_only=True)
        self._win._track_worker(w)
        w.finished_ok.connect(_ready)
        w.failed.connect(lambda _err: _ready(([], [])))
        w.start()

    def _start(self) -> None:
        if not self._state.open or self._win._closing_pending:
            return
        try:
            lease = self._service.acquire("pairing")
        except Exception as exc:
            self.lbl_host_status.setText(str(exc))
            return
        self._state.lease = lease
        if not list_trusted_peers():
            lease.server.open_pairing()
        self._update_buttons()
        self._show_local_addresses()
        self._poll()
        self._poll_timer.start()

    def _on_finished(self, _result: int) -> None:
        self._state.open = False
        self._poll_timer.stop()
        self._discovery_timer.stop()
        self.client_prompt.cancel_on_close()
        lease = self._state.lease
        if lease is not None:
            self._state.lease = None
            lease.release()


def open_devices_dialog(win: MainWindow, *, parent: QWidget | None = None) -> None:
    """Open the generic LAN paired-devices dialog (acquires only the 'pairing' capability)."""
    dlg = DevicesDialog(win, parent=parent)
    dlg.exec()
    dlg.deleteLater()
