"""Interrupted installs and cleanup use the same durable state as startup recovery."""

from __future__ import annotations

import errno
import json
import os
import select
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit, QPushButton, QWidget

from home2play import (
    cleanup,
    cleanup_exec,
    fsutil,
    i18n,
    library,
    operations,
    standalone,
    standalone_install,
    standalone_launch,
    standalone_model,
    ui_maintenance,
)
from home2play.manifest import MANIFEST_V2
from home2play.ui_cards import format_size_bytes


class PowerLoss(BaseException):
    """Simulate termination without application-level exception handling."""


@pytest.mark.parametrize(
    ("fail_after", "committed"),
    [
        ("move_dir_safely", False),
        ("resolve_game_icon", False),
        ("_write_game_launcher", False),
        ("_write_manifest", True),
        ("_register_standalone_game", True),
        ("record_game", True),
        ("_write_desktop_file", True),
        ("record_receipt", True),
        ("completed", True),
    ],
)
def test_install_replays_each_commit_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_after: str, committed: bool,
) -> None:
    lib = library.ensure_library(tmp_path / "library")
    source = tmp_path / "download"
    source.mkdir()
    original = {"game.exe": b"game data", "launch.sh": b"original script", ".deckinstall_icon.png": b"old image"}
    for name, content in original.items():
        (source / name).write_bytes(content)
    icon = tmp_path / "custom.png"
    icon.write_bytes(b"new image")
    desktop = tmp_path / "desktop"
    monkeypatch.setattr(standalone_model, "get_desktop_dir", lambda: desktop)

    if fail_after == "completed":
        write = standalone.write_journal

        def stop_at_completion(journal: Path, state: dict, step: str) -> None:
            write(journal, state, step)
            if step == "completed":
                raise PowerLoss

        patch = mock.patch.object(standalone_install, "write_journal", side_effect=stop_at_completion)
    else:
        _owner = {
            "resolve_game_icon": standalone_launch,
            "_write_game_launcher": standalone_launch,
            "_write_manifest": standalone_model,
            "_register_standalone_game": standalone_model,
            "record_game": standalone_install,
            "_write_desktop_file": standalone_install,
            "record_receipt": standalone_install,
            "move_dir_safely": standalone_install,
        }.get(fail_after, standalone)
        original_function = getattr(_owner, fail_after)

        def stop_after(*args, **kwargs) -> None:
            original_function(*args, **kwargs)
            raise PowerLoss

        patch = mock.patch.object(_owner, fail_after, side_effect=stop_after)

    with patch, pytest.raises(PowerLoss):
        standalone.install_standalone_game(
            "My Game", source / "game.exe", source, library=lib, icon_path=icon, create_desktop_shortcut=True,
        )
    target = lib.games_dir / "My Game"
    assert not source.exists() and target.is_dir()
    assert operations.reconcile_operations() == (1, [])
    assert operations.reconcile_operations() == (0, [])
    assert not list(lib.games_dir.glob(".deckinstall-move-*"))
    assert not [p for p in operations.journal_dir("install").iterdir() if p.name != ".lock"]

    receipts = operations.list_receipts()
    if committed:
        assert not source.exists()
        assert (target / "game.exe").read_bytes() == original["game.exe"]
        game = standalone._load_manifest(target / MANIFEST_V2)
        assert game is not None
        assert game.desktop_file.is_file() and (desktop / "My Game.desktop").is_file()
        assert standalone._library_index_path(target).is_file()
        assert library.read_library_file(lib.root)["games"][0]["id"] == game.uid
        assert game.meta["launch_script_backup"].read_bytes() == original["launch.sh"]
        assert (target / ".deckinstall_icon.png").read_bytes() == b"new image"
        assert len(receipts) == 1 and receipts[0]["type"] == "install"
        assert receipts[0]["total_bytes"] == sum(map(len, original.values()))
    else:
        assert {path.name: path.read_bytes() for path in source.iterdir()} == original
        assert not target.exists()
        assert not list(lib.prefixes_dir.iterdir())
        assert not list(lib.caches_dir.iterdir())
        assert receipts == []


