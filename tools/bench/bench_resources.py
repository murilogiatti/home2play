"""Run with PYTHONPATH=src python tools/bench/bench_resources.py (also works against v0.56.0).

Synthetic, offscreen Linux benchmark. Report KiB from smaps_rollup and CPU as % of one core.
Generate inputs outside the measured process so they do not affect its high-water mark.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch


def measure() -> None:
    start = time.monotonic()
    from PySide6.QtCore import QEventLoop, Qt, QTimer
    from PySide6.QtWidgets import QApplication

    from home2play import play_monitor as pm
    from home2play import ui
    from home2play import ui_library_grid as grid

    app = QApplication([])
    win = ui.MainWindow(app, smoke=True)
    win.show()
    app.processEvents()
    print("startup_s", round(time.monotonic() - start, 3))

    def wait(ms: int) -> None:
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def memory(label: str, pid: str = "self") -> None:
        base = Path("/proc") / pid
        rows = (base / "smaps_rollup").read_text().splitlines()[1:]
        m = {line.split(":")[0]: int(line.split()[1]) for line in rows}
        peak = next(line for line in (base / "status").read_text().splitlines() if line.startswith("VmHWM"))
        print(
            label,
            m["Rss"],
            m["Pss"],
            m["Private_Clean"] + m["Private_Dirty"],
            m["Swap"],
            len(list((base / "task").iterdir())),
            peak,
        )

    def io() -> list[int]:
        return [int(line.split()[1]) for line in Path("/proc/self/io").read_text().splitlines()[2:6]]

    def sample(label: str) -> None:
        before = io()
        cpu, wall = time.process_time(), time.monotonic()
        wait(5100)
        percent = (time.process_time() - cpu) * 100 / (time.monotonic() - wall)
        print(
            label,
            round(percent, 3),
            "syscr/syscw/read_bytes/write_bytes",
            [b - a for a, b in zip(before, io(), strict=True)],
        )

    wait(400)
    print("stage rss pss uss swap threads peak")
    memory("empty")
    sample("idle")
    root = Path.home()
    start = time.monotonic()
    assert grid._load_scaled_image(root / "big.jpg")
    print("decode_s", round(time.monotonic() - start, 3))
    memory("jpeg")
    for i in range(320):
        os.link(root / "thumb.jpg", root / f"{i}.jpg")
    model = win.library_grid._grid_model
    with patch.object(grid, "cover_path", lambda kind, obj, paths, key: root / f"{key}.jpg"):
        for n in (8, 1000, 1000, 1000):
            start = time.monotonic()
            model.set_entries([grid._GridEntry(str(i), f"Test {i}", "", "steam", None) for i in range(n)], None)
            for i in range(min(n, 320)):
                model.data(model.index(i, 0), Qt.ItemDataRole.DecorationRole)
                if i % 16 == 15 or i == n - 1:
                    while model._pending:
                        if time.monotonic() - start > 60:
                            raise TimeoutError("cover queue")
                        app.processEvents()
                        time.sleep(0.001)
            assert all(model._resolved_cache_key.get(str(i)) for i in range(min(n, 320)))
            print("rows/time_s", n, round(time.monotonic() - start, 3))
            memory("grid")
    with patch.object(pm, "_in_own_scope", lambda cmd, env: cmd):
        win._play.launch("bench", "Test", ["/bin/sleep", "6"], watch=(str(root / "dummy"),))
    wait(200)
    memory("child", str(win._play._runs["bench"].proc.processId()))
    sample("play")
    memory("running")
    wait(1100)
    win.close()
    app.processEvents()

    # A separate monitor with a synthetic /proc for repeatable named-game polling.
    fake = root / "proc"
    for i in range(1, 501):
        folder = fake / str(i)
        folder.mkdir(parents=True)
        name = "game.exe" if i == 500 else "other"
        (folder / "stat").write_text(f"{i} ({name}) S 0 0 {i} 0")
        (folder / "cmdline").write_bytes(b"/fake/game/game.exe" if i == 500 else b"/bin/other")
        (folder / "environ").write_bytes(b"VAR=value\0" * 100)
    mon = pm.PlayMonitor(app)
    mon._runs["g"] = pm._Run("game", pm.RUNNING, 0, ("/fake/game",), proc=pm.QProcess(), exe_name="game.exe")
    with patch.object(pm, "_PROC_ROOT", str(fake)):
        for _ in range(3):
            cpu, reads = time.process_time(), io()[0]
            for _ in range(25):
                mon._tick()
                mon._proc_poll.result(timeout=5)
            print("cpu_ms/reads_per_tick", round((time.process_time() - cpu) * 40, 2), (io()[0] - reads) // 25)
    mon.release()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="di-bench-") as home:
        os.environ.update(HOME=home, QT_QPA_PLATFORM="offscreen", XDG_RUNTIME_DIR=home, HOME2PLAY_NO_UPDATE_CHECK="1")
        for key in ("CONFIG", "DATA", "STATE", "CACHE"):
            os.environ[f"XDG_{key}_HOME"] = str(Path(home) / key.lower())
        subprocess.run(
            [
                sys.executable,
                "-c",
                """
from PySide6.QtGui import QImage
from pathlib import Path
for name, w in [('big', 4000), ('thumb', 600)]:
    image = QImage(w, w * 3 // 2, QImage.Format.Format_RGB32)
    image.fill(0xffaabbcc)
    assert image.save(str(Path.home() / (name + '.jpg')))
""",
            ],
            check=True,
        )
        measure()
