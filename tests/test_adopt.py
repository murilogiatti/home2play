"""Phase 5: adopting games from Hydra, Heroic, Lutris, Bottles, umu, Steam shortcuts and loose folders."""

from __future__ import annotations

import errno
import json
import os
import sqlite3
import stat
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

import pytest
import vdf
from conftest import pe_exe_bytes

from home2play import (
    adopt,
    adopt_exec,
    adopt_plan,
    launcher_scan,
    library,
    operations,
    standalone,
    standalone_launch,
    standalone_model,
    steam_vdf,
)
from home2play.manifest import MANIFEST_V2, find_manifest
from home2play.steam_paths import SteamPaths

EXE = pe_exe_bytes(extra=b"\0" * 64)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    return h


def _game(folder: Path, exe_name: str = "game.exe") -> Path:
    exe = folder / exe_name
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(EXE)
    (folder / "data.pak").write_bytes(b"x" * 1000)
    return exe


def _prefix(prefix: Path, save: str = "progress", steam_layout: bool = False) -> Path:
    root = prefix / "pfx" if steam_layout else prefix
    saves = root / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game"
    saves.mkdir(parents=True)
    (saves / "slot1.sav").write_text(save, encoding="utf-8")
    (root / "system.reg").write_text("WINE REGISTRY", encoding="utf-8")
    (root / "dosdevices").mkdir()
    (root / "dosdevices" / "c:").symlink_to("../drive_c")
    if steam_layout:
        (prefix / "version").write_text("10.0-1\n", encoding="utf-8")
    return saves / "slot1.sav"


def _heroic(home: Path, entries: list[tuple[str, str, Path, Path | None]]) -> None:
    cfg = home / ".config" / "heroic"
    (cfg / "gog_store").mkdir(parents=True)
    (cfg / "GamesConfig").mkdir()
    installed = []
    for app, title, game_dir, prefix in entries:
        installed.append(
            {"appName": app, "title": title, "install_path": str(game_dir), "executable": "game.exe", "platform": "windows"}
        )
        conf = {"winePrefix": str(prefix) if prefix else "", "wineVersion": {"name": "GE-Proton9-20", "type": "proton"}}
        (cfg / "GamesConfig" / f"{app}.json").write_text(json.dumps({app: conf}), encoding="utf-8")
    (cfg / "gog_store" / "installed.json").write_text(json.dumps({"installed": installed}), encoding="utf-8")


def _steam(root: Path) -> SteamPaths:
    userdata = root / "userdata" / "42"
    for d in (userdata / "config" / "grid", root / "config", root / "steamapps" / "compatdata"):
        d.mkdir(parents=True, exist_ok=True)
    return SteamPaths(
        steam_root=root,
        user_id="42",
        userdata_dir=userdata,
        shortcuts_vdf=userdata / "config" / "shortcuts.vdf",
        grid_dir=userdata / "config" / "grid",
        config_vdf=root / "config" / "config.vdf",
        compatdata_dir=root / "steamapps" / "compatdata",
    )


def _only(cands: list[adopt.AdoptionCandidate], kind: str) -> adopt.AdoptionCandidate:
    found = [c for c in cands if c.kind == kind]
    assert len(found) == 1, found
    return found[0]


def _manifest(game_dir: Path) -> dict:
    return json.loads((game_dir / MANIFEST_V2).read_text(encoding="utf-8"))


# --- Lutris slug ------------------------------------------------------------------------------


def test_lutris_yaml_named_by_configpath_gets_real_slug(home: Path) -> None:
    games = home / ".config" / "lutris" / "games"
    games.mkdir(parents=True)
    exe = _game(home / "Games" / "celeste")
    (games / "celeste-1612345678.yml").write_text(f"game:\n  exe: {exe}\nwine:\n  version: lutris-GE-Proton8-26\n")

    [g] = launcher_scan._scan_lutris(home)

    assert g.launch_cmd == ["lutris", "lutris:rungame/celeste"]
    assert g.name == "Celeste"
    assert g.runtime == "lutris-GE-Proton8-26"


def test_lutris_database_row_names_the_yaml_and_runs_by_id(home: Path) -> None:
    games = home / ".config" / "lutris" / "games"
    games.mkdir(parents=True)
    exe = _game(home / "Games" / "hk")
    (games / "hollow-knight-1700000000.yml").write_text(f"game:\n  exe: {exe}\n")
    db = home / ".local" / "share" / "lutris" / "pga.db"
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE games (id INTEGER, name TEXT, slug TEXT, runner TEXT, directory TEXT, "
        "configpath TEXT, installed INTEGER)"
    )
    conn.execute(
        "INSERT INTO games VALUES (7, 'Hollow Knight', 'hollow-knight', 'wine', '', 'hollow-knight-1700000000', 1)"
    )
    conn.commit()
    conn.close()

    [g] = launcher_scan._scan_lutris(home)

    assert g.name == "Hollow Knight"
    assert g.launch_cmd == ["lutris", "lutris:rungameid/7"]
    assert g.game_id == "7"


# --- discovery --------------------------------------------------------------------------------