def test_install_requires_a_journal_before_moving_files(tmp_path: Path) -> None:
    lib = library.ensure_library(tmp_path / "library")
    source = tmp_path / "download"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(b"original")
    with mock.patch.object(operations, "atomic_write_text", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            standalone.install_standalone_game("Game", exe, source, library=lib)
    assert exe.read_bytes() == b"original"
    assert not list(lib.games_dir.iterdir())
    assert not list(lib.prefixes_dir.iterdir())
    assert operations.list_receipts() == []


def test_recovery_preserves_the_menu_shortcut_path_after_slug_collision(tmp_path: Path) -> None:
    lib = library.ensure_library(tmp_path / "library")
    apps = standalone.get_applications_dir()
    apps.mkdir(parents=True)
    foreign = apps / "deckinstall-game.desktop"
    foreign.write_text("Name=Other Game")
    source = lib.games_dir / "Game"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(b"original")
    with mock.patch.object(standalone_model, "_register_standalone_game", side_effect=PowerLoss), pytest.raises(PowerLoss):
        standalone.install_standalone_game("Game", exe, source, library=lib)
    assert operations.reconcile_operations() == (1, [])
    game = standalone._load_manifest(source / MANIFEST_V2)
    assert game is not None and game.desktop_file != foreign and game.desktop_file.is_file()
    assert foreign.read_text() == "Name=Other Game"


@pytest.mark.parametrize("commit", [False, True])
@pytest.mark.parametrize("single", [False, True])
def test_cross_device_install_keeps_original_until_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit: bool, single: bool,
) -> None:
    lib = library.ensure_library(tmp_path / "library")
    source = tmp_path / "download"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(b"complete")
    (source / "other").write_bytes(b"keep")
    move_source = exe if single else source
    rename = os.rename

    def cross_device(src, dst, *args, **kwargs):
        if src == move_source:
            raise OSError(errno.EXDEV, "cross-device link")
        return rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(fsutil.os, "rename", cross_device)
    monkeypatch.setattr(fsutil, "sync_filesystem", lambda _path: None)
    fail_at = "_register_standalone_game" if commit else "_write_manifest"
    with mock.patch.object(standalone_model, fail_at, side_effect=PowerLoss), pytest.raises(PowerLoss):
        standalone.install_standalone_game("Game", exe, source, library=lib, single_exe_only=single)
    assert exe.read_bytes() == b"complete"
    target = lib.games_dir / "Game"
    assert (target / exe.name).read_bytes() == b"complete"
    assert operations.reconcile_operations() == (1, [])
    assert not list(lib.games_dir.glob(".deckinstall-move-*"))
    assert target.exists() == commit
    assert exe.exists() != commit
    assert (source / "other").exists() == (single or not commit)
    assert len(operations.list_receipts()) == int(commit)


def test_install_purges_unpublished_cross_device_staging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lib = library.ensure_library(tmp_path / "library")
    source = tmp_path / "download"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(b"original")

    def interrupted_move(_src, _dst, *, stage_dir, **_kwargs):
        stage_dir.mkdir()
        (stage_dir / "partial").write_bytes(b"copy")
        raise PowerLoss

    monkeypatch.setattr(standalone_install, "move_dir_safely", interrupted_move)
    with pytest.raises(PowerLoss):
        standalone.install_standalone_game("Game", exe, source, library=lib)
    assert list(lib.games_dir.glob(".deckinstall-move-*"))
    assert operations.reconcile_operations() == (1, [])
    assert exe.read_bytes() == b"original"
    assert not list(lib.games_dir.iterdir())


def test_existing_manifest_is_preserved_when_reinstall_does_not_commit(tmp_path: Path) -> None:
    lib = library.ensure_library(tmp_path / "library")
    source = lib.games_dir / "Game"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(b"game")
    game = standalone.install_standalone_game("Game", exe, source, library=lib)
    old_manifest = (source / MANIFEST_V2).read_bytes()
    old_launcher = game.launch_script.read_bytes()
    with mock.patch.object(standalone_model, "_write_manifest", side_effect=PowerLoss), pytest.raises(PowerLoss):
        standalone.install_standalone_game("Another Name", exe, source, library=lib)
    assert operations.reconcile_operations() == (1, [])
    assert (source / MANIFEST_V2).read_bytes() == old_manifest
    assert game.launch_script.read_bytes() == old_launcher
    assert len(operations.list_receipts()) == 1


