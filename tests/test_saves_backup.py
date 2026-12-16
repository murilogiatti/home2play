"""Phase 6.1: automatic snapshots (dedup, retention, after play), safe restore, Ludusavi import/export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
import unittest
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock
from unittest.mock import Mock

import pytest

from home2play import ludusavi, save_sync, standalone
from home2play import ludusavi as lds
from home2play.save_sync import restore_prefix_state_snapshot, snapshot_prefix_state
from home2play.ui_dialogs import save_sync_dialog as ssd

SAVE_REL = "drive_c/users/steamuser/Documents/My Game/slot1.sav"


def _prefix(root: Path, content: bytes = b"v1", rel: str = SAVE_REL) -> tuple[Path, Path]:
    prefix = root / "pfx"
    save = prefix / rel
    save.parent.mkdir(parents=True, exist_ok=True)
    save.write_bytes(content)
    return prefix, save


def _zips(folder: Path) -> list[Path]:
    return sorted(folder.glob("*.zip"))


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()  # noqa: S324


# --- automatic snapshots -------------------------------------------------------------------------


def test_auto_snapshot_dedups_unchanged_saves_and_keeps_newest(tmp_path: Path) -> None:
    prefix, save = _prefix(tmp_path)
    snaps = tmp_path / "snaps"
    first = save_sync.auto_snapshot(prefix, "My Game", "proton-change", keep=2, dest_root=snaps)
    again = save_sync.auto_snapshot(prefix, "My Game", "optiscaler", keep=2, dest_root=snaps)
    assert first is not None and again == first
    game_dir = save_sync.snapshot_dir_for("My Game", snaps, prefix_dir=prefix)
    assert _zips(game_dir) == [first]

    os.utime(first, (1000, 1000))  # distinct mtimes: rotation keeps the newest by mtime
    made = [first]
    for idx, content in enumerate((b"v2", b"v3")):
        save.write_bytes(content)
        snap = save_sync.auto_snapshot(prefix, "My Game", f"op{idx}", keep=2, dest_root=snaps)
        assert snap is not None and snap not in made
        os.utime(snap, (2000 + idx, 2000 + idx))
        made.append(snap)
    assert set(_zips(game_dir)) == set(made[1:])  # retention: the 2 newest per game


def test_no_saves_means_no_snapshot(tmp_path: Path) -> None:
    (tmp_path / "pfx" / "drive_c").mkdir(parents=True)
    assert save_sync.auto_snapshot(tmp_path / "pfx", "Empty", "manual", dest_root=tmp_path / "s") is None


def test_snapshot_after_play_once_per_finished_session(tmp_path: Path) -> None:
    prefix, save = _prefix(tmp_path)
    snaps = tmp_path / "snaps"
    log = tmp_path / "logs" / "run.log"
    log.parent.mkdir()
    log.write_text("== DeckInstall: starting My Game\n")  # still running: no exit line yet
    kw = {"dest_root": snaps}
    assert save_sync.snapshot_after_play(prefix, "My Game", log, **kw) is None

    log.write_text("== DeckInstall: starting My Game\n== DeckInstall: exit code 0 at now\n")
    first = save_sync.snapshot_after_play(prefix, "My Game", log, **kw)
    assert first is not None and "after-play" in first.name
    assert save_sync.snapshot_after_play(prefix, "My Game", log, **kw) is None  # same session

    st = log.stat()
    os.utime(log, (st.st_atime, st.st_mtime + 10))  # a new session, saves unchanged
    assert save_sync.snapshot_after_play(prefix, "My Game", log, **kw) == first
    assert len(_zips(first.parent)) == 1

    save.write_bytes(b"after level 2")
    os.utime(log, (st.st_atime, st.st_mtime + 20))
    second = save_sync.snapshot_after_play(prefix, "My Game", log, **kw)
    assert second is not None and second != first


def test_restore_takes_a_safety_snapshot_first(tmp_path: Path) -> None:
    prefix, save = _prefix(tmp_path, b"old")
    snaps = tmp_path / "snaps"
    old = save_sync.auto_snapshot(prefix, "My Game", "manual", keep=1, dest_root=snaps)
    assert old is not None
    save.write_bytes(b"new")
    count, safety = save_sync.restore_snapshot_safely(old, prefix, "My Game", dest_root=snaps)
    assert count == 1 and save.read_bytes() == b"old"
    assert safety is not None and safety != old and old.is_file()  # keep=1 did not rotate it away
    with zipfile.ZipFile(safety) as zf:
        assert [zf.read(n) for n in zf.namelist() if n.endswith("slot1.sav")] == [b"new"]


def test_restore_aborts_when_safety_snapshot_fails(tmp_path: Path) -> None:
    prefix, save = _prefix(tmp_path, b"old")
    old = save_sync.auto_snapshot(prefix, "My Game", "manual", dest_root=tmp_path / "s")
    assert old is not None
    save.write_bytes(b"new")
    with mock.patch.object(save_sync, "auto_snapshot", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            save_sync.restore_snapshot_safely(old, prefix, "My Game")
    assert save.read_bytes() == b"new"


def test_relocate_and_uninstall_paths_use_the_central_snapshot() -> None:
    from home2play import adopt, relocate

    assert "auto_snapshot" in adopt._default_snapshot.__code__.co_names
    assert "snapshot_fn" in relocate.relocate_game.__code__.co_varnames


# --- Ludusavi ------------------------------------------------------------------------------------


def test_ludusavi_export_import_roundtrip(tmp_path: Path) -> None:
    prefix, save = _prefix(tmp_path, b"progress-42")
    folder, count, left_out = lds.export_ludusavi(prefix, "My: Game", tmp_path / "ludusavi")
    assert folder.name == "My_ Game" and count == 1 and left_out == 0
    mapping = lds.load_mapping(folder)
    assert mapping["name"] == "My: Game" and mapping["drives"] == {"drive-C": "C:"}
    entry = mapping["backups"][0]
    original = "C:/users/steamuser/Documents/My Game/slot1.sav"
    assert entry["name"] == "." and entry["files"][original] == {"hash": _sha1(b"progress-42"), "size": 11}
    assert (folder / "drive-C" / "users" / "steamuser" / "Documents" / "My Game" / "slot1.sav").is_file()

    other = tmp_path / "other" / "pfx"
    (other / "drive_c").mkdir(parents=True)
    res = lds.import_ludusavi(folder, other, "My: Game", home=tmp_path / "home", dest_root=tmp_path / "s")
    assert (res.restored, res.unchanged, res.kept, res.skipped, res.snapshot) == (1, 0, 0, 0, None)
    assert (other / SAVE_REL).read_bytes() == b"progress-42"

    # Importing over different local saves snapshots them first.
    save.write_bytes(b"local-newer")
    res = lds.import_ludusavi(folder, prefix, "My: Game", home=tmp_path / "home", dest_root=tmp_path / "s")
    assert res.restored == 1 and res.snapshot is not None
    assert save.read_bytes() == b"progress-42"
    with zipfile.ZipFile(res.snapshot) as zf:
        assert b"local-newer" in [zf.read(n) for n in zf.namelist()]

    assert lds.import_ludusavi(folder, prefix, "My: Game", home=tmp_path / "home").unchanged == 1
    # Exporting again replaces the earlier Ludusavi backup of the same game.
    assert lds.export_ludusavi(prefix, "My: Game", tmp_path / "ludusavi")[0] == folder
    assert lds.find_game_folder(tmp_path / "ludusavi", "my game") == folder


def _fixture(root: Path, files_yaml: str, extra: Callable[[Path], None] | None = None) -> Path:
    game = root / "backup" / "Fixture Game"
    game.mkdir(parents=True)
    (game / "mapping.yaml").write_text(
        "---\nname: Fixture Game\ndrives:\n  drive-C: \"C:\"\n  drive-0: \"\"\nbackups:\n" + files_yaml
    )
    if extra is not None:
        extra(game)
    return game


def test_ludusavi_fixture_with_differential_zip_child(tmp_path: Path) -> None:
    home = tmp_path / "home" / "deck"
    base_a, base_b, new_a = b"slot-a v1", b"slot-b v1", b"slot-a v2"
    linux_path = f"{home.as_posix()}/.local/share/Fixture/config.ini"
    yaml = f"""\
