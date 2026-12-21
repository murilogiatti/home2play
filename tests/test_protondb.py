"""Tests for ProtonDB summary client and batched prefetching."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from home2play import protondb


class _FakeResp:
    def __init__(self, status_code: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}

    def iter_content(self, chunk_size: int = 8192):
        if self._body:
            yield self._body

    def __enter__(self) -> _FakeResp:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


@pytest.fixture(autouse=True)
def _isolated_protondb_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cache_file = tmp_path / "protondb_cache.json"
    monkeypatch.setattr(protondb, "_cache_path", lambda: cache_file)
    protondb.reset_memory_cache()
    return cache_file


def test_batch_fetches_and_persists_once_including_negative_404(
    monkeypatch: pytest.MonkeyPatch, _isolated_protondb_cache: Path,
) -> None:
    writes = 0
    orig_save = protondb._save_cache_locked

    def counting_save(cache: dict[int, tuple[str, int, float]]) -> None:
        nonlocal writes
        writes += 1
        orig_save(cache)

    monkeypatch.setattr(protondb, "_save_cache_locked", counting_save)

    responses = {
        10: _FakeResp(200, json.dumps({"tier": "platinum", "total": 42}).encode()),
        20: _FakeResp(404),
        30: _FakeResp(200, json.dumps({"tier": "gold", "total": 12}).encode()),
    }
    session = MagicMock()
    session.__enter__.return_value = session
    session.get.side_effect = lambda url, **_kw: responses[int(url.rsplit("/", 1)[1].split(".")[0])]
    monkeypatch.setattr(protondb.requests, "Session", lambda: session)

    result = protondb.fetch_protondb_batch([10, 20, 30, 10], delay=0.0, flush_every=10)
    assert set(result) == {10, 30}
    assert result[10].tier == "platinum"
    assert result[30].tier == "gold"
    assert writes == 1  # single batched disk write

    # Reload from disk: positive and negative (404) entries are both preserved.
    protondb.reset_memory_cache()
    assert protondb.get_cached_summary(10) == protondb.ProtonDbSummary(10, "platinum", 42)
    assert protondb.get_cached_summary(20) is None
    assert not protondb.needs_fetch(20)


def test_batch_handles_429_retry_after_and_persists_partial_on_cancel(
    monkeypatch: pytest.MonkeyPatch, _isolated_protondb_cache: Path,
) -> None:
    cancel_flag = False
    slept: list[float] = []

    def fake_sleep(secs: float, cancelled) -> bool:
        slept.append(secs)
        return not (cancelled is not None and cancelled())

    monkeypatch.setattr(protondb, "_sleep_interruptible", fake_sleep)

    calls: list[int] = []

    def fake_get(url: str, **_kw: object) -> _FakeResp:
        nonlocal cancel_flag
        aid = int(url.rsplit("/", 1)[1].split(".")[0])
        calls.append(aid)
        if aid == 100:
            return _FakeResp(200, json.dumps({"tier": "silver", "total": 5}).encode())
        if aid == 200:
            cancel_flag = True  # cancel triggers during Retry-After wait
            return _FakeResp(429, headers={"Retry-After": "12"})
        return _FakeResp(200, json.dumps({"tier": "gold", "total": 1}).encode())

    session = MagicMock()
    session.__enter__.return_value = session
    session.get.side_effect = fake_get
    monkeypatch.setattr(protondb.requests, "Session", lambda: session)

    result = protondb.fetch_protondb_batch(
        [100, 200, 300], delay=0.0, flush_every=10, cancelled=lambda: cancel_flag,
    )
    assert set(result) == {100}
    assert slept == [12.0]
    assert 300 not in calls

    # Partial result (100) was flushed to disk on cancellation.
    protondb.reset_memory_cache()
    assert protondb.get_cached_summary(100) == protondb.ProtonDbSummary(100, "silver", 5)
