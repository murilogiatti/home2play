from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest
import requests

from home2play import runtime_manager as rm
from home2play import ui_workers
from home2play.i18n import tr
from home2play.prefix_program import prefix_program_args, validate_prefix_file
from home2play.ui_runtimes import show_runtime_health


def test_preflight_reports_wrong_format_separately_from_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"\.msp"):
        validate_prefix_file(tmp_path / "wrong.txt")
    for suffix, key in ((".zip", "archive_extract"), (".bin", "installer_part")):
        with pytest.raises(ValueError) as failure:
            validate_prefix_file(tmp_path / ("setup" + suffix))
        assert str(failure.value) == tr("run_exe." + key)
    with pytest.raises(FileNotFoundError):
        validate_prefix_file(tmp_path / "update.exe")
    for extension, flag in (("msi", "/i"), ("msp", "/p")):
        path = tmp_path / f"Windows package.{extension}"
        path.touch()
        validate_prefix_file(path)
        command = prefix_program_args(path)
        assert command[:2] == ["msiexec", flag]
        assert command[-1].endswith(f"\\Windows package.{extension}")


def test_standalone_routes_msp_to_umu_msiexec_in_its_own_prefix(tmp_path: Path) -> None:
    patch = tmp_path / "update.msp"
    patch.touch()
    pfx = tmp_path / "pfx"
    proton = tmp_path / "UMU-Proton"
    runner = tmp_path / "umu-run"
    runner.touch()
    with (
        mock.patch.object(rm, "find_system_umu_run", return_value=runner),
        mock.patch.object(rm.subprocess, "Popen") as spawn,
        mock.patch.object(rm, "drain_stream_lines", return_value=0),
    ):
        assert rm.run_exe_in_prefix(patch, pfx, proton_path=proton, allow_download=False) == 0
        assert spawn.call_args.args[0][:3] == [str(runner), "msiexec", "/p"]
        assert spawn.call_args.kwargs["env"]["WINEPREFIX"] == str(pfx)
        assert spawn.call_args.kwargs["env"]["PROTONPATH"] == str(proton)


def test_worker_protects_busy_prefix_and_does_not_infer_the_return_code(tmp_path: Path) -> None:
    patch = tmp_path / "update.exe"
    patch.touch()
    prefix = tmp_path / "pfx"
    worker = ui_workers.RunExeInPrefixWorker(prefix, patch, capture_details=True)
    failures: list[str] = []
    worker.failed.connect(failures.append)
    with (
        mock.patch.object(ui_workers, "running_game_prefixes", return_value={prefix}),
        mock.patch.object(ui_workers, "run_exe_in_prefix") as execute,
    ):
        worker.run()
        execute.assert_not_called()
    assert failures == [tr("run_exe.steam_prefix_busy")]
    assert not worker.exited_nonzero

    def fail(_exe: Path, _prefix: Path, **kwargs: object) -> int:
        capture = kwargs["on_line"]
        assert callable(capture)
        for i in range(20):
            capture(f"Log {i}")
        capture("Error reported by installer: https://github.com/example?token=secret-example")
        return 2

    with (
        mock.patch.object(ui_workers, "running_game_prefixes", return_value=set()),
        mock.patch.object(ui_workers, "run_exe_in_prefix", side_effect=fail),
    ):
        worker.run()
    assert failures[-1] == tr("run_exe.exit_code", name=patch.name, code=2)
    assert worker.exited_nonzero
    assert len(worker.diagnostic_output.splitlines()) == 12
    assert "secret-example" not in worker.diagnostic_output
    assert "[redacted]" in worker.diagnostic_output


def test_rate_limit_is_not_reported_as_bad_windows_installer(tmp_path: Path) -> None:
    patch = tmp_path / "update.exe"
    patch.touch()
    response = requests.Response()
    response.status_code = 403
    response.headers["X-RateLimit-Remaining"] = "0"
    worker = ui_workers.RunExeInPrefixWorker(tmp_path / "prefix", patch, capture_details=True)
    failures: list[str] = []
    worker.failed.connect(failures.append)
    with (
        mock.patch.object(ui_workers, "running_game_prefixes", return_value=set()),
        mock.patch.object(ui_workers, "run_exe_in_prefix", side_effect=requests.HTTPError(response=response)),
    ):
        worker.run()
    assert failures == [tr("run_exe.runtime_rate_limit")]
    assert not worker.exited_nonzero


def test_innoextract_is_optional_in_runtime_health() -> None:
    win = mock.Mock()
    with mock.patch("home2play.ui_runtimes.apply_runtimes_mode"):
        show_runtime_health(win, {"tools": {"7z": True, "innoextract": False}})
    assert tr("runtimes.inno_optional") in win.lbl_rt_tools.setText.call_args.args[0]
    assert "✗ innoextract" not in win.lbl_rt_tools.setText.call_args.args[0]


def test_prevents_a_second_update_from_using_the_same_prefix_before_startup(tmp_path: Path) -> None:
    patch = tmp_path / "update.exe"
    patch.touch()
    prefix = tmp_path / "pfx"
    workers = [ui_workers.RunExeInPrefixWorker(prefix, patch, capture_details=True) for _ in range(2)]
    failures: list[str] = []
    workers[1].failed.connect(failures.append)
    with (
        mock.patch.object(ui_workers, "running_game_prefixes", return_value=set()),
        mock.patch.object(ui_workers, "run_exe_in_prefix", side_effect=lambda *_a, **_kw: workers[1].run() or 0)
        as runner,
    ):
        workers[0].run()
        runner.assert_called_once()
    assert failures == [tr("run_exe.steam_prefix_busy")]
    assert not workers[0]._active_prefixes
