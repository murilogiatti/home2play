"""Explicit and legacy home searches walk down to game folders, skipping heavy folders."""

from __future__ import annotations

import time
from pathlib import Path
from unittest import mock

from conftest import pe_exe_bytes

from home2play import scanner


def _exe(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pe_exe_bytes())


def test_home_walk_finds_games_at_any_depth_and_skips_heavy_folders(tmp_path: Path) -> None:
    home = tmp_path / "alex"
    _exe(home / "games" / "Adventure" / "Game.exe")
    _exe(home / "Downloads" / "setup_tool.exe")  # a loose installer in a container is not a game
    _exe(home / "Downloads" / "Hades" / "Hades.exe")
    _exe(home / "Solo" / "Solo.exe")  # one level down
    _exe(home / "Games" / "Bin Game" / "bin" / "BinGame.exe")  # exe in bin/: the game is the parent
    _exe(home / "a" / "b" / "c" / "d" / "Deep" / "Deep.exe")  # 5 levels down: still found
    for skipped in (
        ".local/share/Steam/steamapps/common/X/X.exe",
        ".cache/x/x.exe",
        ".var/app/y/y.exe",
        "Games/Heroic/Prefixes/default/drive_c/windows/notepad.exe",
        "stuff/compatdata/123/pfx/drive_c/z.exe",
        "proj/node_modules/pkg/tool.exe",
    ):
        _exe(home / skipped)
    (home / "link").symlink_to(home / "games")  # symlinks are not followed (no duplicates)

    found = scanner.find_home_game_dirs(home)
    assert set(found) == {
        home / "games" / "Adventure",
        home / "Downloads" / "Hades",
        home / "Solo",
        home / "Games" / "Bin Game",
        home / "a" / "b" / "c" / "d" / "Deep",
    }
    with mock.patch.object(scanner.Path, "home", return_value=home):
        names = {g.name for g in scanner.scan_all_games([home])}
        assert {g.name for g in scanner.scan_all_games()} == {"Hades", "Bin Game"}
    assert names == {"Adventure", "Hades", "Solo", "Bin Game", "Deep"}


def test_custom_roots_keep_container_behaviour(tmp_path: Path) -> None:
    root = tmp_path / "MyGames"
    _exe(root / "A" / "deep" / "deeper" / "A.exe")
    assert [g.name for g in scanner.scan_all_games([root])] == ["A"]
    single = root / "B"
    _exe(single / "B.exe")
    (single / "goggame-1.info").write_text("{}", encoding="utf-8")
    found = scanner.scan_all_games([single])
    assert [game.root_dir for game in found] == [single]
    assert found[0].looks_like_game and found[0].reason == "GOG"


def test_scan_skips_save_storage_in_default_and_custom_roots() -> None:
    home = Path.home()
    new_saves = home / "home2play" / "saves"
    game = home / "Games" / "Example"
    _exe(game / "Game.exe")
    _exe(new_saves / "Backup" / "Game.exe")

    assert scanner.find_home_game_dirs(home) == [game]
    assert [found.root_dir for found in scanner.scan_all_games()] == [game]
    assert scanner.scan_all_games([new_saves.parent]) == []
    assert scanner.scan_all_games([new_saves / "Backup"]) == []


def test_scan_skips_saves_on_a_linked_disk(tmp_path: Path) -> None:
    disk = tmp_path / "disk"
    parent = Path.home() / "home2play"
    backup = disk / "saves" / "Backup"
    game = disk / "Example"
    _exe(backup / "Backup.exe")
    _exe(game / "Game.exe")
    parent.parent.mkdir(parents=True, exist_ok=True)
    parent.symlink_to(disk, target_is_directory=True)

    for scan_root in (disk, parent):
        assert [found.root_dir for found in scanner.scan_all_games([scan_root])] == [scan_root / "Example"]
    for scan_root in (backup, parent / "saves" / "Backup"):
        assert scanner.scan_all_games([scan_root]) == []


