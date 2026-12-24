"""Generic paired-devices management dialog (shared by Save Sync and LAN Game Transfer)."""

from __future__ import annotations

import logging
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


def open_devices_dialog(win: MainWindow, *, parent: QWidget | None = None) -> None:
    """Open the generic LAN paired-devices dialog (acquires only the 'pairing' capability)."""
    service: LanService = getattr(win, "lan_service", None) or LanService()

    dlg = QDialog(parent or _dialog_parent(win))
    dlg.setWindowTitle(tr("devices.title"))
    clamp_dialog_size(dlg, 620, 540, win)

    layout = QVBoxLayout(dlg)
    layout.setContentsMargins(16, 14, 16, 14)
    layout.setSpacing(10)

    intro = QLabel(tr("devices.intro"))
    intro.setWordWrap(True)
    layout.addWidget(intro)

    this_card, s_lay, s_top = section_card(tr("lan_sync.card_this_device"))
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

    lbl_host_status = note_label("")
    lbl_host_status.setTextFormat(Qt.TextFormat.PlainText)
    s_lay.addWidget(lbl_host_status)

    host_prompt = _PairPrompt()
    s_lay.addWidget(host_prompt)
    layout.addWidget(this_card)

    peers_card, c_lay, c_top = section_card(tr("lan_sync.card_connect"))
    btn_edit = QPushButton(tr("lan_sync.btn_edit"))
    btn_forget = QPushButton(tr("lan_sync.btn_forget"))
    for button in (btn_edit, btn_forget):
        button.setEnabled(False)
        button.setAutoDefault(False)
        c_top.addWidget(button)

    peers_list = QListWidget()
    peers_list.setObjectName("devices_saved_peers")
    peers_list.setAccessibleName(tr("lan_sync.card_connect"))
    peers_list.setMaximumHeight(110)
    peers_list.setWordWrap(True)
    peers_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    c_lay.addWidget(peers_list)

    discovery_panel = QWidget()
    discovery_layout = QVBoxLayout(discovery_panel)
    discovery_layout.setContentsMargins(0, 0, 0, 0)
    discovery_title = tr("lan_sync.discovered_title")
    discovery_layout.addWidget(QLabel(discovery_title))
    discovery_list = _DiscoveryList()
    discovery_list.setObjectName("devices_discovered_peers")
    discovery_list.setAccessibleName(discovery_title)
    discovery_list.setMaximumHeight(100)
    discovery_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    discovery_list.hide()
    discovery_layout.addWidget(discovery_list)
    discovery_hint = note_label(tr("lan_sync.discovered_empty"))
    discovery_layout.addWidget(discovery_hint)
    c_lay.addWidget(discovery_panel)

    pair_row = QHBoxLayout()
    inp_addr = QLineEdit()
    inp_addr.setObjectName("devices_manual_address")
    inp_addr.setAccessibleName(tr("lan_sync.addr_label"))
    inp_addr.setPlaceholderText(tr("lan_sync.addr_placeholder"))
    pair_row.addWidget(inp_addr, 1)
    btn_pair = QPushButton(tr("lan_sync.btn_pair"))
    btn_pair.setAutoDefault(False)
    pair_row.addWidget(btn_pair)
    c_lay.addLayout(pair_row)

    lbl_status = note_label("")
    lbl_status.setTextFormat(Qt.TextFormat.PlainText)
    c_lay.addWidget(lbl_status)

    client_prompt = _ClientPairPrompt()
    c_lay.addWidget(client_prompt)
    layout.addWidget(peers_card, 1)

    foot = QHBoxLayout()
    foot.addStretch(1)
    btn_close = QPushButton(tr("configure.btn_close"))
    btn_close.clicked.connect(dlg.reject)
    btn_close.setDefault(True)
    foot.addWidget(btn_close)
    layout.addLayout(foot)

    lease_box: list[LanServiceLease | None] = [None]
    local_ips: list[str] | None = None
    displayed_pair = ("", "", False)
    state = {"open": True, "busy": False}
    discovered: list[DiscoveredPeer] = []
    discovering = False

    poll_timer = QTimer(dlg)
    poll_timer.setInterval(300)
    discovery_timer = QTimer(dlg)
    discovery_timer.setInterval(3000)

    def _fit_height() -> None:
        if state["open"]:
            dlg.resize(dlg.width(), dlg.sizeHint().height())

    def _host_prompt_visible(shown: bool) -> None:
        if not state["open"]:
            return
        peers_card.setVisible(not shown)
        if not shown:
            btn_close.setDefault(True)
        QTimer.singleShot(0, dlg, _fit_height)

    def _client_prompt_visible(shown: bool) -> None:
        if not state["open"]:
            return
        this_card.setVisible(not shown)
        peers_list.setVisible(not shown)
        discovery_panel.setVisible(not shown)
        lbl_status.setVisible(not shown)
        if not shown:
            btn_close.setDefault(True)
        QTimer.singleShot(0, dlg, _fit_height)

    host_prompt.visibility.connect(_host_prompt_visible)
    client_prompt.visibility.connect(_client_prompt_visible)

    def _selected_peer_id() -> str:
        item = peers_list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""

    def _update_buttons() -> None:
        enabled = not state["busy"] and bool(_selected_peer_id())
        btn_edit.setEnabled(enabled)
        btn_forget.setEnabled(enabled)
        btn_pair.setEnabled(not state["busy"])
        inp_addr.setEnabled(not state["busy"])
        discovery_list.setEnabled(not state["busy"])
        btn_pair_mode.setEnabled(not state["busy"] and lease_box[0] is not None)

    def _load_peers(selected_id: str = "") -> None:
        selected_id = selected_id or _selected_peer_id()
        peers_list.clear()
        for peer_id, peer in list_trusted_peers().items():
            item = QListWidgetItem(f"{peer['device']}  ({peer['address']})")
            item.setData(Qt.ItemDataRole.UserRole, peer_id)
            peers_list.addItem(item)
            if peer_id == selected_id:
                peers_list.setCurrentItem(item)
        if not peers_list.count():
            item = QListWidgetItem(tr("lan_sync.peers_empty_item"))
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            peers_list.addItem(item)
        _update_buttons()

    def _show_local_addresses() -> None:
        lease = lease_box[0]
        if lease is not None and local_ips is not None:
            port = lease.server.port
            lbl_addrs.setText(
                "\n".join(format_address(ip, port) for ip in local_ips)
                if local_ips else tr("lan_sync.no_address", port=port)
            )

    def _poll() -> None:
        nonlocal displayed_pair
        lease = lease_box[0]
        if lease is None or not state["open"]:
            return
        act = lease.server.activity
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

    poll_timer.timeout.connect(_poll)

    def _decide_host_pair(accepted: bool) -> None:
        lease = lease_box[0]
        pair_id, _sas, _acc = displayed_pair
        if lease is not None and pair_id:
            lease.server.confirm_pairing(pair_id, accepted)
            _poll()

    host_prompt.decided.connect(_decide_host_pair)

    def _toggle_pair_mode() -> None:
        lease = lease_box[0]
        if lease is None:
            return
        if lease.server.activity.pairing_open:
            lease.server.close_pairing()
        else:
            lease.server.open_pairing()
        _poll()
        _fit_height()

    btn_pair_mode.clicked.connect(_toggle_pair_mode)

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
                    lbl_status.clear()
            except (RuntimeError, OSError) as exc:
                lbl_status.setText(str(exc))

    def _forget_selected() -> None:
        peer_id = _selected_peer_id()
        peer = list_trusted_peers().get(peer_id)
        if peer is not None and ask_yes_no(dlg, tr("lan_sync.forget_confirm", device=peer["device"])):
            try:
                if forget_trusted_peer(peer_id):
                    _load_peers()
                    if (active := lease_box[0]) is not None:
                        server = active.server
                        if not server.activity.pending_pair_id:
                            server.open_pairing()
                            _poll()
                    lbl_status.setText(tr("lan_sync.forgotten", device=peer["device"]))
            except (RuntimeError, OSError) as exc:
                lbl_status.setText(str(exc))

    peers_list.itemSelectionChanged.connect(_update_buttons)
    btn_edit.clicked.connect(_edit_selected)
    btn_forget.clicked.connect(_forget_selected)

    def _pair() -> None:
        if state["busy"]:
            return
        address = inp_addr.text()
        try:
            parse_address(address)
        except RuntimeError as exc:
            lbl_status.setText(str(exc))
            return
        lease = lease_box[0]
        local_port = lease.server.port if lease is not None else DEFAULT_PORT
        state["busy"] = True
        _update_buttons()
        lbl_status.setText(tr("lan_sync.pair_connecting"))
        worker = SteamOpWorker(lambda: pair_with_peer(address, client_prompt.confirm_sas, local_port=local_port))
        win._track_worker(worker)

        def _done() -> None:
            client_prompt.hide()
            state["busy"] = False
            _update_buttons()
            _fit_height()

        def _ok(peer_id: str) -> None:
            if state["open"]:
                _done()
                _load_peers(peer_id)
                inp_addr.clear()
                lbl_status.setText(tr("lan_sync.pair_saved"))

        def _fail(err: str) -> None:
            if state["open"]:
                _done()
                lbl_status.setText(err)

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

    def _show_discovered(peers: list[DiscoveredPeer]) -> None:
        nonlocal discovering, discovered
        discovering = False
        if not state["open"]:
            return
        peers = sorted(peers, key=lambda peer: (peer.name.casefold(), peer.host, peer.port, peer.device_id))
        if peers == discovered:
            return
        discovered = peers
        with QSignalBlocker(discovery_list):
            discovery_list.clear()
            for peer in peers:
                address = format_address(peer.host, peer.port)
                item = QListWidgetItem(f"{peer.name}  ({address})")
                item.setData(Qt.ItemDataRole.UserRole, address)
                discovery_list.addItem(item)
            if peers:
                rows_height = sum(discovery_list.sizeHintForRow(row) for row in range(min(3, len(peers))))
                discovery_list.setFixedHeight(min(100, rows_height + 2 * discovery_list.frameWidth()))
            discovery_list.setVisible(bool(peers))
        discovery_hint.setVisible(not peers)
        _fit_height()

    def _refresh_discovery() -> None:
        nonlocal discovering
        if discovering or not state["open"] or state["busy"] or win._closing_pending:
            return
        discovering = True

        def _read_addrs():
            try:
                interfaces = lan_interfaces(list_network_interfaces())
            except Exception as exc:
                logging.debug("Could not read local addresses: %s", exc)
                interfaces = []
            ips = list(dict.fromkeys(interface.ip for interface in interfaces)) if interfaces else get_local_ips()
            return interfaces, ips

        def _ready(result) -> None:
            nonlocal local_ips
            if not state["open"] or win._closing_pending:
                return
            interfaces, ips = result
            if ips != local_ips:
                local_ips = ips
                _show_local_addresses()
                _fit_height()
            w = SteamOpWorker(lambda: discover_peers(interfaces=interfaces), read_only=True)
            win._track_worker(w)
            w.finished_ok.connect(_show_discovered)
            w.failed.connect(lambda _err: _show_discovered([]))
            w.start()

        w = SteamOpWorker(_read_addrs, read_only=True)
        win._track_worker(w)
        w.finished_ok.connect(_ready)
        w.failed.connect(lambda _err: _ready(([], [])))
        w.start()

    discovery_timer.timeout.connect(_refresh_discovery)

    def _start() -> None:
        if not state["open"] or win._closing_pending:
            return
        try:
            lease = service.acquire("pairing")
        except Exception as exc:
            lbl_host_status.setText(str(exc))
            return
        lease_box[0] = lease
        if not list_trusted_peers():
            lease.server.open_pairing()
        _update_buttons()
        _show_local_addresses()
        _poll()
        poll_timer.start()

    def _on_finished(_result: int) -> None:
        state["open"] = False
        poll_timer.stop()
        discovery_timer.stop()
        client_prompt.cancel_on_close()
        lease = lease_box[0]
        if lease is not None:
            lease_box[0] = None
            lease.release()

    dlg.finished.connect(_on_finished)
    _load_peers()
    QTimer.singleShot(0, dlg, _start)
    _refresh_discovery()
    discovery_timer.start()
    dlg.exec()
    dlg.deleteLater()
