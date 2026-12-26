"""Reusable Qt widgets for LAN pairing, peer discovery, and saved peers list."""

from __future__ import annotations

import threading
from dataclasses import dataclass, field

from PySide6.QtCore import QSignalBlocker, Qt, Signal, Slot
from PySide6.QtGui import QHideEvent, QKeyEvent, QShowEvent
from PySide6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ..i18n import tr
from ..lan_sync import PAIR_TIMEOUT_SECS, DiscoveredPeer, format_address
from ..ui_cards import note_label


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


class PairingSection(QWidget):
    """Peer discovery list + manual address input + Pair button."""

    pair_requested = Signal()
    layout_changed = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._discovered: list[DiscoveredPeer] = []

        pair_section_lay = QVBoxLayout(self)
        pair_section_lay.setContentsMargins(0, 0, 0, 0)
        pair_section_lay.setSpacing(6)

        discovery_panel = QWidget()
        discovery_layout = QVBoxLayout(discovery_panel)
        discovery_layout.setContentsMargins(0, 0, 0, 0)
        discovery_title = tr("lan_sync.discovered_title")
        discovery_layout.addWidget(QLabel(discovery_title))

        self.discovery_list = _DiscoveryList()
        self.discovery_list.setObjectName("lan_discovered_peers")
        self.discovery_list.setAccessibleName(discovery_title)
        self.discovery_list.setMaximumHeight(100)
        self.discovery_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.discovery_list.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.discovery_list.hide()
        discovery_layout.addWidget(self.discovery_list)

        self.discovery_hint = note_label(tr("lan_sync.discovered_empty"))
        discovery_layout.addWidget(self.discovery_hint)
        pair_section_lay.addWidget(discovery_panel)

        pair_row = QHBoxLayout()
        self.inp_addr = QLineEdit()
        self.inp_addr.setObjectName("lan_address")
        self.inp_addr.setAccessibleName(tr("lan_sync.addr_label"))
        self.inp_addr.setPlaceholderText(tr("lan_sync.addr_placeholder"))
        pair_row.addWidget(self.inp_addr, 1)
        self.btn_pair = QPushButton(tr("lan_sync.btn_pair"))
        self.btn_pair.setAutoDefault(False)
        pair_row.addWidget(self.btn_pair)
        pair_section_lay.addLayout(pair_row)

        self.btn_pair.clicked.connect(self.pair_requested.emit)
        self.inp_addr.returnPressed.connect(self.pair_requested.emit)
        self.discovery_list.itemClicked.connect(self._select_discovered)
        self.discovery_list.keyboard_selected.connect(self._select_discovered)
        self.discovery_list.itemDoubleClicked.connect(self._pair_discovered)
        self.discovery_list.pair_requested.connect(self._pair_discovered)

    def set_busy(self, busy: bool) -> None:
        self.inp_addr.setEnabled(not busy)
        self.btn_pair.setEnabled(not busy)
        self.discovery_list.setEnabled(not busy)

    def _select_discovered(self, item: QListWidgetItem | None) -> None:
        if item is not None:
            self.inp_addr.setText(str(item.data(Qt.ItemDataRole.UserRole)))

    def _pair_discovered(self, item: QListWidgetItem) -> None:
        self._select_discovered(item)
        self.pair_requested.emit()

    def show_discovered(self, peers: list[DiscoveredPeer]) -> None:
        peers = sorted(peers, key=lambda peer: (peer.name.casefold(), peer.host, peer.port, peer.device_id))
        if peers == self._discovered:
            return
        self._discovered = peers
        previous = self.discovery_list.currentItem()
        selected_address = previous.data(Qt.ItemDataRole.UserRole) if previous is not None else None
        with QSignalBlocker(self.discovery_list):
            self.discovery_list.clear()
            for peer in peers:
                address = format_address(peer.host, peer.port)
                item = QListWidgetItem(f"{peer.name}  ({address})")
                item.setData(Qt.ItemDataRole.UserRole, address)
                self.discovery_list.addItem(item)
                if address == selected_address:
                    self.discovery_list.setCurrentItem(item)
            if peers:
                rows_height = sum(self.discovery_list.sizeHintForRow(row) for row in range(min(3, len(peers))))
                self.discovery_list.setFixedHeight(min(100, rows_height + 2 * self.discovery_list.frameWidth()))
            self.discovery_list.setVisible(bool(peers))
            if (selected := self.discovery_list.currentItem()) is not None:
                self.discovery_list.scrollToItem(selected)
        self.discovery_hint.setVisible(not peers)
        self.layout_changed.emit()


class PairedPeersWidget(QListWidget):
    """Saved/trusted LAN peers list with single-peer auto-selection."""

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("lan_peers")
        self.setAccessibleName(tr("lan_sync.card_connect"))
        self.setMaximumHeight(100)
        self.setWordWrap(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    def selected_peer_id(self) -> str:
        item = self.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""

    def load_peers(self, trusted: dict[str, dict[str, str]], selected_id: str = "") -> None:
        selected_id = selected_id or self.selected_peer_id()
        self.clear()
        for peer_id, peer in trusted.items():
            item = QListWidgetItem(f"{peer['device']}  ({peer['address']})")
            item.setData(Qt.ItemDataRole.UserRole, peer_id)
            self.addItem(item)
            if peer_id == selected_id:
                self.setCurrentItem(item)
        if not self.count():
            item = QListWidgetItem(tr("lan_sync.peers_empty_item"))
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.addItem(item)
        elif self.currentItem() is None and len(trusted) == 1:
            self.setCurrentRow(0)


def create_failure_list() -> QListWidget:
    widget = QListWidget()
    widget.setMaximumHeight(115)
    widget.setWordWrap(True)
    widget.setVisible(False)
    return widget


def populate_failure_list(
    widget: QListWidget,
    failures: tuple[tuple[str, str], ...],
    names: dict[str, str],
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
            "lan_sync.failure_item",
            game=names.get(slug) or slug,
            reason=reasons.get(reason, reasons["transfer"]),
        )
        for slug, reason in dict.fromkeys(failures)
    ]
    if rows != [widget.item(i).text() for i in range(widget.count())]:
        widget.clear()
        widget.addItems(rows)
    widget.setVisible(bool(rows))
