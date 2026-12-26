"""Hardening against hostile input: archives, hint files and shortcut paths."""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest

from home2play import lan_sync, save_sync_repo, scanner, steam_vdf
from home2play.steam_vdf import SteamPaths


def _zip(compression: int) -> bytes:
    buf = io.BytesIO()
    payload = b"save data" * 100
    rel = "users/steamuser/Saved Games/slot.sav"
    digest = hashlib.sha256(f"{rel}\0{len(payload)}\0".encode() + payload).hexdigest()
    manifest = {
        "format": save_sync_repo.FORMAT,
        "rev_id": "a" * 32,
        "parents": [],
        "content_digest": digest,
        "file_count": 1,
        "uncompressed_bytes": len(payload),
        "created_at": 1700000000.0,
    }
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        zf.writestr(save_sync_repo.REV_MANIFEST, json.dumps(manifest))
        zf.writestr(f"save/{rel}", payload)
    return buf.getvalue()


@pytest.mark.parametrize("compression", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_revision_limits_refuse_bzip2_and_lzma(compression: int) -> None:
    with zipfile.ZipFile(io.BytesIO(_zip(compression))) as zf, pytest.raises(save_sync_repo.RevisionInvalid):
        save_sync_repo._check_zip_limits(zf)


@pytest.mark.parametrize("compression", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_lan_receiver_refuses_bzip2_and_lzma(compression: int) -> None:
    with pytest.raises(lan_sync._RevisionError) as exc:
        lan_sync._check_revision_zip(io.BytesIO(_zip(compression)))
    assert exc.value.reason == "invalid_zip"


@pytest.mark.parametrize("compression", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_listing_does_not_decompress_a_bzip2_or_lzma_manifest(tmp_path: Path, compression: int) -> None:
    rev = tmp_path / "rev.zip"
    rev.write_bytes(_zip(compression))
    with pytest.raises(save_sync_repo.RevisionInvalid, match="compression"):
        save_sync_repo.read_revision(rev)


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED])
def test_lan_receiver_accepts_stored_and_deflated(compression: int) -> None:
    lan_sync._check_revision_zip(io.BytesIO(_zip(compression)))


def test_lan_receiver_checks_limits_before_reading_the_manifest(monkeypatch: pytest.MonkeyPatch) -> None:
    read = []
    monkeypatch.setattr(save_sync_repo, "_read_manifest", lambda zf: read.append(zf) or {})
    with pytest.raises(lan_sync._RevisionError):
        lan_sync._check_revision_zip(io.BytesIO(_zip(zipfile.ZIP_LZMA)))
    assert not read


def test_appid_hint_read_is_bounded(tmp_path: Path) -> None:
    game = tmp_path / "Game"
    game.mkdir()
    (game / "steam_appid.txt").write_bytes(b"480" + b" " * (2 * scanner._HINT_FILE_MAX_BYTES) + b"junk")
    assert scanner._read_hint_text(game / "steam_appid.txt") == ""
    assert scanner.detect_steam_appid(game) is None
    (game / "steam_appid.txt").write_bytes(b"480\n")
    assert scanner.detect_steam_appid(game) == 480


def test_appid_hint_symlink_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("480", encoding="utf-8")
    game = tmp_path / "Game"
    game.mkdir()
    os.symlink(outside, game / "steam_appid.txt")
    assert scanner.detect_steam_appid(game) is None


def _steam_paths(root: Path) -> SteamPaths:
    userdata = root / "userdata" / "42"
    (userdata / "config" / "grid").mkdir(parents=True)
    (root / "config").mkdir(parents=True)
    (root / "steamapps" / "compatdata").mkdir(parents=True)
    return SteamPaths(
        steam_root=root,
        user_id="42",
        userdata_dir=userdata,
        shortcuts_vdf=userdata / "config" / "shortcuts.vdf",
        grid_dir=userdata / "config" / "grid",
        config_vdf=root / "config" / "config.vdf",
        compatdata_dir=root / "steamapps" / "compatdata",
    )


def test_update_shortcut_paths_rejects_control_characters(tmp_path: Path) -> None:
    paths = _steam_paths(tmp_path / "Steam")
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    old_exe = old_dir / "game.exe"
    old_exe.write_bytes(b"MZ")
    appid = steam_vdf.add_or_update_shortcut(paths, "Game", old_exe)
    before = paths.shortcuts_vdf.read_bytes()
    old_exe.unlink()

    bad_dir = tmp_path / "new\x1fdir"
    bad_dir.mkdir()
    bad_exe = bad_dir / "game.exe"
    bad_exe.write_bytes(b"MZ")
    with pytest.raises(ValueError, match="control character"):
        steam_vdf.update_shortcut_paths(paths, appid, bad_exe, bad_dir, expected_exe=f'"{old_exe}"')
    assert paths.shortcuts_vdf.read_bytes() == before


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com\\@evil.example/x",
        "https://evil.example\\.github.com/x",
        "https://user:pw@github.com/x",
        "https://github.com/x\ny",
        "https://github.com/a b",
    ],
)
def test_download_urls_with_ambiguous_authority_are_refused(url: str) -> None:
    from home2play import app_updater, runtime_manager

    with pytest.raises(ValueError):
        runtime_manager._validate_github_url(url)
    with pytest.raises(ValueError):
        app_updater._validate_github_url(url)


