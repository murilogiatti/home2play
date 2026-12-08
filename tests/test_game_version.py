"""Versions are derived from the current local game, not a runner, folder name, or a store's latest."""

from __future__ import annotations

import json
from pathlib import Path

import vdf
from PySide6.QtWidgets import QApplication

from home2play.game_version import GameVersion, installed_game_version, steam_builds
from home2play.i18n import tr
from home2play.launcher_scan import ExternalLauncherGame
from home2play.ui_workers_library import compute_library_runner_labels
from tests.test_ui_lifecycle import _drain, _make_window


def test_steam_uses_installed_manifest_not_an_unrelated_or_incomplete_title(tmp_path: Path) -> None:
    steamapps = tmp_path / "steamapps"
    game_dir = steamapps / "common" / "Local Title"
    game_dir.mkdir(parents=True)
    exe = game_dir / "game.x86_64"
    exe.touch()

    def state(appid: str, name: str, flags: str, build: str) -> None:
        data = {"AppState": {"appid": appid, "installdir": name, "StateFlags": flags, "buildid": build}}
        (steamapps / f"appmanifest_{appid}.acf").write_text(vdf.dumps(data, pretty=True))

    state("81", "Unrelated", "4", "200")
    state("82", game_dir.name, "2", "99999")
    assert installed_game_version(exe, steam_builds([exe])) is None
    state("82", game_dir.name, "4", "84042")
    assert installed_game_version(exe, steam_builds([exe])) == GameVersion("steam", build="84042")
    state("83", game_dir.name, "4", "74327")
    assert installed_game_version(exe, steam_builds([exe])) is None


def test_gog_uses_current_info_and_never_guesses_from_setup_names(tmp_path: Path) -> None:
    game_dir = tmp_path / "GOG Game - v9"
    game_dir.mkdir()
    exe = game_dir / "game.exe"
    exe.touch()
    (game_dir / "setup_game_v9_(84042).exe").touch()
    assert installed_game_version(exe, {}, game_dir=game_dir) is None
    meta = game_dir / "goggame-12345.info"
    meta.write_text(json.dumps({"gameId": "12345", "version": 1, "versionName": "1.2", "buildId": "58465618714994950"}))
    assert installed_game_version(exe, {}) == GameVersion("gog", "1.2", "58465618714994950")
    meta.write_text(json.dumps({"gameId": "99999", "versionName": "2.1"}))
    assert installed_game_version(exe, {}) is None
    meta.write_text(json.dumps({"gameId": "12345", "versionName": "1.3.25"}))
    assert installed_game_version(exe, {}) == GameVersion("gog", "1.3.25")


def test_portable_renpy_and_external_have_local_only_versions(tmp_path: Path) -> None:
    exe = tmp_path / "game.exe"
    exe.touch()
    script = tmp_path / "game" / "options.rpy"
    script.parent.mkdir()
    script.write_text('define config.version = "1.3.25"\ndefine config.name = _("Demo")\n')
    assert installed_game_version(exe, {}, game_dir=tmp_path) == GameVersion("renpy", "1.3.25")
    script.write_text('define config.version = unknown_function()\ndefine config.version_tuple = (8, 3, 7)\n')
    assert installed_game_version(exe, {}, game_dir=tmp_path) is None
    assert installed_game_version(exe, {}, launcher_version="Live-2.5.1") == GameVersion("heroic", "Live-2.5.1")


