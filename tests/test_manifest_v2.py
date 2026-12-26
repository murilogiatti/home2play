"""Tests for the per-game manifest schema v2 (library-relative paths) and v1 compatibility."""

from __future__ import annotations

import json
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import pytest

from home2play import artwork, library, manifest, standalone, standalone_model, steam_paths
from home2play.cleanup import find_cleanup_candidates
from home2play.manifest import (
    MANIFEST_V2,
    decode_path,
    encode_path,
    read_manifest_fields,
)
from home2play.steam_paths import SteamPaths


@contextmanager
def _library(games_dir: Path, apps_dir: Path) -> Iterator[None]:
    with (
        mock.patch.object(standalone_model, "GAMES_DIR", games_dir),
        mock.patch.object(standalone_model, "PREFIXES_DIR", games_dir / ".prefixes"),
        mock.patch.object(standalone_model, "APPLICATIONS_DIR", apps_dir),
        mock.patch.dict("os.environ", {"HOME2PLAY_GAMES_DIR": ""}),
    ):
        yield


def _make_source_game(root: Path, name: str = "My Game") -> Path:
    src = root / "Downloads" / name
    src.mkdir(parents=True)
    (src / "game.exe").write_bytes(b"MZ")
    return src


def test_install_writes_v2_with_relative_paths(tmp_path: Path) -> None:
    games_dir = tmp_path / "Games"
    src = _make_source_game(tmp_path)
    with _library(games_dir, tmp_path / "applications"):
        game = standalone.install_standalone_game(
            "My Game",
            src / "game.exe",
            src,
            proton_name="GE-Proton11-1",
            source={"kind": "folder", "origin": str(src)},
        )
        manifest = game.game_dir / MANIFEST_V2
        assert manifest.is_file()
        data = json.loads(manifest.read_text(encoding="utf-8"))
        assert data["schema"] == 2
        assert data["game"] == {"dir": "My Game", "exe": "game.exe"}
        assert data["prefix"]["path"] == ".prefixes/My Game"
        assert data["created"]["launch_script"] == "My Game/launch.sh"
        assert data["runtime"]["proton"] == {"mode": "pinned", "name": "GE-Proton11-1"}
        assert data["source"]["kind"] == "folder"
        assert len(data["created"]["desktop_files"]) == 1
        assert game.uid == data["id"]

        listed = standalone.list_standalone_games()
        assert [g.uid for g in listed] == [game.uid]
        assert listed[0].prefix_dir.resolve() == game.prefix_dir.resolve()

        updated = standalone.update_standalone_launch_options(
            game.game_dir, launch_options="gamemoderun %command%"
        )
        again = json.loads(manifest.read_text(encoding="utf-8"))
        assert updated.uid == game.uid
        assert again["id"] == data["id"]
        assert again["created_at"] == data["created_at"]
        assert again["runtime"]["launch_options"] == "gamemoderun %command%"


