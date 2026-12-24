"""Dedicated Sync tab: LAN pairing, saved devices, save sync and LAN game transfer."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import library_extras
from .app_paths import saves_dir
from .i18n import tr
from .lan_game_transfer import (
    GamePullRequest,
    GameReceiveController,
    GameTransferOffer,
    GameTransferProgress,
    default_receive_library,
)
from .lan_service import LanService, LanServiceLease
from .lan_sync import (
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
from .library import ensure_library, internal_library_root
from .library_art import collect_game_artwork
from .mode_switch import STEAM
from .save_sync import get_skip_device_configs, set_skip_device_configs
from .standalone import StandaloneGame, list_standalone_games
from .steam_paths import is_gamescope_session, is_steam_running
from .ui_cards import FlowLayout, PlainMessageBox, ask_yes_no, clamp_dialog_size, note_label, page_layout, section_card
from .ui_dialogs.game_transfer_dialog import _apply_received_extras, _fmt_bytes, _fmt_speed_eta, _pause_button
from .ui_dialogs.lan_sync_dialog import _ClientPairPrompt, _DiscoveryList, _PairPrompt
from .ui_storage import StorageLabel, library_space
from .ui_workers import SteamOpWorker
from .vdf_queue import QueuedVdfEdit

if TYPE_CHECKING:
    from .ui import MainWindow


class _ActiveTransferDialog(QDialog):
    """Dedicated dialog showing an active incoming or outgoing LAN game transfer."""

    def __init__(
        self,
        parent: QWidget,
        *,
        on_pause_toggled: Callable[[bool], None],
        on_cancel: Callable[[], None],
    ) -> None:
        super().__init__(parent)
        self._on_cancel = on_cancel
        self._running = False
        self.setWindowTitle(tr("game_transfer.card_active_transfer"))
        self.setModal(False)
        clamp_dialog_size(self, 540, 230, parent)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        self._lbl_header = QLabel("")
        self._lbl_header.setWordWrap(True)
        lay.addWidget(self._lbl_header)

        self._prog = QProgressBar()
        self._prog.setRange(0, 1000)
        lay.addWidget(self._prog)

        self._lbl_status = note_label("")
        self._lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self._lbl_status)

        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_pause = _pause_button()
        self.btn_pause.toggled.connect(on_pause_toggled)
        foot.addWidget(self.btn_pause)
        self.btn_action = QPushButton(tr("install.btn_cancel"))
        self.btn_action.setAutoDefault(False)
        self.btn_action.clicked.connect(self._on_action_clicked)
        foot.addWidget(self.btn_action)
        lay.addLayout(foot)

    @property
    def is_running(self) -> bool:
        return self._running

    def _on_action_clicked(self) -> None:
        if self._running:
            if not ask_yes_no(self, tr("game_transfer.cancel_confirm")):
                return
            self._lbl_status.setText(tr("game_transfer.status_cancelling"))
            self._on_cancel()
        else:
            self.hide()

    def closeEvent(self, event: object) -> None:
        if self._running:
            self._running = False
            self._lbl_status.setText(tr("game_transfer.status_cancelling"))
            self._on_cancel()
        super().closeEvent(event)  # type: ignore[arg-type]

    def show_progress(self, p: GameTransferProgress) -> None:
        self._running = True
        self.btn_action.setText(tr("install.btn_cancel"))
        title_name = p.game_name or "…"
        peer = p.peer_device or "peer"
        if p.direction == "send":
            self.setWindowTitle(tr("sync_all.sending_game", name=title_name))
            self._lbl_header.setText(f"{tr('sync_all.sending_game', name=title_name)} → {peer}")
        else:
            self.setWindowTitle(tr("sync_all.pulling_game", name=title_name))
            self._lbl_header.setText(f"{tr('sync_all.pulling_game', name=title_name)} ← {peer}")
        self.btn_pause.setVisible(
            p.pausable and p.phase in ("transferring", "remote_pause", "low_battery_pause")
        )
        if p.phase == "low_battery_pause":
            self._lbl_status.setText(tr("game_transfer.low_battery_pause"))
        elif p.phase == "remote_pause":
            self._lbl_status.setText(tr("game_transfer.remote_pause"))
        elif p.phase == "hashing":
            if p.bytes_total > 0:
                self._prog.setRange(0, 1000)
                pct = int(1000 * p.bytes_done / max(1, p.bytes_total))
                self._prog.setValue(min(1000, pct))
                self._lbl_status.setText(
                    tr("game_transfer.status_hashing", done=_fmt_bytes(p.bytes_done), total=_fmt_bytes(p.bytes_total))
                )
            else:
                self._prog.setRange(0, 0)
                self._lbl_status.setText(tr("game_transfer.status_preparing_recv"))
        elif p.phase == "committing":
            self._prog.setRange(0, 0)
            self._lbl_status.setText(tr("game_transfer.status_committing"))
        elif p.phase == "transferring":
            if p.bytes_total > 0:
                self._prog.setRange(0, 1000)
                pct = int(1000 * p.bytes_done / max(1, p.bytes_total))
                self._prog.setValue(min(1000, pct))
            else:
                self._prog.setRange(0, 0)
            extra = _fmt_speed_eta(p)
            fname = p.current_file.rsplit("/", 1)[-1] if p.current_file else ""
            key = "game_transfer.status_sending_to" if p.direction == "send" else "game_transfer.status_receiving_from"
            msg = tr(
                key,
                name=title_name,
                device=peer,
                done=_fmt_bytes(p.bytes_done),
                total=_fmt_bytes(p.bytes_total),
                files=p.files_done,
                total_files=p.files_total,
                extra=f" · {extra}" if extra else "",
            )
            self._lbl_status.setText(f"{msg}\n{fname}" if fname else msg)
        if not self.isVisible():
            self.show()
            self.raise_()

    def show_finished(self, message: str, *, complete: bool = False) -> None:
        self._running = False
        with QSignalBlocker(self.btn_pause):
            self.btn_pause.setChecked(False)
        self.btn_pause.hide()
        self.btn_action.setText(tr("configure.btn_close"))
        if complete:
            self._prog.setRange(0, 1000)
            self._prog.setValue(1000)
        self._lbl_status.setText(message)


class SyncPage(QWidget):
    """Unified LAN Sync tab (pairing, saved devices, save sync, game transfer and config filter)."""

    _incoming_offer = Signal(object)
    _incoming_pull_request = Signal(object)
    _incoming_progress = Signal(object)
    _incoming_committed = Signal(object, object, str)

    def __init__(self, win: MainWindow) -> None:
        super().__init__()
        self._win = win
        self._active = False
        self._busy = False
        self._discovering = False
        self._lease: LanServiceLease | None = None
        self._local_ips: list[str] | None = None
        self._displayed_pair = ("", "", False)
        self._discovered: list[DiscoveredPeer] = []
        self._transfer_last_ts = 0.0
        self._transfer_paused = False
        self._transfer_dlg: _ActiveTransferDialog | None = None

        body, lay = page_layout(tr("sync_page.title"), tr("sync_page.subtitle"))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(body)

        # 1. This device & pairing mode + graphics config preservation toggle
        self._this_card, s_lay, s_top = section_card(tr("lan_sync.card_this_device"))
        self.btn_pair_mode = QPushButton(tr("lan_sync.btn_pair_mode"))
        self.btn_pair_mode.setEnabled(False)
        self.btn_pair_mode.setAutoDefault(False)
        s_top.addWidget(self.btn_pair_mode)

        self._lbl_addrs = QLabel(tr("sync_page.addrs_loading"))
        self._lbl_addrs.setObjectName("MutedText")
        self._lbl_addrs.setWordWrap(True)
        self._lbl_addrs.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        s_form = QFormLayout()
        s_form.addRow(tr("lan_sync.addr_label"), self._lbl_addrs)
        s_lay.addLayout(s_form)
        self.storage = StorageLabel()
        s_lay.addWidget(self.storage)

        self._lbl_pair_mode = note_label(tr("lan_sync.pair_mode_open", seconds=int(PAIR_TIMEOUT_SECS)))
        self._lbl_pair_mode.hide()
        s_lay.addWidget(self._lbl_pair_mode)

        self._lbl_host_status = note_label("")
        self._lbl_host_status.setTextFormat(Qt.TextFormat.PlainText)
        self._lbl_host_status.hide()
        s_lay.addWidget(self._lbl_host_status)

        self._host_prompt = _PairPrompt()
        s_lay.addWidget(self._host_prompt)

        self.chk_skip_configs = QCheckBox(tr("sync_page.skip_device_configs"))
        self.chk_skip_configs.setChecked(get_skip_device_configs(win.settings))
        self.chk_skip_configs.toggled.connect(lambda checked: set_skip_device_configs(checked, win.settings))
        s_lay.addWidget(self.chk_skip_configs)
        s_lay.addWidget(note_label(tr("sync_page.skip_device_configs_hint")))
        lay.addWidget(self._this_card)

        # 2. Saved devices & pairing section
        self._peers_card, c_lay, c_top = section_card(tr("lan_sync.card_connect"))
        self.btn_edit = QPushButton(tr("lan_sync.btn_edit"))
        self.btn_forget = QPushButton(tr("lan_sync.btn_forget"))
        for button in (self.btn_edit, self.btn_forget):
            button.setEnabled(False)
            button.setAutoDefault(False)
            c_top.addWidget(button)

        self.peers_list = QListWidget()
        self.peers_list.setObjectName("sync_saved_peers")
        self.peers_list.setAccessibleName(tr("lan_sync.card_connect"))
        self.peers_list.setMaximumHeight(110)
        self.peers_list.setWordWrap(True)
        self.peers_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        c_lay.addWidget(self.peers_list)

        self.btn_toggle_pair = QPushButton(tr("lan_sync.btn_pair_another"))
        self.btn_toggle_pair.setAutoDefault(False)
        self.btn_toggle_pair.setCheckable(True)
        self.btn_toggle_pair.hide()
        c_lay.addWidget(self.btn_toggle_pair, 0, Qt.AlignmentFlag.AlignLeft)

        self._pair_section = QWidget()
        pair_sec_lay = QVBoxLayout(self._pair_section)
        pair_sec_lay.setContentsMargins(0, 0, 0, 0)
        pair_sec_lay.setSpacing(6)

        discovery_title = tr("lan_sync.discovered_title")
        pair_sec_lay.addWidget(QLabel(discovery_title))
        self.discovery_list = _DiscoveryList()
        self.discovery_list.setObjectName("sync_discovered_peers")
        self.discovery_list.setAccessibleName(discovery_title)
        self.discovery_list.setMaximumHeight(100)
        self.discovery_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.discovery_list.hide()
        pair_sec_lay.addWidget(self.discovery_list)
        self._discovery_hint = note_label(tr("lan_sync.discovered_empty"))
        pair_sec_lay.addWidget(self._discovery_hint)

        pair_row = QHBoxLayout()
        self.inp_addr = QLineEdit()
        self.inp_addr.setObjectName("sync_manual_address")
        self.inp_addr.setAccessibleName(tr("lan_sync.addr_label"))
        self.inp_addr.setPlaceholderText(tr("lan_sync.addr_placeholder"))
        pair_row.addWidget(self.inp_addr, 1)
        self.btn_pair = QPushButton(tr("lan_sync.btn_pair"))
        self.btn_pair.setAutoDefault(False)
        pair_row.addWidget(self.btn_pair)
        pair_sec_lay.addLayout(pair_row)
        c_lay.addWidget(self._pair_section)

        self._lbl_status = note_label("")
        self._lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        c_lay.addWidget(self._lbl_status)

        self._client_prompt = _ClientPairPrompt()
        c_lay.addWidget(self._client_prompt)
        lay.addWidget(self._peers_card)

        # 3. Sync actions (saves + games)
        actions_card, a_lay, _a_top = section_card(tr("sync_page.card_actions"))
        a_lay.addWidget(note_label(tr("sync_page.actions_hint")))

        actions_row = FlowLayout(spacing=8)
        self.btn_sync_all = QPushButton(tr("sync_page.btn_sync_all"))
        self.btn_sync_all.setObjectName("primaryBtn")
        self.btn_sync_all.setAutoDefault(False)
        self.btn_send_game = QPushButton(tr("sync_page.btn_send_game"))
        self.btn_send_game.setAutoDefault(False)
        self.btn_more = QPushButton(tr("sync_page.btn_more"))
        self.btn_more.setAutoDefault(False)
        more_menu = QMenu(self.btn_more)
        self.act_sync_folder = QAction(tr("saves.btn_sync"), more_menu)
        self.act_sync_folder.triggered.connect(win._open_save_sync_dialog)
        self.act_network_backups = QAction(tr("saves.btn_network_backups"), more_menu)
        self.act_network_backups.triggered.connect(self._open_network_backups)
        more_menu.addAction(self.act_sync_folder)
        more_menu.addAction(self.act_network_backups)
        self.btn_more.setMenu(more_menu)
        for btn in (self.btn_sync_all, self.btn_send_game, self.btn_more):
            actions_row.addWidget(btn)
        a_lay.addLayout(actions_row)
        lay.addWidget(actions_card)
        lay.addStretch(1)

        settings_file = win.settings.fileName()
        settings_fmt = win.settings.format()

        def _thread_safe_extras(g: StandaloneGame) -> tuple[str, str]:
            from PySide6.QtCore import QSettings

            # QSettings is reentrant (not thread-safe on one shared instance): open a local view on the HTTP thread.
            local_settings = QSettings(settings_file, settings_fmt)
            key = f"standalone:{g.game_dir}"
            return (
                library_extras.game_note(local_settings, key),
                library_extras.game_status(local_settings, key),
            )

        def _thread_safe_artwork(g: StandaloneGame) -> dict[str, Path]:
            paths = win.paths
            return collect_game_artwork(
                "standalone", g.game_dir, paths.grid_dir if paths else None, f"standalone:{g.game_dir}",
            )

        self._recv_controller = GameReceiveController(
            on_offer=self._incoming_offer.emit,
            on_pull_request=self._incoming_pull_request.emit,
            on_progress=self._incoming_progress.emit,
            on_committed=self._incoming_committed.emit,
            catalog_provider=list_standalone_games,
            artwork_provider=_thread_safe_artwork,
            extras_provider=_thread_safe_extras,
        )
        self._incoming_offer.connect(self._on_incoming_offer, Qt.ConnectionType.QueuedConnection)
        self._incoming_pull_request.connect(self._on_incoming_pull_request, Qt.ConnectionType.QueuedConnection)
        self._incoming_progress.connect(self._on_incoming_progress, Qt.ConnectionType.QueuedConnection)
        self._incoming_committed.connect(self._on_incoming_committed, Qt.ConnectionType.QueuedConnection)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(300)
        self._poll_timer.timeout.connect(self._poll)

        self._discovery_timer = QTimer(self)
        self._discovery_timer.setInterval(3000)
        self._discovery_timer.timeout.connect(self._refresh_discovery)

        self.btn_pair_mode.clicked.connect(self._toggle_pair_mode)
        self._host_prompt.decided.connect(self._decide_host_pair)
        self.peers_list.itemSelectionChanged.connect(self._update_buttons)
        self.btn_edit.clicked.connect(self._edit_selected)
        self.btn_forget.clicked.connect(self._forget_selected)
        self.btn_toggle_pair.toggled.connect(self._on_toggle_pair)
        self.btn_pair.clicked.connect(self._pair)
        self.inp_addr.returnPressed.connect(self._pair)
        self.discovery_list.itemClicked.connect(self._select_discovered)
        self.discovery_list.keyboard_selected.connect(self._select_discovered)
        self.discovery_list.itemDoubleClicked.connect(self._pair_discovered)
        self.discovery_list.pair_requested.connect(self._pair_discovered)
        self.btn_sync_all.clicked.connect(self._open_sync_all)
        self.btn_send_game.clicked.connect(self._open_send_game)

        self._load_peers()

    def _service(self) -> LanService:
        return getattr(self._win, "lan_service", None) or LanService()

    def _selected_peer_id(self) -> str:
        item = self.peers_list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole) or "") if item is not None else ""

    def _sync_pair_section_visibility(self) -> None:
        has_peers = bool(list_trusted_peers())
        self.btn_toggle_pair.setVisible(has_peers)
        show_pair = (not has_peers) or self.btn_toggle_pair.isChecked()
        self._pair_section.setVisible(show_pair)
        self.btn_toggle_pair.setText(
            tr("lan_sync.btn_hide_pair" if self.btn_toggle_pair.isChecked() else "lan_sync.btn_pair_another")
        )

    def _on_toggle_pair(self, checked: bool) -> None:
        self._sync_pair_section_visibility()
        if checked and self._active:
            self._refresh_discovery()

    def _update_buttons(self) -> None:
        peer_id = self._selected_peer_id()
        has_sel = bool(peer_id)
        peer = list_trusted_peers().get(peer_id) if has_sel else None
        if peer is not None and peer.get("device"):
            self.btn_sync_all.setText(tr("sync_page.btn_sync_with", device=peer["device"]))
        else:
            self.btn_sync_all.setText(tr("sync_page.btn_sync_all"))
        self.btn_edit.setEnabled(not self._busy and has_sel)
        self.btn_forget.setEnabled(not self._busy and has_sel)
        self.btn_sync_all.setEnabled(not self._busy and has_sel)
        self.btn_pair.setEnabled(not self._busy)
        self.inp_addr.setEnabled(not self._busy)
        self.discovery_list.setEnabled(not self._busy)
        self.btn_pair_mode.setEnabled(not self._busy and self._lease is not None)

    def _load_peers(self, selected_id: str = "") -> None:
        selected_id = selected_id or self._selected_peer_id()
        self.peers_list.clear()
        trusted = list_trusted_peers()
        for peer_id, peer in trusted.items():
            item = QListWidgetItem(f"{peer['device']}  ({peer['address']})")
            item.setData(Qt.ItemDataRole.UserRole, peer_id)
            self.peers_list.addItem(item)
            if peer_id == selected_id:
                self.peers_list.setCurrentItem(item)
        if not self.peers_list.count():
            item = QListWidgetItem(tr("lan_sync.peers_empty_item"))
            item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.peers_list.addItem(item)
        elif self.peers_list.currentItem() is None and len(trusted) == 1:
            self.peers_list.setCurrentRow(0)
        self._sync_pair_section_visibility()
        self._update_buttons()

    def _show_local_addresses(self) -> None:
        if self._lease is not None and self._local_ips is not None:
            port = self._lease.server.port
            self._lbl_addrs.setText(
                "\n".join(format_address(ip, port) for ip in self._local_ips)
                if self._local_ips else tr("lan_sync.no_address", port=port)
            )

    def _poll(self) -> None:
        if self._lease is None or not self._active:
            return
        act = self._lease.server.activity
        self._lbl_pair_mode.setVisible(act.pairing_open)
        self.btn_pair_mode.setText(
            tr("lan_sync.btn_close_pair_mode") if act.pairing_open else tr("lan_sync.btn_pair_mode")
        )
        pending = (act.pending_pair_id, act.pending_sas, act.pending_pair_accepted)
        if pending != self._displayed_pair:
            self._displayed_pair = pending
            if act.pending_pair_accepted:
                self._host_prompt.show_waiting()
            elif act.pending_pair_id:
                self._host_prompt.show_code(act.pending_peer_device, act.pending_sas, act.pending_peer_ip)
            else:
                self._host_prompt.hide()
                self._load_peers()
        # Guard against stale transfer dialog if the peer disconnected abruptly without /cancel.
        last_seen = max(self._transfer_last_ts, self._recv_controller.last_activity)
        if (
            self._transfer_dlg is not None
            and self._transfer_dlg.isVisible()
            and self._transfer_dlg.is_running
            and not self._transfer_paused
            and act.active_requests == 0
            and last_seen > 0.0
            and (time.monotonic() - last_seen) > 65.0
        ):
            self._transfer_last_ts = 0.0
            self._recv_controller.cancel_active()
            self._transfer_dlg.show_finished(tr("game_transfer.status_disconnected"))

    def _decide_host_pair(self, accepted: bool) -> None:
        pair_id, _sas, _acc = self._displayed_pair
        if self._lease is not None and pair_id:
            self._lease.server.confirm_pairing(pair_id, accepted)
            self._poll()

    def _toggle_pair_mode(self) -> None:
        if self._lease is None:
            return
        if self._lease.server.activity.pairing_open:
            self._lease.server.close_pairing()
        else:
            self._lease.server.open_pairing()
        self._poll()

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
                    self._lbl_status.clear()
            except (RuntimeError, OSError) as exc:
                self._lbl_status.setText(str(exc))

    def _forget_selected(self) -> None:
        peer_id = self._selected_peer_id()
        peer = list_trusted_peers().get(peer_id)
        if peer is not None and ask_yes_no(self, tr("lan_sync.forget_confirm", device=peer["device"])):
            try:
                if forget_trusted_peer(peer_id):
                    self._load_peers()
                    self._lbl_status.setText(tr("lan_sync.forgotten", device=peer["device"]))
            except (RuntimeError, OSError) as exc:
                self._lbl_status.setText(str(exc))

    def _pair(self) -> None:
        if self._busy:
            return
        address = self.inp_addr.text()
        try:
            parse_address(address)
        except RuntimeError as exc:
            self._lbl_status.setText(str(exc))
            return
        local_port = self._lease.server.port if self._lease is not None else DEFAULT_PORT
        self._busy = True
        self._update_buttons()
        self._lbl_status.setText(tr("lan_sync.pair_connecting"))
        worker = SteamOpWorker(lambda: pair_with_peer(address, self._client_prompt.confirm_sas, local_port=local_port))
        self._win._track_worker(worker)

        def _done() -> None:
            self._client_prompt.hide()
            self._busy = False
            self._update_buttons()

        def _ok(peer_id: str) -> None:
            _done()
            self._load_peers(peer_id)
            self.inp_addr.clear()
            self._lbl_status.setText(tr("lan_sync.pair_saved"))

        def _fail(err: str) -> None:
            _done()
            self._lbl_status.setText(err)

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
        self._discovering = False
        if not self._active:
            return
        peers = sorted(peers, key=lambda peer: (peer.name.casefold(), peer.host, peer.port, peer.device_id))
        if peers == self._discovered:
            return
        self._discovered = peers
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
        self._discovery_hint.setVisible(not peers)

    def _refresh_discovery(self) -> None:
        if self._discovering or not self._active or self._busy or self._win._closing_pending:
            return
        self._discovering = True

        def _read_addrs() -> tuple[list[NetworkInterface], list[str]]:
            try:
                interfaces = lan_interfaces(list_network_interfaces())
            except Exception as exc:
                logging.debug("Could not read local addresses: %s", exc)
                interfaces = []
            ips = list(dict.fromkeys(interface.ip for interface in interfaces)) if interfaces else get_local_ips()
            return interfaces, ips

        def _ready(result: object) -> None:
            if not self._active or self._win._closing_pending or not isinstance(result, tuple):
                self._discovering = False
                return
            interfaces, ips = result
            if ips != self._local_ips:
                self._local_ips = ips
                self._show_local_addresses()
            if not self._pair_section.isVisible():
                self._discovering = False
                return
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

    def _run_with_released_lease(self, action: Callable[[], None]) -> None:
        was_active = self._active
        self.on_leave()
        try:
            action()
        finally:
            if was_active and not self._win._closing_pending:
                self.on_enter()

    def _open_sync_all(self) -> None:
        from .ui_dialogs.sync_all_dialog import open_sync_all_dialog

        peer_id = self._selected_peer_id()
        if not peer_id:
            return
        open_sync_all_dialog(self._win, peer_id, parent=self)

    def _ensure_transfer_dialog(self) -> _ActiveTransferDialog:
        if self._transfer_dlg is None:
            self._transfer_dlg = _ActiveTransferDialog(
                self._win,
                on_pause_toggled=self._on_transfer_pause_toggled,
                on_cancel=self._cancel_active_transfer,
            )
        return self._transfer_dlg

    def _on_transfer_pause_toggled(self, checked: bool) -> None:
        self._transfer_paused = checked
        self._recv_controller.set_paused(checked)

    def _cancel_active_transfer(self) -> None:
        self._recv_controller.cancel_active()

    def _on_incoming_progress(self, p: GameTransferProgress) -> None:
        if not self._active:
            return
        self._transfer_last_ts = time.monotonic()
        dlg = self._ensure_transfer_dialog()
        if p.phase == "cancelled":
            self._transfer_paused = False
            dlg.show_finished(tr("game_transfer.status_cancelled"))
            self._lbl_status.clear()
            return
        if p.phase == "done":
            self._transfer_paused = False
            if p.direction == "send" and p.game_name:
                msg = tr("game_transfer.status_pull_done", name=p.game_name, device=p.peer_device or "peer")
                self._lbl_status.setText(msg)
                dlg.show_finished(msg, complete=True)
            else:
                dlg.show_finished(tr("game_transfer.recv_done", name=p.game_name or "…"), complete=True)
            return
        if p.phase in ("low_battery_pause", "remote_pause"):
            self._transfer_paused = True
        else:
            self._transfer_paused = dlg.btn_pause.isChecked()
        dlg.show_progress(p)

    def _on_incoming_pull_request(self, req: GamePullRequest) -> None:
        if not self._active:
            self._recv_controller.decline_pull(req.session_id)
            return
        prompt = tr(
            "game_transfer.pull_request_confirm",
            device=req.peer_device or "peer",
            name=req.game_name,
            size=_fmt_bytes(req.total_bytes),
            count=req.file_count,
        )
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(tr("sync_page.title"))
        box.setTextFormat(Qt.TextFormat.PlainText)
        box.setText(prompt)
        btn_once = box.addButton(tr("game_transfer.btn_allow_once"), QMessageBox.ButtonRole.AcceptRole)
        btn_session = box.addButton(tr("game_transfer.btn_allow_session"), QMessageBox.ButtonRole.YesRole)
        btn_decline = box.addButton(tr("game_transfer.btn_decline"), QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_once)
        box.setEscapeButton(btn_decline)
        box.exec()
        clicked = box.clickedButton()
        if clicked == btn_session:
            self._recv_controller.approve_peer_pulls(req.peer_id)
            self._recv_controller.accept_pull(req.session_id)
        elif clicked == btn_once:
            self._recv_controller.accept_pull(req.session_id)
        else:
            self._recv_controller.decline_pull(req.session_id)

    def _on_incoming_offer(self, offer: GameTransferOffer) -> None:
        if not self._active:
            self._recv_controller.decline_offer(offer.session_id)
            return
        target_lib = default_receive_library() or ensure_library(internal_library_root(), internal=True)
        mode = self._win.mode_env.default_mode
        prompt = tr(
            "game_transfer.offer_summary",
            device=offer.peer_device,
            name=offer.name,
            size=_fmt_bytes(offer.total_bytes),
            count=offer.file_count,
        )
        prompt += "\n\n" + library_space(target_lib)
        if ask_yes_no(self, prompt):
            self._recv_controller.accept_offer(offer.session_id, target_lib, mode=mode)
            self._lbl_status.setText(tr("game_transfer.status_preparing_recv"))
        else:
            self._recv_controller.decline_offer(offer.session_id)

    def _on_incoming_committed(self, game: StandaloneGame, offer: GameTransferOffer, target_mode: str) -> None:
        if self._win._closed or self._win._closing_pending:
            return
        _apply_received_extras(self._win, game, offer)
        replica_root = saves_dir() / "lan_sync_replica"

        def _apply_save_job() -> bool:
            from .save_sync import SyncGameTarget, apply_lan_saves_auto

            auto_res = apply_lan_saves_auto(
                [SyncGameTarget(game.name, game.prefix_dir, game.game_dir, game.steam_appid)],
                replica_root,
            )
            return bool(auto_res.applied)

        def _after_save(save_applied_obj: object) -> None:
            if self._win._closed or self._win._closing_pending:
                return
            save_applied = bool(save_applied_obj)
            if target_mode == STEAM and self._win.paths is not None and not self._win._vdf_corrupt:
                if (
                    not self._active
                    or is_gamescope_session()
                    or (
                        is_steam_running()
                        and not ask_yes_no(self, tr("game_transfer.close_steam_confirm", name=game.name))
                    )
                ):
                    self._win.enqueue_vdf_edit(
                        QueuedVdfEdit(
                            f"add_installed_game:{game.uid}",
                            "add_installed_game",
                            0,
                            game.name,
                            {"game_dir": str(game.game_dir), "uid": game.uid},
                        )
                    )
                else:
                    paths = self._win.paths
                    w = SteamOpWorker(
                        lambda: __import__("home2play.mode_switch", fromlist=["switch_to_steam"]).switch_to_steam(
                            paths, game,
                        ),
                        need_steam_closed=is_steam_running(),
                        restart_if_was_running=True,
                    )
                    self._win._track_worker(w)
                    w.finished_ok.connect(lambda _r: self._win._refresh_shortcuts())
                    w.failed.connect(self._win._on_background_failed)
                    w.start()
            self._lbl_status.setText(
                tr("game_transfer.recv_done_with_save" if save_applied else "game_transfer.recv_done", name=game.name)
            )
            self._win._refresh_shortcuts()

        def _save_failed(err: str) -> None:
            logging.debug("Auto-applying received save for %s skipped: %s", game.name, err)
            _after_save(False)

        save_worker = SteamOpWorker(_apply_save_job)
        self._win._track_worker(save_worker)
        save_worker.finished_ok.connect(_after_save)
        save_worker.failed.connect(_save_failed)
        save_worker.start()

    def _open_sync_saves(self) -> None:
        from .ui_dialogs.lan_sync_dialog import open_lan_sync_dialog

        peer_id = self._selected_peer_id()
        self._run_with_released_lease(lambda: open_lan_sync_dialog(self._win, initial_peer_id=peer_id))

    def _open_send_game(self) -> None:
        from .standalone import list_standalone_games
        from .ui_dialogs.game_transfer_dialog import open_send_game_dialog

        raw_games = (
            list(self._win._standalone_games)
            if getattr(self._win, "_library_loaded", False) and self._win._standalone_games
            else list_standalone_games()
        )
        games = sorted(raw_games, key=lambda g: g.name.casefold())
        if not games:
            PlainMessageBox.information(self, tr("sync_page.title"), tr("sync_page.no_games_to_send"))
            return
        peer_id = self._selected_peer_id()
        self._run_with_released_lease(
            lambda: open_send_game_dialog(self._win, None, games=games, initial_peer_id=peer_id)
        )

    def _open_network_backups(self) -> None:
        from .ui_dialogs.save_sync_dialog import open_save_sync_dialog

        open_save_sync_dialog(self._win, folder_override=saves_dir() / "lan_sync_replica")

    def on_enter(self) -> None:
        if self._win._closing_pending:
            return
        self._active = True
        self._client_prompt.reset()
        with QSignalBlocker(self.chk_skip_configs):
            self.chk_skip_configs.setChecked(get_skip_device_configs(self._win.settings))
        self._load_peers()
        if self._lease is None:
            try:
                self._lease = self._service().acquire(
                    "pairing",
                    "saves",
                    "game_receive",
                    repo_root=saves_dir() / "lan_sync_replica",
                    game_transfer_handler=self._recv_controller,
                )
                self._lbl_host_status.hide()
            except Exception as exc:
                self._lbl_host_status.setText(str(exc))
                self._lbl_host_status.show()
        self._update_buttons()
        self._show_local_addresses()
        self._poll()
        self._poll_timer.start()
        self._refresh_discovery()
        self._discovery_timer.start()

    def on_leave(self) -> None:
        self._active = False
        self._recv_controller.clear_approved_pull_peers()
        self._recv_controller.cancel_active()
        if self._transfer_dlg is not None:
            self._transfer_dlg._running = False
            if self._transfer_dlg.isVisible():
                self._transfer_dlg.hide()
        self._poll_timer.stop()
        self._discovery_timer.stop()
        self._client_prompt.cancel_on_close()
        self._host_prompt.hide()
        self._displayed_pair = ("", "", False)
        if self._lease is not None:
            lease = self._lease
            self._lease = None
            lease.release()
        self._update_buttons()


def build_sync_page(win: MainWindow) -> SyncPage:
    """Build the dedicated Sync tab page."""
    return SyncPage(win)
