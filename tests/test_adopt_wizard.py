"""Phase 5 UI: the single adoption wizard (sources -> plan -> run in batch)."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtCore import QEvent, QSettings
from PySide6.QtWidgets import QApplication

from home2play import adopt, library, standalone, standalone_launch, steam_vdf, ui, ui_workers_adopt
from home2play import adopt as ad
from home2play.i18n import tr
from home2play.steam_paths import SteamPaths
from home2play.ui_dialogs import adopt_wizard, save_sync_dialog
from home2play.ui_dialogs import adopt_wizard as aw

EXE = b"MZ" + b"\0" * 128


@pytest.fixture
def app() -> QApplication:
    inst = QApplication.instance() or QApplication([])
    assert isinstance(inst, QApplication)
    return inst


def _wait(app: QApplication, cond: Callable[[], bool], timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out waiting for the wizard")
        app.processEvents()
        time.sleep(0.01)


def _dispose(app: QApplication, dlg: aw.AdoptWizard) -> None:
    _wait(app, lambda: not dlg.busy())
    dlg.deleteLater()  # parentless dialog: delete it while Qt is still up
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()


def _cand(tmp: Path, kind: str, name: str, **kw: object) -> ad.AdoptionCandidate:
    game_dir = tmp / kind / name
    game_dir.mkdir(parents=True, exist_ok=True)
    exe = game_dir / "game.exe"
    exe.write_bytes(EXE)
    return ad.AdoptionCandidate(kind=kind, name=name, exe=exe, game_dir=game_dir, prefix_dir=None, **kw)  # type: ignore[arg-type]


def _fake_plan(blocked: set[str]) -> Callable[..., ad.AdoptionPlan]:
    def plan(c: ad.AdoptionCandidate, library_root: Path | None = None, options: ad.AdoptOptions | None = None):
        root = library_root or library.internal_library_root()
        assert c.game_dir is not None and c.exe is not None
        dst = root / "Games" / c.name
        return ad.AdoptionPlan(
            candidate=c,
            options=options or ad.AdoptOptions(),
            uid=f"uid-{c.name}",
            name=c.name,
            library_root=root,
            prefixes_root=root / "Prefixes",
            prefix_location="library",
            game_dir=dst,
            exe=dst / "game.exe",
            prefix_dir=root / "Prefixes" / f"uid-{c.name}",
            prefix_action="new",
            moves=[ad.PlannedMove("game", c.game_dir, dst, 5 * 1024 * 1024, c.name != "Cross")],
            bytes_to_copy=5 * 1024 * 1024 if c.name == "Cross" else 0,
            warnings=list(c.warnings) + [ad.W_LAUNCHER_ENTRY_BREAKS],
            blockers=[ad.B_NO_SPACE] if c.name in blocked else [],
        )

    return plan


def _result(plan: ad.AdoptionPlan) -> ad.AdoptionResult:
    g = standalone.StandaloneGame(
        name=plan.name,
        game_dir=plan.game_dir,
        exe_path=plan.exe,
        prefix_dir=plan.prefix_dir or plan.game_dir,
        proton_name="",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=plan.game_dir / "launch.sh",
        desktop_file=plan.game_dir / "x.desktop",
    )
    return ad.AdoptionResult(game=g, add_to_steam=plan.options.add_to_steam)


def test_wizard_lists_plans_blocks_and_adopts_in_batch(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cands = [
        _cand(tmp_path, ad.HEROIC, "Alpha", proton_hint="GE-Proton9-20"),
        _cand(tmp_path, ad.LUTRIS, "Broken"),
        _cand(tmp_path, ad.HYDRA, "Cross"),
        _cand(tmp_path, ad.STEAM, "Blocked", shortcut_appid=123),
    ]
    monkeypatch.setattr(ui_workers_adopt, "find_adoption_candidates", lambda paths=None: list(cands))
    monkeypatch.setattr(ui_workers_adopt, "plan_adoption", _fake_plan({"Blocked"}))
    calls: list[str] = []

    def fake_adopt(plan: ad.AdoptionPlan, progress_cb=None, snapshot_fn=None, paths=None) -> ad.AdoptionResult:
        calls.append(plan.name)
        assert plan.ok
        for step in (ad.STEP_SNAPSHOT, ad.STEP_MOVE_GAME, ad.STEP_LAUNCHER):
            if progress_cb is not None:
                progress_cb(step)
        if plan.name == "Broken":
            raise ad.AdoptionError("disk error", rolled_back=True)
        return _result(plan)

    monkeypatch.setattr(ui_workers_adopt, "adopt", fake_adopt)
    lib_a, lib_b = tmp_path / "LibA" / "DeckInstall", tmp_path / "LibB" / "DeckInstall"
    dlg = aw.AdoptWizard(mock.Mock(), [("Internal", lib_a), ("SD", lib_b)], steam_writable=False)
    try:
        _wait(app, lambda: bool(dlg.all_candidates()))
        # One group per source kind, games underneath.
        groups = [dlg.tree.topLevelItem(i).text(0) for i in range(dlg.tree.topLevelItemCount())]
        assert groups[0].startswith("Heroic") and any(g.startswith(tr("adopt.kind_steam")) for g in groups)
        assert len(groups) == 4
        assert not dlg.btn_next.isEnabled()

        dlg.set_checked({c.key for c in cands})
        assert dlg.btn_next.isEnabled()
        dlg.btn_next.click()
        assert dlg.stack.currentIndex() == dlg.PAGE_PLAN
        _wait(app, lambda: all(it.plan is not None for it in dlg.items))
        assert [it.cand.name for it in dlg.items] == ["Alpha", "Broken", "Cross", "Blocked"]

        # Plan with sizes and disks; warnings translated.
        dlg.game_list.setCurrentRow(2)
        assert tr("adopt.other_disk") in dlg.lbl_plan.text()
        assert "5.0 MB" in dlg.lbl_plan.text() or "5 MB" in dlg.lbl_plan.text()
        assert tr("adopt.warn_launcher_entry_breaks") in dlg.lbl_warnings.text()

        # The blocked game shows its blocker and is not counted.
        dlg.game_list.setCurrentRow(3)
        assert tr("adopt.block_no_space") in dlg.lbl_blockers.text()
        assert dlg.steam_box.isVisibleTo(dlg) and dlg.rb_steam_link.isChecked()
        assert not dlg.btn_shortcut_steam.isEnabled() and dlg.btn_shortcut_steam.text() == tr("add.shortcut_steam_linked")
        assert dlg.btn_next.text() == tr("adopt.btn_adopt", count=3)

        # Changing an option replans that game with the new library.
        dlg.game_list.setCurrentRow(0)
        assert dlg.cmb_proton.currentData() == "source"
        assert dlg.btn_shortcut_steam.isEnabled() and dlg.btn_shortcut_steam.isCheckable()
        dlg.btn_shortcut_desktop.click()
        assert dlg.items[0].opts.create_desktop_shortcut and not dlg.items[0].opts.add_to_steam
        # One mode per game: adding it to Steam drops the desktop launcher and says why.
        dlg.btn_shortcut_steam.click()
        assert dlg.items[0].opts.add_to_steam and not dlg.items[0].opts.create_desktop_shortcut
        assert not dlg.btn_shortcut_desktop.isEnabled()
        assert dlg.lbl_targets_note.text() == tr("mode.note_shortcuts_steam")
        dlg.game_list.setCurrentRow(2)  # already linked in Steam: Steam mode too
        assert not dlg.btn_shortcut_desktop.isEnabled() and not dlg.btn_shortcut_desktop.isChecked()
        dlg.game_list.setCurrentRow(0)
        assert dlg.btn_shortcut_steam.isChecked() and not dlg.btn_shortcut_desktop.isChecked()
        dlg.cmb_library.setCurrentIndex(1)
        _wait(app, lambda: dlg.items[0].plan is not None)
        assert dlg.items[0].plan is not None and dlg.items[0].plan.library_root == lib_b

        dlg.btn_next.click()
        assert dlg.stack.currentIndex() == dlg.PAGE_RUN
        _wait(app, lambda: not dlg._running)
        assert calls == ["Alpha", "Broken", "Cross"]  # one after the other, blocked one skipped
        assert [it.status for it in dlg.items] == ["ok", "failed", "ok", "skipped"]
        assert [r.game.name for r in dlg.adopted] == ["Alpha", "Cross"]
        assert [r.add_to_steam for r in dlg.adopted] == [True, False]
        assert dlg.lbl_summary.text().startswith(tr("adopt.summary", ok=2, failed=1, skipped=1))
        assert "disk error" in dlg.lbl_summary.text()
        assert dlg.btn_cancel.isEnabled() and not dlg.btn_next.isVisible()
    finally:
        _dispose(app, dlg)


def test_guessed_folder_needs_confirmation_and_steam_removal_can_be_deferred(
    app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    c = _cand(tmp_path, ad.STEAM, "Guess", shortcut_appid=7, warnings=[ad.W_GAME_ROOT_GUESSED])
    monkeypatch.setattr(ui_workers_adopt, "find_adoption_candidates", lambda paths=None: [c])
    monkeypatch.setattr(ui_workers_adopt, "plan_adoption", _fake_plan(set()))
    note = tr("adopt.steam_running_note")
    dlg = aw.AdoptWizard(None, [("Internal", tmp_path / "Lib")], steam_writable=False, steam_note=note)
    try:
        _wait(app, lambda: bool(dlg.all_candidates()))
        dlg.set_checked({c.key})
        dlg.btn_next.click()
        _wait(app, lambda: dlg.items[0].plan is not None)
        assert dlg.rb_steam_remove.isEnabled() and dlg.lbl_steam_note.text() == note
        assert dlg.chk_confirm_folder.isVisibleTo(dlg)
        assert tr("adopt.confirm_needed") in dlg.lbl_blockers.text()
        assert not dlg.btn_next.isEnabled()
        dlg.chk_confirm_folder.setChecked(True)
        assert dlg.btn_next.isEnabled()
        assert dlg.items[0].opts.remove_from_steam is False
        dlg.rb_steam_remove.click()
        assert dlg.items[0].opts.remove_from_steam is True
    finally:
        _dispose(app, dlg)


def test_real_batch_adoption_of_loose_folders(app: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setattr(ui_workers_adopt, "find_adoption_candidates", lambda paths=None: [])
    folders = []
    for name in ("Game One", "Game Two"):
        d = home / "Loose" / name
        d.mkdir(parents=True)
        (d / "game.exe").write_bytes(EXE)
        folders.append(d)
    root = library.internal_library_root()
    dlg = aw.AdoptWizard(None, [("Internal", root)], steam_writable=False)
    try:
        _wait(app, lambda: not dlg.busy())
        for d in folders:
            dlg.add_candidate(ad.candidate_from_folder(d, exe=d / "game.exe"))
        assert [c.kind for c in dlg.selected_candidates()] == [ad.FOLDER, ad.FOLDER]
        dlg.btn_next.click()
        _wait(app, lambda: all(it.plan is not None for it in dlg.items))
        assert all(it.ready for it in dlg.items), [it.plan.blockers for it in dlg.items if it.plan]
        dlg.btn_next.click()
        _wait(app, lambda: not dlg._running)
        assert [it.status for it in dlg.items] == ["ok", "ok"]
        assert {g.name for g in standalone.list_standalone_games()} == {"Game One", "Game Two"}
        assert all(not d.exists() for d in folders)  # moved into the library
        assert (root / "Games" / "Game One" / "launch.sh").is_file()
    finally:
        _dispose(app, dlg)


def test_main_window_has_one_adopt_entry(app: QApplication, tmp_path: Path) -> None:
    from PySide6.QtCore import QSettings

    from home2play import ui, ui_flow_install

    with (
        mock.patch.object(
            ui, "QSettings", return_value=QSettings(str(tmp_path / "prefs.ini"), QSettings.Format.IniFormat)
        ),
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_redetect_steam"),
    ):
        win = ui.MainWindow(app)
        try:
            assert win.btn_adopt_games.accessibleName() == tr("install.choice_adopt_title")
            for gone in ("act_export_standalone", "act_ext_to_standalone"):
                assert not hasattr(win, gone)
            seen: dict[str, object] = {}

            def fake_open(
                parent, paths, libraries, steam_writable, steam_note="", track_worker=None,
                snapshot_fn=None, steam_add_allowed=True, steamos=False,
            ):
                seen.update(
                    libraries=libraries, writable=steam_writable, note=steam_note, snap=snapshot_fn,
                    add=steam_add_allowed,
                )
                return []

            with (
                mock.patch.object(ui_flow_install, "open_adopt_wizard", fake_open),
                mock.patch.object(win, "_check_steam_running_async", lambda cb: cb(True)),
            ):
                win.paths = mock.Mock()
                win._update_steam_mode_ui()
                assert win.btn_mode_steam.isEnabled() and win.btn_mode_steam.isChecked()  # Steam is the default
                win._vdf_corrupt = False
                win._open_adopt_wizard()
            assert seen["writable"] is False and seen["note"] == tr("adopt.steam_running_note")
            assert seen["add"] is True
            assert callable(seen["snap"])
            libs = seen["libraries"]
            assert isinstance(libs, list) and libs and all(isinstance(p, Path) for _, p in libs)
        finally:
            win.paths = None
            for _ in range(500):  # let the window's background workers finish before it goes away
                app.processEvents()
                if not any(w.isRunning() for w in win._active_workers):
                    break
                for w in list(win._active_workers):
                    w.wait(20)
            win.close()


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


def _make_game_p3(folder: Path, exe_name: str = "game.exe") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / exe_name
    exe.write_bytes(EXE)
    (folder / "data.pak").write_bytes(b"data" * 100)
    return exe


def test_adopt_wizard_merged_hydra_shows_steam_controls_and_pill_avoids_replan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_home_p3(tmp_path, monkeypatch)
    app = QApplication.instance() or QApplication([])
    paths = _steam_paths_p3(tmp_path / "steam")
    src_dir = tmp_path / "External" / "WizardGame"
    exe = _make_game_p3(src_dir)
    cand = adopt.AdoptionCandidate(
        kind=adopt.HYDRA,
        name="WizardGame",
        exe=exe,
        game_dir=src_dir,
        prefix_dir=None,
        shortcut_appid=3444444444,
    )
    lib_root = library.internal_library_root()

    with mock.patch.object(ui_workers_adopt, "find_adoption_candidates", return_value=[cand]):
        dlg = adopt_wizard.AdoptWizard(paths, [("Internal", lib_root)])
        try:
            for _ in range(200):
                app.processEvents()
                if not dlg.busy() and dlg.tree.topLevelItemCount() > 0:
                    break
                time.sleep(0.01)
            assert dlg.tree.topLevelItemCount() == 1
            item = adopt_wizard._Item(cand=cand, opts=adopt.AdoptOptions(), library_root=lib_root)
            item.plan = adopt.plan_adoption(cand, lib_root, item.opts)
            dlg.items = [item]
            dlg._current = 0
            dlg._show_item(0)

            assert not dlg.steam_box.isHidden()
            assert not dlg.btn_shortcut_steam.isEnabled()

            dlg.rb_steam_remove.setChecked(True)
            app.processEvents()
            assert dlg.btn_shortcut_steam.isEnabled()

            with mock.patch.object(dlg, "_replan") as m_replan:
                dlg.btn_shortcut_menu.toggle()
                app.processEvents()
                m_replan.assert_not_called()
        finally:
            dlg.reject()
            for _ in range(50):
                app.processEvents()


def _home_pa(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(h / ".cache"))
    monkeypatch.setenv("STEAM_EXTRA_COMPAT_TOOLS_PATHS", "")
    return h


def _write_pe_pa(exe: Path) -> Path:
    exe.parent.mkdir(parents=True, exist_ok=True)
    exe.write_bytes(EXE)
    return exe


def test_open_adopt_wizard_single_confirm_and_unified_mixed_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_pa(tmp_path, monkeypatch)
    app = QApplication.instance() or QApplication([])
    paths = _steam_paths_p3(tmp_path / "steam")
    appid_a = 3100000010
    lib = library.ensure_library(library.internal_library_root(), internal=True)
    exe_a = _write_pe_pa(lib.games_dir / "Repointed" / "a.exe")
    exe_b = _write_pe_pa(lib.games_dir / "Added" / "b.exe")
    with mock.patch.object(standalone_launch, "resolve_game_icon", return_value=None):
        game_a = standalone.install_standalone_game(
            "Repointed",
            exe_a,
            game_dir=exe_a.parent,
            create_desktop_shortcut=False,
            create_menu_shortcut=False,
            library=lib,
            uid="ua",
        )
        game_b = standalone.install_standalone_game(
            "Added",
            exe_b,
            game_dir=exe_b.parent,
            create_desktop_shortcut=False,
            create_menu_shortcut=False,
            library=lib,
            uid="ub",
        )
    shortcut_a = steam_vdf.ShortcutEntry(
        index=0, appid_u32=appid_a, app_name="Repointed",
        exe='"/old/path/a.exe"', start_dir='"/old/path"', icon="", launch_options="",
    )

    with (
        mock.patch.object(
            ui, "QSettings", return_value=QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
        ),
        mock.patch.object(save_sync_dialog, "list_save_archives", return_value=[]),
        mock.patch.object(ui, "resolve_steam_paths", return_value=paths),
        mock.patch.object(ui, "find_steam_root", return_value=paths.steam_root),
        mock.patch("home2play.ui_flow_install.scan_all_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
        mock.patch.object(ui, "is_gamescope_session", return_value=False),
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_refresh_shortcuts"),
    ):
        win = ui.MainWindow(app)
        try:
            win.paths = paths
            win._steam_shortcuts = [shortcut_a]
            confirm_calls: list[object] = []

            def _fake_check(cb, *args, **kwargs):
                cb(False)

            def _fake_confirm(cb, *args, **kwargs):
                confirm_calls.append(cb)

            res_repoint = adopt.AdoptionResult(
                game=game_a,
                shortcut_appid=appid_a,
                shortcut_needs_repoint=True,
                removed_from_steam=False,
                remove_shortcut_deferred=False,
                add_to_steam=False,
            )
            res_add = adopt.AdoptionResult(
                game=game_b,
                add_to_steam=True,
            )

            with (
                mock.patch.object(win, "_check_steam_running_async", side_effect=_fake_check),
                mock.patch.object(win, "_confirm_close_steam_async", side_effect=_fake_confirm),
                mock.patch("home2play.ui_flow_install.open_adopt_wizard", return_value=[res_repoint]),
            ):
                win._open_adopt_wizard()
            # Repoint-only invokes _confirm_close_steam_async ONCE (no double confirmation).
            assert len(confirm_calls) == 1
            assert win._vdf_queue.pending_count() == 1

            win._vdf_queue.clear()
            confirm_calls.clear()
            with (
                mock.patch.object(win, "_check_steam_running_async", side_effect=_fake_check),
                mock.patch.object(win, "_confirm_close_steam_async", side_effect=_fake_confirm),
                mock.patch("home2play.ui_flow_install.open_adopt_wizard", return_value=[res_repoint, res_add]),
            ):
                win._open_adopt_wizard()
            # Mixed repoint + add_to_steam goes through ONE unified queue & ONE confirm.
            assert len(confirm_calls) == 1
            ops = {e.op for e in win._vdf_queue.list_pending()}
            assert ops == {"update_shortcut_paths", "add_installed_game"}
        finally:
            win._vdf_queue.clear()
            win._skip_vdf_close_prompt = True
            for w in list(win._active_workers):
                w.wait(100)
            win.close()
