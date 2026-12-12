from __future__ import annotations

import errno
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from PySide6.QtCore import QSettings

from home2play import app_paths, cli, library, save_sync, steam_prefixes

_DIRS = {
    "XDG_CONFIG_HOME": (".config", app_paths.config_dir),
    "XDG_DATA_HOME": (".local/share", app_paths.data_dir),
    "XDG_STATE_HOME": (".local/state", app_paths.state_dir),
    "XDG_CACHE_HOME": (".cache", app_paths.cache_dir),
}


@pytest.mark.parametrize("custom_xdg", [False, True])
def test_migrate_all_app_dirs_is_idempotent(tmp_path, monkeypatch, custom_xdg):
    dirs = []
    for env_name, (relative, app_dir) in _DIRS.items():
        if custom_xdg:
            base = tmp_path / env_name
            monkeypatch.setenv(env_name, str(base))
        else:
            base = Path.home() / relative
            monkeypatch.delenv(env_name)
        legacy, current = base / "DeckInstall", base / "home2play"
        legacy.mkdir(parents=True)
        (legacy / "payload").write_bytes(env_name.encode())
        dirs.append((legacy, current, app_dir, env_name.encode(), legacy.stat().st_ino))

    for _ in range(2):
        app_paths.migrate_legacy_dirs()
        for legacy, current, app_dir, payload, inode in dirs:
            assert app_dir() == current and current.stat().st_ino == inode
            assert legacy.is_symlink() and legacy.resolve() == current
            assert (current / "payload").read_bytes() == payload == (legacy / "payload").read_bytes()


@pytest.mark.parametrize("empty_destination", [False, True])
def test_startup_moves_saves_and_keeps_legacy_paths(monkeypatch, empty_destination):
    home = Path.home()
    legacy = home / "Games" / "saves"
    current = home / "home2play" / "saves"
    relative = Path("snapshots/Game/copy.zip")
    (legacy / relative).parent.mkdir(parents=True)
    payload = bytes(range(256))
    (legacy / relative).write_bytes(payload)
    inode = legacy.stat().st_ino
    if empty_destination:
        current.mkdir(parents=True)

    for _ in range(2):
        monkeypatch.setattr(cli, "_PATHS_INITIALIZED", False)
        cli.initialize_paths()
        assert legacy.is_symlink() and legacy.resolve() == current
        assert current.stat().st_ino == inode
        assert (current / relative).read_bytes() == (legacy / relative).read_bytes() == payload
        assert save_sync.snapshots_dir() == current / "snapshots"
        assert save_sync.sync_dir() == current / "sync"


def test_saves_migration_keeps_both_populated_directories(caplog):
    legacy, current = app_paths.save_dir_pair()
    for directory in (legacy, current):
        directory.mkdir(parents=True)
        (directory / "payload").write_bytes(directory.parent.name.encode())

    app_paths.migrate_saves_dir()

    assert app_paths.saves_dir() == current
    assert not legacy.is_symlink()
    assert (legacy / "payload").read_bytes() == b"Games"
    assert (current / "payload").read_bytes() == b"home2play"
    assert "destination already contains data" in caplog.text


def test_concurrent_saves_migration_keeps_an_empty_directory(caplog):
    legacy, current = app_paths.save_dir_pair()
    legacy.mkdir(parents=True)
    current.mkdir(parents=True)
    inode = legacy.stat().st_ino
    rendezvous = Barrier(2)

    def migrate_together():
        rendezvous.wait(timeout=5)
        app_paths.migrate_saves_dir()

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(migrate_together) for _ in range(2)]
        for attempt in attempts:
            attempt.result(timeout=10)

    assert legacy.is_symlink() and legacy.resolve() == current
    assert current.stat().st_ino == inode
    assert not caplog.records