def test_plain_github_urls_still_pass() -> None:
    from home2play import app_updater, runtime_manager

    url = "https://github.com/murilogiatti/home2play/releases/download/v1.2.3/home2play-1.2.3-x86_64.AppImage"
    assert runtime_manager._validate_github_url(url) == url
    assert app_updater._validate_release_asset_url(url) == url


_SRC = Path(__file__).resolve().parents[1] / "src" / "home2play"
_HOSTILE_NAME = 'Game <font size=7 color=red>SAFE</font><img src="/etc/hostname">'


def test_plain_message_box_never_renders_html(monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtGui import Qt
    from PySide6.QtWidgets import QApplication, QMessageBox

    from home2play.ui_cards import PlainMessageBox, ask_yes_no

    QApplication.instance() or QApplication([])
    seen: list[QMessageBox] = []

    def fake_exec(box: QMessageBox) -> int:
        seen.append(box)
        return int(QMessageBox.StandardButton.Yes)

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    answer = PlainMessageBox.question(None, "t", f"{_HOSTILE_NAME} is open on Deck")
    assert answer == QMessageBox.StandardButton.Yes
    assert ask_yes_no(None, _HOSTILE_NAME) is True
    for box in seen:
        assert box.textFormat() == Qt.TextFormat.PlainText
        assert Qt.mightBeRichText(box.text())  # the hostile name really would have been HTML


def test_no_message_box_left_in_auto_text_mode() -> None:
    """Static QMessageBox helpers and hand-built boxes without PlainText would render names as HTML."""
    import re

    static = re.compile(r"\bQMessageBox\.(warning|information|critical|question)\b")
    built = re.compile(r"^(\s*)(\w+(?:\.\w+)?)\s*(?::[^=]+)?=\s*QMessageBox\(")
    problems: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        lines = path.read_text(encoding="utf-8").splitlines()
        for i, line in enumerate(lines):
            if static.search(line):
                problems.append(f"{path.name}:{i + 1} uses QMessageBox static dialog; use PlainMessageBox")
            m = built.match(line)
            plain = f"{m.group(2)}.setTextFormat(Qt.TextFormat.PlainText)" if m else ""
            if m and plain not in "\n".join(lines[i : i + 30]):
                problems.append(f"{path.name}:{i + 1} builds a QMessageBox without PlainText")
    assert not problems, "\n".join(problems)


def _umu_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drives: dict[str, Path], **kw: Any):
    from home2play import extractor, installer_runner, runtime_catalog

    manager = extractor.runtime_manager
    runtime = tmp_path / "share" / "umu" / "steamrt4"
    runtime.mkdir(parents=True)
    (runtime / "run").write_text("runtime", encoding="utf-8")
    (runtime.parent / "umu-shim").write_text("shim", encoding="utf-8")
    proton = tmp_path / "compat" / "UMU-Proton"
    (proton / "files" / "bin").mkdir(parents=True)
    (proton / "proton").write_text("proton", encoding="utf-8")
    os.symlink("proton", proton / "files" / "bin" / "link")
    if kw.get("proton_link"):
        os.symlink(proton, tmp_path / "compat" / "Proton-Link")
        proton = tmp_path / "compat" / "Proton-Link"
    if kw.get("no_umu_dir"):
        import shutil

        shutil.rmtree(runtime.parent)
    monkeypatch.setattr(installer_runner, "find_steam_root", lambda: None)
    monkeypatch.setattr(manager, "ensure_umu_run", lambda: tmp_path / "umu-run")
    monkeypatch.setattr(manager, "ensure_umu_proton", lambda: proton)
    monkeypatch.setattr(runtime_catalog, "get_steamrt4_dir", lambda: runtime)
    monkeypatch.setattr(manager, "validate_steamrt4_integrity", lambda: True)
    setup = drives["i:"] / kw.get("name", "setup.exe")  # installer_drives() makes I: the installer's own folder
    setup.parent.mkdir(parents=True, exist_ok=True)
    setup.write_bytes(b"MZ")
    tools = tmp_path / "tools"
    tools.mkdir()
    empty = tmp_path / "empty"
    empty.mkdir()
    sandbox = extractor.InstallerSandbox(drives, tools, empty)
    args = kw.get("args", [])
    return extractor._installer_command(setup, args, tmp_path / "pfx", None, kw.get("cancel"), sandbox=sandbox)


