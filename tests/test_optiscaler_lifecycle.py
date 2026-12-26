"""Fase 3.3: OptiScaler journal/rollback, half-done installs, proxy choice, game manifest, bulk."""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

import pytest
from launcher_fixtures import run_plan_text

from home2play import optiscaler, standalone, standalone_launch
from home2play import optiscaler as opti
from home2play.fsutil import atomic_copy_file
from home2play.manifest import MANIFEST_V2
from home2play.optiscaler import (
    OPTISCALER_MANIFEST,
    inspect_optiscaler_state,
    install_optiscaler_for_game,
    uninstall_optiscaler_for_game,
)

PE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40


def _payload(root: Path) -> Path:
    payload = root / "payload"
    (payload / "D3D12_Optiscaler").mkdir(parents=True)
    (payload / "OptiScaler.dll").write_bytes(b"OPTI")
    (payload / "OptiScaler.ini").write_text("[Upscalers]\n", encoding="utf-8")
    (payload / "nvngx.dll").write_bytes(b"NV")
    (payload / "D3D12_Optiscaler" / "D3D12Core.dll").write_bytes(b"D3D")
    return payload


def _game_dir(root: Path, *files: str) -> Path:
    game = root / "Game"
    game.mkdir(parents=True)
    (game / "Game.exe").write_bytes(PE)
    for name in files:
        (game / name).write_bytes(b"ORIGINAL-" + name.encode())
    return game


def test_failed_install_rolls_back(tmp_path: Path) -> None:
    game = _game_dir(tmp_path, "dxgi.dll", "nvngx.dll")
    calls = {"n": 0}

    def flaky_copy(src: Path, dst: Path) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        atomic_copy_file(src, dst)

    with mock.patch.object(opti, "atomic_copy_file", side_effect=flaky_copy), pytest.raises(OSError):
        opti.install_optiscaler_for_game(
            game / "Game.exe", proxy_dll="dxgi", overwrite_existing=True, payload_dir=_payload(tmp_path)
        )
    assert (game / "dxgi.dll").read_bytes() == b"ORIGINAL-dxgi.dll"
    assert (game / "nvngx.dll").read_bytes() == b"ORIGINAL-nvngx.dll"
    assert not list(game.rglob("*.deckinstall.bak"))
    assert not (game / opti.OPTISCALER_MANIFEST).exists()
    assert not (game / "OptiScaler.ini").exists()


def _unreal_shipping(game: Path) -> Path:
    (game / "Engine").mkdir()
    shipping = game / "Game" / "Binaries" / "Win64" / "Game-Win64-Shipping.exe"
    shipping.parent.mkdir(parents=True)
    shipping.write_bytes(PE)
    return shipping


def test_unreal_bootstrapper_install_uses_the_shipping_directory(tmp_path: Path) -> None:
    game = _game_dir(tmp_path)
    starter = game / "Game.exe"
    shipping = _unreal_shipping(game)
    duplicate = game / "_original files" / shipping.relative_to(game)
    duplicate.parent.mkdir(parents=True)
    duplicate.write_bytes(PE)
    (shipping.parent / "DXGI.dll").write_bytes(b"existing graphics mod")

    assert opti.recommend_proxy(starter) == ("winmm", ("dxgi_taken",))
    state = opti.install_optiscaler_for_game(starter, proxy_dll="winmm", payload_dir=_payload(tmp_path))
    assert state.exe_dir == shipping.parent
    assert (shipping.parent / "winmm.dll").read_bytes() == b"OPTI"
    assert not (game / "winmm.dll").exists()
    assert opti.inspect_optiscaler_state(starter) == opti.inspect_optiscaler_state(shipping) == state
    opti.uninstall_optiscaler_for_game(starter)
    assert not (shipping.parent / "winmm.dll").exists()
    assert (shipping.parent / "DXGI.dll").read_bytes() == b"existing graphics mod"


def test_interrupted_install_is_flagged_and_cleaned(tmp_path: Path) -> None:
    game = _game_dir(tmp_path, "dxgi.dll", "nvngx.dll")

    def crash_copy(src: Path, dst: Path) -> None:
        if dst.name == "D3D12Core.dll":
            raise KeyboardInterrupt  # like the app being killed: skip our rollback
        atomic_copy_file(src, dst)

    with (
        mock.patch.object(opti, "atomic_copy_file", side_effect=crash_copy),
        mock.patch.object(opti, "_restore_install_files", return_value=False),
        pytest.raises(KeyboardInterrupt),
    ):
        opti.install_optiscaler_for_game(
            game / "Game.exe", proxy_dll="dxgi", overwrite_existing=True, payload_dir=_payload(tmp_path)
        )
    state = opti.inspect_optiscaler_state(game / "Game.exe")
    assert state is not None and state.complete is False

    # A backup moved aside right before the crash, but not yet journaled, is restored too.
    (game / "winmm.dll.deckinstall.bak").write_bytes(b"ORIGINAL-winmm")
    result = opti.uninstall_optiscaler_for_game(game / "Game.exe")
    assert result.state is not None
    assert (game / "dxgi.dll").read_bytes() == b"ORIGINAL-dxgi.dll"
    assert (game / "nvngx.dll").read_bytes() == b"ORIGINAL-nvngx.dll"
    assert (game / "winmm.dll").read_bytes() == b"ORIGINAL-winmm"
    assert not (game / "OptiScaler.ini").exists()
    assert opti.inspect_optiscaler_state(game / "Game.exe") is None


