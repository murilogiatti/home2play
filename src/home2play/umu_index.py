"""Structure-of-Arrays index and lookup helpers for the local umu-database.csv cache."""

from __future__ import annotations

import csv
import os
import re
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from .fsutil import FileIdentity, file_identity, open_regular_fd


@dataclass(frozen=True)
class UmuDbLookupResult:
    """Match result from the local umu-database.csv cache."""

    umu_id: str
    store: str
    title: str
    common_redist: str
    note: str
    match_source: str


@dataclass(frozen=True)
class _UmuDbIndex:
    """Structure-of-Arrays in-memory index for umu-database.csv."""

    titles: tuple[str, ...]
    norm_titles: tuple[str, ...]
    stores: tuple[str, ...]
    codenames: tuple[str, ...]
    umu_ids: tuple[str, ...]
    common_redists: tuple[str, ...]
    notes: tuple[str, ...]
    by_norm_title: dict[str, tuple[int, ...]]
    by_codename: dict[str, tuple[int, ...]]
    by_umu_id: dict[str, tuple[int, ...]]


_UMU_DB_CACHE_LOCK = threading.Lock()
_UMU_DB_CACHE: tuple[tuple[Path, FileIdentity], _UmuDbIndex] | None = None
_GENERIC_EXE_PARENTS = frozenset(
    {"", "bin", "binaries", "game", "win32", "win64", "x64", "x86"}
)


