"""Repack / Windows installer runner (Fase 2.2): /DIR=, LAA, wine fallback, unarc."""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from requests import Response
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import HTTPError, SSLError

from home2play import extractor, installer_runner, library, runtime_catalog
from home2play.i18n import tr

INNO = b"MZ" + b"\x00" * 64 + b"Inno Setup Setup Data (6.2.0)" + b"\x00" * 64


def _repack(tmp_path: Path) -> Path:
    folder = tmp_path / "Downloads" / "Game [FitGirl Repack]"
    folder.mkdir(parents=True)
    (folder / "setup.exe").write_bytes(INNO)
    (folder / "fg-01.bin").write_bytes(b"a" * 1000)
    (folder / "unarc.dll").write_bytes(b"x")
    return folder / "setup.exe"


class _Runner:
    """Stands in for Popen + the output drain: records the call and simulates the installer."""

    def __init__(self, action: Callable[[list[str], dict[str, str]], None] | None = None,
                 lines: tuple[str, ...] = (), rc: int = 0) -> None:
        self.action = action
        self.lines = lines
        self.rc = rc
        self.cmd: list[str] = []
        self.env: dict[str, str] = {}

    def popen(self, cmd: list[str], **kw: Any) -> mock.Mock:
        self.cmd = cmd
        self.env = dict(kw["env"])
        if self.action is not None:
            self.action(cmd, self.env)
        return mock.Mock()

    def drain(self, _proc: object, _cancel: object, on_line: Callable[[str], None], _msg: str) -> int:
        for line in self.lines:
            on_line(line)
        return self.rc


def _run(runner: _Runner, installer: Path, target: Path, **kw: Any) -> Path:
    def fake_command(
        exe: Path, args: list[str], tmp_pfx: Path, *_a: object, **_kw: object,
    ) -> tuple[list[str], dict[str, str], Path]:
        return ["umu-run", str(exe), *args], {"WINEPREFIX": str(tmp_pfx)}, tmp_pfx

    with (
        mock.patch.object(installer_runner, "_installer_command", side_effect=fake_command),
        mock.patch.object(extractor.subprocess, "Popen", side_effect=runner.popen),
        mock.patch.object(installer_runner, "_drain_stream_lines", side_effect=runner.drain),
    ):
        return extractor.run_windows_installer(installer, target, **kw)


def test_inno_arguments(tmp_path: Path) -> None:
    setup = _repack(tmp_path)
    target = tmp_path / "Lib" / "Games" / "My Game"
    assert extractor.installer_arguments(setup, target) == ["/DIR=D:\\My Game"]
    plain = tmp_path / "nsis.exe"
    plain.write_bytes(b"MZ")
    assert extractor.installer_arguments(plain, target) == []


def test_repack_runs_without_dir_and_installs_into_dir(tmp_path: Path) -> None:
    # unarc fails (-11 "Unable to write data to disk") with /DIR=, so repacks run as they are.
    setup = _repack(tmp_path)
    target = tmp_path / "Lib" / "Games" / "Game"
    logs: list[str] = []

    def installer(_cmd: list[str], env: dict[str, str]) -> None:
        (target / "Game.exe").write_bytes(b"MZ")  # the user picked the suggested folder
        (Path(env["WINEPREFIX"]) / "drive_c").mkdir(parents=True, exist_ok=True)

    runner = _Runner(installer)
    with mock.patch.object(installer_runner, "check_disk_space") as space:
        out = _run(runner, setup, target, repack=True, on_log=logs.append)

    assert out == target and (target / "Game.exe").is_file()
    assert not any(a.startswith("/DIR=") for a in runner.cmd)
    assert runner.env["WINE_LARGE_ADDRESS_AWARE"] == "0"
    assert "WINEDEBUG" not in runner.env
    assert space.call_args.args[1] >= 2 * (1000 + len(INNO) + 1)
    assert not (target / ".deckinstall_installer_pfx").exists()
    assert not list(target.parent.glob("deckinstall_pfx_*"))  # throwaway prefix is gone


def test_repack_that_ignores_dir_is_moved_out_of_drive_c(tmp_path: Path) -> None:
    setup = _repack(tmp_path)
    target = tmp_path / "Lib" / "Games" / "Game"

    def installer(_cmd: list[str], env: dict[str, str]) -> None:
        game = Path(env["WINEPREFIX"]) / "drive_c" / "Games" / "Game"
        game.mkdir(parents=True)
        (game / "Game.exe").write_bytes(b"MZ")

    out = _run(_Runner(installer), setup, target, repack=True)
    assert out == target  # C:\Games\Game should not produce Game/Game
    assert (out / "Game.exe").is_file()