def test_recommend_proxy(tmp_path: Path) -> None:
    clean = _game_dir(tmp_path / "a")
    assert opti.recommend_proxy(clean / "Game.exe") == ("dxgi", ())

    reshade = _game_dir(tmp_path / "b", "dxgi.dll")
    assert opti.recommend_proxy(reshade / "Game.exe") == ("winmm", ("dxgi_taken",))

    onlinefix = _game_dir(tmp_path / "c", "dxgi.dll", "OnlineFix64.dll")
    (onlinefix / "OnlineFix.ini").write_text("[Main]\n", encoding="utf-8")
    proxy, notes = opti.recommend_proxy(onlinefix / "Game.exe")
    assert proxy == "version" and "winmm_onlinefix" in notes

    compat = opti.check_optiscaler_compatibility(reshade / "Game.exe", reshade)
    assert compat.recommended_proxy == "winmm"


def _installed_game(tmp_path: Path, name: str = "Alpha") -> standalone.StandaloneGame:
    src = tmp_path / "Downloads" / name
    src.mkdir(parents=True)
    (src / "Game.exe").write_bytes(PE)
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        return standalone.install_standalone_game(name, src / "Game.exe", src)


def test_install_and_remove_are_recorded_in_game_manifest(tmp_path: Path) -> None:
    game = _installed_game(tmp_path)
    opti.install_optiscaler_for_game(game.exe_path, proxy_dll="dxgi", payload_dir=_payload(tmp_path))
    data = json.loads((game.game_dir / MANIFEST_V2).read_text(encoding="utf-8"))
    rec = data["created"]["optiscaler"]
    assert rec["proxy_dll"] == "dxgi" and rec["manifest"] == opti.OPTISCALER_MANIFEST
    assert "dxgi.dll" in rec["files"] and "OptiScaler.ini" in rec["files"]

    opti.uninstall_optiscaler_for_game(game.exe_path)
    data = json.loads((game.game_dir / MANIFEST_V2).read_text(encoding="utf-8"))
    assert data["created"]["optiscaler"] == {}


def test_bulk_install_and_remove(tmp_path: Path) -> None:
    alpha = _installed_game(tmp_path, "Alpha")
    beta = _installed_game(tmp_path, "Beta")
    (beta.game_dir / "dxgi.dll").write_bytes(b"RESHADE")
    payload = _payload(tmp_path)

    from home2play.ui_dialogs.optiscaler_bulk_dialog import _install_files

    def _run(games: list[standalone.StandaloneGame], remove: bool) -> list[opti.BulkOutcome]:
        # The same path the bulk dialog uses: copy files, then save each game's DLL overrides.
        outcomes, writes = _install_files([opti.standalone_bulk_target(g) for g in games], remove, "auto")
        assert writes == []  # DeckInstall games never need a Steam write
        return outcomes

    with mock.patch.object(opti, "ensure_optiscaler", return_value=payload):
        out = _run([alpha, beta], False)
    assert [(o.name, o.status, o.detail) for o in out] == [
        ("Alpha", "installed", "dxgi.dll"),
        ("Beta", "installed", "winmm.dll"),
    ]
    assert (beta.game_dir / "dxgi.dll").read_bytes() == b"RESHADE"  # never overwritten
    games = {g.name: g for g in standalone.list_standalone_games()}
    assert "dxgi=n,b" in games["Alpha"].winedlloverrides
    assert "winmm=n,b" in games["Beta"].winedlloverrides
    assert "winmm=n,b" in run_plan_text(games["Beta"])

    out = _run(list(games.values()), True)
    assert [o.status for o in out] == ["removed", "removed"]
    games = {g.name: g for g in standalone.list_standalone_games()}
    assert "dxgi" not in games["Alpha"].winedlloverrides and "winmm" not in games["Beta"].winedlloverrides
    assert not (alpha.game_dir / "OptiScaler.ini").exists()


