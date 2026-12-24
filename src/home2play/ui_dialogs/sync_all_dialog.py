"""Unified 'Sync everything' dialog: compare and selectively sync games + saves with a paired peer."""

from __future__ import annotations

import threading
from dataclasses import dataclass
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
    GameTransferCancelled,
    GameTransferProgress,
    RemoteGameInfo,
    destination_space,
    fetch_remote_plan,
    plan_sync_all_games,
    pull_game_from_peer,
    quick_game_size,
    send_game_to_peer,
)
from ..lan_sync import LanSyncResult, list_trusted_peers, prepare_lan_replica, sync_with_peer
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
from .game_transfer_dialog import _apply_received_extras, _fmt_bytes, _fmt_speed_eta, _pause_button, _space_summary

if TYPE_CHECKING:
    from ..ui import MainWindow


@dataclass(frozen=True)
class _SyncAllSummary:
    games_sent: int
    games_pulled: int
    pulled_items: tuple[tuple[StandaloneGame, object], ...]
    saves_result: LanSyncResult | None
    errors: tuple[str, ...]
    saves_applied: int = 0
    save_conflicts: int = 0


class _SyncAllBridge(QWidget):
    status = Signal(str)
    progress = Signal(int, int)
    pausable = Signal(bool)


def open_sync_all_dialog(win: MainWindow, peer_id: str, *, parent: QWidget | None = None) -> None:
    """Compare games & saves with *peer_id* and sync selected items in one batch."""
    peer = list_trusted_peers().get(peer_id)
    if peer is None:
        return
    peer_name = peer["device"]

    dlg = QDialog(parent or _dialog_parent(win))
    dlg.setWindowTitle(tr("sync_all.title", device=peer_name))
    clamp_dialog_size(dlg, 680, 600, win)

    lay = QVBoxLayout(dlg)
    lay.setContentsMargins(16, 14, 16, 14)
    lay.setSpacing(10)

    intro = QLabel(tr("sync_all.intro", device=peer_name))
    intro.setWordWrap(True)
    lay.addWidget(intro)

    items_card, i_lay, i_top = section_card(tr("sync_all.card_items"))
    btn_select_all = QPushButton(tr("sync_all.btn_select_all"))
    btn_select_none = QPushButton(tr("sync_all.btn_select_none"))
    for b in (btn_select_all, btn_select_none):
        b.setAutoDefault(False)
        b.setEnabled(False)
        i_top.addWidget(b)

    items_list = QListWidget()
    items_list.setObjectName("sync_all_items")
    items_list.setWordWrap(True)
    items_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    items_list.setMinimumHeight(180)
    i_lay.addWidget(items_list, 1)

    lbl_summary = note_label(tr("sync_all.comparing", device=peer_name))
    i_lay.addWidget(lbl_summary)
    meters_row = QHBoxLayout()
    meters_row.setContentsMargins(0, 0, 0, 0)
    meters_row.setSpacing(12)
    sending, receiving = CapacityMeter(), CapacityMeter()
    for meter in (sending, receiving):
        meter.hide()
        meter.setToolTip(tr("storage.plan_tip"))
        meters_row.addWidget(meter, 1)
    i_lay.addLayout(meters_row)
    remote_space = DestinationSpace()
    send_sizes: dict[str, int | None] = {}

    # Destination options (only shown when there are remote games available to pull)
    dest_box = QWidget()
    dest_row = QHBoxLayout(dest_box)
    dest_row.setContentsMargins(0, 4, 0, 0)
    dest_row.setSpacing(8)
    cmb_lib = QComboBox()
    cmb_mode = QComboBox()
    if not win.mode_env.steamos:
        cmb_mode.addItem(tr("mode.standalone"), "standalone")
    if win.paths is not None and not win._vdf_corrupt:
        cmb_mode.addItem(tr("mode.steam"), STEAM)
    default_mode = win.mode_env.default_mode
    if (idx := cmb_mode.findData(default_mode)) >= 0:
        cmb_mode.setCurrentIndex(idx)
    dest_row.addWidget(QLabel(tr("game_transfer.target_library")))
    dest_row.addWidget(cmb_lib, 1)
    dest_row.addWidget(QLabel(tr("game_transfer.target_mode")))
    dest_row.addWidget(cmb_mode)
    dest_box.hide()
    i_lay.addWidget(dest_box)
    lay.addWidget(items_card, 1)

    prog_bar = QProgressBar()
    prog_bar.setRange(0, 0)
    prog_bar.hide()
    lay.addWidget(prog_bar)

    lbl_status = note_label("")
    lbl_status.setTextFormat(Qt.TextFormat.PlainText)
    lay.addWidget(lbl_status)

    foot = QHBoxLayout()
    btn_apply_saves = QPushButton(tr("lan_sync.btn_apply_received"))
    btn_apply_saves.setAutoDefault(False)
    btn_apply_saves.hide()
    foot.addWidget(btn_apply_saves)
    foot.addStretch(1)
    btn_pause = _pause_button()
    foot.addWidget(btn_pause)
    btn_run = QPushButton(tr("sync_all.btn_sync_selected"))
    btn_run.setObjectName("primaryBtn")
    btn_run.setEnabled(False)
    btn_close = QPushButton(tr("configure.btn_close"))
    btn_close.setAutoDefault(False)
    foot.addWidget(btn_run)
    foot.addWidget(btn_close)
    lay.addLayout(foot)

    bridge = _SyncAllBridge(dlg)
    cancel_ev = threading.Event()
    pause_ev = threading.Event()
    btn_pause.toggled.connect(lambda checked: pause_ev.set() if checked else pause_ev.clear())
    state = {"open": True, "running": False, "loaded": False}
    libraries_list: list[Library] = []
    send_map: dict[str, StandaloneGame] = {}
    pull_map: dict[str, RemoteGameInfo] = {}

    def _populate_libraries() -> None:
        libraries_list.clear()
        cmb_lib.clear()
        libs = [lib for lib in discover_libraries() if lib.available]
        if not libs:
            libs = [ensure_library(internal_library_root(), internal=True)]
        for lib in libs:
            libraries_list.append(lib)
            cmb_lib.addItem(library_space(lib), lib.id)

    def _set_all_checked(checked: bool) -> None:
        val = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        with QSignalBlocker(items_list):
            for i in range(items_list.count()):
                item = items_list.item(i)
                if item.flags() & Qt.ItemFlag.ItemIsUserCheckable:
                    item.setCheckState(val)
        _update_run_btn()

    def _checked_items() -> tuple[bool, list[StandaloneGame], list[RemoteGameInfo]]:
        do_saves = False
        to_send: list[StandaloneGame] = []
        to_pull: list[RemoteGameInfo] = []
        for i in range(items_list.count()):
            item = items_list.item(i)
            if item.checkState() != Qt.CheckState.Checked:
                continue
            tag = item.data(Qt.ItemDataRole.UserRole)
            if tag == ("saves",):
                do_saves = True
            elif isinstance(tag, tuple) and len(tag) == 2:
                kind, uid = tag
                if kind == "send" and uid in send_map:
                    to_send.append(send_map[uid])
                elif kind == "pull" and uid in pull_map:
                    to_pull.append(pull_map[uid])
        return do_saves, to_send, to_pull

    def _update_run_btn() -> None:
        if state["running"] or not state["loaded"]:
            btn_run.setEnabled(False)
            return
        do_saves, to_send, to_pull = _checked_items()
        btn_run.setEnabled(do_saves or bool(to_send) or bool(to_pull))
        dest_box.setVisible(bool(to_pull))
        sending.setVisible(bool(to_send))
        receiving.setVisible(bool(to_pull) and cmb_lib.currentIndex() >= 0)
        if to_send:
            _space_summary(peer_name, remote_space, [send_sizes[g.uid] for g in to_send], sending)
        if to_pull and cmb_lib.currentIndex() >= 0:
            lib = libraries_list[cmb_lib.currentIndex()]
            _space_summary(tr("storage.local"), destination_space(lib), [g.total_bytes for g in to_pull], receiving)

    cmb_lib.currentIndexChanged.connect(_update_run_btn)

    btn_select_all.clicked.connect(lambda: _set_all_checked(True))
    btn_select_none.clicked.connect(lambda: _set_all_checked(False))
    items_list.itemChanged.connect(lambda _item: _update_run_btn())

    def _on_status(msg: str) -> None:
        if state["open"]:
            lbl_status.setText(msg)

    def _on_progress(val: int, maximum: int) -> None:
        if state["open"]:
            prog_bar.show()
            prog_bar.setRange(0, maximum)
            if maximum > 0:
                prog_bar.setValue(min(maximum, val))

    def _on_pausable(can_pause: bool) -> None:
        if state["open"]:
            btn_pause.setVisible(can_pause and state["running"])

    bridge.status.connect(_on_status, Qt.ConnectionType.QueuedConnection)
    bridge.progress.connect(_on_progress, Qt.ConnectionType.QueuedConnection)
    bridge.pausable.connect(_on_pausable, Qt.ConnectionType.QueuedConnection)

    def _set_retain_hidden(widget: QWidget, retain: bool) -> None:
        policy = widget.sizePolicy()
        policy.setRetainSizeWhenHidden(retain)
        widget.setSizePolicy(policy)

    def _load_plan() -> None:
        state["loaded"] = False
        for w_opt in (sending, receiving, dest_box):
            _set_retain_hidden(w_opt, False)
            w_opt.hide()
        btn_run.setEnabled(False)
        prog_bar.setRange(0, 0)
        prog_bar.show()

        def _fetch() -> tuple[list[tuple[StandaloneGame, int | None]], list[RemoteGameInfo], bool, DestinationSpace]:
            local_games = list_standalone_games()
            remote_games, supports_saves, space = fetch_remote_plan(peer_id)
            to_send, to_pull = plan_sync_all_games(local_games, remote_games)
            sized_send: list[tuple[StandaloneGame, int | None]] = []
            for g in to_send:
                try:
                    _, sz = quick_game_size(g)
                except Exception:
                    sz = None
                sized_send.append((g, sz))
            return sized_send, to_pull, supports_saves, space

        w = SteamOpWorker(_fetch, read_only=True)
        win._track_worker(w)

        def _ok(res: object) -> None:
            if not state["open"] or not isinstance(res, tuple):
                return
            nonlocal remote_space
            sized_send, to_pull, supports_saves, remote_space = res
            send_sizes.clear()
            prog_bar.hide()
            items_list.clear()
            send_map.clear()
            pull_map.clear()
            if supports_saves:
                it = QListWidgetItem(tr("sync_all.item_saves"))
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Checked)
                it.setData(Qt.ItemDataRole.UserRole, ("saves",))
                items_list.addItem(it)
            for game, sz in sized_send:
                send_map[game.uid] = game
                send_sizes[game.uid] = sz
                size = _fmt_bytes(sz) if sz is not None else tr("storage.unknown_size")
                it = QListWidgetItem(tr("sync_all.item_send", name=game.name, size=size, device=peer_name))
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Checked)
                it.setData(Qt.ItemDataRole.UserRole, ("send", game.uid))
                items_list.addItem(it)
            for rg in to_pull:
                pull_map[rg.uid] = rg
                it = QListWidgetItem(
                    tr("sync_all.item_pull", name=rg.name, size=_fmt_bytes(rg.total_bytes), device=peer_name)
                )
                it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                it.setCheckState(Qt.CheckState.Checked)
                it.setData(Qt.ItemDataRole.UserRole, ("pull", rg.uid))
                items_list.addItem(it)

            if not items_list.count():
                lbl_summary.setText(tr("sync_all.nothing_to_sync", device=peer_name))
            else:
                lbl_summary.setText(
                    tr("sync_all.plan_summary", send=len(sized_send), pull=len(to_pull))
                )
            _populate_libraries()
            # Reserve space for widgets that belong to this plan so toggling checkboxes
            # never shifts or resizes the games list.
            _set_retain_hidden(sending, bool(sized_send))
            _set_retain_hidden(receiving, bool(to_pull))
            _set_retain_hidden(dest_box, bool(to_pull))
            state["loaded"] = True
            btn_select_all.setEnabled(items_list.count() > 0)
            btn_select_none.setEnabled(items_list.count() > 0)
            _update_run_btn()

        def _fail(err: str) -> None:
            if not state["open"]:
                return
            prog_bar.hide()
            lbl_summary.setText(err)

        w.finished_ok.connect(_ok)
        w.failed.connect(_fail)
        w.start()

    def _finish_batch_steam(pulled_games: list[StandaloneGame], target_mode: str, base_msg: str) -> None:
        if target_mode != STEAM or not pulled_games or win.paths is None or win._vdf_corrupt:
            lbl_status.setText(base_msg)
            win._refresh_shortcuts()
            return

        def _queue_all() -> None:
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
            lbl_status.setText(base_msg + "\n" + tr("game_transfer.steam_pending_note"))
            win._refresh_shortcuts()

        if is_gamescope_session():
            _queue_all()
            return
        if is_steam_running():
            if not ask_yes_no(dlg, tr("sync_all.close_steam_batch_confirm", count=len(pulled_games))):
                _queue_all()
                return
            paths = win.paths
            btn_close.setEnabled(False)
            prog_bar.setRange(0, 0)
            prog_bar.show()
            lbl_status.setText(tr("game_transfer.status_applying_steam"))

            def _switch_all() -> object:
                from ..mode_switch import switch_to_steam

                for g in pulled_games:
                    switch_to_steam(paths, g)
                return True

            sw = SteamOpWorker(_switch_all, need_steam_closed=True, restart_if_was_running=True)
            win._track_worker(sw)
            sw.status.connect(lambda m: lbl_status.setText(m) if state["open"] else None)

            def _sw_ok(_r: object) -> None:
                if not state["open"]:
                    return
                prog_bar.hide()
                btn_close.setEnabled(True)
                warn = ("\n" + tr("steam.restart_failed")) if sw.restart_failed else ""
                lbl_status.setText(base_msg + warn)
                win._refresh_shortcuts()

            def _sw_fail(err: str) -> None:
                if not state["open"]:
                    return
                prog_bar.hide()
                btn_close.setEnabled(True)
                lbl_status.setText(f"{base_msg}\n({err})")
                win._refresh_shortcuts()

            sw.finished_ok.connect(_sw_ok)
            sw.failed.connect(_sw_fail)
            sw.start()
            return
        try:
            from ..mode_switch import switch_to_steam

            for g in pulled_games:
                switch_to_steam(win.paths, g)
            lbl_status.setText(base_msg)
        except Exception as exc:
            lbl_status.setText(f"{base_msg}\n({exc})")
        win._refresh_shortcuts()

    def _run_sync() -> None:
        if state["running"]:
            return
        do_saves, to_send, to_pull = _checked_items()
        if not (do_saves or to_send or to_pull):
            return
        target_lib = libraries_list[cmb_lib.currentIndex()] if (to_pull and libraries_list) else None
        target_mode = str(cmb_mode.currentData() or "standalone")

        cancel_ev.clear()
        pause_ev.clear()
        btn_pause.setChecked(False)
        btn_pause.hide()
        state["running"] = True
        dest_box.setEnabled(False)
        sending.hide()
        receiving.hide()
        btn_run.setEnabled(False)
        btn_select_all.setEnabled(False)
        btn_select_none.setEnabled(False)
        items_list.setEnabled(False)
        btn_apply_saves.hide()
        btn_close.setText(tr("install.btn_cancel"))
        prog_bar.setRange(0, 0)
        prog_bar.show()

        # Collect save targets on the UI thread before starting the worker.
        from .save_sync_dialog import collect_save_targets

        save_targets = [
            SyncGameTarget(t.name, t.prefix_dir, t.game_dir, t.steam_appid, t.extra_dirs)
            for t in collect_save_targets(win)
        ] if do_saves else []

        send_meta = [
            (
                g,
                library_extras.game_note(win.settings, f"standalone:{g.game_dir}"),
                library_extras.game_status(win.settings, f"standalone:{g.game_dir}"),
                collect_game_artwork(
                    "standalone", g.game_dir, win.paths.grid_dir if win.paths else None, f"standalone:{g.game_dir}",
                ),
            )
            for g in to_send
        ]

        def _job() -> _SyncAllSummary:
            sent_count = 0
            pulled_items: list[tuple[StandaloneGame, object]] = []
            errors: list[str] = []

            def _emit_safe(sig: object, *args: object) -> None:
                if cancel_ev.is_set() or not state["open"]:
                    return
                try:
                    sig.emit(*args)  # type: ignore[attr-defined]
                except RuntimeError:
                    pass

            def _emit_game_prog(prefix: str, p: GameTransferProgress) -> None:
                _emit_safe(
                    bridge.pausable,
                    p.pausable and p.phase in ("transferring", "remote_pause", "low_battery_pause"),
                )
                if p.phase == "reconnecting":
                    _emit_safe(bridge.progress, 0, 0)
                    _emit_safe(bridge.status, tr("game_transfer.reconnecting"))
                    return
                if p.phase == "remote_pause":
                    _emit_safe(bridge.status, tr("game_transfer.remote_pause"))
                    return
                if p.phase == "low_battery_pause":
                    _emit_safe(bridge.status, tr("game_transfer.low_battery_pause"))
                    return
                if p.phase == "transferring" and p.bytes_total > 0:
                    pct = int(1000 * p.bytes_done / p.bytes_total)
                    _emit_safe(bridge.progress, pct, 1000)
                    extra = _fmt_speed_eta(p)
                    fname = p.current_file.rsplit("/", 1)[-1] if p.current_file else ""
                    line = (
                        f"{prefix}: {_fmt_bytes(p.bytes_done)} / {_fmt_bytes(p.bytes_total)}"
                        + (f" ({p.files_done}/{p.files_total})" if p.files_total else "")
                        + (f" · {extra}" if extra else "")
                    )
                    if fname:
                        line += f"\n{fname}"
                    _emit_safe(bridge.status, line)
                elif p.phase == "waiting_approval":
                    _emit_safe(bridge.progress, 0, 0)
                    _emit_safe(bridge.status, tr("sync_all.status_waiting_approval", prefix=prefix))
                elif p.phase == "hashing":
                    _emit_safe(bridge.progress, 0, 0)
                    _emit_safe(bridge.status, tr("sync_all.status_hashing", prefix=prefix))
                elif p.phase == "committing":
                    _emit_safe(bridge.progress, 0, 0)
                    _emit_safe(bridge.status, tr("sync_all.status_committing", prefix=prefix))
                else:
                    _emit_safe(bridge.progress, 0, 0)
                    _emit_safe(bridge.status, f"{prefix}…")

            def _make_prog_cb(prefix: str):
                return lambda p: _emit_game_prog(prefix, p)

            for game, note, status_code, art_files in send_meta:
                if cancel_ev.is_set():
                    break
                try:
                    send_game_to_peer(
                        peer_id,
                        game,
                        note=note,
                        status_code=status_code,
                        cover_file=art_files.get("p"),
                        artwork_files=art_files,
                        cancelled=cancel_ev.is_set,
                        paused=pause_ev.is_set,
                        on_progress=_make_prog_cb(tr("sync_all.sending_game", name=game.name)),
                    )
                    sent_count += 1
                except GameTransferCancelled:
                    break
                except Exception as exc:
                    errors.append(f"{game.name}: {exc}")

            if target_lib is not None and not cancel_ev.is_set():
                for rg in to_pull:
                    if cancel_ev.is_set():
                        break
                    try:
                        installed, offer, _res = pull_game_from_peer(
                            peer_id,
                            rg,
                            target_lib,
                            cancelled=cancel_ev.is_set,
                            paused=pause_ev.is_set,
                            on_progress=_make_prog_cb(tr("sync_all.pulling_game", name=rg.name)),
                        )
                        pulled_items.append((installed, offer))
                        if do_saves:
                            save_targets.append(
                                SyncGameTarget(
                                    installed.name,
                                    installed.prefix_dir,
                                    installed.game_dir,
                                    installed.steam_appid,
                                )
                            )
                    except GameTransferCancelled:
                        break
                    except Exception as exc:
                        errors.append(f"{rg.name}: {exc}")

            saves_res: LanSyncResult | None = None
            saves_applied = 0
            save_conflicts = 0
            if do_saves and not cancel_ev.is_set():
                _emit_safe(bridge.progress, 0, 0)
                _emit_safe(bridge.status, tr("sync_all.syncing_saves"))
                try:
                    replica_dir = saves_dir() / "lan_sync_replica"
                    prepare_lan_replica(save_targets, replica_dir)
                    saves_res = sync_with_peer(peer_id, replica_dir)
                    auto_res = apply_lan_saves_auto(save_targets, replica_dir)
                    saves_applied = len(auto_res.applied)
                    save_conflicts = len(auto_res.conflicts)
                    errors.extend(auto_res.errors)
                except Exception as exc:
                    errors.append(f"Saves: {exc}")

            return _SyncAllSummary(
                games_sent=sent_count,
                games_pulled=len(pulled_items),
                pulled_items=tuple(pulled_items),
                saves_result=saves_res,
                errors=tuple(errors),
                saves_applied=saves_applied,
                save_conflicts=save_conflicts,
            )

        worker = SteamOpWorker(_job)
        win._track_worker(worker)

        def _done(res: object) -> None:
            state["running"] = False
            if not state["open"]:
                return
            btn_pause.hide()
            btn_pause.setChecked(False)
            dest_box.setEnabled(True)
            btn_close.setText(tr("configure.btn_close"))
            items_list.setEnabled(True)
            btn_select_all.setEnabled(True)
            btn_select_none.setEnabled(True)
            prog_bar.setRange(0, 1000)
            prog_bar.setValue(1000)
            if not isinstance(res, _SyncAllSummary):
                return
            pulled_games: list[StandaloneGame] = []
            for installed, offer in res.pulled_items:
                _apply_received_extras(win, installed, offer)  # type: ignore[arg-type]
                pulled_games.append(installed)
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
                btn_apply_saves.setText(tr("sync_all.btn_resolve_conflicts", count=res.save_conflicts))
                btn_apply_saves.show()
            else:
                btn_apply_saves.hide()
            if res.saves_applied > 0 and hasattr(win, "saves_list"):
                from .save_sync_dialog import refresh_saves_page

                refresh_saves_page(win, after_play=False, scan_sources=False)
            if res.errors:
                msg += "\n" + "\n".join(res.errors[:5])
            _finish_batch_steam(pulled_games, target_mode, msg)
            _load_plan()

        def _fail(err: str) -> None:
            state["running"] = False
            if not state["open"]:
                return
            btn_pause.hide()
            btn_pause.setChecked(False)
            dest_box.setEnabled(True)
            btn_close.setText(tr("configure.btn_close"))
            items_list.setEnabled(True)
            btn_select_all.setEnabled(True)
            btn_select_none.setEnabled(True)
            prog_bar.hide()
            lbl_status.setText(err)
            _update_run_btn()

        worker.finished_ok.connect(_done)
        worker.failed.connect(_fail)
        worker.start()

    def _on_close_or_cancel() -> None:
        if state["running"]:
            if not ask_yes_no(dlg, tr("game_transfer.cancel_confirm")):
                return
            cancel_ev.set()
            lbl_status.setText(tr("game_transfer.status_cancelling"))
        else:
            dlg.reject()

    def _open_apply_saves() -> None:
        from .save_sync_dialog import open_save_sync_dialog

        open_save_sync_dialog(win, folder_override=saves_dir() / "lan_sync_replica")

    btn_run.clicked.connect(_run_sync)
    btn_close.clicked.connect(_on_close_or_cancel)
    btn_apply_saves.clicked.connect(_open_apply_saves)

    def _on_finished(_code: int) -> None:
        state["open"] = False
        cancel_ev.set()

    dlg.finished.connect(_on_finished)
    QTimer.singleShot(0, dlg, _load_plan)
    dlg.exec()
    dlg.deleteLater()