def test_repack_installed_in_another_folder_is_moved_into_target(tmp_path: Path) -> None:
    # The user picked X:\Games\<Game> in the installer instead of the library folder.
    setup = _repack(tmp_path)
    home_games = tmp_path / "home" / "Games"
    home_games.mkdir(parents=True)
    (home_games / "Old Game").mkdir()  # existed before: never touched
    (home_games / "Old Game" / "Old.exe").write_bytes(b"MZ")
    target = tmp_path / "Lib" / "Games" / "Game"
    logs: list[str] = []

    def installer(_cmd: list[str], _env: dict[str, str]) -> None:
        picked = home_games / "The Game"
        (picked / "Data").mkdir(parents=True)
        (picked / "Game.exe").write_bytes(b"MZ")
        (picked / "Data" / "a.pak").write_bytes(b"x")

    with mock.patch.object(installer_runner, "_installed_elsewhere_roots", return_value=[target.parent, home_games]):
        out = _run(_Runner(installer), setup, target, repack=True, on_log=logs.append)

    assert out == target and (target / "Game.exe").is_file() and (target / "Data" / "a.pak").is_file()
    assert not (home_games / "The Game").exists()
    assert (home_games / "Old Game" / "Old.exe").is_file()
    assert any("moving it to" in line for line in logs)


def test_repack_with_two_new_folders_is_not_guessed(tmp_path: Path) -> None:
    setup = _repack(tmp_path)
    home_games = tmp_path / "home" / "Games"
    home_games.mkdir(parents=True)
    target = tmp_path / "Lib" / "Games" / "Game"

    def installer(_cmd: list[str], _env: dict[str, str]) -> None:
        for name in ("A", "B"):
            (home_games / name).mkdir()
            (home_games / name / f"{name}.exe").write_bytes(b"MZ")

    with (
        mock.patch.object(installer_runner, "_installed_elsewhere_roots", return_value=[target.parent, home_games]),
        pytest.raises(RuntimeError, match="No files were installed"),
    ):
        _run(_Runner(installer), setup, target, repack=True)
    assert (home_games / "A").is_dir() and (home_games / "B").is_dir()


def test_unarc_failure_has_its_own_error(tmp_path: Path) -> None:
    setup = _repack(tmp_path)
    runner = _Runner(lines=("ISDone.dll: An error occurred when unpacking!", "Unarc.dll returned an error code: -11"), rc=1)
    with pytest.raises(extractor.UnarcError) as err:
        _run(runner, setup, tmp_path / "Lib" / "Games" / "Game", repack=True)
    assert err.value.code == "-11"


def test_repack_exit_preserves_proton_diagnostic_without_assuming_unarc(tmp_path: Path) -> None:
    setup = _repack(tmp_path)
    line = "Proton: Error while copying to " + "long/path/" * 20 + "file.dll: Permission denied"
    oversized = "Proton: " + "x" * 5000 + "Permission denied"
    log: list[str] = []
    runner = _Runner(lines=(line, oversized), rc=3)
    with pytest.raises(RuntimeError) as err:
        _run(runner, setup, tmp_path / "Lib" / "Games" / "Game", repack=True, on_log=log.append)
    assert not isinstance(err.value, extractor.UnarcError)
    assert str(err.value) == tr("install.process_exit", code=3)
    assert line in log
    assert oversized[:2048] + " … " + oversized[-2048:] in log


def test_plain_installer_keeps_prefix_and_plain_error(tmp_path: Path) -> None:
    setup = tmp_path / "Downloads" / "install.exe"
    setup.parent.mkdir(parents=True)
    setup.write_bytes(b"MZ")
    target = tmp_path / "Lib" / "Games" / "Game"

    def installer(_cmd: list[str], env: dict[str, str]) -> None:
        (Path(env["WINEPREFIX"]) / "drive_c" / "windows").mkdir(parents=True)
        (target / "Game.exe").write_bytes(b"MZ")

    _run(_Runner(installer), setup, target)
    assert (target / ".deckinstall_installer_pfx" / "drive_c").is_dir()
    with pytest.raises(RuntimeError) as err:
        _run(_Runner(rc=2), setup, tmp_path / "Lib" / "Games" / "Other")
    assert not isinstance(err.value, extractor.UnarcError)


