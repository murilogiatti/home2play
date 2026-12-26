"""Tests for per-disk libraries: <disk>/DeckInstall/{Games,Prefixes,Caches} + library.json."""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from unittest import mock

import pytest

from home2play import library, standalone, standalone_launch, standalone_model
from home2play.manifest import MANIFEST_V2


@pytest.fixture
def media(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake /run/media/$USER with one mounted disk called SD."""
    media_root = tmp_path / "media"
    (media_root / "SD").mkdir(parents=True)
    monkeypatch.setattr(library, "default_mount_search_roots", lambda: [media_root])
    monkeypatch.setattr(library, "_is_mount", lambda p: p.parent == media_root)
    monkeypatch.setattr(standalone_model, "APPLICATIONS_DIR", tmp_path / "applications")
    monkeypatch.setattr(standalone_launch, "resolve_game_icon", lambda *a, **k: None)
    return media_root


def _source_game(tmp_path: Path, name: str = "Indie") -> Path:
    src = tmp_path / "Downloads" / name
    src.mkdir(parents=True)
    (src / "game.exe").write_bytes(b"MZ")
    return src


def test_mount_table_parsing_and_fs_type(tmp_path: Path) -> None:
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/nvme0n1p8 / ext4 rw 0 0\n"
        "/dev/mmcblk0p1 /run/media/deck/My\\040SD exfat rw 0 0\n",
        encoding="utf-8",
    )
    table = library.read_mount_table(mounts)
    assert (Path("/run/media/deck/My SD"), "exfat") in table
    assert library.fs_type_of(Path("/run/media/deck/My SD/DeckInstall"), table) == "exfat"
    assert library.fs_type_of(Path("/home/deck"), table) == "ext4"


def test_install_into_disk_library_uses_relative_paths(tmp_path: Path, media: Path) -> None:
    lib = library.ensure_library(media / "SD" / "DeckInstall", label="SD")
    assert lib.games_dir.is_dir() and lib.prefixes_dir.is_dir() and lib.caches_dir.is_dir()
    src = _source_game(tmp_path)

    game = standalone.install_standalone_game("Indie", src / "game.exe", src, library=lib)

    assert game.game_dir == lib.games_dir / "Indie"
    assert game.prefix_dir == lib.prefixes_dir / game.uid
    assert game.cache_dir == lib.caches_dir / game.uid
    data = json.loads((game.game_dir / MANIFEST_V2).read_text(encoding="utf-8"))
    assert data["game"]["dir"] == "Games/Indie"
    assert data["prefix"] == {"path": f"Prefixes/{game.uid}", "location": "library"}
    assert data["cache"]["path"] == f"Caches/{game.uid}"
    lib_file = library.read_library_file(lib.root)
    assert lib_file is not None
    assert lib_file["games"] == [{"id": game.uid, "name": "Indie", "dir": "Games/Indie"}]

    listed = standalone.list_standalone_games()
    assert [g.uid for g in listed] == [game.uid]

    standalone.remove_standalone_game(listed[0], delete_files=True)
    assert not game.prefix_dir.exists()
    lib_file = library.read_library_file(lib.root)
    assert lib_file is not None and lib_file["games"] == []


def test_default_install_goes_to_internal_library(tmp_path: Path, media: Path) -> None:
    src = _source_game(tmp_path)
    game = standalone.install_standalone_game("Indie", src / "game.exe", src)
    internal = library.internal_library_root()
    assert game.game_dir == internal / "Games" / "Indie"
    assert game.prefix_dir == internal / "Prefixes" / game.uid
    assert library.read_library_file(internal) is not None


def test_non_unix_disk_keeps_prefix_on_internal_disk(tmp_path: Path, media: Path) -> None:
    sd_root = media / "SD" / "DeckInstall"
    with mock.patch.object(library, "fs_type_of", side_effect=lambda p, t=None: "exfat" if "SD" in str(p) else "ext4"):
        lib = library.ensure_library(sd_root, label="SD")
        assert not lib.unix_fs
        assert not lib.prefixes_dir.exists()
        src = _source_game(tmp_path)
        game = standalone.install_standalone_game("Indie", src / "game.exe", src, library=lib)

    internal = library.internal_library_root()
    assert game.game_dir == sd_root / "Games" / "Indie"
    assert game.prefix_dir == internal / "Prefixes" / game.uid
    data = json.loads((game.game_dir / MANIFEST_V2).read_text(encoding="utf-8"))
    assert data["prefix"]["location"] == "internal"
    loaded = standalone._load_manifest(game.game_dir / MANIFEST_V2)
    assert loaded is not None and loaded.prefix_dir == game.prefix_dir


def test_unmounted_disk_lists_games_as_unavailable(tmp_path: Path, media: Path) -> None:
    lib = library.ensure_library(media / "SD" / "DeckInstall", label="SD")
    src = _source_game(tmp_path)
    game = standalone.install_standalone_game("Indie", src / "game.exe", src, library=lib)
    assert library.list_unavailable_games() == []

    (media / "SD").rename(tmp_path / "SD-ejected")  # the disk goes away

    libs = library.discover_libraries()
    sd = next(entry for entry in libs if entry.id == lib.id)
    assert not sd.available
    assert library.list_unavailable_games(libs) == [{"id": game.uid, "name": "Indie", "library": "SD"}]
    assert standalone.list_standalone_games() == []
    with pytest.raises(FileNotFoundError):
        standalone.install_standalone_game("Other", src / "game.exe", src, library=sd)


def test_disk_library_found_again_at_new_mount_point(tmp_path: Path, media: Path) -> None:
    lib = library.ensure_library(media / "SD" / "home2play", label="SD")
    src = _source_game(tmp_path)
    game = standalone.install_standalone_game("Indie", src / "game.exe", src, library=lib)

    (media / "SD").rename(media / "SD-renamed")  # remounted under another name

    libs = library.discover_libraries()
    assert [entry.root for entry in libs if entry.id == lib.id] == [media / "SD-renamed" / "home2play"]
    listed = standalone.list_standalone_games()
    assert len(listed) == 1
    assert listed[0].uid == game.uid
    assert listed[0].prefix_dir == (media / "SD-renamed" / "home2play" / "Prefixes" / game.uid).resolve()


def test_absent_game_cache_on_internal_disk_is_not_an_orphan(tmp_path: Path, media: Path) -> None:
    sd_root = media / "SD" / "home2play"
    with mock.patch.object(library, "fs_type_of", side_effect=lambda p, t=None: "exfat" if "SD" in str(p) else "ext4"):
        lib = library.ensure_library(sd_root, label="SD")
        src = _source_game(tmp_path)
        game = standalone.install_standalone_game("Indie", src / "game.exe", src, library=lib)
    assert game.cache_dir is not None
    game.cache_dir.mkdir(parents=True, exist_ok=True)
    stray = library.internal_library_root() / "Caches" / "stray"
    stray.mkdir(parents=True)

    (media / "SD").rename(tmp_path / "SD-ejected")

    orphans = {entry.path for entry in standalone.find_orphan_shader_caches()}
    assert stray in orphans
    assert game.cache_dir not in orphans


def test_install_tab_lists_libraries_disks_and_absent_games(tmp_path: Path, media: Path) -> None:
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from home2play import ui, ui_flow_install

    lib = library.ensure_library(media / "SD" / "home2play", label="SD")
    src = _source_game(tmp_path)
    standalone.install_standalone_game("Indie", src / "game.exe", src, library=lib)
    (media / "USB").mkdir()  # a mounted disk without a library
    old = library.ensure_library(media / "OLD" / "home2play", label="OLD")
    src2 = _source_game(tmp_path, "Gone")
    standalone.install_standalone_game("Gone", src2 / "game.exe", src2, library=old)
    (media / "OLD").rename(tmp_path / "OLD-ejected")

    app = QApplication.instance() or QApplication([])
    with (
        mock.patch.object(ui, "resolve_steam_paths", return_value=None),
        mock.patch.object(ui, "find_steam_root", return_value=None),
        mock.patch.object(ui_flow_install, "scan_all_games", return_value=[]),
        mock.patch.object(ui, "scan_external_launcher_games", return_value=[]),
    ):
        win = ui.MainWindow(app)
        win.settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
        win._refresh_libraries()
        combo = win.add_library_combo
        items = [str(combo.itemData(i)) for i in range(combo.count())]
        assert items == [
            f"lib:{library.internal_library_root()}",
            f"lib:{lib.root}",
            f"disk:{media / 'USB'}",
        ]
        assert not win.unavailable_banner.isHidden()
        assert "Gone (OLD)" in win.unavailable_banner.text()

        combo.setCurrentIndex(2)
        ok, chosen = win._selected_library()
        assert ok and chosen is not None
        assert chosen.root == media / "USB" / "home2play"
        assert library.read_library_file(chosen.root) is not None

        for w in list(win._active_workers):
            w.wait(2000)
        app.processEvents()
        win._active_workers.clear()
        win.close()


def test_library_record_game_preserves_extra_entry_fields(tmp_path: Path) -> None:
    lib_root = tmp_path / "DeckInstall"
    gdir = lib_root / "Games" / "G"
    gdir.mkdir(parents=True)
    (lib_root / library.LIBRARY_FILE).write_text(json.dumps({
        "schema": 1,
        "id": "lib-x",
        "games": [{"id": "g1", "name": "Old", "dir": "Games/G", "custom_tag": "keep-me"}],
    }))
    library.record_game(lib_root, "g1", "New Name", gdir)
    saved = library.read_library_file(lib_root)
    assert saved is not None
    assert saved["games"][0]["custom_tag"] == "keep-me"
    assert saved["games"][0]["name"] == "New Name"


def test_library_concurrent_record_and_corrupt_guard(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    lib_root = tmp_path / "DeckInstall"
    library.ensure_library(lib_root, label="Test", internal=True)

    errors: list[Exception] = []

    def _worker(idx: int) -> None:
        try:
            gdir = lib_root / "Games" / f"Game{idx}"
            gdir.mkdir(parents=True, exist_ok=True)
            library.record_game(lib_root, f"uid-{idx}", f"Game {idx}", gdir)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    data = library.read_library_file(lib_root)
    assert data is not None
    assert len(data["games"]) == 12

    # Corrupting library.json must NOT silently wipe it with games: [].
    (lib_root / library.LIBRARY_FILE).write_text("{corrupt", encoding="utf-8")
    with pytest.raises(OSError, match="corrupt"):
        library.ensure_library(lib_root, label="Test", internal=True)


def test_var_home_and_var_mnt_symlink_compatibility(tmp_path: Path) -> None:
    # library.list_mount_points deduplicates /mnt -> /var/mnt symlink roots
    var_mnt = tmp_path / "var" / "mnt"
    sd = var_mnt / "sdcard"
    sd.mkdir(parents=True)
    mnt_link = tmp_path / "mnt"
    mnt_link.symlink_to(var_mnt)
    with mock.patch.object(library, "_is_mount", side_effect=lambda p: p.name == "sdcard"):
        mounts = library.list_mount_points([mnt_link, var_mnt])
    assert len(mounts) == 1 and mounts[0].resolve() == sd.resolve()

    # library.library_for_path sets internal=True when HOME is a symlink (/home -> /var/home)
    var_home = tmp_path / "var" / "home" / "deck"
    var_home.mkdir(parents=True)
    home_link = tmp_path / "home_link"
    home_link.symlink_to(var_home)
    with (
        mock.patch.dict(os.environ, {"HOME": str(home_link)}),
        mock.patch.object(library, "INTERNAL_ROOT", home_link / library.LIBRARY_DIRNAME),
    ):
        internal = library.ensure_library(var_home / library.LIBRARY_DIRNAME, internal=True)
        gdir = internal.games_dir / "Sample"
        gdir.mkdir(parents=True)
        detected = library.library_for_path(gdir)
        assert detected is not None and detected.internal is True


def test_runtime_fallback_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tempfile

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "missing"))
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    folder = tmp_path / f"home2play-{os.geteuid()}"
    folder.mkdir()
    (folder / "home2play.lock").write_text(str(os.getppid()))
    assert library._another_window_open()
    target = folder.rename(tmp_path / "target")
    folder.symlink_to(target)
    assert not library._another_window_open()
    with mock.patch.object(os, "geteuid", return_value=os.geteuid() + 1):
        assert not library._another_window_open(target)


@pytest.mark.parametrize(
    ("fstype", "expected_net", "expected_unix"),
    [
        ("ext4", False, True),
        ("btrfs", False, True),
        ("xfs", False, True),
        ("exfat", False, False),
        ("ntfs3", False, False),
        ("cifs", True, False),
        ("smb3", True, False),
        ("nfs", True, False),
        ("nfs4", True, False),
        ("fuse.sshfs", True, False),
        ("fuse.gvfsd-fuse", True, False),
        ("fuse.rclone", True, False),
        ("9p", True, False),
    ],
)
def test_network_fs_classification(fstype: str, expected_net: bool, expected_unix: bool) -> None:
    assert library.is_network_fs(fstype) is expected_net
    assert library.supports_unix_prefixes(fstype) is expected_unix
    lib = library.Library(id="x", root=Path("/tmp/x"), label="X", internal=False, available=True, fs_type=fstype)
    assert lib.unix_fs is expected_unix


def test_list_mount_points_skips_network_and_autofs_mounts_without_stat(tmp_path: Path) -> None:
    mnt = tmp_path / "mnt"
    sd = mnt / "SD"
    auto_local = mnt / "AutoLocal"
    g15_nfs = mnt / "G15-NFS"
    g15_smb = mnt / "G15-SMB"
    g15_ssh = mnt / "G15-SSH"
    g15_autofs = mnt / "G15-AutoFS"
    g15_auto_nfs = mnt / "G15-AutoNFS"
    for folder in (sd, auto_local, g15_nfs, g15_smb, g15_ssh, g15_autofs, g15_auto_nfs):
        folder.mkdir(parents=True)

    fake_table = [
        (Path("/"), "ext4"),
        (sd, "ext4"),
        (auto_local, "autofs"),
        (auto_local, "ext4"),
        (g15_nfs, "nfs4"),
        (g15_smb, "cifs"),
        (g15_ssh, "fuse.sshfs"),
        (g15_autofs, "autofs"),
        (g15_auto_nfs, "autofs"),
        (g15_auto_nfs, "nfs4"),
    ]
    blocked = {g15_nfs, g15_smb, g15_ssh, g15_autofs, g15_auto_nfs}
    orig_is_dir = Path.is_dir
    orig_resolve = Path.resolve

    def _guard_is_dir(self: Path) -> bool:
        assert self not in blocked, f"is_dir() touched blocked mount {self}"
        return orig_is_dir(self)

    def _guard_resolve(self: Path, strict: bool = False) -> Path:
        assert self not in blocked, f"resolve() touched blocked mount {self}"
        return orig_resolve(self, strict=strict)

    with (
        mock.patch.object(library, "read_mount_table", return_value=fake_table),
        mock.patch.object(library, "_is_mount", side_effect=lambda p: p.parent == mnt),
        mock.patch.object(Path, "is_dir", _guard_is_dir),
        mock.patch.object(Path, "resolve", _guard_resolve),
    ):
        mounts = library.list_mount_points([mnt])

    assert mounts == [auto_local, sd]


def test_fs_type_of_and_disk_libraries_skip_resolve_on_network_mounts(tmp_path: Path) -> None:
    mnt = tmp_path / "mnt"
    remote_dir = mnt / "g15" / "home2play"
    fake_table = [(Path("/"), "ext4"), (mnt / "g15", "nfs4")]

    orig_resolve = Path.resolve

    def _guard_resolve(self: Path, strict: bool = False) -> Path:
        assert "g15" not in self.parts, f"resolve() touched network path {self}"
        return orig_resolve(self, strict=strict)

    with mock.patch.object(Path, "resolve", _guard_resolve):
        assert library.fs_type_of(remote_dir, fake_table) == "nfs4"

    sub_mount = mnt / "local_parent" / library.LIBRARY_DIRNAME
    sub_mount.mkdir(parents=True)
    with mock.patch.object(library, "read_library_file", side_effect=AssertionError("must not read network root")):
        assert library.disk_libraries(mnt / "local_parent", net_mounts={sub_mount}) == []


def test_network_library_keeps_prefix_internal_and_registry_skips_remote_read(
    tmp_path: Path, media: Path,
) -> None:
    remote_root = media / "SD" / "home2play"
    with mock.patch.object(library, "fs_type_of", side_effect=lambda p, t=None: "nfs4" if "SD" in str(p) else "ext4"):
        lib = library.ensure_library(remote_root, label="Remote")
        assert not lib.unix_fs
        assert not lib.prefixes_dir.exists()
        assert not lib.caches_dir.exists()

    # If the registered library path is currently on a network mount, discover_libraries must not read it.
    read_calls: list[Path] = []
    orig_read = library.read_library_file

    def _spy_read(root: Path):
        read_calls.append(root)
        return orig_read(root)

    fake_table = [(Path("/"), "ext4"), (media / "SD", "nfs4")]
    with (
        mock.patch.object(library, "read_mount_table", return_value=fake_table),
        mock.patch.object(library, "read_library_file", side_effect=_spy_read),
    ):
        libs = library.discover_libraries([media])

    entry = next(item for item in libs if item.id == lib.id)
    assert not entry.available
    assert remote_root not in read_calls

