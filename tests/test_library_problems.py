from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication, QMessageBox, QTableWidgetItem

from home2play import library, steam_compat, ui, ui_flow_library
from home2play import ui_workers_library as wl
from home2play.steam_vdf import ShortcutEntry


def _entry(exe: str, appid: int = 3_000_000_001) -> ShortcutEntry:
    return ShortcutEntry("0", appid, "Hollow Spire", f'"{exe}"', f'"{Path(exe).parent}"', "", "")


def test_exe_problem_tells_a_gone_file_from_a_disconnected_disk(tmp_path: Path, monkeypatch) -> None:
    media = tmp_path / "run/media/player"
    media.mkdir(parents=True)
    monkeypatch.setattr("home2play.library.default_mount_search_roots", lambda: [media, media.parent])
    game = tmp_path / "Games/Hollow Spire"
    game.mkdir(parents=True)
    exe = game / "game.exe"
    assert library.exe_problem(exe) == "exe_missing"
    exe.write_bytes(b"MZ")
    assert library.exe_problem(exe) == ""
    assert library.exe_problem(media / "SDCARD/Games/x/game.exe") == "disk_missing"
    (media / "SDCARD").mkdir()  # mounted, but the game folder is gone
    assert library.exe_problem(media / "SDCARD/Games/x/game.exe") == "exe_missing"


def test_only_a_missing_custom_tool_is_a_problem(monkeypatch) -> None:
    monkeypatch.setattr("home2play.steam_paths.resolve_proton_dir", lambda name, root=None: None)
    for valve in ("proton_9", "proton_experimental", "Proton_Hotfix", "steamlinuxruntime_sniper", ""):
        assert not steam_compat.compat_tool_problem(valve, None), valve  # Steam fetches these by itself
    assert steam_compat.compat_tool_problem("GE-Proton9-20", None)
    monkeypatch.setattr("home2play.steam_paths.resolve_proton_dir", lambda name, root=None: Path("/x"))
    assert not steam_compat.compat_tool_problem("GE-Proton9-20", None)


def test_runner_labels_mark_broken_rows(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(wl, "_add_tech_labels", lambda *a: None)
    monkeypatch.setattr("home2play.steam_paths.resolve_proton_dir", lambda name, root=None: None)
    good = tmp_path / "good/game.exe"
    good.parent.mkdir()
    good.write_bytes(b"MZ")
    gone = _entry(str(tmp_path / "gone/game.exe"), 3_000_000_002)
    custom = _entry(str(good), 3_000_000_003)

    class Paths:
        config_vdf = tmp_path / "config.vdf"
        steam_root = tmp_path
        compatdata_dir = tmp_path / "compatdata"

    monkeypatch.setattr(wl, "get_compat_tool_map", lambda _cfg: {3_000_000_003: "GE-Proton9-20"})
    labels = wl.compute_library_runner_labels(Paths(), [_entry(str(good)), gone, custom], [], [])  # type: ignore[arg-type]
    assert ("problem", "steam:3000000001") not in labels
    assert labels[("problem", "steam:3000000002")] == "exe_missing"
    assert labels[("problem", "steam:3000000003")] == "proton_missing"


def test_play_on_a_broken_game_explains_and_launches_nothing(tmp_path: Path, monkeypatch) -> None:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(ui.MainWindow, "_maybe_start_initial_scan", lambda self: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_shortcuts", lambda self, **_kw: None)
    monkeypatch.setattr(ui.MainWindow, "_refresh_libraries", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    win._closing_pending = False
    try:
        entry = _entry(str(tmp_path / "gone/game.exe"))
        item = QTableWidgetItem("Hollow Spire")
        item.setData(ui.Qt.ItemDataRole.UserRole, ("steam", entry))
        item.setData(ui._PROBLEM_ROLE, "exe_missing")
        win.shortcuts_list.setRowCount(1)
        win.shortcuts_list.setItem(0, 0, item)
        win.shortcuts_list.setCurrentCell(0, 0)
        launched: list[object] = []
        monkeypatch.setattr(win, "_launch_library_game", lambda *a: launched.append(a))
        monkeypatch.setattr(win, "_close_stale_instance", lambda *a: launched.append(a))
        seen: dict[str, object] = {}

        def press(box: QMessageBox, which: str) -> int:
            seen["text"] = box.text()
            seen["buttons"] = [b.text() for b in box.buttons()]
            target = box.defaultButton() if which == "default" else next(
                b for b in box.buttons() if b.text() == ui.tr("library.problem_choose_exe"))
            target.click()
            return 0

        picks: list[Path] = []
        monkeypatch.setattr(ui_flow_library, "_pick_file_async", lambda _p, _t, start, _f, _cb: picks.append(start))
        monkeypatch.setattr(QMessageBox, "exec", lambda box: press(box, "default"))
        win._play_selected_game()
        assert not launched and not picks  # Enter/Esc: nothing happens
        assert ui.tr("library.problem_exe_missing") in str(seen["text"])
        assert win.act_remove_game.text().replace("&", "") in seen["buttons"]

        monkeypatch.setattr(QMessageBox, "exec", lambda box: press(box, "choose"))
        win._play_selected_game()
        assert not launched and picks == [tmp_path]  # nearest folder that still exists
    finally:
        win.close()
        win.deleteLater()