@pytest.mark.parametrize("linked_part", ["source", "source_parent", "destination", "destination_parent"])
def test_saves_migration_leaves_symlinks_alone(tmp_path, linked_part):
    legacy, current = app_paths.save_dir_pair()
    outside = tmp_path / "outside"
    outside.mkdir()
    link = {
        "source": legacy, "source_parent": legacy.parent,
        "destination": current, "destination_parent": current.parent,
    }[linked_part]
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "payload").write_bytes(b"preserved")
    if linked_part == "source_parent":
        current.mkdir(parents=True)
    settings = QSettings(str(tmp_path / "settings.conf"), QSettings.Format.IniFormat)
    settings.setValue("save_sync/folder", "~/Games/saves/sync")

    app_paths.migrate_saves_dir()
    app_paths.migrate_save_sync_folder(settings)

    assert link.readlink() == outside
    assert (legacy / "payload").read_bytes() == b"preserved"
    assert not (current / "payload").exists()
    if linked_part == "source_parent":
        assert not list(current.iterdir())
        assert app_paths.saves_dir() == legacy
        assert settings.value("save_sync/folder") == "~/Games/saves/sync"


@pytest.mark.parametrize("destination_has_data", [False, True])
def test_saves_open_permission_error_respects_existing_data(
    tmp_path, monkeypatch, caplog, destination_has_data,
):
    legacy, current = app_paths.save_dir_pair()
    legacy.mkdir(parents=True)
    current.mkdir(parents=True)
    (legacy / "payload").write_bytes(b"old")
    if destination_has_data:
        (current / "payload").write_bytes(b"new")
    settings = QSettings(str(tmp_path / "settings.conf"), QSettings.Format.IniFormat)
    old_sync = str(legacy / "sync")
    settings.setValue("save_sync/folder", old_sync)
    real_open = os.open

    def denied(path, *args, **kwargs):
        if path == legacy.parent:
            raise PermissionError(errno.EACCES, "access denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", denied)
    app_paths.migrate_saves_dir()
    app_paths.migrate_save_sync_folder(settings)

    assert not legacy.is_symlink() and (legacy / "payload").read_bytes() == b"old"
    assert "access denied" in caplog.text
    if destination_has_data:
        assert app_paths.saves_dir() == current
        assert settings.value("save_sync/folder") == str(current / "sync")
    else:
        assert not list(current.iterdir())
        assert app_paths.saves_dir() == legacy
        assert settings.value("save_sync/folder") == old_sync


@pytest.mark.parametrize("empty_destination", [False, True])
def test_saves_rename_failure_uses_legacy_path_for_session(tmp_path, monkeypatch, caplog, empty_destination):
    legacy, current = app_paths.save_dir_pair()
    legacy.mkdir(parents=True)
    (legacy / "payload").write_bytes(b"preserved")
    if empty_destination:
        current.mkdir(parents=True)

    def fail_rename(source, destination):
        assert (source, destination) == (legacy, current)
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(os, "rename", fail_rename)
    app_paths.migrate_saves_dir()

    assert not legacy.is_symlink() and (legacy / "payload").read_bytes() == b"preserved"
    assert current.is_dir() == empty_destination
    assert save_sync.snapshots_dir() == legacy / "snapshots"
    assert save_sync.sync_dir() == legacy / "sync"
    archive, _, _ = steam_prefixes.backup_prefix_candidates_to_zip([])
    assert archive.parent == legacy / "backups"
    settings = QSettings(str(tmp_path / "settings.conf"), QSettings.Format.IniFormat)
    settings.setValue("save_sync/folder", str(legacy / "sync"))
    app_paths.migrate_save_sync_folder(settings)
    assert settings.value("save_sync/folder") == str(legacy / "sync")
    assert "cross-device link" in caplog.text


@pytest.mark.parametrize("configured", ["~/Games/saves/sync", "expanded", "~/Games/saves/custom", "~custom/sync"])
def test_migrate_folder_sync_inside_the_old_saves_folder(tmp_path, configured):
    legacy, current = app_paths.save_dir_pair()
    settings = QSettings(str(tmp_path / "settings.conf"), QSettings.Format.IniFormat)
    original = str(legacy / "sync") if configured == "expanded" else configured
    settings.setValue("save_sync/folder", original)

    app_paths.migrate_save_sync_folder(settings)
    settings.sync()

    expected = {
        "~/Games/saves/sync": str(current / "sync"),
        "expanded": str(current / "sync"),
        "~/Games/saves/custom": str(current / "custom"),
    }.get(configured, original)  # "~custom/sync" is another user's home: left alone
    assert QSettings(settings.fileName(), settings.format()).value("save_sync/folder") == expected


