"""Executable detection: only Windows x86/x64 PE games, new folders, ranking, 1-click switch."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from conftest import pe_exe_bytes
from launcher_fixtures import run_plan_text

from home2play import extractor, scanner, standalone, standalone_launch
from home2play.manifest import MANIFEST_V2
from home2play.scanner import scan_game_folder
from home2play.steam_paths import dir_size_bytes

PE = pe_exe_bytes()


def _write(path: Path, data: bytes = PE) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _header(sig: bytes) -> bytes:
    return b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + sig


def test_only_x86_and_x64_pe_run_with_proton(tmp_path: Path) -> None:
    outside = {
        "dos.exe": b"MZ" + b"\x00" * 64,
        "le.exe": _header(b"LE\x00\x00"),
        "ne.exe": _header(b"NE\x00\x00"),
        "arm64.exe": pe_exe_bytes(0xAA64),
        "short.exe": b"MZ",
        "elf.exe": b"\x7fELF" + b"\x00" * 60,
    }
    for name, data in outside.items():
        assert not scanner.is_proton_exe(_write(tmp_path / name, data)), name
    assert not scanner.is_proton_exe(tmp_path / "missing.exe")
    assert scanner.is_proton_exe(_write(tmp_path / "i386.exe", pe_exe_bytes(0x14C)))
    assert scanner.is_proton_exe(_write(tmp_path / "amd64.exe", pe_exe_bytes(0x8664)))
    assert scanner.detect_exe_kind(tmp_path / "le.exe") == "unknown"


def test_native_launchers_are_not_offered_and_dos_executables_are_skipped(tmp_path: Path) -> None:
    dos = tmp_path / "Alien Carnage"
    _write(dos / "CARNAGE.EXE", b"MZ" + b"\x00" * 64)
    _write(dos / "ac-help.exe", _header(b"LE\x00\x00"))
    assert scanner.scan_game_folder(dos) is None

    native = tmp_path / "Hollow Knight"
    start = _write(native / "start.sh", b"#!/bin/sh\nexec game/hollow_knight.x86_64\n")
    start.chmod(0o755)
    elf = _write(native / "game" / "hollow_knight.x86_64", b"\x7fELF" + b"\x00" * 60)
    elf.chmod(0o755)
    assert scanner.scan_game_folder(native) is None  # Windows games only
    assert scanner.is_native_linux_exe(start) and scanner.is_native_linux_exe(elf)
    assert not scanner.is_native_linux_exe(_write(tmp_path / "w.exe"))

    arm = tmp_path / "Arm"
    _write(arm / "Game.exe", pe_exe_bytes(0xAA64))
    assert scanner.scan_game_folder(arm) is None


def test_setup_is_skipped_and_the_game_is_primary(tmp_path: Path) -> None:
    game = tmp_path / "Jogo"
    _write(game / "setup.exe", pe_exe_bytes(extra=b"x" * 5000))
    jogo = _write(game / "jogo.exe")
    _write(game / "dos.exe", b"MZ" + b"\x00" * 64)
    _write(game / "Game.x86_64", b"\x7fELF" + b"\x00" * 60)
    detected = scanner.scan_game_folder(game)
    assert detected is not None and detected.primary_exe == jogo
    assert detected.executables == [jogo]


def test_game_root_from_new_files(tmp_path: Path) -> None:
    target = tmp_path / "Games" / "Game"
    nested = _write(target / "Game" / "Game.exe")
    assert extractor.game_root_from_new_files(target, {nested}) == target / "Game"
    top = _write(target / "readme.txt", b"x")
    assert extractor.game_root_from_new_files(target, {nested, top}) == target
    other = _write(target / "Other" / "x.dll", b"x")
    assert extractor.game_root_from_new_files(target, {nested, other}) == target


def _installed_game(tmp_path: Path) -> standalone.StandaloneGame:
    src = tmp_path / "Downloads" / "Game"
    _write(src / "Game.exe")
    _write(src / "Binaries" / "Win64" / "Game-Win64-Shipping.exe")
    _write(src / "linux" / "game.x86_64", b"\x7fELF" + b"\x00" * 60)
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        return standalone.install_standalone_game("Game", src / "Game.exe", src, proton_name="GE-Proton11-1")


def test_switch_exe_in_one_step(tmp_path: Path) -> None:
    game = _installed_game(tmp_path)
    shipping = game.game_dir / "Binaries" / "Win64" / "Game-Win64-Shipping.exe"
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        updated = standalone.change_standalone_exe(game.game_dir, shipping)
    assert updated.exe_path == shipping
    data = json.loads((game.game_dir / MANIFEST_V2).read_text(encoding="utf-8"))
    assert data["game"]["exe"] == "Binaries/Win64/Game-Win64-Shipping.exe"
    assert data["id"] == game.uid
    assert "Game-Win64-Shipping.exe" in run_plan_text(game)


def test_switch_exe_rejects_outside_and_cross_platform(tmp_path: Path) -> None:
    game = _installed_game(tmp_path)
    outside = _write(tmp_path / "elsewhere.exe")
    with pytest.raises(ValueError):
        standalone.change_standalone_exe(game.game_dir, outside)
    with pytest.raises(ValueError):
        standalone.change_standalone_exe(game.game_dir, game.game_dir / "linux" / "game.x86_64")


def test_configure_dialog_switches_exe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtWidgets import QApplication, QComboBox, QDialog

    from home2play import ui, ui_flow_install
    from home2play.ui_dialogs import configure_game_dialog as cgd

    game = _installed_game(tmp_path)
    app = QApplication.instance() or QApplication([])
    seen: dict[str, Any] = {}

    def fake_exec(dlg: QDialog) -> int:
        from PySide6.QtTest import QTest

        combo = dlg.findChild(QComboBox, "gameExe")
        assert combo is not None
        for _ in range(200):
            if combo.count() > 1:
                break
            QTest.qWait(10)
        assert combo.count() > 1
        seen["items"] = [combo.itemText(i) for i in range(combo.count())]
        idx = combo.findText("Binaries/Win64/Game-Win64-Shipping.exe")
        combo.setCurrentIndex(idx)
        combo.activated.emit(idx)
        return 0

    with (
        mock.patch.object(ui, "resolve_steam_paths", return_value=None),
        mock.patch.object(ui, "find_steam_root", return_value=None),
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
    ):
        win = ui.MainWindow(app)
        monkeypatch.setattr(win, "_selected_library_item", lambda: ("standalone", game))
        monkeypatch.setattr(QDialog, "exec", fake_exec)
        cgd.open_configure_game_dialog(win)
        for w in list(win._active_workers):
            w.wait(2000)
        app.processEvents()
        win._active_workers.clear()
        win.close()

    assert seen["items"][0] == "Game.exe"
    assert "Binaries/Win64/Game-Win64-Shipping.exe" in seen["items"]
    data = json.loads((game.game_dir / MANIFEST_V2).read_text(encoding="utf-8"))
    assert data["game"]["exe"] == "Binaries/Win64/Game-Win64-Shipping.exe"


class TestScannerNewFeatures(unittest.TestCase):
    # 10. dir_size_bytes + single-pass scanner.scan_game_folder
    def test_dir_size_bytes_and_scan_game_folder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            folder = tmp_path / "My.Cool.Game.v1.2"
            (folder / "bin").mkdir(parents=True)
            (folder / "bin" / "CoolGame.exe").write_bytes(pe_exe_bytes(extra=b"x" * 30))
            (folder / "bin" / "unins000.exe").write_bytes(b"y" * 50)
            (folder / "steam_appid.txt").write_text("480\n", encoding="utf-8")
            # Symlink should be skipped by dir_size_bytes
            outside = tmp_path / "outside.bin"
            outside.write_bytes(b"z" * 1000)
            os.symlink(outside, folder / "link.bin")

            expected_size = 100 + 50 + len("480\n")
            self.assertEqual(dir_size_bytes(folder), expected_size)

            detected = scan_game_folder(folder)
            self.assertIsNotNone(detected)
            assert detected is not None
            self.assertEqual(detected.name, "My Cool Game v1 2")
            self.assertEqual(detected.steam_appid, 480)
            self.assertEqual(detected.primary_exe, folder / "bin" / "CoolGame.exe")
            self.assertEqual(detected.executables, [folder / "bin" / "CoolGame.exe"])
