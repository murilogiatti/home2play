"""Regenerate the documentation screenshots from the real app, with fictional data only.

Usage (from the repo root, with the dev venv):
    .venv/bin/python tools/docs_screenshots.py [OUT_DIR]

Everything runs offscreen inside a throwaway HOME: fictional games (sparse files, so the sizes
look real without using disk), fictional saves, a fictional Steam install. Nothing from this
machine shows up in the images: hostnames, IPs, hardware and paths are all replaced.

The LAN sync walkthrough starts two app processes ("SteamOS" and "Living-room PC") that
pair and sync with each other over 127.0.0.1, each taking its own screenshots.
"""

from __future__ import annotations

import faulthandler
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import time
from functools import partial
from pathlib import Path

faulthandler.register(signal.SIGUSR1, all_threads=True)
REPO = Path(__file__).resolve().parent.parent
GAMES = [
    # name, size GiB, mode (standalone|steam), favorite
    ("Neon Drift 2088", 4.2, "steam", False),
    ("Ironbound Chronicles", 42.1, "standalone", False),
    ("Cindervale Tactics", 2.8, "standalone", False),
    ("Starfall Odyssey", 68.4, "steam", True),
    ("Hollow Spire", 8.6, "standalone", True),
    ("Aetherblade Zero", 14.9, "standalone", False),
]
PROTON = "UMU-Proton-11.0-2e"
STEAM_UID = "10000001"
DEVICES = {
    "pc": {"name": "Living-room PC", "ip": "192.168.0.20"},
    "deck": {"name": "SteamOS", "ip": "192.168.0.31"},
}


# --------------------------------------------------------------------------------------------
# Fake home
# --------------------------------------------------------------------------------------------
def _sparse(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)


def _save_files(prefix: Path, game: str, device: str, stamp: float) -> None:
    import random

    saves = prefix / "drive_c" / "users" / "steamuser" / "Documents" / "My Games" / game
    saves.mkdir(parents=True, exist_ok=True)
    rng = random.Random(f"{game}/{device}")
    for i in (1, 2):
        f = saves / f"slot{i}.sav"
        f.write_bytes(rng.randbytes(rng.randint(600_000, 3_500_000)))
        os.utime(f, (stamp, stamp))


# Saves on each device (game -> hours ago). The Deck played some games more recently.
SAVES = {
    "pc": {"Neon Drift 2088": 30, "Ironbound Chronicles": 5, "Cindervale Tactics": 50, "Starfall Odyssey": 26},
    "deck": {"Neon Drift 2088": 2, "Hollow Spire": 3, "Starfall Odyssey": 1},
}


def _fake_runtimes(home: Path) -> None:
    """Empty stand-ins so Settings > Components shows everything installed."""
    share = home / ".local" / "share"
    for f in (share / "Steam" / "compatibilitytools.d" / PROTON / "proton",
              share / "Steam" / "steamapps" / "common" / "Proton - Experimental" / "proton",
              share / "home2play" / "runtime" / "umu" / "umu-run",
              share / "umu" / "steamrt4" / "toolmanifest.vdf",
              share / "umu" / "steamrt4" / "mtree.txt.gz",
              share / "home2play" / "runtime" / "optiscaler" / "current" / "OptiScaler.dll"):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.touch()
    mh = share / "home2play" / "runtime" / "mangohud"
    layers = share / "vulkan" / "implicit_layer.d"
    layers.mkdir(parents=True, exist_ok=True)
    for lib, arch in (("lib64", "x86_64"), ("lib32", "x86")):
        so = mh / lib / "libMangoHud.so"
        so.parent.mkdir(parents=True, exist_ok=True)
        so.touch()
        (layers / f"MangoHud.{arch}.json").write_text(json.dumps({"layer": {"library_path": str(so)}}))
    versions = share / "home2play" / "runtime" / "versions.json"
    data = json.loads(versions.read_text()) if versions.is_file() else {}
    data.update({"mangohud_installed_version": "v0.8.1", "optiscaler_installed_version": "v0.7.7"})
    versions.write_text(json.dumps(data))


