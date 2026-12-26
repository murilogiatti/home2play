"""Adopted / imported games that are also Steam shortcuts: one library row, shortcut repointed."""

from __future__ import annotations

import json
import shlex
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import pytest
import vdf

from home2play import (
    fsutil,
    game_root,
    launch_options,
    library,
    manifest,
    standalone,
    standalone_launch,
    steam_compat,
    steam_prefixes,
    steam_vdf,
)
from home2play import runtime_manager as rm
from home2play import runtime_uninstall as ru
from home2play.game_root import infer_game_root_from_exe
from home2play.launch_options import _format_launch_token
from home2play.steam_compat import bulk_migrate_compat_tool, orphan_shortcut_mappings
from home2play.steam_paths import SteamPaths
from home2play.steam_vdf import ShortcutEntry, compute_shortcut_appid, load_shortcuts, update_shortcut_paths
from home2play.vdf_queue import QueuedVdfEdit, VdfEditQueue

PE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00"


def _game(tmp_path: Path, name: str, meta: dict | None = None) -> standalone.StandaloneGame:
    src = tmp_path / name
    src.mkdir()
    (src / "Game.exe").write_bytes(PE)
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        game = standalone.install_standalone_game(name, src / "Game.exe", src)
    if meta:
        game.meta.update(meta)
    return game


def _sc(appid: int, name: str, exe: str) -> ShortcutEntry:
    return ShortcutEntry("0", appid, name, f'"{exe}"', '"/old"', "", "")


def _paths(tmp_path: Path, shortcuts: dict) -> SteamPaths:
    root = tmp_path / "Steam"
    user = root / "userdata" / "1" / "config"
    user.mkdir(parents=True)
    (root / "config").mkdir()
    sv = user / "shortcuts.vdf"
    sv.write_bytes(vdf.binary_dumps({"shortcuts": shortcuts}))
    return SteamPaths(root, "1", root / "userdata" / "1", sv, user / "grid", root / "config" / "config.vdf",
                      root / "steamapps" / "compatdata")


def test_owned_shortcuts_by_manifest_appid_or_exe(tmp_path: Path) -> None:
    adopted = _game(tmp_path, "Adopted", {"source": {"origin": "steam", "shortcut_appid": 3000000001}})
    imported = _game(tmp_path, "Imported", {"steam": {"shortcut_appid": 3000000002}})
    by_exe = _game(tmp_path, "ByExe")
    other_origin = _game(tmp_path, "Heroic", {"source": {"origin": "heroic", "shortcut_appid": 3000000004}})
    entries = [
        _sc(3000000001, "Adopted", "/old/place/Game.exe"),
        _sc(3000000002, "Imported", str(imported.exe_path)),
        _sc(3000000003, "ByExe", str(by_exe.exe_path)),
        _sc(3000000004, "Heroic", "/x/y.exe"),
        _sc(3000000005, "Unrelated", "/z/z.exe"),
    ]
    owned = standalone.match_owned_shortcuts(entries, [adopted, imported, by_exe, other_origin])
    assert {k: g.name for k, g in owned.items()} == {
        3000000001: "Adopted", 3000000002: "Imported", 3000000003: "ByExe"
    }
    repairs = standalone.shortcut_path_repairs(entries, [adopted, imported, by_exe, other_origin])
    assert [(e.appid_u32, g.name) for e, g in repairs] == [(3000000001, "Adopted")]  # old folder is gone

    current = _sc(3000000006, "Adopted", str(adopted.exe_path))
    entries.append(current)
    owned = standalone.match_owned_shortcuts(entries, [adopted, imported, by_exe, other_origin])
    primary = standalone.primary_owned_shortcuts(entries, owned)
    assert primary[adopted.game_dir] == current


def test_update_shortcut_paths_keeps_the_appid(tmp_path: Path) -> None:
    signed = 3000000001 - (1 << 32)
    paths = _paths(tmp_path, {"0": {"appid": signed, "AppName": "G", "Exe": '"/old/G.exe"', "StartDir": '"/old"',
                                    "LaunchOptions": "MANGOHUD=1 %command%"}})
    new_exe = tmp_path / "lib" / "G" / "G.exe"
    new_exe.parent.mkdir(parents=True)
    new_exe.touch()
    assert update_shortcut_paths(paths, 3000000001, new_exe, new_exe.parent, expected_exe="/old/G.exe")
    (entry,) = load_shortcuts(paths.shortcuts_vdf)
    assert entry.appid_u32 == 3000000001 and entry.exe == f'"{new_exe}"' and entry.start_dir == f'"{new_exe.parent}"'
    assert entry.launch_options == "MANGOHUD=1 %command%"
    assert not update_shortcut_paths(paths, 123, new_exe, new_exe.parent, expected_exe="/old/G.exe")
    assert update_shortcut_paths(paths, 3000000001, new_exe, new_exe.parent, expected_exe="/old/G.exe")


