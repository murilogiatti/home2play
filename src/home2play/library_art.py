"""SteamGridDB artwork for games already in the Library.

Steam shortcuts get every missing grid image (capsule, header, hero, logo) in Steam's grid
folder, the same files Steam shows. Games without a shortcut (Autonomous mode, other launchers)
get a capsule in home2play's own covers folder, shown by the Library cover grid.
Without a SteamGridDB key nothing here touches the network.
"""

from __future__ import annotations

import logging
import zlib
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import requests

from . import steamgriddb
from .app_paths import data_dir

CAPSULE_ONLY = ("capsule",)
ART_SUFFIXES = ("p", "", "_hero", "_logo")
ART_EXTS = (".png", ".jpg")


def covers_dir() -> Path:
    """Covers of games without a Steam shortcut (removed with home2play's data)."""
    return data_dir() / "covers"


def cover_file_id(key: str) -> int:
    """Stable number naming a Library row's cover file, like a shortcut appid names Steam's."""
    return zlib.crc32(key.encode("utf-8"))


def collect_game_artwork(
    kind: str,
    game_dir: Path,
    grid_dir: Path | None,
    row_key: str = "",
) -> dict[str, Path]:
    """Return existing artwork files keyed by Steam grid suffix ('p', '', '_hero', '_logo')."""
    found: dict[str, Path] = {}
    search_bases: list[tuple[Path, int]] = []
    if kind == "steam" and grid_dir is not None and row_key.startswith("steam:"):
        try:
            search_bases.append((grid_dir, int(row_key.split(":", 1)[1])))
        except (IndexError, ValueError):
            pass
    sa_key = f"standalone:{game_dir}"
    search_bases.append((covers_dir(), cover_file_id(sa_key)))
    if row_key and row_key != sa_key and not row_key.startswith("steam:"):
        search_bases.append((covers_dir(), cover_file_id(row_key)))

    for base_dir, fid in search_bases:
        for suffix in ART_SUFFIXES:
            if suffix in found:
                continue
            for ext in ART_EXTS:
                cand = base_dir / f"{fid}{suffix}{ext}"
                if cand.is_file() and not cand.is_symlink():
                    found[suffix] = cand
                    break
    return found


def copy_standalone_art_to_steam(game_dir: Path, grid_dir: Path, appid_u32: int) -> int:
    """Copy any saved standalone artwork for *game_dir* into Steam's grid folder for *appid_u32*."""
    src_dir = covers_dir()
    if not src_dir.is_dir() or grid_dir.is_symlink():
        return 0
    fid = cover_file_id(f"standalone:{game_dir}")
    copied = 0
    for suffix in ART_SUFFIXES:
        if any((grid_dir / f"{appid_u32}{suffix}{ext}").is_file() for ext in ART_EXTS):
            continue
        for ext in ART_EXTS:
            src = src_dir / f"{fid}{suffix}{ext}"
            if src.is_file() and not src.is_symlink():
                grid_dir.mkdir(parents=True, exist_ok=True)
                dst = grid_dir / f"{appid_u32}{suffix}{ext}"
                if not dst.is_symlink():
                    dst.write_bytes(src.read_bytes())
                    copied += 1
                break
    return copied


@dataclass(frozen=True)
class ArtJob:
    name: str
    grid_dir: Path
    file_id: int
    steam_appid: int | None
    kinds: tuple[str, ...] | None  # None: every kind (Steam shortcuts)


def job_for_row(
    kind: str, obj: object, key: str, name: str, grid_dir: Path | None, managed: object | None = None
) -> ArtJob | None:
    """The artwork job for one Library row; managed: the home2play game behind a shortcut."""
    steam_appid = getattr(managed, "steam_appid", None) or getattr(obj, "steam_appid", None)
    steam_appid = steam_appid if isinstance(steam_appid, int) and steam_appid > 0 else None
    if kind == "steam":
        appid_u32 = getattr(obj, "appid_u32", None)
        if grid_dir is None or not isinstance(appid_u32, int):
            return None
        return ArtJob(name, grid_dir, appid_u32, steam_appid, None)
    if kind in ("standalone", "external"):
        return ArtJob(name, covers_dir(), cover_file_id(key), steam_appid, CAPSULE_ONLY)
    return None


def _remove_existing(job: ArtJob) -> None:
    """Make room for new art: back up Steam's files first, drop home2play's own covers."""
    from .artwork import _grid_files_for_appid, backup_steam_artwork

    if job.kinds is None:
        backup_steam_artwork(job.file_id, job.grid_dir)
    for path in _grid_files_for_appid(job.file_id, job.grid_dir):
        stem = path.name[len(str(job.file_id)):].split(".", 1)[0]
        if job.kinds is None or stem == "p":
            path.unlink(missing_ok=True)


def fetch_artwork(
    jobs: Iterable[ArtJob],
    *,
    replace: bool = False,
    cancelled: Callable[[], bool] | None = None,
    key: str | None = None,
) -> tuple[int, int, list[str]]:
    """Fill the missing art of each job (replace: swap what is there, after a backup).

    Returns (games that got art, image files saved, games SteamGridDB had nothing for).
    Raises requests.HTTPError when the key is refused.
    """
    key = steamgriddb.api_key() if key is None else key
    job_list = list(jobs)
    games = files = 0
    nothing: list[str] = []

    def _process(job: ArtJob) -> tuple[int, int, str | None]:
        if cancelled is not None and cancelled():
            return 0, 0, None
        if replace:
            try:
                _remove_existing(job)
            except OSError as exc:
                logging.warning("Could not set aside the art of %s: %s", job.name, exc)
                return 0, 0, None
        try:
            saved = steamgriddb.fill_missing_artwork(
                job.file_id, job.grid_dir, name=job.name, steam_appid=job.steam_appid, key=key, kinds=job.kinds
            )
        except requests.HTTPError:
            raise
        except (requests.RequestException, OSError) as exc:
            logging.info("SteamGridDB failed for %s: %s", job.name, exc)
            saved = {}
        if saved:
            return 1, len(saved), None
        if replace or _missing(job):
            return 0, 0, job.name
        return 0, 0, None

    if len(job_list) <= 1:
        results = [_process(j) for j in job_list]
    else:
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="deckinstall-art") as pool:
            results = list(pool.map(_process, job_list))
    for g_inc, f_inc, miss in results:
        games += g_inc
        files += f_inc
        if miss is not None:
            nothing.append(miss)
    return games, files, nothing


def _missing(job: ArtJob) -> bool:
    kinds = job.kinds or tuple(steamgriddb._KINDS)
    return any(
        not steamgriddb._existing(job.grid_dir, job.file_id, steamgriddb._KINDS[k][2]) for k in kinds
    )


def has_all_art(job: ArtJob) -> bool:
    return not _missing(job)