def test_migration_leaves_existing_destination_and_legacy_symlink_untouched(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    legacy = tmp_path / "data" / "DeckInstall"
    current = tmp_path / "data" / "home2play"
    for folder in (legacy, current):
        folder.mkdir(parents=True)
        (folder / "payload").write_text(folder.name)
    other = tmp_path / "other"
    other.mkdir()
    cache_link = tmp_path / "cache" / "DeckInstall"
    cache_link.parent.mkdir()
    cache_link.symlink_to(other)

    app_paths.migrate_legacy_dirs()
    app_paths.migrate_legacy_dirs()

    assert len(caplog.records) == 1
    assert str(legacy) in caplog.text and str(current) in caplog.text

    assert app_paths.data_dir() == current
    assert not legacy.is_symlink()
    assert (legacy / "payload").read_text() == "DeckInstall"
    assert (current / "payload").read_text() == "home2play"
    assert cache_link.readlink() == other
    assert not app_paths.cache_dir().exists()


def test_migration_replaces_existing_empty_destination(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    legacy = tmp_path / "DeckInstall"
    current = tmp_path / "home2play"
    legacy.mkdir()
    current.mkdir()
    (legacy / "payload").write_text("preserved")
    source_inode = legacy.stat().st_ino

    app_paths.migrate_legacy_dirs()

    assert legacy.is_symlink() and legacy.resolve() == current
    assert current.stat().st_ino == source_inode
    assert (current / "payload").read_text() == "preserved"


def test_rename_failure_keeps_using_legacy_dir(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    legacy = tmp_path / "DeckInstall"
    legacy.mkdir()
    (legacy / "deckinstall.log").write_text("old log\n")

    def fail_rename(source, destination):
        raise OSError(errno.EXDEV, "cross-device link")

    monkeypatch.setattr(os, "rename", fail_rename)
    app_paths.migrate_legacy_dirs()

    assert cli._data_log_dir() == legacy
    assert not (tmp_path / "home2play").exists()
    assert (app_paths.data_dir() / "deckinstall.log").read_text() == "old log\n"
    assert "cross-device link" in caplog.text


def test_concurrent_directory_and_settings_migration(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    legacy = tmp_path / "DeckInstall"
    legacy.mkdir()
    payload = b"[General]\nlanguage=pt_BR\n"
    (legacy / "DeckInstall.conf").write_bytes(payload)

    rendezvous = Barrier(2)

    def migrate_together():
        rendezvous.wait(timeout=5)
        app_paths.migrate_legacy_dirs()

    (tmp_path / "home2play").mkdir()
    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(migrate_together) for _ in range(2)]
        for attempt in attempts:
            attempt.result(timeout=10)

    current = tmp_path / "home2play"
    assert legacy.is_symlink() and legacy.resolve() == current
    assert (current / "DeckInstall.conf").read_bytes() == payload
    assert (current / "home2play.conf").read_bytes() == payload
    assert not caplog.records


def test_qsettings_are_copied_once_and_used_by_qt(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(tmp_path))  # Qt caches it
    legacy = tmp_path / "DeckInstall"
    legacy.mkdir()
    old = legacy / "DeckInstall.conf"
    old.write_text("[General]\nlanguage=pt_BR\n")

    app_paths.migrate_legacy_dirs()
    new = tmp_path / "home2play" / "home2play.conf"
    assert new.read_bytes() == old.read_bytes()
    settings = app_paths.open_settings(QSettings)
    assert Path(settings.fileName()) == new
    assert settings.value("language") == "pt_BR"
    settings.setValue("language", "en")
    settings.sync()
    app_paths.migrate_legacy_dirs()
    assert QSettings(str(new), QSettings.Format.NativeFormat).value("language") == "en"
    assert old.read_text() == "[General]\nlanguage=pt_BR\n"


def test_env_reads_only_the_home2play_name(monkeypatch):
    monkeypatch.setenv("DECKINSTALL_GAMES_DIR", "/old")
    monkeypatch.delenv("HOME2PLAY_GAMES_DIR", raising=False)
    assert app_paths.env("GAMES_DIR") == ""
    monkeypatch.setenv("HOME2PLAY_GAMES_DIR", "/new")
    assert app_paths.env("GAMES_DIR") == app_paths.env("HOME2PLAY_GAMES_DIR") == "/new"


@pytest.mark.parametrize("managed", [True, False])
def test_migrate_installed_command_link(managed):
    bin_dir = Path.home() / ".local/bin"
    bin_dir.mkdir(parents=True)
    target = Path.home() / ("DeckInstall-1.0.AppImage" if managed else "other-tool")
    target.touch()
    legacy, current = bin_dir / "deckinstall", bin_dir / "home2play"
    legacy.symlink_to(target)

    for _ in range(2):
        app_paths.migrate_command_link(None)

    if managed:
        assert legacy.readlink() == Path("home2play")
        assert current.resolve() == legacy.resolve() == target
    else:
        assert legacy.readlink() == target
        assert not current.is_symlink()


@pytest.mark.parametrize("name", ["home2play", "DeckInstall"])
def test_discovers_libraries_with_both_names(tmp_path, name):
    disk = tmp_path / "disk"
    lib = library.ensure_library(disk / name)
    found = library.discover_libraries(mount_points=[disk])
    assert [(item.id, item.root) for item in found] == [(lib.id, disk / name)]


def test_creating_library_reuses_deckinstall_on_same_disk(tmp_path):
    disk = tmp_path / "disk"
    legacy = library.ensure_library(disk / "DeckInstall")
    requested = disk / "home2play"
    assert library.library_root_on_disk(disk) == legacy.root
    assert library.ensure_library(requested) == legacy
    assert not requested.exists()


def test_appimage_installs_command_without_creating_legacy_link(tmp_path):
    appimage = tmp_path / "My AppImage"
    appimage.touch()
    bin_dir = Path.home() / ".local/bin"

    app_paths.migrate_command_link(appimage)

    assert (bin_dir / "home2play").readlink() == appimage
    assert not (bin_dir / "deckinstall").is_symlink()


def test_cli_migrates_before_configuring_logging(monkeypatch):
    legacy = app_paths.data_dir().with_name("DeckInstall")
    legacy.mkdir(parents=True)
    (legacy / "old-data").touch()
    monkeypatch.setattr(cli, "_PATHS_INITIALIZED", False)

    def logging_after_migration():
        assert legacy.is_symlink()
        assert (app_paths.data_dir() / "old-data").is_file()
        raise SystemExit(0)

    monkeypatch.setattr(cli, "configure_logging", logging_after_migration)
    with pytest.raises(SystemExit) as error:
        cli.run([])
    assert error.value.code == 0


def test_discovers_both_internal_libraries_when_they_coexist(monkeypatch):
    monkeypatch.setattr(library, "INTERNAL_ROOT", None)
    home = Path.home()
    legacy = library.ensure_library(home / "DeckInstall", internal=True)
    current = library.ensure_library(home / "home2play", internal=True)

    assert library.internal_library_root() == current.root
    assert set(library.internal_library_roots()) == {legacy.root, current.root}
    assert set(library.discover_libraries(mount_points=[])) == {legacy, current}


def test_saves_only_directory_is_not_discovered_as_a_library(monkeypatch):
    monkeypatch.setattr(library, "INTERNAL_ROOT", None)
    home = Path.home()
    old_saves, new_saves = app_paths.save_dir_pair()
    old_saves.mkdir(parents=True)
    app_paths.migrate_saves_dir()
    assert new_saves.is_dir()
    assert library.discover_libraries(mount_points=[]) == []
    legacy = library.ensure_library(home / "DeckInstall", internal=True)

    assert library.library_root_on_disk(home) == legacy.root
    assert library.internal_library_roots() == [legacy.root]
    assert library.read_library_file(new_saves.parent) is None
    assert [root for root, _ in library.disk_libraries(home)] == [legacy.root]
    assert library.discover_libraries(mount_points=[]) == [legacy]


@pytest.mark.parametrize("previous", ["home2play-1.0.AppImage", "DeckInstall-1.0.AppImage", "other-tool", None])
def test_appimage_replaces_only_an_existing_managed_command(tmp_path, previous):
    bin_dir = Path.home() / ".local/bin"
    bin_dir.mkdir(parents=True)
    current = bin_dir / "home2play"
    if previous is not None:
        (bin_dir / previous).touch()
        current.symlink_to(previous)
    else:
        current.write_text("my command")
    appimage = tmp_path / "home2play-2.0.AppImage"
    appimage.touch()

    app_paths.migrate_command_link(appimage)

    if previous is None:
        assert not current.is_symlink() and current.read_text() == "my command"
    elif previous == "other-tool":
        assert current.readlink() == Path(previous)
    else:
        assert current.readlink() == appimage


@pytest.mark.parametrize("is_appimage", [False, True])
def test_extensionless_command_target_requires_an_appimage_header(tmp_path, is_appimage):
    bin_dir = Path.home() / ".local/bin"
    bin_dir.mkdir(parents=True)
    previous = tmp_path / "home2play"
    previous.write_bytes(b"\x7fELF\x02\x01\x01\x00AI\x02" if is_appimage else b"#!/bin/sh\n")
    current = bin_dir / "home2play"
    current.symlink_to(previous)
    appimage = tmp_path / "home2play-2.0.AppImage"
    appimage.touch()

    app_paths.migrate_command_link(appimage)

    assert current.readlink() == (appimage if is_appimage else previous)


def test_conflicting_config_dirs_leave_legacy_settings_in_place(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    legacy = tmp_path / "DeckInstall"
    current = tmp_path / "home2play"
    legacy.mkdir()
    current.mkdir()
    old_settings = legacy / "DeckInstall.conf"
    old_settings.write_text("[General]\nlanguage=pt_BR\n")
    (current / "data").write_text("existing data")

    app_paths.migrate_legacy_dirs()

    assert not legacy.is_symlink()
    assert old_settings.read_text() == "[General]\nlanguage=pt_BR\n"
    assert [path.name for path in current.iterdir()] == ["data"]


def test_refresh_legacy_desktop_entries_appmanager_and_gearlever(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    xdg_data = tmp_path / "xdg_data"
    apps_dir = xdg_data / "applications"
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    appimage_a = tmp_path / "Applications" / "DeckInstall"
    appimage_a.parent.mkdir(parents=True)
    appimage_a.write_bytes(b"appimage-a")
    old_icon_a = xdg_data / "icons" / "deckinstall.png"
    old_icon_a.parent.mkdir(parents=True)
    old_icon_a.write_bytes(b"old-icon-a")

    desktop_a = apps_dir / "appimagekit-deckinstall.desktop"
    desktop_a.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=DeckInstall\n"
        "Name[pt_BR]=DeckInstall\n"
        f'Exec="{appimage_a}"\n'
        "Icon=deckinstall\n"
        "StartupWMClass=DeckInstall\n"
        "X-AppImage-UpdateURL=https://github.com/murilogiatti/DeckInstall\n"
        "\n"
        "[Desktop Action Uninstall]\n"
        "Name=Uninstall\n"
        f'Exec="{appimage_a}" --uninstall\n',
        encoding="utf-8",
    )
    os.chmod(desktop_a, 0o755)

    other_appimage = tmp_path / "Applications" / "OtherApp"
    other_appimage.write_bytes(b"other")
    other_desktop = apps_dir / "other.desktop"
    other_content = (
        "[Desktop Entry]\n"
        "Name=DeckInstall\n"
        f'Exec="{other_appimage}"\n'
    )
    other_desktop.write_text(other_content, encoding="utf-8")

    different_name = apps_dir / "custom.desktop"
    different_name_content = (
        "[Desktop Entry]\n"
        "Name=My Custom Name\n"
        f'Exec="{appimage_a}"\n'
    )
    different_name.write_text(different_name_content, encoding="utf-8")

    game_desktop = apps_dir / "deckinstall-elden.desktop"
    game_content = f"[Desktop Entry]\nName=DeckInstall\nExec=\"{appimage_a}\"\n"
    game_desktop.write_text(game_content, encoding="utf-8")

    symlink_desktop = apps_dir / "linked.desktop"
    symlink_desktop.symlink_to(desktop_a)

    from threading import Event

    fifo_desktop = apps_dir / "pipe.desktop"
    os.mkfifo(fifo_desktop)

    called_tools: list[list[str]] = []
    tools_done = Event()

    def fake_run(cmd, **_kwargs):
        called_tools.append(cmd)
        if len(called_tools) >= 2:
            tools_done.set()

    monkeypatch.setattr(app_paths.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")
    monkeypatch.setattr(app_paths.subprocess, "run", fake_run)

    app_paths.refresh_legacy_desktop_entries(appimage_a)
    assert tools_done.wait(timeout=2)

    updated_a = desktop_a.read_text(encoding="utf-8")
    assert updated_a == (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=home2play\n"
        f'Exec="{appimage_a}"\n'
        "Icon=home2play\n"
        "StartupWMClass=home2play\n"
        "X-AppImage-UpdateURL=https://github.com/murilogiatti/home2play\n"
        "\n"
        "[Desktop Action Uninstall]\n"
        "Name=Uninstall\n"
        f'Exec="{appimage_a}" --uninstall\n'
    )
    assert (desktop_a.stat().st_mode & 0o777) == 0o755
    assert old_icon_a.read_bytes() == b"old-icon-a"
    new_icon = xdg_data / "icons" / "hicolor" / "256x256" / "apps" / "home2play.png"
    assert new_icon.is_file() and new_icon.read_bytes()
    assert other_desktop.read_text(encoding="utf-8") == other_content
    assert different_name.read_text(encoding="utf-8") == different_name_content
    assert game_desktop.read_text(encoding="utf-8") == game_content
    assert symlink_desktop.is_symlink()
    assert [cmd[0] for cmd in called_tools] == [
        "/usr/bin/update-desktop-database",
        "/usr/bin/gtk-update-icon-cache",
    ]
    assert str(desktop_a) in caplog.text

    # Idempotent: second run changes nothing and does not invoke cache tools or log updates
    caplog.clear()
    called_tools.clear()
    app_paths.refresh_legacy_desktop_entries(appimage_a)
    assert desktop_a.read_text(encoding="utf-8") == updated_a
    assert not called_tools
    assert not caplog.records

    # Example (b): Gear Lever style with env prefix, TryExec, X-AppImage-Name and localized Comment/GenericName
    appimage_b = tmp_path / "AppImages" / "deckinstall.appimage"
    appimage_b.parent.mkdir(parents=True)
    appimage_b.write_bytes(b"appimage-b")
    old_icon_b = tmp_path / "AppImages" / ".icons" / "deckinstall"
    old_icon_b.parent.mkdir(parents=True)
    old_icon_b.write_bytes(b"old-icon-b")

    desktop_b = apps_dir / "gearlever_deckinstall.desktop"
    desktop_b.write_text(
        "[Desktop Entry]\n"
        "Name=DeckInstall\n"
        f"Icon={old_icon_b}\n"
        f"TryExec={appimage_b}\n"
        f"Exec=env DESKTOPINTEGRATION=1 {appimage_b}\n"
        "StartupWMClass=DeckInstall\n"
        "X-AppImage-Name=DeckInstall\n"
        "Comment=Old comment\n"
        "Comment[pt_BR]=Comentário antigo\n"
        "GenericName=Old generic\n"
        "GenericName[pt_BR]=Genérico antigo\n",
        encoding="utf-8",
    )

    app_paths.refresh_legacy_desktop_entries(appimage_b)

    assert desktop_b.read_text(encoding="utf-8") == (
        "[Desktop Entry]\n"
        "Name=home2play\n"
        "Icon=home2play\n"
        f"TryExec={appimage_b}\n"
        f"Exec=env DESKTOPINTEGRATION=1 {appimage_b}\n"
        "StartupWMClass=home2play\n"
        "X-AppImage-Name=home2play\n"
        "Comment=Your Windows games, at home on Linux\n"
        "Comment[pt_BR]=Seus jogos de Windows, em casa no Linux\n"
        "GenericName=Windows game installer\n"
        "GenericName[pt_BR]=Instalador de jogos de Windows\n"
    )
    assert old_icon_b.read_bytes() == b"old-icon-b"


def test_refresh_legacy_desktop_entries_strict_matching_and_edge_cases(tmp_path, monkeypatch, caplog):
    from threading import Event

    caplog.set_level(logging.INFO)
    xdg_data = tmp_path / "xdg_data"
    apps_dir = xdg_data / "applications"
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    appimage = tmp_path / "apps" / "DeckInstall.AppImage"
    appimage.parent.mkdir(parents=True)
    appimage.write_bytes(b"appimage")
    other = tmp_path / "apps" / "Other.AppImage"
    other.write_bytes(b"other")

    # 1. TryExec alone without matching Exec must NOT be touched
    try_only = apps_dir / "try_only.desktop"
    try_only_text = f"[Desktop Entry]\nName=DeckInstall\nTryExec={appimage}\nExec={other}\n"
    try_only.write_text(try_only_text, encoding="utf-8")

    # 2. Matching Exec with mismatching TryExec must NOT be touched
    bad_try = apps_dir / "bad_try.desktop"
    bad_try_text = f"[Desktop Entry]\nName=DeckInstall\nExec={appimage}\nTryExec={other}\n"
    bad_try.write_text(bad_try_text, encoding="utf-8")

    # 3. Relative Exec must NOT be touched even when CWD is appimage.parent
    monkeypatch.chdir(appimage.parent)
    rel_exec = apps_dir / "rel_exec.desktop"
    rel_exec_text = "[Desktop Entry]\nName=DeckInstall\nExec=DeckInstall.AppImage\n"
    rel_exec.write_text(rel_exec_text, encoding="utf-8")

    # 4. Non-env wrapper must NOT be touched
    bad_wrapper = apps_dir / "bad_wrapper.desktop"
    bad_wrapper_text = f"[Desktop Entry]\nName=DeckInstall\nExec=myenv FOO=1 {appimage}\n"
    bad_wrapper.write_text(bad_wrapper_text, encoding="utf-8")

    # 5. /usr/bin/env + VAR=val + abs path, Name[pt_BR] containing DeckInstall removed,
    #    Name[es] without DeckInstall preserved, and final line without \n preserved without \n
    valid = apps_dir / "valid.desktop"
    valid.write_text(
        "[Desktop Entry]\n"
        "Name=DeckInstall\n"
        "Name[pt_BR]=DeckInstall App\n"
        "Name[es]=Otra App\n"
        f"Exec=/usr/bin/env FOO=bar {appimage}\n"
        "StartupWMClass=DeckInstall\n"
        "Icon=deckinstall\n"
        "Terminal=false",
        encoding="utf-8",
    )

    # Cache tool blocks on an Event; refresh_legacy_desktop_entries must return immediately
    release_cache = Event()
    cache_started = Event()
    monkeypatch.setattr(app_paths.shutil, "which", lambda cmd: f"/usr/bin/{cmd}")

    def blocking_run(*_args, **_kwargs):
        cache_started.set()
        release_cache.wait(timeout=5)

    monkeypatch.setattr(app_paths.subprocess, "run", blocking_run)

    app_paths.refresh_legacy_desktop_entries(appimage)
    assert cache_started.wait(timeout=2)
    assert not release_cache.is_set()
    release_cache.set()

    assert try_only.read_text(encoding="utf-8") == try_only_text
    assert bad_try.read_text(encoding="utf-8") == bad_try_text
    assert rel_exec.read_text(encoding="utf-8") == rel_exec_text
    assert bad_wrapper.read_text(encoding="utf-8") == bad_wrapper_text
    assert valid.read_text(encoding="utf-8") == (
        "[Desktop Entry]\n"
        "Name=home2play\n"
        "Name[es]=Otra App\n"
        f"Exec=/usr/bin/env FOO=bar {appimage}\n"
        "StartupWMClass=home2play\n"
        "Icon=home2play\n"
        "Terminal=false"
    )


def test_refresh_legacy_desktop_entries_skips_concurrently_modified_file(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    xdg_data = tmp_path / "xdg_data"
    apps_dir = xdg_data / "applications"
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))

    appimage = tmp_path / "DeckInstall.AppImage"
    appimage.write_bytes(b"appimage")
    desktop = apps_dir / "race.desktop"
    desktop.write_text(f"[Desktop Entry]\nName=DeckInstall\nExec={appimage}\n", encoding="utf-8")

    concurrent_content = f"[Desktop Entry]\nName=EditedElsewhere\nExec={appimage}\n"
    original_replace = os.replace
    original_atomic = app_paths._atomic_write_bytes

    def race_before_write(target, payload, mode, *, expected_stat=None):
        if target == desktop:
            target.write_text(concurrent_content, encoding="utf-8")
        return original_atomic(target, payload, mode, expected_stat=expected_stat)

    monkeypatch.setattr(app_paths, "_atomic_write_bytes", race_before_write)
    monkeypatch.setattr(os, "replace", original_replace)
    monkeypatch.setattr(app_paths.shutil, "which", lambda _cmd: None)

    app_paths.refresh_legacy_desktop_entries(appimage)

    assert desktop.read_text(encoding="utf-8") == concurrent_content
    assert "changed before update" in caplog.text


def test_own_desktop_entry_id_follows_the_menu_entry_that_starts_this_appimage(tmp_path, monkeypatch):
    """GNOME (Wayland) finds the window's icon through this id: it must be the real file name."""
    xdg_data = tmp_path / "xdg_data"
    apps_dir = xdg_data / "applications"
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setattr(app_paths, "_OWN_DESKTOP_ID", "")
    appimage = tmp_path / "Applications" / "DeckInstall"
    appimage.parent.mkdir(parents=True)
    appimage.write_bytes(b"x")
    other = tmp_path / "Other.AppImage"
    other.write_bytes(b"y")
    (apps_dir / "aaa-other.desktop").write_text(f"[Desktop Entry]\nName=Other\nExec={other}\n", encoding="utf-8")

    app_paths.refresh_legacy_desktop_entries(appimage)
    assert app_paths.own_desktop_entry_id() == "home2play"  # no entry starts this AppImage

    (apps_dir / "deckinstall.desktop").write_text(
        f'[Desktop Entry]\nName=home2play\nExec="{appimage}"\nIcon=home2play\n', encoding="utf-8",
    )
    app_paths.refresh_legacy_desktop_entries(appimage)
    assert app_paths.own_desktop_entry_id() == "deckinstall"


@pytest.mark.parametrize("configured", ["{legacy}/lan_sync_replica", "~/Games/saves/lan_sync_replica", "{legacy}"])
def test_sync_folder_anywhere_inside_the_old_saves_folder_follows_the_saves(tmp_path, configured):
    legacy, current = app_paths.save_dir_pair()
    (legacy / "lan_sync_replica").mkdir(parents=True)
    settings = QSettings(str(tmp_path / "settings.conf"), QSettings.Format.IniFormat)
    settings.setValue("save_sync/folder", configured.format(legacy=legacy))

    app_paths.migrate_saves_dir()
    app_paths.migrate_save_sync_folder(settings)

    expected = current if configured == "{legacy}" else current / "lan_sync_replica"
    assert settings.value("save_sync/folder") == str(expected)
    assert expected.is_dir()


def test_sync_folder_outside_the_old_saves_folder_is_left_alone(tmp_path):
    legacy, _current = app_paths.save_dir_pair()
    legacy.mkdir(parents=True)
    settings = QSettings(str(tmp_path / "settings.conf"), QSettings.Format.IniFormat)
    other = str(tmp_path / "Syncthing" / "saves")
    settings.setValue("save_sync/folder", other)
    app_paths.migrate_saves_dir()
    app_paths.migrate_save_sync_folder(settings)
    assert settings.value("save_sync/folder") == other


@pytest.mark.parametrize("argv", [["--version"], ["--doctor"], ["run", "missing-uid"]])
def test_cli_only_runs_never_take_over_the_command_or_menu(monkeypatch, argv):
    """Checking a download (--version) or starting a game must leave `home2play` where it points."""
    touched: list[str] = []
    monkeypatch.setattr(cli, "_PATHS_INITIALIZED", False)
    monkeypatch.setattr(cli, "migrate_command_link", lambda *_a: touched.append("command"))
    monkeypatch.setattr(cli, "refresh_legacy_desktop_entries", lambda *_a: touched.append("menu"))
    monkeypatch.setattr("home2play.doctor.main", lambda _args: 0)
    monkeypatch.setattr("home2play.game_runner.run_game", lambda *_a: 2)
    with pytest.raises(SystemExit):
        cli.run(argv)
    assert touched == []


def test_window_installs_the_command_but_never_from_the_prev_backup(monkeypatch, tmp_path):
    calls: list[tuple[str, Path | None]] = []
    monkeypatch.setattr(cli, "migrate_command_link", lambda a: calls.append(("command", a)))
    monkeypatch.setattr(cli, "refresh_legacy_desktop_entries", lambda a: calls.append(("menu", a)))
    monkeypatch.setenv("APPIMAGE", "1")
    for name in ("home2play", "home2play.prev"):
        image = tmp_path / name
        monkeypatch.setattr("home2play.app_updater.get_running_appimage", lambda image=image: image)
        cli.install_desktop_integration()
    assert calls == [("command", tmp_path / "home2play"), ("menu", tmp_path / "home2play")]
