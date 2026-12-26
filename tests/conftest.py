"""Keep every test away from the real ~/DeckInstall and ~/Games, the library registry and mounted disks."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from home2play import (  # noqa: E402
    external_actions,
    hardware,
    i18n,
    lan_identity,
    lan_sync,
    library,
    modes,
    play_monitor,
    runtime_catalog,
    runtime_install,
    runtime_manager,
    save_sources,
    save_sync_repo,
    scanner,
    standalone,
    standalone_launch,
    standalone_model,
    steam_paths,
    system_changes,
    ui_cards,
    ui_hardware,
    vdf_queue,
)

_TEST_HARDWARE_PROFILE = hardware.HardwareProfile(
    cpu_vendor=hardware.AMD,
    cpu_model="Test CPU",
    device="",
    gpus=(),
    session="x11",
    nvidia_driver="",
)


@pytest.fixture(autouse=True)
def _isolated_libraries(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    base = tmp_path_factory.mktemp("libs")
    monkeypatch.setattr(library, "INTERNAL_ROOT", base / "DeckInstall")
    monkeypatch.setattr(library, "registry_path", lambda: base / "data" / "libraries.json")
    monkeypatch.setattr(library, "default_mount_search_roots", lambda: [])
    # Never expose real mounted disks to the tests.
    monkeypatch.setattr(scanner, "_read_mountinfo", lambda: "")
    legacy_games = base / "home" / "Games"
    for attr, value in (
        ("_DEFAULT_GAMES_DIR", legacy_games),
        ("GAMES_DIR", legacy_games),
        ("_DEFAULT_PREFIXES_DIR", legacy_games / ".prefixes"),
        ("PREFIXES_DIR", legacy_games / ".prefixes"),
    ):
        monkeypatch.setattr(standalone_model, attr, value)
        monkeypatch.setattr(standalone, attr, value)
    def logs_fn() -> Path:
        return base / "home" / ".local" / "share" / "DeckInstall" / "logs"
    monkeypatch.setattr(standalone_launch, "game_logs_root", logs_fn)
    monkeypatch.setattr(standalone, "game_logs_root", logs_fn)
    apps_dir = base / "home" / ".local" / "share" / "applications"
    monkeypatch.setattr(standalone_model, "APPLICATIONS_DIR", apps_dir)
    monkeypatch.setattr(standalone, "APPLICATIONS_DIR", apps_dir)
    umu_run = base / "runtime" / "umu" / "umu-run"
    monkeypatch.setattr(standalone_model, "UMU_RUN_PATH", umu_run)
    monkeypatch.setattr(standalone, "UMU_RUN_PATH", umu_run)
    # No network in tests, and never read the real umu-database cache.
    monkeypatch.setattr(runtime_install, "ensure_umu_database", lambda *a, **k: None)
    monkeypatch.setattr(runtime_manager, "ensure_umu_database", lambda *a, **k: None)
    monkeypatch.setattr(runtime_catalog, "get_umu_database_path", lambda: base / "runtime" / "umu-database.csv")
    monkeypatch.setattr(runtime_manager, "get_umu_database_path", lambda: base / "runtime" / "umu-database.csv")
    # Never write the user's real system-changes ledger.
    monkeypatch.setattr(system_changes, "ledger_path", lambda: base / "data" / "system-changes.json")
    # Never read or write the user's GitHub answer cache.
    monkeypatch.setattr(runtime_catalog, "github_cache_dir", lambda: base / "cache" / "github")
    monkeypatch.setattr(runtime_manager, "github_cache_dir", lambda: base / "cache" / "github")
    # Never see (or prune) the user's real Proton installs.
    compat = base / "compatibilitytools.d"
    monkeypatch.setattr(runtime_catalog, "get_compat_tools_dir", lambda: compat)
    monkeypatch.setattr(runtime_manager, "get_compat_tools_dir", lambda: compat)
    def _all_compat(steam_root=None):
        return [
            runtime_catalog.get_compat_tools_dir(),
            *runtime_catalog._iter_extra_compat_tool_dirs(),
        ]
    monkeypatch.setattr(runtime_catalog, "_all_compat_tool_dirs", _all_compat)
    monkeypatch.setattr(runtime_install, "_all_compat_tool_dirs", _all_compat)
    monkeypatch.setattr(runtime_manager, "_all_compat_tool_dirs", _all_compat)
    # Other launchers (Hydra, UMU, Nexus) are looked up in an empty home, never the real one.
    monkeypatch.setattr(save_sources, "default_home", lambda: base / "home")
    # The host's machine-id must not tie tests to this computer (ids stay random, no machine tag).
    monkeypatch.setattr(save_sync_repo, "_MACHINE_ID_FILES", ())
    # Never read or write the real saved Steam edit queue or LAN trusted peers.
    monkeypatch.setattr(vdf_queue, "default_queue_file", lambda: base / "data" / "vdf_queue.json")
    monkeypatch.setattr(external_actions, "_PRESETS_FALLBACK_FILE", base / "data" / "launch_presets.json")
    trusted_test_path = base / "home" / ".config" / "home2play" / "lan_trusted_peers.json"
    monkeypatch.setattr(lan_identity, "DEFAULT_TRUSTED_PEERS_PATH", trusted_test_path)
    monkeypatch.setattr(lan_sync, "DEFAULT_TRUSTED_PEERS_PATH", trusted_test_path)
    # Cleanup scans default to Path.home() (~/home2play/saves/backups etc.): use the empty test home.
    monkeypatch.setenv("HOME", str(base / "home"))
    runtime_dir = base / "runtime-session"
    runtime_dir.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime_dir))
    for variable, relative in (
        ("XDG_CONFIG_HOME", ".config"),
        ("XDG_DATA_HOME", ".local/share"),
        ("XDG_CACHE_HOME", ".cache"),
        ("XDG_STATE_HOME", ".local/state"),
    ):
        monkeypatch.setenv(variable, str(base / "home" / relative))
    # Qt keeps the first settings folder it sees for the whole process: point it at this test's.
    from PySide6.QtCore import QSettings

    for fmt in (QSettings.Format.NativeFormat, QSettings.Format.IniFormat):
        QSettings.setPath(fmt, QSettings.Scope.UserScope, str(base / "home" / ".config"))
    monkeypatch.delenv("STEAM_EXTRA_COMPAT_TOOLS_PATHS", raising=False)
    # A window open for more than a few seconds must not ask GitHub for updates by itself.
    monkeypatch.setenv("HOME2PLAY_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("HOME2PLAY_NO_WELCOME", "1")
    monkeypatch.setenv("XDG_DATA_DIRS", str(base / "system-data"))
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(base / "system-config"))
    for variable in (
        "WAYLAND_DISPLAY", "GAMESCOPE_WAYLAND_DISPLAY", "SteamGamepadUI",
        "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "XDG_SESSION_TYPE", "DESKTOP_SESSION",
    ):
        monkeypatch.delenv(variable, raising=False)
    # Never run vulkaninfo/lspci in tests and never let host GPU/Mesa leak into UI tests.
    monkeypatch.setattr(hardware, "hardware", lambda: _TEST_HARDWARE_PROFILE)
    monkeypatch.setattr(hardware, "mesa_version", lambda: None)
    monkeypatch.setattr(ui_hardware, "hardware", lambda: _TEST_HARDWARE_PROFILE)
    monkeypatch.setattr(ui_hardware, "mesa_version", lambda: None)
    # The host's /etc/os-release (SteamOS or not) must not change which modes the app offers.
    monkeypatch.setattr(modes, "_OS_RELEASE", base / "os-release")
    proc_root = base / "proc"
    proc_root.mkdir()
    monkeypatch.setattr(steam_paths, "_PROC_ROOT", proc_root)
    monkeypatch.setattr(play_monitor, "_PROC_ROOT", str(proc_root))
    monkeypatch.setattr(ui_cards, "_PROC_ROOT", proc_root)
    # The host locale (e.g. pt_BR) and a language set by an earlier test must not change messages.
    for variable in ("LANGUAGE", "LC_ALL", "LC_MESSAGES"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("LANG", "C.UTF-8")
    previous_lang = i18n.get_language()
    i18n.set_language(i18n.DEFAULT_LANG)
    # Cached Steam/Gaming Mode checks must not leak from one test to the next.
    steam_paths.invalidate_process_cache()
    yield
    if "PySide6.QtWidgets" in sys.modules:
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance()
        if isinstance(app, QApplication):
            for widget in list(app.topLevelWidgets()):
                widget.close()
                for worker in list(getattr(widget, "_active_workers", ())):
                    if worker.isRunning():
                        worker.requestInterruption()
                        worker.wait(2000)
                widget.deleteLater()
            app.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            app.processEvents()
    steam_paths.invalidate_process_cache()
    i18n.set_language(previous_lang)


def pe_exe_bytes(machine: int = 0x8664, extra: bytes = b"") -> bytes:
    """Smallest header that scanner.is_proton_exe accepts: MZ, e_lfanew=64, PE\\0\\0 and the Machine field."""
    return b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + machine.to_bytes(2, "little") + extra
