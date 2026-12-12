"""GOG patches: inspect only the selected game and repair using the original setup."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest
from PySide6.QtWidgets import QMessageBox

from home2play import gog_patch
from home2play.ui_dialogs import prefix_tools_dialogs as dialog
from tests.test_ui_lifecycle import _steam_paths

NAME = "patch_summers_gone_-_season_1_1.2_(73877)_to_1.3_25_(84042).exe"
ID = "1234567890"


@pytest.fixture
def gog_game(tmp_path: Path) -> tuple[Path, Path]:
    game = tmp_path / "Game"
    game.mkdir()
    exe = game / "Game.exe"
    exe.write_bytes(b"MZ")
    (game / f"goggame-{ID}.info").write_text("{}")
    prefix = tmp_path / "pfx"
    (prefix / "drive_c").mkdir(parents=True)
    (prefix / "dosdevices").mkdir()
    return exe, prefix


def write_registry(prefix: Path, product_id: str, location: str) -> None:
    header = rf"[Software\\Wow6432Node\\GOG.com\\Games\\{product_id}] 123456789"
    body = '"path"="' + location.replace("\\", "\\\\") + '"'
    (prefix / "system.reg").write_text("WINE REGISTRY Version 2\n\n" + header + "\n" + body + "\n")


def test_patch_name_preserves_build_numbers_and_ignores_full_installer() -> None:
    patch = gog_patch.identify_gog_patch(Path(NAME))
    assert patch == gog_patch.GogPatch("73877", "84042")
    assert gog_patch.identify_gog_patch(Path("setup_game_1.3_(84042).exe")) is None
    assert gog_patch.identify_gog_patch(Path("update_73877_to_84042.exe")) is None


def test_registration_distinguishes_matching_game_wrong_folder_and_unmounted_install_drive(
    gog_game: tuple[Path, Path], tmp_path: Path,
) -> None:
    exe, prefix = gog_game
    assert gog_patch.gog_registration(prefix, exe) == "unknown"
    write_registry(prefix, "9876543210", "D:\\Game")
    assert gog_patch.gog_registration(prefix, exe) == "missing"
    write_registry(prefix, ID, "D:\\Game")
    assert gog_patch.gog_registration(prefix, exe) == "different_path"
    (prefix / "dosdevices/d:").symlink_to(tmp_path)
    assert gog_patch.gog_registration(prefix, exe) == "registered"
    other = tmp_path / "Other"
    other.mkdir()
    write_registry(prefix, ID, "D:\\Other")
    registry = prefix / "system.reg"
    before = registry.read_bytes()
    assert gog_patch.gog_registration(prefix, exe) == "different_path"
    assert registry.read_bytes() == before


def test_missing_registration_offers_full_setup_after_explicit_confirmation(tmp_path: Path) -> None:
    paths = _steam_paths(tmp_path)
    appid = 3394560001
    obj = SimpleNamespace(appid_u32=appid, exe=str(tmp_path / "Game.exe"))
    win = mock.Mock(paths=paths, _closing_pending=False)
    win._warn_if_win32_prefix.return_value = False
    mb = mock.Mock()
    mb.Icon = QMessageBox.Icon
    mb.ButtonRole = QMessageBox.ButtonRole
    mb.StandardButton = QMessageBox.StandardButton
    dlg = mb.return_value
    choose, proceed = object(), object()
    dlg.addButton.side_effect = [choose, proceed, object()]
    dlg.clickedButton.return_value = choose
    actions = []
    with (
        mock.patch.object(dialog, "_dialog_parent", return_value=None),
        mock.patch.object(dialog, "_pick_file_async", side_effect=lambda *args: actions.append(args[-1])),
        mock.patch.object(dialog, "gog_registration", return_value="missing") as inspect,
        mock.patch.object(dialog, "is_gog_installer", return_value=True),
        mock.patch.object(dialog, "QMessageBox", mb),
        mock.patch.object(dialog, "PlainMessageBox", mb),
        mock.patch.object(dialog, "RunExeInPrefixWorker") as worker,
    ):
        dialog.run_exe_in_prefix_dialog(win, "steam", obj)
        (tmp_path / NAME).touch()
        actions[0](str(tmp_path / NAME))
        assert len(actions) == 2
        text = dlg.setText.call_args.args[0]
        assert "73877" in text and "84042" in text
        worker.assert_not_called()
        setup = tmp_path / "setup_game_1.2_(73877).exe"
        mb.question.return_value = QMessageBox.StandardButton.No
        actions[1](str(setup))
        worker.assert_not_called()
        mb.question.return_value = QMessageBox.StandardButton.Yes
        actions[1](str(setup))
        assert worker.call_args.args == (paths.compatdata_dir / str(appid) / "pfx", setup)
        assert worker.call_args.kwargs["steam_target"].appid == appid
        inspect.return_value = "registered"
        worker.return_value.finished_ok.connect.call_args.args[0]()
        assert worker.return_value.start.call_count == 1
        assert mb.information.call_count == 1
        win._refresh_shortcuts.assert_called_once_with(refresh_libraries=False)
