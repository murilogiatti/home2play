"""Unit tests for safe archive inspection and extraction in home2play.extractor."""

from __future__ import annotations

import io
import shlex
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import pytest

from home2play import archive_extract, extractor
from home2play.extractor import _is_non_game_helper_exe
from home2play.i18n import tr


def _completed(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["cmd"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class TestExtractZipSafe(unittest.TestCase):
    """Tests for _extract_zip_safe limits."""

    def test_rejects_exceeding_max_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "many.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                for i in range(4):
                    zf.writestr(f"file_{i}.txt", b"a")

            dest = tmp_path / "out"
            dest.mkdir()
            with mock.patch.object(archive_extract, "_MAX_ARCHIVE_ENTRIES", 3):
                with self.assertRaisesRegex(RuntimeError, "entry count"):
                    extractor._extract_zip_safe(archive, dest)

    def test_rejects_exceeding_max_file_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "bigfile.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("big.bin", b"x" * 20)

            dest = tmp_path / "out"
            dest.mkdir()
            with (
                mock.patch.object(archive_extract, "_MAX_ARCHIVE_FILE_BYTES", 10),
                mock.patch.object(archive_extract, "_MAX_ARCHIVE_TOTAL_BYTES", 100),
            ):
                with self.assertRaisesRegex(RuntimeError, "exceeds maximum allowed size"):
                    extractor._extract_zip_safe(archive, dest)

    def test_rejects_exceeding_max_total_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "bigtotal.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("a.bin", b"x" * 8)
                zf.writestr("b.bin", b"y" * 8)

            dest = tmp_path / "out"
            dest.mkdir()
            with (
                mock.patch.object(archive_extract, "_MAX_ARCHIVE_FILE_BYTES", 10),
                mock.patch.object(archive_extract, "_MAX_ARCHIVE_TOTAL_BYTES", 12),
            ):
                with self.assertRaisesRegex(RuntimeError, "total uncompressed size"):
                    extractor._extract_zip_safe(archive, dest)


class TestExtractTarSafe(unittest.TestCase):
    """Tests for _extract_tar_safe streaming extraction."""

    def test_skips_symlinks_hardlinks_and_specials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "mixed.tar.gz"
            with tarfile.open(archive, "w:gz") as tf:
                reg = tarfile.TarInfo("Game/good.txt")
                payload = b"hello"
                reg.size = len(payload)
                tf.addfile(reg, io.BytesIO(payload))

                sym = tarfile.TarInfo("Game/sym_link")
                sym.type = tarfile.SYMTYPE
                sym.linkname = "good.txt"
                tf.addfile(sym)

                lnk = tarfile.TarInfo("Game/hard_link")
                lnk.type = tarfile.LNKTYPE
                lnk.linkname = "Game/good.txt"
                tf.addfile(lnk)

                fifo = tarfile.TarInfo("Game/special_fifo")
                fifo.type = tarfile.FIFOTYPE
                tf.addfile(fifo)

            dest = tmp_path / "out"
            dest.mkdir()
            extractor._extract_tar_safe(archive, dest)

            self.assertEqual((dest / "Game" / "good.txt").read_bytes(), b"hello")
            self.assertFalse((dest / "Game" / "sym_link").exists())
            self.assertFalse((dest / "Game" / "sym_link").is_symlink())
            self.assertFalse((dest / "Game" / "hard_link").exists())
            self.assertFalse((dest / "Game" / "special_fifo").exists())

    def test_rejects_traversal_and_absolute_paths(self) -> None:
        for bad_name in ("../escape.txt", "Game/../../escape.txt", "/abs/escape.txt"):
            with self.subTest(bad_name=bad_name), tempfile.TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                archive = tmp_path / "bad_path.tar"
                with tarfile.open(archive, "w") as tf:
                    info = tarfile.TarInfo(bad_name)
                    payload = b"evil"
                    info.size = len(payload)
                    tf.addfile(info, io.BytesIO(payload))

                dest = tmp_path / "out"
                dest.mkdir()
                with self.assertRaisesRegex(RuntimeError, "Unsafe archive member path"):
                    extractor._extract_tar_safe(archive, dest)

    def test_rejects_escape_resolved_outside_dest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "escape.tar"
            with tarfile.open(archive, "w") as tf:
                info = tarfile.TarInfo("Game/file.txt")
                payload = b"data"
                info.size = len(payload)
                tf.addfile(info, io.BytesIO(payload))

            dest = tmp_path / "out"
            dest.mkdir()
            outside = tmp_path / "outside"
            outside.mkdir()
            # Create a symlink inside dest so (dest_resolved / "Game/file.txt").resolve() escapes dest_resolved
            (dest / "Game").symlink_to(outside)

            with self.assertRaisesRegex(RuntimeError, "escapes destination"):
                extractor._extract_tar_safe(archive, dest)

    def test_rejects_exceeding_max_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "many.tar"
            with tarfile.open(archive, "w") as tf:
                for i in range(3):
                    info = tarfile.TarInfo(f"f{i}.txt")
                    info.size = 1
                    tf.addfile(info, io.BytesIO(b"a"))

            dest = tmp_path / "out"
            dest.mkdir()
            with mock.patch.object(archive_extract, "_MAX_ARCHIVE_ENTRIES", 2):
                with self.assertRaisesRegex(RuntimeError, "entry count"):
                    extractor._extract_tar_safe(archive, dest)

    def test_rejects_exceeding_max_total_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "big.tar"
            with tarfile.open(archive, "w") as tf:
                for i in range(2):
                    info = tarfile.TarInfo(f"f{i}.bin")
                    data = b"x" * 6
                    info.size = len(data)
                    tf.addfile(info, io.BytesIO(data))

            dest = tmp_path / "out"
            dest.mkdir()
            with mock.patch.object(archive_extract, "_MAX_ARCHIVE_TOTAL_BYTES", 10):
                with self.assertRaisesRegex(RuntimeError, "total uncompressed size"):
                    extractor._extract_tar_safe(archive, dest)


class TestExtractArchiveToDirStaging(unittest.TestCase):
    """Tests for extract_archive_to_dir staging cleanup on CLI failure or timeout."""

    def test_cli_failure_leaves_dest_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "game.7z"
            archive.write_bytes(b"7z-dummy")
            dest_dir = tmp_path / "dest"

            def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                out_arg = next(arg for arg in cmd if arg.startswith("-o"))
                stage_dir = Path(out_arg[2:])
                (stage_dir / "partial.bin").write_bytes(b"partial")
                (stage_dir / "evil_link").symlink_to("/etc/passwd")
                return _completed(stderr="Data error", returncode=2)

            with (
                mock.patch.object(archive_extract, "_find_7z_bin", return_value="7z"),
                mock.patch.object(archive_extract, "_precheck_7z_archive", return_value=0),
                mock.patch.object(extractor.subprocess, "run", side_effect=fake_run),
            ):
                with self.assertRaisesRegex(RuntimeError, "Failed to extract"):
                    extractor.extract_archive_to_dir(archive, dest_dir)

            self.assertEqual(list(dest_dir.iterdir()), [])
            self.assertEqual(list(tmp_path.glob(".deckinstall_stage_*")), [])

    def test_cli_timeout_leaves_dest_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            archive = tmp_path / "game.7z"
            archive.write_bytes(b"7z-dummy")
            dest_dir = tmp_path / "dest"

            def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                out_arg = next(arg for arg in cmd if arg.startswith("-o"))
                stage_dir = Path(out_arg[2:])
                (stage_dir / "partial.bin").write_bytes(b"partial")
                raise subprocess.TimeoutExpired(cmd=cmd, timeout=600)

            with (
                mock.patch.object(archive_extract, "_find_7z_bin", return_value="7z"),
                mock.patch.object(archive_extract, "_precheck_7z_archive", return_value=0),
                mock.patch.object(extractor.subprocess, "run", side_effect=fake_run),
            ):
                with self.assertRaisesRegex(RuntimeError, "timed out"):
                    extractor.extract_archive_to_dir(archive, dest_dir)

            self.assertEqual(list(dest_dir.iterdir()), [])
            self.assertEqual(list(tmp_path.glob(".deckinstall_stage_*")), [])


class TestPrecheckSizeAndEntryLimits(unittest.TestCase):
    """Tests for _MAX_ARCHIVE_ENTRIES, _MAX_ARCHIVE_FILE_BYTES, and _MAX_ARCHIVE_TOTAL_BYTES."""

    def test_7z_rejects_file_size_and_total_size(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.multiple(
                archive_extract,
                _MAX_ARCHIVE_ENTRIES=2,
                _MAX_ARCHIVE_FILE_BYTES=100,
                _MAX_ARCHIVE_TOTAL_BYTES=150,
            ),
        ):
            archive = Path(tmp) / "test.7z"
            archive.write_bytes(b"7z")

            listing = Path(tmp) / "fake-7z"
            for output, error in [
                ("----------\nPath = big.bin\nSize = 101\n", "maximum allowed size"),
                ("----------\nPath = a.bin\nSize = 80\nPath = b.bin\nSize = 80\n", "maximum allowed total"),
            ]:
                listing.write_text(f"#!/bin/sh\nprintf %s {shlex.quote(output)}\n")
                listing.chmod(0o755)
                with self.assertRaisesRegex(RuntimeError, error):
                    extractor._precheck_7z_archive(str(listing), archive)


@pytest.mark.parametrize(("limit", "maximum", "output"), [
    ("_MAX_ARCHIVE_ENTRIES", 20, 'echo "----------"\nfor i in $(seq 1 10000); do echo "Path = $i"; done\n'),
    ("_MAX_7Z_LINE_BYTES", 4096, "printf '%070000d' 0\n"),
    ("_MAX_7Z_LISTING_LINES", 20, "yes metadata | head -n 1000\n"),
    ("_MAX_7Z_LISTING_BYTES", 4096, "yes metadata | head -n 1000\n"),
])
def test_7z_precheck_stops_before_listing_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: str, maximum: int, output: str,
) -> None:
    monkeypatch.setattr(archive_extract, limit, maximum)
    archive = tmp_path / "test.7z"
    archive.write_bytes(b"7z")
    completed = tmp_path / "completed"
    listing = tmp_path / "fake-7z"
    listing.write_text("#!/bin/sh\n" + output + f"sleep 1\ntouch {shlex.quote(str(completed))}\n")
    listing.chmod(0o755)

    with pytest.raises(RuntimeError) as err:
        extractor._precheck_7z_archive(str(listing), archive)

    expected = (
        tr("archive.entry_limit") if limit == "_MAX_ARCHIVE_ENTRIES" else tr("archive.listing_limit", name=archive.name)
    )
    assert str(err.value) == expected
    assert not completed.exists()


def test_7z_precheck_includes_diagnostics_before_summary(tmp_path: Path) -> None:
    archive = tmp_path / "broken.7z"
    archive.write_bytes(b"7z")
    listing = tmp_path / "fake-7z"
    listing.write_text(
        "#!/bin/sh\n"
        "echo 'ERROR: Failed to open archive' >&2\n"
        "echo 'Can not open the file as archive' >&2\n"
        "echo 'Files: 0'\n"
        "exit 2\n"
    )
    listing.chmod(0o755)

    with pytest.raises(RuntimeError) as err:
        extractor._precheck_7z_archive(str(listing), archive)

    assert "ERROR: Failed to open archive" in str(err.value)
    assert "Can not open the file as archive" in str(err.value)
    assert "Files: 0" not in str(err.value)


class TestExtractorRegressions(unittest.TestCase):
    def test_is_non_game_helper_exe_filtering(self) -> None:
        self.assertTrue(_is_non_game_helper_exe(Path("unins000.exe")))
        self.assertTrue(_is_non_game_helper_exe(Path("vcredist_x64.exe")))
        self.assertTrue(_is_non_game_helper_exe(Path("dxsetup.exe")))
        self.assertFalse(_is_non_game_helper_exe(Path("Game.exe")))

    def test_extractor_zip_entry_limit_and_staging_cleanup(self) -> None:
        import zipfile

        from home2play import extractor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            zpath = root / "many.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("a.txt", "1")
                zf.writestr("b.txt", "2")
            dest = root / "out"
            with mock.patch.object(archive_extract, "_MAX_ARCHIVE_ENTRIES", 1):
                with self.assertRaises(RuntimeError):
                    extractor._extract_zip_safe(zpath, dest)


def test_unwrap_single_folder_propagates_walk_error_and_preserves_unmoved_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    final_dir = tmp_path / "Game"
    sub = final_dir / "Game" / "data"
    locked = sub / "locked"
    locked.mkdir(parents=True)
    (locked / "important.dat").write_bytes(b"keep-me")
    (final_dir / "data").mkdir(parents=True)

    real_walk = extractor.os.walk

    def failing_walk(top, *args, **kwargs):
        onerror = kwargs.get("onerror")
        if Path(top) == sub and onerror is not None:
            onerror(PermissionError(13, "Permission denied", str(locked)))
        yield from real_walk(top, *args, **kwargs)

    monkeypatch.setattr(extractor.os, "walk", failing_walk)
    with pytest.raises(PermissionError):
        extractor._unwrap_single_folder(final_dir / "Game", final_dir, unwrap=False)
    assert (locked / "important.dat").read_bytes() == b"keep-me"


def test_merge_staging_dir_propagates_walk_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    stage = tmp_path / "stage"
    dest = tmp_path / "dest"
    (stage / "sub").mkdir(parents=True)
    (stage / "sub" / "a.bin").write_bytes(b"abc")

    def failing_walk(top, *args, **kwargs):
        onerror = kwargs.get("onerror")
        if onerror is not None:
            onerror(PermissionError(13, "Permission denied", str(stage / "sub")))
        return iter(())

    monkeypatch.setattr(extractor.os, "walk", failing_walk)
    with pytest.raises(PermissionError):
        extractor._merge_staging_dir(stage, dest)
    assert (stage / "sub" / "a.bin").read_bytes() == b"abc"

