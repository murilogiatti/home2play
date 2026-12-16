from __future__ import annotations

from pathlib import Path

import pytest

from home2play import app_paths, cli


def test_xdg_dirs_use_home2play_name(tmp_path, monkeypatch):
    for env_name, (relative, app_dir) in {
        "XDG_CONFIG_HOME": (".config", app_paths.config_dir),
        "XDG_DATA_HOME": (".local/share", app_paths.data_dir),
        "XDG_STATE_HOME": (".local/state", app_paths.state_dir),
        "XDG_CACHE_HOME": (".cache", app_paths.cache_dir),
    }.items():
        monkeypatch.delenv(env_name, raising=False)
        assert app_dir() == Path.home() / relative / "home2play"
        custom = tmp_path / env_name
        monkeypatch.setenv(env_name, str(custom))
        assert app_dir() == custom / "home2play"
    assert app_paths.saves_dir() == Path.home() / "home2play" / "saves"


def test_env_reads_only_the_home2play_name(monkeypatch):
    monkeypatch.setenv("DECKINSTALL_GAMES_DIR", "/old")
    monkeypatch.delenv("HOME2PLAY_GAMES_DIR", raising=False)
    assert app_paths.env("GAMES_DIR") == ""
    monkeypatch.setenv("HOME2PLAY_GAMES_DIR", "/new")
    assert app_paths.env("GAMES_DIR") == app_paths.env("HOME2PLAY_GAMES_DIR") == "/new"


def test_appimage_installs_command_without_creating_legacy_link(tmp_path):
    appimage = tmp_path / "My AppImage"
    appimage.touch()
    bin_dir = Path.home() / ".local/bin"

    app_paths.install_command_link(appimage)

    assert (bin_dir / "home2play").readlink() == appimage
    assert not (bin_dir / "deckinstall").is_symlink()


@pytest.mark.parametrize("previous", ["home2play-1.0.AppImage", "other-tool", None])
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

    app_paths.install_command_link(appimage)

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

    app_paths.install_command_link(appimage)

    assert current.readlink() == (appimage if is_appimage else previous)


def test_own_desktop_entry_id_follows_the_menu_entry_that_starts_this_appimage(tmp_path, monkeypatch):
    """GNOME (Wayland) finds the window's icon through this id: it must be the real file name."""
    xdg_data = tmp_path / "xdg_data"
    apps_dir = xdg_data / "applications"
    apps_dir.mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setattr(app_paths, "_OWN_DESKTOP_ID", "")
    appimage = tmp_path / "Applications" / "home2play.AppImage"
    appimage.parent.mkdir(parents=True)
    appimage.write_bytes(b"x")
    other = tmp_path / "Other.AppImage"
    other.write_bytes(b"y")
    (apps_dir / "aaa-other.desktop").write_text(f"[Desktop Entry]\nName=Other\nExec={other}\n", encoding="utf-8")

    app_paths.discover_desktop_entry_id(appimage)
    assert app_paths.own_desktop_entry_id() == "home2play"  # no entry starts this AppImage

    (apps_dir / "appimagekit-home2play.desktop").write_text(
        f'[Desktop Entry]\nName=home2play\nExec="{appimage}"\nIcon=home2play\n', encoding="utf-8",
    )
    app_paths.discover_desktop_entry_id(appimage)
    assert app_paths.own_desktop_entry_id() == "appimagekit-home2play"


@pytest.mark.parametrize("argv", [["--version"], ["--doctor"], ["run", "missing-uid"]])
def test_cli_only_runs_never_take_over_the_command_or_menu(monkeypatch, argv):
    """Checking a download (--version) or starting a game must leave `home2play` where it points."""
    touched: list[str] = []
    monkeypatch.setattr(cli, "install_command_link", lambda *_a: touched.append("command"))
    monkeypatch.setattr(cli, "discover_desktop_entry_id", lambda *_a: touched.append("menu"))
    monkeypatch.setattr("home2play.doctor.main", lambda _args: 0)
    monkeypatch.setattr("home2play.game_runner.run_game", lambda *_a: 2)
    with pytest.raises(SystemExit):
        cli.run(argv)
    assert touched == []


def test_window_installs_the_command_but_never_from_the_prev_backup(monkeypatch, tmp_path):
    calls: list[tuple[str, Path | None]] = []
    monkeypatch.setattr(cli, "install_command_link", lambda a: calls.append(("command", a)))
    monkeypatch.setattr(cli, "discover_desktop_entry_id", lambda a: calls.append(("menu", a)))
    monkeypatch.setenv("APPIMAGE", "1")
    for name in ("home2play", "home2play.prev"):
        image = tmp_path / name
        monkeypatch.setattr("home2play.app_updater.get_running_appimage", lambda image=image: image)
        cli.install_desktop_integration()
    assert calls == [("command", tmp_path / "home2play"), ("menu", tmp_path / "home2play")]