- name: "."
  when: "2026-01-01T00:00:00Z"
  os: windows
  files:
    C:/Users/Alex/AppData/Roaming/Fixture/a.sav:
      hash: {_sha1(base_a)}
      size: {len(base_a)}
    "C:/Users/Alex/AppData/Roaming/Fixture/b.sav":
      hash: {_sha1(base_b)}
      size: {len(base_b)}
    "D:/Games/Fixture/local.sav":
      hash: {_sha1(b"x")}
      size: 1
    "{linux_path}":
      hash: {_sha1(b"ini")}
      size: 3
  registry:
    hash: ~
  children:
  - name: backup-20260102T000000Z
    when: "2026-01-02T00:00:00Z"
    files:
      C:/Users/Alex/AppData/Roaming/Fixture/a.sav:
        hash: {_sha1(new_a)}
        size: {len(new_a)}
      C:/Users/Alex/AppData/Roaming/Fixture/b.sav: ~
"""

    def extra(game: Path) -> None:
        roaming = game / "drive-C" / "Users" / "Alex" / "AppData" / "Roaming" / "Fixture"
        roaming.mkdir(parents=True)
        (roaming / "a.sav").write_bytes(base_a)
        (roaming / "b.sav").write_bytes(base_b)
        (game / "drive-D" / "Games" / "Fixture").mkdir(parents=True)
        (game / "drive-D" / "Games" / "Fixture" / "local.sav").write_bytes(b"x")
        cfg = game / "drive-0" / Path(linux_path.lstrip("/"))
        cfg.parent.mkdir(parents=True)
        cfg.write_bytes(b"ini")
        with zipfile.ZipFile(game / "backup-20260102T000000Z.zip", "w") as zf:
            zf.writestr("drive-C/Users/Alex/AppData/Roaming/Fixture/a.sav", new_a)

    game = _fixture(tmp_path, yaml, extra)
    prefix = tmp_path / "pfx"
    (prefix / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    res = lds.import_ludusavi(game, prefix, "Fixture Game", home=home, dest_root=tmp_path / "s")
    roaming = prefix / "drive_c" / "users" / "steamuser" / "AppData" / "Roaming" / "Fixture"
    assert (roaming / "a.sav").read_bytes() == new_a  # the differential child wins
    assert not (roaming / "b.sav").exists()  # removed in the child
    assert not (home / ".local" / "share" / "Fixture" / "config.ini").exists()
    assert (res.restored, res.skipped, res.backup) == (1, 2, "backup-20260102T000000Z")  # D: and home skipped


def test_ludusavi_import_accepts_semantics_comment_and_locked(tmp_path: Path) -> None:
    """Newer Ludusavi writes semantics/comment/locked in mapping.yaml; they must not break the import."""
    home = tmp_path / "home" / "deck"
    other_prefix = f"{home.as_posix()}/.steam/steam/steamapps/compatdata/42/pfx"
    save = b"wine save"
    wine_path = f"{other_prefix}/drive_c/users/steamuser/Documents/Fixture/slot.sav"
    yaml = f"""\
- name: "."
  when: "2026-12-01T00:00:00Z"
  os: linux
  comment: "first line\\n\\nsecond paragraph: with colon"
  locked: true
  semantics:
    directories:
      {other_prefix}:
        kind: wine
  files:
    "{wine_path}":
      hash: {_sha1(save)}
      size: {len(save)}
  registry:
    hash: ~
  children: []
"""

    def extra(game: Path) -> None:
        f = game / "drive-0" / Path(wine_path.lstrip("/"))
        f.parent.mkdir(parents=True)
        f.write_bytes(save)

    game = _fixture(tmp_path, yaml, extra)
    prefix = tmp_path / "pfx"
    (prefix / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    res = lds.import_ludusavi(game, prefix, "Fixture Game", home=home, dest_root=tmp_path / "s")
    target = prefix / "drive_c" / "users" / "steamuser" / "Documents" / "Fixture" / "slot.sav"
    assert target.read_bytes() == save  # redirected from the other machine's prefix into ours
    assert (res.restored, res.skipped, res.backup) == (1, 0, ".")
    mapping = lds.load_mapping(game)
    full = mapping["backups"][0]
    assert full["locked"] is True
    assert full["comment"].startswith("first line")
    assert full["semantics"]["directories"][other_prefix]["kind"] == "wine"


@pytest.mark.parametrize(
    "bad_path",
    [
        "C:/Users/Alex/../../../../etc/evil.sav",
        "C:/Users/Alex/./x.sav",
        "relative/evil.sav",
    ],
)
def test_ludusavi_import_rejects_path_traversal(tmp_path: Path, bad_path: str) -> None:
    yaml = f"""\
- name: "."
  files:
    "{bad_path}":
      hash: {_sha1(b"x")}
      size: 1
