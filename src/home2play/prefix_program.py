"""Local inputs and argument dispatch for installers run in a game prefix."""

from __future__ import annotations

from pathlib import Path, PureWindowsPath

from .i18n import tr

PROGRAM_EXTENSIONS = frozenset({".exe", ".msi", ".msp"})


def validate_prefix_file(path: Path) -> None:
    suffix = path.suffix.lower()
    if suffix in (".zip", ".7z", ".rar", ".gz"):
        raise ValueError(tr("run_exe.archive_extract"))
    if suffix in (".bin", ".cab"):
        raise ValueError(tr("run_exe.installer_part"))
    if suffix not in PROGRAM_EXTENSIONS:
        raise ValueError(tr("run_exe.invalid_local_file"))
    if not path.is_file():
        raise FileNotFoundError(tr("run_exe.file_missing"))


def prefix_program_args(path: Path) -> list[str]:
    """Keep a Windows Installer file separate from the program that opens it."""
    suffix = path.suffix.lower()
    if suffix in (".msi", ".msp"):
        windows_path = str(PureWindowsPath("Z:/", *path.resolve().parts[1:]))
        return ["msiexec", "/p" if suffix == ".msp" else "/i", windows_path]
    return [str(path)]
