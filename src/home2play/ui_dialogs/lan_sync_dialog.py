"""On-demand LAN save sync for saved devices."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QPushButton,
    QVBoxLayout,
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
from .lan_sync_widgets import (
    PairedPeersWidget,
    PairingSection,
    _ClientPairPrompt,
    _DiscoveryList,
    _PairDecision,
    _PairPrompt,
    create_failure_list,
    populate_failure_list,
)

if TYPE_CHECKING:
    from ..ui import MainWindow

# Re-exports for ui_sync_page, devices_dialog, and tests.
__all__ = [
    "SYNC_IDLE_SECS",
    "LanSyncDialog",
    "PairedPeersWidget",
    "PairingSection",
    "_ClientPairPrompt",
    "_DiscoveryList",
    "_PairDecision",
    "_PairPrompt",
    "_running_target_slugs",
    "open_lan_sync_dialog",
]

# Between requests the other device may hash a 2 GiB save (well over a minute on slow storage).
SYNC_IDLE_SECS = 120.0


def _running_target_slugs(targets: list[SyncGameTarget], replica_root: Path) -> list[str]:
    running = running_game_prefixes(target.prefix_dir for target in targets)
    return list(
        dict.fromkeys(
            _game_sync_folder(replica_root, target.game_name, target.prefix_dir, target.game_dir)[0]
            for target in targets
            if target.prefix_dir in running
        )
    )


@dataclass
class _LanSyncState:
    open: bool = True
    preparing: bool = False
    review_open: bool = False
    reviewed_received: int = 0
    auto_review_scheduled: bool = False
    share_refreshed: bool = False
    share_session: int = 0
    refreshed_at: float = 0.0
    refreshed_failures: tuple[tuple[str, str], ...] = ()
    share_prep_failures: tuple[tuple[str, str], ...] = ()
    share_game_names: dict[str, str] = field(default_factory=dict)
    peer_running: dict[str, str] = field(default_factory=dict)
    displayed_pair: tuple[str, str, bool] = ("", "", False)
    local_ips: list[str] | None = None
    discovering: bool = False
    lease: LanServiceLease | None = None
    server: LanSyncServer | None = None


class LanSyncDialog(QDialog):
    """On-demand LAN P2P Save Sync dialog with typed state and modular pairing widgets."""

    def __init__(
        self,
        win: MainWindow,
        *,
        initial_peer_id: str = "",
        from_game_transfer: bool = False,
    ) -> None:
        super().__init__(_dialog_parent(win))
        self._win = win
        self._initial_peer_id = initial_peer_id
        self._from_game_transfer = from_game_transfer
        self._replica_dir = saves_dir() / "lan_sync_replica"
        self._lan_service: LanService = getattr(win, "lan_service", None) or LanService()
        self._state = _LanSyncState()

        self.setWindowTitle(tr("lan_sync.title"))
        clamp_dialog_size(self, 640, 560, win)

        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(300)
        self._discovery_timer = QTimer(self)
        self._discovery_timer.setInterval(3000)

        self._build_ui()
        self._connect_signals()

        QTimer.singleShot(0, self, self._start_share)
        self._load_peers(initial_peer_id)
        self._refresh_discovery()
        self._discovery_timer.start()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        intro_lbl = QLabel(tr("lan_sync.intro"))
        intro_lbl.setWordWrap(True)
        layout.addWidget(intro_lbl)

        lbl_transfer_notice = note_label(tr("lan_sync.transfer_sync_notice"), kind="WarningText")
        lbl_transfer_notice.setVisible(self._from_game_transfer)
        layout.addWidget(lbl_transfer_notice)

        self.share_card, s_lay, s_top = section_card(tr("lan_sync.card_this_device"))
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
        self.lbl_share_stats = note_label(tr("lan_sync.preparing"))
        self.lbl_share_stats.setTextFormat(Qt.TextFormat.PlainText)
        s_lay.addWidget(self.lbl_share_stats)
        self.lbl_share_running = note_label("", kind="WarningText")
        self.lbl_share_running.setTextFormat(Qt.TextFormat.PlainText)
        self.lbl_share_running.hide()
        s_lay.addWidget(self.lbl_share_running)
        self.share_failures = create_failure_list()
        s_lay.addWidget(self.share_failures)
        self.host_prompt = _PairPrompt()
        s_lay.addWidget(self.host_prompt)
        self.btn_apply_received = QPushButton(tr("lan_sync.btn_apply_received"))
        self.btn_apply_received.setObjectName("primaryBtn")
        self.btn_apply_received.setVisible(False)
        s_lay.addWidget(self.btn_apply_received, 0, Qt.AlignmentFlag.AlignRight)
        layout.addWidget(self.share_card)

        self.connect_card, c_lay, c_top = section_card(tr("lan_sync.card_connect"))
        self.btn_connect = QPushButton(tr("lan_sync.btn_connect"))
        self.btn_connect.setObjectName("primaryBtn")
        self.btn_edit = QPushButton(tr("lan_sync.btn_edit"))
        self.btn_forget = QPushButton(tr("lan_sync.btn_forget"))
        for button in (self.btn_connect, self.btn_edit, self.btn_forget):
            button.setEnabled(False)
            button.setAutoDefault(False)
            c_top.addWidget(button)

        self.peers_list = PairedPeersWidget()
        c_lay.addWidget(self.peers_list)

        self.btn_toggle_pair = QPushButton(tr("lan_sync.btn_pair_another"))
        self.btn_toggle_pair.setAutoDefault(False)
        self.btn_toggle_pair.setCheckable(True)
        self.btn_toggle_pair.hide()
        c_lay.addWidget(self.btn_toggle_pair, 0, Qt.AlignmentFlag.AlignLeft)

        self.pair_section = PairingSection()
        c_lay.addWidget(self.pair_section)

        self.lbl_connect_status = note_label("")
        self.lbl_connect_status.setTextFormat(Qt.TextFormat.PlainText)
        c_lay.addWidget(self.lbl_connect_status)
        self.connect_failures = create_failure_list()
        c_lay.addWidget(self.connect_failures)
        self.btn_review_partial = QPushButton(tr("lan_sync.btn_apply_received"))
        self.btn_review_partial.setVisible(False)
        c_lay.addWidget(self.btn_review_partial, 0, Qt.AlignmentFlag.AlignRight)
        self.client_prompt = _ClientPairPrompt()
        c_lay.addWidget(self.client_prompt)
        layout.addWidget(self.connect_card, 1)

        foot = QHBoxLayout()
        foot.addStretch(1)
        self.btn_close = QPushButton(tr("configure.btn_close"))
        self.btn_close.setDefault(True)
        foot.addWidget(self.btn_close)
        layout.addLayout(foot)

    def _connect_signals(self) -> None:
        self.btn_toggle_pair.toggled.connect(self._on_toggle_pair)
        self.host_prompt.visibility.connect(self._host_prompt_visible)
        self.host_prompt.decided.connect(self._decide_host_pair)
        self.client_prompt.visibility.connect(self._client_prompt_visible)
        self.btn_close.clicked.connect(self.reject)
        self.btn_apply_received.clicked.connect(self._open_received_review)
        self.btn_review_partial.clicked.connect(self._open_received_review)
        self._stats_timer.timeout.connect(self._update_stats)
        self.btn_pair_mode.clicked.connect(self._toggle_pair_mode)
        self.peers_list.itemSelectionChanged.connect(self._on_peer_selected)
        self.btn_edit.clicked.connect(self._edit_selected)
        self.btn_forget.clicked.connect(self._forget_selected)
        self.pair_section.pair_requested.connect(self._pair)
        self.pair_section.layout_changed.connect(self._fit_height)
        self._discovery_timer.timeout.connect(self._refresh_discovery)
        self.btn_connect.clicked.connect(self._connect_and_sync)
        self.finished.connect(self._on_finished)

    def _sync_targets(self) -> list[SyncGameTarget]:
        from .save_sync_dialog import collect_save_targets

        return [
            SyncGameTarget(t.name, t.prefix_dir, t.game_dir, t.steam_appid, t.extra_dirs)
            for t in collect_save_targets(self._win)
        ]

    def _target_names(self, targets: list[SyncGameTarget]) -> dict[str, str]:
        return {
            _game_sync_folder(self._replica_dir, target.game_name, target.prefix_dir, target.game_dir)[0]:
            target.game_name
            for target in targets
        }

    @staticmethod
    def _targets_to_prepare(targets: list[SyncGameTarget]) -> tuple[list[SyncGameTarget], list[str]]:
        running = running_game_prefixes(target.prefix_dir for target in targets)
        return (
            [target for target in targets if target.prefix_dir not in running],
            list(dict.fromkeys(target.game_name for target in targets if target.prefix_dir in running)),
        )

    def _refresh_replica(self, targets: list[SyncGameTarget], session: int) -> tuple[tuple[str, str], ...]:
        """Runs on the server thread when a peer syncs: copy the saves as they are now."""
        asked = time.monotonic()
        with replica_prepare_lock:
            if not self._state.open or self._state.share_session != session:
                raise RuntimeError("the LAN sync window was closed or restarted")
            if self._state.refreshed_at >= asked:
                return self._state.refreshed_failures
            to_prepare, _running = self._targets_to_prepare(targets)
            _, failures = prepare_lan_replica(to_prepare, self._replica_dir)
            self._state.refreshed_at = time.monotonic()
            self._state.refreshed_failures = failures
            self._state.share_refreshed = True
            return failures

    def _prep_failures(self) -> tuple[tuple[str, str], ...]:
        return () if self._state.share_refreshed else self._state.share_prep_failures

    def _fit_height(self) -> None:
        if self._state.open:
            self.resize(self.width(), self.sizeHint().height())

    def _host_prompt_visible(self, shown: bool) -> None:
        if not self._state.open:
            return
        self.connect_card.setVisible(not shown)
        if not shown:
            self.btn_close.setDefault(True)
        QTimer.singleShot(0, self, self._fit_height)

    def _sync_pair_section_visibility(self) -> None:
        has_peers = bool(list_trusted_peers())
        self.btn_toggle_pair.setVisible(has_peers)
        show_pair = (not has_peers) or self.btn_toggle_pair.isChecked()
        self.pair_section.setVisible(show_pair)
        self.btn_toggle_pair.setText(
            tr("lan_sync.btn_hide_pair" if self.btn_toggle_pair.isChecked() else "lan_sync.btn_pair_another")
        )

    def _on_toggle_pair(self, checked: bool) -> None:
        self._sync_pair_section_visibility()
        if checked:
            self._refresh_discovery()
        QTimer.singleShot(0, self, self._fit_height)

    def _client_prompt_visible(self, shown: bool) -> None:
        if not self._state.open:
            return
        self.share_card.setVisible(not shown)
        self.peers_list.setVisible(not shown)
        if shown:
            self.btn_toggle_pair.hide()
            self.pair_section.hide()
        else:
            self._sync_pair_section_visibility()
            self.btn_close.setDefault(True)
        self.lbl_connect_status.setVisible(not shown)
        self.connect_failures.setVisible(not shown and self.connect_failures.count() > 0)
        QTimer.singleShot(0, self, self._fit_height)

    def _stop_server(self) -> None:
        self._state.displayed_pair = ("", "", False)
        self.host_prompt.hide()
        self._stats_timer.stop()
        self._state.server = None
        lease = self._state.lease
        if lease is not None:
            self._state.lease = None
            lease.release()

    def _open_received_review(self) -> None:
        from .save_sync_dialog import open_save_sync_dialog

        if (
            not self._state.open
            or self._state.review_open
            or self._state.preparing
            or self._win._closing_pending
            or self._receiving_sync()
        ):
            return
        srv = self._state.server
        if srv is not None:
            self._state.reviewed_received = srv.activity.recv
        self._state.review_open = True
        try:
            open_save_sync_dialog(self._win, folder_override=self._replica_dir, peer_running=self._state.peer_running)
        finally:
            self._state.review_open = False

    @staticmethod
    def _interrupted(act: LanSyncActivity) -> bool:
        return (
            act.state == "syncing"
            and act.active_requests == 0
            and time.monotonic() - act.updated_at >= SYNC_IDLE_SECS
        )

    def _receiving_sync(self) -> bool:
        srv = self._state.server
        if srv is None:
            return False
        act = srv.activity
        return act.state == "syncing" and not self._interrupted(act)

    def _auto_review_received(self) -> None:
        srv = self._state.server
        if srv is not None and not self._prep_failures() and not self._state.preparing and not self._state.review_open:
            activity = srv.activity
            if activity.recv > self._state.reviewed_received and (
                (activity.state == "completed" and not activity.failures) or self._interrupted(activity)
            ):
                self._state.auto_review_scheduled = False
                self._open_received_review()
                return
        self._state.auto_review_scheduled = False

    def _update_stats(self) -> None:
        srv = self._state.server
        if srv is None or not self._state.open:
            return
        act = srv.activity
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
        peer = act.peer_device or tr("lan_sync.unknown_peer")
        self._on_peer_selected()
        self.btn_apply_received.setVisible(act.recv > 0)
        failures = self._prep_failures() + act.failures
        populate_failure_list(self.share_failures, failures, dict(act.game_names) | self._state.share_game_names)
        if act.state == "completed":
            if failures:
                self.lbl_share_stats.setText(tr("lan_sync.partial", device=peer, pulled=act.recv, pushed=act.sent))
                return
            if act.recv > 0:
                self.lbl_share_stats.setText(
                    tr("lan_sync.share_completed_recv", device=peer, recv=act.recv, sent=act.sent)
                )
                if (
                    act.recv > self._state.reviewed_received
                    and not self._state.auto_review_scheduled
                    and not self._state.review_open
                    and not self._state.preparing
                    and not act.pending_pair_id
                ):
                    self._state.auto_review_scheduled = True
                    QTimer.singleShot(450, self, self._auto_review_received)
            else:
                self.lbl_share_stats.setText(tr("lan_sync.share_completed_sent", device=peer, sent=act.sent))
        elif self._interrupted(act):
            self.lbl_share_stats.setText(tr("lan_sync.interrupted", recv=act.recv))
            if (
                act.recv > self._state.reviewed_received
                and not self._state.auto_review_scheduled
                and not self._state.review_open
                and not self._state.preparing
                and not act.pending_pair_id
            ):
                self._state.auto_review_scheduled = True
                QTimer.singleShot(450, self, self._auto_review_received)
        elif act.state == "syncing":
            self.lbl_share_stats.setText(tr("lan_sync.share_syncing", device=peer, sent=act.sent, recv=act.recv))
        elif act.sent or act.recv:
            self.lbl_share_stats.setText(tr("lan_sync.share_stats", sent=act.sent, recv=act.recv))
        elif act.pending_pair_id:
            self.lbl_share_stats.setText("")
        else:
            self.lbl_share_stats.setText(
                tr("lan_sync.prepare_partial") if failures else tr("lan_sync.share_waiting")
            )

    def _decide_host_pair(self, accepted: bool) -> None:
        srv = self._state.server
        pair_id, _sas, _accepted = self._state.displayed_pair
        if srv is not None and pair_id:
            srv.confirm_pairing(pair_id, accepted)
            self._update_stats()

    def _set_preparing(self, busy: bool) -> None:
        self._state.preparing = busy
        self.btn_pair_mode.setEnabled(not busy and self._state.server is not None)
        self.pair_section.set_busy(busy)
        self._on_peer_selected()

    def _show_local_addresses(self) -> None:
        srv = self._state.server
        ips = self._state.local_ips
        if srv is not None and ips is not None:
            self.lbl_addrs.setText(
                "\n".join(format_address(ip, srv.port) for ip in ips)
                if ips
                else tr("lan_sync.no_address", port=srv.port)
            )

    def _start_share(self) -> None:
        if self._state.preparing or not self._state.open:
            return
        self._stop_server()
        self._state.share_prep_failures = ()
        self._state.share_game_names = {}
        populate_failure_list(self.share_failures, (), {})
        self.btn_apply_received.setVisible(False)
        self._state.auto_review_scheduled = False
        self._state.share_refreshed = False
        self._state.reviewed_received = 0
        self._state.share_session += 1
        session = self._state.share_session
        self.lbl_addrs.setText("")
        self.lbl_share_stats.setText(tr("lan_sync.preparing"))
        self.lbl_share_running.hide()
        self._set_preparing(True)
        targets = self._sync_targets()

        def _prepare() -> tuple[tuple[tuple[str, str], ...], list[str]]:
            to_prepare, running = self._targets_to_prepare(targets)
            _, failures = prepare_lan_replica(to_prepare, self._replica_dir)
            return failures, running

        prep_worker = SteamOpWorker(_prepare)
        self._win._track_worker(prep_worker)

        def _start_after_prep(result: tuple[tuple[tuple[str, str], ...], list[str]]) -> None:
            if not self._state.open or self._win._closing_pending:
                return
            self._set_preparing(False)
            self._state.share_prep_failures, running = result
            self.lbl_share_running.setText("\n".join(tr("lan_sync.share_game_running", name=name) for name in running))
            self.lbl_share_running.setVisible(bool(running))
            self._state.share_game_names = self._target_names(targets)
            populate_failure_list(self.share_failures, self._state.share_prep_failures, self._state.share_game_names)
            try:
                lease = self._lan_service.acquire(
                    "saves",
                    "pairing",
                    repo_root=self._replica_dir,
                    running_slugs=lambda: _running_target_slugs(targets, self._replica_dir),
                    refresh_replica=lambda: self._refresh_replica(targets, session),
                    server_cls=LanSyncServer,
                )
                srv = lease.server
                if hasattr(srv, "reset_saves_activity"):
                    srv.reset_saves_activity()
            except Exception as exc:
                self.lbl_share_stats.setText(str(exc))
                return
            self._state.lease = lease
            self._state.server = srv
            self.btn_pair_mode.setEnabled(True)
            if not list_trusted_peers():
                srv.open_pairing()
            self._show_local_addresses()
            self._fit_height()
            self._update_stats()
            self._stats_timer.start()

        def _prep_failed(err: str) -> None:
            if not self._state.open:
                return
            self._set_preparing(False)
            self.lbl_share_stats.setText(str(err))

        prep_worker.finished_ok.connect(_start_after_prep)
        prep_worker.failed.connect(_prep_failed)
        prep_worker.start()

    def _toggle_pair_mode(self) -> None:
        srv = self._state.server
        if srv is not None:
            if srv.activity.pairing_open:
                srv.close_pairing()
            else:
                srv.open_pairing()
            self._update_stats()
            self._fit_height()

    def _on_peer_selected(self) -> None:
        available = not self._state.preparing and not self._receiving_sync()
        self.btn_apply_received.setEnabled(available)
        self.btn_review_partial.setEnabled(available)
        enabled = available and bool(self.peers_list.selected_peer_id())
        for button in (self.btn_connect, self.btn_edit, self.btn_forget):
            button.setEnabled(enabled)

    def _load_peers(self, selected_id: str = "") -> None:
        self.peers_list.load_peers(list_trusted_peers(), selected_id=selected_id)
        if not self.client_prompt.isVisible():
            self._sync_pair_section_visibility()
        self._on_peer_selected()

    def _edit_selected(self) -> None:
        peer_id = self.peers_list.selected_peer_id()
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
                    self.lbl_connect_status.clear()
            except (RuntimeError, OSError) as exc:
                self.lbl_connect_status.setText(str(exc))

    def _forget_selected(self) -> None:
        peer_id = self.peers_list.selected_peer_id()
        peer = list_trusted_peers().get(peer_id)
        if peer is not None and ask_yes_no(self, tr("lan_sync.forget_confirm", device=peer["device"])):
            try:
                if forget_trusted_peer(peer_id):
                    self._load_peers()
                    if (server := self._state.server) is not None and not server.activity.pending_pair_id:
                        server.open_pairing()
                        self._update_stats()
                    self.lbl_connect_status.setText(tr("lan_sync.forgotten", device=peer["device"]))
            except (RuntimeError, OSError) as exc:
                self.lbl_connect_status.setText(str(exc))

    def _pair(self) -> None:
        if self._state.preparing:
            return
        address = self.pair_section.inp_addr.text()
        try:
            parse_address(address)
        except RuntimeError as exc:
            self.lbl_connect_status.setText(str(exc))
            return
        srv = self._state.server
        local_port = srv.port if srv is not None else DEFAULT_PORT
        self._set_preparing(True)
        populate_failure_list(self.connect_failures, (), {})
        self.btn_review_partial.hide()
        self.lbl_connect_status.setText(tr("lan_sync.pair_connecting"))
        worker = SteamOpWorker(lambda: pair_with_peer(address, self.client_prompt.confirm_sas, local_port=local_port))
        self._win._track_worker(worker)

        def _finish() -> None:
            self.client_prompt.hide()
            self._set_preparing(False)
            self._fit_height()

        def _ok(peer_id: str) -> None:
            if self._state.open:
                _finish()
                self._load_peers(peer_id)
                self.pair_section.inp_addr.clear()
                self.lbl_connect_status.setText(tr("lan_sync.pair_saved"))

        def _fail(err: str) -> None:
            if self._state.open:
                _finish()
                self.lbl_connect_status.setText(err)

        worker.finished_ok.connect(_ok)
        worker.failed.connect(_fail)
        worker.start()

    def _show_discovered(self, peers: list[DiscoveredPeer]) -> None:
        self._state.discovering = False
        if not self._state.open:
            return
        self.pair_section.show_discovered(peers)

    def _refresh_discovery(self) -> None:
        if self._state.discovering or not self._state.open or self._state.preparing or self._win._closing_pending:
            return
        if (srv := self._state.server) is not None:
            activity = srv.activity
            if activity.pending_pair_id or (activity.state == "syncing" and not self._interrupted(activity)):
                return
        self._state.discovering = True

        def _read_addresses() -> tuple[list[NetworkInterface], list[str]]:
            try:
                interfaces = lan_interfaces(list_network_interfaces())
            except Exception as exc:
                logging.debug("Could not read LAN sync addresses: %s", exc)
                interfaces = []
            ips = list(dict.fromkeys(interface.ip for interface in interfaces)) if interfaces else get_local_ips()
            return interfaces, ips

        def _addresses_ready(result: tuple[list[NetworkInterface], list[str]]) -> None:
            if not self._state.open or self._win._closing_pending:
                self._state.discovering = False
                return
            interfaces, ips = result
            if ips != self._state.local_ips:
                self._state.local_ips = ips
                self._show_local_addresses()
                self._fit_height()
            if not self.pair_section.isVisible():
                self._state.discovering = False
                return
            worker = SteamOpWorker(lambda: discover_peers(interfaces=interfaces), read_only=True)
            self._win._track_worker(worker)
            worker.finished_ok.connect(self._show_discovered)
            worker.failed.connect(lambda _err: self._show_discovered([]))
            worker.start()

        worker = SteamOpWorker(_read_addresses, read_only=True)
        self._win._track_worker(worker)
        worker.finished_ok.connect(_addresses_ready)
        worker.failed.connect(lambda _err: _addresses_ready(([], [])))
        worker.start()

    def _connect_and_sync(self) -> None:
        if self._state.preparing or self._receiving_sync():
            return
        peer_id = self.peers_list.selected_peer_id()
        if not peer_id:
            return
        self._set_preparing(True)
        populate_failure_list(self.connect_failures, (), {})
        self.btn_review_partial.setVisible(False)
        self.lbl_connect_status.setText(tr("lan_sync.syncing"))
        targets = self._sync_targets()
        prep_failures: tuple[tuple[str, str], ...] = ()

        def _job(to_prepare: list[SyncGameTarget]) -> LanSyncResult:
            nonlocal prep_failures
            excluded = frozenset(
                _game_sync_folder(self._replica_dir, t.game_name, t.prefix_dir, t.game_dir)[0]
                for t in targets
                if get_game_save_policy(game_dir=t.game_dir, game_name=t.game_name).sync_excluded
            )
            _published, prep_failures = prepare_lan_replica(to_prepare, self._replica_dir)
            if excluded:
                return sync_with_peer(peer_id, self._replica_dir, excluded_slugs=excluded)
            return sync_with_peer(peer_id, self._replica_dir)

        def _ok(res: object) -> None:
            if not self._state.open:
                return
            self._set_preparing(False)
            if not isinstance(res, LanSyncResult):
                return
            for slug, device in list(self._state.peer_running.items()):
                if device == res.peer_device:
                    del self._state.peer_running[slug]
            self._state.peer_running.update((slug, res.peer_device) for slug in res.peer_running)
            failures = prep_failures + res.failures
            if failures:
                self.lbl_connect_status.setText(
                    tr("lan_sync.partial", device=res.peer_device, pulled=res.pulled, pushed=res.pushed)
                )
                populate_failure_list(
                    self.connect_failures, failures, dict(res.peer_game_names) | self._target_names(targets)
                )
                self.btn_review_partial.setVisible(res.pulled > 0)
                self._fit_height()
                return
            if res.pulled:
                self.lbl_connect_status.setText(
                    tr("lan_sync.share_completed_recv", device=res.peer_device, recv=res.pulled, sent=res.pushed)
                )
                self.btn_review_partial.setVisible(True)
                self._fit_height()
                self._open_received_review()
            else:
                self.lbl_connect_status.setText(
                    tr("lan_sync.share_completed_sent", device=res.peer_device, sent=res.pushed)
                )
                self._fit_height()

        def _fail(err: str) -> None:
            if not self._state.open:
                return
            self._set_preparing(False)
            self.lbl_connect_status.setText(err)
            populate_failure_list(self.connect_failures, prep_failures, self._target_names(targets))
            self._fit_height()

        def _after_check(result: tuple[list[SyncGameTarget], list[str]]) -> None:
            if not self._state.open or self._win._closing_pending:
                return
            to_prepare, running = result
            if running and not ask_yes_no(
                self, tr("lan_sync.local_running", games="\n".join(running), device=device_label()),
            ):
                self._set_preparing(False)
                self.lbl_connect_status.setText(tr("lan_sync.prepare_cancelled"))
                return
            if not self._state.open or self._win._closing_pending:
                return
            if self._receiving_sync():
                self._set_preparing(False)
                self.lbl_connect_status.setText(tr("lan_sync.err.busy"))
                return
            srv = self._state.server

            def _exchange() -> LanSyncResult:
                if srv is None:
                    return _job(to_prepare)
                if not srv.begin_outgoing(SYNC_IDLE_SECS):
                    raise RuntimeError(tr("lan_sync.err.busy"))
                try:
                    return _job(to_prepare)
                finally:
                    srv.end_outgoing()

            worker = SteamOpWorker(_exchange)
            self._win._track_worker(worker)
            worker.finished_ok.connect(_ok)
            worker.failed.connect(_fail)
            worker.start()

        check = SteamOpWorker(lambda: self._targets_to_prepare(targets))
        self._win._track_worker(check)
        check.finished_ok.connect(_after_check)
        check.failed.connect(_fail)
        check.start()

    def _on_finished(self, _result: int) -> None:
        from .save_sync_dialog import open_save_sync_dialog

        self._state.open = False
        self._discovery_timer.stop()
        self.client_prompt.cancel_on_close()
        srv = self._state.server
        recv = srv.stats[1] if srv is not None else 0
        self._stop_server()
        if recv > self._state.reviewed_received and not self._state.review_open and not self._win._closing_pending:
            replica_dir = self._replica_dir
            peer_running = dict(self._state.peer_running)
            win = self._win
            QTimer.singleShot(
                0,
                win,
                lambda: (
                    open_save_sync_dialog(win, folder_override=replica_dir, peer_running=peer_running)
                    if not win._closing_pending and not win._closed
                    else None
                ),
            )


def open_lan_sync_dialog(
    win: MainWindow, *, initial_peer_id: str = "", from_game_transfer: bool = False,
) -> None:
    """Open the on-demand LAN P2P Save Sync dialog."""
    dlg = LanSyncDialog(win, initial_peer_id=initial_peer_id, from_game_transfer=from_game_transfer)
    dlg.exec()
    dlg.deleteLater()
