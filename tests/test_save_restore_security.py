"""Security tests for save_sync restore: game/ save-root confinement and blocked code suffixes."""

from __future__ import annotations

import zipfile
from pathlib import Path
from unittest import mock

import pytest

from home2play import save_discovery, save_sync
from home2play import save_sync_repo as repo
from home2play.steam_prefixes import restore_entry_blocked


def _publish_crafted_revision(
    sync_root: Path,
    game_name: str,
    entries: dict[str, bytes],
    *,
    steam_appid: int | None = None,
) -> Path:
    repo.open_sync_root(sync_root, initialize=True)
    slug = save_sync._game_slug_hashed(game_name)
    game_sync_dir = sync_root / slug
    game_sync_dir.mkdir(parents=True, exist_ok=True)
    tmp_zip = repo.staging_file(game_sync_dir)
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in entries.items():
            zf.writestr(f"save/{arcname}", data)
        digest, count, total = repo.save_entries_digest(zf)
        rev_id = repo.new_rev_id()
        zf.writestr(
            repo.REV_MANIFEST,
            repo.revision_manifest(rev_id, (), repo.new_rev_id(), digest, count, total, game_name, steam_appid),
        )
    return repo.publish_revision(game_sync_dir, tmp_zip, rev_id)


# Local manifest index was removed: any game/ entry is now always refused fail-closed on pull/restore.
def test_game_section_always_refused_on_pull(tmp_path: Path) -> None:
    sync_root = tmp_path / "sync"
    snaps = tmp_path / "snaps"
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    game_dir = tmp_path / "game"
    game_dir.mkdir()

    _publish_crafted_revision(
        sync_root,
        "MyGame",
        {"game/saves/slot1.sl2": b"SL2DATA"},
        steam_appid=101,
    )

    with pytest.raises(RuntimeError, match="outside known save roots"):
        save_sync.pull_game_saves(
            "MyGame", pfx, sync_root, snapshots_root=snaps, game_dir=game_dir, steam_appid=101,
        )

    assert not (game_dir / "saves" / "slot1.sl2").exists()
    assert not snaps.exists()


@pytest.mark.parametrize(
    "bad_entry",
    [
        "game/renpy/main.py",
        "game/resources/app.asar",
    ],
)
def test_game_section_outside_save_root_rejects_entire_revision_without_writes(
    tmp_path: Path, bad_entry: str,
) -> None:
    sync_root = tmp_path / "sync"
    snaps = tmp_path / "snaps"
    pfx = tmp_path / "pfx"
    game_dir = tmp_path / "game"
    game_dir.mkdir()

    _publish_crafted_revision(
        sync_root,
        "MyGame",
        {
            "users/steamuser/Documents/valid.sav": b"VALID",
            "game/saves/slot1.sav": b"SLOT1",
            bad_entry: b"EVIL",
        },
        steam_appid=101,
    )

    with pytest.raises(RuntimeError, match="outside known save roots"):
        save_sync.pull_game_saves(
            "MyGame", pfx, sync_root, snapshots_root=snaps, game_dir=game_dir, steam_appid=101,
        )

    assert not pfx.exists()
    assert not snaps.exists()
    assert list(game_dir.iterdir()) == []


def test_game_section_rejected_when_no_known_game_save_roots(tmp_path: Path) -> None:
    z = tmp_path / "rev.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("users/steamuser/Documents/MyGame/s.sav", b"OK")
        f.writestr("game/saves/slot1.sav", b"NOPE")

    pfx = tmp_path / "pfx"
    game_dir = tmp_path / "game"
    game_dir.mkdir()

    with pytest.raises(RuntimeError, match="outside known save roots"):
        save_sync._restore_saves_archive(z, pfx, game_dir, game_name="MyGame", steam_appid=101)

    assert not pfx.exists()
    assert list(game_dir.iterdir()) == []


