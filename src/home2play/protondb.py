"""Lightweight cached ProtonDB summary client (public JSON endpoint, AppID only)."""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from . import __version__
from .app_paths import cache_dir
from .fsutil import atomic_write_text, file_lock

PROTONDB_SUMMARY_URL = "https://www.protondb.com/api/v1/reports/summaries/{appid}.json"
CACHE_TTL_SECONDS = 7 * 24 * 3600
NOT_FOUND_TTL_SECONDS = 24 * 3600
_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_CACHE_ENTRIES = 2000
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


def fetch_protondb_summary(appid: int, *, force: bool = False, timeout: float = 6.0) -> ProtonDbSummary | None:
    """Fetch and cache the ProtonDB summary for a Steam AppID. Never raises on network errors."""
    if not isinstance(appid, int) or isinstance(appid, bool) or appid <= 0:
        return None
    if not force and not needs_fetch(appid):
        return get_cached_summary(appid)

    url = PROTONDB_SUMMARY_URL.format(appid=appid)
    headers = {"User-Agent": f"home2play/{__version__}", "Accept": "application/json"}
    try:
        with requests.get(
            url, headers=headers, timeout=timeout, stream=True, allow_redirects=False
        ) as resp:
            if resp.status_code == 404:
                with _MEM_LOCK:
                    cache = _load_cache_locked()
                    cache[appid] = ("", 0, time.time())
                    _save_cache_locked(cache)
                return None
            if resp.status_code != 200:
                return None
            chunks: list[bytes] = []
            read = 0
            for chunk in resp.iter_content(chunk_size=8192):
                if not chunk:
                    continue
                read += len(chunk)
                if read > _MAX_RESPONSE_BYTES:
                    return None
                chunks.append(chunk)
        raw = json.loads(b"".join(chunks).decode("utf-8"))
    except (requests.RequestException, ValueError, OSError):
        return None

    if not isinstance(raw, dict):
        return None
    tier = str(raw.get("tier") or "").strip().lower()
    if tier not in _VALID_TIERS:
        return None
    total_raw = raw.get("total", 0)
    total = total_raw if isinstance(total_raw, int) and not isinstance(total_raw, bool) and total_raw >= 0 else 0

    with _MEM_LOCK:
        cache = _load_cache_locked()
        cache[appid] = (tier, total, time.time())
        _save_cache_locked(cache)
    return ProtonDbSummary(appid=appid, tier=tier, total=total)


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
    return t.capitalize() if t in _VALID_TIERS else ""
