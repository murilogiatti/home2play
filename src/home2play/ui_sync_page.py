"""Dedicated Sync tab: LAN pairing, saved devices, save sync and LAN game transfer."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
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

from . import library_extras
from .app_paths import saves_dir
from .i18n import tr
from .lan_game_transfer import GameReceiveController, GameTransferOffer, default_receive_library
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
from .ui_cards import FlowLayout, PlainMessageBox, ask_yes_no, note_label, page_layout, section_card
from .ui_dialogs.game_transfer_dialog import _apply_received_extras, _fmt_bytes
from .ui_dialogs.lan_sync_dialog import _ClientPairPrompt, _DiscoveryList, _PairPrompt
from .ui_storage import StorageLabel, library_space
from .ui_workers import SteamOpWorker
from .vdf_queue import QueuedVdfEdit

if TYPE_CHECKING:
    from .ui import MainWindow


class SyncPage(QWidget):
    """Unified LAN Sync tab (pairing, saved devices, save sync, game transfer and config filter)."""

    _incoming_offer = Signal(object)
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
        self.btn_sync_saves = QPushButton(tr("sync_page.btn_sync_saves"))
        self.btn_sync_saves.setAutoDefault(False)
        self.btn_send_game = QPushButton(tr("sync_page.btn_send_game"))
        self.btn_send_game.setAutoDefault(False)
        self.btn_receive_game = QPushButton(tr("sync_page.btn_receive_game"))
        self.btn_receive_game.setAutoDefault(False)
        self.btn_network_backups = QPushButton(tr("saves.btn_network_backups"))
        self.btn_network_backups.setAutoDefault(False)
        self.btn_sync_folder = QPushButton(tr("saves.btn_sync"))
        self.btn_sync_folder.setAutoDefault(False)
        self.btn_sync_folder.clicked.connect(win._open_save_sync_dialog)
        for btn in (
            self.btn_sync_all, self.btn_sync_saves, self.btn_send_game,
            self.btn_receive_game, self.btn_network_backups, self.btn_sync_folder,
        ):
            actions_row.addWidget(btn)
        a_lay.addLayout(actions_row)
        lay.addWidget(actions_card)
        lay.addStretch(1)

        self._recv_controller = GameReceiveController(
            on_offer=self._incoming_offer.emit,
            on_committed=self._incoming_committed.emit,
            catalog_provider=list_standalone_games,
            artwork_provider=lambda g: collect_game_artwork(
                "standalone", g.game_dir, win.paths.grid_dir if win.paths else None, f"standalone:{g.game_dir}",
            ),
            extras_provider=lambda g: (
                library_extras.game_note(win.settings, f"standalone:{g.game_dir}"),
                library_extras.game_status(win.settings, f"standalone:{g.game_dir}"),
            ),
        )
        self._incoming_offer.connect(self._on_incoming_offer, Qt.ConnectionType.QueuedConnection)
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
        self.btn_sync_saves.clicked.connect(self._open_sync_saves)
        self.btn_send_game.clicked.connect(self._open_send_game)
        self.btn_receive_game.clicked.connect(self._open_receive_game)
        self.btn_network_backups.clicked.connect(self._open_network_backups)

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
        has_sel = bool(self._selected_peer_id())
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
            w = SteamOpWorker(lambda: discover_peers(interfaces=interfaces))
            self._win._track_worker(w)
            w.finished_ok.connect(self._show_discovered)
            w.failed.connect(lambda _err: self._show_discovered([]))
            w.start()

        w = SteamOpWorker(_read_addrs)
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
        _apply_received_extras(self._win, game, offer)
        if target_mode == STEAM and self._win.paths is not None and not self._win._vdf_corrupt:
            if is_gamescope_session() or (
                is_steam_running() and not ask_yes_no(self, tr("game_transfer.close_steam_confirm", name=game.name))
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
                w.start()
        self._lbl_status.setText(tr("game_transfer.recv_done", name=game.name))
        self._win._refresh_shortcuts()

    def _open_sync_saves(self) -> None:
        from .ui_dialogs.lan_sync_dialog import open_lan_sync_dialog

        peer_id = self._selected_peer_id()
        self._run_with_released_lease(lambda: open_lan_sync_dialog(self._win, initial_peer_id=peer_id))

    def _open_receive_game(self) -> None:
        from .ui_dialogs.game_transfer_dialog import open_receive_game_dialog

        self._run_with_released_lease(lambda: open_receive_game_dialog(self._win))

    def _open_send_game(self) -> None:
        from .standalone import list_standalone_games
        from .ui_dialogs.game_transfer_dialog import open_send_game_dialog

        games = sorted(list_standalone_games(), key=lambda g: g.name.casefold())
        if not games:
            PlainMessageBox.information(self, tr("sync_page.title"), tr("sync_page.no_games_to_send"))
            return
        names = [g.name for g in games]
        picked, ok = QInputDialog.getItem(
            self, tr("sync_page.btn_send_game"), tr("sync_page.pick_game_to_send"), names, 0, False,
        )
        if not ok or not picked:
            return
        game = games[names.index(picked)]
        row_key = f"standalone:{game.game_dir}"
        self._run_with_released_lease(lambda: open_send_game_dialog(self._win, game, row_key=row_key))

    def _open_network_backups(self) -> None:
        from .ui_dialogs.save_sync_dialog import open_save_sync_dialog

        open_save_sync_dialog(self._win, folder_override=saves_dir() / "lan_sync_replica")

    def on_enter(self) -> None:
        if self._win._closing_pending:
            return
        self._active = True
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