def test_interrupted_extraction_purges_only_app_workspace(tmp_path: Path) -> None:
    user_dir = tmp_path / ".deckinstall_stage_user"
    user_dir.mkdir()
    with mock.patch.object(operations, "remove_path_or_tree", side_effect=PowerLoss), pytest.raises(PowerLoss):
        with operations.extraction_workspace(tmp_path, ".deckinstall_stage_") as workspace:
            assert len(list(operations.journal_dir("extract").glob("*.json"))) == 1
            (workspace / "partial").write_bytes(b"extract")
    assert workspace.exists()
    assert operations.reconcile_operations() == (1, [])
    assert not workspace.exists() and user_dir.exists()


@pytest.mark.parametrize("failure", ["after_rename", "during_purge", "after_purge"])
def test_cleanup_recovers_and_records_actual_removals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    candidates = []
    for name, size in (("log", 13), ("Temp", 22)):
        path = tmp_path / name
        path.mkdir()
        (path / "junk").write_bytes(b"x" * size)
        candidates.append(cleanup.CleanupCandidate("Prefix Cache", name, path, size, False))
    monkeypatch.setattr(cleanup_exec, "find_cleanup_candidates", lambda *_a, **_kw: candidates)

    if failure == "after_rename":
        write = cleanup.write_journal

        def stop_after_rename(journal: Path, state: dict, step: str) -> None:
            if state["items"][-1]["status"] == "staged":
                raise PowerLoss
            write(journal, state, step)

        patch = mock.patch.object(cleanup_exec, "write_journal", side_effect=stop_after_rename)
    else:
        remove = cleanup.remove_path_or_tree

        def stop_purge(path: Path, **kwargs) -> None:
            if failure == "after_purge":
                remove(path, **kwargs)
            else:
                (path / "junk").unlink()
            raise PowerLoss

        patch = mock.patch.object(cleanup_exec, "remove_path_or_tree", side_effect=stop_purge)
    with patch, pytest.raises(PowerLoss):
        cleanup.delete_cleanup_candidates_checked(candidates=candidates)

    assert not candidates[0].path.exists()
    assert list(tmp_path.glob(".deckinstall-trash-*"))
    assert operations.reconcile_operations() == (1, [])
    assert operations.reconcile_operations() == (0, [])
    assert not list(tmp_path.glob(".deckinstall-trash-*"))
    first, temp = candidates
    expected = [{"path": str(first.path), "bytes": 13, "action": "removed"}]
    if failure != "after_rename":
        expected.append({"path": str(temp.path), "bytes": 22, "action": "removed"})
        assert temp.path.is_dir() and not list(temp.path.iterdir())
    else:
        assert (temp.path / "junk").is_file()
    receipt, = operations.list_receipts()
    assert receipt["type"] == "cleanup"
    assert receipt["items"] == expected
    assert receipt["total_bytes"] == sum(i["bytes"] for i in expected)


def test_cleanup_records_direct_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "temp.log"
    target.write_bytes(b"data")
    candidate = cleanup.CleanupCandidate("Logs", target.name, target, 4, False)
    monkeypatch.setattr(cleanup_exec, "find_cleanup_candidates", lambda *_a, **_kw: [candidate])
    with mock.patch.object(Path, "rename", side_effect=OSError(errno.EXDEV, "cross-device link")):
        assert cleanup.delete_cleanup_candidates_checked(candidates=[candidate]) == (1, 4, [])
    assert not target.exists()
    assert not list(tmp_path.glob(".deckinstall-trash-*"))
    assert operations.list_receipts()[0]["items"] == [
        {"path": str(target), "bytes": 4, "action": "removed_directly"},
    ]


