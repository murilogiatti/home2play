"""Drive real Qt dialogs while replacing only external operations."""

from collections.abc import Callable, Iterator
from os import fsencode
from pathlib import Path
from threading import Event, current_thread
from time import monotonic
from unittest.mock import ANY, Mock

import pytest
from PySide6.QtCore import QSettings, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
)

from home2play import lan_sync, play_monitor, save_sync, standalone_launch, ui, ui_workers
from home2play.i18n import tr
from home2play.library import Library
from home2play.optiscaler import BulkOutcome, BulkTarget, OptiScalerCompatibility, OptiScalerState
from home2play.relocate import RelocatePlan
from home2play.runtime_manager import InstalledCompatTool
from home2play.standalone import StandaloneGame
from home2play.steam_paths import SteamPaths
from home2play.steam_vdf import ShortcutEntry
from home2play.ui_cards import PlainMessageBox
from home2play.ui_dialogs import (
    configure_game_dialog,
    lan_sync_dialog,
    launch_presets_dialog,
    optiscaler_bulk_dialog,
    prefix_tools_dialogs,
    proton_bulk_dialog,
    relocate_dialog,
    save_sync_dialog,
)
from tests import dialog_hosts


@pytest.fixture
def window(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ui.MainWindow]:
    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(lan_sync_dialog, "discover_peers", lambda **_: [])
    monkeypatch.setattr(lan_sync_dialog, "list_network_interfaces", lambda: [])
    monkeypatch.setattr(lan_sync_dialog, "get_local_ips", lambda: [])
    settings = QSettings(str(tmp_path / "ui.ini"), QSettings.Format.IniFormat)
    settings.setValue("language", "en")
    monkeypatch.setattr(ui, "QSettings", lambda *_: settings)
    with monkeypatch.context() as startup:
        startup.setattr(ui.MainWindow, "_refresh_games", lambda *_: None)
        startup.setattr(ui.MainWindow, "_redetect_steam", lambda *_: None)
        win = ui.MainWindow(app)
    try:
        yield win
    finally:
        for worker in list(win._active_workers):
            assert worker.wait(5000)
        app.processEvents()
        win._vdf_queue.clear()
        win.close()
        app.processEvents()


@pytest.fixture
def game(tmp_path: Path) -> StandaloneGame:
    folder = tmp_path / "Game"
    folder.mkdir()
    exe = folder / "game.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40)
    return StandaloneGame("Game", folder, exe, tmp_path / "prefix", "GE-Current", None, "", "",
                          folder / "launch.sh", tmp_path / "game.desktop")


def _paths(root: Path) -> SteamPaths:
    return SteamPaths(root, "17", root, root / "shortcuts.vdf", root / "grid",
                      root / "config.vdf", root / "compatdata")


def _button(dlg: QDialog, key: str) -> QPushButton:
    return next(b for b in dlg.findChildren(QPushButton) if b.text() == tr(key))


def _modal(call: Callable[[], object], steps: list[Callable[[QDialog], bool]]) -> object:
    """Run steps against real modal widgets and surface exceptions from timer callbacks."""
    pending = iter(steps)
    current = next(pending, None)
    errors: list[BaseException] = []
    deadline = monotonic() + 6
    timer = QTimer()
    timer.setInterval(10)

    def tick() -> None:
        nonlocal current
        dialog = QApplication.activeModalWidget()
        if not isinstance(dialog, QDialog):
            return
        try:
            if monotonic() > deadline:
                raise AssertionError(f"Modal did not finish: {dialog.windowTitle()}")
            if current is not None and current(dialog):
                current = next(pending, None)
        except BaseException as exc:
            errors.append(exc)
            timer.stop()
            dialog.done(QDialog.DialogCode.Rejected)

    timer.timeout.connect(tick)
    timer.start()
    try:
        result = call()
    finally:
        timer.stop()
    if errors:
        raise errors[0]
    assert current is None, "dialog returned before the expected interaction"
    return result


def _escape(dlg: QDialog) -> bool:
    QTest.keyClick(dlg, Qt.Key.Key_Escape)
    return True


