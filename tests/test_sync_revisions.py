"""Shared save folder, format 2: immutable revisions, conflicts kept, nothing restored unless verified.

Two devices are simulated with two replicas of the shared folder and a "transport" that copies
files between them (any order, partial copies), like Syncthing, rclone, rsync or SFTP would.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import time
import unittest
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

import pytest

from home2play import manifest, save_discovery, save_snapshot, save_sync, save_sync_repo
from home2play import save_sync_repo as repo
from home2play.save_sync import plan_sync_all, pull_game_saves, push_game_saves, snapshot_prefix_saves
from home2play.ui_dialogs import save_sync_dialog as ssd

GAME = "Hollow Test"
REL = "drive_c/users/steamuser/Documents/HollowTest/save.dat"


def _save(prefix: Path, data: bytes) -> Path:
    path = prefix / REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _action(prefix: Path, root: Path) -> save_sync.SyncPlanItem:
    return plan_sync_all([(GAME, prefix)], root)[0]


def _transport(src: Path, dst: Path, only: list[Path] | None = None) -> None:
    """Copy what src has and dst lacks (never deletes; may copy just some files)."""
    for path in sorted(src.rglob("*")):
        if path.is_dir() or "/.staging/" in str(path):
            continue
        if only is not None and path not in only:
            continue
        target = dst / path.relative_to(src)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def _revs(root: Path) -> list[Path]:
    return sorted(root.rglob("revs/*.zip"))


@pytest.fixture
def two(tmp_path: Path) -> dict[str, Path]:
    a_root, b_root = tmp_path / "replica_a", tmp_path / "replica_b"
    a_root.mkdir()
    b_root.mkdir()
    return {"a_root": a_root, "b_root": b_root, "a": tmp_path / "dev_a", "b": tmp_path / "dev_b",
            "snaps": tmp_path / "snaps"}


def _start_both(two: dict[str, Path]) -> None:
    """A pushes v1, it reaches B, B restores it: both share one base."""
    _save(two["a"], b"v1")
    assert push_game_saves(GAME, two["a"], two["a_root"]) is not None
    _transport(two["a_root"], two["b_root"])
    two["b"].mkdir(exist_ok=True)
    assert _action(two["b"], two["b_root"]).action == "PULL"
    assert pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"])[0] == 1
    assert _action(two["b"], two["b_root"]).action == "IN_SYNC"


def test_folder_copy_ready_before_the_other_device_receives_or_applies(two: dict[str, Path]) -> None:
    from home2play import i18n

    _save(two["a"], b"new game on the Deck")
    assert _action(two["a"], two["a_root"]).action == "PUSH"
    assert push_game_saves(GAME, two["a"], two["a_root"]) is not None
    two["b"].mkdir()
    assert _action(two["b"], two["b_root"]).action == "NO_SAVES"

    ready = _action(two["a"], two["a_root"])
    assert ready.action == "IN_SYNC"
    previous = i18n.get_language()
    try:
        i18n.set_language("pt_BR")
        assert i18n.tr("save_sync.action_in_sync") == "✓ Cópia pronta na pasta"
        assert ssd._localize_sync_reason(ready) == "Os saves deste aparelho correspondem à cópia da pasta."
        assert "não confirma" in i18n.tr("save_sync.plan_safety")
        assert "não foi verificado" in i18n.tr("save_sync.done", pushed=1, pulled=0)

        _transport(two["a_root"], two["b_root"])
        assert _action(two["b"], two["b_root"]).action == "PULL"
        assert not (two["b"] / REL).exists()
        pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"])
        applied = _action(two["b"], two["b_root"])
        assert applied.action == "IN_SYNC"
        assert ssd._localize_sync_reason(applied) == ssd._localize_sync_reason(ready)
    finally:
        i18n.set_language(previous)


def test_offline_edits_on_both_devices_keep_both_versions(two: dict[str, Path]) -> None:
    _start_both(two)
    _save(two["a"], b"A-offline")
    _save(two["b"], b"B-offline")
    push_game_saves(GAME, two["a"], two["a_root"])
    push_game_saves(GAME, two["b"], two["b_root"])
    _transport(two["a_root"], two["b_root"])
    _transport(two["b_root"], two["a_root"])

    for dev, root in (("a", "a_root"), ("b", "b_root")):
        item = _action(two[dev], two[root])
        assert item.action == "CONFLICT" and len(item.heads) == 2
        assert {h.device_label for h in item.heads}  # who made each version is shown
    assert len(_revs(two["a_root"])) == 3  # v1 and both branches: nothing overwritten

    # A plain push cannot hide B's version...
    with pytest.raises(repo.SyncRemoteChanged):
        push_game_saves(GAME, two["a"], two["a_root"])
    # ...the user's choice (keep A's) makes a revision that replaces both branches.
    push_game_saves(GAME, two["a"], two["a_root"], resolve_heads=True)
    assert _action(two["a"], two["a_root"]).action == "IN_SYNC"
    merge = repo.scan_game_folder(next(two["a_root"].glob("*/revs")).parent).heads()
    assert len(merge) == 1 and len(merge[0].parents) == 2
    _transport(two["a_root"], two["b_root"])
    # B's version was part of the decision (the new revision replaces it), and B did not change
    # anything since: B simply follows the decision.
    assert _action(two["b"], two["b_root"]).action == "PULL"
    pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"])
    assert (two["b"] / REL).read_bytes() == b"A-offline"
    assert _action(two["b"], two["b_root"]).action == "IN_SYNC"


def test_same_saves_made_independently_are_not_a_conflict(two: dict[str, Path]) -> None:
    _start_both(two)
    _save(two["a"], b"same")
    _save(two["b"], b"same")
    push_game_saves(GAME, two["a"], two["a_root"])
    push_game_saves(GAME, two["b"], two["b_root"])
    _transport(two["a_root"], two["b_root"])
    _transport(two["b_root"], two["a_root"])
    assert _action(two["a"], two["a_root"]).action == "IN_SYNC"
    assert _action(two["b"], two["b_root"]).action == "IN_SYNC"


def test_the_plan_is_checked_again_before_publishing(two: dict[str, Path]) -> None:
    """The confirmed bug: a push planned earlier overwrote a newer version from another device."""
    _start_both(two)
    _save(two["a"], b"A-new")
    assert _action(two["a"], two["a_root"]).action == "PUSH"  # planned...
    _save(two["b"], b"B-newer")
    push_game_saves(GAME, two["b"], two["b_root"])
    _transport(two["b_root"], two["a_root"])  # ...then B's version arrives
    with pytest.raises(repo.SyncRemoteChanged):
        push_game_saves(GAME, two["a"], two["a_root"])
    assert len(repo.scan_game_folder(next(two["a_root"].glob("*/revs")).parent).heads()) == 1


def test_out_of_order_delivery_and_missing_parent(two: dict[str, Path]) -> None:
    _start_both(two)
    _save(two["a"], b"v2")
    push_game_saves(GAME, two["a"], two["a_root"])
    _save(two["a"], b"v3")
    push_game_saves(GAME, two["a"], two["a_root"])
    newest = max(_revs(two["a_root"]), key=lambda p: repo.read_revision(p).created_at)
    _transport(two["a_root"], two["b_root"], only=[newest])  # v3 arrives, v2 not yet
    item = _action(two["b"], two["b_root"])
    # v3's parent v2 has not arrived: B cannot prove v3 continues its base, so it never applies it
    assert item.action == "CONFLICT" and "still arriving" in item.reason
    _transport(two["a_root"], two["b_root"])  # late v2 arrives: it is an ancestor, not a new head
    assert _action(two["b"], two["b_root"]).action == "PULL"
    pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"])
    assert (two["b"] / REL).read_bytes() == b"v3"
    assert _action(two["b"], two["b_root"]).action == "IN_SYNC"

    stranger = two["a"].parent / "dev_c"
    _save(stranger, b"unrelated")
    assert _action(stranger, two["b_root"]).action == "CONFLICT"  # no shared base: ask


def test_partial_transfer_is_waiting_and_never_restored(two: dict[str, Path]) -> None:
    _start_both(two)
    _save(two["a"], b"v2" * 50_000)
    pushed = push_game_saves(GAME, two["a"], two["a_root"])
    assert pushed is not None
    dst = two["b_root"] / pushed.relative_to(two["a_root"])
    dst.write_bytes(pushed.read_bytes()[: pushed.stat().st_size // 2])  # half copied
    item = _action(two["b"], two["b_root"])
    assert item.action == "IN_SYNC" and item.waiting == 1 and "still arriving" in item.reason
    before = (two["b"] / REL).read_bytes()
    with pytest.raises(repo.SyncRemoteChanged):  # the plan saw no new version; a forced pull is refused
        pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"], rev_id=dst.stem)
    assert (two["b"] / REL).read_bytes() == before
    shutil.copy2(pushed, dst)  # transfer finished
    assert _action(two["b"], two["b_root"]).action == "PULL"


def test_damaged_revision_is_refused_before_anything_changes(two: dict[str, Path]) -> None:
    _save(two["a"], b"good")
    pushed = push_game_saves(GAME, two["a"], two["a_root"])
    assert pushed is not None
    with zipfile.ZipFile(pushed, "a") as zf:  # content no longer matches the manifest
        zf.writestr("save/users/steamuser/Documents/HollowTest/extra.dat", b"x")
    two["b"].mkdir()
    with pytest.raises(RuntimeError, match="incomplete or damaged"):
        pull_game_saves(GAME, two["b"], two["a_root"], snapshots_root=two["snaps"])
    assert not (two["b"] / "drive_c").exists()


def test_publishing_never_replaces_an_existing_revision(tmp_path: Path) -> None:
    game_dir = tmp_path / "root" / "game"
    (game_dir / repo.REVS_DIR).mkdir(parents=True)
    rev_id = repo.new_rev_id()
    existing = game_dir / repo.REVS_DIR / f"{rev_id}.zip"
    existing.write_bytes(b"someone else's revision")
    tmp = repo.staging_file(game_dir)
    with zipfile.ZipFile(tmp, "w") as zf:
        zf.writestr("save/users/x/save.dat", b"data")
        digest, count, total = repo.save_entries_digest(zf)
        zf.writestr(repo.REV_MANIFEST, repo.revision_manifest(rev_id, [], "s", digest, count, total, "G"))
    with pytest.raises(FileExistsError):
        repo.publish_revision(game_dir, tmp, rev_id)
    assert existing.read_bytes() == b"someone else's revision"
    assert not tmp.exists()


def test_unmounted_or_replaced_sync_folder_is_unavailable(tmp_path: Path) -> None:
    root = tmp_path / "media" / "sd" / "Sync"
    root.parent.mkdir(parents=True)
    prefix = tmp_path / "pfx"
    _save(prefix, b"v1")
    push_game_saves(GAME, prefix, root)  # first setup creates the folder and its marker
    assert (root / repo.ROOT_MARKER).is_file()

    shutil.move(root, tmp_path / "elsewhere")  # the card is not mounted
    assert _action(prefix, root).action == "UNAVAILABLE"
    with pytest.raises(repo.SyncFolderUnavailable):
        push_game_saves(GAME, prefix, root)
    assert not root.exists()  # used to be created again, empty
    root.mkdir()  # an empty mount point, or another folder in its place
    assert _action(prefix, root).action == "UNAVAILABLE"
    with pytest.raises(repo.SyncFolderUnavailable):
        pull_game_saves(GAME, prefix, root)
    assert list(root.iterdir()) == []


def test_interrupted_push_leaves_the_previous_version(two: dict[str, Path]) -> None:
    _save(two["a"], b"v1")
    first = push_game_saves(GAME, two["a"], two["a_root"])
    _save(two["a"], b"v2")
    with mock.patch.object(save_sync, "_write_save_entries", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            push_game_saves(GAME, two["a"], two["a_root"])
    with mock.patch.object(repo, "publish_revision", side_effect=OSError(errno.ENOSPC, "No space left")):
        with pytest.raises(OSError):
            push_game_saves(GAME, two["a"], two["a_root"])
    assert _revs(two["a_root"]) == [first]
    assert not [p for p in two["a_root"].rglob(".staging/*") if p.is_file()]
    assert _action(two["a"], two["a_root"]).action == "PUSH"  # nothing was recorded as sent


def test_interrupted_pull_keeps_local_saves_and_base(two: dict[str, Path]) -> None:
    _start_both(two)
    _save(two["a"], b"v2")
    push_game_saves(GAME, two["a"], two["a_root"])
    _transport(two["a_root"], two["b_root"])
    with mock.patch.object(save_sync, "_restore_saves_archive", side_effect=OSError(errno.ENOSPC, "full")):
        with pytest.raises((OSError, RuntimeError)):
            pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"])
    assert (two["b"] / REL).read_bytes() == b"v1"
    assert _action(two["b"], two["b_root"]).action == "PULL"  # still to do, not marked as done
    assert not list(repo.local_staging_dir().glob("*.zip"))  # private copy cleaned up


def test_restored_bytes_equal_the_pushed_bytes(two: dict[str, Path]) -> None:
    payload = bytes(range(256)) * 4096
    _save(two["a"], payload)
    push_game_saves(GAME, two["a"], two["a_root"])
    _transport(two["a_root"], two["b_root"])
    _save(two["b"], b"old")
    pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"],
                    rev_id=_action(two["b"], two["b_root"]).heads[0].rev_id)
    assert hashlib.sha256((two["b"] / REL).read_bytes()).digest() == hashlib.sha256(payload).digest()


def test_transport_leftovers_are_ignored(two: dict[str, Path]) -> None:
    _save(two["a"], b"v1")
    pushed = push_game_saves(GAME, two["a"], two["a_root"])
    assert pushed is not None
    revs = pushed.parent
    for junk in (f"{pushed.stem}.sync-conflict-20260101-120000-ABCDEF.zip", f".{pushed.name}.tmp",
                 "~syncthing~x.zip.tmp", f"{pushed.name}.partial", ".rclone-part.zip"):
        (revs / junk).write_bytes(b"junk")
    state = repo.scan_game_folder(revs.parent)
    assert list(state.revisions) == [pushed.stem] and state.waiting == []


def test_cleanup_keeps_heads_recent_ancestors_and_history(two: dict[str, Path]) -> None:
    _start_both(two)  # B synced v1 and stays offline from now on
    for i in range(2, 8):
        _save(two["a"], f"v{i}".encode())
        push_game_saves(GAME, two["a"], two["a_root"])
    game_dir = next(two["a_root"].glob("*/revs")).parent
    before = repo.scan_game_folder(game_dir)
    head = before.heads()[0]
    plan = repo.plan_cleanup(game_dir)
    assert len(plan.remove) == 7 - 1 - repo.KEEP_ANCESTORS  # v1..v4 go; v5, v6 and the head v7 stay
    assert head.rev_id not in {r.rev_id for r in plan.remove}
    stored = [r.stored_bytes for r in before.revisions.values()]
    assert plan.used_bytes == sum(stored) and plan.freed_bytes < plan.used_bytes
    freed = repo.apply_cleanup(plan)
    assert freed == plan.freed_bytes > 0
    after = repo.scan_game_folder(game_dir)
    assert set(after.revisions) == set(before.revisions)  # history kept (manifests of removed ones)
    assert sum(1 for r in after.revisions.values() if r.pruned) == len(plan.remove)
    assert [h.rev_id for h in after.heads()] == [head.rev_id]
    assert repo.plan_cleanup(game_dir).remove == ()  # nothing more to do

    # B comes back: its base (v1) was cleaned up, but the history proves v7 continues it
    _transport(two["a_root"], two["b_root"])
    for stale in two["b_root"].rglob("revs/*.zip"):
        if (stale.with_name(stale.stem + repo.PRUNED_SUFFIX)).exists():
            stale.unlink()  # the transport propagates the deletion
    assert _action(two["b"], two["b_root"]).action == "PULL"
    pull_game_saves(GAME, two["b"], two["b_root"], snapshots_root=two["snaps"])
    assert (two["b"] / REL).read_bytes() == b"v7"


def test_cleanup_never_touches_conflicting_branches(two: dict[str, Path]) -> None:
    _start_both(two)
    _save(two["a"], b"A")
    _save(two["b"], b"B")
    push_game_saves(GAME, two["a"], two["a_root"])
    push_game_saves(GAME, two["b"], two["b_root"])
    _transport(two["b_root"], two["a_root"])
    game_dir = next(two["a_root"].glob("*/revs")).parent
    assert repo.plan_cleanup(game_dir).remove == ()  # two heads + their shared parent
    assert _action(two["a"], two["a_root"]).action == "CONFLICT"


def test_renamed_game_keeps_its_shared_history(tmp_path: Path) -> None:
    root = tmp_path / "sync"
    prefix = tmp_path / "pfx"
    game_dir = tmp_path / "Games" / "Game"
    game_dir.mkdir(parents=True)
    _save(prefix, b"v1")
    first = push_game_saves("Old Name", prefix, root, game_dir=game_dir)
    assert first is not None
    target = save_sync.SyncGameTarget("New Name", prefix, game_dir=game_dir)
    item = plan_sync_all([target], root)[0]
    assert item.action == "IN_SYNC" and item.slug == first.parent.parent.name  # same folder, same history
    _save(prefix, b"v2")
    pushed = push_game_saves("New Name", prefix, root, game_dir=game_dir)
    assert pushed is not None and pushed.parent == first.parent


def test_same_name_different_game_is_never_mixed_silently(tmp_path: Path) -> None:
    root = tmp_path / "sync"
    a, b = tmp_path / "a", tmp_path / "b"
    _save(a, b"doom-2016")
    push_game_saves("Doom", a, root, steam_appid=379720)
    b.mkdir()
    item = plan_sync_all([save_sync.SyncGameTarget("Doom", b, steam_appid=2280)], root)[0]
    assert item.action == "CONFLICT" and "379720" in item.reason  # it used to be PULL (wrong game's saves)
    _save(b, b"doom-1993")
    with pytest.raises(repo.SyncRemoteChanged):
        push_game_saves("Doom", b, root, steam_appid=2280)
    # the same game on another device (same AppID) follows normally
    c = tmp_path / "c"
    c.mkdir()
    assert plan_sync_all([save_sync.SyncGameTarget("Doom", c, steam_appid=379720)], root)[0].action == "PULL"


def test_linked_history_does_not_follow_a_replaced_folder(tmp_path: Path) -> None:
    root = tmp_path / "sync"
    a = tmp_path / "a"
    _save(a, b"mine")
    pushed = push_game_saves(GAME, a, root)
    assert pushed is not None
    game_dir = pushed.parent.parent
    shutil.rmtree(game_dir)  # someone else's game with this name takes the folder
    other = tmp_path / "other"
    _save(other, b"theirs")
    push_game_saves(GAME, other, root)
    assert _action(a, root).action == "CONFLICT"
    assert "different save history" in _action(a, root).reason


def test_unchanged_auto_snapshot_writes_nothing(tmp_path: Path) -> None:
    prefix = tmp_path / "pfx"
    _save(prefix, b"slot" * 10_000)
    snaps = tmp_path / "snaps"
    first = save_sync.auto_snapshot(prefix, GAME, "after-play", dest_root=snaps)
    assert first is not None
    with mock.patch.object(save_sync.tempfile, "mkstemp", side_effect=AssertionError("wrote a temp file")):
        assert save_sync.auto_snapshot(prefix, GAME, "after-play", dest_root=snaps) == first
    _save(prefix, b"changed")
    second = save_sync.auto_snapshot(prefix, GAME, "after-play", dest_root=snaps)
    assert second is not None and second != first and len(list(snaps.rglob("*.zip"))) == 2


def test_large_entries_are_written_with_zip64(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Shrink zipfile's 2 GiB limit to 1 MiB: a 3 MiB save needs ZIP64 like a 3 GiB one would."""
    from home2play import fsutil

    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 1 << 20)
    payload = bytes(range(256)) * (3 * 4096)  # 3 MiB
    prefix = tmp_path / "pfx"
    _save(prefix, payload)
    monkeypatch.setattr(fsutil, "ZIP64_ENTRY_BYTES", (1 << 20) - 1024)
    for mod in (save_sync,):
        monkeypatch.setattr(mod, "needs_zip64", fsutil.needs_zip64)
    snap = save_sync.auto_snapshot(prefix, GAME, "manual", dest_root=tmp_path / "snaps")
    assert snap is not None
    root = tmp_path / "sync"
    pushed = push_game_saves(GAME, prefix, root)
    assert pushed is not None
    other = tmp_path / "other"
    other.mkdir()
    pull_game_saves(GAME, other, root, snapshots_root=tmp_path / "snaps2")
    assert (other / REL).read_bytes() == payload

    monkeypatch.setattr(fsutil, "ZIP64_ENTRY_BYTES", 1 << 40)  # as before: no ZIP64 decided up front
    _save(prefix, payload + b"x")
    with pytest.raises(Exception, match="force_zip64|ZIP64 limit"):  # wording differs by Python version
        save_sync.auto_snapshot(prefix, GAME, "manual", dest_root=tmp_path / "snaps3")