def build_home(base: Path, device: str) -> None:
    """Fictional games, saves (with a couple of snapshots) and Steam install for one device."""
    from home2play import library, save_sync, standalone, steam_paths, steam_vdf

    now = time.time()
    save_games = {name: now - hours * 3600 for name, hours in SAVES[device].items()}

    home = base
    lib_root = library.internal_library_root()
    library.ensure_library(lib_root, internal=True)
    games_dir = standalone.get_games_dir()
    prefixes_dir = standalone.get_prefixes_dir()
    steam_root = home / ".local" / "share" / "Steam"
    (steam_root / "userdata" / STEAM_UID / "config").mkdir(parents=True, exist_ok=True)
    (steam_root / "steamapps" / "compatdata").mkdir(parents=True, exist_ok=True)
    paths = steam_paths.resolve_steam_paths(steam_root)
    for name, gib, mode, _fav in GAMES:
        slug = name.replace(" ", "")
        gdir = games_dir / name
        exe = gdir / f"{slug}.exe"
        _sparse(exe, 48 * 1024 * 1024)
        _sparse(gdir / "Data" / "content.pak", int(gib * 1024**3))
        if mode == "standalone":
            prefix = prefixes_dir / slug
            (prefix / "drive_c").mkdir(parents=True, exist_ok=True)
            game = standalone.StandaloneGame(
                name=name, game_dir=gdir, exe_path=exe, prefix_dir=prefix, proton_name=PROTON,
                steam_appid=None, winedlloverrides="", launch_options="",
                launch_script=gdir / "launch.sh",
                desktop_file=home / ".local" / "share" / "applications" / f"{slug}.desktop",
                schema=2,
            )
            standalone._write_manifest(game)
            library.record_game(lib_root, game.uid, name, gdir)
        else:
            assert paths is not None
            appid = steam_vdf.add_or_update_shortcut(paths, name, exe, gdir)
            prefix = steam_root / "steamapps" / "compatdata" / str(appid) / "pfx"
            (prefix / "drive_c").mkdir(parents=True, exist_ok=True)
        if name in save_games:
            _save_files(prefix, name, DEVICES[device]["name"], save_games[name] - 86400)
            save_sync.snapshot_prefix_saves(prefix, name, "after-play", game_dir=gdir)
            _save_files(prefix, name, DEVICES[device]["name"] + " (later)", save_games[name])
            save_sync.snapshot_prefix_saves(prefix, name, "after-play", game_dir=gdir)
    _fake_runtimes(home)
    # A game waiting to be installed, for the Install tab.
    pending = home / "Downloads" / "Lumen Harbor"
    _sparse(pending / "Data" / "assets.pak", int(11.3 * 1024**3))
    exe = pending / "LumenHarbor.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + (0x8664).to_bytes(2, "little"))
    with open(exe, "r+b") as fh:
        fh.truncate(96 * 1024 * 1024)
        fh.seek(64 + 24 + 68)  # PE optional header: Subsystem = 2 (window program)
        fh.write((2).to_bytes(2, "little"))
    (pending / "UnityPlayer.dll").write_bytes(b"MZ")  # a recognized engine, so it is listed as a game
    (pending / "LumenHarbor_Data").mkdir(exist_ok=True)
    if device == "pc":
        _fake_heroic(home)
        _fake_leftovers(steam_root)


def _fake_leftovers(steam_root: Path) -> None:
    """Things Cleanup should offer: a prefix and shader cache from an uninstalled game, Steam logs."""
    rnd = random.Random(7)
    for rel, mib in (("steamapps/compatdata/1874320/pfx/drive_c/windows/temp/cache.bin", 38),
                     ("steamapps/shadercache/1874320/fozpipelinesv6/steamapp_pipeline_cache.foz", 22),
                     ("logs/content_log.txt", 3)):
        f = steam_root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(rnd.randbytes(mib * 1024 * 1024))
    (steam_root / "steamapps/compatdata/1874320/pfx/drive_c/users/steamuser/AppData/Roaming").mkdir(parents=True)


HEROIC_GAMES = [("Quillfeather Tales", "Quillfeather"), ("Riftwalker Saga", "Riftwalker")]


def _fake_heroic(home: Path) -> None:
    """Two Epic games installed with Heroic, for the Adopt games wizard."""
    root = home / ".config" / "heroic"
    installed = {}
    for title, app in HEROIC_GAMES:
        gdir = home / "Games" / "Heroic" / title
        _sparse(gdir / f"{app}.exe", 64 * 1024 * 1024)
        _sparse(gdir / "Content" / "data.pak", 9 * 1024**3)
        prefix = home / "Games" / "Heroic" / "Prefixes" / "default" / title
        (prefix / "drive_c").mkdir(parents=True, exist_ok=True)
        installed[app] = {"app_name": app, "title": title, "install_path": str(gdir),
                          "executable": f"{app}.exe", "platform": "Windows"}
        cfg = root / "GamesConfig" / f"{app}.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({app: {"winePrefix": str(prefix), "wineVersion": {"name": "Proton - Experimental"}}}))
    leg = root / "legendaryConfig" / "legendary" / "installed.json"
    leg.parent.mkdir(parents=True, exist_ok=True)
    leg.write_text(json.dumps(installed))