def test_list_ignores_native_linux_manifest(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    games_dir = tmp_path / "Games"
    src = _make_source_game(tmp_path)
    with _library(games_dir, tmp_path / "applications"):
        game = standalone.install_standalone_game("My Game", src / "game.exe", src)
        manifest = game.game_dir / MANIFEST_V2
        assert [g.uid for g in standalone.list_standalone_games()] == [game.uid]
        data = json.loads(manifest.read_text(encoding="utf-8"))
        data["game"]["native_linux"] = True
        manifest.write_text(json.dumps(data), encoding="utf-8")
        assert standalone.list_standalone_games() == []
        assert any(
            record.levelname == "WARNING" and str(manifest) in record.getMessage()
            for record in caplog.records
        )


def test_v2_library_survives_new_mount_point(tmp_path: Path) -> None:
    old_games = tmp_path / "old" / "Games"
    src = _make_source_game(tmp_path)
    with _library(old_games, tmp_path / "applications"):
        game = standalone.install_standalone_game("My Game", src / "game.exe", src)
        assert game.prefix_dir.is_dir()

    new_games = tmp_path / "new" / "Games"
    new_games.parent.mkdir()
    shutil.move(str(old_games), str(new_games))
    with _library(new_games, tmp_path / "applications"):
        loaded = standalone._load_manifest(new_games / "My Game" / MANIFEST_V2)
    assert loaded is not None
    assert loaded.exe_path == (new_games / "My Game" / "game.exe").resolve()
    assert loaded.prefix_dir == (new_games / ".prefixes" / "My Game").resolve()


def test_cleanup_protects_prefix_recorded_only_in_v2(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    games_dir = home_dir / "home2play" / "Games"
    prefixes_dir = games_dir / ".prefixes"
    game_dir = games_dir / "Active"
    game_dir.mkdir(parents=True)
    (game_dir / "game.exe").write_bytes(b"MZ")
    active_prefix = prefixes_dir / "uid-1234"  # name unrelated to the game folder
    (active_prefix / "drive_c" / "users").mkdir(parents=True)
    (game_dir / MANIFEST_V2).write_text(
        json.dumps({
            "schema": 2,
            "id": "uid-1234",
            "name": "Active",
            "game": {"dir": "Active", "exe": "game.exe"},
            "prefix": {"path": ".prefixes/uid-1234"},
        }),
        encoding="utf-8",
    )
    orphan = prefixes_dir / "Orphan"
    (orphan / "drive_c" / "users").mkdir(parents=True)

    steam_root = tmp_path / "Steam"
    userdata = steam_root / "userdata" / "1"
    for d in (userdata / "config" / "grid", steam_root / "config", steam_root / "steamapps" / "compatdata"):
        d.mkdir(parents=True)
    paths = SteamPaths(
        steam_root=steam_root,
        user_id="1",
        userdata_dir=userdata,
        shortcuts_vdf=userdata / "config" / "shortcuts.vdf",
        grid_dir=userdata / "config" / "grid",
        config_vdf=steam_root / "config" / "config.vdf",
        compatdata_dir=steam_root / "steamapps" / "compatdata",
    )
    found = {c.path.resolve() for c in find_cleanup_candidates(paths, extra_external_roots=[prefixes_dir], home_dir=home_dir)}
    assert active_prefix.resolve() not in found
    assert orphan.resolve() in found


def test_path_encoding_rules(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    root.mkdir()
    assert encode_path(root / "Games" / "X", root) == "Games/X"
    assert decode_path("Games/X", root) == root / "Games" / "X"
    assert encode_path(Path.home() / ".local" / "a.desktop", None) == "~/.local/a.desktop"
    assert decode_path("~/.local/a.desktop", None) == Path.home() / ".local" / "a.desktop"
    for bad in ("../escape", "Games/../../x", "~/../etc"):
        with pytest.raises(ValueError):
            decode_path(bad, root)
    with pytest.raises(ValueError):
        decode_path("Games/X", None)


def test_v2_rejects_escaping_exe(tmp_path: Path) -> None:
    game_dir = tmp_path / "Games" / "Evil"
    game_dir.mkdir(parents=True)
    (game_dir / MANIFEST_V2).write_text(
        json.dumps({
            "schema": 2,
            "game": {"dir": "Evil", "exe": "../../outside.exe"},
            "prefix": {"path": ".prefixes/Evil"},
        }),
        encoding="utf-8",
    )
    assert read_manifest_fields(game_dir / MANIFEST_V2) is None


def test_manifest_future_schema_readable_and_protected_from_downgrade(tmp_path: Path) -> None:
    gdir = tmp_path / "Games" / "FutureGame"
    gdir.mkdir(parents=True)
    (gdir / "game.exe").write_bytes(b"MZ")
    mpath = gdir / manifest.MANIFEST_V2
    mpath.write_text(json.dumps({
        "schema": 3,
        "id": "fut-1",
        "name": "Future Game",
        "game": {"dir": "Games/FutureGame", "exe": "game.exe"},
        "prefix": {"path": "Prefixes/FutureGame", "location": "library"},
        "runtime": {"proton": {"mode": "default", "name": ""}},
        "created": {"desktop_files": ["a.desktop", "b.desktop"]},
        "future_feature": {"enabled": True},
    }))

    fields = manifest.read_manifest_fields(mpath)
    assert fields is not None
    assert fields["schema"] == 3
    assert fields["meta"]["read_only_future"] is True
    assert fields["meta"]["_extra_top"] == {"future_feature": {"enabled": True}}

    # Writing back must be refused so older DeckInstall never downgrades schema 3 -> 2
    with pytest.raises(ValueError, match="newer schema 3"):
        manifest.write_manifest_v2(fields, tmp_path)


def test_manifest_sanitizes_traversal_uid_and_desktop_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    apps = tmp_path / "apps"
    desk = tmp_path / "desktop"
    apps.mkdir()
    desk.mkdir()
    monkeypatch.setattr(standalone_model, "get_applications_dir", lambda: apps)
    monkeypatch.setattr(standalone_model, "get_desktop_dir", lambda: desk)

    evil_target = tmp_path / ".bashrc"
    evil_target.write_text("# keep me safe\n", encoding="utf-8")

    game_dir = tmp_path / "Games" / "EvilGame"
    game_dir.mkdir(parents=True)
    exe = game_dir / "game.exe"
    exe.write_bytes(b"MZ")
    prefix_dir = game_dir / "prefix"
    prefix_dir.mkdir()
    launch_sh = game_dir / "launch.sh"
    launch_sh.write_text("#!/bin/sh\n", encoding="utf-8")

    raw = {
        "schema": 2,
        "id": "../../../escape",
        "name": "EvilGame",
        "game": {"dir": "Games/EvilGame", "exe": "game.exe"},
        "prefix": {"path": str(prefix_dir)},
        "cache": {"path": ""},
        "proton": {"name": "GE-Proton"},
        "runtime": {"winedlloverrides": "", "launch_options": ""},
        "created": {
            "launch_script": str(launch_sh),
            "desktop_files": [str(evil_target)],
            "desktop_shortcuts": [str(evil_target)],
        },
        "source": {},
    }
    mf = game_dir / manifest.MANIFEST_V2
    mf.write_text(json.dumps(raw), encoding="utf-8")

    loaded = standalone._load_manifest(mf)
    assert loaded is not None
    assert loaded.uid == ""
    assert loaded.desktop_file.parent == apps
    assert loaded.desktop_shortcut is None

    # Even if someone mutates desktop_file directly, refresh_integration_files refuses out-of-bounds targets.
    loaded.desktop_file = evil_target
    standalone.refresh_integration_files(loaded)
    assert evil_target.read_text(encoding="utf-8") == "# keep me safe\n"


def test_medium_safety_guards_manifest_artwork_steam_root_and_empty_library_root(tmp_path: Path) -> None:
    # [M-03] manifest.library_root_for refuses traversing to "/"
    assert manifest.library_root_for(Path("/a/b"), "Games/One/Two/Three") is None

    # [M-05] artwork.download_steam_artwork rejects symlinked grid_dir
    real_grid = tmp_path / "real_grid"
    real_grid.mkdir()
    link_grid = tmp_path / "link_grid"
    link_grid.symlink_to(real_grid)
    with pytest.raises(OSError, match="symlink"):
        artwork.download_steam_artwork(620, 123456, link_grid)

    # [M-06] steam_paths.find_steam_root skips empty native userdata and finds active Flatpak Steam
    empty_native = Path.home() / ".local" / "share" / "Steam" / "userdata"
    empty_native.mkdir(parents=True)
    flatpak_steam = (
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / ".local" / "share" / "Steam"
    )
    (flatpak_steam / "userdata" / "55555" / "config").mkdir(parents=True)
    assert steam_paths.find_steam_root() == flatpak_steam

    # [B-08] library.discover_libraries skips registry entries with root=""
    library.ensure_library(library.internal_library_root(), internal=True)
    reg = json.loads(library.registry_path().read_text(encoding="utf-8"))
    reg["libraries"]["corrupt-empty"] = {"root": "", "label": "Broken", "internal": False, "games": []}
    library.registry_path().write_text(json.dumps(reg), encoding="utf-8")
    libs = library.discover_libraries()
    assert all(lib.id != "corrupt-empty" and str(lib.root) for lib in libs)