@pytest.mark.parametrize("missing_component", ["ensure_umu_run", "ensure_umu_proton"])
def test_system_wine_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_component: str,
) -> None:
    setup = _repack(tmp_path)
    manager = extractor.runtime_manager
    monkeypatch.setattr(installer_runner, "find_steam_root", lambda: None)
    monkeypatch.setattr(manager, "ensure_umu_run", lambda: tmp_path / "umu-run")
    monkeypatch.setattr(manager, "list_umu_proton_dirs", lambda **_: [])
    monkeypatch.setattr(manager, missing_component, mock.Mock(side_effect=RequestsConnectionError("offline")))
    monkeypatch.setattr(extractor.shutil, "which", lambda _: "/usr/bin/wine")
    cmd, env, pfx = extractor._installer_command(setup, ["/DIR=Z:\\x"], tmp_path / "pfx", None, None)
    assert cmd == ["/usr/bin/wine", str(setup), "/DIR=Z:\\x"]
    assert env["WINEPREFIX"] == str(tmp_path / "pfx") and pfx == tmp_path / "pfx"

    monkeypatch.setattr(extractor.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError) as err:
        extractor._installer_command(setup, [], tmp_path / "pfx", None, None)
    assert str(err.value) == tr("install.umu_offline")


@pytest.mark.parametrize("failure", [
    RuntimeError("SHA-256 mismatch"),
    PermissionError("Cannot write runtime"),
    SSLError("Certificate verification failed"),
    RequestsConnectionError("offline while trying to repair installed Proton"),
    None,
])
def test_installer_runtime_failure_never_uses_system_wine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception | None,
) -> None:
    setup = _repack(tmp_path)
    monkeypatch.setattr(installer_runner, "find_steam_root", lambda: None)
    manager = extractor.runtime_manager
    monkeypatch.setattr(manager, "ensure_umu_run", lambda: tmp_path / "umu-run")
    monkeypatch.setattr(manager, "ensure_umu_proton", mock.Mock(return_value=tmp_path / "proton", side_effect=failure))
    monkeypatch.setattr(manager, "list_umu_proton_dirs", lambda **_: [tmp_path / "proton"])
    monkeypatch.setattr(manager, "validate_steamrt4_integrity", lambda: False)
    wine = mock.Mock(return_value="/usr/bin/wine")
    monkeypatch.setattr(extractor.shutil, "which", wine)

    with pytest.raises(RuntimeError) as err:
        extractor._installer_command(setup, [], tmp_path / "pfx", None, None)

    assert str(err.value) == tr("install.umu_verification_failed")
    if failure is not None:
        assert err.value.__cause__ is failure
    wine.assert_not_called()


def test_installer_corrupt_proton_without_binary_blocks_wine_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _repack(tmp_path)
    manager = extractor.runtime_manager
    corrupt = tmp_path / "compatibilitytools.d" / "UMU-Proton-11.0-2e"
    corrupt.mkdir(parents=True)
    monkeypatch.setattr(installer_runner, "find_steam_root", lambda: None)
    monkeypatch.setattr(runtime_catalog, "_all_compat_tool_dirs", lambda: [corrupt.parent])
    monkeypatch.setattr(manager, "ensure_umu_run", lambda: tmp_path / "umu-run")
    fetch_mock = mock.Mock(side_effect=RequestsConnectionError("offline"))
    monkeypatch.setattr(runtime_catalog, "_fetch_latest_umu_proton_release", fetch_mock)
    wine = mock.Mock(return_value="/usr/bin/wine")
    monkeypatch.setattr(extractor.shutil, "which", wine)

    with pytest.raises(RuntimeError) as err:
        extractor._installer_command(setup, [], tmp_path / "pfx", None, None)

    assert str(err.value) == tr("install.umu_verification_failed")
    fetch_mock.assert_called_once()
    wine.assert_not_called()


def test_installer_reports_removed_corrupt_steamrt4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = _repack(tmp_path)
    manager = extractor.runtime_manager
    runtime = tmp_path / "steamrt4"
    runtime.mkdir()
    monkeypatch.setattr(installer_runner, "find_steam_root", lambda: None)
    monkeypatch.setattr(manager, "ensure_umu_run", lambda: tmp_path / "umu-run")
    monkeypatch.setattr(manager, "ensure_umu_proton", lambda: tmp_path / "proton")
    monkeypatch.setattr(runtime_catalog, "get_steamrt4_dir", lambda: runtime)

    with pytest.raises(RuntimeError) as err:
        extractor._installer_command(setup, [], tmp_path / "pfx", None, None)

    assert str(err.value) == tr("install.steamrt4_removed")
    assert not runtime.exists()


@pytest.mark.parametrize("status", [403, 429, 503])
def test_installer_reports_http_download_error_without_umu(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, status: int,
) -> None:
    setup = _repack(tmp_path)
    manager = extractor.runtime_manager
    response = Response()
    response.status_code = status
    monkeypatch.setattr(installer_runner, "find_steam_root", lambda: None)
    monkeypatch.setattr(runtime_catalog, "_all_compat_tool_dirs", lambda: [tmp_path / "empty"])
    monkeypatch.setattr(manager, "ensure_umu_run", mock.Mock(side_effect=HTTPError(response=response)))
    wine = mock.Mock(return_value="/usr/bin/wine")
    monkeypatch.setattr(extractor.shutil, "which", wine)

    with pytest.raises(RuntimeError) as err:
        extractor._installer_command(setup, [], tmp_path / "pfx", None, None)

    assert str(err.value) == tr("install.umu_download_failed")
    wine.assert_not_called()


