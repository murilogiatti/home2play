"""Exercise the actual packaging step with real ELF dependency metadata."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools/prune-appdir-qt.py"
OPTIONAL = {
    "libQt6Pdf.so.6": "QtPdf",
    "libQt6PrintSupport.so.6": "QtPrintSupport",
}
PLUGINS = {
    "libQt6Pdf.so.6": "imageformats/libqpdf.so",
    "libQt6PrintSupport.so.6": "printsupport/libcupsprintersupport.so",
}


@pytest.mark.parametrize("needed", (None, "libQt6Pdf.so.6", "libQt6PrintSupport.so.6"))
def test_appdir_keeps_only_qt_optional_libraries_needed_by_other_consumers(tmp_path: Path, needed: str | None) -> None:
    if not shutil.which("cc") or not shutil.which("readelf"):
        pytest.skip("Linux packaging tools unavailable")

    def build(source: str, dest: Path, *flags: str) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["cc", "-x", "c", "-", "-o", str(dest), *flags], input=source, text=True,
                       capture_output=True, check=True, timeout=15)

    base = tmp_path / "AppDir"
    plugin_root = base / "PySide6/qt-plugins"
    base.mkdir()
    for library in OPTIONAL:
        build("int h2p_qt_stub(void) { return 5; }", base / library, "-shared", "-fPIC", f"-Wl,-soname,{library}")
        build("extern int h2p_qt_stub(void); int plugin(void) { return h2p_qt_stub(); }",
              plugin_root / PLUGINS[library], "-shared", "-fPIC", "-L", str(base), f"-l:{library}")
    unrelated = plugin_root / "imageformats/libqjpeg.so"
    build("int other(void) { return 0; }", unrelated, "-shared", "-fPIC")
    if needed is None:
        build("int main(void) { return 0; }", base / "home2play")
    else:
        build("extern int h2p_qt_stub(void); int main(void) { return h2p_qt_stub() != 5; }",
              base / "home2play", "-L", str(base), f"-l:{needed}")

    subprocess.run([sys.executable, str(SCRIPT), str(base)], capture_output=True, check=True, timeout=15)
    for library in OPTIONAL:
        assert (base / library).is_file() == (library == needed)
        assert (plugin_root / PLUGINS[library]).is_file() == (library == needed)
    assert unrelated.is_file()
    assert (base / "home2play").is_file()