# --------------------------------------------------------------------------------------------
# Process setup (must run before home2play is imported)
# --------------------------------------------------------------------------------------------
def isolate(home: Path) -> None:
    os.environ["HOME"] = str(home)
    for var, rel in (("XDG_CONFIG_HOME", ".config"), ("XDG_DATA_HOME", ".local/share"),
                     ("XDG_CACHE_HOME", ".cache"), ("XDG_STATE_HOME", ".local/state")):
        os.environ[var] = str(home / rel)
    rt = home / ".run"
    rt.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.environ["XDG_RUNTIME_DIR"] = str(rt)
    os.environ["XDG_DATA_DIRS"] = str(home / ".sysdata")
    os.environ["XDG_CONFIG_DIRS"] = str(home / ".sysconfig")
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["HOME2PLAY_NO_UPDATE_CHECK"] = "1"
    os.environ["HOME2PLAY_NO_WELCOME"] = "1"
    os.environ["LANG"] = "C.UTF-8"
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "WAYLAND_DISPLAY", "GAMESCOPE_WAYLAND_DISPLAY",
                "SteamGamepadUI", "XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "XDG_SESSION_TYPE",
                "DESKTOP_SESSION", "STEAM_EXTRA_COMPAT_TOOLS_PATHS", "HOME2PLAY_STEAM_ROOT"):
        os.environ.pop(var, None)
    sys.path.insert(0, str(REPO / "src"))


def patch_world(home: Path, device: str) -> None:
    """Hide this machine: hardware, mounts, /proc, hostname, IPs, network."""
    from home2play import (
        hardware,
        lan_sync,
        modes,
        play_monitor,
        runtime_manager,
        scanner,
        steam_paths,
        ui_cards,
        ui_hardware,
    )

    gpu = hardware.Gpu(vendor=hardware.AMD, driver="amdgpu", pci="0000:04:00.0", name="AMD Radeon 780M",
                       integrated=True, primary=True, generation="RDNA3", vram_mb=4096)
    profile = hardware.HardwareProfile(cpu_vendor=hardware.AMD, cpu_model="AMD Ryzen 7 8840U",
                                       device="", gpus=(gpu,), session="wayland")
    for mod in (hardware, ui_hardware):
        mod.hardware = lambda: profile  # type: ignore[assignment]
        mod.mesa_version = lambda: None  # type: ignore[assignment]
    scanner._read_mountinfo = lambda: ""  # type: ignore[assignment]
    runtime_manager.ensure_umu_database = lambda *a, **k: None  # type: ignore[assignment]
    proc = home / ".proc"
    proc.mkdir(exist_ok=True)
    steam_paths._PROC_ROOT = proc  # type: ignore[attr-defined]
    play_monitor._PROC_ROOT = str(proc)  # type: ignore[attr-defined]
    ui_cards._PROC_ROOT = proc  # type: ignore[attr-defined]
    modes._OS_RELEASE = home / ".os-release"  # type: ignore[attr-defined]
    name = DEVICES[device]["name"]
    from home2play import save_sync_repo

    save_sync_repo.device_label = lambda: name  # type: ignore[assignment]
    socket.gethostname = lambda: name  # type: ignore[assignment]
    lan_sync.list_network_interfaces = lambda: [  # type: ignore[assignment]
        lan_sync.NetworkInterface(None, DEVICES[device]["ip"], None, None, False)
    ]
    # Both demo devices live here. Keep the pairing server off the physical network.
    from home2play.ui_dialogs import lan_sync_dialog

    lan_sync_dialog.list_network_interfaces = lan_sync.list_network_interfaces
    lan_sync_dialog.LanSyncServer = partial(lan_sync.LanSyncServer, bind_host="127.0.0.1")  # type: ignore[misc, assignment]

    import shutil

    real_which = shutil.which
    shutil.which = lambda cmd, *a, **k: (  # type: ignore[assignment]
        f"/usr/bin/{cmd}" if cmd in ("7z", "7zz", "innoextract") else real_which(cmd, *a, **k))

    class _ShownPath(type(Path())):  # type: ignore[misc]
        def is_file(self, *a, **k) -> bool:  # type: ignore[no-untyped-def, override]
            return True

    runtime_manager.find_system_umu_run = lambda: _ShownPath("~/.local/share/home2play/runtime/umu/umu-run")  # type: ignore[assignment]


def main_window():  # type: ignore[no-untyped-def]
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication

    from home2play import ui

    app = QApplication.instance() or QApplication(["home2play"])
    ini = Path(os.environ["HOME"]) / ".config" / "home2play" / "home2play.conf"
    ini.parent.mkdir(parents=True, exist_ok=True)
    if not ini.exists():
        ini.write_text("[General]\ntheme=dark\n")
    ui.QSettings = lambda *a, **k: QSettings(str(ini), QSettings.Format.IniFormat)  # type: ignore[assignment]
    win = ui.MainWindow(app)
    win.resize(1280, 800)
    win.show()
    ui._wait_for_workers(app, win, 30.0)
    pump(0.5)
    return app, win


