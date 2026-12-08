from __future__ import annotations

from pathlib import Path

from home2play import save_sync, save_sync_repo
from home2play.ui_workers_maint import OldSaveNotice, find_old_save_notices


def test_notice_reports_only_older_complete_revisions_without_writing(tmp_path: Path, monkeypatch) -> None:
    state = tmp_path / "repo-state"
    monkeypatch.setattr(save_sync_repo, "_state_dir", lambda: state)
    root = tmp_path / "network-copy"
    prefix = tmp_path / "wine"
    save = prefix / "drive_c/users/steamuser/Documents/Example/save.dat"
    save.parent.mkdir(parents=True)
    for n in range(5):
        save.write_bytes(f"completed save {n}".encode())
        assert save_sync.push_game_saves("Example", prefix, root) is not None
    revisions = sorted(root.glob("*/revs/*.zip"), key=lambda p: save_sync_repo.read_revision(p).created_at)
    assert len(revisions) == 5
    (revisions[0].parent / "04feb.zip").write_bytes(b"broken revision")
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    notices = find_old_save_notices(
        (("maint.old_saves_lan", root), ("maint.old_saves_folder", root)),
        cancelled=lambda: False,
    )
    assert notices == [OldSaveNotice("maint.old_saves_lan", root, 2,
                                    sum(r.stat().st_size for r in revisions[:2]))]
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert find_old_save_notices((("maint.old_saves_lan", root),), cancelled=lambda: True) == []


def test_notice_does_not_initialize_offline_or_unknown_folders(tmp_path: Path) -> None:
    missing = tmp_path / "not-mounted"
    unmarked = tmp_path / "empty-mount-point"
    unmarked.mkdir()
    other = tmp_path / "unsupported-format"
    other.mkdir()
    (other / save_sync_repo.ROOT_MARKER).write_text('{"format": 99}')
    linked = tmp_path / "symlink"
    linked.symlink_to(unmarked, target_is_directory=True)
    assert find_old_save_notices(
        tuple(("maint.old_saves_folder", root) for root in (missing, unmarked, other, linked)),
        cancelled=lambda: False,
    ) == []
    assert not missing.exists() and not list(unmarked.iterdir())
    assert (other / save_sync_repo.ROOT_MARKER).read_text() == '{"format": 99}'


def test_notice_bypasses_navigation_and_opens_existing_review(tmp_path: Path, monkeypatch) -> None:
    from unittest.mock import Mock

    from home2play.ui_dialogs import save_sync_dialog
    from home2play.ui_maintenance import _review_old_saves

    open_dialog = Mock()
    monkeypatch.setattr(save_sync_dialog, "open_save_sync_dialog", open_dialog)
    win = Mock()
    _review_old_saves(win, tmp_path)
    open_dialog.assert_called_once_with(win, folder_override=tmp_path, review_old_versions=True)