@pytest.mark.parametrize("approve", [False, True], ids=["default-no", "explicit-yes"])
def test_folder_sync_asks_before_sending_open_game(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approve: bool,
) -> None:
    prefix = tmp_path / "Prefixes" / "running"
    plan = [
        save_sync.SyncPlanItem("Running Game", "running", prefix, "PUSH", ""),
        save_sync.SyncPlanItem("Idle Game", "idle", tmp_path / "Prefixes" / "idle", "PUSH", ""),
    ]
    proc = Path(play_monitor._PROC_ROOT)
    monkeypatch.setattr(save_sync_dialog, "plan_sync_all", lambda *_: plan)
    push = Mock(return_value=tmp_path / "revision.zip")
    monkeypatch.setattr(save_sync_dialog, "push_game_saves", push)

    def start(dialog: QDialog) -> bool:
        button = _button(dialog, "save_sync.btn_sync_now")
        if not button.isEnabled():
            return False
        (proc / "123").mkdir()
        (proc / "123" / "environ").write_bytes(b"WINEPREFIX=" + fsencode(prefix) + b"\0")
        button.click()
        return True

    def answer(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        assert "Running Game" in dialog.text()
        assert dialog.defaultButton() == dialog.button(QMessageBox.StandardButton.No)
        assert dialog.escapeButton() == dialog.defaultButton()
        push.assert_not_called()
        if approve:
            dialog.button(QMessageBox.StandardButton.Yes).click()
        else:
            QTest.keyClick(dialog, Qt.Key.Key_Return)
        return True

    def finish(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        dialog.button(QMessageBox.StandardButton.Ok).click()
        return True

    _modal(
        lambda: save_sync_dialog.open_save_sync_dialog(window, folder_override=tmp_path / "sync"),
        [start, answer, finish, _escape],
    )
    assert [call.args[0] for call in push.call_args_list] == (["Running Game", "Idle Game"] if approve else ["Idle Game"])


@pytest.mark.parametrize(
    "can_close, game_open, reopen",
    [(False, False, False), (True, False, False), (True, True, False), (True, False, True)],
    ids=["steam-stays-open", "steam-closes", "running-game-confirmed-once", "steam-reopens-during-game-confirmation"],
)
def test_folder_restore_closes_steam_before_applying_cloud_saves(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, can_close: bool, game_open: bool, reopen: bool,
) -> None:
    offer = Mock()
    monkeypatch.setattr(window, "_offer_steam_restart", offer)
    item = save_sync.SyncPlanItem(
        "Cloud Game", "cloud-game", tmp_path / "prefix", "PULL", "", extra_dirs=(("steamcloud", tmp_path / "cloud"),),
    )
    monkeypatch.setattr(save_sync_dialog, "plan_sync_all", lambda *_: [item])
    steam_running = True
    local_running = game_open
    monkeypatch.setattr(save_sync_dialog, "running_game_prefixes", lambda _: {item.prefix_dir} if local_running else set())

    def shutdown() -> bool:
        nonlocal steam_running, local_running
        if can_close:
            steam_running = False
        if reopen:
            local_running = True
        return can_close

    close = Mock(side_effect=shutdown)
    monkeypatch.setattr(save_sync_dialog, "is_steam_running", lambda: steam_running)
    monkeypatch.setattr(save_sync_dialog, "shutdown_steam", close)

    def apply(*_args, **_kwargs):
        assert not steam_running
        return 1, None

    pull = Mock(side_effect=apply)
    monkeypatch.setattr(save_sync_dialog, "pull_game_saves", pull)
    unexpected_prompts: list[str] = []
    summary: list[str] = []

    def start(dialog: QDialog) -> bool:
        button = _button(dialog, "save_sync.btn_sync_now")
        if not button.isEnabled():
            return False
        button.click()
        return True

    def close_steam(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        assert dialog.text() == tr("saves.steam_running")
        assert dialog.defaultButton() == dialog.button(QMessageBox.StandardButton.Cancel)
        close.assert_not_called()
        pull.assert_not_called()
        _button(dialog, "saves.close_steam_and_continue").click()
        return True

    def confirm_game(dialog: QDialog) -> bool:
        nonlocal steam_running
        if not isinstance(dialog, QMessageBox):
            return False
        assert "Cloud Game" in dialog.text()
        assert dialog.defaultButton() == dialog.button(QMessageBox.StandardButton.No)
        if reopen:
            close.assert_called_once()
            steam_running = True
        else:
            close.assert_not_called()
        dialog.button(QMessageBox.StandardButton.Yes).click()
        return True

    def finish(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        ok = dialog.button(QMessageBox.StandardButton.Ok)
        if ok is None:
            unexpected_prompts.append(dialog.text())
            dialog.reject()
            return False
        summary.append(dialog.text())
        ok.click()
        return True

    prompts = [confirm_game, close_steam] if game_open else [close_steam]
    if reopen:
        prompts.append(confirm_game)
    _modal(
        lambda: save_sync_dialog.open_save_sync_dialog(window, folder_override=tmp_path / "sync"),
        [start, *prompts, finish, _escape],
    )
    assert ui._wait_for_workers(QApplication.instance(), window, 5)
    assert offer.call_count == int(can_close)
    assert not unexpected_prompts
    close.assert_called_once()
    if reopen:
        assert tr("saves.steam_running") in summary[0]
    elif can_close:
        assert tr("save_sync.done", pushed=0, pulled=1) in summary[0]
    else:
        assert tr("add.close_steam_timeout") in summary[0]
    if can_close and not reopen:
        pull.assert_called_once()
    else:
        pull.assert_not_called()


def test_lan_pairing_comparison_defaults_to_cancel(window: ui.MainWindow) -> None:
    dialog = QDialog(window)
    prompt = lan_sync_dialog._PairPrompt()
    QVBoxLayout(dialog).addWidget(prompt)
    decisions: list[bool] = []
    prompt.decided.connect(decisions.append)
    dialog.show()
    try:
        prompt.show_code("Other PC", "123 456")
        assert prompt.cancel.isDefault()
        assert not prompt.accept.isDefault()
        QTest.keyClick(prompt.cancel, Qt.Key.Key_Return)
        assert decisions == [False]
    finally:
        dialog.close()


def test_lan_pair_mode_toggle_and_source_ip(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [])
    monkeypatch.setattr(lan_sync_dialog, "saves_dir", lambda: tmp_path)
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", Mock(return_value=(0, ())))
    server = Mock(activity=lan_sync.LanSyncActivity(), stats=(0, 0), port=1234)
    server.open_pairing.side_effect = lambda: setattr(server, "activity", lan_sync.LanSyncActivity(pairing_open=True))
    server.close_pairing.side_effect = lambda: setattr(server, "activity", lan_sync.LanSyncActivity())
    server.confirm_pairing.side_effect = lambda *_: setattr(
        server, "activity", lan_sync.LanSyncActivity(pairing_open=True),
    )
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    monkeypatch.setattr(lan_sync_dialog, "list_network_interfaces", lambda: [
        lan_sync.NetworkInterface("test", "192.0.2.5", 24, "192.0.2.255", False),
    ])
    monkeypatch.setattr(
        lan_sync_dialog,
        "list_trusted_peers",
        lambda: {"peer1": {"device": "Deck", "address": "192.0.2.9"}},
    )

    def enable(dialog: QDialog) -> bool:
        button = _button(dialog, "lan_sync.btn_pair_mode")
        if not button.isEnabled() or not any(label.text() == "192.0.2.5:1234" for label in dialog.findChildren(QLabel)):
            return False
        server.open_pairing.assert_not_called()
        button.click()
        assert _button(dialog, "lan_sync.btn_close_pair_mode").isEnabled()
        server.activity = lan_sync.LanSyncActivity(
            pairing_open=True, pending_pair_id="request", pending_peer_device="Laptop", pending_peer_ip="192.0.2.7",
        )
        return True

    def verify(dialog: QDialog) -> bool:
        prompt = next((panel for panel in dialog.findChildren(lan_sync_dialog._PairPrompt) if panel.isVisible()), None)
        if prompt is None:
            return False
        assert prompt.message.text() == tr("lan_sync.pair_verifying", device="Laptop")
        assert prompt.source.text() == tr("lan_sync.pair_source", ip="192.0.2.7")
        assert prompt.source.isVisible()
        assert not prompt.accept.isVisible()
        server.activity = lan_sync.LanSyncActivity(
            pairing_open=True, pending_pair_id="request", pending_peer_device="Laptop",
            pending_peer_ip="192.0.2.7", pending_sas="123 456",
        )
        return True

    def decline(dialog: QDialog) -> bool:
        prompt = next(panel for panel in dialog.findChildren(lan_sync_dialog._PairPrompt) if panel.isVisible())
        if not prompt.accept.isVisible():
            return False
        assert prompt.code.text() == "123 456"
        assert prompt.source.text() == tr("lan_sync.pair_source", ip="192.0.2.7")
        QTest.keyClick(prompt.cancel, Qt.Key.Key_Return)
        server.confirm_pairing.assert_called_once_with("request", False)
        assert not prompt.isVisible()
        _button(dialog, "lan_sync.btn_close_pair_mode").click()
        server.close_pairing.assert_called_once_with()
        assert _button(dialog, "lan_sync.btn_pair_mode").isEnabled()
        return _escape(dialog)

    _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [enable, verify, decline])
    server.open_pairing.assert_called_once_with()


@pytest.mark.parametrize("has_peers", [False, True])
def test_lan_pair_mode_auto_enables_only_without_trusted_peers(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_peers: bool,
) -> None:
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [])
    monkeypatch.setattr(lan_sync_dialog, "saves_dir", lambda: tmp_path)
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", Mock(return_value=(0, ())))
    server = Mock(activity=lan_sync.LanSyncActivity(), stats=(0, 0), port=1234)
    server.open_pairing.side_effect = lambda: setattr(server, "activity", lan_sync.LanSyncActivity(pairing_open=True))
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    monkeypatch.setattr(lan_sync_dialog, "list_network_interfaces", lambda: [])
    peers = {"peer1": {"device": "Deck", "address": "192.0.2.9"}} if has_peers else {}
    monkeypatch.setattr(lan_sync_dialog, "list_trusted_peers", lambda: peers)

    def check(dialog: QDialog) -> bool:
        expected_key = "lan_sync.btn_pair_mode" if has_peers else "lan_sync.btn_close_pair_mode"
        button = next((b for b in dialog.findChildren(QPushButton) if b.text() == tr(expected_key)), None)
        if button is None or not button.isEnabled():
            return False
        return _escape(dialog)

    _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [check])
    if has_peers:
        server.open_pairing.assert_not_called()
    else:
        server.open_pairing.assert_called_once_with()


@pytest.mark.parametrize("activation", ["button", "double-click", "keyboard"])
def test_lan_discovery_selects_pairing_address(
    window: ui.MainWindow, monkeypatch: pytest.MonkeyPatch, activation: str,
) -> None:
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [])
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", lambda *_: (0, ()))
    server = Mock(activity=lan_sync.LanSyncActivity(), stats=(0, 0), port=1234)
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    monkeypatch.setattr(lan_sync_dialog, "list_trusted_peers", lambda: {})
    gui_thread = current_thread()
    release = Event()

    def discover(**_kwargs: object) -> list[lan_sync.DiscoveredPeer]:
        assert current_thread() is not gui_thread
        assert release.wait(5)
        return [lan_sync.DiscoveredPeer("Deck", "d" * 32, "192.168.1.5", 5555)]

    monkeypatch.setattr(lan_sync_dialog, "discover_peers", discover)
    pair = Mock(return_value="d" * 32)
    monkeypatch.setattr(lan_sync_dialog, "pair_with_peer", pair)

    def show_hint(dialog: QDialog) -> bool:
        assert any(
            label.isVisible() and label.text() == tr("lan_sync.discovered_empty")
            for label in dialog.findChildren(QLabel)
        )
        release.set()
        return True

    def select(dialog: QDialog) -> bool:
        peers = dialog.findChild(QListWidget, "lan_discovered_peers")
        button = _button(dialog, "lan_sync.btn_pair")
        if not peers.isVisible() or not button.isEnabled():
            return False
        assert peers.item(0).text() == "Deck  (192.168.1.5:5555)"
        pos = peers.visualItemRect(peers.item(0)).center()
        QTest.mouseClick(peers.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        assert dialog.findChild(QLineEdit, "lan_address").text() == "192.168.1.5:5555"
        pair.assert_not_called()
        if activation == "double-click":
            QTest.mouseDClick(peers.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        elif activation == "keyboard":
            QTest.keyClick(peers, Qt.Key.Key_Return)
        else:
            button.click()
        return True

    def finish(dialog: QDialog) -> bool:
        if not any(label.text() == tr("lan_sync.pair_saved") for label in dialog.findChildren(QLabel)):
            return False
        return _escape(dialog)

    _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [show_hint, select, finish])
    pair.assert_called_once_with("192.168.1.5:5555", ANY, local_port=1234)


@pytest.mark.parametrize("interface_result", ["connected", "empty", "error"])
def test_lan_local_addresses_visible_before_discovery_and_after_failure(
    window: ui.MainWindow, monkeypatch: pytest.MonkeyPatch, interface_result: str,
) -> None:
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [])
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", lambda *_: (0, ()))
    monkeypatch.setattr(lan_sync_dialog, "list_trusted_peers", lambda: {})
    server = Mock(activity=lan_sync.LanSyncActivity(), stats=(0, 0), port=1234)
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    gui_thread = current_thread()
    searching, release = Event(), Event()
    host = "192.168.2.2"

    def interfaces() -> list[lan_sync.NetworkInterface]:
        assert current_thread() is not gui_thread
        if interface_result == "error":
            raise OSError("Interface lookup failed")
        if interface_result == "empty":
            return []
        return [lan_sync.NetworkInterface("radio", host, 24, None, False)]

    def fallback() -> list[str]:
        assert current_thread() is not gui_thread
        return [host]

    def search(**_kwargs: object) -> list[lan_sync.DiscoveredPeer]:
        searching.set()
        assert release.wait(4)
        raise OSError("Discovery failed")

    monkeypatch.setattr(lan_sync_dialog, "list_network_interfaces", interfaces)
    fallback_spy = Mock(side_effect=fallback)
    monkeypatch.setattr(lan_sync_dialog, "get_local_ips", fallback_spy)
    monkeypatch.setattr(lan_sync_dialog, "discover_peers", search)

    def has_address(dialog: QDialog) -> bool:
        return any(label.isVisible() and label.text() == f"{host}:1234" for label in dialog.findChildren(QLabel))

    def during_search(dialog: QDialog) -> bool:
        if not searching.is_set() or not has_address(dialog):
            return False
        release.set()
        return True

    def after_failure(dialog: QDialog) -> bool:
        if window._active_workers:
            return False
        assert has_address(dialog)
        return _escape(dialog)

    try:
        _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [during_search, after_failure])
    finally:
        release.set()
    assert fallback_spy.call_count == int(interface_result != "connected")