def pump(seconds: float) -> None:
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()  # type: ignore[union-attr]
        time.sleep(0.02)


def wait_for(cond, timeout: float = 30.0, what: str = "") -> None:  # type: ignore[no-untyped-def]
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        pump(0.05)
        if cond():
            return
    raise TimeoutError(what or "condition")


def _tidy_paths(widget) -> list:  # type: ignore[no-untyped-def, type-arg]
    """Show the throwaway HOME as a plausible /home/<user>; returns callables that put it back."""
    from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit, QTableWidget

    fake = os.environ["HOME"]
    shown = "/home/deck" if "/deck/" in fake else "/home/alex"
    undo = []
    for cls in (QLineEdit, QLabel):
        for w in [widget, *widget.findChildren(cls)]:
            if isinstance(w, cls) and fake in w.text():
                text, blocked = w.text(), w.blockSignals(True)
                w.setText(text.replace(fake, shown))
                undo.append(lambda w=w, t=text, b=blocked: (w.setText(t), w.blockSignals(b)))
    for combo in widget.findChildren(QComboBox):
        for k in range(combo.count()):
            if fake in combo.itemText(k):
                text = combo.itemText(k)
                combo.setItemText(k, text.replace(fake, shown))
                undo.append(lambda c=combo, k=k, t=text: c.setItemText(k, t))
    from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItemIterator

    for tree in widget.findChildren(QTreeWidget):
        it = QTreeWidgetItemIterator(tree)
        while it.value() is not None:
            item = it.value()
            for c in range(tree.columnCount()):
                if fake in item.text(c):
                    text = item.text(c)
                    item.setText(c, text.replace(fake, shown))
                    undo.append(lambda i=item, c=c, t=text: i.setText(c, t))
            it += 1
    for table in widget.findChildren(QTableWidget):
        # Collect first: in a sorted table, renaming one item moves its row and the loop would skip one.
        items = [table.item(r, c) for r in range(table.rowCount()) for c in range(table.columnCount())]
        for item in items:
            if item is not None and fake in item.text():
                text = item.text()
                item.setText(text.replace(fake, shown))
                undo.append(lambda it=item, t=text: it.setText(t))
    return undo


def grab(widget, out: Path) -> None:  # type: ignore[no-untyped-def]
    if hasattr(widget, "status_label"):  # leftovers like "No games found on Steam" from earlier steps
        from home2play.i18n import tr

        widget.status_label.setText(tr("status.ready"))
    changed = _tidy_paths(widget)
    pump(0.3)
    out.parent.mkdir(parents=True, exist_ok=True)
    if not widget.grab().save(str(out)):
        raise OSError(f"Could not save {out.name}")
    for put_back in changed:  # the app reads some of these fields back
        put_back()
    print("saved", out, flush=True)


# --------------------------------------------------------------------------------------------
# Main-window screenshots
# --------------------------------------------------------------------------------------------
def paint_cover(name: str, out: Path) -> None:
    """A fictional 600x900 cover: gradient sky, layered hills, a sun and the title."""
    from PySide6.QtCore import QPointF, QRectF, Qt
    from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPainterPath

    hue = (sum(map(ord, name)) * 37) % 360
    img = QImage(600, 900, QImage.Format.Format_RGB32)
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    sky = QLinearGradient(0, 0, 0, 900)
    sky.setColorAt(0, QColor.fromHsl(hue, 140, 40))
    sky.setColorAt(1, QColor.fromHsl((hue + 40) % 360, 160, 120))
    p.fillRect(0, 0, 600, 900, sky)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor.fromHsl((hue + 20) % 360, 200, 200, 220))
    p.drawEllipse(QPointF(420, 330), 90, 90)
    for i, (base, amp) in enumerate(((620, 90), (700, 70), (780, 50))):
        path = QPainterPath(QPointF(0, 900))
        for x in range(0, 601, 50):
            path.lineTo(x, base - amp * (((x * (i + 3) + hue) % 160) / 160))
        path.lineTo(600, 900)
        p.setBrush(QColor.fromHsl(hue, 90, 20 + i * 12))
        p.drawPath(path)
    font = QFont()
    font.setPixelSize(64)
    font.setBold(True)
    p.setFont(font)
    p.setPen(QColor("#ffffff"))
    p.drawText(QRectF(40, 90, 520, 300), int(Qt.AlignmentFlag.AlignHCenter | Qt.TextFlag.TextWordWrap), name.upper())
    p.end()
    out.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(out))