def test_blocked_code_extensions_and_versioned_so_rejected_in_users(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "users" / "steamuser" / "Documents").mkdir(parents=True)
    z = tmp_path / "mixed.zip"
    blocked_names = [
        "libx.so.1",
        "libx.so.1.2.3",
        "evil.ocx",
        "main.py",
        "app.asar",
        "mod.lua",
    ]
    with zipfile.ZipFile(z, "w") as f:
        for name in blocked_names:
            f.writestr(f"users/steamuser/Documents/{name}", b"BAD")
        f.writestr("users/steamuser/Documents/ER0000.sl2", b"SL2")
        f.writestr("users/steamuser/Documents/autosave.ess", b"ESS")
        f.writestr("users/steamuser/Documents/persistent", b"NOEXT")
        f.writestr("users/steamuser/Documents/user.cfg", b"CFG")
        f.writestr("users/steamuser/Documents/user.config", b"CONFIGDATA")

    restored = save_sync._restore_saves_archive(z, pfx, None)
    docs = pfx / "drive_c" / "users" / "steamuser" / "Documents"

    assert restored == 5
    for name in blocked_names:
        assert not (docs / name).exists(), f"{name} should have been blocked"
    assert (docs / "ER0000.sl2").read_bytes() == b"SL2"
    assert (docs / "autosave.ess").read_bytes() == b"ESS"
    assert (docs / "persistent").read_bytes() == b"NOEXT"
    assert (docs / "user.cfg").read_bytes() == b"CFG"
    assert (docs / "user.config").read_bytes() == b"CONFIGDATA"


def test_registry_section_in_zip_is_ignored(tmp_path: Path) -> None:
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "users" / "steamuser" / "Documents").mkdir(parents=True)
    z = tmp_path / "reg.zip"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("users/steamuser/Documents/save.dat", b"SAVE")
        f.writestr("registry/registry.json", b'{"version":1,"entries":[{"hive":"HKCU","subkey":"Software\\\\G","lines":["\\"k\\"=\\"v\\""]}]}')

    restored = save_sync._restore_saves_archive(z, pfx, None)
    assert restored == 1
    assert (pfx / "drive_c" / "users" / "steamuser" / "Documents" / "save.dat").read_bytes() == b"SAVE"
    assert not (pfx / "user.reg").exists()


def test_local_snapshot_never_writes_game_or_registry_entries(tmp_path: Path) -> None:
    """game/ entries (from the dropped Ludusavi index) and registry/ exports are never restored:
    the install folder is outside the safety snapshot. Real saves in the same archive still are."""
    home = tmp_path / "home"
    snaps = home / "snapshots"
    snaps.mkdir(parents=True)
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    game_dir = tmp_path / "game"
    (game_dir / "old_root").mkdir(parents=True)
    (game_dir / "old_root" / "slot1.sav").write_bytes(b"CURRENT")

    snap = snaps / "local.zip"
    with zipfile.ZipFile(snap, "w") as f:
        f.writestr("snap/game/old_root/slot1.sav", b"OLD")
        f.writestr("snap/users/steamuser/Documents/My Games/x.sav", b"SAVE")

    with (
        mock.patch.object(save_discovery, "_home_root", return_value=home),
        mock.patch.object(save_sync, "_home_root", return_value=home),
    ):
        restored, _ = save_sync.restore_snapshot_safely(
            snap, pfx, "MyGame", game_dir=game_dir, steam_appid=101, dest_root=snaps,
        )
    assert restored == 1
    assert (game_dir / "old_root" / "slot1.sav").read_bytes() == b"CURRENT"
    docs = pfx / "drive_c" / "users" / "steamuser" / "Documents"
    assert (docs / "My Games" / "x.sav").read_bytes() == b"SAVE"
    assert not (docs / "reg.sav").exists()


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("libx.so.1", True),
        ("libx.so.1.2.3", True),
        ("ctrl.ocx", True),
        ("main.py", True),
        ("app.asar", True),
        ("save.sl2", False),
        ("save.ess", False),
        ("slot1", False),
        ("settings.cfg", False),
    ],
)
def test_restore_entry_blocked_unit(name: str, expected: bool) -> None:
    assert restore_entry_blocked(("users", "steamuser", "Documents", name), 0) is expected


def _make_game(tmp_path: Path) -> tuple[Path, Path]:
    game = tmp_path / "game"
    (game / "saves").mkdir(parents=True)
    (game / "Game.exe").write_bytes(b"orig")
    pfx = tmp_path / "pfx"
    (pfx / "drive_c" / "users" / "steamuser").mkdir(parents=True)
    return game, pfx