def test_library_details_and_tooltip_show_version_or_unknown_not_the_runner(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    win = _make_window(tmp_path, app)
    try:
        _drain(win, app)
        game_root = tmp_path / "game"
        game_root.mkdir()
        exe = game_root / "game.exe"
        exe.touch()
        known = ExternalLauncherGame(
            "heroic", "Epic Game", exe, game_root, None, "wine", runtime="GE-Proton11", installed_version="1.5.2",
        )
        unknown = ExternalLauncherGame("bottles", "Unknown Game", exe, game_root, None, "wine", runtime="GE-Proton11")
        detected = [known, unknown]
        labels = compute_library_runner_labels(None, [], [], detected)
        win._apply_shortcuts_data(None, [], [], detected, "", runner_labels=labels)
        for row in range(win.shortcuts_list.rowCount()):
            name = win.shortcuts_list.item(row, 0)
            win.shortcuts_list.setCurrentCell(row, 0)
            win._update_library_details()
            expected = (tr("library.game_version", value="1.5.2") + " (Heroic / Epic)"
                        if name.text() == "Epic Game" else tr("library.game_version_unknown"))
            assert expected in name.toolTip()
            assert expected in win.lbl_library_details.text()
            assert "GE-Proton11" not in win.lbl_library_details.text()
    finally:
        _drain(win, app)
        win.close()
        app.processEvents()


def make_pe_version(path: Path, product: str, version: str, file_version: str = "10.0.0.0") -> None:
    """Small on-disk PE carrying a real RT_VERSION resource, not a mocked parser result."""
    import struct

    def block(key: str, value: str = "", *children: bytes) -> bytes:
        def align(data: bytes) -> bytes:
            return data + b"\0" * (-len(data) % 4)

        name = key.encode("utf-16-le") + b"\0\0"
        raw = (value + "\0").encode("utf-16-le") if value else b""
        data = align(b"\0" * 6 + name) + align(raw) + b"".join(children)
        return struct.pack("<HHH", len(data), len(raw) // 2, 1) + data[6:]

    strings = block(
        "VS_VERSION_INFO", "", block("StringFileInfo", "", block(
            "040904b0", "", block("ProductName", product), block("ProductVersion", version),
            block("FileVersion", file_version),
        )),
    )
    img = bytearray(512 + 256 + len(strings))
    img[:2] = b"MZ"
    struct.pack_into("<I", img, 60, 64)
    img[64:68] = b"PE\0\0"
    struct.pack_into("<H", img, 70, 1)
    struct.pack_into("<H", img, 84, 240)
    struct.pack_into("<H", img, 88, 0x20B)
    struct.pack_into("<I", img, 88 + 108, 16)
    struct.pack_into("<II", img, 88 + 128, 0x1000, len(img) - 512)
    struct.pack_into("<III", img, 88 + 240 + 12, 0x1000, len(img) - 512, 512)
    for offset, key, pointer in ((0, 16, 0x80000020), (32, 1, 0x80000040), (64, 1033, 96)):
        struct.pack_into("<HHII", img, 512 + offset + 12, 0, 1, key, pointer)
    struct.pack_into("<II", img, 512 + 96, 0x1100, len(strings))
    img[512 + 256:] = strings
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(img)


def test_atomic_heart_layout_reads_game_resource_instead_of_bootstrap_or_file_version(tmp_path: Path) -> None:
    root = tmp_path / "Atomic Heart"
    exe = root / "AtomicHeart.exe"
    make_pe_version(exe, "BootstrapPackagedGame", "4.27.2")
    shipping = root / "AtomicHeart" / "Binaries" / "Win64" / "AtomicHeart-Win64-Shipping.exe"
    make_pe_version(shipping, "Atomic Heart", "1.14.4.0")
    assert installed_game_version(exe, {}, game_dir=root, display_name="Atomic Heart") == GameVersion(
        "product", version="1.14.4.0",
    )
    assert installed_game_version(shipping, {}, game_dir=root) == GameVersion("product", version="1.14.4.0")
    make_pe_version(shipping, "Unreal Engine", "4.27.2")
    assert installed_game_version(exe, {}, game_dir=root, display_name="Atomic Heart") is None
    make_pe_version(shipping, "Atomic Heart", "1.0.0.0")
    assert installed_game_version(exe, {}, game_dir=root, display_name="Atomic Heart") is None
    shipping.write_bytes(shipping.read_bytes()[:800])
    assert installed_game_version(exe, {}, game_dir=root, display_name="Atomic Heart") is None


def test_unreal_project_version_requires_its_config_section_not_engine_file(tmp_path: Path) -> None:
    exe = tmp_path / "AtomicHeart.exe"
    exe.touch()
    folder = tmp_path / "AtomicHeart" / "Config"
    folder.mkdir(parents=True)
    settings = folder / "DefaultGame.ini"
    settings.write_text('[Engine.Engine]\nProjectVersion=4.27.2\n')
    assert installed_game_version(exe, {}, game_dir=tmp_path) is None
    settings.write_text('[/Script/EngineSettings.GeneralProjectSettings]\nProjectVersion="1.3.5"\n')
    assert installed_game_version(exe, {}, game_dir=tmp_path) == GameVersion("unreal", version="1.3.5")
    settings.write_text(settings.read_text() + 'ProjectVersion=1.4.5\n')
    assert installed_game_version(exe, {}, game_dir=tmp_path) is None


def test_raw_build_without_product_version_is_not_a_library_label(tmp_path: Path) -> None:
    exe = tmp_path / "game.exe"
    exe.touch()
    (tmp_path / "goggame-12345.info").write_text(json.dumps({"version": "1", "buildId": "58465618714994950"}))
    game = ExternalLauncherGame("heroic", "Name", exe, tmp_path, None, "wine", installed_version="84042")
    assert installed_game_version(exe, {}, game_dir=tmp_path) == GameVersion("gog", build="58465618714994950")
    assert ("version", f"external:heroic:Name:{exe}") not in compute_library_runner_labels(None, [], [], [game])


def test_unreal_build_branch_is_not_presented_as_game_version(tmp_path: Path) -> None:
    exe = tmp_path / "Game-Win64-Shipping.exe"
    make_pe_version(exe, "Game", "++UE4+Release-4.27-CL-0")
    assert installed_game_version(exe, {}, game_dir=tmp_path, display_name="Game") is None
    make_pe_version(exe, "Game", "Unreal Engine 5.4.1")
    assert installed_game_version(exe, {}, game_dir=tmp_path, display_name="Game") is None
    make_pe_version(exe, "Game", "1.4.2")
    assert installed_game_version(exe, {}, game_dir=tmp_path, display_name="Game") == GameVersion(
        "product", version="1.4.2",
    )


def test_prefix_registry_matches_exact_install_and_never_uses_a_build_or_neighbor(tmp_path: Path) -> None:
    prefix = tmp_path / "pfx"
    root = prefix / "drive_c" / "Games" / "Selected Title"
    exe = root / "Game.exe"
    root.mkdir(parents=True)
    exe.touch()
    (root.parent / "Other Copy").mkdir()
    registry = prefix / "system.reg"

    def record(path: str, version: str, *, name: str = "Selected Title", key: str = "entry") -> str:
        return (r'[Software\\Wow6432Node\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\' + key + '] 123\n'
                f'"DisplayName"="{name}"\n"InstallLocation"="{path}"\n"DisplayVersion"="{version}"\n')

    def set_registry(*items: str) -> None:
        registry.write_text("WINE REGISTRY Version 2\n" + "\n".join(items))

    def detect() -> GameVersion | None:
        return installed_game_version(exe, {}, game_dir=root, display_name="Selected Title", prefix=prefix)

    location = r"C:\\Games\\Selected Title"
    right = record(location, "1.3.5")
    set_registry(right, record(r"C:\\Games\\Other Copy", "9.8.7", key="other"))
    assert detect() == GameVersion("registry", version="1.3.5")
    game = ExternalLauncherGame("lutris", "Selected Title", exe, root, prefix, "wine")
    labels = compute_library_runner_labels(None, [], [], [game])
    assert tr("library.game_version", value="1.3.5") in labels[("version", f"external:lutris:Selected Title:{exe}")]
    for bad in (
        record(location, "84042"),
        record(location, "2.1.0", name="Unrelated Add-on"),
        record(r"C:\\Games", "2.1.0"),
        record(r"C:\\Games\\Other Copy", "2.1.0"),
    ):
        set_registry(bad)
        assert detect() is None
    set_registry(right, record(location, "3.4.5", key="conflict"))
    assert detect() is None
    set_registry(right)
    make_pe_version(exe, "Selected Title", "2.4.0")
    assert detect() == GameVersion("product", version="2.4.0")
