"""The version lives only in VERSION and the package; texts and docs never repeat it."""

from __future__ import annotations

from pathlib import Path

from home2play import __version__

ROOT = Path(__file__).resolve().parent.parent


def test_package_version_matches_version_file() -> None:
    assert (ROOT / "VERSION").read_text(encoding="utf-8").strip() == __version__


def test_docs_and_app_texts_do_not_repeat_the_current_version() -> None:
    """Otherwise every release has to edit them (the app shows its version through {version})."""
    version = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
    files = [ROOT / "README.md", *(ROOT / "docs").glob("*.md"), *(ROOT / "src" / "home2play" / "locales").glob("*.json")]
    found = [str(f.relative_to(ROOT)) for f in files if version in f.read_text(encoding="utf-8")]
    assert not found, f"{version} written in {found}"
