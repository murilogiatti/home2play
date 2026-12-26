"""Tests for home2play.ui_workers."""

from __future__ import annotations

from pathlib import Path
from unittest import mock

import pytest

from home2play import library, proton_policy, standalone, standalone_launch, ui_workers, ui_workers_maint
from home2play import runtime_manager as rm

PE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40


def _home_p4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    return h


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


def test_archive_installer_uses_a_folder_separate_from_the_extracted_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "RPG" / "setup.exe"
    source.parent.mkdir()
    source.write_bytes(b"MZ")
    (tmp_path / "RPG (2)").mkdir()
    destinations = []

    def install(_installer, destination, **_kwargs):
        destinations.append(destination)
        return destination

    monkeypatch.setattr(ui_workers, "run_windows_installer", install)
    ui_workers.ExtractWorker(source, tmp_path, "RPG").run()
    assert destinations == [tmp_path / "RPG (3)"]
    assert source.read_bytes() == b"MZ"


def test_standalone_install_worker_steam_only_skips_downloads_and_keeps_default_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_p4(tmp_path, monkeypatch)
    src = tmp_path / "Downloads" / "SteamOnlyGame"
    src.mkdir(parents=True)
    exe = src / "Game.exe"
    exe.write_bytes(PE)

    done_games: list[standalone.StandaloneGame] = []
    worker = ui_workers.StandaloneInstallWorker(
        app_name="SteamOnlyGame",
        exe_path=exe,
        steam_appid=None,
        create_menu_shortcut=False,
        create_desktop_shortcut=False,
        game_dir=src,
        prepare_standalone_runtime=False,
    )
    worker.finished_ok.connect(lambda g, _b: done_games.append(g))
    with (
        mock.patch.object(ui_workers, "ensure_umu_run") as m_umu,
        mock.patch.object(ui_workers, "ensure_umu_proton") as m_ge,
        mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None),
    ):
        worker.run()
        m_umu.assert_not_called()
        m_ge.assert_not_called()
    assert len(done_games) == 1
    assert done_games[0].proton_name == ""
    assert proton_policy.is_default(done_games[0])


def test_runtime_update_isolates_optiscaler_and_maint_health_counts_external_libs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_p4(tmp_path, monkeypatch)
    umu_dir = rm.get_umu_dir()
    umu_dir.mkdir(parents=True)
    (umu_dir / "umu-run").write_bytes(b"U" * 100)
    umu = _make_tool_p4("UMU-Proton-11.0-2")
    opti = rm.get_optiscaler_dir()
    opti.mkdir(parents=True)
    (opti / "OptiScaler.dll").write_bytes(b"D" * 50)
    mh = rm.get_mangohud_dir()
    (mh / "lib64").mkdir(parents=True)
    (mh / "lib64" / "libMangoHud.so").write_bytes(b"M" * 40)

    ext_lib = library.ensure_library(tmp_path / "sd" / "DeckInstall", internal=False)
    pfx = ext_lib.prefixes_dir / "uid-ext"
    pfx.mkdir(parents=True)
    (pfx / "save.bin").write_bytes(b"S" * 1234)

    # RuntimeUpdateWorker finishes cleanly even if ensure_optiscaler raises.
    worker = ui_workers.RuntimeUpdateWorker(paths=None)
    done_msgs: list[str] = []
    worker.finished_ok.connect(lambda m, _w: done_msgs.append(m))
    with (
        mock.patch.object(
            ui_workers,
            "check_runtime_updates",
            return_value={
                "umu": {"installed": "0.1", "latest": "0.1", "update_available": False, "installed_path": str(umu_dir / "umu-run")},
                "umu_proton": {"installed": umu.name, "latest": umu.name, "update_available": False, "installed_path": str(umu)},
            },
        ),
        mock.patch.object(ui_workers, "ensure_optiscaler", side_effect=RuntimeError("opti github 503")),
        mock.patch.object(rm, "ensure_umu_database", return_value=None),
        mock.patch.object(ui_workers.RuntimeUpdateWorker, "_update_mangohud", return_value="MangoHud v0.8.4"),
        mock.patch.object(ui_workers, "check_ubuntu_bwrap_userns", return_value=""),
    ):
        worker.run()
    assert len(done_msgs) == 1
    assert "opti github 503" in done_msgs[0]

    # MaintHealthWorker counts external library Prefixes and non-duplicated runtime folders.
    results: list[dict] = []
    hw = ui_workers_maint.MaintHealthWorker(1, None, 0, find_steam_root_fn=lambda: None)
    hw.ready.connect(lambda _req, data: results.append(data))
    hw.run()
    assert results and results[0]["prefixes_bytes"] >= 1234
    assert results[0]["runtimes_bytes"] >= 190