def test_each_source_kind_is_detected(home: Path) -> None:
    # Heroic (GOG)
    h_exe = _game(home / "Games" / "Heroic" / "Hades")
    h_pfx = home / "Games" / "Heroic" / "Prefixes" / "Hades"
    _prefix(h_pfx)
    _heroic(home, [("1234", "Hades", h_exe.parent, h_pfx)])
    # Lutris: game installed inside its prefix
    l_pfx = home / "Games" / "lutris-game"
    l_exe = _game(l_pfx / "drive_c" / "Program Files" / "Lutris Game")
    _prefix(l_pfx)
    lg = home / ".config" / "lutris" / "games"
    lg.mkdir(parents=True)
    (lg / "lutris-game-1700000001.yml").write_text(f"game:\n  exe: {l_exe}\n  prefix: {l_pfx}\n")
    # Bottles
    b_dir = home / ".local" / "share" / "bottles" / "bottles" / "B1"
    b_exe = _game(b_dir / "drive_c" / "Games" / "Bottled")
    _prefix(b_dir)
    (b_dir / "bottle.yml").write_text(
        "Name: B1\nRunner: soda-7.0\nExternal_Programs:\n  p1:\n    name: Bottled\n"
        "    path: 'C:\\Games\\Bottled\\game.exe'\n"
    )
    # Hydra: a game left inside drive_c of its prefix
    hy_pfx = home / ".config" / "hydralauncher" / "wine-prefixes" / "2405060"
    _game(hy_pfx / "drive_c" / "Games" / "Repacked")
    _prefix(hy_pfx)
    # umu: prefix without a recognizable game
    umu_pfx = home / "Games" / "umu" / "umu-1245620"
    _prefix(umu_pfx)

    cands = adopt.find_adoption_candidates(home=home)

    heroic = _only(cands, adopt.HEROIC)
    assert heroic.prefix_dir == h_pfx and heroic.proton_hint == "GE-Proton9-20" and heroic.store == "gog"
    hints = adopt._saves_hints(heroic.prefix_dir)
    assert hints and hints[0].name == "Saved Games"
    lutris = _only(cands, adopt.LUTRIS)
    assert lutris.in_drive_c and lutris.game_dir == l_exe.parent
    bottles = _only(cands, adopt.BOTTLES)
    assert bottles.in_drive_c and bottles.game_dir == b_exe.parent and bottles.runtime == "soda-7.0"
    hydra = _only(cands, adopt.HYDRA)
    assert hydra.in_drive_c and hydra.game_dir == hy_pfx / "drive_c" / "Games" / "Repacked"
    umu = _only(cands, adopt.UMU)
    assert umu.exe is None and adopt.W_NEEDS_GAME_FOLDER in umu.warnings and umu.steam_appid == 1245620
    assert adopt.plan_adoption(umu).blockers == [adopt.B_NEEDS_GAME_FOLDER]

    picked = adopt.candidate_with_folder(umu, _game(home / "Loose" / "Sekiro").parent)
    assert picked.exe is not None and picked.exe.name == "game.exe" and picked.name == "Sekiro"
    assert adopt.W_NEEDS_GAME_FOLDER not in picked.warnings


def test_hydra_database_record_is_read(home: Path) -> None:
    exe = _game(home / "abzim" / "KIBORG", "Kiborg.exe")
    _game(home / "abzim" / "Other")  # several games: abzim is a container, not the game folder
    db = home / ".config" / "hydralauncher" / "hydra-db"
    db.mkdir(parents=True)
    rec = {"objectId": "2405060", "title": "KIBORG", "shop": "steam", "executablePath": str(exe), "isDeleted": False}
    gone = {"objectId": "1", "title": "Gone", "shop": "steam", "executablePath": str(exe), "isDeleted": True}
    (db / "000003.log").write_bytes(
        b"\x01\x02!games!steam:2405060\x00\x10" + json.dumps(rec).encode()
        + b"\x00!games!steam:1\x05" + json.dumps(gone).encode()
        + b"\x00!games!steam:1\x05" + json.dumps(gone).encode()
    )

    c = _only(adopt.find_adoption_candidates(home=home), adopt.HYDRA)

    assert c.name == "KIBORG" and c.exe == exe and c.game_dir == exe.parent
    assert c.steam_appid == 2405060 and c.prefix_dir is None and adopt.W_NO_PREFIX in c.warnings


def test_steam_shortcut_detected_and_managed_games_skipped(home: Path) -> None:
    paths = _steam(home / ".steam" / "steam")
    exe = _game(home / "Games" / "OldShortcut")
    _game(home / "Games" / "Other")
    appid = steam_vdf.add_or_update_shortcut(paths, app_name="Old Shortcut", exe_path=exe)
    _prefix(paths.compatdata_dir / str(appid), steam_layout=True)
    # A game DeckInstall already manages is not offered again.
    managed_exe = _game(home / "Elsewhere" / "Managed")
    standalone.install_standalone_game("Managed", managed_exe, managed_exe.parent, keep_in_place=True)
    steam_vdf.add_or_update_shortcut(paths, app_name="Managed", exe_path=managed_exe.parent / "launch.sh")

    cands = adopt.find_adoption_candidates(home=home, paths=paths)

    c = _only(cands, adopt.STEAM)
    assert c.shortcut_appid == appid and c.prefix_dir == paths.compatdata_dir / str(appid)
    assert [x.name for x in cands] == ["Old Shortcut"]


# --- adopt: move, not copy --------------------------------------------------------------------


def _heroic_candidate(home: Path, name: str = "Hades") -> tuple[adopt.AdoptionCandidate, Path, Path]:
    exe = _game(home / "Games" / "Heroic" / name)
    pfx = home / "Games" / "Heroic" / "Prefixes" / name
    _prefix(pfx)
    _heroic(home, [("1234", name, exe.parent, pfx)])
    return _only(adopt.find_adoption_candidates(home=home), adopt.HEROIC), exe, pfx


