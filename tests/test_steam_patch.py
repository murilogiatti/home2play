"""Exercise the Steam patch route without a Steam session, network, or real game."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
import vdf

from home2play import runtime_manager, steam_patch, ui_workers
from home2play.i18n import tr
from home2play.steam_patch import SteamPatchTarget, run_steam_patch
from tests.test_ui_lifecycle import _steam_paths


@pytest.fixture
def local_steam(tmp_path: Path) -> tuple[SteamPatchTarget, Path, Path]:
    paths = _steam_paths(tmp_path)
    common = paths.steam_root / "steamapps" / "common"
    proton = common / "Proton 11.0"
    proton.mkdir(parents=True)
    binary = proton / "proton"
    binary.write_text("#!/bin/sh\nexit 0\n")
    binary.chmod(0o755)
    (proton / "toolmanifest.vdf").write_text(vdf.dumps({"manifest": {"require_tool_appid": "4183110"}}, pretty=True))
    runtime = common / "SteamLinuxRuntime_4" / "_v2-entry-point"
    runtime.parent.mkdir()
    runtime.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    runtime.chmod(0o755)
    appid = 3394560001
    target = SteamPatchTarget(paths, appid, tmp_path / "Game" / "game.exe")
    (target.prefix / "drive_c").mkdir(parents=True)
    (target.prefix / "system.reg").write_text("synthetic existing prefix")
    (target.prefix.parent / "config_info").write_text(f"11.0\n{proton}/files/lib\n")
    return target, binary, runtime


@pytest.mark.parametrize("extension", ["exe", "msi", "msp"])
def test_steam_patch_passes_existing_prefix_and_never_selects_umu(
    local_steam: tuple[SteamPatchTarget, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    extension: str,
) -> None:
    target, binary, _runtime = local_steam
    patch = tmp_path / f"local GOG update.{extension}"
    patch.touch()
    report = tmp_path / "invocation.json"
    binary.write_text(
        "#!/usr/bin/env python3\nimport json, os, sys\n"
        f"with open({str(report)!r}, 'w') as f:\n"
        "    json.dump({'args': sys.argv[1:], 'compatdata': os.environ['STEAM_COMPAT_DATA_PATH'], "
        "'game': os.environ['STEAM_COMPAT_INSTALL_PATH'], 'cwd': os.getcwd(), "
        "'wineprefix': os.environ.get('WINEPREFIX')}, f)\n"
    )
    monkeypatch.setenv("WINEPREFIX", str(tmp_path / "wrong-prefix"))
    with mock.patch.object(runtime_manager, "ensure_umu_run", side_effect=AssertionError("network forbidden")):
        assert run_steam_patch(target, patch) == 0

    proof = json.loads(report.read_text())
    assert proof["args"][0] == "runinprefix"
    if extension == "exe":
        assert proof["args"][1:] == [str(patch)]
    else:
        assert proof["args"][1:3] == ["msiexec", "/p" if extension == "msp" else "/i"]
        assert proof["args"][3].startswith("Z:")
        assert proof["args"][3].endswith(patch.name)
    assert proof["compatdata"] == str(target.prefix.parent)
    assert target.game_exe is not None
    assert proof["game"] == str(target.game_exe.parent)
    assert proof["cwd"] == str(patch.parent)
    assert proof["wineprefix"] is None
    assert (target.prefix / "system.reg").read_text() == "synthetic existing prefix"


@pytest.mark.parametrize("blocker", ["prefix_missing", "prefix_busy", "runtime_missing", "proton_missing"])
def test_steam_blocks_without_writing_or_falling_back(
    local_steam: tuple[SteamPatchTarget, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    blocker: str,
) -> None:
    target, binary, runtime = local_steam
    patch = tmp_path / "patch.exe"
    patch.touch()
    if blocker == "prefix_missing":
        (target.prefix / "system.reg").unlink()
    elif blocker == "prefix_busy":
        monkeypatch.setattr(steam_patch, "running_game_prefixes", lambda prefixes: set(prefixes))
    elif blocker == "runtime_missing":
        runtime.unlink()
    else:
        monkeypatch.setattr(steam_patch, "get_compat_tool_map", lambda *_a, **_kw: {target.appid: "not-installed"})
        assert binary.exists()  # an unrelated Proton cannot silently replace the pinned one
    message = tr("run_exe.steam_" + blocker, appid=4183110)
    with mock.patch.object(steam_patch.subprocess, "Popen") as spawn, pytest.raises(RuntimeError) as failure:
        run_steam_patch(target, patch)
    assert str(failure.value) == message
    spawn.assert_not_called()


def test_worker_keeps_the_two_runners_separate(
    local_steam: tuple[SteamPatchTarget, Path, Path], tmp_path: Path,
) -> None:
    target, proton, _runtime = local_steam
    patch = tmp_path / "patch.exe"
    with (
        mock.patch.object(ui_workers, "run_steam_patch", return_value=0) as steam,
        mock.patch.object(ui_workers, "run_exe_in_prefix", return_value=0) as umu,
    ):
        ui_workers.RunExeInPrefixWorker(target.prefix, patch, steam_target=target).run()
        steam.assert_called_once()
        assert steam.call_args.args == (target, patch)
        umu.assert_not_called()
        ui_workers.RunExeInPrefixWorker(target.prefix, patch, proton_dir=proton.parent).run()
        steam.assert_called_once()
        umu.assert_called_once()


def test_configure_steam_never_offers_or_checks_for_umu(
    local_steam: tuple[SteamPatchTarget, Path, Path], tmp_path: Path,
) -> None:
    from home2play.ui_dialogs import prefix_tools_dialogs as dialog

    target, _proton, _runtime = local_steam
    win = mock.Mock(paths=target.paths, _closing_pending=False)
    win._warn_if_win32_prefix.return_value = False
    patch = tmp_path / "GOG patch.exe"
    patch.touch()
    with (
        mock.patch.object(dialog, "_dialog_parent", return_value=None),
        mock.patch.object(dialog, "_pick_file_async") as pick,
        mock.patch.object(dialog, "get_umu_run_path", side_effect=AssertionError("not the UMU mode")),
        mock.patch.object(dialog, "RunExeInPrefixWorker") as worker,
    ):
        dialog.run_exe_in_prefix_dialog(win, "steam", target.appid)
        pick.call_args.args[-1](str(patch))
    assert worker.call_args.args == (target.prefix, patch)
    assert worker.call_args.kwargs["steam_target"].appid == target.appid
    worker.return_value.start.assert_called_once_with()
