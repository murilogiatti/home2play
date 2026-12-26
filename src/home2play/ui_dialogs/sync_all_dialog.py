"""Unified 'Sync everything' dialog: compare and selectively sync games + saves with a paired peer."""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .. import library_extras
from ..app_paths import saves_dir
from ..i18n import tr
from ..lan_game_transfer import (
    DestinationSpace,
    RemoteGameInfo,
    destination_space,
    fetch_remote_plan,
    plan_sync_all_games,
    pull_game_from_peer,
    quick_game_size,
    send_game_to_peer,
)
from ..lan_game_transfer import GameTransferCancelled as GameTransferCancelled
from ..lan_game_transfer import GameTransferProgress as GameTransferProgress
from ..lan_sync import LanSyncResult as LanSyncResult
from ..lan_sync import list_trusted_peers, prepare_lan_replica, sync_with_peer
from ..library import Library, discover_libraries, ensure_library, internal_library_root
from ..library_art import collect_game_artwork
from ..mode_switch import STEAM
from ..save_sync import SyncGameTarget, apply_lan_saves_auto
from ..standalone import StandaloneGame, list_standalone_games
from ..steam_paths import is_gamescope_session, is_steam_running
from ..ui_cards import _dialog_parent, ask_yes_no, clamp_dialog_size, note_label, section_card
from ..ui_storage import CapacityMeter, library_space
from ..ui_workers import SteamOpWorker
from ..vdf_queue import QueuedVdfEdit
from .game_transfer_dialog import _apply_received_extras, _fmt_bytes, _pause_button, _space_summary
from .game_transfer_dialog import _fmt_speed_eta as _fmt_speed_eta
from .sync_all_service import (
    SendGameSpec,
    SyncAllCallbacks,
    SyncAllOps,
    SyncAllPlan,
    SyncAllSummary,
    load_sync_all_plan,
    run_sync_all_batch,
)

if TYPE_CHECKING:
    from ..ui import MainWindow

_SyncAllSummary = SyncAllSummary


@dataclass
class _SyncAllState:
    open: bool = True
    running: bool = False
    steam_applying: bool = False
    loaded: bool = False
    remote_space: DestinationSpace = field(default_factory=DestinationSpace)
    libraries: list[Library] = field(default_factory=list)
    send_map: dict[str, StandaloneGame] = field(default_factory=dict)
    send_sizes: dict[str, int | None] = field(default_factory=dict)
    pull_map: dict[str, RemoteGameInfo] = field(default_factory=dict)


class _SyncAllBridge(QWidget):
    status = Signal(str)
    progress = Signal(int, int)
    pausable = Signal(bool)


def _queue_steam_batch(win: MainWindow, pulled_games: list[StandaloneGame]) -> None:
    for g in pulled_games:
        win.enqueue_vdf_edit(
            QueuedVdfEdit(
                f"add_installed_game:{g.uid}",
                "add_installed_game",
                0,
                g.name,
                {"game_dir": str(g.game_dir), "uid": g.uid},
            )
        )


def _window_closed(win: MainWindow) -> bool:
    return bool(getattr(win, "_closed", False))


def _window_closing(win: MainWindow) -> bool:
    return bool(getattr(win, "_closing_pending", False) or getattr(win, "_closed", False))


def _switch_batch_to_steam(paths: object, pulled_games: list[StandaloneGame]) -> list[tuple[StandaloneGame, str]]:
    from ..mode_switch import switch_to_steam

    failed: list[tuple[StandaloneGame, str]] = []
    for g in pulled_games:
        try:
            switch_to_steam(paths, g)  # type: ignore[arg-type]
        except Exception as exc:
            logging.warning("Steam integration after Sync All failed for %s: %s", g.name, exc)
            failed.append((g, str(exc)))
    return failed