def test_adopt_moves_game_and_prefix_and_writes_manifest(home: Path) -> None:
    c, exe, pfx = _heroic_candidate(home)
    save = pfx / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game" / "slot1.sav"
    game_inode, save_inode = exe.stat().st_ino, save.stat().st_ino
    snaps: list[tuple[Path, str]] = []

    plan = adopt.plan_adoption(c)
    assert plan.ok and plan.prefix_action == "move" and all(m.same_fs for m in plan.moves)
    assert [m.what for m in plan.moves] == ["game", "prefix"]
    steps: list[str] = []
    result = adopt.adopt(plan, steps.append, lambda p, n, r, k: snaps.append((p, r)) or None)
    receipt, = operations.list_receipts()
    assert receipt["type"] == "install" and receipt["title"] == result.game.name
    assert {item["path"] for item in receipt["items"]} == {str(result.game.game_dir), str(result.game.prefix_dir)}
    assert not list(operations.journal_dir("install").glob("*.json"))

    lib = library.internal_library_root()
    game = result.game
    assert game.game_dir == lib / "Games" / "Hades" and game.prefix_dir == lib / "Prefixes" / game.uid
    assert not exe.parent.exists() and not pfx.exists()  # moved, not copied
    assert game.exe_path.stat().st_ino == game_inode
    new_save = game.prefix_dir / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game" / "slot1.sav"
    assert new_save.stat().st_ino == save_inode and new_save.read_text() == "progress"
    assert os.readlink(game.prefix_dir / "drive_c" / ".." / "dosdevices" / "c:") == "../drive_c"
    assert snaps == [(pfx, "adopt")]
    assert steps[0] == adopt.STEP_SNAPSHOT and steps[-1] == adopt.STEP_DONE

    m = _manifest(game.game_dir)
    assert m["game"]["dir"] == "Games/Hades" and m["game"]["exe"] == "game.exe"
    assert m["prefix"]["path"] == f"Prefixes/{game.uid}"
    assert m["source"]["kind"] == "adopted" and m["source"]["origin"] == "heroic"
    assert m["source"]["store"] == "gog" and m["source"]["codename"] == "1234"
    assert m["source"]["original_prefix"] == "~/Games/Heroic/Prefixes/Hades"
    assert (game.game_dir / "launch.sh").is_file() and game.desktop_file.is_file()
    assert [g.name for g in standalone.list_standalone_games()] == ["Hades"]
    # The launcher's own config is left untouched.
    assert (home / ".config" / "heroic" / "GamesConfig" / "1234.json").is_file()


def test_adopt_keep_in_place_only_moves_prefix(home: Path) -> None:
    c, exe, pfx = _heroic_candidate(home)
    plan = adopt.plan_adoption(c, options=adopt.AdoptOptions(move_game=False))
    assert [m.what for m in plan.moves] == ["prefix"]

    game = adopt.adopt(plan).game

    assert game.game_dir == exe.parent and exe.is_file() and not pfx.exists()
    assert _manifest(exe.parent)["prefix"]["path"].endswith(f"Prefixes/{game.uid}")


def test_cross_device_move_copies_then_removes_source(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, exe, pfx = _heroic_candidate(home)
    devs = iter(range(1000))
    monkeypatch.setattr(adopt_plan, "_dev", lambda p: next(devs))
    plan = adopt.plan_adoption(c)
    assert not any(m.same_fs for m in plan.moves) and plan.bytes_to_copy > 1000 and plan.free_bytes

    def exdev(src: object, dst: object) -> None:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "rename", exdev)
    game = adopt.adopt(plan).game

    assert not exe.parent.exists() and not pfx.exists()
    assert game.exe_path.read_bytes() == EXE
    assert os.readlink(game.prefix_dir / "dosdevices" / "c:") == "../drive_c"  # symlinks kept as links


