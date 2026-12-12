"""'Move to another disk' flow: pick a library, review the plan, then move (relocate.py)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QInputDialog, QProgressDialog

from .. import __app_name__
from .. import relocate as rl
from ..i18n import tr
from ..library import Library
from ..play_monitor import LOADING, RUNNING
from ..standalone import StandaloneGame
from ..ui_cards import PlainMessageBox, _dialog_parent, _is_wine_game_running, ask_yes_no, format_size_bytes
from ..ui_workers import SteamOpWorker

if TYPE_CHECKING:
    from ..ui import MainWindow

_NOTES: dict[str, Callable[[], str]] = {
    rl.W_PREFIX_STAYS: lambda: tr("relocate.warn_prefix_stays"),
    rl.W_STEAM_SHORTCUT: lambda: tr("relocate.warn_steam_shortcut"),
    rl.B_MISSING_UID: lambda: tr("relocate.block_missing_uid"),
    rl.B_UNAVAILABLE: lambda: tr("relocate.block_unavailable"),
    rl.B_SAME_LIBRARY: lambda: tr("relocate.block_same_library"),
    rl.B_SYMLINK: lambda: tr("relocate.block_symlink"),
    rl.B_PROTECTED: lambda: tr("relocate.block_protected"),
    rl.B_SHARED_PREFIX: lambda: tr("relocate.block_shared_prefix"),
    rl.B_NO_SPACE: lambda: tr("relocate.block_no_space"),
}


def _library_label(lib: Library) -> str:
    kind = tr("relocate.internal") if lib.internal else (lib.fs_type or "?")
    return f"{lib.label} ({kind}) - {lib.root.parent}"


def plan_summary(plan: rl.RelocatePlan) -> str:
    """Human-readable text for the confirmation (sizes, space, warnings and blockers)."""
    lines = [tr("relocate.confirm", name=plan.game.name, target=plan.target.label)]
    lines.append(tr("relocate.line_game", size=format_size_bytes(plan.game_bytes)))
    if plan.new_prefix_dir is not None:
        lines.append(tr("relocate.line_prefix", size=format_size_bytes(plan.prefix_bytes)))
    if plan.new_cache_dir is not None:
        lines.append(tr("relocate.line_cache", size=format_size_bytes(plan.cache_bytes)))
    if plan.cross_device_bytes:
        lines.append(
            tr(
                "relocate.line_copy",
                size=format_size_bytes(plan.cross_device_bytes),
                free=format_size_bytes(plan.free_bytes),
            )
        )
    else:
        lines.append(tr("relocate.line_rename"))
    for code in (*plan.blockers, *plan.warnings):
        note = _NOTES.get(code)
        lines.append("- " + (note() if note is not None else tr("relocate.unknown", code=code)))
    return "\n".join(lines)


class _RelocateProgress(QObject):
    progress = Signal(int)


def move_game_to_disk(win: MainWindow, sa: StandaloneGame) -> None:
    """Choose a target library, plan in the background, confirm, then move in the background."""
    if win._steam_busy:
        return

    def _game_running() -> bool:
        return win._play.state(win._play_key("standalone", sa)) in (LOADING, RUNNING) or _is_wine_game_running()

    if _game_running():
        PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("cleanup.wine_running"))
        return

    def _fail(err: str) -> None:
        win._end_busy()
        win.status_label.setText(tr("status.ready"))
        if not win._closing_pending:
            PlainMessageBox.critical(_dialog_parent(win), __app_name__, err)

    win._begin_busy()
    win.status_label.setText(tr("relocate.planning", name=sa.name))
    lister = SteamOpWorker(lambda: rl.target_libraries(sa))
    win._track_worker(lister)

    def _on_libs(res: object) -> None:
        win.status_label.setText(tr("status.ready"))
        libs = [lib for lib in res if isinstance(lib, Library)] if isinstance(res, list) else []
        if win._closing_pending:
            win._end_busy()
            return
        if not libs:
            win._end_busy()
            PlainMessageBox.information(_dialog_parent(win), __app_name__, tr("relocate.no_target"))
            return
        labels = [_library_label(lib) for lib in libs]
        choice, ok = QInputDialog.getItem(
            _dialog_parent(win), __app_name__, tr("relocate.pick_target", name=sa.name), labels, 0, False
        )
        if not ok or not choice:
            win._end_busy()
            return
        _plan(libs[labels.index(choice)])

    def _plan(target: Library) -> None:
        win.status_label.setText(tr("relocate.planning", name=sa.name))
        planner = SteamOpWorker(lambda: rl.plan_relocation(sa, target))
        win._track_worker(planner)

        def _on_planned(res: object) -> None:
            win.status_label.setText(tr("status.ready"))
            if win._closing_pending or not isinstance(res, rl.RelocatePlan):
                win._end_busy()
                return
            if not res.can_run:
                win._end_busy()
                PlainMessageBox.warning(_dialog_parent(win), __app_name__, plan_summary(res))
                return
            if ask_yes_no(_dialog_parent(win), plan_summary(res)):
                _run(res)
            else:
                win._end_busy()

        planner.finished_ok.connect(_on_planned)
        planner.failed.connect(_fail)
        planner.start()

    def _run(plan: rl.RelocatePlan) -> None:
        if _game_running():
            win._end_busy()
            PlainMessageBox.warning(_dialog_parent(win), __app_name__, tr("cleanup.wine_running"))
            return
        win.status_label.setText(tr("relocate.running", name=sa.name))
        snap = win._make_pre_snapshot_fn(force=True, game=sa)
        steps_total = (
            1  # snapshot
            + 1  # game
            + (1 if plan.new_prefix_dir is not None else 0)
            + (1 if plan.new_cache_dir is not None and sa.cache_dir is not None else 0)
            + 1  # integration
        )
        use_bytes = plan.cross_device_bytes > 0
        prog_max = 100 if use_bytes else steps_total
        prog_dlg = QProgressDialog(
            tr("relocate.running", name=sa.name),
            tr("install.btn_cancel"),
            0,
            prog_max,
            _dialog_parent(win),
        )
        prog_dlg.setWindowTitle(__app_name__)
        prog_dlg.setWindowModality(Qt.WindowModality.WindowModal)
        prog_dlg.setAutoClose(False)
        prog_dlg.setAutoReset(False)
        prog_dlg.setValue(0)
        prog_dlg.show()

        relay = _RelocateProgress(prog_dlg)
        relay.progress.connect(prog_dlg.setValue)

        step_count = 0
        last_pct = -1

        def _on_step(_step_name: str) -> None:
            nonlocal step_count
            if not use_bytes:
                step_count += 1
                relay.progress.emit(min(prog_max, step_count))

        def _on_bytes(copied: int, total: int) -> None:
            nonlocal last_pct
            if total > 0:
                pct = min(100, int(copied * 100 / total))
                if pct != last_pct:
                    last_pct = pct
                    relay.progress.emit(pct)

        def _job() -> object:
            if _is_wine_game_running():
                raise RuntimeError(tr("cleanup.wine_running"))
            try:
                return rl.relocate_game(
                    plan,
                    progress=_on_step,
                    snapshot_fn=snap,
                    byte_progress=_on_bytes if use_bytes else None,
                    cancel_cb=worker.is_cancelled,
                )
            except rl.RelocateError as exc:
                return exc

        worker = SteamOpWorker(_job, op_name=tr("relocate.running", name=sa.name))
        prog_dlg.canceled.connect(worker.cancel)
        win._track_worker(worker)

        def _close_prog() -> None:
            prog_dlg.close()
            prog_dlg.deleteLater()

        def _done(res: object) -> None:
            _close_prog()
            refreshes_left = 2

            def _refreshed() -> None:
                nonlocal refreshes_left
                refreshes_left -= 1
                if refreshes_left == 0:
                    win._end_busy()

            win._refresh_games(on_done=_refreshed)
            win._refresh_shortcuts(on_done=_refreshed)
            if isinstance(res, rl.RelocateCancelledError) and res.rolled_back:
                msg = tr("install.cancelled")
                win.status_label.setText(msg)
                if not win._closing_pending:
                    win.notify(msg, "info")
                return
            if isinstance(res, rl.RelocateError):
                problems = "\n".join(res.problems)
                if res.rolled_back:
                    msg = tr("relocate.failed_rolled_back", name=sa.name, err=str(res))
                else:
                    msg = tr("relocate.failed_partial", name=sa.name, err=str(res), problems=problems)
                win.status_label.setText(msg.splitlines()[0])
                if not win._closing_pending:
                    PlainMessageBox.critical(_dialog_parent(win), __app_name__, msg)
                return
            msg = tr("relocate.done", name=sa.name, target=plan.target.label)
            win.status_label.setText(msg)
            if not win._closing_pending:
                PlainMessageBox.information(_dialog_parent(win), __app_name__, msg)

        def _run_fail(err: str) -> None:
            _close_prog()
            _fail(err)

        worker.finished_ok.connect(_done)
        worker.failed.connect(_run_fail)
        worker.start()

    lister.finished_ok.connect(_on_libs)
    lister.failed.connect(_fail)
    lister.start()