def test_lan_discovery_refresh_preserves_manual_address_and_selection(
    window: ui.MainWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [])
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", lambda *_: (0, ()))
    monkeypatch.setattr(lan_sync_dialog, "list_trusted_peers", lambda: {})
    server = Mock(activity=lan_sync.LanSyncActivity(), stats=(0, 0), port=1234)
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    deck = lan_sync.DiscoveredPeer("Deck", "d" * 32, "192.168.1.5", 5555)
    laptop = lan_sync.DiscoveredPeer("Laptop", "a" * 32, "192.168.1.6", 6666)
    renamed = lan_sync.DiscoveredPeer("New name", laptop.device_id, laptop.host, laptop.port)
    others = [
        lan_sync.DiscoveredPeer(f"A device {index}", f"{index:032x}", f"192.168.1.{index + 10}", 1234)
        for index in range(8)
    ]
    search = Mock(side_effect=[[deck, laptop], [renamed, *others]])
    monkeypatch.setattr(lan_sync_dialog, "discover_peers", search)
    selection_changed = Mock()
    manual = "my-other-device:7788"

    def select(dialog: QDialog) -> bool:
        peers = dialog.findChild(QListWidget, "lan_discovered_peers")
        if not peers.isVisible() or not peers.isEnabled() or peers.count() != 2:
            return False
        pos = peers.visualItemRect(peers.item(0)).center()
        QTest.mouseClick(peers.viewport(), Qt.MouseButton.LeftButton, pos=pos)
        QTest.keyClick(peers, Qt.Key.Key_Down)
        address = dialog.findChild(QLineEdit, "lan_address")
        assert address.text() == "192.168.1.6:6666"
        address.setText(manual)
        peers.currentItemChanged.connect(selection_changed)
        timer = next(timer for timer in dialog.findChildren(QTimer) if timer.interval() == 3000)
        timer.stop()
        timer.timeout.emit()
        return True

    def after_refresh(dialog: QDialog) -> bool:
        peers = dialog.findChild(QListWidget, "lan_discovered_peers")
        if peers.count() != 1 + len(others):
            return False
        assert dialog.findChild(QLineEdit, "lan_address").text() == manual
        assert peers.currentItem().text() == "New name  (192.168.1.6:6666)"
        selection_changed.assert_not_called()
        assert peers.height() <= 100
        assert peers.verticalScrollBar().maximum() > 0
        return _escape(dialog)

    _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [select, after_refresh])


