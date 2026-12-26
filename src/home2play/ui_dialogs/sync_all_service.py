"""Non-Qt orchestration service for the 'Sync everything' dialog."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..app_paths import saves_dir
from ..i18n import tr
from ..lan_game_transfer import (
    DestinationSpace,
    GameTransferCancelled,
    GameTransferProgress,
    RemoteGameInfo,
    fetch_remote_plan,
    plan_sync_all_games,
    pull_game_from_peer,
    quick_game_size,
    send_game_to_peer,
)
from ..lan_sync import LanSyncResult, prepare_lan_replica, sync_with_peer
from ..library import Library
from ..save_sync import SyncGameTarget, apply_lan_saves_auto
from ..standalone import StandaloneGame, list_standalone_games
from .game_transfer_service import fmt_bytes as _fmt_bytes
from .game_transfer_service import fmt_speed_eta as _fmt_speed_eta


@dataclass(frozen=True)
class SyncAllPlan:
    sized_send: tuple[tuple[StandaloneGame, int | None], ...]
    to_pull: tuple[RemoteGameInfo, ...]
    supports_saves: bool
    remote_space: DestinationSpace


@dataclass(frozen=True)
class SendGameSpec:
    game: StandaloneGame
    note: str
    status_code: str
    artwork_files: dict[str, Path]


@dataclass(frozen=True)
class SyncAllSummary:
    games_sent: int
    games_pulled: int
    pulled_items: tuple[tuple[StandaloneGame, object], ...]
    saves_result: LanSyncResult | None
    errors: tuple[str, ...]
    saves_applied: int = 0
    save_conflicts: int = 0


@dataclass(frozen=True)
class SyncAllOps:
    """Injectable I/O operations for testing and facade monkeypatch compatibility."""

    list_standalone_games: Callable[[], list[StandaloneGame]] = list_standalone_games
    fetch_remote_plan: Callable[[str], tuple[list[RemoteGameInfo], bool, DestinationSpace]] = fetch_remote_plan
    plan_sync_all_games: Callable[
        [list[StandaloneGame], list[RemoteGameInfo]], tuple[list[StandaloneGame], list[RemoteGameInfo]]
    ] = plan_sync_all_games
    quick_game_size: Callable[[StandaloneGame], tuple[int, int]] = quick_game_size
    send_game_to_peer: Callable[..., object] = send_game_to_peer
    pull_game_from_peer: Callable[..., tuple[StandaloneGame, object, object]] = pull_game_from_peer
    saves_dir: Callable[[], Path] = saves_dir
    prepare_lan_replica: Callable[[list[SyncGameTarget], Path], object] = prepare_lan_replica
    sync_with_peer: Callable[[str, Path], LanSyncResult] = sync_with_peer
    apply_lan_saves_auto: Callable[[list[SyncGameTarget], Path], object] = apply_lan_saves_auto


@dataclass(frozen=True)
class SyncAllCallbacks:
    on_status: Callable[[str], None]
    on_progress: Callable[[int, int], None]
    on_pausable: Callable[[bool], None]
    is_cancelled: Callable[[], bool] = field(default=lambda: False)
    is_paused: Callable[[], bool] = field(default=lambda: False)


def format_game_progress(
    prefix: str, p: GameTransferProgress
) -> tuple[bool, tuple[int, int] | None, str]:
    """Translate a GameTransferProgress snapshot into (pausable, (val, max) | None, status)."""
    can_pause = p.pausable and p.phase in ("transferring", "remote_pause", "low_battery_pause")
    if p.phase == "reconnecting":
        return can_pause, (0, 0), tr("game_transfer.reconnecting")
    if p.phase == "remote_pause":
        return can_pause, None, tr("game_transfer.remote_pause")
    if p.phase == "low_battery_pause":
        return can_pause, None, tr("game_transfer.low_battery_pause")
    if p.phase == "transferring" and p.bytes_total > 0:
        pct = int(1000 * p.bytes_done / p.bytes_total)
        extra = _fmt_speed_eta(p)
        fname = p.current_file.rsplit("/", 1)[-1] if p.current_file else ""
        line = (
            f"{prefix}: {_fmt_bytes(p.bytes_done)} / {_fmt_bytes(p.bytes_total)}"
            + (f" ({p.files_done}/{p.files_total})" if p.files_total else "")
            + (f" · {extra}" if extra else "")
        )
        if fname:
            line += f"\n{fname}"
        return can_pause, (pct, 1000), line
    if p.phase == "waiting_approval":
        return can_pause, (0, 0), tr("sync_all.status_waiting_approval", prefix=prefix)
    if p.phase == "hashing":
        return can_pause, (0, 0), tr("sync_all.status_hashing", prefix=prefix)
    if p.phase == "committing":
        return can_pause, (0, 0), tr("sync_all.status_committing", prefix=prefix)
    return can_pause, (0, 0), f"{prefix}…"


def load_sync_all_plan(peer_id: str, ops: SyncAllOps | None = None) -> SyncAllPlan:
    """Compare local and remote games and measure sizes for outgoing candidates."""
    io = ops or SyncAllOps()
    local_games = io.list_standalone_games()
    remote_games, supports_saves, space = io.fetch_remote_plan(peer_id)
    to_send, to_pull = io.plan_sync_all_games(local_games, remote_games)
    sized_send: list[tuple[StandaloneGame, int | None]] = []
    for g in to_send:
        try:
            _, sz = io.quick_game_size(g)
        except Exception:
            sz = None
        sized_send.append((g, sz))
    return SyncAllPlan(
        sized_send=tuple(sized_send),
        to_pull=tuple(to_pull),
        supports_saves=supports_saves,
        remote_space=space,
    )


def run_sync_all_batch(
    peer_id: str,
    send_specs: list[SendGameSpec],
    to_pull: list[RemoteGameInfo],
    target_lib: Library | None,
    do_saves: bool,
    save_targets: list[SyncGameTarget],
    callbacks: SyncAllCallbacks,
    ops: SyncAllOps | None = None,
) -> SyncAllSummary:
    """Execute the selected push, pull, and save-sync queue on a background thread."""
    io = ops or SyncAllOps()
    sent_count = 0
    pulled_items: list[tuple[StandaloneGame, object]] = []
    errors: list[str] = []
    targets = list(save_targets)

    def _emit_game_prog(prefix: str, p: GameTransferProgress) -> None:
        can_pause, prog, status = format_game_progress(prefix, p)
        callbacks.on_pausable(can_pause)
        if prog is not None:
            callbacks.on_progress(prog[0], prog[1])
        callbacks.on_status(status)

    def _make_prog_cb(prefix: str) -> Callable[[GameTransferProgress], None]:
        return lambda p: _emit_game_prog(prefix, p)

    for spec in send_specs:
        if callbacks.is_cancelled():
            break
        try:
            io.send_game_to_peer(
                peer_id,
                spec.game,
                note=spec.note,
                status_code=spec.status_code,
                cover_file=spec.artwork_files.get("p"),
                artwork_files=spec.artwork_files,
                cancelled=callbacks.is_cancelled,
                paused=callbacks.is_paused,
                on_progress=_make_prog_cb(tr("sync_all.sending_game", name=spec.game.name)),
            )
            sent_count += 1
        except GameTransferCancelled:
            break
        except Exception as exc:
            errors.append(f"{spec.game.name}: {exc}")

    if target_lib is not None and not callbacks.is_cancelled():
        for rg in to_pull:
            if callbacks.is_cancelled():
                break
            try:
                installed, offer, _res = io.pull_game_from_peer(
                    peer_id,
                    rg,
                    target_lib,
                    cancelled=callbacks.is_cancelled,
                    paused=callbacks.is_paused,
                    on_progress=_make_prog_cb(tr("sync_all.pulling_game", name=rg.name)),
                )
                pulled_items.append((installed, offer))
                if do_saves:
                    targets.append(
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
    if do_saves and not callbacks.is_cancelled():
        callbacks.on_progress(0, 0)
        callbacks.on_status(tr("sync_all.syncing_saves"))
        try:
            replica_dir = io.saves_dir() / "lan_sync_replica"
            io.prepare_lan_replica(targets, replica_dir)
            saves_res = io.sync_with_peer(peer_id, replica_dir)
            auto_res = io.apply_lan_saves_auto(targets, replica_dir)
            saves_applied = len(getattr(auto_res, "applied", ()))
            save_conflicts = len(getattr(auto_res, "conflicts", ()))
            errors.extend(getattr(auto_res, "errors", ()))
        except Exception as exc:
            errors.append(f"Saves: {exc}")

    return SyncAllSummary(
        games_sent=sent_count,
        games_pulled=len(pulled_items),
        pulled_items=tuple(pulled_items),
        saves_result=saves_res,
        errors=tuple(errors),
        saves_applied=saves_applied,
        save_conflicts=save_conflicts,
    )