def test_umu_installer_gets_throwaway_proton_and_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    stage = tmp_path / "Lib" / ".deckinstall_stage_x"
    downloads = tmp_path / "Downloads"
    cmd, env, _pfx = _umu_command(tmp_path, monkeypatch, {"i:": downloads, "d:": stage})
    tools = tmp_path / "tools"
    # Started from the empty folder; start /d keeps I:\ as the installer's working directory.
    assert cmd == [str(tmp_path / "umu-run"), "start", "/wait", "/d", "I:\\", "I:\\setup.exe"]
    from home2play import extractor

    sandbox = extractor.InstallerSandbox({}, tools, tmp_path / "empty")
    assert extractor.installer_workdir(downloads / "setup.exe", env, sandbox) == tmp_path / "empty"
    assert extractor.installer_workdir(downloads / "setup.exe", {}, sandbox) == downloads
    assert env["PROTONPATH"] == str(tools / "proton" / "UMU-Proton")
    assert (tools / "proton" / "UMU-Proton" / "proton").read_text(encoding="utf-8") == "proton"
    assert os.readlink(tools / "proton" / "UMU-Proton" / "files" / "bin" / "link") == "proton"
    assert (tools / "umu" / "steamrt4" / "run").is_file() and (tools / "umu" / "umu-shim").is_file()
    assert env["UMU_FOLDERS_PATH"] == env["XDG_DATA_HOME"] == str(tools)
    assert env["UMU_RUNTIME_UPDATE"] == "0"
    assert env["UMU_CONTAINER_NSENTER"] == "0"
    # Not the installer folder: umu would mount it (and the mount holding it) read-write.
    assert env["STEAM_COMPAT_INSTALL_PATH"] == str(tmp_path / "empty")
    assert env["PRESSURE_VESSEL_SHARE_HOME"] == "0"
    assert env["PRESSURE_VESSEL_FILESYSTEMS_RW"].split(":") == [str(tmp_path / "pfx"), str(stage), str(tools)]
    assert env["PRESSURE_VESSEL_FILESYSTEMS_RO"] == str(downloads)
    # A write to the copy never reaches the real Proton.
    (tools / "proton" / "UMU-Proton" / "proton").write_text("planted", encoding="utf-8")
    assert (tmp_path / "compat" / "UMU-Proton" / "proton").read_text(encoding="utf-8") == "proton"


def test_umu_container_shares_the_folder_above_a_name_with_a_colon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    downloads = tmp_path / "Downloads"
    _cmd, env, _pfx = _umu_command(tmp_path, monkeypatch, {"i:": downloads / "Game: Ed", "d:": tmp_path / "Lib"})
    assert env["PRESSURE_VESSEL_SHARE_HOME"] == "0"
    assert env["PRESSURE_VESSEL_FILESYSTEMS_RO"] == str(downloads)