def test_sync_without_remote_does_not_hash_and_explicit_preview_does_not_replan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    game = tmp_path / "Game"
    game.mkdir()
    (game / "slot.sav").write_bytes(b"save")
    prefix = tmp_path / "prefix"
    target = save_sync.SyncGameTarget("Game", prefix, extra_dirs=(("steamcloud", game),))
    sync = tmp_path / "sync"
    no_hash = Mock(side_effect=AssertionError("read save contents"))
    monkeypatch.setattr(save_sync, "compute_prefix_saves_fingerprint", no_hash)
    assert save_sync.plan_sync_all([target], sync)[0].action == "PUSH"
    monkeypatch.setattr(save_sync, "plan_sync_all", Mock(side_effect=AssertionError("replanned")))
    preview = save_sync.preview_sync_operation("Game", prefix, sync, "PUSH", extra_dirs=target.extra_dirs)
    assert [item.rel_path for item in preview.files] == ["steamcloud/slot.sav"]


def _save_hardening(prefix: Path, content: bytes) -> Path:
    path = prefix / "drive_c/users/steamuser/Documents/TestGame/save.dat"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_save_sync_requires_all_current_head_ids(tmp_path: Path) -> None:
    game = "Test Game"
    shared, offline = tmp_path / "shared", tmp_path / "offline"
    shared.mkdir()
    offline.mkdir()
    local, other = tmp_path / "local", tmp_path / "other"
    save = _save_hardening(local, b"reviewed")
    first = save_sync.push_game_saves(game, local, shared, expected_heads=set())
    assert first is not None
    reviewed = save_sync_repo.read_revision(first).rev_id

    _save_hardening(other, b"unseen")
    branch = save_sync.push_game_saves(game, other, offline)
    assert branch is not None
    shutil.copy2(branch, first.parent / branch.name)
    current = frozenset({reviewed, save_sync_repo.read_revision(branch).rev_id})
    assert len(current) == 2
    save.write_bytes(b"local edits")
    snapshots = tmp_path / "snapshots"

    with pytest.raises(save_sync.SyncRemoteChangedError):
        save_sync.pull_game_saves(
            game, local, shared, snapshots_root=snapshots, rev_id=reviewed, expected_heads={reviewed},
        )
    assert save.read_bytes() == b"local edits"
    assert not snapshots.exists()

    with pytest.raises(save_sync.SyncRemoteChangedError):
        save_sync.push_game_saves(game, local, shared, resolve_heads=True, expected_heads={reviewed})
    assert {path.name for path in first.parent.glob("*.zip")} == {first.name, branch.name}

    restored, _ = save_sync.pull_game_saves(
        game, local, shared, snapshots_root=snapshots, rev_id=reviewed, expected_heads=current,
    )
    assert restored == 1
    assert save.read_bytes() == b"reviewed"
    merged = save_sync.push_game_saves(game, local, shared, resolve_heads=True, expected_heads=current)
    assert merged is not None
    assert set(save_sync_repo.read_revision(merged).parents) == current


