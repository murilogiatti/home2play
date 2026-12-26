"""Unit tests for external launcher scanning in home2play.launcher_scan."""

from __future__ import annotations

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import pytest

from home2play import launcher_scan
from home2play.launcher_scan import scan_external_launcher_games


class TestYamlHelpers:
    """Tests for _unquote_yaml_scalar and _parse_simple_yaml."""

    def test_unquote_yaml_scalar_handles_escapes_and_nulls(self) -> None:
        assert launcher_scan._unquote_yaml_scalar("'it''s a ''test'''") == "it's a 'test'"
        assert launcher_scan._unquote_yaml_scalar('"say \\"hello\\""') == 'say "hello"'
        assert launcher_scan._unquote_yaml_scalar('"C:\\\\Games\\\\My\\\\Game"') == "C:\\Games\\My\\Game"
        assert launcher_scan._unquote_yaml_scalar("null") == ""
        assert launcher_scan._unquote_yaml_scalar("~") == ""

    def test_parse_simple_yaml_handles_colons_quotes_and_escapes(self) -> None:
        raw = (
            "Name: 'Game: Special Edition'\n"
            "url: https://example.com:8080/path\n"
            "External_Programs:\n"
            "  prog1:\n"
            "    name: 'Bob''s \"Tool\": v1'\n"
            '    path: "C:\\\\Games\\\\Foo: Bar\\\\game.exe"\n'
            '    quoted: "say \\"hi\\""\n'
        )
        parsed = launcher_scan._parse_simple_yaml(raw)
        assert parsed["Name"] == "Game: Special Edition"
        assert parsed["url"] == "https://example.com:8080/path"
        prog1 = parsed["External_Programs"]["prog1"]
        assert prog1["name"] == 'Bob\'s "Tool": v1'
        assert prog1["path"] == "C:\\Games\\Foo: Bar\\game.exe"
        assert prog1["quoted"] == 'say "hi"'


class TestMalformedConfigs:
    """Malformed YAML/JSON/SQLite configs must not crash scanning."""

    def test_malformed_configs_do_not_crash(self, tmp_path: Path) -> None:
        home = tmp_path / "home"

        # Lutris malformed YAML + corrupt pga.db
        lutris_games = home / ".config" / "lutris" / "games"
        lutris_games.mkdir(parents=True)
        (lutris_games / "broken.yml").write_text(":::\n  - [unclosed\n\x00\xff", encoding="utf-8")
        lutris_db_dir = home / ".local" / "share" / "lutris"
        lutris_db_dir.mkdir(parents=True)
        (lutris_db_dir / "pga.db").write_bytes(b"not a sqlite database")

        # Heroic malformed JSONs
        heroic = home / ".config" / "heroic"
        (heroic / "legendaryConfig" / "legendary").mkdir(parents=True)
        (heroic / "legendaryConfig" / "legendary" / "installed.json").write_text("{bad json", encoding="utf-8")
        (heroic / "gog_store").mkdir(parents=True)
        (heroic / "gog_store" / "installed.json").write_text("[{broken", encoding="utf-8")
        (heroic / "nile_config" / "nile").mkdir(parents=True)
        (heroic / "nile_config" / "nile" / "installed.json").write_text("not json", encoding="utf-8")
        (heroic / "sideload_apps").mkdir(parents=True)
        (heroic / "sideload_apps" / "library.json").write_text("{", encoding="utf-8")
        (heroic / "GamesConfig").mkdir(parents=True)
        (heroic / "GamesConfig" / "app1.json").write_text("{bad", encoding="utf-8")

        # Bottles malformed bottle.yml
        bottle = home / ".local" / "share" / "bottles" / "bottles" / "BrokenBottle"
        bottle.mkdir(parents=True)
        (bottle / "bottle.yml").write_text("Name: [broken\nExternal_Programs: not_a_dict\n", encoding="utf-8")

        assert launcher_scan._scan_lutris(home) == []
        assert launcher_scan._scan_heroic(home) == []
        assert launcher_scan._scan_bottles(home) == []
        assert launcher_scan.scan_external_launcher_games(home) == []