def _finalize_sync_data(
    win: MainWindow,
    res: SyncAllSummary,
    target_mode: str,
    *,
    dialog_open: bool,
) -> list[StandaloneGame]:
    """Apply received extras/saves and, if the dialog already closed, finalize Steam registration."""
    if _window_closed(win):
        return []
    pulled_games: list[StandaloneGame] = []
    for installed, offer in res.pulled_items:
        _apply_received_extras(win, installed, offer)  # type: ignore[arg-type]
        pulled_games.append(installed)
    if res.saves_applied > 0 and hasattr(win, "saves_list") and not _window_closing(win):
        from .save_sync_dialog import refresh_saves_page

        refresh_saves_page(win, after_play=False, scan_sources=True)
    if not dialog_open and pulled_games:
        want_steam = target_mode == STEAM and win.paths is not None and not getattr(win, "_vdf_corrupt", False)
        if _window_closing(win):
            if want_steam:
                _queue_steam_batch(win, pulled_games)
            return pulled_games
        if want_steam:
            if is_gamescope_session() or is_steam_running():
                _queue_steam_batch(win, pulled_games)
                if hasattr(win, "_refresh_shortcuts"):
                    win._refresh_shortcuts()
            else:
                paths = win.paths
                sw = SteamOpWorker(lambda: _switch_batch_to_steam(paths, pulled_games), need_steam_closed=False)
                win._track_worker(sw)

                def _bg_ok(res_list: object) -> None:
                    if _window_closed(win):
                        return
                    if isinstance(res_list, list) and res_list:
                        _queue_steam_batch(win, [g for g, _err in res_list])
                    if not _window_closing(win) and hasattr(win, "_refresh_shortcuts"):
                        win._refresh_shortcuts()

                def _bg_fail(_err: str) -> None:
                    if _window_closed(win):
                        return
                    _queue_steam_batch(win, pulled_games)
                    if not _window_closing(win) and hasattr(win, "_refresh_shortcuts"):
                        win._refresh_shortcuts()

                sw.finished_ok.connect(_bg_ok)
                sw.failed.connect(_bg_fail)
                sw.start()
        elif hasattr(win, "_refresh_shortcuts"):
            win._refresh_shortcuts()
    return pulled_games


def _set_retain_hidden(widget: QWidget, retain: bool) -> None:
    policy = widget.sizePolicy()
    policy.setRetainSizeWhenHidden(retain)
    widget.setSizePolicy(policy)


