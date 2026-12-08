"""Drop unused Qt PDF and printing components unless a bundled ELF consumer needs them."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path


def main(root: Path) -> None:
    groups = {
        "libQt6Pdf": {"PySide6/qt-plugins/imageformats/libqpdf.so", "libQt6Pdf.so.6"},
        "libQt6PrintSupport": {"PySide6/qt-plugins/printsupport/libcupsprintersupport.so", "libQt6PrintSupport.so.6"},
    }
    required: set[str] = set()
    needed = re.compile(r"\(NEEDED\).*\[(libQt6Pdf|libQt6PrintSupport)\.so(?:\.[^\]]+)?\]")
    if not root.is_dir() or not (root / "home2play").is_file():
        raise SystemExit("not a Home2Play AppDir")
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        with path.open("rb") as handle:
            if handle.read(4) != b"\x7fELF":
                continue
        dynamic = subprocess.check_output(["readelf", "-d", str(path)], text=True)
        for name in needed.findall(dynamic):
            if relative not in groups[name]:
                required.add(name)
                print(f"Keeping {name}; required by {relative}")
    for name, files in groups.items():
        if name in required:
            continue
        for relative in sorted(files):
            path = root / relative
            if path.is_file() or path.is_symlink():
                path.unlink()
                print(f"Removed unused {relative}")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