def add_covers(win) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtCore import Qt

    from home2play.library_art import cover_file_id, covers_dir

    names = {e.appid_u32: e.app_name for e in win._steam_shortcuts}
    if win.paths is not None:
        for appid, name in names.items():
            paint_cover(name, win.paths.grid_dir / f"{appid}p.png")
    table = win.shortcuts_list
    for row in range(table.rowCount()):
        item = table.item(row, 0)
        key = str(item.data(Qt.ItemDataRole.UserRole + 1) or "")
        if key and item.text().removeprefix("★ ") not in names.values():
            paint_cover(item.text().removeprefix("★ "), covers_dir() / f"{cover_file_id(key)}p.png")


def select_row(win, name: str) -> None:  # type: ignore[no-untyped-def]
    table = win.shortcuts_list
    for row in range(table.rowCount()):
        if table.item(row, 0).text().removeprefix("★ ") == name:
            table.setCurrentCell(row, 0)
            return
    raise KeyError(name)


def shoot_main(out: Path) -> None:
    from home2play import ui, ui_library_grid

    app, win = main_window()
    ui_library_grid.set_view(win, "list")
    win._show_page(ui.PAGE_LIBRARY)
    wait_for(lambda: win._library_loaded, what="library")
    ui._wait_for_workers(app, win, 30.0)
    for name, *_rest, fav in GAMES:
        if fav:
            select_row(win, name)
            win._toggle_favorite()
    add_covers(win)
    select_row(win, "Neon Drift 2088")
    grab(win, out / "library_list.png")
    ui_library_grid.set_view(win, "grid")
    pump(1.5)
    grab(win, out / "library_grid.png")
    ui_library_grid.set_view(win, "list")
    for page, fname in ((ui.PAGE_INSTALL, "install_game.png"), (ui.PAGE_SAVES, "saves.png"),
                        (ui.PAGE_SETTINGS, "settings.png")):
        win._show_page(page)
        ui._wait_for_workers(app, win, 30.0)
        if page == ui.PAGE_INSTALL:
            win._set_install_stage("folder")  # the tab opens on the three cards; the guides show this step
            _select_named(win.games_list, "Lumen Harbor")
            ui._wait_for_workers(app, win, 30.0)
        pump(1.0)
        grab(win, out / fname)
    shoot_extras(app, win, out)


def _card(win, title: str):  # type: ignore[no-untyped-def]
    """The card whose section title reads `title` (section_card/_make_card put the label right in it)."""
    from PySide6.QtWidgets import QLabel

    for lbl in win.findChildren(QLabel):
        if lbl.text() == title:
            return lbl.parentWidget()
    raise KeyError(title)


def _shoot_dialog(open_fn, out: Path, size: tuple[int, int] | None = None, prepare=None) -> None:  # type: ignore[no-untyped-def]
    """Open a modal dialog and grab it from inside its exec() (some openers delete it right after)."""
    shot = {"done": False}

    def _hook(dlg) -> None:  # type: ignore[no-untyped-def]
        pump(1.5)
        if prepare is not None:
            prepare(dlg)
            pump(0.5)
        if size:
            dlg.resize(*size)
            pump(0.5)
        grab(dlg, out)
        shot["done"] = True
        dlg.reject()

    DIALOG_HOOKS["*"] = _hook
    open_fn()
    wait_for(lambda: shot["done"], 60, f"dialog for {out.name}")
    DIALOG_HOOKS.pop("*", None)
    pump(0.5)


def shoot_extras(app, win, out: Path) -> None:  # type: ignore[no-untyped-def]
    """Close-ups for the guides: install step 3, cleanup, Configure, Scan Folders, Adopt."""
    from home2play import ui
    from home2play.i18n import tr
    from home2play.ui_dialogs.configure_game_dialog import open_scan_folders_dialog

    _non_blocking_dialogs()
    win._show_page(ui.PAGE_INSTALL)
    win._set_install_stage("folder")
    _select_named(win.games_list, "Lumen Harbor")
    ui._wait_for_workers(app, win, 30.0)
    win.chk_keep_in_place.setChecked(False)  # the usual case: copy into the library
    pump(1.0)
    grab(_card(win, tr("install.run_title")), out / "install_step3.png")
    # Show the 0.49 sections too: a connected disk offered as a suggestion and one remembered decision.
    from unittest import mock

    from home2play.fsutil import folder_key

    tools = Path(os.environ["HOME"]) / "Downloads" / "Driver Tools"
    tools.mkdir(parents=True, exist_ok=True)
    win._set_scan_decision(folder_key(tools), "not_game", tools)
    disk = [Path("/run/media/alex/GAMES")]
    with mock.patch("home2play.ui_dialogs.configure_game_dialog.mounted_disks", return_value=disk):
        _shoot_dialog(lambda: open_scan_folders_dialog(win), out / "scan_folders.png")
    win._set_scan_decision(folder_key(tools), None)
    _shoot_dialog(win._open_adopt_wizard, out / "adopt_games.png", (1000, 560), _tick_all)
    win._show_page(ui.PAGE_SETTINGS)
    win.btn_maint_scan.click()
    ui._wait_for_workers(app, win, 60.0)
    pump(1.0)
    grab(_card(win, tr("settings.free_space_title")), out / "settings_cleanup.png")
    win._show_page(ui.PAGE_LIBRARY)
    select_row(win, "Ironbound Chronicles")
    pump(0.5)
    _shoot_dialog(win._open_configure_game_dialog, out / "configure_game.png", (820, 1060))