def test_lan_edit_and_forget_saved_peer(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [])
    monkeypatch.setattr(lan_sync_dialog, "saves_dir", lambda: tmp_path)
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", Mock(return_value=(0, ())))
    server = Mock(activity=lan_sync.LanSyncActivity(), stats=(0, 0), port=1234)
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    from home2play import lan_identity

    state = tmp_path / "saved.json"
    monkeypatch.setattr(lan_identity, "DEFAULT_TRUSTED_PEERS_PATH", state)
    monkeypatch.setattr(lan_sync, "DEFAULT_TRUSTED_PEERS_PATH", state)
    peer_state = tmp_path / "peer.json"
    peer_id = lan_sync.get_self_device_id(peer_state)
    cert, _, _ = lan_sync._ensure_device_tls(peer_state)
    lan_sync._save_trusted_peer(peer_id, "Laptop", cert.read_text(), "old-host:1234", state)
    before = lan_sync.list_trusted_peers()[peer_id]

    def edit(dialog: QDialog) -> bool:
        peers = dialog.findChild(QListWidget, "lan_peers")
        peers.setCurrentRow(0)
        button = _button(dialog, "lan_sync.btn_edit")
        if not button.isEnabled():
            return False
        assert "old-host:1234" in peers.currentItem().text()
        QTimer.singleShot(0, dialog, button.click)
        return True

    def change_address(dialog: QDialog) -> bool:
        if not isinstance(dialog, QInputDialog):
            return False
        assert dialog.textValue() == "old-host:1234"
        dialog.setTextValue("new-host")
        dialog.accept()
        return True

    def forget(dialog: QDialog) -> bool:
        peers = dialog.findChild(QListWidget, "lan_peers")
        assert lan_sync.list_trusted_peers()[peer_id] == {**before, "address": "new-host"}
        assert "(new-host)" in peers.currentItem().text()
        QTimer.singleShot(0, dialog, _button(dialog, "lan_sync.btn_forget").click)
        return True

    def answer(dialog: QDialog, yes: bool) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        assert dialog.text() == tr("lan_sync.forget_confirm", device="Laptop")
        assert dialog.defaultButton() == dialog.button(QMessageBox.StandardButton.No)
        if yes:
            dialog.button(QMessageBox.StandardButton.Yes).click()
        else:
            QTest.keyClick(dialog, Qt.Key.Key_Return)
        return True

    def done(dialog: QDialog) -> bool:
        assert lan_sync.list_trusted_peers() == {}
        assert not _button(dialog, "lan_sync.btn_forget").isEnabled()
        server.open_pairing.assert_called_once_with()
        return _escape(dialog)

    _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [
        edit, change_address, forget, lambda dlg: answer(dlg, False), forget, lambda dlg: answer(dlg, True), done,
    ])


@pytest.mark.parametrize("approve", [False, True], ids=["decline-connect", "approve-connect"])
def test_lan_auto_share_skips_open_games_without_prompt_and_connect_checks_in_worker(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approve: bool,
) -> None:
    running = tmp_path / "running"
    idle = tmp_path / "idle"
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [
        save_sync_dialog.SaveTarget("Running Game", running, None, None, None),
        save_sync_dialog.SaveTarget("Idle Game", idle, None, None, None),
    ])
    gui_thread = current_thread()
    scans = []

    def scan_prefixes(prefixes):
        scans.append((current_thread(), tuple(prefixes)))
        return {running}

    monkeypatch.setattr(lan_sync_dialog, "running_game_prefixes", scan_prefixes)
    monkeypatch.setattr(lan_sync_dialog, "saves_dir", lambda: tmp_path)
    prepare = Mock(return_value=(0, ()))
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", prepare)
    server = Mock(activity=lan_sync.LanSyncActivity(), stats=(0, 0), port=1234)
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    monkeypatch.setattr(lan_sync_dialog, "list_trusted_peers", lambda: {
        "peer-id": {"device": "Other PC", "address": "127.0.0.1:4321"},
    })
    exchange = Mock(return_value=lan_sync.LanSyncResult(0, 0, (), "Other PC", "TLSv1.3"))
    monkeypatch.setattr(lan_sync_dialog, "sync_with_peer", exchange)
    monkeypatch.setattr(save_sync_dialog, "open_save_sync_dialog", Mock())
    prompts: list[str] = []

    def connect(dialog: QDialog) -> bool:
        if isinstance(dialog, QMessageBox):
            prompts.append(dialog.text())
            dialog.reject()
            return False
        peers = dialog.findChild(QListWidget, "lan_peers")
        peers.setCurrentRow(0)
        button = _button(dialog, "lan_sync.btn_connect")
        if not button.isEnabled():
            return False
        if not any(
            label.isVisible() and label.text() == tr("lan_sync.share_game_running", name="Running Game")
            for label in dialog.findChildren(QLabel)
        ):
            return False
        button.click()
        return True

    def answer(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        prompts.append(dialog.text())
        assert "Running Game" in dialog.text()
        assert dialog.defaultButton() == dialog.button(QMessageBox.StandardButton.No)
        if approve:
            dialog.button(QMessageBox.StandardButton.Yes).click()
        else:
            QTest.keyClick(dialog, Qt.Key.Key_Return)
        return True

    def still_listening(dialog: QDialog) -> bool:
        if not exchange.called or not _button(dialog, "lan_sync.btn_connect").isEnabled():
            return False
        assert not server.stop.called
        return _escape(dialog)

    _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [connect, answer,
           still_listening if approve else _escape])

    assert len(prompts) == 1
    assert [prefixes for _, prefixes in scans] == [(running, idle), (running, idle)]
    assert all(thread is not gui_thread for thread, _ in scans)
    assert [
        [target.game_name for target in call.args[0]] for call in prepare.call_args_list
    ] == [["Idle Game"]] * (2 if approve else 1)
    if approve:
        exchange.assert_called_once_with("peer-id", tmp_path / "lan_sync_replica")
    else:
        exchange.assert_not_called()


