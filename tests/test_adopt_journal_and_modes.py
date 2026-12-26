"""Regression tests for adopt crash journal, mode_switch shared compatdata guard, and atomic fallback."""
from __future__ import annotations

import errno
import json
from pathlib import Path
from unittest import mock

import pytest

from home2play import adopt, adopt_exec, external_actions, manifest, mode_switch, standalone, steam_paths


def _make_adoption_plan(tmp_path: Path) -> tuple[adopt.AdoptionPlan, Path, Path]:
    lib_root = tmp_path / "DeckInstall"
    lib_root.mkdir()
    src_game = tmp_path / "loose" / "MyGame"
    src_game.mkdir(parents=True)
    exe = src_game / "game.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 64)

    cand = adopt.AdoptionCandidate(
        kind="folder",
        name="MyGame",
        exe=exe,
        game_dir=src_game,
        prefix_dir=None,
    )
    opts = adopt.AdoptOptions(
        move_game=True,
        move_prefix=False,
        create_menu_shortcut=False,
        create_desktop_shortcut=False,
    )
    plan = adopt.plan_adoption(cand, library_root=lib_root, options=opts)
    return plan, src_game, plan.game_dir


def test_adopt_journal_enospc_aborts_before_moving(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    plan, src_game, dst_game = _make_adoption_plan(tmp_path)

    with mock.patch("home2play.fsutil.atomic_write_text", side_effect=OSError(errno.ENOSPC, "No space left")):
        with pytest.raises(adopt.AdoptionError, match="adoption journal"):
            adopt.adopt(plan)

    assert src_game.is_dir()
    assert not dst_game.exists()


def test_adopt_journal_survives_hard_interrupt_and_reports(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    plan, src_game, dst_game = _make_adoption_plan(tmp_path)

    def crash_after_move(src: Path, dst: Path) -> None:
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        raise SystemExit(137)

    with mock.patch.object(adopt_exec, "_move_tree", side_effect=crash_after_move):
        with pytest.raises(SystemExit):
            adopt.adopt(plan)

    found = adopt.interrupted_adoptions()
    assert len(found) == 1
    assert found[0].name == "MyGame"
    assert found[0].game_dir == dst_game
    assert dst_game.is_dir()
    assert found[0].journal.is_file()


def test_adopt_interrupted_reconciles_nothing_moved_all_done_and_unmounted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    jdir = tmp_path / "state" / "home2play" / "adoptions"
    jdir.mkdir(parents=True)

    # 1. Nothing moved (target mounted) -> journal auto-cleaned
    lib1 = tmp_path / "lib1"
    lib1.mkdir()
    src1 = tmp_path / "src1"
    src1.mkdir()
    j1 = jdir / "j1.json"
    j1.write_text(json.dumps({
        "name": "G1", "uid": "u1", "library_root": str(lib1),
        "game_dir": str(lib1 / "Games" / "G1"), "step": "started",
        "moves": [{"what": "game", "src": str(src1), "dst": str(lib1 / "Games" / "G1")}],
    }))

    # 2. Target unmounted -> journal MUST be kept
    unmounted = tmp_path / "unmounted_sd" / "DeckInstall"
    src2 = tmp_path / "src2"
    src2.mkdir()
    j2 = jdir / "j2.json"
    j2.write_text(json.dumps({
        "name": "G2", "uid": "u2", "library_root": str(unmounted),
        "game_dir": str(unmounted / "Games" / "G2"), "step": "move_game",
        "moves": [{"what": "game", "src": str(src2), "dst": str(unmounted / "Games" / "G2")}],
    }))

    # 3. All done (v2 manifest with matching uid and src gone) -> journal auto-cleaned
    lib3 = tmp_path / "lib3"
    g3 = lib3 / "Games" / "G3"
    g3.mkdir(parents=True)
    (g3 / "game.exe").write_bytes(b"MZ")
    (g3 / manifest.MANIFEST_V2).write_text(json.dumps({
        "schema": 2, "id": "u3", "name": "G3",
        "game": {"dir": "Games/G3", "exe": "game.exe"},
        "prefix": {"path": "Prefixes/G3"},
    }))
    j3 = jdir / "j3.json"
    j3.write_text(json.dumps({
        "name": "G3", "uid": "u3", "library_root": str(lib3),
        "game_dir": str(g3), "step": "launcher",
        "moves": [{"what": "game", "src": str(tmp_path / "gone_src3"), "dst": str(g3)}],
    }))

    found = adopt.interrupted_adoptions()
    assert [f.name for f in found] == ["G2"]
    assert not j1.exists()
    assert j2.exists()
    assert not j3.exists()


def test_switch_to_standalone_preserves_shared_compatdata_when_shortcut_already_removed(tmp_path: Path) -> None:
    gdir = tmp_path / "Games" / "G"
    pdir = tmp_path / "Prefixes" / "G"
    gdir.mkdir(parents=True)
    pdir.mkdir(parents=True)
    exe = gdir / "game.exe"
    exe.write_bytes(b"MZ")
    compat_link = tmp_path / "steam" / "compatdata" / "424242"
    compat_link.parent.mkdir(parents=True)
    compat_link.symlink_to(pdir)

    game = standalone.StandaloneGame(
        name="G",
        game_dir=gdir,
        exe_path=exe,
        prefix_dir=pdir,
        proton_name="UMU-Proton-11.0-2e",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=gdir / "launch.sh",
        desktop_file=None,
        uid="uid-ms-1",
        schema=2,
        meta={
            "mode": "steam",
            "steam": {"shortcut_appid": 424242, "compatdata_link": str(compat_link)},
        },
    )
    paths = steam_paths.SteamPaths(
        steam_root=tmp_path / "steam",
        user_id="1",
        userdata_dir=tmp_path / "steam" / "userdata" / "1",
        shortcuts_vdf=tmp_path / "steam" / "shortcuts.vdf",
        config_vdf=tmp_path / "steam" / "config.vdf",
        compatdata_dir=tmp_path / "steam" / "compatdata",
        grid_dir=tmp_path / "steam" / "grid",
    )
    # Current account has no shortcuts.vdf (e.g. shortcut already removed), but another account owns 424242
    with (
        mock.patch.object(mode_switch, "_other_steam_user_has_shortcut", return_value=True) as m_other,
        mock.patch.object(mode_switch, "_write_manifest"),
    ):
        mode_switch.switch_to_standalone(paths, game, menu=False, desktop=False)
    m_other.assert_called_once_with(paths, 424242)
    assert compat_link.is_symlink()


def test_external_actions_fallback_uses_atomic_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fallback = tmp_path / "external_launch_presets.json"
    monkeypatch.setattr(external_actions, "_PRESETS_FALLBACK_FILE", fallback)
    ext = external_actions.ExternalLauncherGame(
        source="lutris", name="Test", game_dir=tmp_path, exe_path=tmp_path / "game.exe", prefix_dir=None, runner="wine",
    )
    with mock.patch.dict("sys.modules", {"PySide6.QtCore": None}):
        external_actions.save_external_launch_presets(ext, "MANGOHUD=1 %command%")
        assert external_actions.load_external_launch_presets(ext) == "MANGOHUD=1 %command%"