def test_bulk_dialog_lists_compatibility(tmp_path: Path) -> None:
    import os

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QApplication, QDialog, QTableWidget

    from home2play.ui_dialogs import optiscaler_bulk_dialog as bd

    app = QApplication.instance() or QApplication([])
    game = _installed_game(tmp_path, "Alpha")
    (game.game_dir / "nvngx_dlss.dll").write_bytes(b"x")
    rows = bd._scan(None)
    seen: list[tuple[str, bool, str]] = []

    def fake_exec(dlg: QDialog) -> int:
        dlg.deleteLater()  # parentless dialog: delete it while Qt is still up
        tbl = dlg.findChild(QTableWidget)
        assert tbl is not None
        item = tbl.item(0, 0)
        seen.append((item.text(), item.checkState() == Qt.CheckState.Checked, tbl.item(0, 2).text()))
        return 0

    with mock.patch.object(bd, "_dialog_parent", return_value=None), mock.patch.object(QDialog, "exec", fake_exec):
        bd._show(mock.Mock(), rows)
    from PySide6.QtCore import QEvent

    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    assert seen and seen[0][0] == "Alpha" and seen[0][1] is True and "DLSS" in seen[0][2]


def test_readme_is_not_installed_and_remove_leaves_no_empty_folders(tmp_path: Path) -> None:
    game = _game_dir(tmp_path)
    (game / "Licenses").mkdir()
    (game / "Licenses" / "game_eula.txt").write_text("game", encoding="utf-8")  # the game's own folder
    payload = _payload(tmp_path)
    (payload / "!! README_EXTRACT ALL FILES TO GAME FOLDER !!.txt").write_text("extract", encoding="utf-8")
    (payload / "Licenses").mkdir()
    (payload / "Licenses" / "XeSS_LICENSE.txt").write_text("xess", encoding="utf-8")
    (payload / "Extras").mkdir()
    (payload / "Extras" / "fakenvapi.ini").write_text("[x]\n", encoding="utf-8")
    state = opti.install_optiscaler_for_game(game / "Game.exe", proxy_dll="dxgi", payload_dir=payload)
    names = {p.name for p in state.installed_files}
    assert not any("README" in n for n in names) and not list(game.glob("*README*"))
    assert {"XeSS_LICENSE.txt", "D3D12Core.dll", "fakenvapi.ini"} <= names

    opti.uninstall_optiscaler_for_game(game / "Game.exe")
    assert not (game / "D3D12_Optiscaler").exists() and not (game / "Extras").exists()
    assert (game / "Licenses" / "game_eula.txt").exists()  # a folder that still has game files stays
    assert (game / "Game.exe").exists()


def test_proxy_override_follows_install_switch_and_removal() -> None:
    from home2play.optiscaler import swap_proxy_override

    def overrides(s: str) -> dict[str, str]:  # Wine's "name=mode;name=mode" format
        return dict(item.split("=", 1) for item in s.split(";") if item)

    user = "d3dcompiler_47=n"
    installed = swap_proxy_override(user, "", "dxgi")
    assert overrides(installed) == {"d3dcompiler_47": "n", "dxgi": "n,b"}
    switched = swap_proxy_override(installed, "dxgi", "winmm")
    assert overrides(switched) == {"d3dcompiler_47": "n", "winmm": "n,b"}
    assert overrides(swap_proxy_override(switched, "winmm", "")) == {"d3dcompiler_47": "n"}
    assert swap_proxy_override(installed, "dxgi", "dxgi") == installed  # reinstall: unchanged


def test_optiscaler_journals_backups_before_removing_previous_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    game_dir, payload = tmp_path / "game", tmp_path / "payload"
    game_dir.mkdir()
    payload.mkdir()
    exe = game_dir / "Game.exe"
    exe.write_bytes(b"MZ")
    (payload / "OptiScaler.dll").write_bytes(b"old proxy")
    optiscaler.install_optiscaler_for_game(exe, payload_dir=payload)
    proxy = game_dir / "dxgi.dll"
    manifest = game_dir / optiscaler.OPTISCALER_MANIFEST
    old_manifest = manifest.read_bytes()
    unlink = Path.unlink

    def interrupt_after_unlink(path: Path, missing_ok: bool = False) -> None:
        unlink(path, missing_ok=missing_ok)
        if path == proxy:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", interrupt_after_unlink)
        # A hard crash skips the installer exception handler's file restoration.
        patch.setattr(optiscaler, "_restore_install_files", lambda *_: False)
        with pytest.raises(KeyboardInterrupt):
            optiscaler.install_optiscaler_for_game(exe, payload_dir=payload)

    assert not proxy.exists()
    journal = json.loads(manifest.read_bytes())
    assert journal["complete"] is False
    originals = journal["rollback_originals"]
    assert (game_dir / originals[proxy.name]).read_bytes() == b"old proxy"
    assert (game_dir / originals[manifest.name]).read_bytes() == old_manifest