def test_receipt_history_is_bounded_idempotent_and_atomic() -> None:
    item = operations.ReceiptItem(path="/example", action="removed", bytes=1024)
    for n in range(103):
        operations.record_receipt(str(n), "cleanup", "cleanup", [item])
    operations.record_receipt("102", "cleanup", "cleanup", [item])
    assert [r["id"] for r in operations.list_receipts()] == [str(n) for n in range(102, 2, -1)]

    ledger = operations.receipts_path()
    before = ledger.read_bytes()
    replace = os.replace

    def disk_full(src, dst):
        if dst == ledger:
            assert Path(src).parent == ledger.parent
            assert ledger.read_bytes() == before
            raise OSError("disk full")
        replace(src, dst)

    with mock.patch.object(fsutil.os, "replace", side_effect=disk_full), pytest.raises(OSError, match="disk full"):
        operations.record_receipt("failed", "cleanup", "cleanup", [item])
    assert ledger.read_bytes() == before
    assert not list(ledger.parent.glob("*.tmp"))


def test_receipt_writers_merge_under_the_same_lock() -> None:
    item = operations.ReceiptItem(path="/example", action="removed", bytes=1)
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda n: operations.record_receipt(str(n), "cleanup", "cleanup", [item]), range(24)))
    assert {receipt["id"] for receipt in operations.list_receipts()} == {str(n) for n in range(24)}


def test_history_button_shows_latest_receipts_and_human_sizes() -> None:
    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win._remove_everything = lambda: None
    page = ui_maintenance.build_maintenance_page(win)
    operations.record_receipt("first", "cleanup", "cleanup", [
        operations.ReceiptItem(path="/example/old", action="removed", bytes=2048),
    ])
    operations.record_receipt("second", "install", "New Game", [
        operations.ReceiptItem(path="/example/new", action="moved", bytes=4096),
    ])
    i18n.set_language("pt_BR")
    # Rebuild after changing the locale, as on application restart.
    page.close()
    page = ui_maintenance.build_maintenance_page(win)
    button = page.findChild(QPushButton, "maintenanceHistory")
    assert button is not None and button.text() == "Histórico"
    button.click()
    app.processEvents()
    dialog = win.findChild(QDialog)
    assert dialog is not None and dialog.windowTitle() == "Histórico"
    text = dialog.findChild(QPlainTextEdit).toPlainText()
    assert text.index("New Game") < text.index("/example/old")
    assert format_size_bytes(4096, small_units=True) in text and format_size_bytes(2048, small_units=True) in text
    dialog.close()
    win.close()


def _uncommitted_install(tmp_path: Path) -> tuple[Path, Path, Path]:
    lib = library.ensure_library(tmp_path / "library")
    source = tmp_path / "download"
    source.mkdir()
    (source / "game.exe").write_bytes(b"payload")
    (source / "launch.sh").write_bytes(b"original script")
    with mock.patch.object(standalone_model, "_write_manifest", side_effect=PowerLoss), pytest.raises(PowerLoss):
        standalone.install_standalone_game("Game", source / "game.exe", source, library=lib)
    journal, = operations.journal_dir("install").glob("*.json")
    return journal, source, lib.games_dir / "Game"


@pytest.mark.parametrize("failure", ["unmounted", "permission"])
def test_unavailable_install_destination_keeps_everything_pending(tmp_path: Path, failure: str) -> None:
    journal, source, target = _uncommitted_install(tmp_path)
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    identity = standalone.path_identity

    def unavailable(path: Path) -> list[int] | None:
        if path == target.parent:
            if failure == "permission":
                raise PermissionError(errno.EACCES, "denied", path)
            return [0, 0]  # another filesystem at the original mount point
        return identity(path)

    with mock.patch.object(standalone_install, "path_identity", side_effect=unavailable):
        assert operations.reconcile_operations() == (0, [journal])
    assert journal.exists() and not source.exists()
    assert {p.name: p.read_bytes() for p in target.iterdir()} == before
    assert operations.reconcile_operations() == (1, [])
    assert (source / "game.exe").read_bytes() == b"payload"


