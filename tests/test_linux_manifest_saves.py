"""Newest current save time across extra save directories."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from home2play import save_discovery, save_sync


def test_newest_save_mtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    extra = tmp_path / "cloud"
    extra.mkdir()
    old, new = extra / "a.sav", extra / "b.sav"
    old.write_text("a", encoding="utf-8")
    new.write_text("b", encoding="utf-8")
    os.utime(old, (1000, 1000))
    os.utime(new, (5000, 5000))
    monkeypatch.setattr(save_discovery, "EXTRA_SECTIONS", (*save_discovery.EXTRA_SECTIONS, "testcloud"))
    got = save_sync.newest_save_mtime(tmp_path / "nopfx", "", extra_dirs=[("testcloud", extra)])
    assert got == 5000