def _tick_all(dlg) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QTreeWidgetItemIterator

    it = QTreeWidgetItemIterator(dlg.tree)
    while it.value() is not None:
        if it.value().childCount() == 0:
            it.value().setCheckState(0, Qt.CheckState.Checked)
        it += 1


def _select_named(table, name: str) -> None:  # type: ignore[no-untyped-def]
    for row in range(table.rowCount()):
        if table.item(row, 0) is not None and table.item(row, 0).text() == name:
            table.setCurrentCell(row, 0)
            return
    raise KeyError(name)


# --------------------------------------------------------------------------------------------
# LAN pairing + sync walkthrough (two processes, one per device)
# --------------------------------------------------------------------------------------------
def _flag(name: str) -> Path:
    return Path(os.environ["SHOTS_SYNC_DIR"]) / name


def _wait_flag(name: str, timeout: float = 60.0) -> dict:  # type: ignore[type-arg]
    wait_for(lambda: _flag(name).exists(), timeout, f"flag {name}")
    return json.loads(_flag(name).read_text() or "{}")


def _set_flag(name: str, data: dict | None = None) -> None:  # type: ignore[type-arg]
    tmp = _flag(name + ".tmp")
    tmp.write_text(json.dumps(data or {}))
    tmp.replace(_flag(name))


DIALOG_HOOKS: dict = {}  # type: ignore[type-arg]  # window title -> callback(dialog) run inside exec()


def _non_blocking_dialogs() -> None:
    """QDialog.exec(): just show it, unless a hook wants to drive it inside a real event loop."""
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QDialog

    def _exec(self):  # type: ignore[no-untyped-def]
        hook = DIALOG_HOOKS.pop(self.windowTitle(), None) or DIALOG_HOOKS.pop("*", None)
        self.show()
        if hook is None:
            return 0
        loop = QEventLoop()
        self.finished.connect(loop.quit)
        QTimer.singleShot(0, lambda: hook(self))
        loop.exec()
        return self.result()

    QDialog.exec = _exec  # type: ignore[method-assign]


def _dialog(title: str):  # type: ignore[no-untyped-def]
    from PySide6.QtWidgets import QApplication, QDialog

    for w in QApplication.topLevelWidgets():
        if isinstance(w, QDialog) and w.isVisible() and w.windowTitle() == title:
            return w
    return None


def _button(parent, text: str):  # type: ignore[no-untyped-def]
    from PySide6.QtWidgets import QPushButton

    for b in parent.findChildren(QPushButton):
        if b.text() == text and b.isVisible():
            return b
    return None


def shoot_lan_host(out: Path) -> None:
    """Open pairing mode on the SteamOS device and confirm the displayed digits."""
    from PySide6.QtWidgets import QLabel

    from home2play import ui
    from home2play.i18n import tr
    from home2play.ui_dialogs import lan_sync_dialog

    # An ephemeral port keeps simultaneous runs and any real sharing window independent.
    lan_sync_dialog.DEFAULT_PORT = 0
    lan_sync_dialog.DISCOVERY_PORT = 0
    lan_sync_dialog.discover_peers = lambda **_kwargs: []  # type: ignore[assignment]
    _non_blocking_dialogs()
    app, win = main_window()
    win._show_page(ui.PAGE_SAVES)
    ui._wait_for_workers(app, win, 30.0)
    lan_sync_dialog.open_lan_sync_dialog(win)
    dlg = _dialog(tr("lan_sync.title"))

    def address() -> str:
        for label in dlg.findChildren(QLabel):
            for line in label.text().splitlines():
                if line.split(":")[0] == DEVICES["deck"]["ip"]:
                    return line
        return ""

    wait_for(lambda: bool(address()), 60, "host address")
    # With no saved devices pairing mode opens by itself; otherwise open it by hand.
    wait_for(
        lambda: _button(dlg, tr("lan_sync.btn_close_pair_mode")) is not None
        or _button(dlg, tr("lan_sync.btn_pair_mode")) is not None,
        30,
        "pairing mode button",
    )
    if (open_btn := _button(dlg, tr("lan_sync.btn_pair_mode"))) is not None:
        open_btn.click()
    wait_for(lambda: _button(dlg, tr("lan_sync.btn_close_pair_mode")) is not None, 30, "pairing mode")
    grab(dlg, out / "lan_step2_deck_code.png")
    _set_flag("host", {"address": address()})
    accept_text = tr("lan_sync.pair_accept")
    wait_for(lambda: _button(dlg, accept_text) is not None, 90, "host SAS")
    # Show the fictional PC as the source of the loopback pairing request.
    for label in dlg.findChildren(QLabel):
        if label.text() == tr("lan_sync.pair_source", ip="127.0.0.1"):
            label.setText(tr("lan_sync.pair_source", ip=DEVICES["pc"]["ip"]))
    grab(dlg, out / "lan_step4_deck_confirm.png")
    _set_flag("host_sas")
    _wait_flag("client_sas")
    review: dict = {"ok": False}  # type: ignore[type-arg]
    DIALOG_HOOKS[tr("save_sync.title")] = lambda d: (review.update(ok=True), d.reject())
    _button(dlg, accept_text).click()
    _wait_flag("client_done", 180)
    wait_for(lambda: review["ok"], 60, "deck review")
    pump(1.0)
    _set_flag("host_done")