class TestBottlesScanner:
    """Tests for Bottles path resolution and _scan_bottles."""

    def test_resolve_bottles_exe_z_and_c_drives(self, tmp_path: Path) -> None:
        bottle_dir = tmp_path / "MyBottle"
        c_exe = bottle_dir / "drive_c" / "Games" / "game.exe"
        c_exe.parent.mkdir(parents=True)
        c_exe.write_bytes(b"MZ")

        assert launcher_scan._resolve_bottles_exe(r"C:\Games\game.exe", bottle_dir) == c_exe

        # Direct unit check for Z:\home\user\Game\game.exe -> /home/user/Game/game.exe (not drive_c)
        expected_z = Path("/home/user/Game/game.exe")
        with mock.patch.object(Path, "is_file", autospec=True, side_effect=lambda p: p == expected_z):
            resolved_z = launcher_scan._resolve_bottles_exe(r"Z:\home\user\Game\game.exe", bottle_dir)
        assert resolved_z == expected_z
        assert "drive_c" not in str(resolved_z)

    def test_scan_bottles_discovers_z_and_c_entries(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        bottle_dir = home / ".local" / "share" / "bottles" / "bottles" / "Gaming"
        c_exe = bottle_dir / "drive_c" / "Games" / "game_c.exe"
        c_exe.parent.mkdir(parents=True)
        c_exe.write_bytes(b"MZ")

        z_real_exe = tmp_path / "external_game" / "game_z.exe"
        z_real_exe.parent.mkdir(parents=True)
        z_real_exe.write_bytes(b"MZ")
        z_win_path = "Z:" + str(z_real_exe).replace("/", "\\")

        bottle_yml = (
            "Name: Gaming\n"
            "External_Programs:\n"
            "  id_c:\n"
            "    name: Game C\n"
            '    path: "C:\\\\Games\\\\game_c.exe"\n'
            "  id_z:\n"
            "    name: Game Z\n"
            f'    path: "{z_win_path.replace(chr(92), chr(92) * 2)}"\n'
        )
        (bottle_dir / "bottle.yml").write_text(bottle_yml, encoding="utf-8")

        games = launcher_scan._scan_bottles(home)
        by_name = {g.name: g for g in games}
        assert set(by_name) == {"Game C", "Game Z"}
        assert by_name["Game C"].exe_path == c_exe
        assert by_name["Game C"].prefix_dir == bottle_dir
        assert by_name["Game Z"].exe_path == z_real_exe
        assert by_name["Game Z"].launch_cmd == ["bottles-cli", "run", "-b", "Gaming", "-p", "Game Z"]


class TestHeroicScanner:
    """Tests for Heroic GOG, Amazon/Nile, and sideload entries."""

    def test_scan_heroic_gog_amazon_sideload_and_backslash_exe(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        heroic = home / ".config" / "heroic"

        # GOG game with Windows backslash relative executable
        gog_dir = tmp_path / "games" / "GogGame"
        gog_exe = gog_dir / "Binaries" / "Win64" / "Game.exe"
        gog_exe.parent.mkdir(parents=True)
        gog_exe.write_bytes(b"MZ")
        (heroic / "gog_store").mkdir(parents=True)
        (heroic / "gog_store" / "installed.json").write_text(
            json.dumps(
                {
                    "installed": [
                        {
                            "appName": "gog_123",
                            "title": "GOG Game",
                            "install_path": str(gog_dir),
                            "executable": r"Binaries\Win64\Game.exe",
                            "platform": "windows",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        # Amazon / Nile game
        nile_dir = tmp_path / "games" / "AmazonGame"
        nile_exe = nile_dir / "Sub" / "Amazon.exe"
        nile_exe.parent.mkdir(parents=True)
        nile_exe.write_bytes(b"MZ")
        (heroic / "nile_config" / "nile").mkdir(parents=True)
        (heroic / "nile_config" / "nile" / "installed.json").write_text(
            json.dumps(
                [
                    {
                        "id": "nile_456",
                        "title": "Amazon Game",
                        "path": str(nile_dir),
                        "executable": r"Sub\Amazon.exe",
                        "platform": "windows",
                    }
                ]
            ),
            encoding="utf-8",
        )

        # Sideloaded app
        side_dir = tmp_path / "games" / "SideGame"
        side_exe = side_dir / "run.sh"
        side_exe.parent.mkdir(parents=True)
        side_exe.write_text("#!/bin/sh\n", encoding="utf-8")
        (heroic / "sideload_apps").mkdir(parents=True)
        (heroic / "sideload_apps" / "library.json").write_text(
            json.dumps(
                {
                    "games": [
                        {
                            "app_name": "side_789",
                            "title": "Sideload Game",
                            "folder_name": str(side_dir),
                            "install": {
                                "executable": "run.sh",
                                "platform": "linux",
                            },
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        games = launcher_scan._scan_heroic(home)
        by_name = {g.name: g for g in games}
        assert set(by_name) == {"GOG Game", "Amazon Game", "Sideload Game"}
        assert by_name["GOG Game"].exe_path == gog_exe
        assert by_name["GOG Game"].runner == "wine"
        assert by_name["Amazon Game"].exe_path == nile_exe
        assert by_name["Amazon Game"].runner == "wine"
        assert by_name["Sideload Game"].exe_path == side_exe
        assert by_name["Sideload Game"].runner == "linux"


class TestLutrisAndCombinedScan:
    """Tests for Lutris SQLite URI escaping and scan_external_launcher_games."""

    def test_lutris_sqlite_path_with_hash_and_question_mark(self, tmp_path: Path) -> None:
        home = tmp_path / "home#with?specials"
        db_path = home / ".local" / "share" / "lutris" / "pga.db"
        db_path.parent.mkdir(parents=True)

        game_dir = tmp_path / "lutris_game"
        game_exe = game_dir / "game.exe"
        game_exe.parent.mkdir(parents=True)
        game_exe.write_bytes(b"MZ")

        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "CREATE TABLE games (name TEXT, slug TEXT, runner TEXT, directory TEXT, installed INTEGER, exe TEXT)"
            )
            conn.execute(
                "INSERT INTO games (name, slug, runner, directory, installed, exe) VALUES (?, ?, ?, ?, ?, ?)",
                ("Special DB Game", "special-db-game", "wine", str(game_dir), 1, "game.exe"),
            )
            conn.commit()
        finally:
            conn.close()

        games = launcher_scan._scan_lutris(home)
        assert len(games) == 1
        assert games[0].source == "lutris"
        assert games[0].name == "Special DB Game"
        assert games[0].exe_path == game_exe
        assert games[0].launch_cmd == ["lutris", "lutris:rungame/special-db-game"]

    def test_scan_external_launcher_games_combines_all_sources(self, tmp_path: Path) -> None:
        home = tmp_path / "home"

        # 1. Lutris YAML
        lutris_dir = home / ".config" / "lutris" / "games"
        lutris_dir.mkdir(parents=True)
        l_exe = tmp_path / "l_game" / "l.exe"
        l_exe.parent.mkdir(parents=True)
        l_exe.write_bytes(b"MZ")
        (lutris_dir / "lgame.yml").write_text(
            f"name: Lutris Game\nslug: lgame\nrunner: wine\ngame:\n  exe: {l_exe}\n",
            encoding="utf-8",
        )

        # 2. Heroic GOG
        h_dir = tmp_path / "h_game"
        h_exe = h_dir / "h.exe"
        h_exe.parent.mkdir(parents=True)
        h_exe.write_bytes(b"MZ")
        (home / ".config" / "heroic" / "gog_store").mkdir(parents=True)
        (home / ".config" / "heroic" / "gog_store" / "installed.json").write_text(
            json.dumps(
                {
                    "installed": [
                        {
                            "appName": "h1",
                            "title": "Heroic Game",
                            "install_path": str(h_dir),
                            "executable": "h.exe",
                            "platform": "windows",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

        # 3. Bottles
        b_dir = home / ".local" / "share" / "bottles" / "bottles" / "B1"
        b_exe = b_dir / "drive_c" / "b.exe"
        b_exe.parent.mkdir(parents=True)
        b_exe.write_bytes(b"MZ")
        (b_dir / "bottle.yml").write_text(
            "Name: B1\nExternal_Programs:\n  p1:\n    name: Bottles Game\n    path: 'C:\\b.exe'\n",
            encoding="utf-8",
        )

        all_games = launcher_scan.scan_external_launcher_games(home)
        sources = {g.source: g.name for g in all_games}
        assert sources == {
            "lutris": "Lutris Game",
            "heroic": "Heroic Game",
            "bottles": "Bottles Game",
        }


def test_configured_prefix_roots_reads_launcher_settings(tmp_path):
    import json

    from home2play.launcher_scan import bottles_roots, configured_prefix_roots

    home = tmp_path
    custom = tmp_path / "ssd" / "HeroicPrefixes"
    custom.mkdir(parents=True)
    game_pfx = tmp_path / "ssd" / "Other" / "My Game"
    game_pfx.mkdir(parents=True)
    heroic = home / ".config" / "heroic"
    (heroic / "GamesConfig").mkdir(parents=True)
    (heroic / "config.json").write_text(json.dumps({"defaultSettings": {"defaultWinePrefixDir": str(custom)}}))
    (heroic / "GamesConfig" / "abc.json").write_text(json.dumps({"abc": {"winePrefix": str(game_pfx)}}))
    lutris_pfx = tmp_path / "hdd" / "lutris" / "g1"
    lutris_pfx.mkdir(parents=True)
    games = home / ".local" / "share" / "lutris" / "games"  # no ~/.config/lutris: data dir
    games.mkdir(parents=True)
    (games / "g1-123.yml").write_text(f"game:\n  exe: /x/g.exe\n  prefix: {lutris_pfx}\n")
    bottles_custom = tmp_path / "hdd" / "bottles"
    bottles_custom.mkdir(parents=True)
    base = home / ".local" / "share" / "bottles"
    base.mkdir(parents=True)
    (base / "data.yml").write_text(f"custom_bottles_path: {bottles_custom}\n")

    roots = configured_prefix_roots(home)
    assert custom in roots
    assert game_pfx.parent in roots
    assert lutris_pfx.parent in roots
    assert bottles_custom in roots
    assert (bottles_custom, False) in bottles_roots(home)


def test_configured_prefix_roots_tilde_only_at_start(tmp_path):
    import json

    from home2play.launcher_scan import configured_prefix_roots

    odd = tmp_path / "mnt" / "Foo~Bar"
    (odd / "pfx").mkdir(parents=True)
    heroic = tmp_path / ".config" / "heroic"
    (heroic / "GamesConfig").mkdir(parents=True)
    (heroic / "GamesConfig" / "x.json").write_text(json.dumps({"x": {"winePrefix": str(odd / "pfx")}}))
    (tmp_path / "Games" / "Heroic" / "Prefixes").mkdir(parents=True)
    (heroic / "config.json").write_text(json.dumps({"defaultSettings": {"defaultWinePrefixDir": "~/Games/Heroic/Prefixes"}}))
    roots = configured_prefix_roots(tmp_path)
    assert odd in roots and tmp_path / "Games" / "Heroic" / "Prefixes" in roots


def test_cleanup_roots_leave_out_configured_ones(tmp_path, monkeypatch):
    """Config-derived roots can be broad (~/Games): they find prefixes, never list them to delete."""
    from pathlib import Path

    from home2play import cleanup_scan, launcher_scan, steam_prefixes

    extra = tmp_path / "Games"
    monkeypatch.setattr(launcher_scan, "configured_prefix_roots", lambda home: [extra])
    assert extra in steam_prefixes.external_prefix_roots()
    assert extra not in steam_prefixes.external_prefix_roots(include_configured=False)
    assert "external_prefix_roots(include_configured=False)" in Path(cleanup_scan.__file__).read_text(encoding="utf-8")


@pytest.mark.parametrize("windows_path", [r"C:\Games\RPG\game.exe", "drive_c/Games/RPG/game.exe"])
def test_lutris_resolves_installation_inside_prefix(windows_path: str) -> None:
    home = Path.home()
    prefix = home / "Prefixes" / "RPG"
    exe = prefix / "drive_c" / "Games" / "RPG" / "game.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    config = home / ".config" / "lutris" / "games" / "rpg.yml"
    config.parent.mkdir(parents=True)
    config.write_text(f"game:\n  prefix: {prefix}\n  exe: '{windows_path}'\n", encoding="utf-8")
    games = scan_external_launcher_games(home)
    assert [game.exe_path for game in games] == [exe]


class LauncherScanTests(unittest.TestCase):
    def test_scan_external_launcher_games_lutris_heroic_bottles(self) -> None:
        with TemporaryDirectory() as tmp:
            home = Path(tmp)

            # --- Lutris ---
            lutris_game_dir = home / "Games" / "LutrisGame"
            lutris_game_dir.mkdir(parents=True)
            lutris_exe = lutris_game_dir / "game.exe"
            lutris_exe.write_bytes(b"MZ")
            lutris_pfx = home / "Prefixes" / "lutris_pfx"
            lutris_pfx.mkdir(parents=True)
            lutris_yml_dir = home / ".config" / "lutris" / "games"
            lutris_yml_dir.mkdir(parents=True)
            (lutris_yml_dir / "lutris-game-123.yml").write_text(
                f"name: Lutris Quest\n"
                f"runner: wine\n"
                f"game:\n"
                f"  exe: {lutris_exe}\n"
                f"  prefix: {lutris_pfx}\n",
                encoding="utf-8",
            )

            # --- Heroic (Legendary) ---
            heroic_dir = home / "Games" / "HeroicGame"
            heroic_dir.mkdir(parents=True)
            heroic_exe = heroic_dir / "heroic.exe"
            heroic_exe.write_bytes(b"MZ")
            heroic_pfx = home / "Prefixes" / "heroic_pfx"
            heroic_pfx.mkdir(parents=True)
            heroic_cfg = home / ".config" / "heroic"
            (heroic_cfg / "legendaryConfig" / "legendary").mkdir(parents=True)
            (heroic_cfg / "GamesConfig").mkdir(parents=True)
            (heroic_cfg / "legendaryConfig" / "legendary" / "installed.json").write_text(
                json.dumps(
                    {
                        "app123": {
                            "title": "Heroic Adventure",
                            "install_path": str(heroic_dir),
                            "executable": "heroic.exe",
                            "platform": "Windows",
                        }
                    }
                ),
                encoding="utf-8",
            )
            (heroic_cfg / "GamesConfig" / "app123.json").write_text(
                json.dumps({"app123": {"winePrefix": str(heroic_pfx)}}),
                encoding="utf-8",
            )

            # --- Bottles ---
            bottle_dir = home / ".local" / "share" / "bottles" / "bottles" / "MyBottle"
            bottle_prog_dir = bottle_dir / "drive_c" / "Program Files" / "BottleApp"
            bottle_prog_dir.mkdir(parents=True)
            bottle_exe = bottle_prog_dir / "app.exe"
            bottle_exe.write_bytes(b"MZ")
            (bottle_dir / "bottle.yml").write_text(
                "Name: MyBottle\n"
                "External_Programs:\n"
                "  prog1:\n"
                "    name: Bottle Runner\n"
                "    path: C:\\Program Files\\BottleApp\\app.exe\n",
                encoding="utf-8",
            )

            found = scan_external_launcher_games(home_dir=home)
            by_source = {g.source: g for g in found}
            self.assertIn("lutris", by_source)
            self.assertIn("heroic", by_source)
            self.assertIn("bottles", by_source)

            self.assertEqual(by_source["lutris"].name, "Lutris Quest")
            self.assertEqual(by_source["lutris"].exe_path, lutris_exe)
            self.assertEqual(by_source["lutris"].prefix_dir, lutris_pfx)

            self.assertEqual(by_source["heroic"].name, "Heroic Adventure")
            self.assertEqual(by_source["heroic"].exe_path, heroic_exe)
            self.assertEqual(by_source["heroic"].prefix_dir, heroic_pfx)

            self.assertEqual(by_source["bottles"].name, "Bottle Runner")
            self.assertEqual(by_source["bottles"].exe_path, bottle_exe)
            self.assertEqual(by_source["bottles"].prefix_dir, bottle_dir)


class TestFaugusScanner:
    """Tests for Faugus Launcher native/Flatpak scanning and hardening."""

    def test_scan_faugus_native_flatpak_steam_and_malformed(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        native_file = home / ".local" / "share" / "faugus-launcher" / "games.json"
        native_file.parent.mkdir(parents=True)
        flatpak_file = (
            home / ".var" / "app" / "io.github.Faugus.faugus-launcher" / "data" / "faugus-launcher" / "games.json"
        )
        flatpak_file.parent.mkdir(parents=True)

        win_exe = tmp_path / "games" / "WinGame" / "game.exe"
        win_exe.parent.mkdir(parents=True)
        win_exe.write_bytes(b"MZ")
        win_pfx = tmp_path / "prefixes" / "win_game"
        win_pfx.mkdir(parents=True)

        linux_bin = tmp_path / "games" / "LinuxGame" / "start.sh"
        linux_bin.parent.mkdir(parents=True)
        linux_bin.write_text("#!/bin/sh\n", encoding="utf-8")

        steam_exe = tmp_path / "games" / "SteamGame" / "steam_game.exe"
        steam_exe.parent.mkdir(parents=True)
        steam_exe.write_bytes(b"MZ")

        fp_exe = tmp_path / "games" / "FlatpakGame" / "fp.exe"
        fp_exe.parent.mkdir(parents=True)
        fp_exe.write_bytes(b"MZ")

        native_entries = [
            "not-a-dict",
            {"title": "Missing Path"},
            {"path": str(win_exe)},  # missing title
            {"title": "Missing Exe", "path": str(tmp_path / "nope.exe"), "runner": "UMU-Proton"},
            {
                "gameid": "steam-123",
                "title": "Steam Game",
                "path": str(steam_exe),
                "runner": "Steam",
            },
            {
                "gameid": "win-1",
                "title": "Hidden Windows Game",
                "path": str(win_exe),
                "prefix": str(win_pfx),
                "runner": "GE-Proton9-20",
                "hidden": True,
            },
            {
                "gameid": "lin-1",
                "title": "Native Linux Game",
                "path": str(linux_bin),
                "runner": "Linux",
                "hidden": False,
            },
        ]
        native_file.write_text(json.dumps(native_entries), encoding="utf-8")

        flatpak_entries = [
            {
                "gameid": "fp-1",
                "title": "Flatpak Faugus Game",
                "path": str(fp_exe),
                "runner": "UMU-Proton",
            }
        ]
        flatpak_file.write_text(json.dumps(flatpak_entries), encoding="utf-8")

        games = scan_external_launcher_games(home_dir=home)
        by_name = {g.name: g for g in games}
        assert set(by_name) == {"Hidden Windows Game", "Native Linux Game", "Flatpak Faugus Game"}
        assert "Steam Game" not in by_name

        win_game = by_name["Hidden Windows Game"]
        assert win_game.source == "faugus"
        assert win_game.runner == "wine"
        assert win_game.runtime == "GE-Proton9-20"
        assert win_game.prefix_dir == win_pfx
        assert win_game.launch_cmd == ["faugus-launcher", "--game", "win-1"]

        lin_game = by_name["Native Linux Game"]
        assert lin_game.source == "faugus"
        assert lin_game.runner == "linux"
        assert lin_game.runtime == ""

        fp_game = by_name["Flatpak Faugus Game"]
        assert fp_game.source == "faugus"
        assert fp_game.launch_cmd == [
            "flatpak", "run", "--command=/app/bin/faugus-launcher", "io.github.Faugus.faugus-launcher", "--game", "fp-1",
        ]

    def test_scan_faugus_invalid_and_oversized_json_do_not_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        home = tmp_path / "home"
        native_file = home / ".local" / "share" / "faugus-launcher" / "games.json"
        native_file.parent.mkdir(parents=True)
        native_file.write_text("{broken json", encoding="utf-8")
        assert launcher_scan._scan_faugus(home) == []

        native_file.write_text("[]", encoding="utf-8")
        monkeypatch.setattr(launcher_scan, "_MAX_CONFIG_BYTES", 0)
        assert launcher_scan._scan_faugus(home) == []