def test_optiscaler_keeps_original_install_on_reinstall_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    game, payload, prefix = (tmp_path / part for part in ("game", "payload", "prefix"))
    for path in (game, payload, prefix):
        path.mkdir()
    exe = game / "game.exe"
    exe.write_bytes(b"MZ")
    proxy = game / "DXGI.dll"
    proxy.write_bytes(b"original")
    payload_dll = payload / "OptiScaler.dll"
    payload_dll.write_bytes(b"OptiScaler old")
    snapshot = Mock()
    monkeypatch.setattr("home2play.save_sync.snapshot_prefix_state", snapshot)
    with pytest.raises(optiscaler.OptiScalerConflictError):
        optiscaler.install_optiscaler_for_game(exe, payload_dir=payload)
    optiscaler.install_optiscaler_for_game(
        exe, overwrite_existing=True, payload_dir=payload, prefix_dir=prefix, auto_snapshot=False,
    )
    snapshot.assert_not_called()
    assert proxy.read_bytes() == b"OptiScaler old" and not (game / "dxgi.dll").exists()
    state = game / optiscaler.OPTISCALER_MANIFEST
    original_state = state.read_bytes()
    payload_dll.write_bytes(b"OptiScaler new")
    write = optiscaler._write_state_manifest

    def fail_after_copy(new_state: optiscaler.OptiScalerState) -> None:
        if new_state.complete:
            raise OSError("manifest write failed")
        write(new_state)

    monkeypatch.setattr(optiscaler, "_write_state_manifest", fail_after_copy)
    with pytest.raises(OSError, match="manifest write failed"):
        optiscaler.install_optiscaler_for_game(exe, payload_dir=payload)
    assert state.read_bytes() == original_state and proxy.read_bytes() == b"OptiScaler old"
    optiscaler.uninstall_optiscaler_for_game(exe)
    assert proxy.read_bytes() == b"original"


def _make_dummy_pe(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal MZ/PE header so detect_exe_kind recognizes a Windows PE executable
    data = bytearray(0x100)
    data[0:2] = b"MZ"
    data[0x3C:0x40] = (0x80).to_bytes(4, "little")
    data[0x80:0x84] = b"PE\x00\x00"
    data[0x84:0x86] = (0x8664).to_bytes(2, "little")
    path.write_bytes(bytes(data))


def _make_optiscaler_payload(payload_dir: Path) -> None:
    payload_dir.mkdir(parents=True, exist_ok=True)
    (payload_dir / "OptiScaler.dll").write_bytes(b"OPTISCALER_DLL")
    (payload_dir / "OptiScaler.ini").write_text("[Upscalers]\nDx12Upscaler=auto\n", encoding="utf-8")


class TestOptiScalerRegressions(unittest.TestCase):
    def test_optiscaler_moved_folder_uninstall_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload_dir = root / "payload"
            _make_optiscaler_payload(payload_dir)

            old_dir = root / "Downloads" / "MyGame"
            old_exe = old_dir / "MyGame.exe"
            _make_dummy_pe(old_exe)
            (old_dir / "dxgi.dll").write_bytes(b"ORIG_DXGI")

            install_optiscaler_for_game(
                old_exe,
                proxy_dll="dxgi",
                overwrite_existing=True,
                payload_dir=payload_dir,
            )
            self.assertTrue((old_dir / "dxgi.dll.deckinstall.bak").is_file())

            # Simulate moving the game folder to ~/Games/MyGame
            new_dir = root / "Games" / "MyGame"
            new_dir.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_dir), str(new_dir))
            new_exe = new_dir / "MyGame.exe"

            res = uninstall_optiscaler_for_game(new_exe)
            self.assertGreaterEqual(res.removed_count, 2)
            self.assertEqual(res.restored_count, 1)
            self.assertEqual((new_dir / "dxgi.dll").read_bytes(), b"ORIG_DXGI")
            self.assertFalse((new_dir / OPTISCALER_MANIFEST).exists())

            # Manifest path traversal rejection
            outside_file = root / "outside_secret.txt"
            outside_file.write_text("do-not-delete", encoding="utf-8")
            (new_dir / OPTISCALER_MANIFEST).write_text(
                json.dumps(
                    {
                        "proxy_dll": "dxgi",
                        "backend": "auto",
                        "version": "1.0",
                        "installed_files": ["../../outside_secret.txt", str(outside_file)],
                        "backed_up_files": ["../outside_bak.dll"],
                    }
                ),
                encoding="utf-8",
            )
            state = inspect_optiscaler_state(new_exe)
            self.assertIsNotNone(state)
            assert state is not None
            self.assertEqual(state.installed_files, [])
            self.assertEqual(state.backed_up_files, [])
            uninstall_optiscaler_for_game(new_exe)
            self.assertTrue(outside_file.exists())