def test_sync_base_is_device_scoped_on_shared_microsd(tmp_path: Path) -> None:
    pfx = tmp_path / "sd" / "Prefixes" / "Game1"
    pfx.mkdir(parents=True)
    sync_root = tmp_path / "sync"
    sync_root.mkdir()
    save_sync_repo.open_sync_root(sync_root, initialize=True)
    assert save_sync_repo.sync_root_id(sync_root) != ""

    with mock.patch.object(save_sync, "_device_scope_id", return_value="device-deck"):
        save_sync._record_sync_base(pfx, sync_root, "Game1", "aaa", rev_id="rev-a")
        assert save_sync._read_sync_base_rev(pfx, sync_root, "Game1") == "rev-a"

    # A second device mounting the exact same ext4 microSD prefix must NOT inherit Device A's base
    with mock.patch.object(save_sync, "_device_scope_id", return_value="device-machine"):
        assert save_sync._read_sync_base_rev(pfx, sync_root, "Game1") == ""
        assert save_sync._read_sync_base_pair(pfx, sync_root, "Game1") == ("", "")


def test_sync_link_survives_microsd_remount_at_new_mountpoint(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    pfx.mkdir()
    sync_root = tmp_path / "sync"
    sync_root.mkdir()
    save_sync_repo.open_sync_root(sync_root, initialize=True)

    mount_a_game = tmp_path / "mount_a" / "DeckInstall" / "Games" / "MyGame"
    mount_b_game = tmp_path / "mount_b" / "DeckInstall" / "Games" / "MyGame"
    for gdir in (mount_a_game, mount_b_game):
        gdir.mkdir(parents=True)
        (gdir / "game.exe").write_bytes(b"MZ")
        (gdir / manifest.MANIFEST_V2).write_text(json.dumps({
            "schema": 2,
            "id": "uid-portable-1",
            "name": "MyGame",
            "game": {"dir": "Games/MyGame", "exe": "game.exe"},
            "prefix": {"path": "Prefixes/MyGame"},
        }))
    save_sync._record_sync_link(pfx, sync_root, mount_a_game, "MyGame", "MyGame", "sid-123")

    slug, sid = save_sync._read_sync_link(pfx, sync_root, mount_b_game, "MyGame")
    assert (slug, sid) == ("MyGame", "sid-123")


def test_save_sync_c3_exact_entry_limit_push_and_pull_symmetry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(save_discovery, "_RESTORE_MAX_ENTRIES", 3)
    monkeypatch.setattr(save_snapshot, "_RESTORE_MAX_ENTRIES", 3)
    monkeypatch.setattr(save_sync, "_RESTORE_MAX_ENTRIES", 3)
    pfx = tmp_path / "pfx"
    save_dir = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "LimitGame"
    save_dir.mkdir(parents=True)
    for i in range(3):
        (save_dir / f"slot{i}.sav").write_bytes(f"data-{i}".encode())

    sync_root = tmp_path / "sync"
    sync_root.mkdir()
    save_sync_repo.open_sync_root(sync_root, initialize=True)

    rev_path = save_sync.push_game_saves("LimitGame", pfx, sync_root, extra_dirs=[("prefix", save_dir)])
    assert rev_path is not None
    # No .sync.lock inside the synced folder
    assert not (rev_path.parent.parent / ".sync.lock").exists()

    # Pull into a clean prefix must succeed at the exact same limit
    pfx2 = tmp_path / "pfx2"
    save_dir2 = pfx2 / "drive_c" / "users" / "steamuser" / "Documents" / "LimitGame"
    save_dir2.parent.mkdir(parents=True)
    restored, _ = save_sync.pull_game_saves(
        "LimitGame", pfx2, sync_root, snapshots_root=tmp_path / "snaps", extra_dirs=[("prefix", save_dir2)]
    )
    assert restored == 3


def test_save_sync_zero_byte_only_does_not_publish_or_loop_pull(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    save_dir = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "ZeroGame"
    save_dir.mkdir(parents=True)
    (save_dir / "marker.sav").write_bytes(b"")

    sync_root = tmp_path / "sync"
    sync_root.mkdir()
    save_sync_repo.open_sync_root(sync_root, initialize=True)

    # New writer refuses to publish a 0-byte-only revision
    assert save_sync.push_game_saves("ZeroGame", pfx, sync_root, extra_dirs=[("prefix", save_dir)]) is None

    # Historical 0-byte-only revision already in sync folder must not trigger repeated PULL
    game_sync_dir = sync_root / "ZeroGame"
    revs_dir = game_sync_dir / save_sync_repo.REVS_DIR
    revs_dir.mkdir(parents=True)
    rev_id = save_sync_repo.new_rev_id()
    rev_zip = revs_dir / f"{rev_id}.zip"
    with zipfile.ZipFile(rev_zip, "w") as zf:
        zf.writestr("save/prefix/users/steamuser/Documents/ZeroGame/marker.sav", b"")
        digest, count, total = save_sync_repo.save_entries_digest(zf)
        zf.writestr(
            save_sync_repo.REV_MANIFEST,
            save_sync_repo.revision_manifest(rev_id, [], "sid-zero", digest, count, total, "ZeroGame", None),
        )
    target = save_sync.SyncGameTarget("ZeroGame", pfx, extra_dirs=(("prefix", save_dir),))
    items = save_sync.plan_sync_all([target], sync_root)
    assert items[0].action == "NO_SAVES"


def test_verified_local_copy_enforces_limits_before_testzip(tmp_path: Path) -> None:
    rev_zip = tmp_path / "bomb.zip"
    with zipfile.ZipFile(rev_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("save/prefix/a.sav", b"x" * 1024)
        zf.writestr("save/prefix/b.sav", b"y" * 1024)
        digest, count, total = save_sync_repo.save_entries_digest(zf)
        zf.writestr(
            save_sync_repo.REV_MANIFEST,
            save_sync_repo.revision_manifest("rev1", [], "sid1", digest, count, total, "G", None),
        )
    rev = save_sync_repo.Revision(
        rev_id="rev1",
        path=rev_zip,
        parents=(),
        save_id="sid1",
        content_digest=digest,
        file_count=count,
        uncompressed_bytes=total,
        created_at=1.0,
    )
    with pytest.raises(save_sync_repo.RevisionInvalid, match="maximum entry count"):
        save_sync_repo.verified_local_copy(rev, tmp_path / "staging", max_entries=1)
    with pytest.raises(save_sync_repo.RevisionInvalid, match="maximum uncompressed size"):
        save_sync_repo.verified_local_copy(rev, tmp_path / "staging", max_total_bytes=1024)


def test_push_game_saves_preserves_zero_byte_and_skips_fifo(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    save_dir = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "MyGame"
    save_dir.mkdir(parents=True)
    (save_dir / "slot1.sav").write_bytes(b"progress")
    (save_dir / "marker.empty").write_bytes(b"")
    fifo = save_dir / "pipe.fifo"
    os.mkfifo(fifo)

    sync_root = tmp_path / "sync"
    archive = save_sync.push_game_saves("MyGame", pfx, sync_root)
    assert archive is not None and archive.is_file()
    import zipfile

    with zipfile.ZipFile(archive) as zf:
        names = set(zf.namelist())
    assert any(n.endswith("slot1.sav") for n in names)
    assert any(n.endswith("marker.empty") for n in names)
    assert not any(n.endswith("pipe.fifo") for n in names)


def _make_prefix_with_save(
    prefix_dir: Path,
    rel_subpath: str = "drive_c/users/steamuser/Documents/MyGame/save.dat",
    content: bytes = b"save-data-v1",
) -> Path:
    save_file = prefix_dir / rel_subpath
    save_file.parent.mkdir(parents=True, exist_ok=True)
    save_file.write_bytes(content)
    return save_file


class SaveSyncTests(unittest.TestCase):
    def test_snapshot_rotation_keeps_max_keep(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            prefix = root / "prefix"
            snaps = root / "snapshots"
            _make_prefix_with_save(prefix, content=b"save-content")

            created: list[Path] = []
            for idx in range(5):
                snap = snapshot_prefix_saves(
                    prefix,
                    "Test Game",
                    f"op-{idx}",
                    dest_root=snaps,
                    max_keep=3,
                )
                self.assertIsNotNone(snap)
                assert snap is not None
                created.append(snap)
                # Ensure distinct mtimes for deterministic rotation order.
                os.utime(snap, (1000 + idx, 1000 + idx))

            game_snap_dir = created[0].parent
            remaining = sorted(game_snap_dir.glob("*.zip"))
            self.assertEqual(len(remaining), 3)
            self.assertEqual(set(remaining), set(created[-3:]))

    def test_push_and_pull_with_pre_pull_snapshot_and_traversal_block(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_prefix = root / "src_prefix"
            dst_prefix = root / "dst_prefix"
            sync_root = root / "sync"
            snaps_root = root / "snaps"

            _make_prefix_with_save(src_prefix, content=b"remote-save-payload")
            local_save = _make_prefix_with_save(dst_prefix, content=b"local-old-payload")

            pushed_zip = push_game_saves("Cool Game", src_prefix, sync_root)
            self.assertIsNotNone(pushed_zip)
            assert pushed_zip is not None
            self.assertTrue(pushed_zip.is_file())
            self.assertEqual(pushed_zip.parent.name, "revs")  # one immutable revision per push

            # A revision changed after it was published (traversal and symlink entries added)
            # no longer matches its manifest: it is refused before anything is extracted.
            with zipfile.ZipFile(pushed_zip, "a") as zf:
                zf.writestr("save/users/../../escaped.txt", b"pwned")
                zf.writestr("save/other_section/bad.txt", b"ignored")

            with self.assertRaises(RuntimeError):
                pull_game_saves("Cool Game", dst_prefix, sync_root, snapshots_root=snaps_root)
            self.assertEqual(local_save.read_bytes(), b"local-old-payload")
            self.assertFalse((root / "escaped.txt").exists())
            self.assertFalse((dst_prefix / "drive_c" / "escaped.txt").exists())

            # An intact revision restores, with a snapshot of the local saves taken first.
            pushed_zip.unlink()
            push_game_saves("Cool Game", src_prefix, sync_root)
            restored, snap_path = pull_game_saves(
                "Cool Game",
                dst_prefix,
                sync_root,
                snapshots_root=snaps_root,
            )
            self.assertEqual(restored, 1)
            self.assertIsNotNone(snap_path)
            assert snap_path is not None
            self.assertTrue(snap_path.is_file())
            self.assertEqual(local_save.read_bytes(), b"remote-save-payload")

    def test_plan_sync_all_states(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sync_root = root / "sync"

            # 1) PUSH: local saves only
            p_push = root / "pfx_push"
            _make_prefix_with_save(p_push, content=b"push-me")

            # 2) PULL: remote saves only
            p_pull_src = root / "pfx_pull_src"
            _make_prefix_with_save(p_pull_src, content=b"pull-me")
            push_game_saves("Pull Game", p_pull_src, sync_root)
            p_pull_dst = root / "pfx_pull_dst"
            p_pull_dst.mkdir(parents=True, exist_ok=True)

            # 3) IN_SYNC: identical digest
            p_sync = root / "pfx_insync"
            _make_prefix_with_save(p_sync, content=b"synced-data")
            push_game_saves("Sync Game", p_sync, sync_root)

            # 4) CONFLICT: two devices published different saves from the same start (offline)
            p_conflict = root / "pfx_conflict"
            _make_prefix_with_save(p_conflict, content=b"local-conflict")
            first = push_game_saves("Conflict Game", p_conflict, sync_root)
            assert first is not None
            other = root / "pfx_conflict_other"
            _make_prefix_with_save(other, content=b"other-device")
            push_game_saves("Conflict Game", other, sync_root, resolve_heads=True)  # replaces `first`
            # ...but the other device made its revision before seeing `first`: drop that link
            import zipfile as _zf

            newest = max((p for p in first.parent.glob("*.zip") if p != first), key=lambda p: p.stat().st_mtime)
            with _zf.ZipFile(newest) as zin:
                items = [(i, zin.read(i)) for i in zin.infolist()]
            manifest = json.loads(dict((i.filename, d) for i, d in items)["deckinstall-revision.json"])
            manifest["parents"] = []
            with _zf.ZipFile(newest, "w") as zout:
                for i, d in items:
                    zout.writestr(i, json.dumps(manifest) if i.filename == "deckinstall-revision.json" else d)

            plan = plan_sync_all(
                [
                    ("Push Game", p_push),
                    ("Pull Game", p_pull_dst),
                    ("Sync Game", p_sync),
                    ("Conflict Game", p_conflict),
                ],
                sync_root,
            )
            by_name = {item.game_name: item.action for item in plan}
            self.assertEqual(by_name["Push Game"], "PUSH")
            self.assertEqual(by_name["Pull Game"], "PULL")
            self.assertEqual(by_name["Sync Game"], "IN_SYNC")
            self.assertEqual(by_name["Conflict Game"], "CONFLICT")

            # Three-way decision against the last synced digest (base), not timestamps.
            dev_a = root / "dev_a"
            a_file = _make_prefix_with_save(dev_a, content=b"v1")
            push_game_saves("TS Game", dev_a, sync_root)
            dev_b = root / "dev_b"
            dev_b.mkdir()
            updated_at = time.time()
            self.assertEqual(plan_sync_all([("TS Game", dev_b)], sync_root)[0].action, "PULL")
            pull_game_saves("TS Game", dev_b, sync_root, snapshots_root=root / "snaps_b")
            self.assertEqual(plan_sync_all([("TS Game", dev_b)], sync_root)[0].action, "IN_SYNC")

            # Only local changed (even with an older mtime) -> PUSH.
            a_file.write_bytes(b"v2-local")
            os.utime(a_file, (updated_at - 1000, updated_at - 1000))
            self.assertEqual(plan_sync_all([("TS Game", dev_a)], sync_root)[0].action, "PUSH")
            push_game_saves("TS Game", dev_a, sync_root)

            # Device B only has the old base -> remote changed only -> PULL.
            self.assertEqual(plan_sync_all([("TS Game", dev_b)], sync_root)[0].action, "PULL")

            # Both changed since base -> CONFLICT even if B's files are newer.
            b_file = next((dev_b / "drive_c").rglob("save.dat"))
            b_file.write_bytes(b"v2-from-b")
            self.assertEqual(plan_sync_all([("TS Game", dev_b)], sync_root)[0].action, "CONFLICT")

            # No base recorded on this device and digests differ -> CONFLICT.
            dev_c = root / "dev_c"
            _make_prefix_with_save(dev_c, content=b"other")
            self.assertEqual(plan_sync_all([("TS Game", dev_c)], sync_root)[0].action, "CONFLICT")


def test_m31_b07_sync_reconciliation_symlink_saves_size_and_slug_collision(tmp_path: Path) -> None:
    sync_root = tmp_path / "sync"
    src_pfx = tmp_path / "src_pfx"
    (src_pfx / "drive_c" / "users" / "steamuser" / "Documents").mkdir(parents=True)
    (src_pfx / "drive_c" / "users" / "steamuser" / "Documents" / "s.sav").write_bytes(b"remote-save")
    pushed = save_sync.push_game_saves("CrossUser", src_pfx, sync_root)
    assert pushed is not None

    # Pull into a non-Proton Wine prefix (users/alex) must immediately report IN_SYNC!
    dst_pfx = tmp_path / "dst_pfx"
    (dst_pfx / "drive_c" / "users" / "alex" / "Documents").mkdir(parents=True)
    pulled, _ = save_sync.pull_game_saves("CrossUser", dst_pfx, sync_root, snapshots_root=tmp_path / "s")
    assert pulled == 1
    assert (dst_pfx / "drive_c" / "users" / "alex" / "Documents" / "s.sav").read_bytes() == b"remote-save"
    plan = save_sync.plan_sync_all([("CrossUser", dst_pfx)], sync_root)
    assert plan[0].action == "IN_SYNC"

    # Refuse to restore symlinked revision ZIPs.
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("save/users/alex/Documents/s.sav", b"evil")
    sym_sync = tmp_path / "sym_sync"
    (sym_sync / "crossuser" / "revs").mkdir(parents=True)
    (sym_sync / "crossuser" / "revs" / pushed.name).symlink_to(evil_zip)
    with pytest.raises(RuntimeError, match="checksum mismatch"):
        save_sync.pull_game_saves("CrossUser", dst_pfx, sym_sync)
    assert (dst_pfx / "drive_c" / "users" / "alex" / "Documents" / "s.sav").read_bytes() == b"remote-save"

    # collect_save_targets keeps distinct games colliding on slug ("DOOM" 1993 vs 2016) with distinct prefixes.
    pfx1 = tmp_path / "pfx1"
    pfx2 = tmp_path / "pfx2"
    (pfx1 / "drive_c").mkdir(parents=True)
    (pfx2 / "drive_c").mkdir(parents=True)
    fake_win = SimpleNamespace(
        _standalone_games=[
            SimpleNamespace(
                name="DOOM",
                prefix_dir=pfx1,
                game_dir=tmp_path / "g1",
                steam_appid=None,
                uid="g1",
            )
        ],
        paths=None,
        _steam_shortcuts=[],
        _external_games=[
            SimpleNamespace(name="DOOM", prefix_dir=pfx2, game_dir=tmp_path / "g2", runner="wine", source="heroic")
        ],
        _external_save_targets=[],
    )
    targets = ssd.collect_save_targets(fake_win)  # type: ignore[arg-type]
    assert len(targets) == 2
    assert {t.prefix_dir for t in targets} == {pfx1, pfx2}


class TestSaveSyncRegressions(unittest.TestCase):
    def test_save_sync_pull_rejects_sha256_mismatch(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            src_pfx = root / "src_pfx"
            dst_pfx = root / "dst_pfx"
            sync_root = root / "sync"
            snaps_root = root / "snaps"

            src_save = src_pfx / "drive_c" / "users" / "deck" / "Documents" / "save.dat"
            src_save.parent.mkdir(parents=True)
            src_save.write_bytes(b"REMOTE")

            dst_save = dst_pfx / "drive_c" / "users" / "deck" / "Documents" / "save.dat"
            dst_save.parent.mkdir(parents=True)
            dst_save.write_bytes(b"LOCAL_SAFE")

            pushed_zip = push_game_saves("TamperGame", src_pfx, sync_root)
            self.assertIsNotNone(pushed_zip)
            assert pushed_zip is not None

            # a damaged (or half-transferred) revision: one byte of the stored save changed
            import struct
            import zipfile

            with zipfile.ZipFile(pushed_zip) as zf:
                info = next(i for i in zf.infolist() if i.filename.endswith("save.dat"))
            data = bytearray(pushed_zip.read_bytes())
            name_len, extra_len = struct.unpack("<HH", data[info.header_offset + 26:info.header_offset + 30])
            data[info.header_offset + 30 + name_len + extra_len] ^= 0xFF  # first byte of the stored data
            pushed_zip.write_bytes(bytes(data))

            with self.assertRaises(RuntimeError) as ctx:
                pull_game_saves("TamperGame", dst_pfx, sync_root, snapshots_root=snaps_root)
            self.assertIn("checksum mismatch", str(ctx.exception))
            self.assertEqual(dst_save.read_bytes(), b"LOCAL_SAFE")

    def test_pull_game_saves_restores_revision_time(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            prefix = root / "target"
            sync_root = root / "sync"
            saved = _make_prefix_with_save(source, content=b"SAVE")
            revision = push_game_saves("Game", source, sync_root)
            assert revision is not None
            created_at = repo.read_revision(revision).created_at

            count, _ = pull_game_saves("Game", prefix, sync_root, snapshots_root=root / "snaps")

            self.assertEqual(count, 1)
            rel = saved.relative_to(source)
            self.assertAlmostEqual((prefix / rel).stat().st_mtime, created_at, delta=1.0)

    def test_push_game_saves_allows_exact_max_entries_and_rejects_excess(self) -> None:
        from unittest.mock import patch

        from home2play import save_sync

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            pfx = root / "pfx"
            save_dir = pfx / "drive_c" / "users" / "steamuser" / "AppData" / "Local" / "MyGame"
            save_dir.mkdir(parents=True)
            (save_dir / "s1.dat").write_bytes(b"ONE")
            (save_dir / "s2.dat").write_bytes(b"TWO")
            sync_root = root / "sync"

            with patch.object(save_snapshot, "_RESTORE_MAX_ENTRIES", 2):
                out_zip = save_sync.push_game_saves("MyGame", pfx, sync_root)
                self.assertIsNotNone(out_zip)
                self.assertTrue(out_zip.is_file())

                (save_dir / "s3.dat").write_bytes(b"THREE")
                with (
                    patch.object(
                        save_sync.zipfile,
                        "ZipFile",
                        side_effect=AssertionError("should not compress"),
                    ),
                    self.assertRaisesRegex(RuntimeError, "maximum entry count"),
                ):
                    save_sync.push_game_saves("MyGame", pfx, sync_root)


def test_push_game_saves_rejects_total_over_limit_before_compression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pfx = tmp_path / "pfx"
    docs = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "BigSave"
    docs.mkdir(parents=True)
    (docs / "part1.sav").write_bytes(b"a" * 60)
    (docs / "part2.sav").write_bytes(b"b" * 60)
    sync_root = tmp_path / "sync"
    save_sync_repo.open_sync_root(sync_root, initialize=True)

    monkeypatch.setattr(save_snapshot, "_RESTORE_MAX_TOTAL_BYTES", 100)
    monkeypatch.setattr(save_discovery, "_RESTORE_MAX_TOTAL_BYTES", 100)
    monkeypatch.setattr(
        save_sync.zipfile,
        "ZipFile",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not compress")),
    )
    with pytest.raises(RuntimeError, match="120 B") as err:
        save_sync.push_game_saves("BigGame", pfx, sync_root)
    assert "100 B" in str(err.value)


def test_push_game_saves_rejects_single_file_over_limit_with_filename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pfx = tmp_path / "pfx"
    docs = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "BigFile"
    docs.mkdir(parents=True)
    (docs / "world_3.sav").write_bytes(b"x" * 60)
    sync_root = tmp_path / "sync"
    save_sync_repo.open_sync_root(sync_root, initialize=True)

    monkeypatch.setattr(save_snapshot, "_RESTORE_MAX_FILE_BYTES", 50)
    monkeypatch.setattr(save_discovery, "_RESTORE_MAX_FILE_BYTES", 50)
    monkeypatch.setattr(
        save_sync.zipfile,
        "ZipFile",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not compress")),
    )
    with pytest.raises(RuntimeError, match="world_3\\.sav") as err:
        save_sync.push_game_saves("BigFileGame", pfx, sync_root)
    assert "50 B" in str(err.value)


@pytest.mark.parametrize("action", ["IN_SYNC", "PUSH", "NO_SAVES"])
def test_damaged_revision_warning_is_translated_with_plan_reason(two: dict[str, Path], action: str) -> None:
    from home2play.i18n import set_language, tr

    prefix, root = two["a"], two["a_root"]
    if action != "NO_SAVES":
        _save(prefix, b"my save")
    if action == "IN_SYNC":
        assert push_game_saves(GAME, prefix, root) is not None
    _, folder, _ = save_sync._game_sync_folder(root, GAME, prefix, None)
    revisions = folder / repo.REVS_DIR
    revisions.mkdir(parents=True, exist_ok=True)
    (revisions / "truncated.zip").write_bytes(b"partial revision")
    item = _action(prefix, root)
    assert item.action == action and item.waiting == 1
    set_language("pt_BR")
    note = tr("save_sync.reason_waiting_note", count=1)
    reason = ssd._localize_sync_reason(item)
    assert reason.endswith(note) and reason.count(note) == 1
    assert ssd._localize_sync_reason(item.reason, item.reason_code, item.reason_params) == reason


def _machine(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, machine_id: str) -> None:
    path = tmp_path / f"machine-id-{machine_id[:4]}"
    path.write_text(machine_id + "\n")
    monkeypatch.setattr(save_sync_repo, "_MACHINE_ID_FILES", (path,))


def test_device_id_comes_back_after_the_state_folder_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _machine(monkeypatch, tmp_path, "1" * 32)
    first = save_sync_repo.device_id()
    (save_sync_repo._state_dir() / "device_id").unlink()  # "Remove everything", a cleaned home...
    assert save_sync_repo.device_id() == first
    assert "1" * 32 not in first  # the machine-id itself is never used as is
    _machine(monkeypatch, tmp_path, "2" * 32)
    assert save_sync_repo.device_id() == first  # an id already saved is kept
    (save_sync_repo._state_dir() / "device_id").unlink()
    assert save_sync_repo.device_id() != first  # another computer gets another id


def test_device_id_is_random_without_a_machine_id(tmp_path: Path) -> None:
    first = save_sync_repo.device_id()
    (save_sync_repo._state_dir() / "device_id").unlink()
    assert save_sync_repo.device_id() != first


def test_base_recorded_under_a_lost_device_id_is_still_this_computers(
    two: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported case: the id changed, so a folder this device pushed to read as a conflict."""
    _machine(monkeypatch, tmp_path, "a" * 32)
    with mock.patch.object(save_sync, "_device_scope_id", return_value="old-id"):
        _save(two["a"], b"v1")
        assert push_game_saves(GAME, two["a"], two["a_root"]) is not None
    _save(two["a"], b"v2 played later")
    with mock.patch.object(save_sync, "_device_scope_id", return_value="new-id"):
        item = _action(two["a"], two["a_root"])
        assert (item.action, item.reason_code) == ("PUSH", "local_changed")
        # another computer mounting the same prefix still does not inherit this base
        _machine(monkeypatch, tmp_path, "b" * 32)
        assert _action(two["a"], two["a_root"]).reason_code == "no_base"


def test_old_bases_without_a_machine_tag_are_not_adopted(
    two: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with mock.patch.object(save_sync, "_device_scope_id", return_value="old-id"):
        _save(two["a"], b"v1")
        assert push_game_saves(GAME, two["a"], two["a_root"]) is not None  # no machine-id: no tag
    _machine(monkeypatch, tmp_path, "a" * 32)
    _save(two["a"], b"v2")
    with mock.patch.object(save_sync, "_device_scope_id", return_value="new-id"):
        assert _action(two["a"], two["a_root"]).reason_code == "no_base"


def test_newer_version_in_the_lan_copies_is_pointed_out(two: dict[str, Path], tmp_path: Path) -> None:
    """The folder compared with is behind the LAN copies: say so instead of offering only the old one."""
    folder, lan = two["a_root"], tmp_path / "lan"
    lan.mkdir()
    _save(two["a"], b"v1")
    assert push_game_saves(GAME, two["a"], folder) is not None
    with mock.patch.object(time, "time", return_value=time.time() + 60):
        _save(two["b"], b"v2 from the other device")
        assert push_game_saves(GAME, two["b"], lan) is not None

    plan = save_sync.mark_newer_elsewhere(plan_sync_all([(GAME, two["a"])], folder), folder, lan)
    assert plan[0].newer_elsewhere is not None
    note = ssd._newer_elsewhere_note(plan[0])
    assert "Sync on LAN" in note

    _save(two["a"], b"v2 from the other device")  # once applied here, nothing to point out
    plan = save_sync.mark_newer_elsewhere(plan_sync_all([(GAME, two["a"])], folder), folder, lan)
    assert plan[0].newer_elsewhere is None
    plan = save_sync.mark_newer_elsewhere(plan_sync_all([(GAME, two["a"])], lan), lan, lan)  # same folder
    assert plan[0].newer_elsewhere is None
    assert "This device" in ssd._local_saves_line(plan[0])


def test_newest_base_of_this_computer_wins_after_several_lost_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _machine(monkeypatch, tmp_path, "a" * 32)
    pfx, root = tmp_path / "pfx", tmp_path / "sync"
    pfx.mkdir()
    root.mkdir()
    for device, rev, at in (("id-2", "rev-new", 200.0), ("id-1", "rev-old", 100.0)):
        with mock.patch.object(save_sync, "_device_scope_id", return_value=device), \
                mock.patch.object(save_sync.time, "time", return_value=at):
            save_sync._record_sync_base(pfx, root, GAME, "d", rev_id=rev)
    with mock.patch.object(save_sync, "_device_scope_id", return_value="id-3"):
        assert save_sync._read_sync_base_rev(pfx, root, GAME) == "rev-new"


def test_newer_lan_version_still_pointed_out_when_another_lan_one_matches_here(
    two: dict[str, Path], tmp_path: Path,
) -> None:
    folder, lan, lan_c = two["a_root"], tmp_path / "lan", tmp_path / "lan_c"
    lan.mkdir()
    lan_c.mkdir()
    dev_c = tmp_path / "dev_c"
    _save(two["a"], b"v1")
    assert push_game_saves(GAME, two["a"], folder) is not None
    now = time.time()
    with mock.patch.object(time, "time", return_value=now + 60):
        _save(two["b"], b"v2 from B")
        assert push_game_saves(GAME, two["b"], lan) is not None
    with mock.patch.object(time, "time", return_value=now + 120):
        _save(dev_c, b"v3 from C")
        assert push_game_saves(GAME, dev_c, lan_c) is not None
    _transport(lan_c, lan)  # two offline branches in the LAN copies
    _save(two["a"], b"v3 from C")  # this device already has the newest one
    plan = save_sync.mark_newer_elsewhere(plan_sync_all([(GAME, two["a"])], folder), folder, lan)
    newer = plan[0].newer_elsewhere
    assert newer is not None and newer.content_digest != plan[0].local_digest


@pytest.mark.parametrize("size,count", [(0xfffffffe, 1), (0, 20002)])
def test_zip_limits_before_open(tmp_path: Path, size: int, count: int) -> None:
    import struct

    path = tmp_path / "save.zip"
    path.write_bytes(struct.pack("<4s4H2IH", b"PK\x05\x06", 0, 0, count, count, size, 0, 0))
    with mock.patch.object(zipfile, "ZipFile", side_effect=AssertionError("opened before checking limits")):
        with pytest.raises(repo.RevisionInvalid):
            repo.read_revision(path)
        with pytest.raises(zipfile.BadZipFile):
            save_sync.archive_has_steamcloud(path)


@pytest.mark.parametrize("cloud", [False, True])
def test_running_steam_only_blocks_actual_cloud_restore(tmp_path: Path, cloud: bool) -> None:
    src, dest, sync = tmp_path / "src", tmp_path / "dest", tmp_path / "sync"
    _save(src, b"new")
    _save(dest, b"old")
    remote = tmp_path / "remote"
    remote.mkdir()
    if cloud:
        (remote / "slot.sav").write_bytes(b"cloud")
    assert push_game_saves(GAME, src, sync, extra_dirs=(("steamcloud", remote),)) is not None
    extra = (("steamcloud", tmp_path / "local"),)
    item = plan_sync_all([save_sync.SyncGameTarget(GAME, dest, extra_dirs=extra)], sync)[0]
    assert ssd._pull_targets_cloud(item, "") is cloud
    check = Mock(return_value=True)

    def pull() -> None:
        pull_game_saves(GAME, dest, sync, extra_dirs=extra, steam_running=check, snapshots_root=tmp_path / "snaps")

    if cloud:
        with pytest.raises(RuntimeError, match=ssd.tr("saves.steam_running")[:10]):
            pull()
        check.assert_called_once()
        assert (dest / REL).read_bytes() == b"old"
        assert not (tmp_path / "local/slot.sav").exists()
        check.return_value = False
        pull()
        assert (tmp_path / "local/slot.sav").read_bytes() == b"cloud"
    else:
        pull()
        check.assert_not_called()
    assert (dest / REL).read_bytes() == b"new"


def _write_raw_rev_zip(revs_dir: Path, rev_id: str, parents: list[str], payload: bytes = b"ok") -> Path:
    import hashlib

    revs_dir.mkdir(parents=True, exist_ok=True)
    zp = revs_dir / f"{rev_id}.zip"
    rel = "slot.sav"
    digest = hashlib.sha256(f"{rel}\0{len(payload)}\0".encode() + payload).hexdigest()
    manifest = {
        "format": repo.FORMAT,
        "rev_id": rev_id,
        "parents": parents,
        "content_digest": digest,
        "file_count": 1,
        "uncompressed_bytes": len(payload),
        "created_at": 1700000000.0,
    }
    with zipfile.ZipFile(zp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(repo.REV_MANIFEST, json.dumps(manifest))
        zf.writestr(f"save/{rel}", payload)
    return zp


def test_cleanup_blocks_self_reference_and_cycles(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    revs = game_dir / repo.REVS_DIR
    # 1) Self-reference is rejected on read (lands in waiting)
    self_id = "1" * 32
    zp = _write_raw_rev_zip(revs, self_id, [self_id])
    with pytest.raises(repo.RevisionInvalid):
        repo.read_revision(zp)
    zp.unlink()

    # 2) Pure 2-node cycle with no heads must never mark all revisions for removal
    a, b = "a" * 32, "b" * 32
    _write_raw_rev_zip(revs, a, [b])
    _write_raw_rev_zip(revs, b, [a])
    assert repo.plan_cleanup(game_dir).remove == ()

    # 3) Cycle reachable from a valid head must also block cleanup
    h = "c" * 32
    _write_raw_rev_zip(revs, h, [a])
    assert repo.plan_cleanup(game_dir).remove == ()


def test_cleanup_blocks_when_waiting_or_corrupt_kept_revision(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    revs = game_dir / repo.REVS_DIR
    ids = [f"{i:032x}" for i in range(1, 7)]
    for idx, rid in enumerate(ids):
        _write_raw_rev_zip(revs, rid, [ids[idx - 1]] if idx > 0 else [], payload=f"v{idx}".encode())

    # Pending invalid ZIP in waiting blocks cleanup
    junk = revs / f"{'f' * 32}.zip"
    junk.write_bytes(b"not a zip")
    assert repo.plan_cleanup(game_dir).remove == ()
    junk.unlink()

    plan = repo.plan_cleanup(game_dir)
    assert len(plan.remove) == 3

    # Corrupt payload of the head (manifest still readable) -> apply_cleanup must abort and delete nothing
    head_zip = revs / f"{ids[-1]}.zip"
    with zipfile.ZipFile(head_zip, "r") as zf:
        manifest_bytes = zf.read(repo.REV_MANIFEST)
    with zipfile.ZipFile(head_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(repo.REV_MANIFEST, manifest_bytes)
        zf.writestr("save/slot.sav", b"CORRUPTED-PAYLOAD")
    assert repo.apply_cleanup(plan) == 0
    assert all((revs / f"{rid}.zip").is_file() for rid in ids)
