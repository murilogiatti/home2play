"""Lightweight cached ProtonDB summary client (public JSON endpoint, AppID only)."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

import requests

from . import __version__
from .app_paths import cache_dir
from .fsutil import atomic_write_text, file_lock
from .i18n import tr

PROTONDB_SUMMARY_URL = "https://www.protondb.com/api/v1/reports/summaries/{appid}.json"
CACHE_TTL_SECONDS = 7 * 24 * 3600
NOT_FOUND_TTL_SECONDS = 24 * 3600
_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_CACHE_ENTRIES = 2000
_MAX_RETRY_AFTER_SECS = 30.0
_DEFAULT_RETRY_AFTER_SECS = 2.0
_VALID_TIERS = frozenset({"native", "platinum", "gold", "silver", "bronze", "borked", "pending"})

_MEM_LOCK = threading.Lock()
_MEM_CACHE: dict[int, tuple[str, int, float]] | None = None


@dataclass(frozen=True)
class ProtonDbSummary:
    appid: int
    tier: str
    total: int = 0


def _cache_path() -> Path:
    return cache_dir() / "protondb_cache.json"


def _read_cache_file(path: Path) -> dict[int, tuple[str, int, float]]:
    loaded: dict[int, tuple[str, int, float]] = {}
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 512 * 1024:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if not (isinstance(k, str) and k.isdigit() and isinstance(v, list) and len(v) == 3):
                        continue
                    tier, total, fetched_at = v
                    if (
                        isinstance(tier, str)
                        and (tier == "" or tier in _VALID_TIERS)
                        and isinstance(total, int)
                        and isinstance(fetched_at, (int, float))
                    ):
                        loaded[int(k)] = (tier, max(0, total), float(fetched_at))
    except (OSError, ValueError):
        loaded = {}
    return loaded


def _load_cache_locked() -> dict[int, tuple[str, int, float]]:
    global _MEM_CACHE
    if _MEM_CACHE is not None:
        return _MEM_CACHE
    _MEM_CACHE = _read_cache_file(_cache_path())
    return _MEM_CACHE


def _save_cache_locked(cache: dict[int, tuple[str, int, float]]) -> None:
    path = _cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with file_lock(path.with_suffix(".lock")):
            # Merge with disk under the lock so concurrent instances keep each other's newer entries.
            merged = _read_cache_file(path)
            for k, entry in cache.items():
                prev = merged.get(k)
                if prev is None or entry[2] >= prev[2]:
                    merged[k] = entry
            cache.update(merged)
            items = sorted(merged.items(), key=lambda kv: kv[1][2], reverse=True)[:_MAX_CACHE_ENTRIES]
            payload = {str(k): [tier, total, ts] for k, (tier, total, ts) in items}
            atomic_write_text(path, json.dumps(payload, separators=(",", ":")))
    except OSError as exc:
        logging.debug("Could not persist ProtonDB cache: %s", exc)


def reset_memory_cache() -> None:
    """Clear the in-process cache (useful in tests)."""
    global _MEM_CACHE
    with _MEM_LOCK:
        _MEM_CACHE = None


def get_cached_summary(appid: int, *, now: float | None = None) -> ProtonDbSummary | None:
    """Return a non-expired cached ProtonDB summary (or None if missing/negative-cached)."""
    if not isinstance(appid, int) or isinstance(appid, bool) or appid <= 0:
        return None
    ts_now = time.time() if now is None else now
    with _MEM_LOCK:
        entry = _load_cache_locked().get(appid)
    if entry is None:
        return None
    tier, total, fetched_at = entry
    ttl = CACHE_TTL_SECONDS if tier else NOT_FOUND_TTL_SECONDS
    if ts_now - fetched_at > ttl:
        return None
    return ProtonDbSummary(appid=appid, tier=tier, total=total) if tier else None


def needs_fetch(appid: int, *, now: float | None = None) -> bool:
    """Return True if appid has no valid (fresh) positive or negative cache entry."""
    if not isinstance(appid, int) or isinstance(appid, bool) or appid <= 0:
        return False
    ts_now = time.time() if now is None else now
    with _MEM_LOCK:
        entry = _load_cache_locked().get(appid)
    if entry is None:
        return True
    tier, _total, fetched_at = entry
    ttl = CACHE_TTL_SECONDS if tier else NOT_FOUND_TTL_SECONDS
    return (ts_now - fetched_at) > ttl


def _parse_retry_after(raw: str | None) -> float:
    if not raw:
        return _DEFAULT_RETRY_AFTER_SECS
    try:
        secs = float(raw.strip())
    except ValueError:
        return _DEFAULT_RETRY_AFTER_SECS
    return max(0.5, min(_MAX_RETRY_AFTER_SECS, secs))


def _sleep_interruptible(seconds: float, cancelled: Callable[[], bool] | None) -> bool:
    """Sleep up to *seconds*, returning False early if *cancelled* becomes True."""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancelled is not None and cancelled():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        time.sleep(min(0.1, remaining))


def _fetch_summary_http(
    appid: int,
    *,
    timeout: float = 6.0,
    session: requests.Session | None = None,
) -> tuple[str, ProtonDbSummary | None, float]:
    """Perform a single ProtonDB HTTP lookup without touching disk cache.

    Returns (status, summary, retry_after_secs) where status is one of:
    'ok', 'not_found', 'rate_limited', 'error'.
    """
    url = PROTONDB_SUMMARY_URL.format(appid=appid)
    headers = {"User-Agent": f"home2play/{__version__}", "Accept": "application/json"}
    getter = session.get if session is not None else requests.get
    try:
        with getter(
            url, headers=headers, timeout=timeout, stream=True, allow_redirects=False
        ) as resp:
            if resp.status_code == 404:
                return ("not_found", None, 0.0)
            if resp.status_code == 429:
                return ("rate_limited", None, _parse_retry_after(resp.headers.get("Retry-After")))
            if resp.status_code != 200:
                return ("error", None, 0.0)
            chunks: list[bytes] = []
            read = 0
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                read += len(chunk)
                if read > _MAX_RESPONSE_BYTES:
                    return ("error", None, 0.0)
                chunks.append(chunk)
        raw = json.loads(b"".join(chunks).decode("utf-8"))
    except (requests.RequestException, ValueError, OSError):
        return ("error", None, 0.0)

    if not isinstance(raw, dict):
        return ("error", None, 0.0)
    tier = str(raw.get("tier") or "").strip().lower()
    if tier not in _VALID_TIERS:
        return ("error", None, 0.0)
    total_raw = raw.get("total", 0)
    total = total_raw if isinstance(total_raw, int) and not isinstance(total_raw, bool) and total_raw >= 0 else 0
    return ("ok", ProtonDbSummary(appid=appid, tier=tier, total=total), 0.0)


def _persist_entries(entries: dict[int, tuple[str, int, float]]) -> None:
    if not entries:
        return
    with _MEM_LOCK:
        cache = _load_cache_locked()
        cache.update(entries)
        _save_cache_locked(cache)


def fetch_protondb_summary(appid: int, *, force: bool = False, timeout: float = 6.0) -> ProtonDbSummary | None:
    """Fetch and cache the ProtonDB summary for a Steam AppID. Never raises on network errors."""
    if not isinstance(appid, int) or isinstance(appid, bool) or appid <= 0:
        return None
    if not force and not needs_fetch(appid):
        return get_cached_summary(appid)

    status, summary, _retry = _fetch_summary_http(appid, timeout=timeout)
    if status == "not_found":
        _persist_entries({appid: ("", 0, time.time())})
        return None
    if status == "ok" and summary is not None:
        _persist_entries({appid: (summary.tier, summary.total, time.time())})
        return summary
    return None


def fetch_protondb_batch(
    appids: Iterable[int],
    *,
    force: bool = False,
    timeout: float = 6.0,
    delay: float = 0.05,
    flush_every: int = 15,
    cancelled: Callable[[], bool] | None = None,
    on_result: Callable[[ProtonDbSummary], None] | None = None,
) -> dict[int, ProtonDbSummary]:
    """Fetch multiple ProtonDB summaries using one HTTP session and batched cache writes.

    Respects HTTP 429 Retry-After with interruptible waits and persists partial results on cancel.
    """
    unique: list[int] = []
    seen: set[int] = set()
    for aid in appids:
        if isinstance(aid, int) and not isinstance(aid, bool) and aid > 0 and aid not in seen:
            seen.add(aid)
            if force or needs_fetch(aid):
                unique.append(aid)
    if not unique:
        return {}

    found: dict[int, ProtonDbSummary] = {}
    pending_writes: dict[int, tuple[str, int, float]] = {}
    flush_limit = max(1, flush_every)
    rate_limit_hits = 0

    try:
        with requests.Session() as session:
            for idx, aid in enumerate(unique):
                if cancelled is not None and cancelled():
                    break
                if idx > 0 and delay > 0 and not _sleep_interruptible(delay, cancelled):
                    break
                status, summary, retry_after = _fetch_summary_http(aid, timeout=timeout, session=session)
                if status == "rate_limited":
                    rate_limit_hits += 1
                    if rate_limit_hits > 2 or not _sleep_interruptible(retry_after, cancelled):
                        break
                    status, summary, _ = _fetch_summary_http(aid, timeout=timeout, session=session)
                    if status == "rate_limited":
                        break
                now = time.time()
                if status == "not_found":
                    entry = ("", 0, now)
                    with _MEM_LOCK:
                        _load_cache_locked()[aid] = entry
                    pending_writes[aid] = entry
                elif status == "ok" and summary is not None:
                    entry = (summary.tier, summary.total, now)
                    with _MEM_LOCK:
                        _load_cache_locked()[aid] = entry
                    pending_writes[aid] = entry
                    found[aid] = summary
                    if on_result is not None:
                        try:
                            on_result(summary)
                        except Exception:
                            logging.debug("ProtonDB batch callback failed for %s", aid, exc_info=True)
                if len(pending_writes) >= flush_limit:
                    _persist_entries(pending_writes)
                    pending_writes.clear()
    finally:
        if pending_writes:
            _persist_entries(pending_writes)
    return found


def tier_badge_kind(tier: str) -> str:
    """Map a ProtonDB tier to a home2play chip semantic kind."""
    t = tier.strip().lower()
    if t in ("platinum", "native"):
        return "ok"
    if t == "gold":
        return "info"
    if t in ("silver", "bronze"):
        return "warn"
    if t == "borked":
        return "danger"
    return ""


def tier_label(tier: str) -> str:
    t = tier.strip().lower()
    match t:
        case "native":
            return tr("protondb.native")
        case "platinum":
            return tr("protondb.platinum")
        case "gold":
            return tr("protondb.gold")
        case "silver":
            return tr("protondb.silver")
        case "bronze":
            return tr("protondb.bronze")
        case "borked":
            return tr("protondb.borked")
        case "pending":
            return tr("protondb.pending")
        case _:
            return ""