def test_installer_prefix_never_on_exfat(tmp_path: Path) -> None:
    target = tmp_path / "SD" / "DeckInstall" / "Games" / "Game"
    with mock.patch.object(library, "fs_type_of", return_value="exfat"):
        parent = extractor._installer_prefix_parent(target)
    assert parent == library.internal_library_root() / "Prefixes"
    with mock.patch.object(library, "fs_type_of", return_value="ext4"):
        assert extractor._installer_prefix_parent(target) == target.parent


def test_worker_reports_unarc_without_md5(tmp_path: Path) -> None:
    from home2play import ui_workers

    setup = _repack(tmp_path)
    failures: list[str] = []
    worker = ui_workers.ExtractWorker(setup, tmp_path / "Lib" / "Games", "Game")
    worker.failed.connect(failures.append)
    with mock.patch.object(ui_workers, "run_windows_installer", side_effect=extractor.UnarcError("-7")) as run:
        worker.run()
    assert run.call_args.kwargs["repack"] is True
    assert failures and "-7" in failures[0] and "unarc.dll" in failures[0]
    assert "MD5" not in failures[0]


@pytest.mark.parametrize("sibling", [False, True])
def test_repack_games_wrapper_preserves_siblings(tmp_path: Path, sibling: bool) -> None:
    setup = _repack(tmp_path)
    target = tmp_path / "Lib" / "Games" / "My Game"

    def installer(_cmd: list[str], env: dict[str, str]) -> None:
        stage = (Path(env["WINEPREFIX"]) / "dosdevices" / "d:").resolve()
        game = stage / "Games" / target.name
        (game / "Data").mkdir(parents=True)
        (game / "Game.exe").write_bytes(b"MZ")
        (game / "Data" / "pack").write_bytes(b"data")
        os.utime(game, (1, 1))  # some installers restore the original folder timestamp
        if sibling:
            (game.parent / "shared.dat").write_bytes(b"keep")

    out = _run(_Runner(installer), setup, target, repack=True)
    assert out == target
    root = target / target.name if sibling else target
    assert (root / "Game.exe").is_file()
    assert (root / "Data" / "pack").read_bytes() == b"data"
    if sibling:
        assert (target / "shared.dat").read_bytes() == b"keep"


def test_installer_trace_private_and_separate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    setup = _repack(tmp_path)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    logs: list[str] = []
    trace = "0001:trace:process:NtCreateUserProcess setup.exe"
    runner = _Runner(lines=(trace, "Proton: failure"), rc=3)
    with pytest.raises(RuntimeError, match="3"):
        _run(runner, setup, tmp_path / "Games" / "Game", debug=True, on_log=logs.append)
    assert "+process" in runner.env["WINEDEBUG"]
    assert trace not in logs and "Proton: failure" in logs
    log, = (tmp_path / "data").rglob("installer-*.log")
    assert log.stat().st_mode & 0o777 == 0o600
    assert trace in log.read_text() and "END rc=3" in log.read_text()


def test_trace_reserves_space_for_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    with extractor._installer_trace(True, {}, None) as record:
        assert record is not None
        for _ in range(1030):
            record("x" * 16384)
        record("END rc=9", final=True)
    log, = tmp_path.rglob("installer-*.log")
    assert log.stat().st_size <= 16 * 1024 * 1024
    with log.open("rb") as stream:
        stream.seek(-120, 2)
        tail = stream.read()
    assert b"[trace truncated]" in tail and tail.endswith(b"END rc=9\n")


def test_unavailable_trace_does_not_prevent_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    (tmp_path / "home2play").touch()
    logs: list[str] = []
    env: dict[str, str] = {}
    with extractor._installer_trace(True, env, logs.append) as record:
        assert record is None
    assert "WINEDEBUG" not in env and logs == [tr("install.debug_unavailable")]


def test_unarc_success_is_not_a_failure(tmp_path: Path) -> None:
    target = tmp_path / "Games" / "Game"

    def installer(_cmd: list[str], _env: dict[str, str]) -> None:
        (target / "Game.exe").write_bytes(b"MZ")

    runner = _Runner(installer, lines=("Unarc.dll returned 0", "Unarc.dll returned an error code: 0"))
    assert _run(runner, _repack(tmp_path), target, repack=True) == target