def test_cross_device_without_space_is_blocked(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, _, _ = _heroic_candidate(home)
    devs = iter(range(1000))
    monkeypatch.setattr(adopt_plan, "_dev", lambda p: next(devs))
    monkeypatch.setattr(adopt.shutil, "disk_usage", lambda p: type("U", (), {"free": 10})())
    plan = adopt.plan_adoption(c)
    assert adopt.B_NO_SPACE in plan.blockers
    with pytest.raises(adopt.AdoptionError):
        adopt.adopt(plan)


def test_rollback_on_failure_leaves_source_intact(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, exe, pfx = _heroic_candidate(home)
    before = set(home.rglob("*"))
    plan = adopt.plan_adoption(c)

    def boom(**kwargs: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(adopt_exec, "install_standalone_game", boom)
    with pytest.raises(adopt.AdoptionError) as err:
        adopt.adopt(plan)

    assert err.value.rolled_back and not err.value.problems
    after = set(home.rglob("*"))
    saves = home / "home2play" / "saves"
    assert before <= after
    assert all(path == saves.parent or path.is_relative_to(saves) for path in after - before)
    assert len(list((saves / "snapshots").rglob("*.zip"))) == 1
    assert (pfx / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game" / "slot1.sav").read_text() == "progress"
    lib = library.internal_library_root()
    assert not any((lib / "Games").iterdir()) and not any((lib / "Prefixes").iterdir())


def test_snapshot_failure_changes_nothing(home: Path) -> None:
    c, exe, pfx = _heroic_candidate(home)

    def fail(*a: object) -> None:
        raise OSError("no space for the snapshot")

    with pytest.raises(adopt.AdoptionError):
        adopt.adopt(adopt.plan_adoption(c), snapshot_fn=fail)
    assert exe.is_file() and pfx.is_dir()


# --- shared / symlinked prefixes --------------------------------------------------------------


def test_shared_prefix_is_not_moved_saves_are_copied(home: Path) -> None:
    shared = home / "Games" / "Heroic" / "Prefixes" / "default"
    _prefix(shared, save="shared-save")
    a = _game(home / "Games" / "Heroic" / "A")
    b = _game(home / "Games" / "Heroic" / "B")
    _heroic(home, [("a", "A", a.parent, shared), ("b", "B", b.parent, shared)])
    c = next(x for x in adopt.find_adoption_candidates(home=home) if x.name == "A")
    assert c.prefix_shared and adopt.W_SHARED_PREFIX in c.warnings

    plan = adopt.plan_adoption(c)
    assert plan.prefix_action == "copy_saves" and [m.what for m in plan.moves] == ["game"]
    result = adopt.adopt(plan)

    assert shared.is_dir() and (shared / "system.reg").is_file()
    copied = result.game.prefix_dir / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game" / "slot1.sav"
    assert result.saves_copied == 1 and copied.read_text() == "shared-save"
    assert (shared / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game" / "slot1.sav").is_file()


def test_symlinked_prefix_is_refused(home: Path) -> None:
    real = home / "elsewhere" / "pfx"
    _prefix(real)
    link = home / "Games" / "Heroic" / "Prefixes" / "Linked"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    exe = _game(home / "Games" / "Heroic" / "Linked")
    _heroic(home, [("l", "Linked", exe.parent, link)])
    c = _only(adopt.find_adoption_candidates(home=home), adopt.HEROIC)
    assert adopt.W_SYMLINK_PREFIX in c.warnings

    plan = adopt.plan_adoption(c)
    assert plan.prefix_action == "new" and [m.what for m in plan.moves] == ["game"]
    game = adopt.adopt(plan).game

    assert link.is_symlink() and (real / "system.reg").is_file()
    assert not (game.prefix_dir / "drive_c" / "users").exists()  # nothing read through the link


# --- Hydra: recover a game left in drive_c ----------------------------------------------------


def _hydra_drive_c(home: Path) -> tuple[adopt.AdoptionCandidate, Path, Path]:
    pfx = home / ".config" / "hydralauncher" / "wine-prefixes" / "2405060"
    exe = _game(pfx / "drive_c" / "Games" / "Repacked" / "bin", "Repacked.exe")
    _prefix(pfx)
    (pfx / "drive_c" / "Program Files" / "Common Files").mkdir(parents=True)
    return _only(adopt.find_adoption_candidates(home=home), adopt.HYDRA), exe, pfx


def test_hydra_game_in_drive_c_is_recovered(home: Path) -> None:
    c, exe, pfx = _hydra_drive_c(home)
    assert c.game_dir == pfx / "drive_c" / "Games" / "Repacked"

    plan = adopt.plan_adoption(c, options=adopt.AdoptOptions(move_game=False))  # forced out of drive_c
    assert [m.what for m in plan.moves] == ["game", "prefix"]
    game = adopt.adopt(plan).game

    lib = library.internal_library_root()
    assert game.game_dir == lib / "Games" / "Repacked"
    assert game.exe_path == game.game_dir / "bin" / "Repacked.exe" and game.exe_path.is_file()
    assert not pfx.exists()
    assert not (game.prefix_dir / "drive_c" / "Games" / "Repacked").exists()
    assert (game.prefix_dir / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game" / "slot1.sav").is_file()
    m = _manifest(game.game_dir)
    assert m["game"]["exe"] == "bin/Repacked.exe" and m["source"]["origin"] == "hydra"


def test_hydra_rollback_puts_game_back_into_drive_c(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, exe, pfx = _hydra_drive_c(home)
    plan = adopt.plan_adoption(c)
    monkeypatch.setattr(adopt_exec, "install_standalone_game", lambda **k: (_ for _ in ()).throw(RuntimeError("x")))

    with pytest.raises(adopt.AdoptionError) as err:
        adopt.adopt(plan)

    assert err.value.rolled_back
    assert exe.read_bytes() == EXE and (pfx / "system.reg").is_file()


# --- Steam shortcuts --------------------------------------------------------------------------


def _steam_candidate(home: Path) -> tuple[adopt.AdoptionCandidate, SteamPaths, int, Path]:
    paths = _steam(home / ".steam" / "steam")
    exe = _game(home / "Games" / "OldShortcut")
    _game(home / "Games" / "Other")
    appid = steam_vdf.add_or_update_shortcut(paths, app_name="Old Shortcut", exe_path=exe)
    _prefix(paths.compatdata_dir / str(appid), steam_layout=True)
    return _only(adopt.find_adoption_candidates(home=home, paths=paths), adopt.STEAM), paths, appid, exe


def test_steam_prefix_layout_is_converted_and_linked(home: Path) -> None:
    c, paths, appid, exe = _steam_candidate(home)
    compat = paths.compatdata_dir / str(appid)
    plan = adopt.plan_adoption(c)
    assert plan.prefix_layout == "steam" and adopt.W_STEAM_SHORTCUT_BREAKS in plan.warnings

    result = adopt.adopt(plan, paths=paths)

    pfx = result.game.prefix_dir
    assert (pfx / "drive_c" / "users").is_dir() and (pfx / "version").is_file()
    assert compat.is_symlink() and compat.resolve() == pfx.resolve() and os.readlink(pfx / "pfx") == "."
    assert result.steam_link == compat and not result.removed_from_steam
    assert _manifest(result.game.game_dir)["created"]["steam"]["shortcut_appid"] == appid
    assert [e.appid_u32 for e in steam_vdf.load_shortcuts(paths.shortcuts_vdf)] == [appid]  # config untouched


def test_steam_shortcut_removed_on_request(home: Path) -> None:
    c, paths, appid, _ = _steam_candidate(home)
    result = adopt.adopt(adopt.plan_adoption(c, options=adopt.AdoptOptions(remove_from_steam=True)), paths=paths)

    assert result.removed_from_steam and result.steam_link is None
    assert steam_vdf.load_shortcuts(paths.shortcuts_vdf) == []
    assert not (paths.compatdata_dir / str(appid)).exists()


def test_steam_rollback_restores_compatdata(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, paths, appid, exe = _steam_candidate(home)
    compat = paths.compatdata_dir / str(appid)
    monkeypatch.setattr(adopt_exec, "remove_shortcut", lambda p, a: False)

    with pytest.raises(adopt.AdoptionError) as err:
        adopt.adopt(adopt.plan_adoption(c, options=adopt.AdoptOptions(remove_from_steam=True)), paths=paths)

    assert err.value.rolled_back, err.value.problems
    assert exe.is_file() and not compat.is_symlink()
    assert (compat / "pfx" / "drive_c" / "users" / "steamuser").is_dir() and (compat / "version").is_file()
    assert not (compat / "pfx" / "version").exists()
    assert standalone.list_standalone_games() == []


# --- loose folder, exFAT --------------------------------------------------------------------


def test_loose_folder_and_exfat_library(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    exe = _game(home / "Downloads" / "Loose Game")
    c = adopt.candidate_from_folder(exe.parent)
    assert c.kind == adopt.FOLDER and c.exe == exe and adopt.W_NO_PREFIX in c.warnings

    disk = home / "media" / "sd" / "DeckInstall"
    disk.parent.mkdir(parents=True)
    monkeypatch.setattr(library, "fs_type_of", lambda p, table=None: "exfat" if "media" in str(p) else "ext4")
    plan = adopt.plan_adoption(c, library_root=disk)
    assert plan.prefix_location == "internal" and adopt.W_PREFIX_INTERNAL in plan.warnings
    game = adopt.adopt(plan).game

    assert game.game_dir == disk / "Games" / "Loose Game"
    assert game.prefix_dir == library.internal_library_root() / "Prefixes" / game.uid
    m = _manifest(game.game_dir)
    assert m["game"]["dir"] == "Games/Loose Game" and m["prefix"]["location"] == "internal"


def test_game_shipped_launch_sh_is_kept_and_restored_on_uninstall(home: Path) -> None:
    from home2play import uninstall

    c, exe, _pfx = _heroic_candidate(home)
    own = b"#!/bin/sh\n# the game's own launcher\n./game.exe \"$@\"\n"
    (exe.parent / "launch.sh").write_bytes(own)

    game = adopt.adopt(adopt.plan_adoption(c, options=adopt.AdoptOptions(move_game=False))).game

    script = game.game_dir / "launch.sh"
    backup = game.game_dir / "launch.sh.orig"
    assert backup.read_bytes() == own
    assert standalone.LAUNCHER_MARKER in script.read_text()
    assert _manifest(game.game_dir)["created"]["launch_script_backup"] == "~/Games/Heroic/Hades/launch.sh.orig"
    loaded = standalone.list_standalone_games()[0]
    assert loaded.meta["launch_script_backup"] == backup

    # Rewriting our launcher (presets, Proton) never touches the game's copy.
    standalone.refresh_integration_files(loaded)
    assert backup.read_bytes() == own

    plan = uninstall.plan_uninstall(loaded)
    uninstall.execute_uninstall(plan, [uninstall.SHORTCUTS])
    assert script.read_bytes() == own and not backup.exists()


def test_deckinstall_launch_sh_is_not_backed_up(home: Path) -> None:
    exe = _game(home / "Games" / "Native")
    game = standalone.install_standalone_game("Native", exe, exe.parent, keep_in_place=True)
    standalone.remove_standalone_game(game, delete_files=False, delete_prefix=False)
    # A leftover DeckInstall launcher (no manifest any more) is ours: overwritten, not kept.
    standalone._write_game_launcher(game)
    again = standalone.install_standalone_game("Native", exe, exe.parent, keep_in_place=True)
    assert "launch_script_backup" not in again.meta
    assert not (exe.parent / "launch.sh.orig").exists()


def test_adopt_rollback_restores_game_launch_sh(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    c, exe, pfx = _heroic_candidate(home)
    own = b"#!/bin/sh\necho mine\n"
    (exe.parent / "launch.sh").write_bytes(own)
    monkeypatch.setattr(adopt_exec, "import_prefix_saves", lambda *a: (_ for _ in ()).throw(OSError("boom")))
    plan = adopt.plan_adoption(c, options=adopt.AdoptOptions(move_game=False, move_prefix=False))
    with pytest.raises(adopt.AdoptionError):
        adopt.adopt(plan)
    assert (exe.parent / "launch.sh").read_bytes() == own
    assert not (exe.parent / "launch.sh.orig").exists()


def test_adopt_infers_game_root_above_launcher_binary_subdirectories() -> None:
    home = Path.home()
    root = home / "Games" / "RPG"
    exe = root / "RPGProject" / "Binaries" / "Win64" / "game.exe"
    exe.parent.mkdir(parents=True)
    (root / "Engine").mkdir()
    exe.write_bytes(b"MZ")
    config = home / ".config" / "lutris" / "games" / "rpg.yml"
    config.parent.mkdir(parents=True)
    config.write_text(f"game:\n  exe: {exe}\n", encoding="utf-8")
    games = adopt.find_adoption_candidates(home=home, kinds=[adopt.LUTRIS])
    assert [game.game_dir for game in games] == [root]


def test_adoption_restores_files_when_registration_fails_after_writing_manifest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path.home() / "Downloads" / "RPG"
    root.mkdir(parents=True)
    exe = root / "Game.exe"
    exe.write_bytes(b"MZ")
    launch = root / "launch.sh"
    launch.write_bytes(b"#!/bin/sh\necho original\n")
    launch.chmod(0o751)
    candidate = adopt.AdoptionCandidate(kind=adopt.FOLDER, name="RPG", exe=exe, game_dir=root, prefix_dir=None)
    plan = adopt.plan_adoption(candidate)

    def fail_registration(game: standalone.StandaloneGame, manifest_path: Path) -> None:
        assert manifest_path.exists()
        assert game.launch_script.is_file()
        raise OSError("disk full")

    monkeypatch.setattr(standalone_model, "_register_standalone_game", fail_registration)
    with pytest.raises(adopt.AdoptionError) as exc:
        adopt.adopt(plan)
    assert exc.value.rolled_back and exe.exists()
    assert launch.read_bytes() == b"#!/bin/sh\necho original\n"
    assert stat.S_IMODE(launch.stat().st_mode) == 0o751
    assert find_manifest(root) is None and not (root / "launch.sh.orig").exists()
    assert not standalone._resolve_desktop_file_path("RPG", plan.game_dir).exists()
    assert plan.prefix_dir is not None and not plan.prefix_dir.exists()


def test_batch_adoption_checks_combined_space_on_one_filesystem(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    destinations = [tmp_path / "lib1", tmp_path / "lib2"]
    for dest in destinations:
        dest.mkdir()
    disk_usage = Mock(return_value=SimpleNamespace(free=50))
    monkeypatch.setattr(adopt.shutil, "disk_usage", disk_usage)
    moves = [
        adopt.PlannedMove("game", tmp_path / f"source-{idx}", dest / "Game", 40, False)
        for idx, dest in enumerate(destinations)
    ]

    assert adopt._adoption_space(moves[:1])[1]
    disk_usage.reset_mock()
    assert not adopt._adoption_space(moves)[1]
    disk_usage.assert_called_once()


def _make_home_p3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    return h


def _steam_paths_p3(root: Path, user_id: str = "42", other_users: tuple[str, ...] = ()) -> SteamPaths:
    for uid in (user_id, *other_users):
        (root / "userdata" / uid / "config" / "grid").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "steamapps" / "compatdata").mkdir(parents=True, exist_ok=True)
    userdata = root / "userdata" / user_id
    return SteamPaths(
        steam_root=root,
        user_id=user_id,
        userdata_dir=userdata,
        shortcuts_vdf=userdata / "config" / "shortcuts.vdf",
        grid_dir=userdata / "config" / "grid",
        config_vdf=root / "config" / "config.vdf",
        compatdata_dir=root / "steamapps" / "compatdata",
    )


def _write_shortcuts_p3(sv: Path, entries: list[tuple[int, str, Path, Path]]) -> None:
    payload: dict[str, dict[str, object]] = {}
    for idx, (appid_u32, name, exe, start_dir) in enumerate(entries):
        payload[str(idx)] = {
            "appid": appid_u32 - (1 << 32),
            "AppName": name,
            "Exe": f'"{exe}"',
            "StartDir": f'"{start_dir}"',
            "LaunchOptions": "",
        }
    sv.write_bytes(vdf.binary_dumps({"shortcuts": payload}))


def _make_game_p3(folder: Path, exe_name: str = "game.exe") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / exe_name
    exe.write_bytes(EXE)
    (folder / "data.pak").write_bytes(b"data" * 100)
    return exe


def _make_prefix_p3(prefix: Path, *, steam_layout: bool = False, save_text: str | None = None) -> Path | None:
    root = prefix / "pfx" if steam_layout else prefix
    (root / "drive_c" / "users" / "steamuser" / "Saved Games").mkdir(parents=True, exist_ok=True)
    (root / "system.reg").write_text("WINE REGISTRY", encoding="utf-8")
    (root / "dosdevices").mkdir(parents=True, exist_ok=True)
    c_link = root / "dosdevices" / "c:"
    if not c_link.exists() and not c_link.is_symlink():
        c_link.symlink_to("../drive_c")
    if steam_layout:
        (prefix / "version").write_text("10.0-1\n", encoding="utf-8")
    if save_text is None:
        return None
    save_file = root / "drive_c" / "users" / "steamuser" / "Saved Games" / "slot1.sav"
    save_file.write_text(save_text, encoding="utf-8")
    return save_file


def _write_hydra_db_p3(home: Path, rows: list[tuple[str, str, str, Path, Path | None]]) -> None:
    db_dir = home / ".config" / "hydralauncher" / "hydra-db"
    db_dir.mkdir(parents=True, exist_ok=True)
    chunks: list[bytes] = []
    for oid, title, shop, exe, pfx in rows:
        rec = {
            "objectId": oid,
            "title": title,
            "shop": shop,
            "executablePath": str(exe),
            "winePrefixPath": str(pfx) if pfx is not None else "",
        }
        chunks.append(f"!games!{shop}:{oid}{json.dumps(rec)}".encode())
    (db_dir / "000001.log").write_bytes(b"\n".join(chunks))


def test_hydra_and_steam_merge_selects_newer_saves_and_imports_secondary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _make_home_p3(tmp_path, monkeypatch)
    src_dir = home / "Games" / "CyberGame"
    exe = _make_game_p3(src_dir, "CyberGame.exe")

    hydra_pfx = home / ".config" / "hydralauncher" / "wine-prefixes" / "1091500"
    hydra_save = _make_prefix_p3(hydra_pfx, save_text="older-hydra")
    assert hydra_save is not None
    secondary_only = hydra_pfx / "drive_c" / "users" / "steamuser" / "Saved Games" / "extra.sav"
    secondary_only.write_text("extra-from-hydra", encoding="utf-8")
    old_ts = time.time() - 3600
    os.utime(hydra_save, (old_ts, old_ts))
    os.utime(secondary_only, (old_ts, old_ts))

    _write_hydra_db_p3(home, [("1091500", "CyberGame", "steam", exe, hydra_pfx)])

    paths = _steam_paths_p3(tmp_path / "steam")
    appid = 3111111111
    _write_shortcuts_p3(paths.shortcuts_vdf, [(appid, "CyberGame", exe, src_dir)])
    steam_compat = paths.compatdata_dir / str(appid)
    steam_save = _make_prefix_p3(steam_compat, steam_layout=True, save_text="newer-steam")
    assert steam_save is not None

    with mock.patch.object(adopt_exec, "is_steam_running", return_value=False):
        cands = adopt.find_adoption_candidates(home=home, paths=paths)

    assert len(cands) == 1
    cand = cands[0]
    assert cand.kind == adopt.HYDRA
    assert cand.shortcut_appid == appid
    assert cand.steam_compat_dir == steam_compat
    assert cand.prefix_dir == steam_compat
    assert cand.extra_save_prefixes == (hydra_pfx,)

    opts = adopt.AdoptOptions(move_game=True, move_prefix=True, remove_from_steam=False)
    plan = adopt.plan_adoption(cand, library.internal_library_root(), opts)
    assert plan.ok
    assert adopt.W_STEAM_SHORTCUT_BREAKS in plan.warnings

    with (
        mock.patch.object(adopt_exec, "is_steam_running", return_value=False),
        mock.patch.object(adopt_exec, "is_gamescope_session", return_value=False),
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
    ):
        res = adopt.adopt(plan, snapshot_fn=lambda *a: None, paths=paths)

    assert res.shortcut_needs_repoint is True
    assert res.shortcut_appid == appid
    # Primary newer Steam save stays intact; secondary-only Hydra save was also imported.
    user_saves = res.game.prefix_dir / "drive_c" / "users" / "steamuser" / "Saved Games"
    assert (user_saves / "slot1.sav").read_text(encoding="utf-8") == "newer-steam"
    assert (user_saves / "extra.sav").read_text(encoding="utf-8") == "extra-from-hydra"
    assert (paths.compatdata_dir / str(appid)).is_symlink()
    assert (paths.compatdata_dir / str(appid)).resolve() == res.game.prefix_dir.resolve()
    assert res.game.meta["steam"]["shortcut_appid"] == appid
    # Rebuilt manifest still links back to the original Steam AppID.
    assert standalone.owned_shortcut_appids(res.game) == {appid}


def test_hydra_exact_object_id_does_not_match_prefix_substring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _make_home_p3(tmp_path, monkeypatch)
    exe = _make_game_p3(home / "Games" / "ExactId")
    wrong_pfx = home / ".config" / "hydralauncher" / "wine-prefixes" / "prefix-120"
    _make_prefix_p3(wrong_pfx, save_text="from-120")

    _write_hydra_db_p3(home, [("12", "ExactId", "steam", exe, None)])

    cands = adopt.find_adoption_candidates(home=home, kinds=(adopt.HYDRA,))
    exact = [c for c in cands if c.game_id == "12"]
    assert len(exact) == 1
    assert exact[0].prefix_dir is None


def test_shared_steam_shortcut_other_users_sets_prefix_shared_and_skips_relink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _make_home_p3(tmp_path, monkeypatch)
    src_dir = home / "Games" / "SharedGame"
    exe = _make_game_p3(src_dir)
    paths = _steam_paths_p3(tmp_path / "steam", user_id="42", other_users=("99",))
    appid = 3222222222
    _write_shortcuts_p3(paths.shortcuts_vdf, [(appid, "SharedGame", exe, src_dir)])
    _write_shortcuts_p3(
        paths.steam_root / "userdata" / "99" / "config" / "shortcuts.vdf",
        [(appid, "SharedGame", exe, src_dir)],
    )
    steam_compat = paths.compatdata_dir / str(appid)
    _make_prefix_p3(steam_compat, steam_layout=True, save_text="shared-save")

    cands = adopt.find_adoption_candidates(home=home, paths=paths, kinds=(adopt.STEAM,))
    assert len(cands) == 1
    cand = cands[0]
    assert cand.prefix_shared is True
    assert adopt.W_STEAM_OTHER_USERS in cand.warnings

    plan = adopt.plan_adoption(
        cand,
        library.internal_library_root(),
        adopt.AdoptOptions(move_game=True, move_prefix=True, remove_from_steam=False),
    )
    assert plan.prefix_action == "copy_saves"
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        res = adopt.adopt(plan, snapshot_fn=lambda *a: None, paths=paths)
    # Shared Steam compatdata remains a real directory untouched, not unlinked/replaced with a symlink.
    assert steam_compat.is_dir() and not steam_compat.is_symlink()
    assert res.steam_link is None


def test_adopt_remove_from_steam_defers_when_steam_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _make_home_p3(tmp_path, monkeypatch)
    src_dir = home / "Games" / "DeferredGame"
    exe = _make_game_p3(src_dir)
    paths = _steam_paths_p3(tmp_path / "steam")
    appid = 3333333333
    _write_shortcuts_p3(paths.shortcuts_vdf, [(appid, "DeferredGame", exe, src_dir)])
    before_bytes = paths.shortcuts_vdf.read_bytes()

    cands = adopt.find_adoption_candidates(home=home, paths=paths, kinds=(adopt.STEAM,))
    assert len(cands) == 1
    plan = adopt.plan_adoption(
        cands[0],
        library.internal_library_root(),
        adopt.AdoptOptions(move_game=False, move_prefix=False, remove_from_steam=True),
    )
    with (
        mock.patch.object(adopt_exec, "is_steam_running", return_value=True),
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
    ):
        res = adopt.adopt(plan, snapshot_fn=lambda *a: None, paths=paths)

    assert res.remove_shortcut_deferred is True
    assert res.removed_from_steam is False
    assert paths.shortcuts_vdf.read_bytes() == before_bytes


def _write_pe_pa(exe: Path) -> Path:
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(EXE)
    return exe


def test_adopt_move_prefix_false_and_symlink_compatdata_do_not_clobber_or_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _make_home_p3(tmp_path, monkeypatch)
    paths = _steam_paths_p3(tmp_path / "steam")

    # (a) move_prefix=False preserves original compatdata/<appid> directory and avoids linking over it.
    src_a = home / "Games" / "KeepPrefixGame"
    exe_a = _write_pe_pa(src_a / "game.exe")
    appid_a = 3111000001
    compat_a = paths.compatdata_dir / str(appid_a)
    (compat_a / "pfx" / "drive_c" / "users" / "steamuser" / "Saved Games").mkdir(parents=True)
    (compat_a / "pfx" / "drive_c" / "users" / "steamuser" / "Saved Games" / "save.dat").write_text(
        "keep-me", encoding="utf-8"
    )
    (compat_a / "pfx" / "drive_c" / "marker.txt").write_text("original-prefix", encoding="utf-8")
    (compat_a / "pfx" / "system.reg").write_text("WINE REGISTRY", encoding="utf-8")

    # (b) Existing compatdata symlink pointing elsewhere avoids step-6 link crash and emits warning.
    src_b = home / "Games" / "SymlinkCompatGame"
    exe_b = _write_pe_pa(src_b / "game.exe")
    appid_b = 3111000002
    ext_compat = tmp_path / "sd_compat" / str(appid_b)
    (ext_compat / "pfx" / "drive_c").mkdir(parents=True)
    compat_b = paths.compatdata_dir / str(appid_b)
    compat_b.symlink_to(ext_compat)

    paths.shortcuts_vdf.write_bytes(
        vdf.binary_dumps(
            {
                "shortcuts": {
                    "0": {
                        "appid": appid_a - (1 << 32),
                        "AppName": "KeepPrefixGame",
                        "Exe": f'"{exe_a}"',
                        "StartDir": f'"{src_a}"',
                        "LaunchOptions": "",
                    },
                    "1": {
                        "appid": appid_b - (1 << 32),
                        "AppName": "SymlinkCompatGame",
                        "Exe": f'"{exe_b}"',
                        "StartDir": f'"{src_b}"',
                        "LaunchOptions": "",
                    },
                }
            }
        )
    )

    with mock.patch.object(adopt_exec, "is_steam_running", return_value=False):
        cands = adopt.find_adoption_candidates(home=home, paths=paths, kinds=(adopt.STEAM,))
    by_name = {c.name: c for c in cands}

    plan_a = adopt.plan_adoption(
        by_name["KeepPrefixGame"],
        library.internal_library_root(),
        adopt.AdoptOptions(move_game=True, move_prefix=False, remove_from_steam=False, link_steam_compatdata=True),
    )
    assert plan_a.ok and plan_a.prefix_action == "copy_saves"

    plan_b = adopt.plan_adoption(
        by_name["SymlinkCompatGame"],
        library.internal_library_root(),
        adopt.AdoptOptions(move_game=True, move_prefix=True, remove_from_steam=False, link_steam_compatdata=True),
    )
    assert plan_b.ok and adopt.W_SYMLINK_PREFIX in plan_b.warnings

    with (
        mock.patch.object(adopt_exec, "is_steam_running", return_value=False),
        mock.patch.object(adopt_exec, "is_gamescope_session", return_value=False),
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
    ):
        res_a = adopt.adopt(plan_a, snapshot_fn=lambda *a: None, paths=paths)
        res_b = adopt.adopt(plan_b, snapshot_fn=lambda *a: None, paths=paths)

    assert compat_a.is_dir() and not compat_a.is_symlink()
    assert (compat_a / "pfx" / "drive_c" / "marker.txt").read_text(encoding="utf-8") == "original-prefix"
    assert res_a.steam_link is None
    assert compat_b.is_symlink() and compat_b.resolve() == ext_compat.resolve()
    assert res_b.steam_link is None
