"""Snapshots filed under the plain game name join the installed game's row (no duplicate line)."""

from __future__ import annotations

from pathlib import Path

from home2play.save_sync import SaveArchiveEntry, snapshot_dir_for
from home2play.ui_dialogs.save_sync_dialog import SaveTarget, build_save_rows


def _entry(slug: str, name: str, mtime: float) -> SaveArchiveEntry:
    return SaveArchiveEntry(
        path=Path("/x") / slug / name, kind="save_snapshot", label="", game_slug=slug, mtime=mtime, size_bytes=10,
    )


def test_plain_name_folder_joins_the_installed_game(tmp_path: Path) -> None:
    prefix = tmp_path / "pfx"
    prefix.mkdir()
    target = SaveTarget("Bzzzt", prefix, None, None, None)
    own = snapshot_dir_for("Bzzzt", prefix_dir=prefix).name
    rows = build_save_rows([target], [_entry(own, "a.zip", 2.0), _entry("bzzzt", "b.zip", 1.0)])
    assert len(rows) == 1
    assert rows[0].snapshots == 2


def test_same_name_games_do_not_adopt_the_plain_folder(tmp_path: Path) -> None:
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    targets = [SaveTarget("Bzzzt", a, None, None, None), SaveTarget("Bzzzt", b, None, None, None)]
    rows = build_save_rows(targets, [_entry("bzzzt", "b.zip", 1.0)])
    assert len(rows) == 3
    assert [r.snapshots for r in rows if r.target is None] == [1]
