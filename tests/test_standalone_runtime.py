"""Unit tests for standalone game management, runtime manager, and scanner enhancements."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock
from unittest.mock import patch

try:
    import vdf  # type: ignore  # noqa: F401
except ImportError:
    fake_vdf = types.ModuleType("vdf")
    fake_vdf.binary_loads = lambda b: {"shortcuts": {}}
    fake_vdf.binary_dumps = lambda d: b"VDF"
    fake_vdf.loads = lambda s: {"InstallConfigStore": {"Software": {"Valve": {"Steam": {"CompatToolMapping": {}}}}}}
    fake_vdf.dumps = lambda d, pretty=True: "{}"
    sys.modules["vdf"] = fake_vdf

import pytest
import vdf as real_vdf
from launcher_fixtures import PE, fake_umu_run

from home2play import (
    runtime_catalog,
    runtime_install,
    runtime_manager,
    standalone,
    standalone_launch,
    standalone_model,
    steam_vdf,
)
from home2play import runtime_manager as rm
from home2play.cleanup import find_cleanup_candidates
from home2play.fsutil import copy_or_move_dir_contents
from home2play.launch_options import apply_launch_presets
from home2play.scanner import detect_exe_kind, detect_steam_appid
from home2play.standalone import (
    StandaloneGame,
    _resolve_proton_path,
    find_orphan_shader_caches,
    install_standalone_game,
    remove_standalone_game,
    resolve_standalone_proton_fallback,
)
from home2play.steam_paths import SteamPaths


def _make_steam_paths(root: Path, user_id: str = "123456") -> SteamPaths:
    userdata_dir = root / "userdata" / user_id
    config_dir = userdata_dir / "config"
    grid_dir = config_dir / "grid"
    steam_config_dir = root / "config"
    compatdata_dir = root / "steamapps" / "compatdata"
    for d in (grid_dir, steam_config_dir, compatdata_dir):
        d.mkdir(parents=True, exist_ok=True)
    return SteamPaths(
        steam_root=root,
        user_id=user_id,
        userdata_dir=userdata_dir,
        shortcuts_vdf=config_dir / "shortcuts.vdf",
        grid_dir=grid_dir,
        config_vdf=steam_config_dir / "config.vdf",
        compatdata_dir=compatdata_dir,
    )


class RuntimeManagerTests(unittest.TestCase):
    """Tests for steamrt4 integrity, umu env, and bwrap checks."""

    def test_safe_extract_tar_allows_internal_relative_symlinks_and_blocks_escapes(self) -> None:
        import io
        import tarfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok_tar = root / "ok.tar"
            with tarfile.open(ok_tar, "w") as tf:
                target_info = tarfile.TarInfo("GE-Proton11-12/files/lib/wine/i386-windows/start.exe")
                data = b"MZ"
                target_info.size = len(data)
                tf.addfile(target_info, io.BytesIO(data))

                link_info = tarfile.TarInfo(
                    "GE-Proton11-12/files/share/default_pfx/drive_c/windows/system32/start.exe"
                )
                link_info.type = tarfile.SYMTYPE
                link_info.linkname = "../../../../../lib/wine/i386-windows/start.exe"
                tf.addfile(link_info)

            dest_ok = root / "dest_ok"
            dest_ok.mkdir()
            runtime_manager._safe_extract_tar(ok_tar, dest_ok)
            self.assertTrue(
                (dest_ok / "GE-Proton11-12/files/share/default_pfx/drive_c/windows/system32/start.exe").is_symlink()
            )

            bad_tar = root / "bad.tar"
            with tarfile.open(bad_tar, "w") as tf:
                bad_link = tarfile.TarInfo("GE-Proton11-12/escape")
                bad_link.type = tarfile.SYMTYPE
                bad_link.linkname = "../../../../etc/passwd"
                tf.addfile(bad_link)

            dest_bad = root / "dest_bad"
            dest_bad.mkdir()
            with self.assertRaises(RuntimeError):
                runtime_manager._safe_extract_tar(bad_tar, dest_bad)

    def test_validate_steamrt4_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            steamrt4_dir = Path(tmp) / "steamrt4"
            with mock.patch.object(runtime_catalog, "get_steamrt4_dir", return_value=steamrt4_dir):
                # Missing directory is treated as clean/valid
                self.assertTrue(runtime_manager.validate_steamrt4_integrity())

                # Broken directory missing toolmanifest.vdf is removed
                steamrt4_dir.mkdir(parents=True)
                (steamrt4_dir / "mtree.txt.gz").write_bytes(b"partial")
                self.assertFalse(runtime_manager.validate_steamrt4_integrity())
                self.assertFalse(steamrt4_dir.exists())

                # Valid directory with both required files is kept
                steamrt4_dir.mkdir(parents=True)
                (steamrt4_dir / "toolmanifest.vdf").write_text('"manifest" {}', encoding="utf-8")
                (steamrt4_dir / "mtree.txt.gz").write_bytes(b"ok")
                self.assertTrue(runtime_manager.validate_steamrt4_integrity())
                self.assertTrue(steamrt4_dir.is_dir())

    def test_build_umu_env(self) -> None:
        prefix = Path("/tmp/test-prefix")
        proton = Path("/tmp/GE-Proton11-12")
        env = runtime_manager.build_umu_env(
            prefix,
            proton,
            extra_env={"WINEDLLOVERRIDES": "dxgi=n,b", "MANGOHUD": "1"},
        )
        self.assertEqual(env["WINEPREFIX"], str(prefix))
        self.assertEqual(env["PROTONPATH"], str(proton))
        self.assertEqual(env["GAMEID"], "umu-default")
        self.assertEqual(env["STORE"], "none")
        self.assertEqual(env["WINEDLLOVERRIDES"], "dxgi=n,b")
        self.assertEqual(env["MANGOHUD"], "1")

    def test_fix_bwrap_userns(self) -> None:
        with mock.patch("shutil.which", return_value=None):
            ok_unconfirmed, _ = runtime_manager.fix_bwrap_userns()
            self.assertFalse(ok_unconfirmed)
            ok, msg = runtime_manager.fix_bwrap_userns(confirmed=True)
            self.assertFalse(ok)
            self.assertIn("apparmor_parser", msg)
        with (
            mock.patch("shutil.which", side_effect=lambda b: "/usr/bin/pkexec" if b == "pkexec" else None),
            mock.patch("subprocess.run", return_value=mock.Mock(returncode=0, stdout="", stderr="")) as mrun,
        ):
            ok, _ = runtime_manager.fix_bwrap_userns(confirmed=True)
            self.assertTrue(ok)
            self.assertEqual(mrun.call_args[0][0][0], "/usr/bin/pkexec")

    def test_check_ubuntu_bwrap_userns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_sysctl = Path(tmp) / "apparmor_restrict_unprivileged_userns"
            orig_path_cls = runtime_manager.Path

            def _fake_path(arg: str | os.PathLike[str]) -> Path:
                if str(arg) == "/proc/sys/kernel/apparmor_restrict_unprivileged_userns":
                    return fake_sysctl
                return orig_path_cls(arg)

            with mock.patch.object(runtime_manager, "Path", side_effect=_fake_path):
                # Sysctl file absent -> None
                self.assertIsNone(runtime_manager.check_ubuntu_bwrap_userns())

                # Sysctl = 0 -> None
                fake_sysctl.write_text("0\n", encoding="utf-8")
                self.assertIsNone(runtime_manager.check_ubuntu_bwrap_userns())

                # Sysctl = 1 and bwrap fails -> actionable warning
                fake_sysctl.write_text("1\n", encoding="utf-8")
                with (
                    mock.patch.object(runtime_manager.shutil, "which", return_value="/usr/bin/bwrap"),
                    mock.patch.object(
                        runtime_manager.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess(["bwrap"], returncode=1, stdout="", stderr="perm"),
                    ),
                ):
                    msg = runtime_manager.check_ubuntu_bwrap_userns()
                    self.assertIsNotNone(msg)
                    self.assertIn("apparmor_restrict_unprivileged_userns=0", msg or "")

                # Sysctl = 1 and bwrap succeeds -> None
                with (
                    mock.patch.object(runtime_manager.shutil, "which", return_value="/usr/bin/bwrap"),
                    mock.patch.object(
                        runtime_manager.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess(["bwrap"], returncode=0, stdout="", stderr=""),
                    ),
                ):
                    self.assertIsNone(runtime_manager.check_ubuntu_bwrap_userns())


class ScannerTests(unittest.TestCase):
    """Tests for executable binary classification and deep Steam AppID detection."""

    def test_detect_exe_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            pe_path = root / "game.exe"
            pe_header = bytearray(b"MZ" + b"\x00" * 58 + (128).to_bytes(4, "little"))
            pe_header.extend(b"\x00" * (128 - len(pe_header)))
            pe_header.extend(b"PE\x00\x00")
            pe_path.write_bytes(bytes(pe_header))
            self.assertEqual(detect_exe_kind(pe_path), "windows_pe")

            dos_path = root / "dos.exe"
            dos_path.write_bytes(b"MZ" + b"\x00" * 62)
            self.assertEqual(detect_exe_kind(dos_path), "unknown")

            elf_path = root / "game.x86_64"
            elf_path.write_bytes(b"\x7fELF\x02\x01\x01\x00")
            self.assertEqual(detect_exe_kind(elf_path), "linux_elf")

            unknown_path = root / "readme.bin"
            unknown_path.write_bytes(b"NOT_AN_EXE")
            self.assertEqual(detect_exe_kind(unknown_path), "unknown")
            self.assertEqual(detect_exe_kind(root / "missing.exe"), "unknown")

    def test_detect_steam_appid_unreal_depth7_and_tenoke_ini(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unreal_dir = Path(tmp) / "UnrealGame"
            deep_settings = (
                unreal_dir
                / "Engine"
                / "Binaries"
                / "ThirdParty"
                / "Steamworks"
                / "Steamv159"
                / "Win64"
                / "steam_settings"
            )
            deep_settings.mkdir(parents=True)
            (deep_settings / "steam_appid.txt").write_text("2358720\n", encoding="utf-8")
            self.assertEqual(detect_steam_appid(unreal_dir), 2358720)

            tenoke_dir = Path(tmp) / "TenokeGame"
            tenoke_dir.mkdir(parents=True)
            (tenoke_dir / "tenoke.ini").write_text("[TENOKE]\nid = 1293170 # Bzzzt\n", encoding="utf-8")
            self.assertEqual(detect_steam_appid(tenoke_dir), 1293170)


class StandaloneAndVdfTests(unittest.TestCase):
    """Tests for standalone game lifecycle, launch presets, and cleanup."""

    def test_prefix_merge_does_not_follow_destination_symlinks(self) -> None:
        for move in (False, True):
            with self.subTest(move=move), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "source"
                target = root / "target"
                outside = root / "outside"
                for folder in (source, target, outside):
                    folder.mkdir()
                (source / "users").mkdir()
                (source / "users" / "save.dat").write_bytes(b"import-save")
                (source / "user.reg").write_bytes(b"import-registry")
                (outside / "save.dat").write_bytes(b"outside-save")
                (outside / "user.reg").write_bytes(b"outside-registry")
                (target / "users").symlink_to(outside, target_is_directory=True)
                (target / "user.reg").symlink_to(outside / "user.reg")

                copy_or_move_dir_contents(source, target, move=move)

                self.assertEqual((target / "users" / "save.dat").read_bytes(), b"import-save")
                self.assertEqual((target / "user.reg").read_bytes(), b"import-registry")
                self.assertFalse((target / "users").is_symlink())
                self.assertFalse((target / "user.reg").is_symlink())
                self.assertEqual((outside / "save.dat").read_bytes(), b"outside-save")
                self.assertEqual((outside / "user.reg").read_bytes(), b"outside-registry")

    def test_prefix_merge_accepts_directory_over_file_and_same_directory(self) -> None:
        for move in (False, True):
            with self.subTest(move=move), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "source"
                target = root / "target"
                (source / "users").mkdir(parents=True)
                (source / "users" / "save.dat").write_bytes(b"save")
                target.mkdir()
                (target / "users").write_bytes(b"old-file")
                copy_or_move_dir_contents(source, target, move=move)
                copy_or_move_dir_contents(target, target, move=move)
                self.assertEqual((target / "users" / "save.dat").read_bytes(), b"save")

    def test_standalone_rejects_invalid_executable_before_moving_game(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games_dir = root / "Games"
            source = root / "Source"
            source.mkdir()
            (source / "save.dat").write_bytes(b"keep-save")
            outside_exe = root / "outside.exe"
            outside_exe.write_bytes(b"MZ")
            with mock.patch.object(standalone_model, "get_games_dir", return_value=games_dir):
                with self.assertRaises(ValueError):
                    standalone.install_standalone_game("Invalid", outside_exe, source)
                with self.assertRaises(FileNotFoundError):
                    standalone.install_standalone_game("Missing", source / "missing.exe", source)
            self.assertEqual((source / "save.dat").read_bytes(), b"keep-save")
            self.assertFalse(games_dir.exists())

    def test_shader_cache_pruning_revalidates_stale_scan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games_dir = root / "Games"
            apps_dir = root / "applications"
            source = games_dir / "My Game"
            source.mkdir(parents=True)
            exe = source / "game.exe"
            exe.write_bytes(b"MZ")
            with (
                mock.patch.object(standalone_model, "get_games_dir", return_value=games_dir),
                mock.patch.object(standalone_model, "get_applications_dir", return_value=apps_dir),
                mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
            ):
                cache = standalone.get_game_cache_dir(source)
                cache.mkdir(parents=True)
                (cache / "existing.cache").write_bytes(b"keep-cache")
                from home2play import cleanup

                stale = [
                    c for c in cleanup.find_cleanup_candidates()
                    if c.category == "Orphan Game Cache"
                ]
                self.assertEqual([c.path for c in stale], [cache])
                standalone.install_standalone_game(
                    "My Game", exe, source, keep_in_place=True, create_menu_shortcut=False
                )
                # The Maintenance delete rescans first: the cache has an owner now, so it stays.
                deleted, freed, errors = cleanup.delete_cleanup_candidates_checked(candidates=stale)
                self.assertEqual((deleted, freed), (0, 0))
                self.assertTrue(errors)
                self.assertEqual((cache / "existing.cache").read_bytes(), b"keep-cache")

    def test_standalone_lifecycle_in_temp_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games_dir = root / "Games"
            prefixes_dir = games_dir / ".prefixes"
            apps_dir = root / "applications"
            src_game = root / "Downloads" / "My Indie Game"
            src_game.mkdir(parents=True)
            src_exe = src_game / "IndieGame.exe"
            src_exe.write_bytes(b"MZ")
            (src_game / "steam_appid.txt").write_text("1293170\n", encoding="utf-8")

            with (
                mock.patch.object(standalone_model, "GAMES_DIR", games_dir),
                mock.patch.object(standalone_model, "PREFIXES_DIR", prefixes_dir),
                mock.patch.object(standalone_model, "APPLICATIONS_DIR", apps_dir),
            ):
                installed = standalone.install_standalone_game(
                    game_name="My Indie Game",
                    exe_path=src_exe,
                    game_dir=src_game,
                    proton_name="GE-Proton11-12",
                    winedlloverrides="dxgi=n,b",
                    launch_options="MANGOHUD=1 %command%",
                )
                self.assertEqual(installed.game_dir, games_dir / "My Indie Game")
                self.assertTrue(installed.exe_path.is_file())
                self.assertTrue(installed.prefix_dir.is_dir())
                self.assertTrue(installed.launch_script.is_file())
                self.assertTrue(installed.desktop_file.is_file())
                self.assertEqual(installed.steam_appid, 1293170)

                listed = standalone.list_standalone_games()
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0].name, "My Indie Game")
                self.assertEqual(listed[0].winedlloverrides, "dxgi=n,b")

                updated = standalone.update_standalone_launch_options(
                    installed.game_dir,
                    winedlloverrides="winmm=n,b",
                    launch_options="gamemoderun %command%",
                    proton_name="GE-Proton12-1",
                )
                self.assertEqual(updated.winedlloverrides, "winmm=n,b")
                self.assertEqual(updated.launch_options, "gamemoderun %command%")
                self.assertEqual(updated.proton_name, "GE-Proton12-1")
                from home2play import game_runner

                _, run_env, _ = game_runner.build_run_plan(updated)
                self.assertEqual(run_env["WINEDLLOVERRIDES"], "winmm=n,b")
                self.assertIn("GE-Proton12-1", run_env["PROTONPATH"])

                # Remove integration files only (keep game & prefix dirs)
                standalone.remove_standalone_game(updated, delete_files=False)
                self.assertFalse(installed.desktop_file.exists())
                self.assertFalse(installed.launch_script.exists())
                self.assertEqual(standalone.list_standalone_games(), [])
                self.assertTrue(installed.game_dir.is_dir())
                self.assertTrue(installed.prefix_dir.is_dir())

                # Remove with delete_files=True removes game and prefix dirs
                standalone.remove_standalone_game(updated, delete_files=True)
                self.assertFalse(installed.game_dir.exists())
                self.assertFalse(installed.prefix_dir.exists())

    def test_apply_launch_presets_with_winedlloverrides(self) -> None:
        opts = apply_launch_presets(
            launch_options="",
            gamemode=True,
            mangohud=False,
            wined3d=False,
            no_fsync=False,
            winedlloverrides="dxgi=n,b",
        )
        self.assertIn('WINEDLLOVERRIDES="dxgi=n,b"', opts)
        self.assertIn("gamemoderun", opts)
        self.assertIn("%command%", opts)

    def test_find_cleanup_candidates_protects_active_standalone_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home_dir = root / "home"
            steam_root = root / "Steam"
            paths = _make_steam_paths(steam_root)

            games_dir = home_dir / "home2play" / "Games"
            prefixes_dir = games_dir / ".prefixes"

            active_game_dir = games_dir / "ActiveGame"
            active_game_dir.mkdir(parents=True)
            active_prefix = prefixes_dir / "ActiveGame"
            (active_prefix / "drive_c" / "users").mkdir(parents=True)
            (active_game_dir / ".deckinstall.json").write_text(
                json.dumps({
                    "schema": 2,
                    "name": "ActiveGame",
                    "game": {"dir": str(active_game_dir), "exe": "game.exe"},
                    "prefix": {"path": str(active_prefix)},
                }),
                encoding="utf-8",
            )

            orphan_prefix = prefixes_dir / "OrphanGame"
            (orphan_prefix / "drive_c" / "users").mkdir(parents=True)

            candidates = find_cleanup_candidates(
                paths,
                extra_external_roots=[prefixes_dir],
                home_dir=home_dir,
            )
            candidate_paths = {c.path.resolve() for c in candidates}
            self.assertNotIn(active_prefix.resolve(), candidate_paths)
            self.assertIn(orphan_prefix.resolve(), candidate_paths)

    def test_standalone_desktop_shortcut_and_pe_icon_extraction(self) -> None:
        import struct

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games_dir = root / "Games"
            prefixes_dir = games_dir / ".prefixes"
            apps_dir = root / "applications"
            desktop_dir = root / "Desktop"
            src_game = root / "Downloads" / "IconGame"
            src_game.mkdir(parents=True)
            src_exe = src_game / "IconGame.exe"

            # Build minimal valid PE32 with .rsrc containing RT_ICON(3) & RT_GROUP_ICON(14)
            icon_png = b"\x89PNG\r\n\x1a\nFAKE_ICON_BYTES"
            grp_blob = struct.pack("<HHH", 0, 1, 1) + struct.pack("<BBBBHHIH", 32, 32, 0, 0, 1, 32, len(icon_png), 1)

            # Lay out .rsrc starting at file offset 0x200, RVA 0x2000
            rsrc = bytearray(512)
            # Level 1 (offset 0): 2 ID entries: type 3 -> subdir 0x28, type 14 -> subdir 0x60
            struct.pack_into("<12xHH", rsrc, 0, 0, 2)
            struct.pack_into("<II", rsrc, 16, 3, 0x80000028)
            struct.pack_into("<II", rsrc, 24, 14, 0x80000060)

            # Type 3 Level 2 (offset 0x28): 1 ID entry: id 1 -> subdir 0x40
            struct.pack_into("<12xHH", rsrc, 0x28, 0, 1)
            struct.pack_into("<II", rsrc, 0x38, 1, 0x80000040)
            # Type 3 Level 3 (offset 0x40): 1 ID entry: lang 1033 -> data entry 0x58
            struct.pack_into("<12xHH", rsrc, 0x40, 0, 1)
            struct.pack_into("<II", rsrc, 0x50, 1033, 0x58)
            # Data entry 0x58: RVA 0x2100, size len(icon_png)
            struct.pack_into("<II", rsrc, 0x58, 0x2100, len(icon_png))

            # Type 14 Level 2 (offset 0x60): 1 ID entry: id 1 -> subdir 0x78
            struct.pack_into("<12xHH", rsrc, 0x60, 0, 1)
            struct.pack_into("<II", rsrc, 0x70, 1, 0x80000078)
            # Type 14 Level 3 (offset 0x78): 1 ID entry: lang 1033 -> data entry 0x90
            struct.pack_into("<12xHH", rsrc, 0x78, 0, 1)
            struct.pack_into("<II", rsrc, 0x88, 1033, 0x90)
            # Data entry 0x90: RVA 0x2140, size len(grp_blob)
            struct.pack_into("<II", rsrc, 0x90, 0x2140, len(grp_blob))

            rsrc[0x100 : 0x100 + len(icon_png)] = icon_png
            rsrc[0x140 : 0x140 + len(grp_blob)] = grp_blob

            pe = bytearray(0x200)
            pe[0:2] = b"MZ"
            struct.pack_into("<I", pe, 0x3C, 0x80)
            pe[0x80:0x84] = b"PE\x00\x00"
            struct.pack_into("<H", pe, 0x86, 1)  # NumberOfSections
            struct.pack_into("<H", pe, 0x94, 128)  # SizeOfOptionalHeader
            opt = 0x98
            struct.pack_into("<H", pe, opt, 0x10B)  # PE32
            struct.pack_into("<II", pe, opt + 96 + 2 * 8, 0x2000, len(rsrc))
            sec = opt + 128
            pe[sec : sec + 5] = b".rsrc"
            struct.pack_into("<IIII", pe, sec + 8, len(rsrc), 0x2000, len(rsrc), 0x200)
            src_exe.write_bytes(bytes(pe) + bytes(rsrc))

            # Non-PE file returns None safely
            bad_exe = root / "bad.exe"
            bad_exe.write_bytes(b"NOT_PE")
            self.assertIsNone(standalone.extract_pe_icon(bad_exe, root / "bad.ico"))

            with (
                mock.patch.object(standalone_model, "GAMES_DIR", games_dir),
                mock.patch.object(standalone_model, "PREFIXES_DIR", prefixes_dir),
                mock.patch.object(standalone_model, "APPLICATIONS_DIR", apps_dir),
                mock.patch.object(standalone_model, "get_desktop_dir", return_value=desktop_dir),
            ):
                installed = standalone.install_standalone_game(
                    game_name="IconGame",
                    exe_path=src_exe,
                    game_dir=src_game,
                    proton_name="GE-Proton11-12",
                    create_menu_shortcut=False,
                    create_desktop_shortcut=True,
                )
                self.assertFalse(installed.desktop_file.exists())
                self.assertIsNotNone(installed.desktop_shortcut)
                assert installed.desktop_shortcut is not None
                self.assertTrue(installed.desktop_shortcut.is_file())
                ico_path = installed.game_dir / ".deckinstall_icon.ico"
                self.assertTrue(ico_path.is_file())
                self.assertIn(f"Icon={ico_path}", installed.desktop_shortcut.read_text(encoding="utf-8"))
                self.assertIn(icon_png, ico_path.read_bytes())

                standalone.remove_standalone_game(installed, delete_files=False)
                self.assertFalse(installed.desktop_shortcut.exists())

    def test_standalone_keep_in_place_nested_icon_and_prefix_only_remove(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            games_dir = root / "Games"
            prefixes_dir = games_dir / ".prefixes"
            apps_dir = root / "applications"

            # 1) Keep-in-place + nested icon in Resources/ + prefix-only removal
            sd_game = root / "sd_card" / "PixelQuest"
            (sd_game / "Resources").mkdir(parents=True)
            sd_exe = sd_game / "PixelQuest.exe"
            sd_exe.write_bytes(b"MZ")
            nested_ico = sd_game / "Resources" / "app.ico"
            nested_ico.write_bytes(b"\x00\x00\x01\x00NESTED")

            with (
                mock.patch.object(standalone_model, "GAMES_DIR", games_dir),
                mock.patch.object(standalone_model, "PREFIXES_DIR", prefixes_dir),
                mock.patch.object(standalone_model, "APPLICATIONS_DIR", apps_dir),
            ):
                kept = standalone.install_standalone_game(
                    game_name="PixelQuest",
                    exe_path=sd_exe,
                    game_dir=sd_game,
                    proton_name="GE-Proton11-12",
                    keep_in_place=True,
                )
                self.assertEqual(kept.game_dir, sd_game)
                self.assertEqual(kept.exe_path, sd_exe)
                self.assertTrue(kept.prefix_dir.is_dir())
                self.assertIn(f"Icon={nested_ico}", kept.desktop_file.read_text(encoding="utf-8"))

                # Remove shortcut + prefix only: game files stay, prefix is deleted
                standalone.remove_standalone_game(kept, delete_files=False, delete_prefix=True)
                self.assertFalse(kept.desktop_file.exists())
                self.assertFalse(kept.prefix_dir.exists())
                self.assertTrue(sd_exe.is_file())

                # 2) Move only the Windows executable out of Downloads and run its launcher.
                dl_dir = root / "Downloads"
                dl_dir.mkdir(parents=True)
                exe = dl_dir / "Celeste.exe"
                exe.write_bytes(PE)
                unrelated = dl_dir / "other.txt"
                unrelated.touch()
                with fake_umu_run(root, 'echo "launched $1"\n'):
                    game = standalone.install_standalone_game(
                        game_name="Celeste",
                        exe_path=exe,
                        game_dir=dl_dir,
                        single_exe_only=True,
                    )
                self.assertEqual(game.game_dir, games_dir / "Celeste")
                self.assertEqual(game.exe_path.read_bytes(), PE)
                self.assertFalse(exe.exists())
                self.assertTrue(unrelated.is_file())
                from home2play import game_runner

                with fake_umu_run(root, 'echo "launched $1"\n'):
                    rc = game_runner.run_game(game.uid)
                self.assertEqual(rc, 0)
                run_log = standalone.game_run_logs(game)[0].read_text(encoding="utf-8")
                self.assertIn(f"launched {game.exe_path}", run_log)
                self.assertIn("exit code 0", run_log)

    def test_v090_gpu_profile_umu_gameid_winetricks_and_disk_space(self) -> None:
        from home2play import extractor

        # 1) resolve_umu_game_id
        self.assertEqual(standalone.resolve_umu_game_id(1293170), ("umu-1293170", "steam"))
        self.assertEqual(standalone.resolve_umu_game_id(None), ("umu-default", "none"))

        # 2) detect_gpu_profile (mocked DRM vendor files)
        with tempfile.TemporaryDirectory() as tmp:
            drm = Path(tmp) / "drm"
            (drm / "card0" / "device").mkdir(parents=True)
            (drm / "card1" / "device").mkdir(parents=True)
            (drm / "card0" / "device" / "vendor").write_text("0x8086\n", encoding="utf-8")
            (drm / "card1" / "device" / "vendor").write_text("0x10de\n", encoding="utf-8")

            orig_glob = Path.glob

            def _fake_glob(self_p: Path, pattern: str):
                if str(self_p) == "/sys/class/drm" and pattern == "card*/device/vendor":
                    return drm.glob(pattern)
                return orig_glob(self_p, pattern)

            with (
                mock.patch.object(Path, "glob", _fake_glob),
                mock.patch.dict(os.environ, {"WAYLAND_DISPLAY": "wayland-0"}, clear=False),
            ):
                prof = runtime_manager.detect_gpu_profile()
                self.assertTrue(prof.has_nvidia)
                self.assertTrue(prof.has_intel)
                self.assertTrue(prof.is_hybrid)
                self.assertTrue(prof.is_wayland)

            # 3) check_disk_space & InsufficientSpaceError
            with mock.patch("shutil.disk_usage", return_value=os.statvfs_result((4096, 4096, 1000, 100, 100, 0, 0, 0, 0, 255))):
                pass
            fake_usage = type("Usage", (), {"total": 1000, "used": 900, "free": 100})()
            with mock.patch("shutil.disk_usage", return_value=fake_usage):
                with self.assertRaises(extractor.InsufficientSpaceError):
                    extractor.check_disk_space(Path(tmp), 500)

            # 4) run_winetricks_verbs validation + Popen mock
            with self.assertRaises(ValueError):
                runtime_manager.run_winetricks_verbs(Path(tmp), ["vcrun2022;rm -rf /"])

            r_fd, w_fd = os.pipe()
            os.write(w_fd, b"Executing vcrun2022\n")
            os.close(w_fd)
            proton = Path(tmp) / "UMU-Proton-11.0-2"
            (proton / "protonfixes").mkdir(parents=True)
            (proton / "protonfixes" / "winetricks").write_text("#!/bin/sh\n")
            with (
                mock.patch.object(runtime_install, "ensure_umu_run", return_value=Path("/usr/bin/umu-run")),
                mock.patch("subprocess.Popen") as mock_popen,
                os.fdopen(r_fd, "r", encoding="utf-8") as stdout_reader,
            ):
                proc = mock.MagicMock()
                proc.stdout = stdout_reader
                proc.poll.return_value = 0
                proc.wait.return_value = 0
                proc.returncode = 0
                mock_popen.return_value = proc
                logs: list[str] = []
                with self.assertRaises(RuntimeError):  # no UMU-Proton: no winetricks
                    runtime_manager.run_winetricks_verbs(Path(tmp) / "game", ["vcrun2022"])
                runtime_manager.run_winetricks_verbs(
                    Path(tmp) / "game", ["vcrun2022"], proton_dir=proton, on_log=logs.append,
                )
                self.assertTrue(any("vcrun2022" in line for line in logs))


if __name__ == "__main__":
    unittest.main()


def test_winetricks_runs_only_through_umu_run(tmp_path, monkeypatch) -> None:
    """UMU-Proton's wine only runs inside the Steam Runtime container: winetricks goes through
    umu-run (UMU-Proton's own copy and cabextract), verbs the prefix already has are skipped, and a
    Steam prefix (compatdata/<appid>/pfx) is given to umu-run as Steam does (the folder above)."""
    proton = tmp_path / "UMU-Proton-11.0-2e-x86_64"
    (proton / "protonfixes").mkdir(parents=True)
    (proton / "protonfixes" / "winetricks").write_text("#!/bin/sh\n")
    umu = tmp_path / "umu-run"
    monkeypatch.setattr(runtime_install, "ensure_umu_run", lambda: umu)
    prefix = tmp_path / "Game" / "prefix"
    prefix.mkdir(parents=True)
    (prefix / "winetricks.log").write_text("vcrun2022\n")
    calls: list[tuple[list[str], dict[str, str]]] = []

    class Proc:
        def __init__(self, cmd, env, **_kw) -> None:
            calls.append((cmd, env))

    monkeypatch.setattr(runtime_manager.subprocess, "Popen", Proc)
    monkeypatch.setattr(runtime_manager, "drain_stream_lines", lambda *_a: 0)
    assert runtime_manager.winetricks_proton(proton) == proton
    assert runtime_manager.winetricks_proton(tmp_path / "proton_11") is None  # Valve's Proton has none
    runtime_manager.run_winetricks_verbs(prefix, ["vcrun2022", "d3dx9"], proton_dir=proton, snapshot_before=False)
    cmd, env = calls[0]
    assert cmd == [str(umu), "winetricks", "d3dx9"]
    assert env["WINEPREFIX"] == str(prefix) and env["PROTONPATH"] == str(proton)
    runtime_manager.run_winetricks_verbs(prefix, ["vcrun2022"], proton_dir=proton, snapshot_before=False)
    assert len(calls) == 1  # already installed: umu-run is not called (it would refuse anyway)
    steam_pfx = tmp_path / "compatdata" / "123" / "pfx"
    steam_pfx.mkdir(parents=True)
    runtime_manager.run_winetricks_verbs(steam_pfx, ["d3dx9"], proton_dir=proton, snapshot_before=False)
    assert calls[1][1]["WINEPREFIX"] == str(steam_pfx.parent)


def test_launch_script_round_trips_quoted_arguments_and_merges_dll_overrides(tmp_path: Path) -> None:
    from home2play import game_runner

    options = "DXVK_CONFIG='custom config' WINEDLLOVERRIDES='dxgi,d3d11=n,b' %command% 'some arg' ';'"
    game = standalone.StandaloneGame(
        name="G",
        game_dir=tmp_path,
        exe_path=tmp_path / "Game.exe",
        prefix_dir=tmp_path / "prefix",
        proton_name="",
        steam_appid=None,
        winedlloverrides="dxgi=b",
        launch_options=options,
        launch_script=tmp_path / "launch.sh",
        desktop_file=tmp_path / "game.desktop",
    )
    cmd, env, _ = game_runner.build_run_plan(game)
    assert env["DXVK_CONFIG"] == "custom config"
    assert env["WINEDLLOVERRIDES"] == "dxgi=b;d3d11=n,b"
    assert cmd[-2:] == ["some arg", ";"]

    standalone._write_launch_script(
        game.launch_script, game.exe_path, game.prefix_dir, "", "dxgi=b", options, uid="g-test",
    )
    assert os.access(game.launch_script, os.X_OK)


def test_refresh_launcher_ignores_valid_subfolder_exe_and_rewrites_stale(tmp_path: Path) -> None:
    gdir = tmp_path / "new_mount" / "Games" / "G"
    sub = gdir / "Binaries" / "Win64"
    pdir = tmp_path / "new_mount" / "Prefixes" / "G"
    sub.mkdir(parents=True)
    pdir.mkdir(parents=True)
    exe = sub / "game.exe"
    exe.write_bytes(b"MZ")
    script = gdir / "launch.sh"
    # Valid launcher for subfolder exe must NOT be treated as stale
    script.write_text(
        f"#!/usr/bin/env bash\n{standalone.LAUNCHER_MARKER}\n{standalone._LAUNCHER_FORMAT_LINE}\n"
        f"cd {sub}\nexport WINEPREFIX={pdir}\n",
        encoding="utf-8",
    )
    os.chmod(script, 0o700)
    game = standalone.StandaloneGame(
        name="G",
        game_dir=gdir,
        exe_path=exe,
        prefix_dir=pdir,
        proton_name="UMU-Proton-11.0-2e",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=script,
        desktop_file=gdir / "game.desktop",
        uid="g1",
    )
    assert standalone.refresh_launcher_if_outdated(game) is False

    # Stale mountpoint path MUST trigger rewrite
    script.write_text(
        f"#!/usr/bin/env bash\n{standalone.LAUNCHER_MARKER}\n{standalone._LAUNCHER_FORMAT_LINE}\n"
        "cd /run/media/deck/OLD/Games/G/Binaries/Win64\nexport WINEPREFIX=/run/media/deck/OLD/Prefixes/G\n",
        encoding="utf-8",
    )
    with mock.patch.object(standalone_launch, "_write_game_launcher") as m_write, mock.patch.object(
        standalone_model, "_write_manifest"
    ):
        assert standalone.refresh_launcher_if_outdated(game) is True
        m_write.assert_called_once()


def test_import_reuses_original_appid(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir()
    exe = game_dir / "game.exe"
    exe.write_bytes(b"MZ")
    game = standalone.install_standalone_game("Game", exe, game_dir)
    (game.prefix_dir / "drive_c").mkdir(parents=True, exist_ok=True)
    (game.prefix_dir / "drive_c" / "save").write_bytes(b"standalone")
    paths = _make_steam_paths(tmp_path / "Steam")
    appid = steam_vdf.add_or_update_shortcut(paths, game.name, tmp_path / "moved" / "game.exe")
    assert standalone.import_standalone_to_steam(paths, game) == appid
    assert steam_vdf.load_shortcuts(paths.shortcuts_vdf, strict=True)[0].exe == f'"{game.exe_path}"'
    assert (paths.compatdata_dir / str(appid) / "pfx" / "drive_c" / "save").read_bytes() == b"standalone"
    # The shader cache is on by default (launch.sh adds it): Steam's Proton gets it written out.
    assert "PROTON_LOCAL_SHADER_CACHE=1" in steam_vdf.load_shortcuts(paths.shortcuts_vdf, strict=True)[0].launch_options


def test_standalone_quote_game_arg_quotes_shell_operators() -> None:
    for op in (";", "&&", "||", "|", ">", ">>", "<", "2>&1"):
        quoted = standalone._quote_game_arg(op)
        assert quoted != op
        assert shlex.split(quoted) == [op]


def test_game_runner_module_has_no_pyside6_import() -> None:
    import os
    import subprocess
    import sys

    src = str(Path(__file__).resolve().parent.parent / "src")
    env = {**os.environ, "PYTHONPATH": src}
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from home2play import game_runner; assert 'PySide6' not in sys.modules",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr


def test_import_standalone_to_steam_drops_the_old_prime_variables(tmp_path: Path) -> None:
    from home2play import steam_paths as sp

    gdir = tmp_path / "Games" / "G"
    pdir = tmp_path / "Prefixes" / "G"
    gdir.mkdir(parents=True)
    pdir.mkdir(parents=True)
    exe = gdir / "game.exe"
    exe.write_bytes(b"MZ")
    game = standalone.StandaloneGame(
        name="G",
        game_dir=gdir,
        exe_path=exe,
        prefix_dir=pdir,
        proton_name="UMU-Proton-11.0-2e",
        steam_appid=None,
        winedlloverrides="",
        launch_options="DRI_PRIME=1 %command%",
        launch_script=gdir / "launch.sh",
        desktop_file=gdir / "game.desktop",
        uid="g-prime",
    )
    paths = sp.SteamPaths(
        steam_root=tmp_path / "steam",
        user_id="1",
        userdata_dir=tmp_path / "steam" / "userdata" / "1",
        shortcuts_vdf=tmp_path / "steam" / "shortcuts.vdf",
        config_vdf=tmp_path / "steam" / "config.vdf",
        compatdata_dir=tmp_path / "steam" / "compatdata",
        grid_dir=tmp_path / "steam" / "grid",
    )
    captured: dict[str, str] = {}

    def fake_add(_vdf, *, launch_options="", **_kw):
        captured["launch_options"] = launch_options
        return 12345

    with (
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
        mock.patch.object(standalone_launch, "add_or_update_shortcut", side_effect=fake_add),
        mock.patch.object(standalone_launch, "set_shortcut_proton"),
    ):
        standalone.import_standalone_to_steam(paths, game)
    assert "PRIME" not in captured["launch_options"]  # the GPU is always automatic


def test_list_standalone_games_does_not_reparse_library_json_per_game(tmp_path: Path) -> None:
    import json

    from home2play import library as lib_mod

    lib_root = tmp_path / "DeckInstall"
    games_dir = lib_root / "Games"
    prefixes_dir = lib_root / "Prefixes"
    caches_dir = lib_root / "Caches"
    games_dir.mkdir(parents=True)
    prefixes_dir.mkdir(parents=True)
    caches_dir.mkdir(parents=True)
    entries = []
    for i in range(25):
        gdir = games_dir / f"Game_{i:02d}"
        pdir = prefixes_dir / f"Game_{i:02d}"
        cdir = caches_dir / f"Game_{i:02d}"
        gdir.mkdir()
        pdir.mkdir()
        cdir.mkdir()
        (gdir / "game.exe").write_bytes(b"MZ" + b"\x00" * 64)
        (gdir / "launch.sh").write_text("#!/usr/bin/env bash\nexit 0\n")
        (gdir / ".deckinstall.json").write_text(json.dumps({
            "schema": 2,
            "id": f"g-{i:02d}",
            "name": f"Game {i:02d}",
            "mode": "standalone",
            "game": {"dir": f"Games/Game_{i:02d}", "exe": "game.exe"},
            "prefix": {"path": f"Prefixes/Game_{i:02d}", "shared": False},
            "cache": {"path": f"Caches/Game_{i:02d}"},
            "launch": {"script": "launch.sh", "proton": "UMU-Proton-11.0-2e"},
        }))
        entries.append({"id": f"g-{i:02d}", "name": f"Game {i:02d}", "dir": f"Games/Game_{i:02d}"})
    (lib_root / "library.json").write_text(json.dumps({"schema": 1, "id": "lib-1", "games": entries}))

    calls = 0
    orig_read = lib_mod.read_library_file

    def counting_read(root: Path) -> dict | None:
        nonlocal calls
        calls += 1
        return orig_read(root)

    with (
        mock.patch.object(lib_mod, "read_library_file", side_effect=counting_read),
        mock.patch.object(standalone_model, "_library_roots_on_disks", return_value=[lib_root]),
    ):
        loaded = standalone.list_standalone_games(games_dir=games_dir)
    assert len(loaded) == 25
    assert calls <= 2


class TestStandaloneNewFeatures(unittest.TestCase):
    # 9. standalone cache_dir + orphan shader caches cleaned by the Maintenance rule
    def test_standalone_cache_dir_and_orphan_shader_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            games_dir = tmp_path / "Games"
            games_dir.mkdir()
            app_dir = tmp_path / "applications"
            app_dir.mkdir()

            game_src = games_dir / "src_game"
            game_src.mkdir()
            exe_path = game_src / "game.exe"
            exe_path.write_bytes(b"MZ-exe")

            with (
                patch("home2play.standalone_model.get_games_dir", return_value=games_dir),
                patch("home2play.standalone_model.get_applications_dir", return_value=app_dir),
            ):
                game = install_standalone_game(
                    game_name="My Standalone",
                    exe_path=exe_path,
                    game_dir=game_src,
                    create_menu_shortcut=False,
                    create_desktop_shortcut=False,
                    keep_in_place=True,
                )

                self.assertIsNotNone(game.cache_dir)
                assert game.cache_dir is not None
                self.assertTrue(game.cache_dir.is_dir())
                self.assertTrue((game.cache_dir / "dxvk").is_dir())
                self.assertTrue((game.cache_dir / "mesa").is_dir())

                # Create an orphaned shader cache under get_shader_caches_dir()
                orphan_dir = standalone.get_shader_caches_dir() / "dead-game-cache"
                orphan_dir.mkdir(parents=True)
                (orphan_dir / "dxvk.cache").write_bytes(b"abcdef")

                orphans = find_orphan_shader_caches()
                self.assertEqual([o.name for o in orphans], ["dead-game-cache"])
                self.assertEqual(orphans[0].size_bytes, 6)

                from home2play import cleanup

                cands = [
                    c for c in cleanup.find_cleanup_candidates()
                    if c.category == "Orphan Game Cache"
                ]
                self.assertEqual([c.path for c in cands], [orphan_dir])
                self.assertTrue(cleanup.is_default_checked(cands[0]))  # caches come back by themselves
                deleted, freed, errors = cleanup.delete_cleanup_candidates_checked(candidates=cands)
                self.assertEqual((deleted, freed, errors), (1, 6, []))
                self.assertFalse(orphan_dir.exists())
                self.assertTrue(game.cache_dir.is_dir())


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
    sv.write_bytes(real_vdf.binary_dumps({"shortcuts": payload}))


def _make_game_p3(folder: Path, exe_name: str = "game.exe") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / exe_name
    exe.write_bytes(PE)
    (folder / "data.pak").write_bytes(b"data" * 100)
    return exe


def test_add_installed_game_to_steam_links_existing_and_cleans_pfx_on_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_home_p3(tmp_path, monkeypatch)
    src_dir = tmp_path / "Downloads" / "LinkRollbackGame"
    exe = _make_game_p3(src_dir, "LinkGame.exe")
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        game = standalone.install_standalone_game("LinkRollbackGame", exe, src_dir)

    paths = _steam_paths_p3(tmp_path / "steam")
    appid, _ = steam_vdf.compute_shortcut_appid(f'"{game.exe_path}"', game.name)
    _write_shortcuts_p3(paths.shortcuts_vdf, [(appid, game.name, game.exe_path, game.exe_path.parent)])
    # Case 1: existing shortcut with missing compatdata -> links compatdata and updates manifest.
    assert standalone.add_installed_game_to_steam(paths, game.game_dir, game.uid) == appid
    compat = paths.compatdata_dir / str(appid)
    assert compat.is_symlink() and compat.resolve() == game.prefix_dir.resolve()
    reloaded = standalone.list_standalone_games()[0]
    assert reloaded.meta["steam"]["shortcut_appid"] == appid

    # Case 2: fresh game where import fails after creating compatdata & pfx -> rollback cleans both.
    src2 = tmp_path / "Downloads" / "RollbackFresh"
    exe2 = _make_game_p3(src2, "Fresh.exe")
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        game2 = standalone.install_standalone_game("RollbackFresh", exe2, src2)
    paths2 = _steam_paths_p3(tmp_path / "steam2")
    with (
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
        mock.patch.object(standalone_model, "_write_manifest", side_effect=OSError("manifest write failed")),
        pytest.raises(OSError, match="manifest write failed"),
    ):
        standalone.add_installed_game_to_steam(paths2, game2.game_dir, game2.uid)

    appid2, _ = steam_vdf.compute_shortcut_appid(f'"{game2.exe_path}"', game2.name)
    assert not (paths2.compatdata_dir / str(appid2)).exists()
    assert not (paths2.compatdata_dir / str(appid2)).is_symlink()
    assert not (game2.prefix_dir / "pfx").exists()
    assert not (game2.prefix_dir / "pfx").is_symlink()


class StandaloneDesktopWMClassTests(unittest.TestCase):
    def _install_and_read_desktop(
        self,
        tmp_path: Path,
        app_name: str,
        exe_name: str,
        steam_appid: int | None,
    ) -> str:
        games_dir = tmp_path / "Games"
        prefixes_dir = tmp_path / "Prefixes"
        apps_dir = tmp_path / "applications"
        desktop_dir = tmp_path / "Desktop"
        src_dir = tmp_path / f"src_{app_name}"
        src_dir.mkdir(parents=True, exist_ok=True)
        exe_path = src_dir / exe_name
        exe_path.write_bytes(b"MZ")

        with (
            patch("home2play.standalone_model.get_games_dir", return_value=games_dir),
            patch("home2play.standalone_model.get_prefixes_dir", return_value=prefixes_dir),
            patch("home2play.standalone_model.APPLICATIONS_DIR", apps_dir),
            patch("home2play.standalone_model.get_desktop_dir", return_value=desktop_dir),
            patch("home2play.scanner.detect_exe_kind", return_value="windows_pe"),
            patch("home2play.standalone_launch.resolve_game_icon", return_value=None),
            patch("home2play.standalone_install.detect_steam_appid", return_value=steam_appid),
            patch("home2play.standalone_install.check_disk_space", return_value=None),
        ):
            game = install_standalone_game(
                game_name=app_name,
                game_dir=src_dir,
                exe_path=exe_path,
                steam_appid=steam_appid,
                create_menu_shortcut=True,
                create_desktop_shortcut=False,
                keep_in_place=True,
            )
            return game.desktop_file.read_text(encoding="utf-8")

    def test_startup_wm_class_variants(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            txt_steam = self._install_and_read_desktop(root, "AppID Game", "game.exe", 1145360)
            self.assertIn("StartupWMClass=steam_app_1145360\n", txt_steam)

            txt_zero = self._install_and_read_desktop(root, "NoAppID Game", "win.exe", None)
            self.assertIn("StartupWMClass=steam_app_0\n", txt_zero)


def _home_p4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    return h


def _install_game_p4(tmp_path: Path, name: str, proton_name: str = "") -> standalone.StandaloneGame:
    src = tmp_path / "Downloads" / name
    src.mkdir(parents=True, exist_ok=True)
    exe = src / "Game.exe"
    exe.write_bytes(PE)
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        return standalone.install_standalone_game(name, exe, src, proton_name=proton_name)


def _make_tool_p4(name: str, *, managed: bool = True) -> Path:
    tool = rm.get_compat_tools_dir() / name
    tool.mkdir(parents=True, exist_ok=True)
    (tool / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
    (tool / "compatibilitytool.vdf").write_text(
        f'"compatibilitytools"\n{{\n  "compat_tools"\n  {{\n    "{name}"\n    {{\n      "install_path" "."\n    }}\n  }}\n}}\n',
        encoding="utf-8",
    )
    if managed:
        (tool / ".deckinstall-managed").write_text(f"{name}\n", encoding="utf-8")
    return tool


def test_resolve_standalone_proton_fallback_does_not_pin_default_games(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_p4(tmp_path, monkeypatch)
    umu = _make_tool_p4("UMU-Proton-11.0-5")
    default_game = _install_game_p4(tmp_path, "DefGame", proton_name="")
    resolved_dir, fallback_pin = standalone.resolve_standalone_proton_fallback(default_game)
    assert resolved_dir == umu
    assert fallback_pin is None

    pinned_missing = _install_game_p4(tmp_path, "PinGame", proton_name="GE-Proton9-99")
    resolved_dir2, fallback_pin2 = standalone.resolve_standalone_proton_fallback(pinned_missing)
    assert resolved_dir2 == umu
    assert fallback_pin2 == umu.name


def _make_dummy_pe(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal MZ/PE header so detect_exe_kind recognizes a Windows PE executable
    data = bytearray(0x100)
    data[0:2] = b"MZ"
    data[0x3C:0x40] = (0x80).to_bytes(4, "little")
    data[0x80:0x84] = b"PE\x00\x00"
    data[0x84:0x86] = (0x8664).to_bytes(2, "little")
    path.write_bytes(bytes(data))


class TestStandaloneRegressions(unittest.TestCase):
    def test_install_standalone_rejects_protected_dirs_and_stfolder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            games_dir = fake_home / "Games"
            prefixes_dir = games_dir / ".prefixes"
            desktop_dir = fake_home / "Desktop"
            desktop_dir.mkdir(parents=True)
            desktop_exe = desktop_dir / "game.exe"
            _make_dummy_pe(desktop_exe)

            sync_dir = fake_home / "MySync"
            (sync_dir / ".stfolder").mkdir(parents=True)
            sync_exe = sync_dir / "game.exe"
            _make_dummy_pe(sync_exe)

            with (
                mock.patch("pathlib.Path.home", return_value=fake_home),
                mock.patch("home2play.standalone_model.get_games_dir", return_value=games_dir),
                mock.patch("home2play.standalone_model.get_prefixes_dir", return_value=prefixes_dir),
            ):
                with self.assertRaises(ValueError):
                    install_standalone_game("BadDesktop", desktop_exe, desktop_dir, keep_in_place=False)
                with self.assertRaises(ValueError):
                    install_standalone_game("BadSync", sync_exe, sync_dir, keep_in_place=False)

    def test_remove_standalone_rejects_out_of_bounds_manifest_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            apps_dir = root / "apps"
            apps_dir.mkdir()
            desktop_dir = root / "Desktop"
            desktop_dir.mkdir()
            game_dir = root / "Games" / "LegitGame"
            game_dir.mkdir(parents=True)

            outside_desktop = root / "outside.desktop"
            outside_launch = root / "outside_launch.sh"
            outside_shortcut = root / "outside_shortcut.desktop"
            outside_desktop.write_text("keep", encoding="utf-8")
            outside_launch.write_text("keep", encoding="utf-8")
            outside_shortcut.write_text("keep", encoding="utf-8")

            game = StandaloneGame(
                name="LegitGame",
                game_dir=game_dir,
                exe_path=game_dir / "game.exe",
                prefix_dir=root / "Games" / ".prefixes" / "LegitGame",
                proton_name="Proton",
                steam_appid=None,
                winedlloverrides="",
                launch_options="",
                launch_script=outside_launch,
                desktop_file=outside_desktop,
                desktop_shortcut=outside_shortcut,
            )

            with (
                mock.patch("home2play.standalone_model.APPLICATIONS_DIR", apps_dir),
                mock.patch("home2play.standalone_model.get_desktop_dir", return_value=desktop_dir),
            ):
                remove_standalone_game(game, delete_files=False, delete_prefix=False)

            self.assertTrue(outside_desktop.exists())
            self.assertTrue(outside_launch.exists())
            self.assertTrue(outside_shortcut.exists())

    def test_resolve_standalone_proton_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            compat = root / "compatibilitytools.d"
            for name in ("GE-Proton11-1", "GE-Proton10-25"):
                tool = compat / name
                tool.mkdir(parents=True)
                (tool / "proton").touch()
            umu = compat / "UMU-Proton-11.0-2"

            game = StandaloneGame(
                name="TestGame",
                game_dir=root / "Games" / "TestGame",
                exe_path=root / "Games" / "TestGame" / "Game.exe",
                prefix_dir=root / "Games" / ".prefixes" / "testgame",
                proton_name="GE-Proton9-99",
                steam_appid=None,
                winedlloverrides="",
                launch_options="",
                launch_script=root / "launch.sh",
                desktop_file=root / "testgame.desktop",
            )

            with (
                mock.patch("home2play.runtime_catalog.get_compat_tools_dir", return_value=compat),
                mock.patch("home2play.standalone_model.find_steam_root", return_value=root),
            ):
                self.assertEqual(resolve_standalone_proton_fallback(game), (None, None))
                self.assertEqual(_resolve_proton_path(""), "UMU-Proton")
                umu.mkdir()
                (umu / "proton").touch()
                self.assertEqual(resolve_standalone_proton_fallback(game), (umu, umu.name))

    def test_import_standalone_to_steam_passes_correct_resolve_icon_arg_order(self) -> None:
        from home2play.standalone import StandaloneGame, import_standalone_to_steam
        from home2play.steam_paths import SteamPaths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "MyGame"
            game_dir.mkdir()
            exe_path = game_dir / "game.exe"
            exe_path.write_bytes(b"MZ")
            game = StandaloneGame(
                name="MyGame",
                game_dir=game_dir,
                exe_path=exe_path,
                prefix_dir=root / "pfx",

                proton_name="GE-Proton11-1",
                steam_appid=None,
                winedlloverrides="",
                launch_options="",
                launch_script=game_dir / "launch.sh",
                desktop_file=root / "mygame.desktop",
            )
            paths = SteamPaths(
                steam_root=root,
                user_id="123",
                userdata_dir=root,
                shortcuts_vdf=root / "shortcuts.vdf",
                config_vdf=root / "config.vdf",
                grid_dir=root / "grid",
                compatdata_dir=root / "compatdata",
            )
            with (
                mock.patch("home2play.standalone_launch.resolve_game_icon", return_value=None) as m_icon,
                mock.patch("home2play.standalone_launch.add_or_update_shortcut", return_value=999),
                mock.patch("home2play.standalone_launch.set_shortcut_proton"),
            ):
                import_standalone_to_steam(paths, game)
            m_icon.assert_called_once_with(exe_path, game_dir, steam_appid=None)