class SyncAllDialog(QDialog):
    """Modal dialog to compare and selectively sync games and saves with a paired peer."""

    def __init__(
        self,
        win: MainWindow,
        peer_id: str,
        peer_name: str,
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent or _dialog_parent(win))
        self._win = win
        self._peer_id = peer_id
        self._peer_name = peer_name
        self._state = _SyncAllState()
        self._cancel_ev = threading.Event()
        self._pause_ev = threading.Event()
        self._bridge = _SyncAllBridge(self)

        self.setWindowTitle(tr("sync_all.title", device=peer_name))
        clamp_dialog_size(self, 680, 600, win)
        self._build_ui()
        self._connect_signals()
        QTimer.singleShot(0, self, self._load_plan)

    def _ops(self) -> SyncAllOps:
        return SyncAllOps(
            list_standalone_games=list_standalone_games,
            fetch_remote_plan=fetch_remote_plan,
            plan_sync_all_games=plan_sync_all_games,
            quick_game_size=quick_game_size,
            send_game_to_peer=send_game_to_peer,
            pull_game_from_peer=pull_game_from_peer,
            saves_dir=saves_dir,
            prepare_lan_replica=prepare_lan_replica,
            sync_with_peer=sync_with_peer,
            apply_lan_saves_auto=apply_lan_saves_auto,
        )

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(10)

        intro = QLabel(tr("sync_all.intro", device=self._peer_name))
        intro.setWordWrap(True)
        lay.addWidget(intro)

        items_card, i_lay, i_top = section_card(tr("sync_all.card_items"))
        self.btn_select_all = QPushButton(tr("sync_all.btn_select_all"))
        self.btn_select_none = QPushButton(tr("sync_all.btn_select_none"))
        for b in (self.btn_select_all, self.btn_select_none):
            b.setAutoDefault(False)
            b.setEnabled(False)
            i_top.addWidget(b)

        self.items_list = QListWidget()
        self.items_list.setObjectName("sync_all_items")
        self.items_list.setWordWrap(True)
        self.items_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.items_list.setMinimumHeight(180)
        i_lay.addWidget(self.items_list, 1)

        self.lbl_summary = note_label(tr("sync_all.comparing", device=self._peer_name))
        i_lay.addWidget(self.lbl_summary)

        meters_row = QHBoxLayout()
        meters_row.setContentsMargins(0, 0, 0, 0)
        meters_row.setSpacing(12)
        self.sending = CapacityMeter()
        self.receiving = CapacityMeter()
        for meter in (self.sending, self.receiving):
            meter.hide()
            meter.setToolTip(tr("storage.plan_tip"))
            meters_row.addWidget(meter, 1)
        i_lay.addLayout(meters_row)

        self.dest_box = QWidget()
        dest_row = QHBoxLayout(self.dest_box)
        dest_row.setContentsMargins(0, 4, 0, 0)
        dest_row.setSpacing(8)
        self.cmb_lib = QComboBox()
        self.cmb_mode = QComboBox()
        if not self._win.mode_env.steamos:
            self.cmb_mode.addItem(tr("mode.standalone"), "standalone")
        if self._win.paths is not None and not self._win._vdf_corrupt:
            self.cmb_mode.addItem(tr("mode.steam"), STEAM)
        default_mode = self._win.mode_env.default_mode
        if (idx := self.cmb_mode.findData(default_mode)) >= 0:
            self.cmb_mode.setCurrentIndex(idx)
        dest_row.addWidget(QLabel(tr("game_transfer.target_library")))
        dest_row.addWidget(self.cmb_lib, 1)
        dest_row.addWidget(QLabel(tr("game_transfer.target_mode")))
        dest_row.addWidget(self.cmb_mode)
        self.dest_box.hide()
        i_lay.addWidget(self.dest_box)
        lay.addWidget(items_card, 1)

        self.prog_bar = QProgressBar()
        self.prog_bar.setRange(0, 0)
        self.prog_bar.hide()
        lay.addWidget(self.prog_bar)

        self.lbl_status = note_label("")
        self.lbl_status.setTextFormat(Qt.TextFormat.PlainText)
        lay.addWidget(self.lbl_status)

        foot = QHBoxLayout()
        self.btn_apply_saves = QPushButton(tr("lan_sync.btn_apply_received"))
        self.btn_apply_saves.setAutoDefault(False)
        self.btn_apply_saves.hide()
        foot.addWidget(self.btn_apply_saves)
        foot.addStretch(1)
        self.btn_pause = _pause_button()
        foot.addWidget(self.btn_pause)
        self.btn_run = QPushButton(tr("sync_all.btn_sync_selected"))
        self.btn_run.setObjectName("primaryBtn")
        self.btn_run.setEnabled(False)
        self.btn_close = QPushButton(tr("configure.btn_close"))
        self.btn_close.setAutoDefault(False)
        foot.addWidget(self.btn_run)
        foot.addWidget(self.btn_close)
        lay.addLayout(foot)

    def _connect_signals(self) -> None:
        self.btn_pause.toggled.connect(lambda checked: self._pause_ev.set() if checked else self._pause_ev.clear())
        self.cmb_lib.currentIndexChanged.connect(self._update_run_btn)
        self.btn_select_all.clicked.connect(lambda: self._set_all_checked(True))
        self.btn_select_none.clicked.connect(lambda: self._set_all_checked(False))
        self.items_list.itemChanged.connect(lambda _item: self._update_run_btn())
        self._bridge.status.connect(self._on_status, Qt.ConnectionType.QueuedConnection)
        self._bridge.progress.connect(self._on_progress, Qt.ConnectionType.QueuedConnection)
        self._bridge.pausable.connect(self._on_pausable, Qt.ConnectionType.QueuedConnection)
        self.btn_run.clicked.connect(self._run_sync)
        self.btn_close.clicked.connect(self._on_close_or_cancel)
        self.btn_apply_saves.clicked.connect(self._open_apply_saves)
        self.finished.connect(self._on_finished)

    def _populate_libraries(self) -> None:
        self._state.libraries.clear()
        self.cmb_lib.clear()
        libs = [lib for lib in discover_libraries() if lib.available]
        if not libs:
            libs = [ensure_library(internal_library_root(), internal=True)]
        for lib in libs:
            self._state.libraries.append(lib)
            self.cmb_lib.addItem(library_space(lib), lib.id)

    def _set_all_checked(self, checked: bool) -> None:
        val = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        with QSignalBlocker(self.items_list):
            for i in range(self.items_list.count()):
                item = self.items_list.item(i)
                if item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    item.setCheckState(val)
        self._update_run_btn()

    def _checked_items(self) -> tuple[bool, list[StandaloneGame], list[RemoteGameInfo]]:
        do_saves = False
        to_send: list[StandaloneGame] = []
        to_pull: list[RemoteGameInfo] = []
        for i in range(self.items_list.count()):
            item = self.items_list.item(i)
            if item.checkState() != Qt.CheckState.Checked:
                continue
            tag = item.data(Qt.ItemDataRole.UserRole)
            if tag == ("saves",):
                do_saves = True
            elif isinstance(tag, tuple) and len(tag) == 2:
                kind, uid = tag
                if kind == "send" and uid in self._state.send_map:
                    to_send.append(self._state.send_map[uid])
                elif kind == "pull" and uid in self._state.pull_map:
                    to_pull.append(self._state.pull_map[uid])
        return do_saves, to_send, to_pull

    def _update_run_btn(self) -> None:
        if self._state.running or self._state.steam_applying or not self._state.loaded:
            self.btn_run.setEnabled(False)
            return
        do_saves, to_send, to_pull = self._checked_items()
        self.btn_run.setEnabled(do_saves or bool(to_send) or bool(to_pull))
        self.dest_box.setVisible(bool(to_pull))
        self.sending.setVisible(bool(to_send))
        self.receiving.setVisible(bool(to_pull) and self.cmb_lib.currentIndex() >= 0)
        if to_send:
            _space_summary(
                self._peer_name,
                self._state.remote_space,
                [self._state.send_sizes[g.uid] for g in to_send],
                self.sending,
            )
        if to_pull and self.cmb_lib.currentIndex() >= 0:
            lib = self._state.libraries[self.cmb_lib.currentIndex()]
            _space_summary(
                tr("storage.local"), destination_space(lib), [g.total_bytes for g in to_pull], self.receiving
            )

    def _on_status(self, msg: str) -> None:
        if self._state.open:
            self.lbl_status.setText(msg)

    def _on_progress(self, val: int, maximum: int) -> None:
        if self._state.open:
            self.prog_bar.show()
            self.prog_bar.setRange(0, maximum)
            if maximum > 0:
                self.prog_bar.setValue(min(maximum, val))

    def _on_pausable(self, can_pause: bool) -> None:
        if self._state.open:
            self.btn_pause.setVisible(can_pause and self._state.running)

    def _load_plan(self) -> None:
        self._state.loaded = False
        for w_opt in (self.sending, self.receiving, self.dest_box):
            _set_retain_hidden(w_opt, False)
            w_opt.hide()
        self.btn_run.setEnabled(False)
        self.prog_bar.setRange(0, 0)
        self.prog_bar.show()

        ops = self._ops()
        w = SteamOpWorker(lambda: load_sync_all_plan(self._peer_id, ops), read_only=True)
        self._win._track_worker(w)
        w.finished_ok.connect(self._on_plan_loaded)
        w.failed.connect(self._on_plan_failed)
        w.start()

    def _on_plan_loaded(self, res: object) -> None:
        if not self._state.open or not isinstance(res, SyncAllPlan):
            return
        self._state.remote_space = res.remote_space
        self._state.send_sizes.clear()
        self.prog_bar.hide()
        self.items_list.clear()
        self._state.send_map.clear()
        self._state.pull_map.clear()

        if res.supports_saves:
            it = QListWidgetItem(tr("sync_all.item_saves"))
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked)
            it.setData(Qt.ItemDataRole.UserRole, ("saves",))
            self.items_list.addItem(it)
        for game, sz in res.sized_send:
            self._state.send_map[game.uid] = game
            self._state.send_sizes[game.uid] = sz
            size = _fmt_bytes(sz) if sz is not None else tr("storage.unknown_size")
            it = QListWidgetItem(tr("sync_all.item_send", name=game.name, size=size, device=self._peer_name))
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked)
            it.setData(Qt.ItemDataRole.UserRole, ("send", game.uid))
            self.items_list.addItem(it)
        for rg in res.to_pull:
            self._state.pull_map[rg.uid] = rg
            it = QListWidgetItem(
                tr("sync_all.item_pull", name=rg.name, size=_fmt_bytes(rg.total_bytes), device=self._peer_name)
            )
            it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            it.setCheckState(Qt.CheckState.Checked)
            it.setData(Qt.ItemDataRole.UserRole, ("pull", rg.uid))
            self.items_list.addItem(it)

        if not self.items_list.count():
            self.lbl_summary.setText(tr("sync_all.nothing_to_sync", device=self._peer_name))
        else:
            self.lbl_summary.setText(
                tr("sync_all.plan_summary", send=len(res.sized_send), pull=len(res.to_pull))
            )
        self._populate_libraries()
        _set_retain_hidden(self.sending, bool(res.sized_send))
        _set_retain_hidden(self.receiving, bool(res.to_pull))
        _set_retain_hidden(self.dest_box, bool(res.to_pull))
        self._state.loaded = True
        self.btn_select_all.setEnabled(self.items_list.count() > 0)
        self.btn_select_none.setEnabled(self.items_list.count() > 0)
        self._update_run_btn()

    def _on_plan_failed(self, err: str) -> None:
        if not self._state.open:
            return
        self.prog_bar.hide()
        self.lbl_summary.setText(err)

    def _finish_batch_steam(self, pulled_games: list[StandaloneGame], target_mode: str, base_msg: str) -> None:
        win = self._win
        if target_mode != STEAM or not pulled_games or win.paths is None or win._vdf_corrupt:
            self.lbl_status.setText(base_msg)
            win._refresh_shortcuts()
            self._load_plan()
            return

        def _queue_all() -> None:
            _queue_steam_batch(win, pulled_games)
            self.lbl_status.setText(base_msg + "\n" + tr("game_transfer.steam_pending_note"))
            win._refresh_shortcuts()
            self._load_plan()

        if is_gamescope_session():
            _queue_all()
            return

        need_close = False
        if is_steam_running():
            if not ask_yes_no(self, tr("sync_all.close_steam_batch_confirm", count=len(pulled_games))):
                _queue_all()
                return
            need_close = True

        paths = win.paths
        self._state.steam_applying = True
        self.btn_run.setEnabled(False)
        self.items_list.setEnabled(False)
        self.btn_select_all.setEnabled(False)
        self.btn_select_none.setEnabled(False)
        self.dest_box.setEnabled(False)
        self.btn_close.setEnabled(False)
        self.prog_bar.setRange(0, 0)
        self.prog_bar.show()
        self.lbl_status.setText(tr("game_transfer.status_applying_steam"))

        sw = SteamOpWorker(
            lambda: _switch_batch_to_steam(paths, pulled_games),
            need_steam_closed=need_close,
            restart_if_was_running=need_close,
        )
        win._track_worker(sw)
        sw.status.connect(lambda m: self.lbl_status.setText(m) if self._state.open else None)

        def _complete_ui(status_text: str) -> None:
            self._state.steam_applying = False
            if not _window_closing(win):
                win._refresh_shortcuts()
            if not self._state.open:
                return
            self.prog_bar.hide()
            self.dest_box.setEnabled(True)
            self.items_list.setEnabled(True)
            self.btn_select_all.setEnabled(True)
            self.btn_select_none.setEnabled(True)
            self.btn_close.setEnabled(True)
            self.lbl_status.setText(status_text)
            self._load_plan()

        def _sw_ok(res_list: object) -> None:
            failed = res_list if isinstance(res_list, list) else []
            if failed and not _window_closed(win):
                _queue_steam_batch(win, [g for g, _err in failed])
            warn = ("\n" + tr("steam.restart_failed")) if (need_close and sw.restart_failed) else ""
            if failed:
                err_lines = "\n".join(f"({err})" for _g, err in failed[:3])
                warn += f"\n{err_lines}\n" + tr("game_transfer.steam_pending_note")
            _complete_ui(base_msg + warn)

        def _sw_fail(err: str) -> None:
            if not _window_closed(win):
                _queue_steam_batch(win, pulled_games)
            _complete_ui(f"{base_msg}\n({err})\n" + tr("game_transfer.steam_pending_note"))

        sw.finished_ok.connect(_sw_ok)
        sw.failed.connect(_sw_fail)
        sw.start()

    def _emit_safe(self, sig: object, *args: object) -> None:
        if self._cancel_ev.is_set() or not self._state.open:
            return
        try:
            sig.emit(*args)  # type: ignore[attr-defined]
        except RuntimeError:
            pass

    def _run_sync(self) -> None:
        if self._state.running or self._state.steam_applying:
            return
        do_saves, to_send, to_pull = self._checked_items()
        if not (do_saves or to_send or to_pull):
            return
        target_lib = (
            self._state.libraries[self.cmb_lib.currentIndex()]
            if (to_pull and self._state.libraries)
            else None
        )
        target_mode = str(self.cmb_mode.currentData() or "standalone")

        self._cancel_ev.clear()
        self._pause_ev.clear()
        self.btn_pause.setChecked(False)
        self.btn_pause.hide()
        self._state.running = True
        self.dest_box.setEnabled(False)
        self.sending.hide()
        self.receiving.hide()
        self.btn_run.setEnabled(False)
        self.btn_select_all.setEnabled(False)
        self.btn_select_none.setEnabled(False)
        self.items_list.setEnabled(False)
        self.btn_apply_saves.hide()
        self.btn_close.setText(tr("install.btn_cancel"))
        self.prog_bar.setRange(0, 0)
        self.prog_bar.show()

        from .save_sync_dialog import collect_save_targets

        save_targets = (
            [
                SyncGameTarget(t.name, t.prefix_dir, t.game_dir, t.steam_appid, t.extra_dirs)
                for t in collect_save_targets(self._win)
            ]
            if do_saves
            else []
        )
        send_specs = [
            SendGameSpec(
                game=g,
                note=library_extras.game_note(self._win.settings, f"standalone:{g.game_dir}"),
                status_code=library_extras.game_status(self._win.settings, f"standalone:{g.game_dir}"),
                artwork_files=collect_game_artwork(
                    "standalone",
                    g.game_dir,
                    self._win.paths.grid_dir if self._win.paths else None,
                    f"standalone:{g.game_dir}",
                ),
            )
            for g in to_send
        ]
        callbacks = SyncAllCallbacks(
            on_status=lambda msg: self._emit_safe(self._bridge.status, msg),
            on_progress=lambda v, m: self._emit_safe(self._bridge.progress, v, m),
            on_pausable=lambda p: self._emit_safe(self._bridge.pausable, p),
            is_cancelled=self._cancel_ev.is_set,
            is_paused=self._pause_ev.is_set,
        )
        ops = self._ops()

        worker = SteamOpWorker(
            lambda: run_sync_all_batch(
                self._peer_id,
                send_specs,
                to_pull,
                target_lib,
                do_saves,
                save_targets,
                callbacks,
                ops,
            )
        )
        self._win._track_worker(worker)
        worker.finished_ok.connect(lambda res: self._on_sync_done(res, target_mode))
        worker.failed.connect(self._on_sync_failed)
        worker.start()

    def _on_sync_done(self, res: object, target_mode: str) -> None:
        self._state.running = False
        dialog_open = self._state.open
        pulled_games: list[StandaloneGame] = []
        if isinstance(res, SyncAllSummary):
            pulled_games = _finalize_sync_data(self._win, res, target_mode, dialog_open=dialog_open)
        if not dialog_open:
            return
        self.btn_pause.hide()
        self.btn_pause.setChecked(False)
        self.dest_box.setEnabled(True)
        self.btn_close.setText(tr("configure.btn_close"))
        self.items_list.setEnabled(True)
        self.btn_select_all.setEnabled(True)
        self.btn_select_none.setEnabled(True)
        self.prog_bar.setRange(0, 1000)
        self.prog_bar.setValue(1000)
        if not isinstance(res, SyncAllSummary):
            return
        saves_pushed = res.saves_result.pushed if res.saves_result else 0
        msg = tr(
            "sync_all.done_summary_applied",
            sent=res.games_sent,
            pulled=res.games_pulled,
            saves_pushed=saves_pushed,
            saves_applied=res.saves_applied,
        )
        if res.save_conflicts > 0:
            msg += "\n" + tr("sync_all.conflicts_note", count=res.save_conflicts)
            self.btn_apply_saves.setText(tr("sync_all.btn_resolve_conflicts", count=res.save_conflicts))
            self.btn_apply_saves.show()
        else:
            self.btn_apply_saves.hide()
        if res.errors:
            msg += "\n" + "\n".join(res.errors[:5])
        self._finish_batch_steam(pulled_games, target_mode, msg)

    def _on_sync_failed(self, err: str) -> None:
        self._state.running = False
        if not self._state.open:
            return
        self.btn_pause.hide()
        self.btn_pause.setChecked(False)
        self.dest_box.setEnabled(True)
        self.btn_close.setText(tr("configure.btn_close"))
        self.items_list.setEnabled(True)
        self.btn_select_all.setEnabled(True)
        self.btn_select_none.setEnabled(True)
        self.prog_bar.hide()
        self.lbl_status.setText(err)
        self._update_run_btn()

    def _on_close_or_cancel(self) -> None:
        if self._state.running:
            if not ask_yes_no(self, tr("game_transfer.cancel_confirm")):
                return
            self._cancel_ev.set()
            self.lbl_status.setText(tr("game_transfer.status_cancelling"))
        else:
            self.reject()

    def _open_apply_saves(self) -> None:
        from .save_sync_dialog import open_save_sync_dialog

        open_save_sync_dialog(self._win, folder_override=saves_dir() / "lan_sync_replica")

    def _on_finished(self, _code: int) -> None:
        self._state.open = False
        self._cancel_ev.set()


def open_sync_all_dialog(win: MainWindow, peer_id: str, *, parent: QWidget | None = None) -> None:
    """Compare games & saves with *peer_id* and sync selected items in one batch."""
    peer = list_trusted_peers().get(peer_id)
    if peer is None:
        return
    dlg = SyncAllDialog(win, peer_id, peer["device"], parent=parent)
    dlg.exec()
    dlg.deleteLater()