def test_home_walk_is_fast_on_a_big_home(tmp_path: Path) -> None:
    home = tmp_path / "home"
    # ~20k folders in ignored places plus a few thousand ordinary ones.
    for i in range(200):
        for j in range(100):
            (home / ".local" / "share" / f"app{i}" / f"d{j}").mkdir(parents=True)
    for i in range(60):
        for j in range(60):
            (home / "Documents" / f"proj{i}" / f"sub{j}").mkdir(parents=True)
    for i in range(30):
        _exe(home / "Games" / f"Game{i}" / f"Game{i}.exe")
    start = time.perf_counter()
    found = scanner.find_home_game_dirs(home)
    elapsed = time.perf_counter() - start
    assert len(found) == 30
    print(f"home walk: {elapsed * 1000:.0f} ms")
    assert elapsed < 2.0


def test_home_walk_skips_repack_side_folders(tmp_path: Path) -> None:
    home = tmp_path / "alex"
    _exe(home / "Downloads" / "Game [Repack]" / "MD5" / "QuickSFV.EXE")
    _exe(home / "Jogos" / "Tropical" / "_Redist" / "dxwebsetup.exe")
    _exe(home / "Jogos" / "Tropical" / "Windows" / "Tropical.exe")
    _exe(home / "Jogos" / "Unity" / "Windows" / "Unity.exe")
    assert set(scanner.find_home_game_dirs(home)) == {home / "Jogos" / "Tropical", home / "Jogos" / "Unity"}


def test_home_walk_respects_the_folder_cap_and_safety_depth(tmp_path: Path) -> None:
    home = tmp_path / "home"
    for i in range(50):
        (home / f"empty{i:02d}").mkdir(parents=True)
    _exe(home / "zz" / "Late" / "Late.exe")  # sorted last: beyond a small cap
    assert scanner.find_home_game_dirs(home, max_dirs=10) == []
    assert scanner.find_home_game_dirs(home) == [home / "zz" / "Late"]
    deep = home / "1" / "2" / "3" / "4" / "5" / "6" / "7" / "8" / "9"
    _exe(deep / "TooDeep" / "TooDeep.exe")  # deeper than HOME_SCAN_MAX_DEPTH
    assert deep / "TooDeep" not in scanner.find_home_game_dirs(home)


def test_dir_has_game_exe_detects_proton_pe_only(tmp_path: Path) -> None:
    cases = {
        "dos": ("GAME.EXE", b"MZ" + b"\x00" * 64),
        "arm64": ("Game.exe", pe_exe_bytes(0xAA64)),
        "native": ("start.sh", b"#!/bin/sh\n"),
        "elf": ("game.x86_64", b"\x7fELF" + b"\x00" * 60),
        "setup": ("setup.exe", pe_exe_bytes()),
        "i386": ("Game.exe", pe_exe_bytes(0x14C)),
        "amd64": ("Game.exe", pe_exe_bytes(0x8664)),
    }
    for folder, (name, data) in cases.items():
        path = tmp_path / folder / name
        path.parent.mkdir(parents=True)
        path.write_bytes(data)
        if folder in {"native", "elf"}:
            path.chmod(0o755)
    (tmp_path / "gog" / "goggame-1.info").parent.mkdir()
    (tmp_path / "gog" / "goggame-1.info").write_text("{}", encoding="utf-8")
    found = {d.name for d in tmp_path.iterdir() if scanner._dir_has_game_exe(d)}
    assert found == {"i386", "amd64"}  # native Linux games are not supported


def _pe(path, subsystem: int = 2) -> None:
    import struct

    head = bytearray(4096)
    head[0:2] = b"MZ"
    struct.pack_into("<I", head, 0x3C, 64)
    head[64:68] = b"PE\0\0"
    struct.pack_into("<H", head, 64 + 4, 0x8664)
    struct.pack_into("<H", head, 64 + 24 + 68, subsystem)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(head))