def _normalize_umu_title(text: str) -> str:
    """Normalize a game title or executable stem for umu-database lookup."""
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _validate_umu_csv_header(csv_path: Path) -> None:
    """Verify csv_path has a valid umu-database.csv header."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
    if not header:
        raise RuntimeError("Downloaded umu-database.csv is empty.")
    cols = {col.strip().upper() for col in header if col.strip()}
    if "TITLE" not in cols or "UMU_ID" not in cols:
        raise RuntimeError(f"Invalid umu-database.csv header: {header!r}")


def _build_umu_db_index(fh: IO[str]) -> _UmuDbIndex:
    """Parse umu-database.csv into a Structure-of-Arrays index."""
    titles: list[str] = []
    norm_titles: list[str] = []
    stores: list[str] = []
    codenames: list[str] = []
    umu_ids: list[str] = []
    common_redists: list[str] = []
    notes: list[str] = []
    by_norm_title: dict[str, list[int]] = {}
    by_codename: dict[str, list[int]] = {}
    by_umu_id: dict[str, list[int]] = {}

    reader = csv.reader(fh)
    raw_header = next(reader, None)
    if not raw_header:
        raise RuntimeError("Empty umu-database.csv.")
    col_map = {col.strip().upper(): idx for idx, col in enumerate(raw_header)}
    if "TITLE" not in col_map or "UMU_ID" not in col_map:
        raise RuntimeError(f"Invalid umu-database.csv header: {raw_header!r}")

    title_i = col_map["TITLE"]
    store_i = col_map.get("STORE", -1)
    codename_i = col_map.get("CODENAME", -1)
    umu_id_i = col_map["UMU_ID"]
    redist_i = col_map.get("COMMON_REDIST", col_map.get("COMMONREDIST", -1))
    note_i = col_map.get("NOTE", -1)

    def _cell(row: list[str], idx: int) -> str:
        return row[idx].strip() if 0 <= idx < len(row) else ""

    for row in reader:
        if not row:
            continue
        title = _cell(row, title_i)
        umu_id = _cell(row, umu_id_i)
        if not title and not umu_id:
            continue
        store = _cell(row, store_i)
        codename = _cell(row, codename_i)
        common_redist = _cell(row, redist_i)
        note = _cell(row, note_i)
        norm = _normalize_umu_title(title)

        row_idx = len(titles)
        titles.append(title)
        norm_titles.append(norm)
        stores.append(store)
        codenames.append(codename)
        umu_ids.append(umu_id)
        common_redists.append(common_redist)
        notes.append(note)

        if norm:
            by_norm_title.setdefault(norm, []).append(row_idx)
        if codename:
            by_codename.setdefault(codename.lower(), []).append(row_idx)
        if umu_id:
            by_umu_id.setdefault(umu_id.lower(), []).append(row_idx)

    return _UmuDbIndex(
        titles=tuple(titles),
        norm_titles=tuple(norm_titles),
        stores=tuple(stores),
        codenames=tuple(codenames),
        umu_ids=tuple(umu_ids),
        common_redists=tuple(common_redists),
        notes=tuple(notes),
        by_norm_title={k: tuple(v) for k, v in by_norm_title.items()},
        by_codename={k: tuple(v) for k, v in by_codename.items()},
        by_umu_id={k: tuple(v) for k, v in by_umu_id.items()},
    )


def _get_umu_db_index(db_path: Path) -> _UmuDbIndex | None:
    """Return cached SoA index for db_path, rebuilding if file mtime/size changed."""
    global _UMU_DB_CACHE
    with _UMU_DB_CACHE_LOCK:
        try:
            st = db_path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size <= 0:
                return None
            cache_key = (db_path.absolute(), file_identity(st))
            if _UMU_DB_CACHE is not None and _UMU_DB_CACHE[0] == cache_key:
                return _UMU_DB_CACHE[1]
            with os.fdopen(open_regular_fd(db_path), "r", encoding="utf-8-sig", newline="") as source:
                if file_identity(os.fstat(source.fileno())) != cache_key[1]:
                    return None
                index = _build_umu_db_index(source)
                if file_identity(os.fstat(source.fileno())) != cache_key[1]:
                    return None
        except (OSError, ValueError, RuntimeError, csv.Error):
            return None
        _UMU_DB_CACHE = (cache_key, index)
        return index


def _pick_store_row(
    index: _UmuDbIndex,
    candidates: tuple[int, ...],
    store: str,
) -> int:
    """Select the row matching store (case-insensitive), or the first candidate."""
    store_low = store.strip().lower()
    if store_low:
        for idx in candidates:
            if index.stores[idx].lower() == store_low:
                return idx
    return candidates[0]


def lookup_umu_codename(codename: str, store: str, db_path: Path) -> UmuDbLookupResult | None:
    """Look up a game by its store id (e.g. the GOG product id) in umu-database.csv."""
    cleaned = codename.strip().lower()
    if not cleaned:
        return None
    index = _get_umu_db_index(db_path)
    if index is None:
        return None
    rows = index.by_codename.get(cleaned)
    if not rows:
        return None
    store_low = store.strip().lower()
    matching = tuple(i for i in rows if not store_low or index.stores[i].lower() == store_low)
    if not matching:
        return None
    idx = matching[0]
    return UmuDbLookupResult(
        umu_id=index.umu_ids[idx],
        store=index.stores[idx],
        title=index.titles[idx],
        common_redist=index.common_redists[idx],
        note=index.notes[idx],
        match_source="codename",
    )


def lookup_umu_database(
    exe_path: Path | None = None,
    game_title: str = "",
    store: str = "",
    *,
    db_path: Path,
) -> UmuDbLookupResult | None:
    """Look up a game in the local umu-database.csv cache by title or executable path."""
    index = _get_umu_db_index(db_path)
    if index is None:
        return None

    matched_idx: int | None = None
    match_source = ""

    if game_title.strip():
        norm = _normalize_umu_title(game_title)
        rows = index.by_norm_title.get(norm)
        if rows:
            matched_idx = _pick_store_row(index, rows, store)
            match_source = "title"

    if matched_idx is None and exe_path is not None:
        stem = exe_path.stem.strip()
        if stem:
            norm_stem = _normalize_umu_title(stem)
            rows = index.by_norm_title.get(norm_stem) or index.by_codename.get(stem.lower())
            if rows:
                matched_idx = _pick_store_row(index, rows, store)
                match_source = "exe_stem"

        if matched_idx is None:
            parent_name = exe_path.parent.name.strip()
            if parent_name.lower() not in _GENERIC_EXE_PARENTS:
                norm_parent = _normalize_umu_title(parent_name)
                rows = index.by_norm_title.get(norm_parent)
                if rows:
                    matched_idx = _pick_store_row(index, rows, store)
                    match_source = "exe_parent"

    if matched_idx is None:
        return None

    return UmuDbLookupResult(
        umu_id=index.umu_ids[matched_idx],
        store=index.stores[matched_idx],
        title=index.titles[matched_idx],
        common_redist=index.common_redists[matched_idx],
        note=index.notes[matched_idx],
        match_source=match_source,
    )


def get_umu_protonfix_status(
    game_id: str,
    store: str = "",
    *,
    db_path: Path,
) -> dict[str, Any]:
    """Return protonfix/database status for a UMU game_id from local umu-database.csv."""
    db_cached = db_path.is_file()
    cleaned_id = game_id.strip()
    if not cleaned_id or cleaned_id.lower() in ("umu-default", "none"):
        return {
            "game_id": cleaned_id,
            "store": store,
            "found": False,
            "has_protonfix": False,
            "umu_id": "",
            "title": "",
            "common_redist": "",
            "note": "",
            "db_cached": db_cached,
        }

    index = _get_umu_db_index(db_path)
    if index is None:
        return {
            "game_id": cleaned_id,
            "store": store,
            "found": False,
            "has_protonfix": False,
            "umu_id": "",
            "title": "",
            "common_redist": "",
            "note": "",
            "db_cached": db_cached,
        }

    low_id = cleaned_id.lower()
    rows = index.by_umu_id.get(low_id)
    if not rows and not low_id.startswith("umu-"):
        rows = index.by_umu_id.get(f"umu-{low_id}")

    if not rows:
        return {
            "game_id": cleaned_id,
            "store": store,
            "found": False,
            "has_protonfix": False,
            "umu_id": "",
            "title": "",
            "common_redist": "",
            "note": "",
            "db_cached": True,
        }

    idx = _pick_store_row(index, rows, store)
    matched_umu_id = index.umu_ids[idx]
    return {
        "game_id": cleaned_id,
        "store": index.stores[idx] or store,
        "found": True,
        "has_protonfix": bool(matched_umu_id and matched_umu_id.lower() != "umu-default"),
        "umu_id": matched_umu_id,
        "title": index.titles[idx],
        "common_redist": index.common_redists[idx],
        "note": index.notes[idx],
        "db_cached": True,
    }