@pytest.mark.parametrize("active_requests", [0, 1], ids=["idle-interrupted", "request-in-flight"])
def test_lan_host_treats_idle_client_as_interrupted_only_without_active_requests(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, active_requests: int,
) -> None:
    monkeypatch.setattr(save_sync_dialog, "collect_save_targets", lambda _: [
        save_sync_dialog.SaveTarget("Idle Game", tmp_path / "idle", None, None, None),
    ])
    monkeypatch.setattr(lan_sync_dialog, "running_game_prefixes", lambda prefixes: set())
    monkeypatch.setattr(lan_sync_dialog, "saves_dir", lambda: tmp_path)
    monkeypatch.setattr(lan_sync_dialog, "prepare_lan_replica", Mock(return_value=(0, ())))
    activity = lan_sync.LanSyncActivity(
        state="syncing", peer_device="Other PC", recv=2, updated_at=monotonic() - lan_sync_dialog.SYNC_IDLE_SECS - 1,
        active_requests=active_requests,
    )
    server = Mock(activity=activity, stats=(0, 0), port=1234)
    monkeypatch.setattr(lan_sync_dialog, "LanSyncServer", lambda *_args, **_kwargs: server)
    monkeypatch.setattr(lan_sync_dialog, "list_trusted_peers", lambda: {
        "other": {"device": "Other PC", "address": "192.0.2.1"},
    })
    review = Mock()
    monkeypatch.setattr(save_sync_dialog, "open_save_sync_dialog", review)
    syncing = tr("lan_sync.share_syncing", device="Other PC", sent=0, recv=2)
    interrupted = tr("lan_sync.interrupted", recv=2)
    seen_at: list[float] = []

    def watch(dialog: QDialog) -> bool:
        texts = {label.text() for label in dialog.findChildren(QLabel)}
        dialog.findChild(QListWidget, "lan_peers").setCurrentRow(0)
        connect = _button(dialog, "lan_sync.btn_connect")
        if active_requests == 0:
            if not review.called:
                return False
            assert connect.isEnabled()
            assert interrupted in texts and not server.stop.called
            return _escape(dialog)
        assert interrupted not in texts
        if syncing in texts:
            assert not connect.isEnabled()
            seen_at.append(monotonic())
        if seen_at and monotonic() - seen_at[0] > 1.0:
            return _escape(dialog)
        return False

    _modal(lambda: lan_sync_dialog.open_lan_sync_dialog(window), [watch])

    if active_requests == 0:
        review.assert_called_once()
        assert review.call_args.kwargs["folder_override"] == tmp_path / "lan_sync_replica"
    else:
        review.assert_not_called()


