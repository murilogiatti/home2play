from pathlib import Path
from unittest.mock import patch

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QComboBox

from home2play import i18n, protondb, ui_storage
from home2play.lan_game_transfer import DestinationSpace, destination_space
from home2play.library import Library, internal_library_root
from home2play.ui_dialogs.game_transfer_dialog import _space_summary

GIB = 1024**3


def test_translated_protondb_tiers() -> None:
    i18n.set_language("pt_BR")
    assert protondb.tier_label(" Pending ") == "Pendente"
    assert protondb.tier_label("gold") == "Ouro"
    assert protondb.tier_label("borked") == "Não funciona"
    assert not protondb.tier_label("invalid")
    i18n.set_language("en")
    assert protondb.tier_label("pending") == "Pending"


def test_space_summary_accounts_for_reserve_and_unavailable_data() -> None:
    i18n.set_language("pt_BR")
    line = _space_summary("Outro", DestinationSpace(4 * GIB), [GIB, 2 * GIB])
    assert "Outro" in line and "3.0 GB" in line and "4.00 GB livres" in line
    assert "insuficiente" not in line
    assert "insuficiente" in _space_summary("Outro", DestinationSpace(4 * GIB - 1), [GIB, 2 * GIB])
    assert "insuficiente" in _space_summary("Outro", DestinationSpace(0), [GIB])
    unknown = _space_summary("Outro", DestinationSpace(None), [None])
    assert "indisponível" in unknown and "desconhecido" in unknown and "0 B" not in unknown


def test_space_missing_paths(tmp_path: Path) -> None:
    root = internal_library_root()
    assert not root.exists()
    assert ui_storage.disk_space(root) is not None
    assert not root.exists()
    assert ui_storage.disk_space(tmp_path / "missing-drive") is None


def test_storage_tracks_install_selection(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    combo = QComboBox()
    combo.addItem("A", f"lib:{internal_library_root()}")
    combo.addItem("B", f"disk:{tmp_path}")
    label = ui_storage.StorageLabel(combo)
    label.targets = {internal_library_root(): "Internal"}
    with patch.object(ui_storage, "disk_space", side_effect=lambda path: (GIB if path == tmp_path else 8 * GIB, 16 * GIB)):
        label.show()
        app.processEvents()
        assert "Internal" in label.meters[0].text() and "8.00 GB" in label.meters[0].text()
        assert label.meters[0].fraction == 0.5
        combo.setCurrentIndex(1)
        assert label.meters[0].warning
        assert tmp_path.name in label.meters[0].text() and "1.00 GB" in label.meters[0].text()
    label.close()


def test_storage_refreshes_on_show_and_activation_without_timer() -> None:
    app = QApplication.instance() or QApplication([])
    label = ui_storage.StorageLabel()
    assert not label.findChildren(QTimer)
    with patch.object(ui_storage, "disk_space", return_value=(8 * GIB, 16 * GIB)) as read:
        label.show()
        app.processEvents()
        assert "8.00 GB" in label.meters[0].text()
        read.reset_mock()
        read.return_value = (4 * GIB, 16 * GIB)
        label._on_app_state_changed(Qt.ApplicationState.ApplicationInactive)
        read.assert_not_called()
        label._on_app_state_changed(Qt.ApplicationState.ApplicationActive)
        assert "4.00 GB" in label.meters[0].text()
        label.hide()
        read.reset_mock()
        label._on_app_state_changed(Qt.ApplicationState.ApplicationActive)
        read.assert_not_called()
        read.return_value = (GIB, 16 * GIB)
        label.show()
        assert "1.00 GB" in label.meters[0].text()
    label.close()


def test_non_unix_destination_needs_internal_space(tmp_path: Path) -> None:
    disk = Library("usb", tmp_path, "USB", False, True, "exfat")
    with patch("home2play.lan_transfer.staging._free_space", return_value=0):
        space = destination_space(disk)
    assert space.internal_low
    assert i18n.tr("game_transfer.err_disk_full_internal") in _space_summary("USB", space, [1])


def test_sync_dialog_updates_both_directions(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QDialog, QListWidget, QWidget

    from home2play.ui_dialogs import sync_all_dialog as dialog

    app = QApplication.instance() or QApplication([])
    win = QWidget()
    win.mode_env = SimpleNamespace(steamos=False, default_mode="standalone")
    win.paths = None
    workers = []
    win._track_worker = workers.append
    local = SimpleNamespace(uid="a", name="Local", steam_appid=1)
    remote = dialog.RemoteGameInfo("b", "Remote", 2, 2 * GIB, 1)
    lib = Library("disk", tmp_path, "USB", False, True)

    def inspect(dlg: QDialog) -> int:
        dlg.show()
        items = dlg.findChild(QListWidget, "sync_all_items")
        for _ in range(100):
            if items.count() == 2:
                break
            QTest.qWait(10)
        assert items.count() == 2
        send, receive = dlg.findChildren(ui_storage.CapacityMeter)
        assert "Peer" in send.text() and "Insufficient" in send.text()
        assert send.warning and send.fraction == 1
        assert "This device" in receive.text() and "2.0 GB" in receive.text()
        app.processEvents()
        list_height_all = items.height()
        assert list_height_all >= 180
        items.item(0).setCheckState(Qt.CheckState.Unchecked)
        assert send.isHidden() and not receive.isHidden()
        items.item(1).setCheckState(Qt.CheckState.Unchecked)
        assert receive.isHidden()
        app.processEvents()
        assert items.height() == list_height_all
        dlg.reject()
        return 0

    with (
        patch.object(dialog, "list_trusted_peers", return_value={"id": {"device": "Peer"}}),
        patch.object(dialog, "list_standalone_games", return_value=[local]),
        patch.object(dialog, "fetch_remote_plan", return_value=([remote], False, DestinationSpace(GIB))),
        patch.object(dialog, "quick_game_size", return_value=(1, GIB)),
        patch.object(dialog, "discover_libraries", return_value=[lib]),
        patch.object(QDialog, "exec", inspect),
    ):
        dialog.open_sync_all_dialog(win, "id")
    win.close()
    app.processEvents()


def test_compact_meter_switches_drives_and_recovers_when_removed(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    label = ui_storage.StorageLabel(compact=True)
    label.targets[tmp_path] = "USB"
    with patch.object(ui_storage, "disk_space", return_value=(GIB, 4 * GIB)):
        label.show()
        app.processEvents()
        assert len(label.meters) == 1 and label.picker.isVisible()
        label._populate_menu()
        label.menu.actions()[1].trigger()
        assert "USB" in label.meters[0].text()
        del label.targets[tmp_path]
        label.refresh()
        assert label.picker.isHidden()
        assert label.selected == internal_library_root()
    label.close()