def _review_and_sync(dlg, out: Path, done: dict) -> None:  # type: ignore[no-untyped-def, type-arg]
    from PySide6.QtWidgets import QMessageBox, QPushButton

    from home2play.i18n import tr

    dlg.resize(1000, 560)
    pump(4.0)
    # Keep focus off the folder field: _tidy_paths edits it, and losing focus afterwards would
    # count as an edit (editingFinished) and make the dialog re-plan in the middle of the sync.
    _button(dlg, tr("save_sync.btn_sync_now")).setFocus()
    pump(0.2)
    grab(dlg, out / "lan_step5_pc_review.png")
    conflicts = {"n": 0}

    def _pick_deck(box) -> None:  # type: ignore[no-untyped-def]
        pump(0.5)
        if conflicts["n"] == 0:
            grab(box, out / "lan_step6_pc_conflict.png")
        conflicts["n"] += 1
        print("conflict buttons:", [b.text() for b in box.findChildren(QPushButton)], flush=True)
        DIALOG_HOOKS[tr("save_sync.conflict_title")] = _pick_deck
        for b in box.findChildren(QPushButton):
            if "SteamOS" in b.text():
                b.click()
                return
        box.reject()

    DIALOG_HOOKS[tr("save_sync.conflict_title")] = _pick_deck
    finished = {"msg": ""}
    def _note(*a, **k):  # type: ignore[no-untyped-def]
        finished["msg"] = str(a[2])
        print("message box:", finished["msg"], flush=True)
        return QMessageBox.StandardButton.Ok

    from unittest.mock import patch

    from home2play.ui_cards import PlainMessageBox

    with (
        patch.object(PlainMessageBox, "information", _note),
        patch.object(PlainMessageBox, "warning", _note),
        patch.object(PlainMessageBox, "critical", _note),
    ):
        _button(dlg, tr("save_sync.btn_sync_now")).click()
        wait_for(lambda: bool(finished["msg"]), 90, "sync finished")
    if conflicts["n"] != 2 or finished["msg"] != tr("save_sync.done", pushed=0, pulled=3):
        print("Unexpected sync result", finished, flush=True)
        os._exit(1)
    pump(4.0)
    grab(dlg, out / "lan_step7_pc_done.png")
    done["ok"] = True
    dlg.reject()