@pytest.mark.parametrize("step", ["rollback_artifacts", "rollback_files"])
def test_install_rollback_can_itself_be_interrupted(tmp_path: Path, step: str) -> None:
    journal, source, target = _uncommitted_install(tmp_path)
    if step == "rollback_artifacts":
        copy = standalone.atomic_copy_file

        def stop_after_copy(src: Path, dst: Path) -> None:
            copy(src, dst)
            if dst == target / "launch.sh":
                raise PowerLoss

        patch = mock.patch.object(standalone_install, "atomic_copy_file", side_effect=stop_after_copy)
    else:
        rename = os.rename

        def stop_after_rename(src: Path, dst: Path) -> None:
            rename(src, dst)
            if src == target and dst == source:
                raise PowerLoss

        patch = mock.patch.object(standalone.os, "rename", side_effect=stop_after_rename)
    with patch, pytest.raises(PowerLoss):
        operations.reconcile_operations()
    assert json.loads(journal.read_text())["step"] == step
    assert operations.reconcile_operations() == (1, [])
    assert operations.reconcile_operations() == (0, [])
    assert {p.name: p.read_bytes() for p in source.iterdir()} == {
        "game.exe": b"payload", "launch.sh": b"original script",
    }
    assert not target.exists() and not journal.with_suffix("").exists()


@pytest.mark.parametrize("kind", ["install", "cleanup"])
@pytest.mark.parametrize("can_write", [True, False])
def test_receipt_corruption_does_not_reopen_committed_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, kind: str, can_write: bool,
) -> None:
    ledger = operations.receipts_path()
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(b'{"broken')
    if kind == "install":
        lib = library.ensure_library(tmp_path / "library")
        source = tmp_path / "download"
        source.mkdir()
        (source / "game.exe").write_bytes(b"payload")
        with mock.patch.object(standalone_install, "record_receipt", side_effect=PowerLoss), pytest.raises(PowerLoss):
            standalone.install_standalone_game("Game", source / "game.exe", source, library=lib)
        assert (lib.games_dir / "Game" / MANIFEST_V2).is_file()
        assert standalone._library_index_path(lib.games_dir / "Game").is_file()
    else:
        target = tmp_path / "game.log"
        target.write_bytes(b"data")
        item = cleanup.CleanupCandidate("Logs", target.name, target, 4, False)
        monkeypatch.setattr(cleanup_exec, "find_cleanup_candidates", lambda *_a, **_kw: [item])
        with mock.patch.object(cleanup_exec, "record_receipt", side_effect=PowerLoss), pytest.raises(PowerLoss):
            cleanup.delete_cleanup_candidates_checked(candidates=[item])
        assert not target.exists() and not list(tmp_path.glob(".deckinstall-trash-*"))
    assert operations.read_receipts() == ([], True)
    assert operations.list_receipts() == []

    write = operations.atomic_write_text

    def write_or_fail(path: Path, content: str) -> None:
        if not can_write and path == ledger:
            raise PermissionError(errno.EACCES, "denied", path)
        write(path, content)

    with mock.patch.object(operations, "atomic_write_text", side_effect=write_or_fail):
        assert operations.reconcile_operations() == (1, [])
    assert operations.reconcile_operations() == (0, [])
    assert ledger.with_suffix(".json.bad").read_bytes() == b'{"broken'
    if can_write:
        assert [receipt["type"] for receipt in operations.list_receipts()] == [kind]
    else:
        assert operations.list_receipts() == []
        assert "Could not record completed" in caplog.text


def test_history_explains_corrupt_receipts_in_portuguese(monkeypatch: pytest.MonkeyPatch) -> None:
    ledger = operations.receipts_path()
    ledger.parent.mkdir(parents=True)
    ledger.write_text('[{"id": "incomplete"}]')
    i18n.set_language("pt_BR")
    dialog = mock.Mock()
    monkeypatch.setattr(ui_maintenance, "show_text_dialog", dialog)
    ui_maintenance._show_maintenance_history(mock.Mock())
    assert "corrompido" in dialog.call_args.args[-1]
    assert "novo histórico" in dialog.call_args.args[-1]
    assert ledger.is_file() and not ledger.with_suffix(".json.bad").exists()
    operations.record_receipt("new", "install", "Game", [])
    assert [receipt["id"] for receipt in operations.list_receipts()] == ["new"]


