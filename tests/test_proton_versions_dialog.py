"""Batch Proton selection for DeckInstall games and Steam shortcuts."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
import vdf
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from home2play import library, proton_policy, runtime_manager, standalone, standalone_launch, steam_compat, steam_vdf
from home2play import runtime_manager as rm
from home2play.manifest import MANIFEST_V2
from home2play.standalone import StandaloneGame
from home2play.steam_paths import SteamPaths
from home2play.steam_vdf import ShortcutEntry
from home2play.ui_cards import PlainMessageBox
from home2play.ui_dialogs import proton_bulk_dialog
from home2play.ui_dialogs import proton_bulk_dialog as pbd

PE = b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00"


def _tool(name: str) -> None:
    tool = runtime_manager.get_compat_tools_dir() / name
    tool.mkdir(parents=True)
    (tool / "proton").write_text("#!/bin/sh\n", encoding="utf-8")


def _install(tmp_path: Path, name: str) -> standalone.StandaloneGame:
    src = tmp_path / name
    src.mkdir()
    (src / "Game.exe").write_bytes(PE)
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        return standalone.install_standalone_game(name, src / "Game.exe", src)


def _shortcut(appid: int, name: str, exe: str) -> ShortcutEntry:
    return ShortcutEntry("0", appid, name, f'"{exe}"', '"/x"', "", "")


def test_rows_mark_default_games_newest_and_pinned_ones_outdated(tmp_path: Path) -> None:
    _tool("UMU-Proton-11.0-1")
    _tool("UMU-Proton-11.0-2")
    alpha = _install(tmp_path, "Alpha")
    beta = _install(tmp_path, "Beta")
    proton_policy.set_game_proton(beta.game_dir, "UMU-Proton-11.0-1")
    rows, newest = pbd.collect_rows(None)
    assert newest == "UMU-Proton-11.0-2"
    by_name = {r.name: r for r in rows}
    assert by_name["Alpha"].newest and by_name["Alpha"].current == "UMU-Proton-11.0-2"
    assert not by_name["Beta"].newest and by_name["Beta"].current == "UMU-Proton-11.0-1"
    assert by_name["Alpha"].game_dir == alpha.game_dir


def test_steam_shortcuts_owned_by_a_game_are_not_listed_twice(tmp_path: Path) -> None:
    _tool("UMU-Proton-11.0-2")
    game = _install(tmp_path, "Alpha")
    paths = mock.Mock()
    shortcuts = [
        _shortcut(0x80000001, "Alpha", str(game.exe_path)),  # the DeckInstall game itself
        _shortcut(0x80000002, "Other", "/games/other/Other.exe"),
        _shortcut(0x80000003, "Native", "/games/native/run.sh"),  # no Proton
    ]
    compat = {0x80000001: "proton_11", 0x80000002: "proton_9", 0x80000099: "GE-Proton9-1"}
    with (
        mock.patch.object(pbd, "load_shortcuts", return_value=shortcuts),
        mock.patch.object(pbd, "get_compat_tool_map", return_value=compat),
    ):
        rows, _ = pbd.collect_rows(paths)
    assert [(r.name, r.source, r.current) for r in rows] == [
        ("Alpha", "shortcut", "proton_11"),
    ]
    assert rows[0].steam_tools == ((0x80000001, "proton_11"),) and not rows[0].newest
    assert rows[0].game_dir == game.game_dir


def test_update_downloads_a_newer_ge_proton_and_moves_default_games(tmp_path: Path) -> None:
    _tool("UMU-Proton-11.0-1")
    _install(tmp_path, "Alpha")

    def _download(force_update: bool = False, progress_cb=None) -> Path:  # noqa: ANN001
        _tool("UMU-Proton-11.0-2")
        return runtime_manager.get_compat_tools_dir() / "UMU-Proton-11.0-2"

    info = {"umu_proton": {"installed": "UMU-Proton-11.0-1", "latest": "UMU-Proton-11.0-2", "update_available": True}}
    with (
        mock.patch.object(pbd, "check_runtime_updates", return_value=info),
        mock.patch.object(pbd, "ensure_umu_proton", side_effect=_download) as dl,
        mock.patch.object(pbd, "retarget_default_games", return_value=1) as retarget,
    ):
        assert pbd.ensure_newest_default_proton() == "UMU-Proton-11.0-2"
    assert dl.call_args.kwargs["force_update"] is True
    retarget.assert_called_once_with("UMU-Proton-11.0-1")


def test_up_to_date_ge_proton_is_not_downloaded(tmp_path: Path) -> None:
    _tool("UMU-Proton-11.0-2")
    info = {"umu_proton": {"installed": "UMU-Proton-11.0-2", "latest": "UMU-Proton-11.0-2", "update_available": False}}
    with (
        mock.patch.object(pbd, "check_runtime_updates", return_value=info),
        mock.patch.object(pbd, "ensure_umu_proton") as dl,
    ):
        assert pbd.ensure_newest_default_proton() == "UMU-Proton-11.0-2"
    dl.assert_not_called()


def test_managed_windows_shortcut_pointing_to_launch_script_is_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    game_dir = tmp_path / "Game"
    game = StandaloneGame(
        "Game", game_dir, game_dir / "game.exe", tmp_path / "prefix", "GE-Proton11",
        None, "", "", game_dir / "launch.sh", tmp_path / "game.desktop",
    )
    appid = 0x80000001
    shortcut = ShortcutEntry("0", appid, game.name, f'"{game.launch_script}"', str(game_dir), "", "")
    other = ShortcutEntry("1", appid + 1, "Linux", str(tmp_path / "linux.sh"), str(tmp_path), "", "")
    paths = SteamPaths(tmp_path, "123", tmp_path, tmp_path / "shortcuts.vdf", tmp_path / "grid",
                       tmp_path / "config.vdf", tmp_path / "compatdata")
    monkeypatch.setattr(proton_bulk_dialog, "list_standalone_games", lambda: [game])
    monkeypatch.setattr(proton_bulk_dialog, "load_shortcuts", lambda _: [shortcut, other])
    monkeypatch.setattr(proton_bulk_dialog, "get_compat_tool_map", lambda _: {appid: "GE-Proton11"})
    monkeypatch.setattr(proton_bulk_dialog, "newest_default_proton", lambda: None)

    rows, _ = proton_bulk_dialog.collect_rows(paths)

    assert [(row.source, row.game_dir, row.steam_tools) for row in rows] == [
        ("shortcut", game_dir, ((appid, "GE-Proton11"),))
    ]


def test_bulk_proton_ge_alone_does_not_count_as_official(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ge = tmp_path / "compatibilitytools.d" / "GE-Proton11"
    ge.mkdir(parents=True)
    (ge / "proton").touch()
    monkeypatch.setattr(proton_bulk_dialog, "find_steam_root", lambda: tmp_path)
    monkeypatch.setattr(proton_bulk_dialog, "list_installed_compat_tools", lambda: [])
    installed = [("GE-Proton11", "GE-Proton11")]
    monkeypatch.setattr(proton_bulk_dialog, "list_installed_protons", lambda _: installed)

    _, _, official = proton_bulk_dialog.collect_target_options(None, ge.name)
    assert not official

    builtin = tmp_path / "steamapps" / "common" / "Proton 9.0"
    builtin.mkdir(parents=True)
    (builtin / "proton").touch()
    installed.append(("proton_9", "Proton 9.0"))
    options, _, official = proton_bulk_dialog.collect_target_options(None, ge.name)
    assert official
    assert ("proton_9", "Proton 9.0") in options


def _home_p4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    return h


def _steam_paths_p4(root: Path) -> SteamPaths:
    user = root / "userdata" / "1"
    (user / "config" / "grid").mkdir(parents=True, exist_ok=True)
    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "steamapps" / "compatdata").mkdir(parents=True, exist_ok=True)
    sv = user / "config" / "shortcuts.vdf"
    sv.write_bytes(vdf.binary_dumps({"shortcuts": {}}))
    cfg = root / "config" / "config.vdf"
    cfg.write_text('"InstallConfigStore"\n{\n}\n', encoding="utf-8")
    return SteamPaths(
        steam_root=root,
        user_id="1",
        userdata_dir=user,
        shortcuts_vdf=sv,
        grid_dir=user / "config" / "grid",
        config_vdf=cfg,
        compatdata_dir=root / "steamapps" / "compatdata",
    )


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


def test_bulk_proton_steamos_defaults_no_download_confirm_and_single_row_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_p4(tmp_path, monkeypatch)
    app = QApplication.instance() or QApplication([])
    paths = _steam_paths_p4(tmp_path / "steam")
    official = paths.steam_root / "steamapps" / "common" / "Proton - Experimental"
    official.mkdir(parents=True)
    (official / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

    game_a = _install_game_p4(tmp_path, "Alpha", proton_name="")
    game_b = _install_game_p4(tmp_path, "Beta", proton_name="")
    appid_a = 3100000001
    paths.shortcuts_vdf.write_bytes(
        vdf.binary_dumps(
            {
                "shortcuts": {
                    "0": {
                        "appid": appid_a - (1 << 32),
                        "AppName": game_a.name,
                        "Exe": f'"{game_a.exe_path}"',
                        "StartDir": f'"{game_a.exe_path.parent}"',
                        "LaunchOptions": "",
                    }
                }
            }
        )
    )
    steam_compat.bulk_migrate_compat_tool(paths.config_vdf, [appid_a], "proton_9")

    class _FakeWin:
        def __init__(self) -> None:
            self.paths = paths
            self._steam_root_found = True
            self._closing_pending = False
            self.status_label = SimpleNamespace(setText=lambda _t: None)
            self._workers: list[object] = []

        def _track_worker(self, w: object) -> None:
            self._workers.append(w)

        def _refresh_shortcuts(self) -> None:
            pass

        def should_queue_vdf_edits(self) -> bool:
            return False

        def _is_auto_snapshot_enabled(self) -> bool:
            return False

        def _auto_snapshot_if_enabled(self, *a: object, **k: object) -> None:
            pass

        def _begin_busy(self) -> None:
            pass

        def _end_busy(self) -> None:
            pass

        def _confirm_close_steam_async(self, cb, on_cancelled=None, parent=None, alive_fn=None) -> None:  # noqa: ANN001
            cb()

    win = _FakeWin()
    rows, newest = pbd.collect_rows(paths)
    by_name = {r.name: r for r in rows}
    # Unified row keeps BOTH game_dir and steam_tools for managed Steam shortcuts.
    assert by_name["Alpha"].game_dir == game_a.game_dir
    assert by_name["Alpha"].steam_tools == ((appid_a, "proton_9"),)
    target_info = pbd.collect_target_options(paths, newest)
    assert target_info[0][0][0] == pbd.STEAM_DEFAULT_PROTON_ID

    with (
        mock.patch.object(pbd, "_dialog_parent", return_value=None),
        mock.patch.object(pbd, "ensure_newest_default_proton") as m_dl,
        mock.patch.object(steam_vdf, "is_steam_running", return_value=False),
        mock.patch("home2play.ui_workers.is_steam_running", return_value=False),
        mock.patch.object(PlainMessageBox, "information"),
    ):
        def _drive() -> None:
            dlg = next(w for w in app.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible())
            assert dlg.cmb_target.currentData() == pbd.STEAM_DEFAULT_PROTON_ID  # type: ignore[attr-defined]
            # Unchecked Beta is not selected for STEAM_DEFAULT_PROTON_ID; Alpha (shortcut on proton_9) is checked.
            assert dlg.tbl.item(0, 0).checkState() == Qt.CheckState.Checked  # type: ignore[attr-defined]
            assert dlg.tbl.item(1, 0).checkState() == Qt.CheckState.Unchecked  # type: ignore[attr-defined]

            # Switching to Download GE on SteamOS asks confirmation with default No -> No skips download.
            dl_idx = dlg.cmb_target.findData(pbd.DOWNLOAD_NEWEST_PROTON_ID)  # type: ignore[attr-defined]
            assert dl_idx >= 0
            dlg.cmb_target.setCurrentIndex(dl_idx)  # type: ignore[attr-defined]
            app.processEvents()
            with mock.patch.object(PlainMessageBox, "question", return_value=QMessageBox.StandardButton.No) as m_q:
                dlg.btn_update.click()  # type: ignore[attr-defined]
                app.processEvents()
                assert m_q.call_args.args[4] == QMessageBox.StandardButton.No
                m_dl.assert_not_called()

            # Sorting before switching the target must keep the checked shortcut attached to Alpha.
            dlg.tbl.sortItems(0, Qt.SortOrder.DescendingOrder)  # type: ignore[attr-defined]
            assert dlg.tbl.item(0, 0).text() == "Beta"  # type: ignore[attr-defined]

            # Switch back to Steam Default -> clears config.vdf mapping with zero downloads.
            dlg.cmb_target.setCurrentIndex(0)  # type: ignore[attr-defined]
            app.processEvents()
            dlg.btn_update.click()  # type: ignore[attr-defined]
            tries = [0]

            def _close_when_written() -> None:  # a slow CI runner may take longer than any fixed delay
                if steam_compat.get_compat_tool_map(paths.config_vdf) and tries[0] < 200:
                    tries[0] += 1
                    QTimer.singleShot(25, _close_when_written)
                    return
                dlg.accept()

            QTimer.singleShot(25, _close_when_written)

        QTimer.singleShot(50, _drive)
        pbd._show(win, rows, newest, target_info)  # type: ignore[arg-type]
        for w in list(win._workers):
            if hasattr(w, "wait"):
                w.wait(2000)
        app.processEvents()
        m_dl.assert_not_called()

    assert steam_compat.get_compat_tool_map(paths.config_vdf) == {}
    # Beta (unrelated standalone game) stays untouched in Default mode.
    reloaded = {g.name: g for g in standalone.list_standalone_games()}
    assert reloaded[game_b.name].proton_name == ""

    # ensure_newest_default_proton(retarget_defaults=False) does not invoke global retargeting.
    _make_tool_p4("UMU-Proton-11.0-1")
    with (
        mock.patch.object(pbd, "check_runtime_updates", return_value={"umu_proton": {"update_available": False, "installed": True}}),
        mock.patch.object(pbd, "retarget_default_games") as m_retarget,
    ):
        assert pbd.ensure_newest_default_proton(retarget_defaults=False) == "UMU-Proton-11.0-1"
        m_retarget.assert_not_called()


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


def test_proton_bulk_options_and_cancel_steam_preserves_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_pa(tmp_path, monkeypatch)
    app = QApplication.instance() or QApplication([])
    paths = _steam_paths_pa(tmp_path / "steam")

    official = paths.steam_root / "steamapps" / "common" / "Proton - Experimental"
    official.mkdir(parents=True)
    (official / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
    ge = paths.steam_root / "compatibilitytools.d" / "GE-Proton11-5"
    ge.mkdir(parents=True)
    (ge / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
    (ge / "compatibilitytool.vdf").write_text(
        '"compatibilitytools"\n{\n  "compat_tools"\n  {\n    "GE-Proton11-5" { "install_path" "." }\n  }\n}\n',
        encoding="utf-8",
    )
    (ge / ".deckinstall-managed").write_text("GE-Proton11-5\n", encoding="utf-8")

    options, _, _ = pbd.collect_target_options(paths, "GE-Proton11-5")
    assert any(tid == proton_policy.DEFAULT_PROTON_ID for tid, _ in options)

    lib = library.ensure_library(library.internal_library_root(), internal=True)
    game_dir = lib.games_dir / "Alpha"
    exe = _write_pe_pa(game_dir / "alpha.exe")
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        standalone.install_standalone_game(
            "Alpha",
            exe,
            game_dir=game_dir,
            proton_name="",
            create_desktop_shortcut=False,
            create_menu_shortcut=False,
            library=lib,
            uid="uid-alpha",
        )
    appid = 3100000001
    paths.shortcuts_vdf.write_bytes(
        vdf.binary_dumps(
            {
                "shortcuts": {
                    "0": {
                        "appid": appid - (1 << 32),
                        "AppName": "Alpha",
                        "Exe": f'"{exe}"',
                        "StartDir": f'"{game_dir}"',
                        "LaunchOptions": "",
                    }
                }
            }
        )
    )
    steam_compat.bulk_migrate_compat_tool(paths.config_vdf, [appid], "proton_9")
    manifest_before = (game_dir / MANIFEST_V2).read_text(encoding="utf-8")

    class _CancelSteamWin:
        def __init__(self) -> None:
            self.paths = paths
            self._steam_root_found = True
            self._closing_pending = False
            self.status_label = SimpleNamespace(setText=lambda _t: None)
            self._workers: list[object] = []

        def _track_worker(self, w: object) -> None:
            self._workers.append(w)

        def _refresh_shortcuts(self) -> None:
            pass

        def should_queue_vdf_edits(self) -> bool:
            return False

        def _is_auto_snapshot_enabled(self) -> bool:
            return False

        def _auto_snapshot_if_enabled(self, *a: object, **k: object) -> None:
            pass

        def _begin_busy(self) -> None:
            pass

        def _end_busy(self) -> None:
            pass

        def _confirm_close_steam_async(self, cb, on_cancelled=None, parent=None, alive_fn=None) -> None:
            if on_cancelled is not None:
                on_cancelled()

    win = _CancelSteamWin()
    rows, newest = pbd.collect_rows(paths)
    target_info = pbd.collect_target_options(paths, newest)

    with (
        mock.patch.object(pbd, "_dialog_parent", return_value=None),
        mock.patch.object(PlainMessageBox, "information"),
    ):
        def _drive() -> None:
            dlg = next((w for w in app.topLevelWidgets() if isinstance(w, QDialog) and w.isVisible()), None)
            if dlg is None:
                QTimer.singleShot(20, _drive)
                return
            dlg.btn_update.click()  # type: ignore[attr-defined]
            QTimer.singleShot(50, dlg.accept)

        QTimer.singleShot(30, _drive)
        pbd._show(win, rows, newest, target_info)  # type: ignore[arg-type]
        for w in list(win._workers):
            if hasattr(w, "wait"):
                w.wait(2000)
        app.processEvents()

    assert (game_dir / MANIFEST_V2).read_text(encoding="utf-8") == manifest_before