def test_winetricks_busy_escape_and_explicit_cancel(
    window: ui.MainWindow, game: StandaloneGame, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(prefix_tools_dialogs, "resolve_game_prefix", lambda *_: (game.prefix_dir, None))
    monkeypatch.setattr(prefix_tools_dialogs, "winetricks_proton", lambda proton: Path("/umu-proton"))
    monkeypatch.setattr(window, "_make_pre_snapshot_fn", lambda: None)
    release = Event()
    recorded: list[object] = []

    def run_verbs(prefix, verbs, *, proton_dir, on_log, cancel_flag):
        recorded.extend((prefix, verbs))
        assert release.wait(5)
        recorded.append(cancel_flag())

    monkeypatch.setattr(ui_workers, "run_winetricks_verbs", run_verbs)

    def install(dialog: QDialog) -> bool:
        dialog.findChild(QLineEdit).setText("dxvk")
        _button(dialog, "winetricks.btn_install").click()
        return True

    def cancel(dialog: QDialog) -> bool:
        _escape(dialog)
        assert dialog.isVisible() and not dialog.close()
        _button(dialog, "winetricks.btn_cancel").click()
        release.set()
        return True

    def dismiss_warning(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        assert tr("winetricks.cancelled") in dialog.text()
        dialog.button(QMessageBox.StandardButton.Ok).click()
        return True

    _modal(lambda: prefix_tools_dialogs.open_winetricks_dialog(window, "standalone", game),
           [install, cancel, dismiss_warning, _escape])
    assert recorded == [game.prefix_dir, ["dxvk"], True]


def test_game_tools_run_exe_uses_active_parent(
    window: ui.MainWindow, game: StandaloneGame, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window._selected_library_item = lambda: ("standalone", game)
    runner = Mock(return_value=0)
    monkeypatch.setattr(ui_workers, "run_exe_in_prefix", runner)
    monkeypatch.setattr(window, "_warn_if_win32_prefix", lambda _: False)
    monkeypatch.setattr(prefix_tools_dialogs, "resolve_game_prefix", lambda *_: (game.prefix_dir, None))
    picker_parent: list[QDialog] = []
    monkeypatch.setattr(prefix_tools_dialogs, "_pick_file_async",
                        lambda parent, _title, _start, _filter, picked:
                        (picker_parent.append(parent), picked(str(game.exe_path))))

    monkeypatch.setattr(PlainMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    def run_exe(dialog: QDialog) -> bool:
        _button(dialog, "library.btn_run_exe_in_prefix").click()
        return True

    def wait_for_run(dialog: QDialog) -> bool:
        if not runner.called:
            return False
        assert picker_parent == [dialog]
        return _escape(dialog)

    _modal(lambda: configure_game_dialog.open_configure_game_dialog(window),
           [run_exe, wait_for_run])
    runner.assert_called_once_with(game.exe_path, game.prefix_dir, proton_path=None, cancel_flag=ANY, on_line=ANY)
    assert callable(runner.call_args.kwargs["on_line"])


def test_launch_presets_applies_checkbox_with_real_dialog(
    window: ui.MainWindow, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def edit(dialog: QDialog) -> bool:
        from home2play.ui_kit import Collapsible

        apply = dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Apply)
        assert not apply.isEnabled()
        adv = dialog.findChild(Collapsible, "advancedCollapsible")
        assert adv is not None  # sections are always open
        assert dialog.findChild(QLineEdit, "gameLaunchOptions").isVisibleTo(dialog)
        checkbox = next(c for c in dialog.findChildren(QCheckBox) if c.text() == tr("opt.debug_log"))
        checkbox.click()
        assert apply.isEnabled()
        apply.click()
        return True

    result = _modal(lambda: dialog_hosts.open_launch_presets_dialog(window, "Game", "standalone", "", ""),
                    [edit])
    assert isinstance(result, tuple) and "PROTON_LOG=1" in result[0]


@pytest.mark.parametrize("queued", [False, True])
def test_configure_applies_proton_and_options_together_for_steam(
    window: ui.MainWindow, game: StandaloneGame, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, queued: bool,
) -> None:
    from home2play import steam_compat, steam_vdf
    from home2play.launch_presets import parse_presets

    window.paths = paths = _paths(tmp_path)
    (game.game_dir / "nvngx_dlss.dll").write_bytes(b"")
    appid = steam_vdf.add_or_update_shortcut(
        paths, game.name, game.exe_path, game.game_dir,
        enable_proton=True, launch_options="CUSTOM=abc %command% --manual",
    )
    entry = steam_vdf.load_shortcuts(paths.shortcuts_vdf)[0]
    window._selected_library_item = lambda: ("steam", entry)
    monkeypatch.setattr(window, "_managed_library_game", lambda _: None)
    monkeypatch.setattr(window, "_vdf_watch_tick", lambda: None)
    monkeypatch.setattr(window, "should_queue_vdf_edits", lambda: queued)
    monkeypatch.setattr(ui_workers, "is_steam_running", lambda: False)
    monkeypatch.setattr(configure_game_dialog, "list_installed_protons", lambda _: [("proton_experimental", "Experimental")])
    confirm = Mock(side_effect=lambda apply, **_: apply())
    monkeypatch.setattr(window, "_confirm_close_steam_async", confirm)

    def edit(dialog: QDialog) -> bool:
        from home2play.ui_kit import Collapsible

        proton = dialog.findChild(QComboBox, "gameProton")
        if not proton.isEnabled():
            return False
        apply = _button(dialog, "rec.apply")
        assert not apply.isEnabled()
        adv = dialog.findChild(Collapsible, "advancedCollapsible")
        assert adv is not None  # sections are always open
        assert dialog.findChild(QLineEdit, "gameLaunchOptions").isVisibleTo(dialog)
        next(c for c in dialog.findChildren(QCheckBox) if c.text() == tr("opt.debug_log")).click()
        proton.setCurrentIndex(proton.findData("proton_experimental"))
        apply.click()
        return True

    def check(dialog: QDialog) -> bool:
        if not _button(dialog, "configure.btn_close").isEnabled():
            return False
        assert not _button(dialog, "rec.apply").isEnabled()
        return _escape(dialog)

    _modal(lambda: configure_game_dialog.open_configure_game_dialog(window), [edit, check])
    if queued:
        edits = {edit.op: edit.payload for edit in window._vdf_queue.list_pending()}
        assert edits["set_proton"]["tool_name"] == "proton_experimental"
        opts = edits["set_launch_options"]["launch_options"]
        assert steam_compat.get_shortcut_proton(paths.config_vdf, appid) == ""
        assert edits["set_launch_options"]["user_id"] == paths.user_id
    else:
        confirm.assert_called_once()
        assert steam_compat.get_shortcut_proton(paths.config_vdf, appid) == "proton_experimental"
        opts = steam_vdf.load_shortcuts(paths.shortcuts_vdf)[0].launch_options
    assert parse_presets(opts)["debug_log"]
    assert "CUSTOM=abc" in opts and opts.endswith("%command% --manual")


def test_configure_standalone_persists_options_from_one_apply(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from home2play import standalone
    from home2play.launch_presets import parse_presets
    from tests.conftest import pe_exe_bytes

    source = tmp_path / "Game"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(pe_exe_bytes())
    (source / "nvngx_dlss.dll").write_bytes(b"")
    monkeypatch.setattr(standalone_launch, "resolve_game_icon", lambda *a, **kw: None)
    game = standalone.install_standalone_game(
        "Game", exe, source, launch_options="CUSTOM=abc %command% --manual", create_menu_shortcut=False,
    )
    window._selected_library_item = lambda: ("standalone", game)
    tool = InstalledCompatTool("GE-Proton11-test", "GE-Proton11-test", tmp_path / "GE-Proton11-test", 0)
    monkeypatch.setattr(configure_game_dialog, "list_installed_compat_tools", lambda: [tool])

    def edit(dialog: QDialog) -> bool:
        proton = dialog.findChild(QComboBox, "gameProton")
        if not proton.isEnabled():
            return False
        proton.setCurrentIndex(proton.findData(tool.tool_id))
        next(c for c in dialog.findChildren(QCheckBox) if c.text() == tr("opt.debug_log")).click()
        _button(dialog, "rec.apply").click()
        return True

    def check(dialog: QDialog) -> bool:
        if not _button(dialog, "configure.btn_close").isEnabled():
            return False
        assert not _button(dialog, "rec.apply").isEnabled()
        return _escape(dialog)

    _modal(lambda: configure_game_dialog.open_configure_game_dialog(window), [edit, check])
    saved = standalone._load_manifest(standalone.find_manifest(game.game_dir))
    assert saved is not None and saved.proton_name == tool.tool_id
    assert parse_presets(saved.launch_options)["debug_log"]
    assert "CUSTOM=abc" in saved.launch_options and saved.launch_options.endswith("%command% --manual")


def test_bulk_proton_previous_in_gaming_mode_persists_vdf_edit(
    window: ui.MainWindow, game: StandaloneGame, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window.paths = _paths(tmp_path)
    monkeypatch.setattr(ui, "is_gamescope_session", lambda: True)
    row = proton_bulk_dialog.ProtonRow(game.name, "shortcut", "GE-Current", False, game.game_dir,
                                      ((2147483649, "GE-Current"),), True)
    options = ([("GE-Previous", "GE-Previous")], {}, False)
    monkeypatch.setattr(proton_bulk_dialog, "collect_rows", lambda _: ([row], "GE-Current"))
    monkeypatch.setattr(proton_bulk_dialog, "collect_target_options", lambda *_: options)
    previous = Mock(return_value=game)
    game.proton_name = "GE-Previous"
    monkeypatch.setattr(proton_bulk_dialog, "use_previous_proton", previous)
    monkeypatch.setattr(PlainMessageBox, "information", lambda *_: QMessageBox.StandardButton.Ok)

    def run(dialog: QDialog) -> bool:
        dialog.findChild(QTableWidget).item(0, 0).setCheckState(Qt.CheckState.Checked)
        _button(dialog, "configure.btn_previous_proton").click()
        assert window._steam_busy
        _escape(dialog)
        assert dialog.isVisible()
        return True

    def finish(dialog: QDialog) -> bool:
        if not _button(dialog, "proton_bulk.btn_close").isEnabled():
            return False
        return _escape(dialog)

    _modal(lambda: proton_bulk_dialog._show(window, [row], "GE-Current", options), [run, finish])
    previous.assert_called_once_with(game.game_dir)
    edit, = window._vdf_queue.list_pending()
    assert edit.payload["target_tool"] == "GE-Previous"
    assert edit.payload["appids"] == [2147483649]


def test_single_optiscaler_queues_steam_options_and_keeps_other_overrides(
    window: ui.MainWindow, game: StandaloneGame, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window.paths = _paths(tmp_path)
    (game.game_dir / "nvngx_dlss.dll").write_bytes(b"")
    monkeypatch.setattr(ui, "is_gamescope_session", lambda: True)
    entry = ShortcutEntry("0", 2147483649, game.name, str(game.exe_path), str(game.game_dir), "",
                          'WINEDLLOVERRIDES="foo=b" %command%')
    state = OptiScalerState("dxgi", "auto", "1", game.game_dir, [], [], "dxgi=n,b")
    monkeypatch.setattr(prefix_tools_dialogs, "install_optiscaler_for_game", Mock(return_value=state))
    monkeypatch.setattr(prefix_tools_dialogs, "resolve_game_prefix", lambda *_: (game.prefix_dir, None))
    on_saved = Mock()

    def install(dialog: QDialog) -> bool:
        _button(dialog, "optiscaler.btn_install").click()
        _escape(dialog)
        assert dialog.isVisible()
        return True

    def finish(dialog: QDialog) -> bool:
        if not on_saved.called:
            return False
        return _escape(dialog)

    _modal(lambda: dialog_hosts.open_optiscaler_dialog(window, "steam", entry, on_saved=on_saved),
           [install, finish])
    edit, = window._vdf_queue.list_pending()
    options = edit.payload["launch_options"]
    assert "dxgi=n,b" in options and "foo=b" in options
    on_saved.assert_called_once_with(options)


def test_optiscaler_dialog_hides_install_controls_when_game_has_no_upscaler(
    window: ui.MainWindow, game: StandaloneGame, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window.paths = _paths(tmp_path)
    entry = ShortcutEntry("0", 2147483649, game.name, str(game.exe_path), str(game.game_dir), "", "")
    monkeypatch.setattr(prefix_tools_dialogs, "resolve_game_prefix", lambda *_: (game.prefix_dir, None))
    expected_msg = tr("optiscaler.state_not_supported_no_upscaler")

    def verify_hidden(dialog: QDialog) -> bool:
        labels = [lbl.text() for lbl in dialog.findChildren(QLabel)]
        if expected_msg not in labels:
            return False
        btn_install = _button(dialog, "optiscaler.btn_install")
        btn_remove = _button(dialog, "optiscaler.btn_remove")
        assert btn_install.isHidden() and not btn_install.isEnabled()
        assert btn_remove.isHidden() and not btn_remove.isEnabled()
        return _escape(dialog)

    _modal(lambda: dialog_hosts.open_optiscaler_dialog(window, "steam", entry), [verify_hidden])


def test_bulk_optiscaler_refreshes_before_returning_from_gaming_mode(
    window: ui.MainWindow, game: StandaloneGame, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    window.paths = _paths(tmp_path)
    monkeypatch.setattr(ui, "is_gamescope_session", lambda: True)
    target = BulkTarget(game.name, game.exe_path, game.game_dir, game.prefix_dir, "", "shortcut")
    rows = [(target, OptiScalerCompatibility(True, "verified", "x64", ("FSR",)))]
    state = OptiScalerState("dxgi", "auto", "1", game.game_dir, [], [], "dxgi=n,b")
    updated = [(target, OptiScalerCompatibility(True, "verified", "x64", ("FSR",), installed_state=state))]
    monkeypatch.setattr(optiscaler_bulk_dialog, "_scan", lambda _: updated)
    monkeypatch.setattr(optiscaler_bulk_dialog, "_install_files", lambda *_a, **_k: (
        [BulkOutcome(game.name, "installed", "")], [("shortcut", 2147483649, game.name, "%command%")],
    ))
    monkeypatch.setattr(PlainMessageBox, "information", lambda *_: QMessageBox.StandardButton.Ok)

    def install(dialog: QDialog) -> bool:
        _button(dialog, "optiscaler_bulk.btn_select_all").click()
        _button(dialog, "optiscaler_bulk.btn_install").click()
        _escape(dialog)
        assert dialog.isVisible() and window._steam_busy
        return True

    def finish(dialog: QDialog) -> bool:
        if window._steam_busy:
            return False
        assert "dxgi.dll" in dialog.findChild(QTableWidget).item(0, 3).text()
        return _escape(dialog)

    _modal(lambda: optiscaler_bulk_dialog._show(window, rows), [install, finish])
    edit, = window._vdf_queue.list_pending()
    assert edit.op == "set_launch_options"


def test_relocation_runs_after_real_target_and_confirmation_dialogs(
    window: ui.MainWindow, game: StandaloneGame, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = Library("disk", tmp_path / "Disk", "Disk", False, True)
    plan = RelocatePlan(game, target, target.games_dir / game.name)
    monkeypatch.setattr(relocate_dialog.rl, "target_libraries", lambda _: [target])
    monkeypatch.setattr(relocate_dialog.rl, "plan_relocation", lambda *_: plan)
    move = Mock(return_value=game)
    monkeypatch.setattr(relocate_dialog.rl, "relocate_game", move)
    # Keep the timer-driven modal stack open while the background operation completes.
    outer = QDialog(window)
    QTimer.singleShot(0, outer, lambda: relocate_dialog.move_game_to_disk(window, game))

    def pick(dialog: QDialog) -> bool:
        if not isinstance(dialog, QInputDialog):
            return False
        dialog.accept()
        return True

    def confirm(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        assert window._steam_busy
        dialog.button(QMessageBox.StandardButton.Yes).click()
        return True

    def finish(dialog: QDialog) -> bool:
        if not isinstance(dialog, QMessageBox):
            return False
        assert "Disk" in dialog.text()
        dialog.button(QMessageBox.StandardButton.Ok).click()
        return True

    def done(dialog: QDialog) -> bool:
        if dialog is not outer or any(w.isRunning() for w in window._active_workers):
            return False
        assert not window._steam_busy
        dialog.accept()
        return True

    _modal(outer.exec, [pick, confirm, finish, done])
    move.assert_called_once()
    assert move.call_args.args == (plan,)


def test_launch_editor_drops_old_mangohud_in_steam_mode(window: ui.MainWindow) -> None:
    """Steam has its own overlay: MANGOHUD=1 kept from an older version leaves the line."""
    def edit(dialog: QDialog) -> bool:
        next(c for c in dialog.findChildren(QCheckBox) if c.text() == tr("opt.debug_log")).click()
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Apply).click()
        return True

    result = _modal(lambda: dialog_hosts.open_launch_presets_dialog(
        window, "Game", "steam", "MANGOHUD=1 %command%", "", mode="steam"), [edit])
    assert isinstance(result, tuple)
    assert "MANGOHUD" not in result[0] and "PROTON_LOG=1" in result[0]


def test_launch_editor_moves_standalone_dll_token_to_its_field(window: ui.MainWindow) -> None:
    """Standalone keeps WINEDLLOVERRIDES in its own field, so unticking DXGI really turns it off."""
    def edit(dialog: QDialog) -> bool:
        raw = dialog.findChild(QLineEdit, "gameLaunchOptions")
        assert "WINEDLLOVERRIDES" not in raw.text()
        dxgi = next(c for c in dialog.findChildren(QCheckBox) if c.text() == tr("opt.dxgi"))
        assert dxgi.isChecked()
        dxgi.click()
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Apply).click()
        return True

    result = _modal(lambda: dialog_hosts.open_launch_presets_dialog(
        window, "Game", "standalone", "WINEDLLOVERRIDES=dxgi=n,b %command%", ""), [edit])
    assert result == ("PROTON_LOCAL_SHADER_CACHE=1 %command%", "")  # only the default-on shader cache left


def test_launch_editor_enforces_optiscaler_dxgi(
    window: ui.MainWindow, game: StandaloneGame, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OptiScaler as dxgi.dll keeps the override locked and applied."""
    from types import SimpleNamespace

    monkeypatch.setattr(launch_presets_dialog, "inspect_optiscaler_state",
                        lambda _exe: SimpleNamespace(proxy_dll="dxgi"))

    def edit(dialog: QDialog) -> bool:
        dxgi = next(c for c in dialog.findChildren(QCheckBox) if c.text() == tr("opt.dxgi"))
        if dxgi.isEnabled():
            return False  # the OptiScaler check runs in the background
        assert dxgi.isChecked()
        next(c for c in dialog.findChildren(QCheckBox) if c.text() == tr("opt.debug_log")).click()
        dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Apply).click()
        return True

    result = _modal(lambda: dialog_hosts.open_launch_presets_dialog(
        window, "Game", "standalone", "%command%", "", game_obj=game), [edit])
    assert isinstance(result, tuple) and "dxgi=n,b" in result[1]


def test_configure_shows_optiscaler_options_in_the_list(
    window: ui.MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """OptiScaler's options sit in Configure's own list, always shown, not behind a button."""
    from home2play import standalone
    from home2play.ui_dialogs import prefix_tools_dialogs
    from tests.conftest import pe_exe_bytes

    source = tmp_path / "Game"
    source.mkdir()
    exe = source / "game.exe"
    exe.write_bytes(pe_exe_bytes())
    (source / "nvngx_dlss.dll").write_bytes(b"")
    monkeypatch.setattr(standalone_launch, "resolve_game_icon", lambda *a, **kw: None)
    game = standalone.install_standalone_game("Game", exe, source, create_menu_shortcut=False)
    window._selected_library_item = lambda: ("standalone", game)
    monkeypatch.setattr(prefix_tools_dialogs, "inspect_optiscaler_state", lambda _exe: None)
    monkeypatch.setattr(prefix_tools_dialogs, "recommend_proxy", lambda *_a: ("dxgi", []))

    def check(dialog: QDialog) -> bool:
        install = _button(dialog, "optiscaler.btn_install")
        assert install.isVisibleTo(dialog)
        proxy = next(c for c in dialog.findChildren(QComboBox) if c.findData("dxgi") >= 0 and c.count() > 1)
        assert proxy.isVisibleTo(dialog)  # the options themselves, not a button to another window
        assert not any(b.text() == "OptiScaler" for b in dialog.findChildren(QPushButton))
        return _escape(dialog)

    _modal(lambda: configure_game_dialog.open_configure_game_dialog(window), [check])


def test_configure_hero_chips_and_collapsibles(
    window: ui.MainWindow, game: StandaloneGame,
) -> None:
    """Hero header shows mode/size chips; Performance & Saves stay open while rarely used sections start closed."""
    from PySide6.QtWidgets import QLabel, QTableWidgetItem

    from home2play.ui_kit import Collapsible

    window._selected_library_item = lambda: ("standalone", game)
    window.shortcuts_list.setRowCount(1)
    window.shortcuts_list.setItem(0, 0, QTableWidgetItem(game.name))
    window.shortcuts_list.setItem(0, 5, QTableWidgetItem("2.5 GB"))
    window.shortcuts_list.setCurrentCell(0, 0)

    def check(dialog: QDialog) -> bool:
        title = next((lbl for lbl in dialog.findChildren(QLabel, "H2") if lbl.text() == game.name), None)
        assert title is not None and title.isVisibleTo(dialog)
        info_chips = [c.text() for c in dialog.findChildren(QLabel, "ChipInfo") if c.isVisibleTo(dialog)]
        assert tr("mode.standalone") in info_chips
        neutral_chips = [c.text() for c in dialog.findChildren(QLabel, "Chip") if c.isVisibleTo(dialog)]
        assert "2.5 GB" in neutral_chips
        assert dialog.findChild(QComboBox, "gameSnapshotMode").isVisibleTo(dialog)
        assert dialog.findChild(QComboBox, "gameExe").isVisibleTo(dialog)

        for name in ("compatCollapsible", "advancedCollapsible", "prefixToolsCollapsible"):
            sec = dialog.findChild(Collapsible, name)
            assert sec is not None
            assert sec.body.isVisibleTo(dialog)  # always open: nothing to click

        return _escape(dialog)

    _modal(lambda: configure_game_dialog.open_configure_game_dialog(window), [check])


def test_lan_send_pause_button(window: ui.MainWindow, game: StandaloneGame, monkeypatch: pytest.MonkeyPatch) -> None:
    from home2play.lan_game_transfer import GameTransferProgress, GameTransferResult
    from home2play.ui_dialogs import game_transfer_dialog as dialog

    monkeypatch.setattr(dialog, "running_game_prefixes", lambda _: set())
    monkeypatch.setattr(dialog, "cover_path", lambda *_: None)
    monkeypatch.setattr(dialog, "list_trusted_peers", lambda: {"id": {"device": "Deck", "address": "192.168.1.2"}})
    monkeypatch.setattr(dialog, "quick_game_size", lambda _: (1, 100))
    observed = Event()

    def send(_peer, _game, *, on_progress, paused, cancelled, **kwargs):
        on_progress(GameTransferProgress("transferring", 50, 100, 0, 1))
        deadline = monotonic() + 4
        while not cancelled() and monotonic() < deadline:
            if paused():
                observed.set()
            elif observed.is_set():
                return GameTransferResult("Game", 1, 0, 100, 100)
            QTest.qSleep(5)
        raise AssertionError("Pause/resume timed out")

    monkeypatch.setattr(dialog, "send_game_to_peer", send)

    def start(dlg: QDialog) -> bool:
        assert _button(dlg, "game_transfer.pause").isHidden()
        _button(dlg, "game_transfer.btn_send").click()
        return True

    def pause(dlg: QDialog) -> bool:
        button = _button(dlg, "game_transfer.pause")
        if not button.isVisible():
            return False
        button.click()
        return True

    def resume(dlg: QDialog) -> bool:
        if not observed.is_set():
            return False
        _button(dlg, "game_transfer.resume").click()
        return True

    def finish(dlg: QDialog) -> bool:
        if not _button(dlg, "game_transfer.btn_sync_saves").isVisible():
            return False
        assert _button(dlg, "game_transfer.pause").isHidden()
        return _escape(dlg)

    _modal(lambda: dialog.open_send_game_dialog(window, game), [start, pause, resume, finish])


def test_devices_filters_tunnel_and_reopens_pairing(window: ui.MainWindow, monkeypatch: pytest.MonkeyPatch) -> None:
    from home2play.ui_dialogs import devices_dialog as dialog

    server = Mock(activity=lan_sync.LanSyncActivity(), port=1234)
    server.open_pairing.side_effect = lambda: setattr(server, "activity", lan_sync.LanSyncActivity(pairing_open=True))
    monkeypatch.setattr(window.lan_service, "acquire", lambda *_: Mock(server=server))
    monkeypatch.setattr(dialog, "list_network_interfaces", lambda: [
        lan_sync.NetworkInterface("tailscale0", "100.70.1.2", 32, None, True),
        lan_sync.NetworkInterface("radio", "192.168.1.2", 24, "192.168.1.255", False),
    ])
    monkeypatch.setattr(dialog, "discover_peers", lambda **_: [])
    peers = {"peer": {"device": "Deck", "address": "192.168.1.3"}}
    monkeypatch.setattr(dialog, "list_trusted_peers", lambda: peers.copy())
    monkeypatch.setattr(dialog, "forget_trusted_peer", lambda key: bool(peers.pop(key)))
    monkeypatch.setattr(dialog, "ask_yes_no", lambda *_: True)

    def forget(dlg: QDialog) -> bool:
        if not any(label.text() == "192.168.1.2:1234" for label in dlg.findChildren(QLabel)):
            return False
        server.open_pairing.assert_not_called()
        dlg.findChild(QListWidget, "devices_saved_peers").setCurrentRow(0)
        _button(dlg, "lan_sync.btn_forget").click()
        server.open_pairing.assert_called_once_with()
        assert _button(dlg, "lan_sync.btn_close_pair_mode").isVisible()
        assert not peers
        return _escape(dlg)

    _modal(lambda: dialog.open_devices_dialog(window), [forget])