def test_only_games_are_listed_other_programs_flagged(tmp_path, monkeypatch) -> None:
    """Window programs that draw (DirectX/Vulkan/OpenGL or a known engine) are games; terminal
    programs, programs that draw nothing and folders of loose .exe files are not."""
    from home2play import scanner

    tech = {"Game.exe": ("DirectX 11", "Other"), "Novel.exe": ("-", "Ren'Py 8")}
    monkeypatch.setattr(scanner, "detect_game_tech", lambda exe, _root, **_limits: tech.get(exe.name, ("-", "Other")))
    game = tmp_path / "Game"
    _pe(game / "Game.exe")
    (game / "data.pak").write_bytes(b"x")
    novel = tmp_path / "Novel"
    _pe(novel / "Novel.exe")
    (novel / "lib").mkdir()
    console = tmp_path / "Exercises"
    _pe(console / "Game.exe", subsystem=3)  # draws, but runs in a terminal
    (console / "notes.txt").write_text("x")
    tax = tmp_path / "Tax"
    _pe(tax / "TaxTool.exe")
    (tax / "TaxTool.jar").write_bytes(b"x")
    loose = tmp_path / "exe"
    for name in ("Game.exe", "setup.exe"):
        _pe(loose / name)
    verdict = {}
    for folder in (game, novel, console, tax, loose):
        detected = scanner.scan_game_folder(folder)
        assert detected is not None
        verdict[folder.name] = scanner.looks_like_game(detected)
    assert verdict == {"Game": True, "Novel": True, "Exercises": False, "Tax": False, "exe": False}
    reasons = {game.name: game.reason for game in scanner.scan_all_games([tmp_path])}
    assert reasons == {"Game": "DirectX 11", "Novel": "Ren'Py 8", "Exercises": "", "Tax": "", "exe": ""}


def test_java_programs_are_not_games_but_lwjgl_games_are(tmp_path) -> None:
    """A program bundled with its own JRE (e.g. a tax return program) is not a game; LWJGL games still are."""
    from home2play import scanner

    tax = tmp_path / "TaxTool"
    _pe(tax / "TaxTool.exe")
    (tax / "lib" / "TaxTool.jar").parent.mkdir(parents=True)
    (tax / "lib" / "TaxTool.jar").write_bytes(b"x")
    (tax / "jre" / "bin").mkdir(parents=True)
    game = tmp_path / "BlockGame"
    _pe(game / "BlockGame.exe")
    (game / "natives").mkdir()
    (game / "natives" / "lwjgl64.dll").write_bytes(b"x")
    verdict = {}
    for folder in (tax, game):
        detected = scanner.scan_game_folder(folder)
        assert detected is not None
        verdict[folder.name] = scanner.looks_like_game(detected)
    assert verdict == {"TaxTool": False, "BlockGame": True}


def test_java_game_with_its_library_inside_a_jar_is_a_game(tmp_path) -> None:
    """libGDX/LWJGL games bundled with packr keep the library inside their jar."""
    import zipfile

    from home2play import scanner

    game = tmp_path / "CardGame"
    _pe(game / "CardGame.exe")
    (game / "jre" / "bin").mkdir(parents=True)
    with zipfile.ZipFile(game / "desktop-1.0.jar", "w") as zf:
        zf.writestr("com/badlogic/gdx/Game.class", b"x")
    detected = scanner.scan_game_folder(game)
    assert detected is not None and scanner.looks_like_game(detected)


def test_document_programs_and_store_markers(tmp_path, monkeypatch) -> None:
    root = tmp_path / "Documents"
    tax = root / "TaxTool"
    _pe(tax / "TaxTool.exe")
    (tax / "jre" / "bin").mkdir(parents=True)
    (tax / "desktop.jar").write_bytes(b"")
    _pe(root / "Python" / "python.exe", subsystem=3)
    _pe(root / "Installer" / "setup.exe")
    original = scanner.detect_game_tech
    markers = {
        "Adventure": ("data/metadata/goggame-1.info", "GOG"),
        "Racing": (".egstore", "Epic"),
        "Puzzle": ("bin/steam_appid.txt", "Steam"),
        "Novel": (".itch", "itch"),
    }
    for name, (marker, _) in markers.items():
        folder = root / name
        _pe(folder / "Game.exe")
        path = folder / marker
        if path.name.startswith("."):
            path.mkdir()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("", encoding="utf-8")

    calls = []

    def detect(exe, folder, **kwargs):
        calls.append(folder.name)
        return original(exe, folder, **kwargs)

    monkeypatch.setattr(scanner, "detect_game_tech", detect)
    found = {g.name: (g.looks_like_game, g.reason) for g in scanner.scan_all_games([root])}
    expected = {name: (True, reason) for name, (_, reason) in markers.items()}
    assert found == {**expected, "TaxTool": (False, ""), "Python": (False, "")}
    assert calls == ["TaxTool"]