def shoot_lan_client(out: Path) -> None:
    """Select the discovered Deck, pair, and sync its saves from the PC."""
    import http.client
    import http.server
    import types

    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QListWidget

    from home2play import lan_sync, ui
    from home2play.i18n import tr
    from home2play.ui_dialogs import lan_sync_dialog

    # Include the host's actual port when selecting the fictional address.
    lan_sync_dialog.DEFAULT_PORT = 0
    lan_sync_dialog.DISCOVERY_PORT = 0

    # The Deck "lives" at 192.168.0.31 in the screenshots; really it listens on 127.0.0.1.
    real_conn = http.client.HTTPSConnection

    def _loopback(host, *a, **k):  # type: ignore[no-untyped-def]
        return real_conn("127.0.0.1" if host.startswith("192.168.0.") else host, *a, **k)

    client_ns = types.SimpleNamespace(**vars(http.client))
    client_ns.HTTPSConnection = _loopback
    lan_sync.http = types.SimpleNamespace(client=client_ns, server=http.server)  # type: ignore[attr-defined]
    _non_blocking_dialogs()
    app, win = main_window()
    win._show_page(ui.PAGE_SAVES)
    ui._wait_for_workers(app, win, 30.0)
    pump(0.5)
    btn = win.btn_save_lan_sync
    btn.setFocus()
    win.statusBar().clearMessage() if hasattr(win, "statusBar") else None
    _scroll_into_view(win, btn)
    grab(win, out / "lan_step1_open.png")

    host = _wait_flag("host", 120)
    host_ip, host_port = lan_sync.parse_address(host["address"])
    lan_sync_dialog.discover_peers = lambda **_kwargs: [  # type: ignore[assignment]
        lan_sync.DiscoveredPeer(DEVICES["deck"]["name"], "a" * 32, host_ip, host_port),
    ]
    lan_sync_dialog.open_lan_sync_dialog(win)
    dlg = _dialog(tr("lan_sync.title"))
    peers = dlg.findChild(QListWidget, "lan_peers")
    discovered = dlg.findChild(QListWidget, "lan_discovered_peers")
    pair = _button(dlg, tr("lan_sync.btn_pair"))
    wait_for(lambda: pair.isEnabled() and discovered.count() > 0, 60, "client discovery")
    QTest.mouseClick(discovered.viewport(), Qt.MouseButton.LeftButton,
                     pos=discovered.visualItemRect(discovered.item(0)).center())
    pump(0.5)
    grab(dlg, out / "lan_step3_pc_connect.png")
    review: dict = {"ok": False}  # type: ignore[type-arg]
    DIALOG_HOOKS[tr("save_sync.title")] = lambda d: _review_and_sync(d, out, review)
    pair.click()
    accept_text = tr("lan_sync.pair_accept")
    wait_for(lambda: _button(dlg, accept_text) is not None, 90, "client SAS")
    grab(dlg, out / "lan_step4_pc_confirm.png")
    _set_flag("client_sas")
    _wait_flag("host_sas")
    _button(dlg, accept_text).click()
    wait_for(lambda: peers.currentItem() is not None and peers.currentItem().data(256), 60, "saved device")
    _button(dlg, tr("lan_sync.btn_connect")).click()
    wait_for(lambda: review["ok"], 180, "review dialog")
    _set_flag("client_done")
    _wait_flag("host_done", 60)


def _scroll_into_view(win, widget) -> None:  # type: ignore[no-untyped-def]
    from PySide6.QtWidgets import QScrollArea

    w = widget.parentWidget()
    while w is not None:
        if isinstance(w, QScrollArea):
            w.ensureWidgetVisible(widget, 50, 120)
            break
        w = w.parentWidget()
    pump(0.3)


def run_child(role: str, home: Path, out: Path) -> None:
    isolate(home)
    patch_world(home, role.split(":")[1] if ":" in role else "pc")
    if role.startswith("build:"):
        build_home(home, role.split(":")[1])
    elif role == "main":
        shoot_main(out)
    elif role == "lan-host:deck":
        shoot_lan_host(out)
    elif role == "lan-client:pc":
        shoot_lan_client(out)


def verify_pc_saves(home: Path) -> None:
    """A completion dialog can also report a failure. Check both slots against the selected device."""
    for game in SAVES["pc"].keys() | SAVES["deck"].keys():
        source = "deck" if game in SAVES["deck"] else "pc"
        rng = random.Random(f"{game}/{DEVICES[source]['name']} (later)")
        for slot in (1, 2):
            expected = rng.randbytes(rng.randint(600_000, 3_500_000))
            matches = list(home.glob(f"**/drive_c/users/steamuser/Documents/My Games/{game}/slot{slot}.sav"))
            if len(matches) != 1 or matches[0].read_bytes() != expected:
                raise RuntimeError(f"Unexpected save after sync for {game}, slot {slot} ({len(matches)} files)")


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else REPO / "docs" / "screenshots"
    out = out.resolve()
    if len(sys.argv) > 3 and sys.argv[2] == "--child":
        try:
            run_child(sys.argv[3], Path(sys.argv[4]), out)
        except BaseException:
            import traceback

            traceback.print_exc()
            os._exit(1)
        os._exit(0)
    me = [sys.executable, str(Path(__file__).resolve()), str(out), "--child"]
    with tempfile.TemporaryDirectory(prefix="home2play-shots-") as tmp:
        homes = {d: Path(tmp) / d / "home" for d in DEVICES}
        # Each step is its own process: module-level Path.home() constants must see the fake home.
        for dev, home in homes.items():
            subprocess.run([*me, f"build:{dev}", str(home)], check=True)
        subprocess.run([*me, "main", str(homes["pc"])], check=True)
        sync_dir = Path(tmp) / "flags"
        sync_dir.mkdir()
        env = {**os.environ, "SHOTS_SYNC_DIR": str(sync_dir)}
        host = subprocess.Popen([*me, "lan-host:deck", str(homes["deck"])], env=env)
        client = subprocess.Popen([*me, "lan-client:pc", str(homes["pc"])], env=env)
        try:
            rc = client.wait(timeout=600) or host.wait(timeout=60)
            if rc:
                return rc
        finally:
            for child in (host, client):
                if child.poll() is None:
                    child.kill()
                child.wait()
        verify_pc_saves(homes["pc"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