def test_registered_install_finishes_when_source_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    lib = library.ensure_library(tmp_path / "library")
    source = tmp_path / "download"
    source.mkdir()
    (source / "game.exe").write_bytes(b"payload")
    rename = os.rename
    remove = standalone.remove_path_or_tree
    write = standalone.write_journal

    def cross_device(src: Path, dst: Path) -> None:
        if src == source:
            raise OSError(errno.EXDEV, "cross-device link")
        rename(src, dst)

    def stop_after_registration(journal: Path, state: dict, step: str) -> None:
        write(journal, state, step)
        if step == "registered":
            raise PowerLoss

    def deny_source(path: Path, **kwargs) -> None:
        if path == source:
            raise PermissionError(errno.EACCES, "denied", path)
        remove(path, **kwargs)

    monkeypatch.setattr(fsutil.os, "rename", cross_device)
    monkeypatch.setattr(fsutil, "sync_filesystem", lambda _path: None)
    with mock.patch.object(standalone_install, "write_journal", side_effect=stop_after_registration), pytest.raises(PowerLoss):
        standalone.install_standalone_game("Game", source / "game.exe", source, library=lib)
    assert (source / "game.exe").read_bytes() == b"payload"
    monkeypatch.setattr(standalone_install, "remove_path_or_tree", deny_source)
    with mock.patch.object(standalone_install, "_register_install", side_effect=AssertionError("already registered")):
        assert operations.reconcile_operations() == (1, [])
    assert operations.reconcile_operations() == (0, [])
    assert (source / "game.exe").read_bytes() == b"payload"
    assert (lib.games_dir / "Game" / "game.exe").read_bytes() == b"payload"
    receipt, = operations.list_receipts()
    assert {"path": str(source), "action": "source_not_removed", "bytes": 0} in receipt["items"]
    assert str(source) in caplog.text


@pytest.mark.parametrize("child_first", [True, False])
def test_cleanup_records_only_selected_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_first: bool,
) -> None:
    parent = tmp_path / "folder"
    parent.mkdir()
    child = parent / "child.log"
    child.write_bytes(b"data")
    selected = [
        cleanup.CleanupCandidate("Logs", path.name, path, 4, False) for path in (parent, child)
    ]

    def scan(*_args, selected_paths, **_kwargs):
        assert selected_paths == {parent}
        return [selected[0]]

    monkeypatch.setattr(cleanup_exec, "find_cleanup_candidates", scan)
    count = cleanup.delete_cleanup_candidates_checked(candidates=selected[::-1] if child_first else selected)
    assert count == (1, 4, [])
    assert not parent.exists() and not list(tmp_path.glob(".deckinstall-trash-*"))
    receipt, = operations.list_receipts()
    assert receipt["items"] == [{"path": str(parent), "action": "removed", "bytes": 4}]


@pytest.mark.parametrize("forged", [True, False])
def test_cleanup_pending_leaves_discard_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, forged: bool,
) -> None:
    target = tmp_path / "game.log"
    target.write_bytes(b"keep")
    item = cleanup.CleanupCandidate("Logs", target.name, target, 4, False)
    monkeypatch.setattr(cleanup_exec, "find_cleanup_candidates", lambda *_a, **_kw: [item])
    with mock.patch.object(cleanup_exec, "remove_path_or_tree", side_effect=PowerLoss), pytest.raises(PowerLoss):
        cleanup.delete_cleanup_candidates_checked(candidates=[item])
    journal, = operations.journal_dir("cleanup").glob("*.json")
    state = json.loads(journal.read_text())
    trash = Path(state["items"][0]["trash"])
    if forged:
        victim = tmp_path / "victim"
        trash.rename(victim)
        state["items"][0]["trash"] = str(victim)
        journal.write_text(json.dumps(state))
        assert operations.reconcile_operations() == (0, [journal])
        assert (victim / "item").read_bytes() == b"keep"
    else:
        with mock.patch.object(cleanup_exec, "remove_path_or_tree", side_effect=PermissionError(errno.EACCES, "denied")):
            assert operations.reconcile_operations() == (0, [journal])
        assert (trash / "item").read_bytes() == b"keep"
    assert journal.exists() and operations.list_receipts() == []


def test_install_refuses_a_forged_staging_directory(tmp_path: Path) -> None:
    journal, source, target = _uncommitted_install(tmp_path)
    victim = target.parent / "victim"
    victim.mkdir()
    (victim / "keep").write_bytes(b"outside the operation")
    state = json.loads(journal.read_text())
    state["stage"] = str(victim)
    journal.write_text(json.dumps(state))
    assert operations.reconcile_operations() == (0, [journal])
    assert (victim / "keep").read_bytes() == b"outside the operation"
    assert journal.exists() and not source.exists() and target.is_dir()