def test_hydra_match_uses_original_path_without_appid(tmp_path: Path) -> None:
    original = tmp_path / "old"
    game = _game(tmp_path, "Adopted", {"source": {
        "kind": "adopted", "origin": "hydra", "original_game_dir": str(original),
    }})
    game.exe_path = game.game_dir / "Binaries" / "Play.exe"
    game.exe_path.parent.mkdir(parents=True)
    game.exe_path.touch()
    linked = ShortcutEntry("0", 3000000001, "Old title", f'"{original}/Binaries/Play.exe"', f'"{original}"', "", "")
    same_name = _sc(3000000002, "Adopted", str(original / "Different.exe"))
    assert standalone.shortcut_path_repairs([linked, same_name], [game], "1") == [(linked, game)]
    assert standalone.repaired_shortcut_start_dir(linked, game) == game.game_dir
    assert standalone.match_owned_shortcuts([linked], [game], "2") == {linked.appid_u32: game}


def test_shortcut_edited_after_queueing_is_preserved(tmp_path: Path) -> None:
    paths = _paths(tmp_path, {"0": {"appid": 3000000001 - (1 << 32), "exe": '"/different/G.exe"'}})
    before = paths.shortcuts_vdf.read_bytes()
    new_exe = tmp_path / "G.exe"
    new_exe.touch()
    with pytest.raises(ValueError, match="target changed"):
        update_shortcut_paths(paths, 3000000001, new_exe, tmp_path, expected_exe="/old/G.exe")
    assert paths.shortcuts_vdf.read_bytes() == before


def test_queue_applies_the_repoint(tmp_path: Path) -> None:
    paths = _paths(tmp_path, {"0": {"appid": 3000000001 - (1 << 32), "AppName": "G", "Exe": '"/old/G.exe"',
                                    "StartDir": '"/old"'}})
    other = paths.steam_root / "userdata" / "2" / "config" / "shortcuts.vdf"
    other.parent.mkdir(parents=True)
    other.write_bytes(paths.shortcuts_vdf.read_bytes())
    new_exe = tmp_path / "G.exe"
    new_exe.touch()
    queue = VdfEditQueue()
    queue.enqueue(QueuedVdfEdit("update_shortcut_paths:2:3000000001", "update_shortcut_paths", 3000000001, "G",
                                {"exe_path": str(new_exe), "start_dir": str(tmp_path), "user_id": "2",
                                 "steam_root": str(paths.steam_root), "expected_exe": '"/old/G.exe"'}))
    assert queue.apply_all(paths).applied == 1
    assert load_shortcuts(paths.shortcuts_vdf)[0].exe == '"/old/G.exe"'
    assert load_shortcuts(other)[0].exe == f'"{new_exe}"'


def test_queued_install_shortcut_shares_prefix_and_preserves_same_name(tmp_path: Path) -> None:
    game = _game(tmp_path, "Indie")
    paths = _paths(tmp_path, {"0": {
        "appid": 3000000001 - (1 << 32), "AppName": game.name, "Exe": '"/old/other.exe"',
    }})
    appid, _ = compute_shortcut_appid(f'"{game.exe_path}"', game.name)
    queue_path = tmp_path / "queue.json"
    edit = QueuedVdfEdit(
        "add-installed", "add_installed_game", 0, game.name,
        {"game_dir": str(game.game_dir), "uid": game.uid, "user_id": paths.user_id,
         "steam_root": str(paths.steam_root)},
    )
    VdfEditQueue(queue_path).enqueue(edit)
    queue = VdfEditQueue(queue_path)
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        assert queue.apply_all(paths).applied == 1
    assert {e.appid_u32 for e in load_shortcuts(paths.shortcuts_vdf)} == {3000000001, appid}
    compat = paths.compatdata_dir / str(appid)
    assert compat.is_symlink() and compat.resolve() == game.prefix_dir.resolve()

    unchanged = paths.shortcuts_vdf.read_bytes()
    queue.enqueue(edit)
    assert queue.apply_all(paths).applied == 1
    assert paths.shortcuts_vdf.read_bytes() == unchanged


