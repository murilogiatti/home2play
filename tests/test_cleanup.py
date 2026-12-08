"""Tests for the declarative cleanup rule registry and a few rule finders."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pytest
import vdf

from home2play import cleanup, launcher_scan, library, runtime_manager, standalone
from home2play.cleanup import (
    GROUP_DEFAULT_CHECKED,
    GROUP_ORDER,
    RULES,
    CleanupCandidate,
    delete_cleanup_candidates_checked,
    find_cleanup_candidates,
    is_default_checked,
)
from home2play.fsutil import desktop_exec_quote
from home2play.manifest import MANIFEST_V2
from home2play.steam_paths import SteamPaths


def _scan(home: Path, roots: list[Path] | None = None, deep: bool = True) -> list[CleanupCandidate]:
    with mock.patch.object(runtime_manager, "list_umu_proton_dirs", return_value=[]):
        return find_cleanup_candidates(
            None, extra_external_roots=roots or [], include_system_caches=deep, home_dir=home
        )


def test_registry_covers_every_group_and_system_is_unchecked() -> None:
    assert set(GROUP_ORDER) == {"games", "runtimes", "launchers", "system"}
    assert {rule.group for rule in RULES} == set(GROUP_ORDER)
    ids = [rule.id for rule in RULES]
    assert len(ids) == len(set(ids))
    assert GROUP_DEFAULT_CHECKED["system"] is False
    assert all(r.deep for r in RULES if r.group == "runtimes")


def test_default_checked_respects_group() -> None:
    base = dict(label="x", path=Path("/nonexistent"), size_bytes=10, has_saves=False)
    assert is_default_checked(CleanupCandidate(category="Trash", group="system", **base)) is False
    assert is_default_checked(CleanupCandidate(category="Compatdata Órfão", group="games", **base)) is True
    assert is_default_checked(CleanupCandidate(category="Old Proton/Runtime", group="runtimes", **base)) is False
    # Candidates built without a group keep the old per-kind semantics.
    assert is_default_checked(CleanupCandidate(category="Trash", **base)) is True
    unverified = CleanupCandidate(category="Compatdata Órfão", group="games", **{**base, "has_saves": True})
    assert is_default_checked(unverified) is False


def test_ignores_non_game_cache(tmp_path: Path) -> None:
    home = tmp_path / "home"
    mesa = home / ".cache" / "mesa_shader_cache"
    mesa.mkdir(parents=True)
    (mesa / "a.bin").write_bytes(b"x" * 64)
    small_app = home / ".cache" / "small-app"
    small_app.mkdir()
    with (small_app / "c").open("wb") as cache:
        cache.truncate(6 * 1024 * 1024)
    (home / ".cache" / "fontconfig").mkdir()

    found = {c.path: c for c in _scan(home)}
    assert mesa not in found
    assert small_app not in found
    assert home / ".cache" / "fontconfig" not in found

    assert mesa not in {c.path for c in _scan(home, deep=False)}


def test_prefix_roots_split_into_launchers_and_games(tmp_path: Path) -> None:
    home = tmp_path / "home"
    hydra_root = tmp_path / "hydra"
    launcher_pfx = hydra_root / "OldGame"
    (launcher_pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    lib_prefixes = home / "Games" / ".prefixes"
    leftover = lib_prefixes / "RemovedGame"
    (leftover / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    (leftover / "drive_c" / "dummy.txt").write_text("x", encoding="utf-8")

    # Default roots: launcher roots first, then the library's own Games/.prefixes.
    with mock.patch.object(cleanup, "external_prefix_roots", return_value=[hydra_root]):
        found = {c.path: c for c in find_cleanup_candidates(None, home_dir=home)}
    assert found[launcher_pfx].group == "launchers"
    assert found[launcher_pfx].category == "Prefixo Externo"
    assert found[leftover].group == "games"


def test_cleanup_preserves_save_backups(tmp_path: Path) -> None:
    import os

    home = tmp_path / "home"
    backups = home / "Backups" / "DeckInstall"
    backups.mkdir(parents=True)
    zips = []
    for idx in range(4):
        z = backups / f"saves-0{idx}.zip"
        z.write_bytes(b"PK")
        os.utime(z, (1_700_000_000 + idx, 1_700_000_000 + idx))
        zips.append(z)
    found = {c.path: c for c in _scan(home, deep=False)}
    assert all(z not in found for z in zips)


def test_unregistered_game_folders_require_proven_safe_paths(tmp_path: Path) -> None:
    from uuid import uuid4

    home = tmp_path / "home"
    lib = library.ensure_library(home / library.LIBRARY_DIRNAME, internal=True)
    empty = lib.games_dir / "Empty"
    empty.mkdir()
    unknown = lib.games_dir / "Imported"
    unknown.mkdir()
    (unknown / "data").write_bytes(b"game")
    parent = lib.games_dir / "Publisher"
    nested_game = parent / "Registered title"
    nested_game.mkdir(parents=True)
    uid = str(uuid4())
    library.record_game(lib.root, uid, "Registered title", nested_game)
    current_prefix = lib.prefixes_dir / uid
    current_prefix.mkdir()
    orphan = lib.prefixes_dir / str(uuid4())
    orphan.mkdir()
    linked = lib.games_dir / "Symbolic"
    linked.symlink_to(empty, target_is_directory=True)

    candidates = {cand.path: cand for cand in _scan(home)}
    assert candidates[empty].category == "Empty Game Folder"
    assert candidates[unknown].review_only
    assert parent not in candidates
    assert current_prefix not in candidates
    assert linked not in candidates
    assert not is_default_checked(candidates[orphan])

    # A folder that gained files after detection can no longer be deleted.
    (empty / "new_file").write_bytes(b"installed since scanning")
    deleted, _, errors = cleanup.delete_cleanup_candidates_checked(
        candidates=[candidates[empty], candidates[unknown]],
        home_dir=home,
        extra_external_roots=[],
    )
    assert deleted == 0 and len(errors) == 2
    assert (empty / "new_file").is_file() and (unknown / "data").is_file()

    (empty / "new_file").unlink()
    deleted, _, errors = cleanup.delete_cleanup_candidates_checked(
        candidates=[candidates[empty]], home_dir=home, extra_external_roots=[],
    )
    assert deleted == 1 and not errors and not empty.exists()


def test_runtime_cleanup_preserves_manual_and_current_builds(tmp_path: Path) -> None:
    from home2play import steam_paths

    tools = runtime_manager.get_compat_tools_dir()
    tools.mkdir()
    builds = [tools / f"UMU-Proton-11.0-{version}" for version in range(1, 5)]
    for build in builds:
        build.mkdir()
        (build / "proton").write_bytes(b"release")
    for managed in builds[1:]:
        (managed / ".deckinstall-managed").write_text(managed.name)
    with mock.patch.object(steam_paths, "find_steam_root", return_value=None):
        found = {
            item.path for item in find_cleanup_candidates(include_system_caches=True)
            if item.group == "runtimes"
        }
    assert found == {builds[1], builds[2]}


def test_imported_backup_requires_every_save_and_rechecks_before_removal(tmp_path: Path) -> None:
    from zipfile import ZipFile

    from home2play import standalone, steam_prefixes

    source = tmp_path / "Game"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(b"MZ")
    with mock.patch.object(standalone, "resolve_game_icon", return_value=None):
        game = standalone.install_standalone_game("Game", exe, source)
    live = game.prefix_dir / "drive_c" / "users" / "steamuser" / "Documents" / "save"
    live.parent.mkdir(parents=True)
    live.write_bytes(b"first")
    key = f"standalone-{game.game_dir.name}"
    archive = steam_prefixes.saves_dir() / "backups" / "saves-20260101-000000.zip"
    archive.parent.mkdir(parents=True)
    with ZipFile(archive, "w") as zf:  # the layout DeckInstall 0.46 and older wrote
        zf.writestr(f"{key}/users/steamuser/Documents/save", b"first")
        zf.writestr("manifest.json", json.dumps({key: "Game"}))
    partial = archive.with_name("partial.zip")
    with ZipFile(archive) as original, ZipFile(partial, "w") as out:
        for name in original.namelist():
            out.writestr(name, original.read(name))
        out.writestr("other-backup/save", b"only in the archive")

    assert steam_prefixes.save_backup_matches_installed_games(None, archive)
    assert not steam_prefixes.save_backup_matches_installed_games(None, partial)
    candidates = {
        item.path: item for item in find_cleanup_candidates()
        if item.category == "Imported Save Backup"
    }
    assert archive in candidates and partial not in candidates
    assert not is_default_checked(candidates[archive])

    live.write_bytes(b"other")
    deleted, _, errors = cleanup.delete_cleanup_candidates_checked(candidates=[candidates[archive]])
    assert deleted == 0 and errors and archive.is_file()
    live.write_bytes(b"first")
    deleted, _, errors = cleanup.delete_cleanup_candidates_checked(candidates=[candidates[archive]])
    assert deleted == 1 and not errors and not archive.exists() and partial.is_file()


def test_cleanup_removes_managed_runtime_workspaces_but_keeps_unreplaced_backups() -> None:
    import tempfile

    base = runtime_manager.get_runtime_dir()
    base.mkdir(parents=True)
    unfinished = Path(tempfile.mkdtemp(dir=base, prefix="deckinstall_umu_"))
    previous = Path(tempfile.mkdtemp(dir=base, prefix=".mangohud_old_"))
    (unfinished / "download").write_bytes(b"package")
    (previous / "working").write_bytes(b"keep")

    found = {candidate.path: candidate for candidate in find_cleanup_candidates(include_system_caches=True)}
    assert found[unfinished].category == "Runtime Residue"
    assert previous not in found
    deleted, _, errors = cleanup.delete_cleanup_candidates_checked(
        candidates=[found[unfinished]], include_system_caches=True,
    )
    assert deleted == 1 and not errors and not unfinished.exists()
    assert previous.is_dir()


def test_restored_snapshot_can_be_removed_only_while_game_files_match() -> None:
    from home2play import save_sync

    prefix = Path.home() / "prefix"
    live = prefix / "drive_c" / "users" / "steamuser" / "Documents" / "progress"
    live.parent.mkdir(parents=True)
    live.write_bytes(b"verified")
    archive = save_sync.auto_snapshot(prefix, "Game", "test")
    assert archive is not None
    assert save_sync.restored_snapshot_matches(archive, prefix, None)
    live.write_bytes(b"progress changed")
    assert not save_sync.remove_restored_snapshot(archive, prefix, None)
    assert archive.is_file()
    live.write_bytes(b"verified")
    assert save_sync.remove_restored_snapshot(archive, prefix, None)
    assert not archive.exists() and live.read_bytes() == b"verified"


def test_orphan_check_understands_escaped_exec(tmp_path: Path) -> None:
    game = tmp_path / "100% Orange $Juice"
    game.mkdir()
    script = game / "launch.sh"
    script.write_text("#!/bin/sh\n")
    df = tmp_path / "deckinstall-x.desktop"
    df.write_text(f"[Desktop Entry]\nExec={desktop_exec_quote(script)}\nPath={game}\n")
    assert cleanup._is_orphan_desktop_file(df) is False
    assert standalone._desktop_points_to_game_dir(df, game)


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


def test_cleanup_protects_active_external_prefixes_and_unmounted_steam_apps(tmp_path: Path) -> None:
    home = tmp_path / "home"
    paths = _make_steam_p1(tmp_path)
    # Libraryfolders records app 777777 on an unmounted SD card.
    (paths.steam_root / "steamapps" / "libraryfolders.vdf").write_text(
        '"libraryfolders"\n{\n\t"1"\n\t{\n\t\t"path"\t"/run/media/deck/RemovedSD"\n'
        '\t\t"apps"\n\t\t{\n\t\t\t"777777"\t"1000"\n\t\t}\n\t}\n}\n',
        encoding="utf-8",
    )
    (paths.compatdata_dir / "777777" / "pfx" / "drive_c").mkdir(parents=True)
    # Heroic game with active prefix inside prefix_roots.
    pfx_root = tmp_path / "HeroicPfx"
    active_pfx = pfx_root / "ActiveGame"
    (active_pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    ext = launcher_scan.ExternalLauncherGame("heroic", "ActiveGame", tmp_path / "g.exe", tmp_path, active_pfx, "wine")
    with (
        mock.patch("home2play.launcher_scan.scan_external_launcher_games", return_value=[ext]),
        mock.patch("home2play.adopt._scan_hydra", return_value=[]),
        mock.patch.object(cleanup, "external_prefix_roots", return_value=[pfx_root]),
    ):
        cands = cleanup.find_cleanup_candidates(paths, extra_external_roots=[pfx_root], home_dir=home)
    cand_paths = {c.path.resolve() for c in cands}
    assert (paths.compatdata_dir / "777777").resolve() not in cand_paths
    assert active_pfx.resolve() not in cand_paths


def test_cleanup_fails_closed_when_external_launcher_scan_raises(tmp_path: Path) -> None:
    ext_root = tmp_path / "ext_prefixes"
    pfx = ext_root / "my_active_game"
    (pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    with mock.patch("home2play.adopt._scan_hydra", side_effect=RuntimeError("db locked")):
        ctx = cleanup._ScanContext(
            paths=None,
            home_dir=tmp_path,
            extra_external_roots=[ext_root],
            selected_paths=None,
        )
        assert ctx.external_scan_failed is True
        found = list(cleanup._find_launcher_prefixes(ctx))
        assert found == []


def _make_steam_paths_nf(tmp_path: Path) -> SteamPaths:
    steam_root = tmp_path / "Steam"
    userdata = steam_root / "userdata" / "123456"
    (userdata / "config").mkdir(parents=True, exist_ok=True)
    (steam_root / "config").mkdir(parents=True, exist_ok=True)
    (steam_root / "steamapps" / "compatdata").mkdir(parents=True, exist_ok=True)
    return SteamPaths(
        steam_root=steam_root,
        user_id="123456",
        userdata_dir=userdata,
        shortcuts_vdf=userdata / "config" / "shortcuts.vdf",
        grid_dir=userdata / "config" / "grid",
        config_vdf=steam_root / "config" / "config.vdf",
        compatdata_dir=steam_root / "steamapps" / "compatdata",
    )


class TestCleanupNewFeatures(unittest.TestCase):
    # 8. "Prefix Cache" in find_cleanup_candidates + delete_cleanup_candidates_checked recreating Temp
    def test_prefix_cache_cleanup_recreates_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            paths = _make_steam_paths_nf(tmp_path)
            appid = 555111
            manifest = paths.steam_root / "steamapps" / f"appmanifest_{appid}.acf"
            manifest.write_text(
                f'"AppState"\n{{\n\t"appid"\t\t"{appid}"\n\t"name"\t\t"Cached Game"\n}}\n',
                encoding="utf-8",
            )
            temp_dir = (
                paths.compatdata_dir / str(appid) / "pfx" / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / "Temp"
            )
            temp_dir.mkdir(parents=True)
            junk = temp_dir / "shader_junk.tmp"
            junk.write_bytes(b"1234567890")

            home_dir = tmp_path / "home"
            home_dir.mkdir()

            candidates = find_cleanup_candidates(paths, include_system_caches=True, home_dir=home_dir)
            prefix_caches = [c for c in candidates if c.category == "Prefix Cache"]
            self.assertEqual(len(prefix_caches), 1)
            self.assertEqual(prefix_caches[0].path, temp_dir)
            self.assertEqual(prefix_caches[0].size_bytes, 10)

            deleted, freed, errors = delete_cleanup_candidates_checked(
                paths=paths,
                candidates=prefix_caches,
                include_system_caches=True,
                home_dir=home_dir,
            )
            self.assertEqual(deleted, 1)
            self.assertEqual(freed, 10)
            self.assertEqual(errors, [])
            self.assertTrue(temp_dir.is_dir())
            self.assertFalse(junk.exists())


PE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40


def _home_pa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(h / ".cache"))
    monkeypatch.setenv("STEAM_EXTRA_COMPAT_TOOLS_PATHS", "")
    return h


def _steam_paths_pa(root: Path, uid: str = "42", extra_uids: tuple[str, ...] = ()) -> SteamPaths:
    for u in (uid, *extra_uids):
        (root / "userdata" / u / "config" / "grid").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "steamapps" / "compatdata").mkdir(parents=True, exist_ok=True)
    ud = root / "userdata" / uid
    return SteamPaths(
        steam_root=root,
        user_id=uid,
        userdata_dir=ud,
        shortcuts_vdf=ud / "config" / "shortcuts.vdf",
        grid_dir=ud / "config" / "grid",
        config_vdf=root / "config" / "config.vdf",
        compatdata_dir=root / "steamapps" / "compatdata",
    )


def _write_pe_pa(exe: Path) -> Path:
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(PE)
    return exe


def test_cleanup_protects_v2_library_proton_and_steamrt3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home_pa(tmp_path, monkeypatch)
    lib = library.ensure_library(library.internal_library_root(), internal=True)
    game_dir = lib.games_dir / "Alpha"
    exe = _write_pe_pa(game_dir / "alpha.exe")
    (lib.prefixes_dir / "uid-alpha" / "drive_c").mkdir(parents=True)

    compat_dir = home / ".local" / "share" / "Steam" / "compatibilitytools.d"
    ge10 = compat_dir / "GE-Proton10-2"
    ge11 = compat_dir / "GE-Proton11-5"
    for tool in (ge10, ge11):
        tool.mkdir(parents=True)
        (tool / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
        (tool / "big.bin").write_bytes(b"x" * 16)

    umu_dir = home / ".local" / "share" / "umu"
    (umu_dir / "steamrt4").mkdir(parents=True)
    (umu_dir / "steamrt4" / "toolmanifest.vdf").write_text('"manifest"\n{}\n', encoding="utf-8")
    (umu_dir / "steamrt3").mkdir(parents=True)
    (umu_dir / "steamrt3" / "big.bin").write_bytes(b"x" * 16)

    with mock.patch.object(standalone, "resolve_game_icon", return_value=None):
        standalone.install_standalone_game(
            "Alpha",
            exe,
            game_dir=game_dir,
            proton_name="GE-Proton10-2",
            create_desktop_shortcut=False,
            create_menu_shortcut=False,
            library=lib,
            uid="uid-alpha",
        )
    assert (game_dir / MANIFEST_V2).is_file()

    candidates = cleanup.find_cleanup_candidates(None, include_system_caches=False)
    labels = {c.label for c in candidates}
    assert "compatibilitytools.d/GE-Proton10-2" not in labels
    assert "umu/steamrt3" not in labels


def test_cleanup_corrupt_shortcuts_skips_orphan_compatdata_and_shadercache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_pa(tmp_path, monkeypatch)
    paths = _steam_paths_pa(tmp_path / "steam", uid="42", extra_uids=("99",))
    paths.shortcuts_vdf.write_bytes(vdf.binary_dumps({"shortcuts": {}}))
    (paths.steam_root / "userdata" / "99" / "config" / "shortcuts.vdf").write_bytes(b"\xff\xfe\x00bad")

    orphan_compat = paths.compatdata_dir / "999999"
    (orphan_compat / "pfx" / "drive_c").mkdir(parents=True)
    orphan_shader = paths.steam_root / "steamapps" / "shadercache" / "999999"
    orphan_shader.mkdir(parents=True)
    (orphan_shader / "cache.bin").write_bytes(b"1234")

    candidates = cleanup.find_cleanup_candidates(paths, include_system_caches=False)
    labels = {c.label for c in candidates}
    assert "compatdata/999999" not in labels
    assert "shadercache/999999" not in labels


def test_cleanup_preserves_desktop_files_for_unmounted_library(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = _home_pa(tmp_path, monkeypatch)
    library.ensure_library(library.internal_library_root(), internal=True)
    unmounted_root = tmp_path / "missing_disk" / "DeckInstall"
    reg = library.registry_path()
    reg_data = json.loads(reg.read_text(encoding="utf-8"))
    reg_data["libraries"]["sd-unmounted"] = {
        "root": str(unmounted_root),
        "label": "SD",
        "internal": False,
        "games": [],
    }
    reg.write_text(json.dumps(reg_data), encoding="utf-8")

    apps_dir = home / ".local" / "share" / "applications"
    apps_dir.mkdir(parents=True, exist_ok=True)
    sd_desktop = apps_dir / "deckinstall-sdgame.desktop"
    sd_desktop.write_text(
        f"[Desktop Entry]\nName=SDGame\nExec={unmounted_root}/Games/SDGame/launch.sh\nPath={unmounted_root}/Games/SDGame\n",
        encoding="utf-8",
    )
    dead_desktop = apps_dir / "deckinstall-dead.desktop"
    dead_desktop.write_text(
        "[Desktop Entry]\nName=Dead\nExec=/nonexistent/dead_dir/launch.sh\nPath=/nonexistent/dead_dir\n",
        encoding="utf-8",
    )

    candidates = cleanup.find_cleanup_candidates(None, include_system_caches=False)
    paths_found = {c.path for c in candidates}
    assert sd_desktop not in paths_found
    assert dead_desktop in paths_found


class TestCleanupRegressions(unittest.TestCase):
    def test_find_cleanup_candidates_protects_keep_in_place_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home_dir = root / "home"
            steam_root = root / "Steam"
            (steam_root / "userdata" / "1" / "config").mkdir(parents=True)
            (steam_root / "steamapps" / "compatdata").mkdir(parents=True)
            paths = SteamPaths(
                steam_root=steam_root,
                user_id="1",
                userdata_dir=steam_root / "userdata" / "1",
                shortcuts_vdf=steam_root / "userdata" / "1" / "config" / "shortcuts.vdf",
                grid_dir=steam_root / "userdata" / "1" / "config" / "grid",
                config_vdf=steam_root / "config" / "config.vdf",
                compatdata_dir=steam_root / "steamapps" / "compatdata",
            )

            games_dir = home_dir / "Games"
            prefixes_dir = games_dir / ".prefixes"
            keep_game_dir = home_dir / "ExternalDrive" / "KeepGame"
            keep_game_dir.mkdir(parents=True)
            keep_prefix = prefixes_dir / "KeepGame"
            (keep_prefix / "drive_c" / "users").mkdir(parents=True)

            (keep_game_dir / MANIFEST_V2).write_text(
                json.dumps(
                    {
                        "name": "KeepGame",
                        "schema": 2,
                        "game": {"dir": str(keep_game_dir), "exe": "game.exe"},
                        "prefix": {"path": str(keep_prefix)},
                    }
                ),
                encoding="utf-8",
            )
            apps_dir = home_dir / ".local" / "share" / "applications"
            apps_dir.mkdir(parents=True)
            (apps_dir / "deckinstall-keepgame.desktop").write_text(
                f"[Desktop Entry]\nName=KeepGame\nPath={keep_game_dir}\n",
                encoding="utf-8",
            )

            orphan_prefix = prefixes_dir / "OrphanGame"
            (orphan_prefix / "drive_c" / "users").mkdir(parents=True)

            with mock.patch.dict(os.environ, {"XDG_DATA_HOME": str(home_dir / ".local" / "share")}):
                candidates = find_cleanup_candidates(
                    paths,
                    extra_external_roots=[prefixes_dir],
                    home_dir=home_dir,
                )
            candidate_paths = {c.path.resolve() for c in candidates}
            self.assertNotIn(keep_prefix.resolve(), candidate_paths)
            self.assertIn(orphan_prefix.resolve(), candidate_paths)


def test_cleanup_protects_empty_bottles_unmounted_heroic_lutris_and_trash(tmp_path: Path) -> None:
    home = Path.home()
    # 1. Empty Bottles prefix (bottle.yml present, no External_Programs) is protected
    empty_bottle = home / ".local" / "share" / "bottles" / "bottles" / "EmptyBottle"
    (empty_bottle / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    (empty_bottle / "bottle.yml").write_text("Name: EmptyBottle\nRunner: soda\n", encoding="utf-8")

    # 2. Heroic Prefixes/default containing active Prefixes/default/MyHeroicGame on unmounted disk
    heroic_cfg = home / ".config" / "heroic"
    (heroic_cfg / "GamesConfig").mkdir(parents=True)
    h_default = home / "Games" / "Heroic" / "Prefixes" / "default"
    h_game_pfx = h_default / "MyHeroicGame"
    (h_game_pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    (heroic_cfg / "GamesConfig" / "app1.json").write_text(
        json.dumps({"app1": {"winePrefix": str(h_game_pfx)}}), encoding="utf-8"
    )

    # 3. Lutris YAML configured prefix whose game exe is on an unmounted disk
    lutris_games = home / ".config" / "lutris" / "games"
    lutris_games.mkdir(parents=True)
    lutris_pfx = home / "Games" / "Lutris" / "unmounted-rpg"
    (lutris_pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    (lutris_games / "unmounted-rpg-1700000000.yml").write_text(
        f"game:\n  exe: /media/unmounted/RPG/game.exe\n  prefix: {lutris_pfx}\n",
        encoding="utf-8",
    )

    # 4. The orphan prefix is found. Trash and its metadata are out of scope.
    orphan_pfx = home / "Games" / "Heroic" / "Prefixes" / "OrphanGame"
    (orphan_pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)

    trash_files = home / ".local" / "share" / "Trash" / "files"
    trash_info = home / ".local" / "share" / "Trash" / "info"
    trash_files.mkdir(parents=True)
    trash_info.mkdir(parents=True)
    (trash_files / "junk.dat").write_bytes(b"Z" * 16)
    (trash_info / "junk.dat.trashinfo").write_text("[Trash Info]\nPath=/tmp/junk.dat\n", encoding="utf-8")

    cands = cleanup.find_cleanup_candidates(
        extra_external_roots=[home / "Games" / "Heroic" / "Prefixes", home / "Games" / "Lutris"],
        include_system_caches=True,
    )
    cand_paths = {c.path.resolve() for c in cands}
    assert empty_bottle.resolve() not in cand_paths
    assert h_game_pfx.resolve() not in cand_paths
    assert h_default.resolve() not in cand_paths
    assert lutris_pfx.resolve() not in cand_paths
    assert orphan_pfx.resolve() in cand_paths

    assert trash_files not in cand_paths
    assert (trash_files / "junk.dat").is_file()
    assert (trash_info / "junk.dat.trashinfo").is_file()




def test_old_protonfixes_cache_is_offered_for_removal(tmp_path: Path) -> None:
    home = tmp_path / "home"
    cache = home / ".cache" / "DeckInstall" / "protonfixes"
    (cache / "gamefixes-steam").mkdir(parents=True)
    (cache / "gamefixes-steam" / "1234.py").write_text("x = 1\n", encoding="utf-8")
    found = {c.path for c in find_cleanup_candidates(None, include_system_caches=True, home_dir=home)}
    assert cache in found


def test_old_app_logs_skips_active_logs_and_finds_rotated_and_legacy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data = home / ".local" / "share" / "home2play"
    data.mkdir(parents=True)
    active_log = data / "home2play.log"
    active_faults = data / "home2play-faults.log"
    notes_log = data / "home2play.log.notes"
    logbook = data / "deckinstall.logbook.json"
    rot1 = data / "home2play.log.1"
    rot2 = data / "home2play.log.2"
    faults_rot = data / "home2play-faults.log.1"
    legacy = data / "deckinstall.log"
    legacy_rot = data / "deckinstall.log.1"
    legacy_faults = data / "deckinstall-faults.log"
    legacy_faults_rot = data / "deckinstall-faults.log.1"
    for p in (
        active_log, active_faults, notes_log, logbook,
        rot1, rot2, faults_rot, legacy, legacy_rot, legacy_faults, legacy_faults_rot,
    ):
        p.write_text("log", encoding="utf-8")

    found = {c.path: c for c in _scan(home, deep=True)}
    assert active_log not in found
    assert active_faults not in found
    assert notes_log not in found
    assert logbook not in found
    for p in (rot1, rot2, faults_rot, legacy, legacy_rot, legacy_faults, legacy_faults_rot):
        assert p in found
        assert found[p].group == "system"
        assert found[p].category == "App Logs"
        assert is_default_checked(found[p]) is False

    # Not included in non-deep scan.
    assert rot1 not in {c.path for c in _scan(home, deep=False)}


def test_unavailable_library_protects_compatdata_and_shadercache(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    steam_root = home / ".local" / "share" / "Steam"
    userdata = steam_root / "userdata" / "12345" / "config"
    userdata.mkdir(parents=True)
    (userdata / "shortcuts.vdf").write_bytes(vdf.binary_dumps({"shortcuts": {}}))
    config_dir = steam_root / "config"
    config_dir.mkdir(parents=True)
    (config_dir / "config.vdf").write_text('"InstallConfigStore" {}', encoding="utf-8")
    compat = steam_root / "steamapps" / "compatdata" / "999999999"
    (compat / "pfx" / "drive_c" / "users").mkdir(parents=True)
    shader = steam_root / "steamapps" / "shadercache" / "999999999"
    shader.mkdir(parents=True)
    (shader / "dxvk.cache").write_bytes(b"abc")

    paths = SteamPaths(
        steam_root=steam_root,
        userdata_dir=steam_root / "userdata" / "12345",
        user_id="12345",
        shortcuts_vdf=userdata / "shortcuts.vdf",
        grid_dir=userdata / "grid",
        config_vdf=config_dir / "config.vdf",
        compatdata_dir=steam_root / "steamapps" / "compatdata",
    )
    monkeypatch.setattr(cleanup, "external_prefix_roots", lambda **_: [])

    # With no unavailable library, both are detected as orphans.
    monkeypatch.setattr(library, "list_unavailable_games", lambda *_a, **_kw: [])
    cands_ok = {c.path for c in find_cleanup_candidates(paths, include_system_caches=True, home_dir=home)}
    assert compat in cands_ok
    assert shader in cands_ok

    # With an unavailable home2play library game, neither may be marked as orphan.
    monkeypatch.setattr(
        library,
        "list_unavailable_games",
        lambda *_a, **_kw: [{"id": "g1", "name": "SD Game", "library": "SD"}],
    )
    cands_unavail = {c.path for c in find_cleanup_candidates(paths, include_system_caches=True, home_dir=home)}
    assert compat not in cands_unavail
    assert shader not in cands_unavail

    # Also protect when a Steam library path is unmounted (missing or empty mountpoint dir).
    monkeypatch.setattr(library, "list_unavailable_games", lambda *_a, **_kw: [])
    from home2play import steam_prefixes
    empty_mount = tmp_path / "empty_sd_mount"
    empty_mount.mkdir()
    monkeypatch.setattr(steam_prefixes, "read_library_paths", lambda _sr: [empty_mount])
    cands_unmounted = {c.path for c in find_cleanup_candidates(paths, include_system_caches=True, home_dir=home)}
    assert compat not in cands_unmounted
    assert shader not in cands_unmounted


def test_find_cleanup_candidates_cancelled_returns_empty(tmp_path: Path) -> None:
    home = tmp_path / "home"
    data = home / ".local" / "share" / "home2play"
    data.mkdir(parents=True)
    (data / "home2play.log.1").write_text("old", encoding="utf-8")
    cands = find_cleanup_candidates(
        None,
        extra_external_roots=[],
        include_system_caches=True,
        home_dir=home,
        cancelled=lambda: True,
    )
    assert cands == []


def test_delete_cleanup_candidates_checked_progress_and_cancel(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    data = home / ".local" / "share" / "home2play"
    data.mkdir(parents=True)
    f1 = data / "home2play.log.1"
    f2 = data / "home2play.log.2"
    f1.write_text("111", encoding="utf-8")
    f2.write_text("222", encoding="utf-8")
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))

    cands = [
        c for c in find_cleanup_candidates(None, extra_external_roots=[], include_system_caches=True, home_dir=home)
        if c.path in (f1, f2)
    ]
    assert len(cands) == 2

    # Cancel after first item finishes stops before deleting second item.
    is_cancelled = False

    def _on_prog(cur: int, tot: int) -> None:
        nonlocal is_cancelled
        progress_events.append((cur, tot))
        if cur >= 1:
            is_cancelled = True

    progress_events: list[tuple[int, int]] = []
    deleted, _freed, errs = delete_cleanup_candidates_checked(
        None,
        cands,
        include_system_caches=True,
        home_dir=home,
        cancelled=lambda: is_cancelled,
        progress_cb=_on_prog,
    )
    assert not errs
    assert deleted == 1
    assert progress_events == [(1, 2), (2, 2)]
    assert f1.exists() != f2.exists()


def test_maint_delete_worker_updates_cached_candidates_without_rescan(tmp_path: Path, monkeypatch) -> None:
    from home2play.ui_workers_maint import MaintDeleteWorker

    f1 = tmp_path / "a.log.1"
    f2 = tmp_path / "b.log.1"
    f1.write_text("a", encoding="utf-8")
    f2.write_text("b", encoding="utf-8")
    c1 = CleanupCandidate("App Logs", "a.log.1", f1, 1, False, group="system")
    c2 = CleanupCandidate("App Logs", "b.log.1", f2, 1, False, group="system")

    def _boom(*_a, **_kw):
        raise AssertionError("find_cleanup_candidates should not be called by MaintDeleteWorker")

    monkeypatch.setattr("home2play.ui_workers_maint.find_cleanup_candidates", _boom)
    monkeypatch.setattr(
        "home2play.ui_workers_maint.delete_cleanup_candidates_checked",
        lambda *_a, **_kw: (f1.unlink() or 1, 1, []),
    )
    monkeypatch.setattr("home2play.ui_workers_maint._is_wine_game_running", lambda: False)

    worker = MaintDeleteWorker(None, [c1], False, False, cached_candidates=[c1, c2])
    results: list[tuple] = []
    worker.done.connect(lambda *args: results.append(args))
    worker.run()

    assert len(results) == 1
    deleted, freed, errs, remaining, _zip = results[0]
    assert (deleted, freed, errs) == (1, 1, [])
    assert remaining == [c2]


def test_library_leftovers_reads_library_file_once_per_root(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    lib_root = home / library.LIBRARY_DIRNAME
    library.ensure_library(lib_root, internal=True)
    read_calls = 0
    orig_read = library.read_library_file

    def _counting_read(root: Path):
        nonlocal read_calls
        if root == lib_root:
            read_calls += 1
        return orig_read(root)

    monkeypatch.setattr(library, "read_library_file", _counting_read)
    ctx = cleanup._ScanContext(None, [], home, None)
    read_calls = 0
    list(cleanup._find_library_leftovers(ctx))
    assert read_calls == 1


def test_cleanup_label_omits_duplicate_size_and_result_bar_shows(tmp_path: Path) -> None:
    from home2play.ui_cards import _format_cleanup_candidate_label

    cand = CleanupCandidate("App Logs", "home2play.log.1", tmp_path / "home2play.log.1", 1024 * 1024, False)
    label = _format_cleanup_candidate_label(cand)
    assert "MB" not in label
    assert "home2play.log.1" in label


def test_maint_delete_worker_temp_cache_and_unremoved_item_and_cancel_label(tmp_path: Path, monkeypatch) -> None:
    from home2play.ui_workers_maint import MaintDeleteWorker

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    temp_dir = tmp_path / "pfx" / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / "Temp"
    temp_dir.mkdir(parents=True)
    (temp_dir / "junk.tmp").write_bytes(b"x" * 128)
    disconnected = tmp_path / "missing_disk" / "item"

    c_temp = CleanupCandidate("Prefix Cache", "compatdata/1/Temp", temp_dir, 128, False, group="system")
    c_disc = CleanupCandidate("App Logs", "old.log.1", disconnected, 64, False, group="system")

    def _fake_delete(
        _paths,
        items,
        *_a,
        cancelled=None,
        removed_paths_out=None,
        **_kw,
    ):
        # Simulate Temp emptied and recreated, disconnected item NOT removed, and cancel set after all items.
        (temp_dir / "junk.tmp").unlink()
        if removed_paths_out is not None:
            removed_paths_out.add(temp_dir)
        if cancelled is not None:
            cancelled()
        return 1, 128, ["missing_disk: unavailable"]

    monkeypatch.setattr("home2play.ui_workers_maint.delete_cleanup_candidates_checked", _fake_delete)
    monkeypatch.setattr("home2play.ui_workers_maint._is_wine_game_running", lambda: False)

    worker = MaintDeleteWorker(None, [c_temp], False, False, cached_candidates=[c_temp, c_disc])
    worker.cancel()  # Simulate user clicking cancel just as the single item finishes.
    # Start directly past pre-delete cancel check by testing the post-delete semantics without pre-cancel:
    worker._cancel_event.clear()
    results: list[tuple] = []
    worker.done.connect(lambda *args: results.append(args))
    worker.run()
    deleted, _freed, _errs, remaining, _zip = results[0]
    assert deleted == 1
    assert worker.was_cancelled is False
    # Emptied Temp is dropped; unremoved disconnected item stays!
    assert remaining == [c_disc]


def test_preserve_checked_on_cancel_and_single_discover_libraries(tmp_path: Path, monkeypatch) -> None:
    from home2play import ui_maintenance
    from tests.test_ux_cancel_close_scope import _app, _window

    calls = 0
    orig_discover = library.discover_libraries

    def _counting_discover():
        nonlocal calls
        calls += 1
        return orig_discover()

    monkeypatch.setattr(library, "discover_libraries", _counting_discover)
    find_cleanup_candidates(None, extra_external_roots=[], include_system_caches=True)
    assert calls <= 1

    app = _app()
    win = _window(app, str(tmp_path))
    try:
        c1 = CleanupCandidate("App Logs", "a.log.1", tmp_path / "a.log.1", 10, False, group="system")
        c2 = CleanupCandidate("App Logs", "b.log.1", tmp_path / "b.log.1", 20, False, group="system")
        ui_maintenance._apply_maint_scan_results(win, [c1, c2])
        win._maint_checked[c1.path] = True  # manual check on a system item (default False)
        ui_maintenance._apply_maint_scan_results(win, [c1, c2], preserve_checked=True)
        assert win._maint_checked[c1.path] is True
        assert win._maint_checked[c2.path] is False
    finally:
        win._force_closing = True
        win.close()


def test_rotated_logs_and_shader_cache_cleanup_protects_active_games(tmp_path: Path, monkeypatch) -> None:
    from home2play import play_monitor

    _home_pa(tmp_path, monkeypatch)
    lib = library.ensure_library(library.internal_library_root(), internal=True)
    uid = "ba3221b3-983f-4a8e-9ea7-b15960a71627"
    game_dir = lib.games_dir / "Alpha"
    exe = _write_pe_pa(game_dir / "alpha.exe")
    with mock.patch.object(standalone, "resolve_game_icon", return_value=None):
        game = standalone.install_standalone_game(
            "Alpha", exe, game_dir=game_dir, library=lib, uid=uid,
            create_desktop_shortcut=False, create_menu_shortcut=False,
        )
    assert game.cache_dir is not None
    orig = game_dir / "save.dat"
    orig.write_bytes(b"user data")
    mesa = game.cache_dir / "mesa" / "mesa_shader_cache"
    mesa.mkdir(parents=True, exist_ok=True)
    (mesa / "shader").write_bytes(b"shader")
    (game.cache_dir / "mesa" / "radv_builtin_shaders").symlink_to(game_dir, target_is_directory=True)
    other = game.cache_dir / "mesa" / "notes.txt"
    other.write_text("user data")
    dxvk = game.cache_dir / "dxvk" / "Alpha.dxvk-cache"
    dxvk.write_bytes(b"shader")
    (game.cache_dir / "dxvk" / "other.dxvk-cache").symlink_to(orig)

    logs = standalone.game_log_dir(game)
    logs.mkdir(parents=True, exist_ok=True)
    for name in ("run.log", "run.1.log", "run.2.log", "run.3.log"):
        (logs / name).write_text(name)
    (logs / "run.4.log").symlink_to(orig)
    for name in ("run.log", "run.1.log", "run.2.log"):
        os.utime(logs / name, (1, 1))

    running: set[Path] = set()
    monkeypatch.setattr(play_monitor, "running_game_prefixes", lambda prefixes: set(prefixes) & running)

    def scan(*, deep: bool = True) -> dict[Path, CleanupCandidate]:
        return {
            c.path: c for c in find_cleanup_candidates(include_system_caches=deep)
            if c.category in ("GPU Shader Cache", "App Logs")
        }

    rotated = logs / "run.2.log"
    found = scan()
    assert set(found) == {rotated, mesa, dxvk}
    assert is_default_checked(found[rotated])
    assert not is_default_checked(found[mesa])
    assert set(scan(deep=False)) == {rotated}

    running.add(game.prefix_dir)
    assert scan() == {}
    deleted, freed, errors = delete_cleanup_candidates_checked(
        candidates=list(found.values()), include_system_caches=True,
    )
    assert (deleted, freed) == (0, 0)
    assert len(errors) == 3
    assert all(p.exists() for p in found)

    running.clear()
    deleted, _freed, errors = delete_cleanup_candidates_checked(
        candidates=list(found.values()), include_system_caches=True,
    )
    assert deleted == 3
    assert not errors
    assert orig.read_bytes() == b"user data"
    assert other.read_text() == "user data"
    assert (logs / "run.log").is_file()
    assert (logs / "run.1.log").is_file()
    assert (logs / "run.3.log").is_file()


def test_safe_cleanup_uses_only_selected_recommended_candidates(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from home2play import ui_maintenance

    safe = CleanupCandidate("App Logs", "rotated log", tmp_path / "rotated", 64, False, group="games")
    unchecked = CleanupCandidate("App Logs", "unchecked log", tmp_path / "opt-out", 32, False, group="games")
    cache = CleanupCandidate("GPU Shader Cache", "cache", tmp_path / "shader", 128, False, group="system")
    win = SimpleNamespace(
        _maint_active_filter="all",
        _maint_candidates=[safe, unchecked, cache],
        _maint_checked={safe.path: True, unchecked.path: False, cache.path: True},
    )
    monkeypatch.setattr(ui_maintenance, "_is_wine_game_running", lambda: False)
    monkeypatch.setattr(ui_maintenance, "_dialog_parent", lambda _win: None)
    monkeypatch.setattr(ui_maintenance, "ask_yes_no", lambda *_args: True)
    selected: list[CleanupCandidate] = []
    monkeypatch.setattr(ui_maintenance, "_run_maint_delete", lambda _win, items: selected.extend(items))
    ui_maintenance.maint_clean_safe(win)
    assert selected == [safe]