def _write_extraction_journal(journal: Path, workspace: Path) -> None:
    operations.write_journal(journal, {
        "type": "extract", "workspace": str(workspace), "parent_id": operations.path_identity(workspace.parent),
    }, "extracting")


@pytest.mark.parametrize("kind", ["install", "cleanup", "extract"])
@pytest.mark.parametrize("symlink", [True, False])
def test_recovery_rejects_journals_that_are_not_regular_files(
    kind: str, symlink: bool, tmp_path: Path,
) -> None:
    folder = operations.journal_dir(kind)
    folder.mkdir(parents=True)
    journal = folder / "operation.json"
    if symlink:
        real_journal = tmp_path / "external.json"
        real_journal.write_text('{"type": "extract"}')
        journal.symlink_to(real_journal)
    else:
        journal.mkdir()
    assert operations.reconcile_operations() == (0, [journal])
    assert journal.is_symlink() if symlink else journal.is_dir()


@pytest.mark.parametrize("wrong_name", [True, False])
def test_extraction_recovery_checks_workspace_name_and_parent(tmp_path: Path, wrong_name: bool) -> None:
    journal = operations.journal_dir("extract") / "extraction-id.json"
    victim = tmp_path / ("victim" if wrong_name else f".deckinstall_stage_{journal.stem}")
    victim.mkdir()
    (victim / "keep").write_bytes(b"outside the operation")
    _write_extraction_journal(journal, victim)
    if not wrong_name:
        state = json.loads(journal.read_text())
        state["parent_id"] = [0, 0]
        journal.write_text(json.dumps(state))
    assert operations.reconcile_operations() == (0, [journal])
    assert journal.exists() and (victim / "keep").read_bytes() == b"outside the operation"


def test_recovery_skips_other_process_extracting_without_blocking(tmp_path: Path) -> None:
    code = """
import sys
from pathlib import Path
from home2play.operations import extraction_workspace

with extraction_workspace(Path(sys.argv[1]), ".deckinstall_stage_") as workspace:
    (workspace / "payload").write_text("active")
    print(workspace, flush=True)
    sys.stdin.readline()
"""
    with subprocess.Popen(
        [sys.executable, "-c", code, str(tmp_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    ) as worker, ThreadPoolExecutor(max_workers=1) as pool:
        try:
            assert select.select([worker.stdout], [], [], 5)[0]
            workspace = Path(worker.stdout.readline().strip())
            assert (workspace / "payload").read_text() == "active"
            journal, = operations.journal_dir("extract").glob("*.json")
            assert journal.with_suffix(".lock").is_file()
            result = pool.submit(operations.reconcile_operations)
            assert result.result(timeout=5) == (0, [])
            other = operations.journal_dir("extract") / "interrupted.json"
            abandoned = tmp_path / f".deckinstall_stage_{other.stem}"
            abandoned.mkdir()
            _write_extraction_journal(other, abandoned)
            assert pool.submit(operations.reconcile_operations).result(timeout=5) == (1, [])
            assert not abandoned.exists()
            assert journal.is_file() and (workspace / "payload").read_text() == "active"
        finally:
            worker.stdin.close()
        assert worker.wait(timeout=5) == 0
    assert not workspace.exists() and not journal.exists() and not journal.with_suffix(".lock").exists()


def test_recovery_never_touches_a_different_folder_now_at_the_install_path(tmp_path: Path) -> None:
    """The user moved the half-installed folder away and put another one with the same name there:
    recovery must not delete or rewrite anything in it, and keeps the journal for later."""
    journal, _source, target = _uncommitted_install(tmp_path)
    target.rename(tmp_path / "moved-away")
    target.mkdir()
    (target / "launch.sh").write_bytes(b"the user's own script")
    (target / "game.exe").write_bytes(b"the user's own game")
    assert operations.reconcile_operations() == (0, [journal])
    assert (target / "launch.sh").read_bytes() == b"the user's own script"
    assert (target / "game.exe").read_bytes() == b"the user's own game"
    assert journal.exists()
