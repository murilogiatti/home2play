"""Tests for home2play.cli."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def test_cli_version_does_not_import_pyside6() -> None:
    code = (
        "import sys\n"
        "from home2play import cli\n"
        "try:\n"
        "    cli.run(['--version'])\n"
        "except SystemExit as e:\n"
        "    assert e.code == 0\n"
        "assert 'PySide6' not in sys.modules, 'PySide6 should not be imported for --version'\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout


def test_cli_help_does_not_import_pyside6() -> None:
    for flag in ("--help", "-h"):
        code = (
            "import sys\n"
            "from home2play import cli\n"
            "try:\n"
            f"    cli.run([{flag!r}])\n"
            "except SystemExit as e:\n"
            "    assert e.code == 0\n"
            "assert 'PySide6' not in sys.modules, 'PySide6 should not be imported for --help'\n"
        )
        env = dict(os.environ)
        env.pop("DISPLAY", None)
        env.pop("WAYLAND_DISPLAY", None)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
        proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert "Usage: home2play" in proc.stdout
        assert "--doctor" in proc.stdout
        assert "--version" in proc.stdout


def test_cli_run_help_prints_usage() -> None:
    code = (
        "import sys\n"
        "from home2play import cli\n"
        "try:\n"
        "    cli.run(['run', '--help'])\n"
        "except SystemExit as e:\n"
        "    assert e.code == 0\n"
        "assert 'PySide6' not in sys.modules\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent / "src")
    proc = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert "Usage: home2play run <uid>" in proc.stdout