def test_restore_never_writes_executables(tmp_path: Path) -> None:
    game, pfx = _make_game(tmp_path)
    z_bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(z_bad, "w") as f:
        f.writestr("game/Game.exe", b"PWNED")
        f.writestr("game/saves/slot1.sav", b"SAVE")
    with pytest.raises(RuntimeError, match="outside known save roots"):
        save_sync._restore_saves_archive(z_bad, pfx, game, game_name="G")
    assert (game / "Game.exe").read_bytes() == b"orig"
    assert not (game / "saves" / "slot1.sav").exists()

    z = tmp_path / "a.zip"
    startup = "users/steamuser/AppData/Roaming/Microsoft/Windows/Start Menu/Programs/Startup/x.exe"
    with zipfile.ZipFile(z, "w") as f:
        f.writestr("users/steamuser/Documents/My Games/G/evil.exe", b"X")
        f.writestr("users/steamuser/Documents/My Games/G/helper.dll", b"X")
        f.writestr(startup, b"X")
        f.writestr("users/steamuser/Documents/My Games/G/slot1.sav", b"SAVE")
        f.writestr("users/steamuser/Documents/My Games/G/s.dat", b"S")
        info = zipfile.ZipInfo("users/steamuser/Documents/My Games/G/tool")
        info.external_attr = 0o755 << 16
        f.writestr(info, b"#!/bin/sh")
    save_sync._restore_saves_archive(z, pfx, game, game_name="G")
    assert (game / "Game.exe").read_bytes() == b"orig"
    docs = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / "G"
    assert not (docs / "evil.exe").exists()
    assert not (docs / "helper.dll").exists()
    assert not (docs / "tool").exists()
    assert not list((pfx / "drive_c").rglob("x.exe"))
    assert (docs / "slot1.sav").read_bytes() == b"SAVE"
    assert (docs / "s.dat").read_bytes() == b"S"


def test_interrupted_save_restore_journal_rolls_back_idempotently(tmp_path: Path) -> None:
    import os

    from home2play import operations

    prefix = tmp_path / "prefix"
    prefix.mkdir()
    existing = prefix / "slot1.sav"
    existing.write_bytes(b"original-1")
    untouched = prefix / "slot2.sav"
    untouched.write_bytes(b"original-2")
    created = prefix / "slot3.sav"

    # Simulate state after SIGKILL mid-commit:
    # - slot1 was moved to bak1 and replaced by tmp1
    # - slot2 still sits in place while bak2 is an empty placeholder
    # - slot3 (did not exist before) was already created from tmp3
    orig1_id = operations.path_identity(existing)
    orig2_id = operations.path_identity(untouched)
    bak1 = prefix / ".slot1.sav.abc.bak.tmp"
    os.replace(existing, bak1)
    tmp1 = prefix / ".slot1.sav.new.tmp"
    tmp1.write_bytes(b"new-1")
    tmp1_id = operations.path_identity(tmp1)
    os.replace(tmp1, existing)

    bak2 = prefix / ".slot2.sav.def.bak.tmp"
    bak2.write_bytes(b"")  # empty placeholder, different inode from orig2_id
    bak2_placeholder_id = operations.path_identity(bak2)
    tmp2 = prefix / ".slot2.sav.new.tmp"
    tmp2.write_bytes(b"new-2")
    tmp2_id = operations.path_identity(tmp2)

    tmp3 = prefix / ".slot3.sav.new.tmp"
    tmp3.write_bytes(b"new-3")
    tmp3_id = operations.path_identity(tmp3)
    os.replace(tmp3, created)

    jpath = operations.journal_dir("save_restore") / "interrupted-test.json"
    operations.write_journal(jpath, {
        "type": "save_restore",
        "lock_root": str(prefix.resolve()),
        "entries": [
            {"target": str(existing), "tmp": str(tmp1), "bak": str(bak1), "existed": True, "orig_id": orig1_id, "tmp_id": tmp1_id, "bak_placeholder_id": None},
            {"target": str(untouched), "tmp": str(tmp2), "bak": str(bak2), "existed": True, "orig_id": orig2_id, "tmp_id": tmp2_id, "bak_placeholder_id": bak2_placeholder_id},
            {"target": str(created), "tmp": str(tmp3), "bak": None, "existed": False, "orig_id": None, "tmp_id": tmp3_id, "bak_placeholder_id": None},
        ],
    }, "committing")

    recovered, pending = operations.reconcile_operations()
    assert recovered == 1 and pending == []
    assert not jpath.exists()
    assert existing.read_bytes() == b"original-1"
    assert untouched.read_bytes() == b"original-2"
    assert not created.exists()
    assert not bak1.exists() and not bak2.exists() and not tmp2.exists()

    # Running reconcile again is idempotent
    recovered2, pending2 = operations.reconcile_operations()
    assert (recovered2, pending2) == (0, [])