def test_steam_add_failure_rolls_back_shortcut_and_config(tmp_path: Path) -> None:
    game = _game(tmp_path, "Indie")
    paths = _paths(tmp_path, {})
    original = paths.shortcuts_vdf.read_bytes()
    with (
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
        mock.patch.object(standalone_launch, "link_compatdata_to_prefix", side_effect=OSError("cannot link")),
        pytest.raises(OSError, match="cannot link"),
    ):
        standalone.add_installed_game_to_steam(paths, game.game_dir, game.uid)
    assert paths.shortcuts_vdf.read_bytes() == original and not paths.config_vdf.exists()


def test_runtime_uninstall_lists_and_removes(tmp_path: Path) -> None:
    (rm.get_umu_dir()).mkdir(parents=True)
    (rm.get_umu_run_path()).write_bytes(b"x" * 10)
    ge = rm.get_compat_tools_dir() / "GE-Proton11-3"
    ge.mkdir(parents=True)
    (ge / "proton").write_text("#!/bin/sh\n")
    (ge / ".deckinstall-managed").write_text("GE-Proton11-3\n")
    unmanaged = rm.get_compat_tools_dir() / "GE-Proton10-99"
    unmanaged.mkdir()
    game = _game(tmp_path, "Alpha")
    items = {i.name: i for i in ru.list_runtimes(None)}
    assert items["umu-run"].size_bytes == 10
    assert items["umu-run"].users == (game.name,)
    assert items["GE-Proton11-3"].users == ()
    removed, errors = ru.uninstall([items["umu-run"], items["GE-Proton11-3"]])
    assert sorted(removed) == ["GE-Proton11-3", "umu-run"] and errors == []
    assert not rm.get_umu_dir().exists() and not ge.exists()
    assert unmanaged.is_dir()
    assert [i.name for i in ru.list_runtimes(None)] == []


def test_orphan_cleanup_checks_other_accounts_and_rejects_corruption(tmp_path: Path) -> None:
    active, other, orphan = 0x80000001, 0x80000002, 0x80000003
    paths = _paths(tmp_path, {"0": {"appid": active - (1 << 32)}})
    paths.config_vdf.write_text('"InstallConfigStore" {}')
    assert bulk_migrate_compat_tool(paths.config_vdf, [active, other, orphan], "proton_11") == 3
    other_file = paths.steam_root / "userdata" / "2" / "config" / "shortcuts.vdf"
    other_file.parent.mkdir(parents=True)
    other_file.write_bytes(vdf.binary_dumps({"shortcuts": {"0": {"appid": other - (1 << 32)}}}))
    assert orphan_shortcut_mappings(paths) == [orphan]
    other_file.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="Could not read"):
        orphan_shortcut_mappings(paths)


def test_shortcut_appid_matches_known_values() -> None:
    """Pinned values (zlib CRC-32 of exe + name, high bit set), so a changed formula fails here.

    Not computed with compute_shortcut_appid itself: the expected numbers are literals.
    """
    from home2play.steam_vdf import compute_shortcut_appid

    assert compute_shortcut_appid('"/x/Game.exe"', "Game") == (3957193948, -337773348)
    assert compute_shortcut_appid('"/home/deck/DeckInstall/Games/Game/launch.sh"', "My Game") == (
        3175149192, -1119818104,
    )


def _make_steam_p1(root: Path) -> SteamPaths:
    steam = root / "Steam"
    user = steam / "userdata" / "10"
    (user / "config").mkdir(parents=True)
    (steam / "config").mkdir(parents=True)
    (steam / "steamapps" / "compatdata").mkdir(parents=True)
    return SteamPaths(
        steam_root=steam,
        user_id="10",
        userdata_dir=user,
        shortcuts_vdf=user / "config" / "shortcuts.vdf",
        grid_dir=user / "config" / "grid",
        config_vdf=steam / "config" / "config.vdf",
        compatdata_dir=steam / "steamapps" / "compatdata",
    )


