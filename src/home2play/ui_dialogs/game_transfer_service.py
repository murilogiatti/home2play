"""Non-Qt helpers and background transfer jobs for the Send/Receive Game dialogs."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ..app_paths import saves_dir
from ..i18n import tr
from ..lan_game_transfer import (
    MIN_FREE_GAME_BYTES,
    DestinationSpace,
    GameTransferProgress,
    GameTransferResult,
    send_game_to_peer,
)
from ..standalone import StandaloneGame
from ..ui_storage import free_text


@dataclass(frozen=True)
class SpacePlan:
    line: str
    fraction: float | None
    warning: bool


@dataclass(frozen=True)
class CommittedPostProcessResult:
    save_applied: bool = False
    steam_warn: str = ""


def fmt_bytes(num: int) -> str:
    value = float(max(0, num))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.1f} TB"


def compute_space_plan(device: str, space: DestinationSpace, sizes: Sequence[int | None]) -> SpacePlan:
    known = all(size is not None for size in sizes)
    total = sum(size for size in sizes if size is not None)
    line = tr(
        "storage.plan",
        device=device,
        free=free_text(space.free),
        size=fmt_bytes(total) if known else tr("storage.unknown_size"),
    )
    insufficient = space.free is not None and total + MIN_FREE_GAME_BYTES > space.free
    if insufficient:
        line += " " + tr("storage.insufficient", reserve=fmt_bytes(MIN_FREE_GAME_BYTES))
    if space.internal_low:
        line += " " + tr("game_transfer.err_disk_full_internal")
    fraction: float | None = None
    if known and space.free is not None:
        fraction = total / space.free if space.free else 1.0
    return SpacePlan(line=line, fraction=fraction, warning=insufficient or space.internal_low)


def fmt_speed_eta(progress: GameTransferProgress) -> str:
    if progress.speed_bps <= 1.0:
        return ""
    speed_txt = f"{fmt_bytes(int(progress.speed_bps))}/s"
    remaining = max(0, progress.bytes_total - progress.bytes_done)
    if remaining <= 0:
        return speed_txt
    eta_s = int(remaining / progress.speed_bps)
    mins, secs = divmod(eta_s, 60)
    eta_txt = f"{mins}m {secs:02d}s" if mins else f"{secs}s"
    return f"{speed_txt} · {eta_txt}"


def execute_send_game(
    peer_id: str,
    game: StandaloneGame,
    *,
    note: str,
    status_code: str,
    cover_file: Path | None,
    artwork_files: dict[str, Path],
    include_save: bool,
    is_cancelled: Callable[[], bool],
    is_paused: Callable[[], bool],
    on_progress: Callable[[GameTransferProgress], None],
    send_fn: Callable[..., GameTransferResult] = send_game_to_peer,
) -> GameTransferResult:
    """Optionally push game saves to *peer_id*, then send the game payload."""
    if include_save and not is_cancelled():
        try:
            from ..lan_sync import prepare_lan_replica, sync_with_peer
            from ..save_sync import SyncGameTarget

            replica_dir = saves_dir() / "lan_sync_replica"
            target = SyncGameTarget(game.name, game.prefix_dir, game.game_dir, game.steam_appid)
            prepare_lan_replica([target], replica_dir)
            sync_with_peer(peer_id, replica_dir)
        except Exception as exc:
            logging.warning("Could not include save when sending %s: %s", game.name, exc)

    return send_fn(
        peer_id,
        game,
        note=note,
        status_code=status_code,
        cover_file=cover_file,
        artwork_files=artwork_files,
        cancelled=is_cancelled,
        paused=is_paused,
        on_progress=on_progress,
    )


def apply_received_save_auto(game: StandaloneGame, replica_dir: Path | None = None) -> bool:
    """Auto-apply any matching LAN save for *game* on a background thread."""
    try:
        from ..save_sync import SyncGameTarget, apply_lan_saves_auto

        auto_res = apply_lan_saves_auto(
            [SyncGameTarget(game.name, game.prefix_dir, game.game_dir, game.steam_appid)],
            replica_dir or (saves_dir() / "lan_sync_replica"),
        )
        return bool(auto_res.applied)
    except Exception as exc:
        logging.debug("Auto-applying received save for %s skipped: %s", game.name, exc)
        return False


def finalize_received_game_background(
    game: StandaloneGame,
    *,
    paths: object | None = None,
    run_steam_switch: bool = False,
    replica_dir: Path | None = None,
) -> CommittedPostProcessResult:
    """Run Steam shortcut creation (when requested) and auto-save apply off the UI thread."""
    steam_warn = ""
    if run_steam_switch and paths is not None:
        try:
            from ..mode_switch import switch_to_steam

            switch_to_steam(paths, game)  # type: ignore[arg-type]
        except Exception as exc:
            logging.warning("Steam integration after LAN transfer failed: %s", exc)
            steam_warn = str(exc)
    save_applied = apply_received_save_auto(game, replica_dir=replica_dir)
    return CommittedPostProcessResult(save_applied=save_applied, steam_warn=steam_warn)