"""
    game = _fixture(tmp_path, yaml)
    prefix = tmp_path / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    with pytest.raises(lds.LudusaviError):
        lds.import_ludusavi(game, prefix, "Fixture Game", home=tmp_path / "home")
    assert not (tmp_path / "etc").exists()
    assert [p for p in (prefix / "drive_c").rglob("*") if p.is_file()] == []


def test_ludusavi_import_rejects_unsafe_drive_and_backup_names(tmp_path: Path) -> None:
    game = tmp_path / "g"
    game.mkdir()
    (game / "mapping.yaml").write_text(
        'name: G\ndrives:\n  "../../x": "C:"\nbackups:\n  - name: "."\n    files: {}\n'
    )
    with pytest.raises(lds.LudusaviError):
        lds.import_ludusavi(game, tmp_path / "pfx", "G")
    (game / "mapping.yaml").write_text("name: G\nbackups:\n  - name: ../up\n    files: {}\n")
    with pytest.raises(lds.LudusaviError):
        lds.import_ludusavi(game, tmp_path / "pfx", "G")


def test_ludusavi_import_rejects_hash_mismatch_and_writes_nothing(tmp_path: Path) -> None:
    good, bad = b"good", b"tampered"
    yaml = f"""\
- name: "."
  files:
    "C:/Users/me/Documents/G/ok.sav":
      hash: {_sha1(good)}
      size: {len(good)}
    "C:/Users/me/Documents/G/bad.sav":
      hash: {_sha1(b"original")}
      size: {len(bad)}