def test_vdfdict_updates_and_deletes_without_duplicate_keys(tmp_path: Path) -> None:
    paths = _make_steam_p1(tmp_path)
    paths.config_vdf.write_text('"InstallConfigStore"\n{\n}\n', encoding="utf-8")
    steam_compat.set_compat_tool(paths.config_vdf, 3000000001, "proton_10")
    steam_compat.set_compat_tool(paths.config_vdf, 3000000001, "proton_11")
    steam_compat.bulk_migrate_compat_tool(paths.config_vdf, [3000000001], "GE-Proton11-12")
    raw = paths.config_vdf.read_text(encoding="utf-8")
    assert raw.count('"3000000001"') == 1
    assert "GE-Proton11-12" in raw
    steam_compat.remove_compat_tool(paths.config_vdf, 3000000001)
    assert '"3000000001"' not in paths.config_vdf.read_text(encoding="utf-8")

    local_cfg = paths.userdata_dir / "config" / "localconfig.vdf"
    local_cfg.write_text('"UserLocalConfigStore"\n{\n}\n', encoding="utf-8")
    assert steam_compat.set_steam_app_launch_options(paths, 555, "FIRST=1 %command%")
    assert steam_compat.set_steam_app_launch_options(paths, 555, "SECOND=1 %command%")
    assert steam_compat.get_steam_app_launch_options(paths, 555) == "SECOND=1 %command%"
    assert local_cfg.read_text(encoding="utf-8").lower().count('"launchoptions"') == 1


def test_legacy_shortcut_without_appid_does_not_touch_compatdata_zero(tmp_path: Path) -> None:
    paths = _make_steam_p1(tmp_path)
    paths.config_vdf.write_text(
        '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n'
        '\t\t\t{\n\t\t\t\t"CompatToolMapping"\n\t\t\t\t{\n\t\t\t\t\t"0"\n'
        '\t\t\t\t\t{\n\t\t\t\t\t\t"name"\t"proton_11"\n\t\t\t\t\t}\n\t\t\t\t}\n'
        '\t\t\t}\n\t\t}\n\t}\n}\n',
        encoding="utf-8",
    )
    (paths.compatdata_dir / "0").mkdir(parents=True)
    (paths.compatdata_dir / "0" / "global.txt").write_text("keep", encoding="utf-8")

    old_exe = tmp_path / "Games" / "Indie" / "game.exe"
    old_exe.parent.mkdir(parents=True)
    old_exe.write_bytes(b"MZ")
    paths.shortcuts_vdf.write_bytes(
        vdf.binary_dumps({"shortcuts": {"0": {"AppName": "Indie", "Exe": f'"{old_exe}"', "StartDir": f'"{old_exe.parent}"'}}})
    )
    loaded = steam_vdf.load_shortcuts(paths.shortcuts_vdf)
    assert len(loaded) == 1
    expected_appid = loaded[0].appid_u32
    assert expected_appid >= 0x80000000

    # Replace via add_or_update_shortcut pointing to another location: compatdata/0 must stay intact.
    new_exe = tmp_path / "DeckInstall" / "Games" / "Indie" / "game.exe"
    new_exe.parent.mkdir(parents=True)
    new_exe.write_bytes(b"MZ")
    with mock.patch("home2play.steam_paths.find_default_proton_name", return_value="proton_11"):
        new_appid = steam_vdf.add_or_update_shortcut(paths, "Indie", new_exe, enable_proton=False)
    assert new_appid >= 0x80000000
    assert (paths.compatdata_dir / "0" / "global.txt").read_text(encoding="utf-8") == "keep"
    assert '"0"' in paths.config_vdf.read_text(encoding="utf-8")


def test_format_launch_token_rejects_command_substitution_in_double_quotes() -> None:
    # Safe double-quoted strings and env var expansions stay preserved
    assert launch_options._format_launch_token('--opt="a b"') == '--opt="a b"'
    assert launch_options._format_launch_token('FOO="bar\\"baz"') == 'FOO="bar\\"baz"'
    assert launch_options._format_launch_token('FOO="$HOME/a b"') == 'FOO="$HOME/a b"'
    assert launch_options._format_launch_token('FOO="${HOME}/a b"') == 'FOO="${HOME}/a b"'

    # Command substitutions inside double quotes must be shell-quoted as literals
    for tricky in ('"$(id)"', 'FOO="$(id)"', '--x="`id`"', '>"$(id)"'):
        formatted = launch_options._format_launch_token(tricky)
        assert formatted != tricky