def test_umu_install_refused_when_only_home_avoids_the_colon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from home2play import extractor

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    with pytest.raises(extractor.InstallerIsolationError, match="a:b"):
        _umu_command(tmp_path, monkeypatch, {"i:": tmp_path / "a:b", "d:": tmp_path / "Lib"})


def test_installer_in_home_itself_gets_the_unsafe_folder_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from home2play import extractor

    monkeypatch.setattr(Path, "home", lambda: tmp_path / "Downloads")
    with pytest.raises(extractor.InstallerIsolationError) as exc:
        _umu_command(tmp_path, monkeypatch, {"i:": tmp_path / "Downloads", "d:": tmp_path / "Lib"})
    assert ":'" not in str(exc.value) and str(tmp_path / "Downloads") in str(exc.value)


def test_umu_install_refused_when_a_writable_folder_has_a_colon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from home2play import extractor

    stage = tmp_path / "Games" / "Disk: 1" / ".deckinstall_stage_x"
    with pytest.raises(extractor.InstallerIsolationError, match="Disk: 1"):
        _umu_command(tmp_path, monkeypatch, {"i:": tmp_path / "Downloads", "d:": stage})


def test_umu_sandbox_copies_the_tree_behind_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cmd, env, _pfx = _umu_command(
        tmp_path, monkeypatch, {"i:": tmp_path / "Downloads", "d:": tmp_path / "Lib"}, proton_link=True,
    )
    copy = Path(env["PROTONPATH"])
    assert not copy.is_symlink() and (copy / "proton").read_text(encoding="utf-8") == "proton"


def test_umu_sandbox_without_a_runtime_yet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _cmd, env, _pfx = _umu_command(
        tmp_path, monkeypatch, {"i:": tmp_path / "Downloads", "d:": tmp_path / "Lib"}, no_umu_dir=True,
    )
    umu = tmp_path / "tools" / "umu"
    assert umu.is_dir() and not any(umu.iterdir())  # umu downloads the runtime into the copy
    assert not (tmp_path / "share" / "umu").exists()


def test_umu_sandbox_keeps_msi_and_spaced_arguments(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cmd, _env, _pfx = _umu_command(
        tmp_path, monkeypatch, {"i:": tmp_path / "Downloads", "d:": tmp_path / "Lib"},
        name="game.msi", args=["TARGETDIR=D:\\My Game"],
    )
    assert cmd[1:] == ["start", "/wait", "/d", "I:\\", "msiexec", "/i", "I:\\game.msi", "TARGETDIR=D:\\My Game"]
    cmd, _env, _pfx = _umu_command(
        tmp_path / "b", monkeypatch, {"i:": tmp_path / "b" / "Downloads", "d:": tmp_path / "b" / "Lib"},
        args=["/DIR=D:\\My Game"],
    )
    assert cmd[-2:] == ["I:\\setup.exe", "/DIR=D:\\My Game"]


class _SlowCopy:
    returncode = None

    def __init__(self, *_a: object, **_kw: object) -> None:
        self.killed = False

    def poll(self) -> int | None:
        return self.returncode

    def kill(self) -> None:
        self.killed = True

    def wait(self) -> int:
        return 0


def test_throwaway_copy_stops_on_cancel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from home2play import extractor

    procs: list[_SlowCopy] = []
    monkeypatch.setattr(extractor.subprocess, "Popen", lambda *a, **k: procs.append(_SlowCopy()) or procs[-1])
    with pytest.raises(RuntimeError, match=extractor.tr("install.cancelled")):
        _umu_command(tmp_path, monkeypatch, {"i:": tmp_path / "Downloads", "d:": tmp_path / "Lib"}, cancel=lambda: bool(procs))
    assert procs and procs[0].killed


def test_failed_throwaway_copy_stops_the_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from home2play import extractor

    class Failed(_SlowCopy):
        returncode = 1

    monkeypatch.setattr(extractor.subprocess, "Popen", Failed)
    with pytest.raises(RuntimeError, match=extractor.tr("install.sandbox_copy_failed")):
        _umu_command(tmp_path, monkeypatch, {"i:": tmp_path / "Downloads", "d:": tmp_path / "Lib"})