"""

    def extra(game: Path) -> None:
        docs = game / "drive-C" / "Users" / "me" / "Documents" / "G"
        docs.mkdir(parents=True)
        (docs / "ok.sav").write_bytes(good)
        (docs / "bad.sav").write_bytes(bad)

    game = _fixture(tmp_path, yaml, extra)
    prefix = tmp_path / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    with pytest.raises(lds.LudusaviError, match="Hash mismatch"):
        lds.import_ludusavi(game, prefix, "Fixture Game", home=tmp_path / "home")
    assert [p for p in (prefix / "drive_c").rglob("*") if p.is_file()] == []


def test_yaml_writer_reader_roundtrip() -> None:
    data = {
        "name": 'He said "hi" \\ there',
        "drives": {"drive-C": "C:"},
        "backups": [{"name": ".", "files": {"C:/a b/c: d.sav": {"hash": "0" * 40, "size": 0}}, "children": []}],
        "flag": True,
        "none": None,
    }
    assert lds.parse_yaml(lds.dump_yaml(data)) == data


def test_yaml_reads_explicit_and_folded_long_keys() -> None:
    # serde_yaml writes keys longer than ~128 chars as "? key" / ": value", folding at spaces.
    long_dir = "/home/deck/.local/share/Steam/steamapps/compatdata/3212989388/pfx/drive_c/users/steamuser"
    text = (
        "name: Game\n"
        "backups:\n"
        "  - name: .\n"
        "    files:\n"
        f"      ? {long_dir}/AppData/Roaming/GSE\n"
        "        Saves/3489700/playtime.txt\n"
        "      : hash: b6589fc6ab0dc82cf12099d1c2d40ab994e8410c\n"
        "        size: 1\n"
        f"      ? {long_dir}/AppData/Local/SB/Saved/Engine.ini\n"
        "      : hash: 3018403059560e21808cf6e5f3e9575c1ff1bd95\n"
        "        size: 2530\n"
        "    children: []\n"
    )
    files = lds.parse_yaml(text)["backups"][0]["files"]
    assert files == {
        f"{long_dir}/AppData/Roaming/GSE Saves/3489700/playtime.txt": {
            "hash": "b6589fc6ab0dc82cf12099d1c2d40ab994e8410c",
            "size": 1,
        },
        f"{long_dir}/AppData/Local/SB/Saved/Engine.ini": {
            "hash": "3018403059560e21808cf6e5f3e9575c1ff1bd95",
            "size": 2530,
        },
    }


# --- Qt: the Backup/Sync page ---------------------------------------------------------------------


def _wait(app: object, cond: Callable[[], bool], timeout: float = 10.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("timed out")
        app.processEvents()  # type: ignore[attr-defined]
        time.sleep(0.01)


def test_backup_sync_page_lists_games_and_snapshots_now(tmp_path: Path) -> None:
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from home2play import ui
    from home2play.i18n import tr
    from home2play.ui_dialogs import save_sync_dialog as ssd

    app = QApplication.instance() or QApplication([])
    game_dir = tmp_path / "sa"
    prefix, _ = _prefix(game_dir)
    sa = standalone.StandaloneGame(
        name="Page Game",
        game_dir=game_dir,
        exe_path=game_dir / "game.exe",
        prefix_dir=prefix,
        proton_name="GE-Proton11",
        steam_appid=None,
        winedlloverrides="",
        launch_options="",
        launch_script=game_dir / "launch.sh",
        desktop_file=tmp_path / "sa.desktop",
    )
    with (
        mock.patch.object(ui, "QSettings", return_value=QSettings(str(tmp_path / "p.ini"), QSettings.Format.IniFormat)),
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_redetect_steam"),
        mock.patch.object(
            ssd, "list_save_archives", lambda: save_sync.list_save_archives(tmp_path / "x", tmp_path / "legacy")
        ),
        mock.patch.object(save_sync, "snapshots_dir", return_value=tmp_path / "x" / "snapshots"),
    ):
        win = ui.MainWindow(app)
        try:
            assert win.saves_list.columnCount() == 7
            assert win.spin_save_keep.value() == save_sync.SNAPSHOT_KEEP_DEFAULT
            win._apply_shortcuts_data(None, [], [sa], [], "")
            win.stack.setCurrentIndex(ui.PAGE_SAVES)  # the page is filled when it opens
            row = next(r for r in range(win.saves_list.rowCount()) if win.saves_list.item(r, 0).text() == "Page Game")
            win.saves_list.setCurrentCell(row, 0)
            assert win.btn_save_snapshot_now.isEnabled()
            assert not win.btn_save_restore_selected.isEnabled()  # nothing to restore yet

            with mock.patch.object(ssd.PlainMessageBox, "information") as info:
                ssd._snapshot_now(win)
                _wait(app, lambda: win._busy_count == 0 and info.called)
                assert tr("saves.snapshot_done", name="Page Game", path="").split("\n")[0] in info.call_args[0][2]
                row = next(r for r in range(win.saves_list.rowCount()) if win.saves_list.item(r, 0).text() == "Page Game")
                assert win.saves_list.item(row, 4).text() == "1"
                win.saves_list.setCurrentCell(row, 0)
                assert win.btn_save_restore_selected.isEnabled()
        finally:
            for worker in list(win._active_workers):
                worker.wait(5000)
            win.close()
            win.deleteLater()
            app.processEvents()


def test_snapshot_collects_saves_once_and_matches_existing_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix = tmp_path / "pfx"
    save = prefix / "drive_c" / "users" / "steamuser" / "Saved Games" / "Game" / "slot.sav"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"save slot")
    expected = save_sync.compute_prefix_saves_fingerprint(prefix, "Game").digest
    collect = Mock(wraps=save_sync._collect_prefix_save_entries)
    monkeypatch.setattr(save_sync, "_collect_prefix_save_entries", collect)
    dest = tmp_path / "snapshots"

    archive = save_sync.auto_snapshot(prefix, "Game", "test", dest_root=dest)

    assert archive is not None and expected
    collect.assert_called_once()
    assert save_sync._read_snapshot_index(archive.parent)["digest"] == expected
    assert save_sync.auto_snapshot(prefix, "Game", "test", dest_root=dest) == archive
    assert list(archive.parent.glob("*.zip")) == [archive]


def test_state_snapshot_creates_state_safety_snapshot(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "windows" / "system32").mkdir(parents=True)
    (pfx / "drive_c" / "windows" / "system32" / "dxgi.dll").write_bytes(b"DLL1")
    (pfx / "system.reg").write_text("WINE REGISTRY Version 2\n", encoding="utf-8")

    # State snapshot restore must create a state safety snapshot (not a save snapshot).
    snap = save_sync.snapshot_prefix_state(pfx, "RegGame", dest_root=tmp_path / "snaps")
    assert snap is not None
    (pfx / "drive_c" / "windows" / "system32" / "dxgi.dll").write_bytes(b"DLL2")
    _cnt, safety = save_sync.restore_snapshot_safely(snap.snapshot_zip, pfx, "RegGame", state=True, dest_root=tmp_path / "snaps")
    assert safety is not None
    with zipfile.ZipFile(safety) as zf:
        assert "dll/windows/system32/dxgi.dll" in zf.namelist()
        assert zf.read("dll/windows/system32/dxgi.dll") == b"DLL2"


def test_yaml_apostrophe_unicode_and_ludusavi_zip_backup(tmp_path: Path) -> None:
    game_dir = tmp_path / "ludusavi" / "Baldur's Gate 3"
    game_dir.mkdir(parents=True)
    payload = b"bg3-save"
    import hashlib
    sha1 = hashlib.sha1(payload).hexdigest()
    bname = "backup-20260101T000000Z.zip"
    with zipfile.ZipFile(game_dir / bname, "w") as zf:
        zf.writestr("drive-C/users/deck/AppData/Local/Larian Studios/Baldur's Gate 3/save.lsv", payload)
    (game_dir / "mapping.yaml").write_text(
        "---\n"
        'name: "Baldur\'s Gate 3 \\u00e9"\n'
        "drives:\n"
        '  drive-C: "C:"\n'
        "backups:\n"
        f'  - name: {bname}\n'
        '    when: "2026-01-01T00:00:00Z"\n'
        "    os: windows\n"
        "    files:\n"
        "      C:/users/deck/AppData/Local/Larian Studios/Baldur's Gate 3/save.lsv:\n"
        f"        hash: {sha1}\n"
        f"        size: {len(payload)}\n",
        encoding="utf-8",
    )
    games = ludusavi.list_backup_games(tmp_path / "ludusavi")
    assert games[0][0] == "Baldur's Gate 3 é"
    dst_pfx = tmp_path / "pfx"
    (dst_pfx / "drive_c").mkdir(parents=True)
    res = ludusavi.import_ludusavi(game_dir, dst_pfx, "Baldur's Gate 3", home=tmp_path / "home")
    assert res.restored == 1
    assert (dst_pfx / "drive_c/users/steamuser/AppData/Local/Larian Studios/Baldur's Gate 3/save.lsv").read_bytes() == payload


class TestSavesBackupNewFeatures(unittest.TestCase):
    # 3. snapshot_prefix_state & restore_prefix_state_snapshot
    def test_snapshot_and_restore_prefix_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pfx = tmp_path / "prefix" / "pfx"
            pfx.mkdir(parents=True)
            (pfx / "user.reg").write_text('WINE REGISTRY Version 2\n[Software\\\\Test]\n"v"="1"\n', encoding="utf-8")
            sys32 = pfx / "drive_c" / "windows" / "system32"
            sys32.mkdir(parents=True)
            (sys32 / "dxgi.dll").write_bytes(b"orig-dxgi")

            snap_root = tmp_path / "snapshots"
            snap = snapshot_prefix_state(pfx, "Test Game", reason="optiscaler", dest_root=snap_root)
            self.assertIsNotNone(snap)
            assert snap is not None
            self.assertEqual(snap.reg_count, 1)
            self.assertEqual(snap.dll_count, 1)
            self.assertTrue(snap.snapshot_zip.is_file())

            # Mutate prefix
            (pfx / "user.reg").write_text("CORRUPTED", encoding="utf-8")
            (sys32 / "dxgi.dll").write_bytes(b"modified-dxgi")

            reg_restored, dll_restored = restore_prefix_state_snapshot(snap.snapshot_zip, pfx)
            self.assertEqual(reg_restored, 1)
            self.assertEqual(dll_restored, 1)
            self.assertIn("WINE REGISTRY Version 2", (pfx / "user.reg").read_text(encoding="utf-8"))
            self.assertEqual((sys32 / "dxgi.dll").read_bytes(), b"orig-dxgi")


def test_save_sync_slug_collision_and_legacy_compat(tmp_path: Path) -> None:
    snaps = tmp_path / "snapshots"
    # Fresh games with colliding ASCII punctuation get distinct folders.
    d1 = save_sync.snapshot_dir_for("Halo: Reach", snaps)
    d2 = save_sync.snapshot_dir_for("Halo - Reach", snaps)
    assert d1 != d2

    # Legacy folder belonging to "Halo: Reach" is preserved on lookup, while "Halo - Reach" stays isolated.
    legacy = snaps / "halo-reach"
    legacy.mkdir(parents=True)
    (legacy / ".deckinstall_snapshot.json").write_text(json.dumps({"name": "Halo: Reach"}), encoding="utf-8")
    assert save_sync.snapshot_dir_for("Halo: Reach", snaps) == legacy
    assert save_sync.snapshot_dir_for("Halo - Reach", snaps) != legacy

    # pre-sync-pull snapshots are protected from rotation.
    assert save_sync._PROTECTED_SNAPSHOT_RE.search("20260101-120000-pre-sync-pull.zip")


def test_c05_unsafe_symlink_prefix_rejected_everywhere(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    bad_pfx = tmp_path / "bad_pfx"
    bad_pfx.symlink_to(outside)

    snap = tmp_path / "snap.zip"
    with zipfile.ZipFile(snap, "w") as zf:
        zf.writestr("snap/users/steamuser/Documents/save.dat", b"data")

    state_snap = tmp_path / "state.zip"
    with zipfile.ZipFile(state_snap, "w") as zf:
        zf.writestr("reg/user.reg", b"WINE REGISTRY Version 2\n")
        zf.writestr("dll/windows/system32/x.dll", b"dll")

    with pytest.raises(OSError):
        save_sync._restore_saves_archive(snap, bad_pfx, None)
    with pytest.raises(OSError):
        save_sync.restore_prefix_state_snapshot(state_snap, bad_pfx)

    backup = tmp_path / "bk" / "Game"
    (backup / "drive-C" / "Users" / "me" / "Documents").mkdir(parents=True)
    save_file = backup / "drive-C" / "Users" / "me" / "Documents" / "slot.sav"
    save_file.write_bytes(b"s1")
    (backup / "mapping.yaml").write_text(
        f'name: Game\ndrives:\n  drive-C: "C:"\nbackups:\n  - name: "."\n    files:\n      "C:/Users/me/Documents/slot.sav":\n        hash: {_sha1(b"s1")}\n        size: 2\n    children: []\n',
        encoding="utf-8",
    )
    with pytest.raises(OSError):
        lds.import_ludusavi(backup, bad_pfx, "Game", home=tmp_path / "home")
    assert list(outside.iterdir()) == []

    # Symlinked mapping.yaml / child folder is ignored by find_game_folder & list_backup_games.
    root_bk = tmp_path / "bk_sym"
    root_bk.mkdir()
    sym_game = root_bk / "Game"
    sym_game.symlink_to(backup)
    assert lds.find_game_folder(root_bk, "Game") is None
    assert lds.list_backup_games(root_bk) == []


def test_a34_stage_all_and_rollback_leaves_prefix_untouched_on_failure(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    target_a = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "a.sav"
    target_b_dir = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "b.sav"
    target_a.parent.mkdir(parents=True)
    target_a.write_bytes(b"OLD_A")
    target_b_dir.mkdir()  # IsADirectoryError on second target must fail staging before touching a.sav

    snaps = tmp_path / "snaps"
    snap = tmp_path / "bad.zip"
    with zipfile.ZipFile(snap, "w") as zf:
        zf.writestr("snap/users/steamuser/Documents/a.sav", b"NEW_A")
        zf.writestr("snap/users/steamuser/Documents/b.sav", b"NEW_B")

    with pytest.raises(IsADirectoryError) as exc_info:
        save_sync.restore_snapshot_safely(snap, pfx, "RollGame", dest_root=snaps)
    assert target_a.read_bytes() == b"OLD_A"
    assert "safety snapshot:" in str(exc_info.value)

    # Also test Ludusavi commit rollback when os.replace fails on 2nd target.
    bk = tmp_path / "lud" / "RollGame"
    docs = bk / "drive-C" / "Users" / "me" / "Documents"
    docs.mkdir(parents=True)
    (docs / "a.sav").write_bytes(b"LUD_A")
    (docs / "c.sav").write_bytes(b"LUD_C")
    (pfx / "drive_c" / "users" / "steamuser" / "Documents" / "c.sav").write_bytes(b"OLD_C")
    (bk / "mapping.yaml").write_text(
        "name: RollGame\ndrives:\n  drive-C: \"C:\"\nbackups:\n  - name: \".\"\n    files:\n"
        f"      \"C:/Users/me/Documents/a.sav\":\n        hash: {_sha1(b'LUD_A')}\n        size: 5\n"
        f"      \"C:/Users/me/Documents/c.sav\":\n        hash: {_sha1(b'LUD_C')}\n        size: 5\n"
        "    children: []\n",
        encoding="utf-8",
    )
    real_replace = save_sync.os.replace

    def fail_on_second_target(src: object, dst: object) -> None:
        dst_path = Path(os.fspath(dst))  # type: ignore[arg-type]
        if dst_path.name == "c.sav" and ".bak.tmp" not in str(src):
            raise OSError("simulated ENOSPC")
        real_replace(src, dst)  # type: ignore[arg-type]

    with mock.patch.object(save_sync.os, "replace", side_effect=fail_on_second_target):
        with pytest.raises(OSError) as lud_err:
            lds.import_ludusavi(bk, pfx, "RollGame", home=tmp_path / "home", dest_root=snaps)
    assert target_a.read_bytes() == b"OLD_A"
    assert (pfx / "drive_c" / "users" / "steamuser" / "Documents" / "c.sav").read_bytes() == b"OLD_C"
    assert "safety snapshot:" in str(lud_err.value)


def test_a35_rotation_preserves_safety_and_import_zips_and_pull_uses_keep(tmp_path: Path) -> None:
    snap_dir = tmp_path / "snaps" / "game"
    snap_dir.mkdir(parents=True)
    pre_res = snap_dir / "20260101-000001-pre-restore.zip"
    pre_imp = snap_dir / "20260101-000002-pre-import.zip"
    lud_imp = snap_dir / "20260101-000003-ludusavi-import.zip"
    n1 = snap_dir / "20260101-000004-manual.zip"
    n2 = snap_dir / "20260101-000005-manual.zip"
    for idx, p in enumerate((pre_res, pre_imp, lud_imp, n1, n2)):
        p.write_bytes(b"z")
        os.utime(p, (1000 + idx, 1000 + idx))

    save_sync._rotate_snapshots(snap_dir, max_keep=1)
    assert pre_res.is_file()
    assert pre_imp.is_file()
    assert lud_imp.is_file()
    assert not n1.exists()
    assert n2.is_file()

    # Verify pull_game_saves passes max_keep through to snapshot_prefix_saves.
    sync_root = tmp_path / "sync"
    src_pfx = tmp_path / "src_pfx"
    (src_pfx / "drive_c" / "users" / "steamuser" / "Documents").mkdir(parents=True)
    (src_pfx / "drive_c" / "users" / "steamuser" / "Documents" / "s.sav").write_bytes(b"remote")
    save_sync.push_game_saves("KeepGame", src_pfx, sync_root)
    dst_pfx = tmp_path / "dst_pfx"
    (dst_pfx / "drive_c" / "users" / "steamuser" / "Documents").mkdir(parents=True)
    (dst_pfx / "drive_c" / "users" / "steamuser" / "Documents" / "s.sav").write_bytes(b"local")
    with mock.patch.object(save_sync, "snapshot_prefix_saves", wraps=save_sync.snapshot_prefix_saves) as spy:
        save_sync.pull_game_saves("KeepGame", dst_pfx, sync_root, snapshots_root=tmp_path / "s", max_keep=7)
    assert spy.call_args.kwargs["max_keep"] == 7


def test_a36_concurrent_snapshot_and_index_updates_create_distinct_zips(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    save = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "s.sav"
    save.parent.mkdir(parents=True)
    save.write_bytes(b"base")
    snaps = tmp_path / "snaps"

    def worker(idx: int) -> Path | None:
        return save_sync.snapshot_prefix_saves(
            pfx,
            "RaceGame",
            "manual",
            dest_root=snaps,
            max_keep=10,
            steam_appid=42,
            extra_dirs=(("steamcloud", tmp_path / "empty_cloud"),),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(worker, range(4)))
    valid = [r for r in results if r is not None]
    assert len(valid) == 4
    assert len({r.name for r in valid}) == 4
    snap_dir = save_sync.snapshot_dir_for("RaceGame", snaps, prefix_dir=pfx)
    idx_data = json.loads((snap_dir / ".index.json").read_text(encoding="utf-8"))
    assert len(idx_data.get("steamcloud_appids", {})) == 4


def test_a38_non_proton_user_ci_file_var_home_and_windows_steamcloud(tmp_path: Path) -> None:
    # 1. Non-Proton prefix (users/alex) + case-preserving overwrite on Save.dat
    pfx = tmp_path / "lutris_pfx"
    target_save = pfx / "drive_c" / "users" / "alex" / "Documents" / "MyGame" / "Save.dat"
    target_save.parent.mkdir(parents=True)
    target_save.write_bytes(b"old")

    snap = tmp_path / "s.zip"
    with zipfile.ZipFile(snap, "w") as zf:
        zf.writestr("snap/users/steamuser/Documents/MyGame/save.dat", b"from-snap")

    save_sync._restore_saves_archive(snap, pfx, None)
    assert target_save.read_bytes() == b"from-snap"
    assert not (pfx / "drive_c" / "users" / "steamuser").exists()

    # 2. _ci_path case-insensitivity only matches files when match_file=True
    home = tmp_path / "home"
    (home / ".config" / "G").mkdir(parents=True)
    (home / ".config" / "G" / "Config.ini").write_bytes(b"upper")
    assert save_sync._ci_path(home, (".config", "G", "config.ini"), match_file=False) == (".config", "G", "config.ini")
    assert save_sync._ci_path(
        pfx / "drive_c", ("users", "alex", "Documents", "MyGame", "save.dat"), match_file=True
    )[-1] == "Save.dat"

    # 3. _target_for ignores Unix paths under /home/<u1> and /var/home/<u2>
    local_home = Path("/var/home/alex")
    assert lds._target_for("", ("home", "deck", ".local", "share", "G", "s.sav"), local_home) is None
    assert lds._target_for("", ("var", "home", "bazzite", ".config", "G", "s.sav"), local_home) is None

    # 4. _snapshot_target captures Windows Steam userdata cloud files
    assert lds._snapshot_target(
        "C:", ("Program Files (x86)", "Steam", "userdata", "123", "311340", "remote", "slot1.dat")
    ) == ("steamcloud", ("slot1.dat",))


def test_a40_m32_fast_header_reader_yaml_backslash_and_dedup(tmp_path: Path) -> None:
    bk_root = tmp_path / "lud_root"
    game_bk = bk_root / "My_Game"
    (game_bk / "drive-C" / "Users" / "Alice" / "Documents").mkdir(parents=True)
    (game_bk / "drive-C" / "Users" / "Bob" / "Documents").mkdir(parents=True)
    d1 = b"alice-data"
    d2 = b"bob-data"
    (game_bk / "drive-C" / "Users" / "Alice" / "Documents" / "slot.sav").write_bytes(d1)
    (game_bk / "drive-C" / "Users" / "Bob" / "Documents" / "slot.sav").write_bytes(d2)
    (game_bk / "mapping.yaml").write_text(
        "---\n"
        'name: "My: Game"\n'
        "drives:\n"
        '  drive-C: "C:"\n'
        "backups:\n"
        '  - name: "."\n'
        "    files:\n"
        "      C:/Users/Alice/Documents/slot.sav:\n"
        f"        hash: {_sha1(d1)}\n"
        f"        size: {len(d1)}\n"
        "      C:/Users/Bob/Documents/slot.sav:\n"
        f"        hash: {_sha1(d2)}\n"
        f"        size: {len(d2)}\n"
        "    children: []\n",
        encoding="utf-8",
    )

    with mock.patch.object(lds, "parse_yaml", side_effect=AssertionError("must not full-parse YAML")):
        assert lds.read_mapping_name(game_bk) == "My: Game"
        assert lds.list_backup_games(bk_root) == [("My: Game", game_bk)]
        assert lds.find_game_folder(bk_root, "my game") == game_bk

    # Colliding normalized targets must not emit duplicate ZIP arcnames.
    snaps = tmp_path / "snaps"
    snap, stored, skipped, _ = lds.import_ludusavi_to_snapshot(game_bk, home=tmp_path / "h", dest_root=snaps)
    assert snap is not None and stored == 1 and skipped == 1
    with zipfile.ZipFile(snap) as zf:
        assert len(zf.namelist()) == len(set(zf.namelist())) == 1

    # Double-quoted wrapped explicit key ending in '\' must continue without extra space.
    yaml_text = (
        "name: G\n"
        "backups:\n"
        "  - name: .\n"
        "    files:\n"
        '      ? "C:/Users/deck/AppData/Roaming/My Game/Long\\\n'
        '        Name/slot.sav"\n'
        "      : size: 1\n"
    )
    parsed = lds.parse_yaml(yaml_text)
    assert "C:/Users/deck/AppData/Roaming/My Game/LongName/slot.sav" in parsed["backups"][0]["files"]


def test_dialog_ludusavi_setting_dir_and_export_overwrite_confirmation(tmp_path: Path) -> None:
    from PySide6.QtCore import QSettings

    root_bk = tmp_path / "Ludusavi"
    game_bk = root_bk / "MyGame"
    game_bk.mkdir(parents=True)
    (game_bk / lds.MAPPING_FILE).write_text("name: MyGame\nbackups: []\n", encoding="utf-8")

    # Picking either root or the game subfolder normalizes LUDUSAVI_DIR_KEY to backup root.
    assert ssd._ludusavi_import_setting_dir(game_bk) == str(root_bk)
    assert ssd._ludusavi_import_setting_dir(root_bk) == str(root_bk)

    from PySide6.QtWidgets import QApplication

    from home2play import ui

    app = QApplication.instance() or QApplication([])
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "users" / "steamuser" / "Documents").mkdir(parents=True)
    (pfx / "drive_c" / "users" / "steamuser" / "Documents" / "s.sav").write_bytes(b"s1")
    with (
        mock.patch.object(ui, "QSettings", return_value=QSettings(str(tmp_path / "p.ini"), QSettings.Format.IniFormat)),
        mock.patch.object(ui.MainWindow, "_refresh_games"),
        mock.patch.object(ui.MainWindow, "_redetect_steam"),
        mock.patch.object(ssd, "list_save_archives", return_value=[]),
    ):
        win = ui.MainWindow(app)
        try:
            row = ssd.SaveRow(
                "mygame",
                "MyGame",
                ssd.SaveTarget("MyGame", pfx, None, None, None),
                0,
                0.0,
                0,
            )
            with (
                mock.patch.object(ssd, "_selected_row", return_value=row),
                mock.patch.object(ssd, "_pick_dir_async", side_effect=lambda _p, _t, _d, cb: cb(str(root_bk))),
                mock.patch.object(ssd.QMessageBox, "exec", return_value=ssd.QMessageBox.StandardButton.No) as box_exec,
                mock.patch.object(ssd, "_run") as run_mock,
            ):
                ssd._ludusavi_pick(win, export=True)
                assert box_exec.called
                run_mock.assert_not_called()
        finally:
            for w in list(win._active_workers):
                w.wait(5000)
            win.close()
            win.deleteLater()
            app.processEvents()


@pytest.mark.parametrize("app", ["home2play", "DeckInstall"])  # this version's run logs and earlier ones
def test_snapshot_after_play_reads_the_exit_line_of_both_log_formats(tmp_path: Path, app: str) -> None:
    prefix, _save = _prefix(tmp_path)
    log = tmp_path / "logs" / "run.log"
    log.parent.mkdir()
    log.write_text(f"== {app}: starting My Game\n== {app}: exit code 0 at now\n")
    assert save_sync.snapshot_after_play(prefix, "My Game", log, dest_root=tmp_path / "snaps") is not None


@pytest.mark.parametrize("appids", [(1, 2), (1, 1), (None, None)])
def test_local_history_isolated_by_installation(tmp_path: Path, appids, monkeypatch) -> None:
    root = tmp_path / "snapshots"
    monkeypatch.setattr(save_sync, "snapshots_dir", lambda: root)
    monkeypatch.setattr(save_sync, "default_saves_dir", lambda: tmp_path)
    targets = []
    copies = []
    for n, appid in enumerate(appids):
        prefix, _ = _prefix(tmp_path / str(n), str(n).encode())
        targets.append(ssd.SaveTarget("Twin", prefix, None, appid, None))
        copies.append(save_sync.auto_snapshot(prefix, "Twin", "manual", steam_appid=appid, keep=1))
    save_sync.prune_all_snapshots(1, saves_dir=tmp_path)
    assert copies[0].exists() and copies[1].exists()
    rows = ssd.build_save_rows(targets, save_sync.list_save_archives(tmp_path))
    assert [row.snapshots for row in rows] == [1, 1]
    for n, row in enumerate(rows):
        assert [entry.path for entry in ssd._snapshots_of(row.slug)] == [copies[n]]


@pytest.mark.parametrize("last", ["== home2play: starting Replay", "== home2play: exit code 1 at now"])
def test_after_play_requires_last_successful_exit(tmp_path: Path, last: str) -> None:
    prefix, _ = _prefix(tmp_path)
    log = tmp_path / "run.log"
    log.write_text("== home2play: exit code 0 at earlier\n" + last + "\n")
    assert save_sync.snapshot_after_play(prefix, "Replay", log, dest_root=tmp_path / "snap") is None


def test_session_end_queues_only_managed_games_and_respects_settings(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QApplication

    from home2play import ui

    app = QApplication.instance() or QApplication([])
    root = tmp_path / "snapshots"
    monkeypatch.setattr(save_sync, "snapshots_dir", lambda: root)
    monkeypatch.setattr(standalone, "game_logs_root", lambda: tmp_path / "logs")
    monkeypatch.setattr(ui.MainWindow, "_redetect_steam", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    try:
        games = []
        for name in ("One", "Two"):
            d = tmp_path / name
            prefix, _ = _prefix(d)
            game = standalone.StandaloneGame(name, d, d / "x.exe", prefix, "", None, "", "", d / "run", d, uid=name)
            games.append(game)
            log = standalone.game_log_dir(game) / "run.log"
            log.parent.mkdir(parents=True)
            log.write_text("== home2play: exit code 0 at now\n")
        win._standalone_games = games
        win.settings.setValue(ssd.AFTER_PLAY_KEY, False)
        win._play.session_ended.emit(win._play_key("standalone", games[0]), 10)
        assert not win._after_play_running and not win._pending_after_play
        win.settings.setValue(ssd.AFTER_PLAY_KEY, True)
        win._begin_busy()
        win._play.session_ended.emit("external:other", 10)
        assert not win._pending_after_play
        for game in games:
            win._play.session_ended.emit(win._play_key("standalone", game), 10)
        assert len(win._pending_after_play) == 2 and not root.exists()
        win._end_busy()
        _wait(app, lambda: not win._after_play_running and not win._active_workers)
        assert len(list(root.glob("*/*.zip"))) == 2
    finally:
        win.close()
        app.processEvents()


@pytest.mark.parametrize("rotated", [False, True])
def test_restart_while_copying_does_not_rotate_last_good_save(tmp_path: Path, monkeypatch, rotated: bool) -> None:
    prefix, save = _prefix(tmp_path)
    root = tmp_path / "snapshots"
    old = save_sync.auto_snapshot(prefix, "Game", "manual", dest_root=root)
    assert old
    save.write_bytes(b"new")
    log = tmp_path / "run.log"
    log.write_text("== home2play: exit code 0 at now\n")
    verify = save_sync._snapshot_matches

    def relaunch(*args):
        if rotated:
            log.rename(tmp_path / "run.1.log")
        else:
            log.write_text("== home2play: starting Game\n")
        return verify(*args)

    monkeypatch.setattr(save_sync, "_snapshot_matches", relaunch)
    assert save_sync.snapshot_after_play(prefix, "Game", log, keep=1, dest_root=root) is None
    assert _zips(old.parent) == [old]


def test_library_defers_size_reads_and_background_art_is_non_modal(tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    from home2play import ui, ui_flow_install, ui_flow_library

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(ui.MainWindow, "_redetect_steam", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    try:
        win._initial_scan_pending = False
        win._library_loaded = True
        game = standalone.StandaloneGame("Test", tmp_path, tmp_path / "x", tmp_path / "p", "", None, "", "", tmp_path, tmp_path)
        measure = Mock(wraps=ui_flow_library.compute_library_sizes)
        monkeypatch.setattr(ui_flow_library, "compute_library_sizes", measure)
        win._apply_shortcuts_data(None, [], [game], [], "")
        win._apply_shortcuts_data(None, [], [game], [], "")
        win._play.prepare("pending", "Test")
        loop = QEventLoop()
        QTimer.singleShot(300, loop.quit)
        loop.exec()
        assert not measure.called
        win._play.cancel("pending")
        _wait(app, lambda: measure.called and win._library_size_worker is None, timeout=3)
        assert measure.call_count == 1
        win._search_req_id = win._auto_search_id = 10
        with mock.patch.object(ui_flow_install.PlainMessageBox, "warning") as warning:
            win._on_steam_search_failed(10, "offline")
            assert "offline" in win.status_label.text() and not warning.called
            win._search_req_id = 11
            win._on_steam_search_failed(11, "offline")
            warning.assert_called_once()
    finally:
        win.close()
        app.processEvents()


@pytest.mark.parametrize("files", [1, 4])
def test_save_limit_message_distinguishes_one_byte_overflow(files: int) -> None:
    limit = 512 * 1024**2
    items = [(f"slot{i}.sav", limit) for i in range(files)]
    save_sync.check_save_limits(items)
    if files == 1:
        items[0] = ("slot0.sav", limit + 1)
    else:
        items.append(("extra.sav", 1))
    with pytest.raises(RuntimeError) as exc:
        save_sync.check_save_limits(items)
    assert "+ 1 B" in str(exc.value)


def _steam_win(tmp_path: Path, monkeypatch):
    from PySide6.QtWidgets import QApplication

    from home2play import ui

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(save_sync, "snapshots_dir", lambda: tmp_path / "snapshots")
    monkeypatch.setattr(ui.MainWindow, "_redetect_steam", lambda self: None)
    win = ui.MainWindow(app, smoke=True)
    d = tmp_path / "Game"
    prefix, save = _prefix(d, b"v1")
    game = standalone.StandaloneGame("Game", d, d / "x.exe", prefix, "", 4242, "", "", d / "run", d, uid="g")
    win._library_steam_games = {4242: game}
    return app, win, save


def test_steam_session_end_snapshots_by_content_without_run_log(tmp_path: Path, monkeypatch) -> None:
    app, win, save = _steam_win(tmp_path, monkeypatch)
    root = tmp_path / "snapshots"
    try:
        win.settings.setValue(ssd.AFTER_PLAY_KEY, True)
        win._play.steam_session_ended.emit("steam:4242")
        _wait(app, lambda: not win._after_play_running and not win._active_workers)
        assert len(list(root.glob("*/*.zip"))) == 1
        win._play.steam_session_ended.emit("steam:4242")  # nothing changed: no duplicate copy
        _wait(app, lambda: not win._after_play_running and not win._active_workers)
        assert len(list(root.glob("*/*.zip"))) == 1
        save.write_bytes(b"v2")
        win._play.steam_session_ended.emit("steam:4242")
        _wait(app, lambda: not win._after_play_running and not win._active_workers)
        assert len(list(root.glob("*/*.zip"))) == 2
        win._play.steam_session_ended.emit("steam:unknown")  # malformed key: ignored
        assert not win._pending_after_play
        win.settings.setValue(ssd.AFTER_PLAY_KEY, False)
        save.write_bytes(b"v3")
        win._play.steam_session_ended.emit("steam:4242")
        assert len(list(root.glob("*/*.zip"))) == 2
    finally:
        win.close()
        app.processEvents()


def test_first_saves_refresh_catches_up_steam_sessions_played_while_closed(tmp_path: Path, monkeypatch) -> None:
    app, win, save = _steam_win(tmp_path, monkeypatch)
    root = tmp_path / "snapshots"
    try:
        win.settings.setValue(ssd.AFTER_PLAY_KEY, True)
        win._steam_catchup_done = False
        ssd.refresh_saves_page(win, scan_sources=False)
        assert win._steam_catchup_done
        _wait(app, lambda: not win._after_play_running and not win._active_workers)
        assert len(list(root.glob("*/*.zip"))) == 1
        save.write_bytes(b"v2")
        ssd.refresh_saves_page(win, scan_sources=False)  # only once per start
        _wait(app, lambda: not win._after_play_running and not win._active_workers)
        assert len(list(root.glob("*/*.zip"))) == 1
    finally:
        win.close()
        app.processEvents()


def test_saves_banner_state_logic(tmp_path: Path) -> None:
    from home2play.i18n import tr

    t1 = ssd.SaveTarget("Alpha", tmp_path / "pfx1", None, None, None)
    t2 = ssd.SaveTarget("Beta", tmp_path / "pfx2", None, None, None)
    r1_no_snap = ssd.SaveRow("alpha", "Alpha", t1, 0, 0.0, 0)
    r2_no_snap = ssd.SaveRow("beta", "Beta", t2, 0, 0.0, 0)
    r1_snap = ssd.SaveRow("alpha", "Alpha", t1, 1, 100.0, 512)

    # No saves anywhere -> plain text ("empty")
    assert ssd.compute_saves_banner_state([], {})[0] == "empty"
    assert ssd.compute_saves_banner_state([r1_no_snap], {})[0] == "empty"

    # All games with saves have a copy -> ok
    kind, title, text = ssd.compute_saves_banner_state([r1_snap, r2_no_snap], {})
    assert kind == "ok"
    assert title == tr("saves.banner_ok_title")
    assert "1" in text and "2" in text

    # Game with saves on disk and no copy -> warn
    kind_w1, title_w1, text_w1 = ssd.compute_saves_banner_state(
        [r1_snap, r2_no_snap], {ssd._target_size_key(t2): 256},
    )
    assert kind_w1 == "warn"
    assert title_w1 == tr("saves.banner_warn_title")
    assert text_w1 == tr("saves.banner_warn_one")

    kind_w2, _, text_w2 = ssd.compute_saves_banner_state(
        [r1_no_snap, r2_no_snap],
        {ssd._target_size_key(t1): 128, ssd._target_size_key(t2): 256},
    )
    assert kind_w2 == "warn"
    assert text_w2 == tr("saves.banner_warn_many", count=2)


def test_saves_page_redesign_controls(tmp_path: Path, monkeypatch) -> None:
    from home2play import ui
    from home2play.ui_kit import Collapsible

    app, win, _save = _steam_win(tmp_path, monkeypatch)
    try:
        # Default table shows only Game (0), Last copy (3), State (6)
        assert not win.saves_list.isColumnHidden(0)
        assert not win.saves_list.isColumnHidden(3)
        assert not win.saves_list.isColumnHidden(6)
        for col in (1, 2, 4, 5):
            assert win.saves_list.isColumnHidden(col)

        # Toggling Show details reveals the extra columns
        win.btn_saves_details.setChecked(True)
        for col in (1, 2, 4, 5):
            assert not win.saves_list.isColumnHidden(col)

        # More menus hold Export, Network backups, and Import
        assert win.btn_games_more.menu() is not None
        assert win.act_save_export in win.btn_games_more.menu().actions()
        assert win.btn_devices_more.menu() is not None
        assert win.act_save_import in win.btn_devices_more.menu().actions()

        # Automatic copies section is collapsed by default
        collapsibles = win.stack.widget(ui.PAGE_SAVES).findChildren(Collapsible)
        assert len(collapsibles) == 1
        assert not collapsibles[0].toggle.isChecked()
        assert collapsibles[0].isAncestorOf(win.spin_save_keep)
    finally:
        win.close()
        app.processEvents()