def _home_pa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(h / ".cache"))
    monkeypatch.setenv("STEAM_EXTRA_COMPAT_TOOLS_PATHS", "")
    return h


def _write_pe_pa(exe: Path) -> Path:
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(PE)
    return exe


def test_infer_game_root_and_protected_dirs_cover_mnt_media_and_deckinstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home_pa(tmp_path, monkeypatch)

    # Synthetic /mnt and /media paths never collapse to the mountpoint or disk root.
    assert game_root.infer_game_root_from_exe(Path("/mnt/ssd/Games/MyGame/game.exe")) == Path(
        "/mnt/ssd/Games/MyGame"
    ).resolve()
    with pytest.raises(ValueError):
        game_root.infer_game_root_from_exe(Path("/mnt/ssd/game.exe"))

    assert game_root.infer_game_root_from_exe(Path("/media/user/Disk/Games/MyGame/game.exe")) == Path(
        "/media/user/Disk/Games/MyGame"
    ).resolve()
    with pytest.raises(ValueError):
        game_root.infer_game_root_from_exe(Path("/media/user/Disk/game.exe"))

    # ~/home2play internal library root is protected.
    di_game_exe = _write_pe_pa(home / "home2play" / "Games" / "MyGame" / "Binaries" / "Win64" / "Game.exe")
    assert game_root.infer_game_root_from_exe(di_game_exe) == (home / "home2play" / "Games" / "MyGame").resolve()
    with pytest.raises(ValueError):
        game_root.infer_game_root_from_exe(_write_pe_pa(home / "home2play" / "Loose.exe"))
    with pytest.raises(ValueError):
        game_root.infer_game_root_from_exe(_write_pe_pa(home / "home2play" / "Games" / "Loose.exe"))

    # A directory containing library.json (on any disk) is also a protected library root.
    ext_lib = tmp_path / "ext" / "home2play"
    ext_lib.mkdir(parents=True)
    (ext_lib / "library.json").write_text('{"version": 1}\n', encoding="utf-8")
    ext_exe = _write_pe_pa(ext_lib / "Games" / "Alpha" / "alpha.exe")
    assert game_root.infer_game_root_from_exe(ext_exe) == (ext_lib / "Games" / "Alpha").resolve()

    assert standalone._is_protected_dir(home / "home2play")
    assert standalone._is_protected_dir(home / "home2play" / "Games")
    assert standalone._is_protected_dir(ext_lib)
    assert standalone._is_protected_dir(Path("/mnt/ssd"))
    assert not standalone._is_protected_dir(ext_lib / "Games" / "Alpha")


