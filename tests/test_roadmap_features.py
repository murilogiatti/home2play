"""Tests for v0.61 roadmap features: archives in Add, portals, ProtonDB, status/notes, DLL editor, HDR/Wayland."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from home2play import extractor, game_links, launch_presets, library_extras, protondb


class _MemSettings:
    def __init__(self) -> None:
        self._data: dict[str, Any] = {}

    def value(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def setValue(self, key: str, value: Any) -> None:  # noqa: N802
        self._data[key] = value


def test_build_game_links_includes_all_eight_portals_with_appid_and_five_without() -> None:
    with_id = game_links.build_game_links("Hollow Knight: Silksong", 1030300)
    assert [link.key for link in with_id] == [
        "protondb",
        "steamdb",
        "sharedeck",
        "pcgamingwiki",
        "howlongtobeat",
        "areweanticheatyet",
        "steamdeckhq",
        "nexusmods",
    ]
    assert with_id[0].url == "https://www.protondb.com/app/1030300"
    assert with_id[1].url == "https://steamdb.info/app/1030300/"
    assert with_id[2].url == "https://sharedeck.games/apps/1030300"
    assert "Hollow+Knight" in with_id[3].url

    without_id = game_links.build_game_links("My Game", None)
    assert [link.key for link in without_id] == [
        "pcgamingwiki",
        "howlongtobeat",
        "areweanticheatyet",
        "steamdeckhq",
        "nexusmods",
    ]


def test_library_extras_status_and_notes_roundtrip_and_validation() -> None:
    s = _MemSettings()
    key = "standalone:/games/example"
    assert library_extras.game_status(s, key) == ""
    assert library_extras.set_game_status(s, key, "playing") == "playing"
    assert library_extras.game_status(s, key) == "playing"
    assert library_extras.set_game_status(s, key, "") == ""
    assert key not in library_extras.status_table(s)
    with pytest.raises(ValueError):
        library_extras.set_game_status(s, key, "invalid")

    assert library_extras.set_game_note(s, key, "  needs dxvk  ") == "needs dxvk"
    assert library_extras.game_note(s, key) == "needs dxvk"
    assert library_extras.set_game_note(s, key, "   ") == ""
    assert key not in library_extras.notes_table(s)


def test_protondb_fetch_and_disk_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(protondb, "cache_dir", lambda: tmp_path)
    protondb.reset_memory_cache()

    class _Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def iter_content(self, chunk_size: int = 8192):
            yield json.dumps({"tier": "platinum", "total": 420}).encode()

    calls = 0

    def fake_get(url: str, **_kwargs):
        nonlocal calls
        calls += 1
        assert url.endswith("/1245620.json")
        return _Resp()

    monkeypatch.setattr(protondb.requests, "get", fake_get)
    summary = protondb.fetch_protondb_summary(1245620)
    assert summary == protondb.ProtonDbSummary(appid=1245620, tier="platinum", total=420)
    assert protondb.tier_badge_kind("platinum") == "ok"
    assert protondb.tier_label("platinum") == "Platinum"
    assert calls == 1

    # Second call hits cache without network
    protondb.reset_memory_cache()
    cached = protondb.fetch_protondb_summary(1245620)
    assert cached == summary
    assert calls == 1


def test_extract_game_archive_zip_and_space_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    arc = tmp_path / "GamePack.zip"
    with zipfile.ZipFile(arc, "w") as zf:
        zf.writestr("GamePack/Game.exe", b"MZ" + b"\x00" * 64)
        zf.writestr("GamePack/data.pak", b"payload")
    dest_root = tmp_path / "Games"

    out = extractor.extract_game_archive(arc, dest_root, "GamePack")
    assert out == dest_root / "GamePack"
    assert (out / "Game.exe").is_file()
    assert (out / "data.pak").read_bytes() == b"payload"

    # Rejects .rar
    rar = tmp_path / "archive.rar"
    rar.write_bytes(b"Rar!")
    assert not extractor.is_supported_game_archive(rar)
    with pytest.raises(RuntimeError):
        extractor.extract_game_archive(rar, dest_root, "RarGame")

    # Rejects when disk space is below uncompressed size + margin
    monkeypatch.setattr(extractor.shutil, "disk_usage", lambda _p: type("U", (), {"free": 1024})())
    with pytest.raises(RuntimeError):
        extractor.extract_game_archive(arc, dest_root, "GamePack2")


def test_launch_presets_hdr_wayland_and_dll_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(launch_presets, "has_hdr_wsi_layer", lambda: True)
    opts = launch_presets.apply_presets("%command%", hdr=True, wayland=True)
    assert "PROTON_ENABLE_HDR=1" in opts
    assert "DXVK_HDR=1" in opts
    assert "ENABLE_HDR_WSI=1" in opts
    assert "PROTON_ENABLE_WAYLAND=1" in opts
    parsed = launch_presets.parse_presets(opts)
    assert parsed["hdr"] is True and parsed["wayland"] is True

    # Turning HDR off cleans ENABLE_HDR_WSI=1 too
    opts_off = launch_presets.apply_presets(opts, hdr=False, wayland=False)
    assert "PROTON_ENABLE_HDR=1" not in opts_off
    assert "DXVK_HDR=1" not in opts_off
    assert "ENABLE_HDR_WSI=1" not in opts_off
    assert "PROTON_ENABLE_WAYLAND=1" not in opts_off

    assert not launch_presets.proton_supports_wayland("UMU-Proton-11.0-1")
    assert launch_presets.proton_supports_wayland("GE-Proton10-8")
    assert launch_presets.proton_supports_wayland("proton-cachyos-10")
    assert launch_presets.parse_winedlloverrides("dinput8=n,b;dxgi=n") == [("dinput8", "n,b"), ("dxgi", "n")]
