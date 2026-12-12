"""Ludusavi "home" saves only in allowed folders, covered by safety snapshots; Steam cloud only into its own app."""

from __future__ import annotations

import hashlib
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from home2play import ludusavi as lds
from home2play import save_sync, save_sync_repo, steam_paths
from home2play.i18n import tr
from home2play.ui_dialogs import save_sync_dialog as ssd

ALLOWED = ".local/share/Game/save.dat"
BLOCKED = (
    ".ssh/authorized_keys",
    ".config/autostart/evil.desktop",
    ".config/autostart/run",
    ".bashrc",
    ".local/share/Game/launcher.desktop",
    ".local/share/applications/x.desktop",
    ".local/bin/tool",
    "Syncthing/Game/save.dat",
)


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir()
    monkeypatch.setattr(save_sync, "_home_root", lambda: h)
    return h


def _zip(path: Path, entries: dict[str, bytes], executable: tuple[str, ...] = ()) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (0o100755 if name in executable else 0o100644) << 16
            zf.writestr(info, data)
    return path


def _unix_backup(tmp_path: Path, name: str, files: dict[str, bytes]) -> Path:
    folder = tmp_path / "linux-backup" / name
    lines = [f"name: {name}", "drives:", '  drive-0: ""', "backups:", '  - name: "."', '    when: "2025-12-04T15:02:54Z"',
             "    os: linux", "    files:"]
    for original, data in files.items():
        dst = folder / "drive-0" / original.lstrip("/")
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
        lines += [f"      {original}:", f"        hash: {hashlib.sha1(data).hexdigest()}", f"        size: {len(data)}"]  # noqa: S324
    lines += ["    registry:", "      hash: ~", "    children: []"]
    (folder / "mapping.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return folder


def test_import_skips_home_files_and_writes_nothing_to_home(tmp_path: Path) -> None:
    files = {f"/home/deck/{rel}": rel.encode() for rel in (ALLOWED, *BLOCKED)}
    folder = _unix_backup(tmp_path, "Game", files)
    snaps = tmp_path / "snaps"
    snap, stored, skipped, _ = lds.import_ludusavi_to_snapshot(folder, home=tmp_path / "x", dest_root=snaps)
    assert snap is None and (stored, skipped) == (0, 1 + len(BLOCKED))

    home = tmp_path / "deckhome"
    home.mkdir()
    direct = _unix_backup(tmp_path / "d", "Game", {f"{home}/{rel}": rel.encode() for rel in (ALLOWED, *BLOCKED)})
    res = lds.import_ludusavi(direct, tmp_path / "pfx", "Game", home=home, dest_root=snaps)
    assert (res.restored, res.skipped) == (0, 1 + len(BLOCKED))
    assert list(home.rglob("*")) == []


def test_restore_skips_legacy_home_entries_and_lists_them(tmp_path: Path, home: Path) -> None:
    snap_path = tmp_path / "snaps" / "game" / "s.zip"
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(snap_path, "w") as zf:
        zf.writestr("snap/users/steamuser/Documents/save.dat", b"pfx-save")
        zf.writestr(f"snap/home/{ALLOWED}", b"legacy-home")
        zf.writestr("snap/home/.config/Game/config.lua", b"legacy-lua")
        sym_info = zipfile.ZipInfo("snap/home/.local/share/Game/link")
        sym_info.external_attr = 0o120777 << 16
        zf.writestr(sym_info, b"/etc/passwd")
    skipped: list[str] = []
    count, _safety = save_sync.restore_snapshot_safely(
        snap_path, tmp_path / "pfx", "Game", dest_root=tmp_path / "snaps", skipped=skipped
    )
    assert count == 1
    assert sorted(skipped) == [".config/Game/config.lua", ".local/share/Game/link", ALLOWED]
    assert (tmp_path / "pfx" / "drive_c" / "users" / "steamuser" / "Documents" / "save.dat").read_bytes() == b"pfx-save"
    assert list(home.rglob("*")) == []


def test_restore_rejects_home_only_snapshots(tmp_path: Path, home: Path) -> None:
    snap = tmp_path / "snaps" / "game" / "home-only.zip"
    snap.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(snap, "w") as zf:
        zf.writestr("snap/home/.config/Game/config.lua", b"legacy-lua")
        sym_info = zipfile.ZipInfo("snap/home/.local/share/Game/link")
        sym_info.external_attr = 0o120777 << 16
        zf.writestr(sym_info, b"/etc/passwd")
    with pytest.raises(RuntimeError, match="legacy home-folder"):
        save_sync.restore_snapshot_safely(snap, tmp_path / "pfx", "Game", dest_root=tmp_path / "snaps")
    assert list(home.rglob("*")) == []

@pytest.mark.parametrize("include_prefix_save", [False, True])
def test_pull_skips_legacy_home_entries(tmp_path: Path, home: Path, include_prefix_save: bool) -> None:
    sync_root = tmp_path / "sync"
    save_sync_repo.open_sync_root(sync_root)
    rev_id = save_sync_repo.new_rev_id()
    entries = {f"save/home/{ALLOWED}": b"legacy-home"}
    if include_prefix_save:
        entries["save/users/player/Documents/save.dat"] = b"prefix-save"
    archive = _zip(sync_root / "game" / "revs" / f"{rev_id}.zip", entries)
    with zipfile.ZipFile(archive, "a") as zf:
        digest, count, size = save_sync_repo.save_entries_digest(zf)
        zf.writestr(
            save_sync_repo.REV_MANIFEST,
            save_sync_repo.revision_manifest(rev_id, (), "a" * 32, digest, count, size, "Game"),
        )
    prefix = tmp_path / "prefix"
    (prefix / "drive_c").mkdir(parents=True)
    skipped: list[str] = []
    if include_prefix_save:
        restored, _ = save_sync.pull_game_saves(
            "Game", prefix, sync_root, snapshots_root=tmp_path / "snaps", skipped=skipped,
        )
        assert restored == 1
        assert skipped == [ALLOWED]
    else:
        with pytest.raises(RuntimeError, match="legacy home-folder"):
            save_sync.pull_game_saves("Game", prefix, sync_root, snapshots_root=tmp_path / "snaps")
        assert not (prefix / ".deckinstall_sync_base.json").exists()
        assert not (prefix / ".deckinstall_sync_link.json").exists()
    assert list(home.rglob("*")) == []


def _cloud_import(tmp_path: Path) -> tuple[Path, Path]:
    folder = _unix_backup(tmp_path, "Cloud", {"/home/deck/.local/share/Steam/userdata/1/311340/remote/slot": b"saved"})
    snap, _, _, _ = lds.import_ludusavi_to_snapshot(folder, home=tmp_path / "x", dest_root=tmp_path / "snaps")
    assert snap is not None
    assert save_sync.snapshot_steamcloud_appid(snap) == "311340"
    return snap, tmp_path / "userdata" / "999" / "remote"


def test_steam_cloud_of_another_app_is_refused(tmp_path: Path) -> None:
    snap, cloud = _cloud_import(tmp_path)
    cloud.mkdir(parents=True)
    (cloud / "slot").write_bytes(b"other-game")
    with pytest.raises(save_sync.SteamCloudAppMismatch):
        save_sync.restore_snapshot_safely(snap, tmp_path / "pfx", "Cloud", dest_root=tmp_path / "snaps",
                                          extra_dirs=(("steamcloud", cloud),), steam_appid=999)
    assert (cloud / "slot").read_bytes() == b"other-game"

    t = ssd.SaveTarget("Cloud", tmp_path / "pfx", None, 999, None, "steam", (("steamcloud", cloud),))
    entry = save_sync.SaveArchiveEntry(snap, "save_snapshot", "", "cloud", 0.0, 0)
    with mock.patch.object(ssd, "is_steam_running", return_value=False), pytest.raises(RuntimeError) as err:
        ssd._restore_job(t, entry)
    assert str(err.value) == tr("saves.steamcloud_appid_mismatch", snap="311340", target=999)

    right = tmp_path / "userdata" / "311340" / "remote"
    t = ssd.SaveTarget("Cloud", tmp_path / "pfx", None, 311340, None, "steam", (("steamcloud", right),))
    with mock.patch.object(ssd, "is_steam_running", return_value=False):
        res = ssd._restore_job(t, entry)
    assert isinstance(res, tuple)
    count, _safety, skipped = res
    assert (count, skipped) == (1, 0) and (right / "slot").read_bytes() == b"saved"


def test_steam_cloud_restore_refused_while_steam_runs(tmp_path: Path) -> None:
    snap, _ = _cloud_import(tmp_path)
    cloud = tmp_path / "userdata" / "311340" / "remote"
    t = ssd.SaveTarget("Cloud", tmp_path / "pfx", None, 311340, None, "steam", (("steamcloud", cloud),))
    entry = save_sync.SaveArchiveEntry(snap, "save_snapshot", "", "cloud", 0.0, 0)
    with mock.patch.object(ssd, "is_steam_running", return_value=True), \
            mock.patch.object(ssd, "restore_snapshot_safely") as restore, pytest.raises(RuntimeError) as err:
        ssd._restore_job(t, entry)
    assert str(err.value) == tr("saves.steam_running")
    restore.assert_not_called()

    # A snapshot without Steam cloud files is not held back by an open Steam.
    plain = _zip(tmp_path / "snaps" / "cloud" / "p.zip", {"snap/users/steamuser/Documents/s.sav": b"x"})
    entry = save_sync.SaveArchiveEntry(plain, "save_snapshot", "", "cloud", 0.0, 0)
    with mock.patch.object(ssd, "is_steam_running", return_value=True), \
            mock.patch.object(ssd, "restore_snapshot_safely", return_value=(1, None)) as restore:
        assert ssd._restore_job(t, entry) == (1, None, 0)
    restore.assert_called_once()


def test_zip_total_size_guard(tmp_path: Path) -> None:
    # Craft zip metadata exceeding _RESTORE_MAX_TOTAL_BYTES without writing huge payload.
    zpath = tmp_path / "big.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("users/steamuser/Saved Games/a.sav", b"x")
    # Two entries, each under the per-file limit, together over the total one.
    half = save_sync._RESTORE_MAX_TOTAL_BYTES // 2 + 1
    fake_infos = [
        mock.Mock(filename=f"users/steamuser/Saved Games/{n}.sav", file_size=half, external_attr=0,
                  compress_type=zipfile.ZIP_DEFLATED, is_dir=lambda: False)
        for n in "ab"
    ]
    fake_zf = mock.MagicMock()
    fake_zf.__enter__.return_value = fake_zf
    fake_zf.infolist.return_value = fake_infos
    with (
        mock.patch.object(save_sync.zipfile, "ZipFile", return_value=fake_zf),
        mock.patch.object(save_sync, "_RESTORE_MAX_FILE_BYTES", half),
        pytest.raises(RuntimeError, match="maximum uncompressed size"),
    ):
        save_sync._restore_saves_archive(zpath, tmp_path / "pfx", None)


def test_a37_restore_job_invalidates_process_cache_and_checks_running_wine_game(tmp_path: Path) -> None:
    snap = tmp_path / "snap.zip"
    with zipfile.ZipFile(snap, "w") as zf:
        zf.writestr("snap/steamcloud/slot.sav", b"cloud")

    steam_paths._process_cache["steam"] = (steam_paths.time.monotonic(), False)
    cloud_dir = tmp_path / "cloud"
    cloud_dir.mkdir()
    target = ssd.SaveTarget("G", tmp_path / "pfx", None, 42, None, "steam", (("steamcloud", cloud_dir),))
    entry = save_sync.SaveArchiveEntry(snap, "save_snapshot", "", "g", 0.0, 0)

    seen_cache_cleared = False

    def fake_steam_running() -> bool:
        nonlocal seen_cache_cleared
        seen_cache_cleared = "steam" not in steam_paths._process_cache
        return False

    with (
        mock.patch.object(ssd, "is_steam_running", side_effect=fake_steam_running),
        mock.patch.object(ssd, "_is_wine_game_running", return_value=True),
        pytest.raises(RuntimeError, match="running"),
    ):
        ssd._restore_job(target, entry)
    assert seen_cache_cleared