def _make_dummy_pe(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal MZ/PE header so detect_exe_kind recognizes a Windows PE executable
    data = bytearray(0x100)
    data[0:2] = b"MZ"
    data[0x3C:0x40] = (0x80).to_bytes(4, "little")
    data[0x80:0x84] = b"PE\x00\x00"
    data[0x84:0x86] = (0x8664).to_bytes(2, "little")
    path.write_bytes(bytes(data))


class TestSteamVdfRegressions(unittest.TestCase):
    def test_infer_game_root_desktop_stfolder_and_multigame(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            desktop = fake_home / "Desktop"
            desktop.mkdir(parents=True)
            loose_desktop_exe = desktop / "loose.exe"
            _make_dummy_pe(loose_desktop_exe)

            desktop_game_exe = desktop / "KIBORG" / "KIBORG.exe"
            _make_dummy_pe(desktop_game_exe)

            sync_root = fake_home / "SyncGames"
            (sync_root / ".stfolder").mkdir(parents=True)
            loose_sync_exe = sync_root / "loose.exe"
            _make_dummy_pe(loose_sync_exe)
            nested_sync_exe = sync_root / "KIBORG" / "Binaries" / "Win64" / "KIBORG-Win64-Shipping.exe"
            _make_dummy_pe(nested_sync_exe)

            container = fake_home / "CustomContainer"
            _make_dummy_pe(container / "GameA" / "a.exe")
            _make_dummy_pe(container / "GameB" / "b.exe")
            loose_container_exe = container / "loose.exe"
            _make_dummy_pe(loose_container_exe)

            with mock.patch("pathlib.Path.home", return_value=fake_home):
                with self.assertRaises(ValueError):
                    infer_game_root_from_exe(loose_desktop_exe)
                self.assertEqual(
                    infer_game_root_from_exe(desktop_game_exe),
                    (desktop / "KIBORG").resolve(),
                )

                with self.assertRaises(ValueError):
                    infer_game_root_from_exe(loose_sync_exe)
                self.assertEqual(
                    infer_game_root_from_exe(nested_sync_exe),
                    (sync_root / "KIBORG").resolve(),
                )

                with self.assertRaises(ValueError):
                    infer_game_root_from_exe(loose_container_exe)
                self.assertEqual(
                    infer_game_root_from_exe(container / "GameA" / "a.exe"),
                    (container / "GameA").resolve(),
                )

    def test_format_launch_token_quotes_shell_metacharacters_with_quotes(self) -> None:
        tricky_tokens = [
            'foo"bar;rm -rf /',
            'a|b"c',
            "x&y'z",
            'MY_VAR="val";id',
        ]
        for tok in tricky_tokens:
            formatted = _format_launch_token(tok)
            if "=" in tok and tok.split("=", 1)[0].isidentifier():
                val_part = formatted.split("=", 1)[1]
                self.assertEqual(shlex.split(val_part), [tok.split("=", 1)[1]])
            else:
                self.assertEqual(shlex.split(formatted), [tok])

    def test_steam_vdf_hardening_shortcuts_config_sd_card_and_quotes(self) -> None:
        from home2play import game_root, launch_options, steam_compat, steam_vdf

        self.assertEqual(launch_options._format_launch_token('--opt="a b"'), '--opt="a b"')
        self.assertEqual(launch_options._format_launch_token('FOO="bar\\"baz"'), 'FOO="bar\\"baz"')

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corrupt = root / "shortcuts.vdf"
            corrupt.write_bytes(b"\xff\xfe\x00corrupt")
            self.assertEqual(steam_vdf.load_shortcuts(corrupt), [])

            cfg = root / "config.vdf"
            cfg.write_text(
                '"InstallConfigStore"\n{\n\t"software"\n\t{\n\t\t"valve"\n\t\t{\n\t\t\t"steam"\n\t\t\t{\n\t\t\t}\n\t\t}\n\t}\n}\n',
                encoding="utf-8",
            )
            steam_compat.set_compat_tool(cfg, 12345, "GE-Proton11-1")
            text = cfg.read_text(encoding="utf-8")
            self.assertIn("12345", text)
            self.assertEqual(text.lower().count('"software"'), 1)
            steam_compat.remove_compat_tool(cfg, 12345)
            self.assertNotIn("12345", cfg.read_text(encoding="utf-8"))

        sd_exe = Path("/run/media/deck/SDCard/MyGame/Binaries/Win64/Game.exe")
        self.assertEqual(game_root.infer_game_root_from_exe(sd_exe), Path("/run/media/deck/SDCard/MyGame"))
        with self.assertRaises(ValueError):
            game_root.infer_game_root_from_exe(Path("/run/media/deck/SDCard/Game.exe"))

    def test_file_lock_rejects_symlinked_lockfile(self) -> None:
        from home2play import steam_vdf

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_lock = root / "real.lock"
            real_lock.write_text("", encoding="utf-8")
            sym_lock = root / "sym.lock"
            sym_lock.symlink_to(real_lock)

            with self.assertRaisesRegex(RuntimeError, "Refusing symlink lockfile"):
                with steam_vdf._file_lock(sym_lock):
                    pass


def _make_steam_paths_pc(root: Path, user_id: str = "12345") -> SteamPaths:
    userdata = root / "userdata" / user_id
    cfg = root / "config"
    (userdata / "config" / "grid").mkdir(parents=True, exist_ok=True)
    cfg.mkdir(parents=True, exist_ok=True)
    (root / "steamapps" / "compatdata").mkdir(parents=True, exist_ok=True)
    (cfg / "loginusers.vdf").write_text('"users" {}\n', encoding="utf-8")
    shortcuts = userdata / "config" / "shortcuts.vdf"
    if not shortcuts.exists():
        shortcuts.write_bytes(vdf.binary_dumps({"shortcuts": {}}))
    config_vdf = cfg / "config.vdf"
    if not config_vdf.exists():
        config_vdf.write_text('"InstallConfigStore"\n{\n}\n', encoding="utf-8")
    localconfig = userdata / "config" / "localconfig.vdf"
    if not localconfig.exists():
        localconfig.write_text('"UserLocalConfigStore"\n{\n}\n', encoding="utf-8")
    return SteamPaths(
        steam_root=root,
        user_id=user_id,
        userdata_dir=userdata,
        shortcuts_vdf=shortcuts,
        grid_dir=userdata / "config" / "grid",
        config_vdf=config_vdf,
        compatdata_dir=root / "steamapps" / "compatdata",
    )


def _install_v2_game_pc(
    lib: library.Library,
    name: str,
    *,
    uid: str | None = None,
    with_prefix: bool = True,
    with_cache: bool = False,
) -> standalone.StandaloneGame:
    slug = fsutil.sanitize_dir_name(name)
    gdir = lib.games_dir / slug
    gdir.mkdir(parents=True, exist_ok=True)
    exe = gdir / f"{slug}.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 64)
    uid_val = uid or manifest.new_uid()
    pfx = (lib.prefixes_dir if lib.unix_fs else library.internal_library_root() / library.PREFIXES) / uid_val
    if with_prefix:
        (pfx / "drive_c" / "users" / "steamuser" / "Documents").mkdir(parents=True, exist_ok=True)
        (pfx / "pfx").symlink_to(".")
    cache: Path | None = None
    if with_cache:
        cache = (lib.caches_dir if lib.unix_fs else library.internal_library_root() / library.CACHES) / uid_val
        (cache / "shader.bin").parent.mkdir(parents=True, exist_ok=True)
        (cache / "shader.bin").write_bytes(b"C" * 32)
    game = standalone.StandaloneGame(
        name=name,
        game_dir=gdir,
        exe_path=exe,
        prefix_dir=pfx,
        proton_name="",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=gdir / "launch.sh",
        desktop_file=Path.home() / ".local" / "share" / "applications" / f"deckinstall-{slug}.desktop",
        desktop_shortcut=None,
        cache_dir=cache,
        uid=uid_val,
        schema=2,
        meta={
            "created_at": manifest.now_iso(),
            "source": {"kind": "installed"},
            "proton_mode": "default",
            "prefix_location": "library" if lib.unix_fs else "internal",
        },
    )
    standalone.refresh_integration_files(game)
    mpath = standalone._write_manifest(game)
    standalone._register_standalone_game(game, mpath)
    library.record_game(lib.root, uid_val, name, gdir)
    return game


def test_canonical_lock_anchor_and_non_blocking_distinct_locks(tmp_path: Path) -> None:
    paths_a = _make_steam_paths_pc(tmp_path / "steam_a")
    assert steam_vdf._canonical_steam_lock_anchor(paths_a.shortcuts_vdf) == paths_a.steam_root.resolve()
    assert steam_vdf._canonical_steam_lock_anchor(paths_a.config_vdf) == paths_a.steam_root.resolve()
    assert steam_vdf._canonical_steam_lock_anchor(paths_a.localconfig_vdf) == paths_a.steam_root.resolve()

    lock_1 = tmp_path / "locks" / "one.lock"
    lock_2 = tmp_path / "locks" / "two.lock"
    entered_1 = threading.Event()
    entered_2 = threading.Event()
    release_1 = threading.Event()

    def _hold_first() -> None:
        with steam_vdf._file_lock(lock_1):
            entered_1.set()
            release_1.wait(timeout=3.0)

    t1 = threading.Thread(target=_hold_first)
    t1.start()
    try:
        assert entered_1.wait(timeout=2.0)
        with steam_vdf._file_lock(lock_2):
            entered_2.set()
        assert entered_2.is_set()
    finally:
        release_1.set()
        t1.join(timeout=2.0)


def test_case_insensitive_compat_and_shortcuts_vdf_handling(tmp_path: Path) -> None:
    paths = _make_steam_paths_pc(tmp_path / "steam")
    exe = tmp_path / "game" / "game.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    appid, s32 = steam_vdf.compute_shortcut_appid(f'"{exe}"', "LowerCase")
    paths.shortcuts_vdf.write_bytes(
        vdf.binary_dumps(
            {
                "shortcuts": {
                    "0": {
                        "appid": s32,
                        "appname": "LowerCase",
                        "exe": f'"{exe}"',
                        "startdir": f'"{exe.parent}"',
                        "launchoptions": "FOO=1 %command%",
                        "lastplaytime": 777,
                    }
                }
            }
        )
    )
    paths.config_vdf.write_text(
        '"InstallConfigStore"\n{\n\t"Software"\n\t{\n\t\t"Valve"\n\t\t{\n\t\t\t"Steam"\n'
        f'\t\t\t{{\n\t\t\t\t"compattoolmapping"\n\t\t\t\t{{\n\t\t\t\t\t"{appid}"\n'
        '\t\t\t\t\t{\n\t\t\t\t\t\t"name"\t\t"GE-Proton9-1"\n\t\t\t\t\t}\n\t\t\t\t}\n\t\t\t}\n\t\t}\n\t}\n}\n',
        encoding="utf-8",
    )

    loaded = steam_vdf.load_shortcuts(paths.shortcuts_vdf, strict=True)
    assert len(loaded) == 1
    assert loaded[0].launch_options == "FOO=1 %command%"
    assert steam_compat.get_shortcut_proton(paths.config_vdf, appid) == "GE-Proton9-1"

    assert steam_vdf.update_shortcut_launch_options(paths, appid, "BAR=2 %command%")
    raw_after = vdf.binary_loads(paths.shortcuts_vdf.read_bytes())["shortcuts"]["0"]
    assert raw_after["LaunchOptions"] == "BAR=2 %command%"
    assert "launchoptions" not in raw_after
    assert raw_after["lastplaytime"] == 777


def test_add_or_update_shortcut_migrates_symlinked_compatdata(tmp_path: Path) -> None:
    paths = _make_steam_paths_pc(tmp_path / "steam", user_id="1001")
    old_exe = tmp_path / "old" / "game.exe"
    new_exe = tmp_path / "new" / "game.exe"
    old_exe.parent.mkdir(parents=True)
    new_exe.parent.mkdir(parents=True)
    old_exe.write_bytes(b"MZ")
    new_exe.write_bytes(b"MZ")

    old_appid = steam_vdf.add_or_update_shortcut(paths, "Relinked", old_exe)
    target_pfx = tmp_path / "real_prefix"
    (target_pfx / "drive_c").mkdir(parents=True)
    old_compat = paths.compatdata_dir / str(old_appid)
    old_compat.symlink_to(target_pfx)

    old_exe.unlink()  # A moved game, distinct from a second installed game with the same title.
    new_appid = steam_vdf.add_or_update_shortcut(paths, "Relinked", new_exe)
    new_compat = paths.compatdata_dir / str(new_appid)
    assert new_appid != old_appid
    assert new_compat.is_symlink() and new_compat.resolve() == target_pfx.resolve()
    assert not old_compat.exists() and not old_compat.is_symlink()


def test_old_backup_check_maps_across_steam_and_standalone(tmp_path: Path) -> None:
    # 1. Backup from a Steam key -> checked against the Standalone copy on a PC without Steam
    lib = library.ensure_library(library.internal_library_root(), internal=True)
    game = _install_v2_game_pc(lib, "Hollow Knight", with_prefix=True)
    zip_steam = tmp_path / "from_steam.zip"
    with zipfile.ZipFile(zip_steam, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"314159": "Hollow Knight"}))
        zf.writestr("314159/users/steamuser/Documents/save.dat", b"steam-save")

    live = game.prefix_dir / "drive_c" / "users" / "steamuser" / "Documents" / "save.dat"
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_bytes(b"other")
    assert not steam_prefixes.save_backup_matches_installed_games(None, zip_steam)
    live.write_bytes(b"steam-save")
    assert steam_prefixes.save_backup_matches_installed_games(None, zip_steam)

    # 2. Backup from a Standalone key -> checked against the Steam shortcut on SteamOS
    paths = _make_steam_paths_pc(tmp_path / "steam")
    exe = tmp_path / "g" / "celeste.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    appid = steam_vdf.add_or_update_shortcut(paths, "Celeste", exe)
    zip_sa = tmp_path / "from_standalone.zip"
    with zipfile.ZipFile(zip_sa, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"standalone-celeste": "Celeste"}))
        zf.writestr("standalone-celeste/users/steamuser/Documents/slot1.bin", b"sa-save")

    restored = paths.compatdata_dir / str(appid) / "pfx" / "drive_c" / "users" / "steamuser" / "Documents" / "slot1.bin"
    assert not steam_prefixes.save_backup_matches_installed_games(paths, zip_sa)
    restored.parent.mkdir(parents=True, exist_ok=True)
    restored.write_bytes(b"sa-save")
    assert steam_prefixes.save_backup_matches_installed_games(paths, zip_sa)
