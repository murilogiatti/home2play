"""Unit tests for home2play.runtime_manager (Phase 5)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import mock
from unittest.mock import MagicMock, Mock, patch

import pytest

from home2play import runtime_catalog, runtime_install, runtime_manager, ui_workers
from home2play import runtime_manager as rm
from home2play import runtime_uninstall as ru
from home2play.launcher_scan import ExternalLauncherGame
from home2play.runtime_manager import (
    get_umu_protonfix_status,
    is_win32_prefix,
    list_installed_compat_tools,
    lookup_umu_database,
    remove_compat_tool,
    resolve_game_prefix,
    run_exe_in_prefix,
    validate_proton_integrity,
)
from home2play.standalone import resolve_umu_game_id
from home2play.steam_paths import SteamPaths

# ---------------------------------------------------------------------------
# 1. _update_versions concurrent RMW under _versions_lock()
# ---------------------------------------------------------------------------


def test_update_versions_concurrent_rmw_no_clobber(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Multiple threads updating distinct keys in versions.json do not clobber each other."""
    versions_file = tmp_path / "runtime" / "versions.json"
    monkeypatch.setattr(runtime_catalog, "get_versions_file", lambda: versions_file)

    num_threads = 12
    barrier = threading.Barrier(num_threads)
    errors: list[BaseException] = []

    def worker(idx: int) -> None:
        try:
            barrier.wait(timeout=5)

            def mutator(data: dict) -> None:
                # Small delay widens the race window if locking is broken.
                time.sleep(0.002)
                data[f"key_{idx}"] = f"val_{idx}"

            rm._update_versions(mutator)
        except BaseException as exc:  # pragma: no cover - failure diagnostics
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    assert versions_file.is_file()
    final_data = json.loads(versions_file.read_text(encoding="utf-8"))
    for i in range(num_threads):
        assert final_data[f"key_{i}"] == f"val_{i}"


# ---------------------------------------------------------------------------
# 2. get_steamrt4_dir() respects XDG_DATA_HOME
# ---------------------------------------------------------------------------


def test_get_steamrt4_dir_respects_xdg_data_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """get_steamrt4_dir uses $XDG_DATA_HOME/umu/steamrt4 when set, falling back to ~/.local/share."""
    custom_xdg = tmp_path / "custom_xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(custom_xdg))
    assert rm.get_steamrt4_dir() == custom_xdg / "umu" / "steamrt4"

    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert rm.get_steamrt4_dir() == Path.home() / ".local" / "share" / "umu" / "steamrt4"


# ---------------------------------------------------------------------------
# 4. drain_stream_lines
# ---------------------------------------------------------------------------


def _make_fake_proc(poll_results: list[int | None], wait_rc: int = 0) -> MagicMock:
    """Build a mock Popen[bytes] with a fake stdout fileno/close and controllable poll()."""
    stdout = MagicMock()
    stdout.fileno.return_value = 42
    stdout.close.return_value = None

    proc = MagicMock()
    proc.stdout = stdout
    proc.pid = 12345
    poll_iter = iter(poll_results)
    last_poll = poll_results[-1] if poll_results else 0

    def _poll():
        try:
            return next(poll_iter)
        except StopIteration:
            return last_poll

    proc.poll.side_effect = _poll
    proc.wait.return_value = wait_rc
    return proc


def test_drain_stream_lines_handles_blocking_io_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """drain_stream_lines ignores BlockingIOError on os.read and continues draining."""
    proc = _make_fake_proc([None, None, 0], wait_rc=0)
    monkeypatch.setattr(rm.os, "set_blocking", lambda _fd, _flag: None)

    select_calls = 0

    def fake_select(_r, _w, _x, _timeout):
        nonlocal select_calls
        select_calls += 1
        return ([42], [], [])

    read_chunks: list[bytes | Exception] = [
        BlockingIOError("EAGAIN"),
        b"recovered line\n",
        b"",
    ]
    read_iter = iter(read_chunks)

    def fake_read(_fd: int, _n: int) -> bytes:
        item = next(read_iter)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(rm.select, "select", fake_select)
    monkeypatch.setattr(rm.os, "read", fake_read)

    lines: list[str] = []
    rc = rm.drain_stream_lines(proc, None, lines.append, "cancelled")

    assert rc == 0
    assert lines == ["recovered line"]
    assert select_calls >= 2
    proc.stdout.close.assert_called_once()


def test_drain_stream_lines_drains_fast_exiting_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """When proc.poll() is not None and select returns not-ready, remaining bytes are drained."""
    proc = _make_fake_proc([0], wait_rc=0)
    monkeypatch.setattr(rm.os, "set_blocking", lambda _fd, _flag: None)
    monkeypatch.setattr(rm.select, "select", lambda _r, _w, _x, _t: ([], [], []))

    read_chunks: list[bytes | Exception] = [
        b"fast line 1\nfast line 2\n",
        b"trailing partial",
        BlockingIOError("done"),
    ]
    read_iter = iter(read_chunks)

    def fake_read(_fd: int, _n: int) -> bytes:
        item = next(read_iter)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(rm.os, "read", fake_read)

    lines: list[str] = []
    rc = rm.drain_stream_lines(proc, None, lines.append, "cancelled")

    assert rc == 0
    assert lines == ["fast line 1", "fast line 2", "trailing partial"]


def test_drain_stream_lines_cr_progress_and_split_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    """drain_stream_lines emits \\r progress updates and decodes split multi-byte UTF-8 sequences."""
    proc = _make_fake_proc([None, None, None, 0], wait_rc=0)
    monkeypatch.setattr(rm.os, "set_blocking", lambda _fd, _flag: None)
    monkeypatch.setattr(rm.select, "select", lambda _r, _w, _x, _t: ([42], [], []))

    # "café 🚀" -> 'é' is b"\xc3\xa9", '🚀' is b"\xf0\x9f\x9a\x80"
    # Split mid-character across chunks and combine with \r progress updates.
    chunks = [
        b"10%\r50%\rcaf\xc3",
        b"\xa9 \xf0\x9f",
        b"\x9a\x80\r100%\n",
        b"",
    ]
    chunk_iter = iter(chunks)
    monkeypatch.setattr(rm.os, "read", lambda _fd, _n: next(chunk_iter))

    lines: list[str] = []
    rc = rm.drain_stream_lines(proc, None, lines.append, "cancelled")

    assert rc == 0
    assert lines == ["10%", "50%", "café 🚀", "100%"]
    assert all("\ufffd" not in line for line in lines)


# ---------------------------------------------------------------------------
# 5. resolve_game_prefix
# ---------------------------------------------------------------------------


def _make_steam_paths(tmp_path: Path) -> SteamPaths:
    steam_root = tmp_path / "Steam"
    userdata = steam_root / "userdata" / "12345"
    config_dir = userdata / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    return SteamPaths(
        steam_root=steam_root,
        user_id="12345",
        userdata_dir=userdata,
        shortcuts_vdf=config_dir / "shortcuts.vdf",
        grid_dir=config_dir / "grid",
        config_vdf=steam_root / "config" / "config.vdf",
        compatdata_dir=steam_root / "steamapps" / "compatdata",
    )


def test_resolve_game_prefix_steam_uses_shortcut_proton_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For 'steam', resolve_game_prefix uses get_shortcut_proton when configured."""
    paths = _make_steam_paths(tmp_path)
    configured_proton = paths.steam_root / "compatibilitytools.d" / "GE-Proton9-20"
    configured_proton.mkdir(parents=True)
    (configured_proton / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

    fallback_proton = paths.steam_root / "steamapps" / "common" / "Proton - Experimental"
    fallback_proton.mkdir(parents=True)
    (fallback_proton / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

    import home2play.steam_paths as sp
    from home2play import steam_compat

    monkeypatch.setattr(steam_compat, "get_shortcut_proton", lambda _cfg, _appid: "GE-Proton9-20")
    monkeypatch.setattr(runtime_catalog, "get_compat_tools_dir", lambda: paths.steam_root / "compatibilitytools.d")
    monkeypatch.setattr(sp, "find_proton_binary", lambda _root: fallback_proton / "proton")

    prefix_dir, proton_dir = rm.resolve_game_prefix("steam", SimpleNamespace(appid_u32=999999), paths)
    assert prefix_dir == paths.compatdata_dir / "999999" / "pfx"
    assert proton_dir == configured_proton


def test_resolve_game_prefix_steam_falls_back_to_find_proton_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For 'steam', resolve_game_prefix falls back to find_proton_binary when no shortcut proton is set."""
    paths = _make_steam_paths(tmp_path)
    fallback_proton = paths.steam_root / "steamapps" / "common" / "Proton 9.0"
    fallback_proton.mkdir(parents=True)
    (fallback_proton / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

    import home2play.steam_paths as sp
    from home2play import steam_compat

    monkeypatch.setattr(steam_compat, "get_shortcut_proton", lambda _cfg, _appid: None)
    monkeypatch.setattr(sp, "find_proton_binary", lambda _root: fallback_proton / "proton")

    prefix_dir, proton_dir = rm.resolve_game_prefix("steam", 888888, paths)
    assert prefix_dir == paths.compatdata_dir / "888888" / "pfx"
    assert proton_dir == fallback_proton


def test_resolve_game_prefix_standalone_searches_all_compat_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standalone prefix tools resolve an explicit Proton name across compatibility tool directories."""
    extra_compat = tmp_path / "extra_compat"
    custom_proton = extra_compat / "Custom-Proton-9"
    custom_proton.mkdir(parents=True)
    (custom_proton / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

    game_prefix = tmp_path / "prefixes" / "mygame"
    (game_prefix / "pfx").mkdir(parents=True)

    import home2play.steam_paths as sp

    monkeypatch.setenv("STEAM_EXTRA_COMPAT_TOOLS_PATHS", str(extra_compat))
    monkeypatch.setattr(runtime_catalog, "get_compat_tools_dir", lambda: tmp_path / "empty_compat")
    monkeypatch.setattr(sp, "find_steam_root", lambda: None)

    game = SimpleNamespace(prefix_dir=game_prefix, proton_name="Custom-Proton-9")
    resolved_prefix, resolved_proton = rm.resolve_game_prefix("standalone", game, None)

    assert resolved_prefix == game_prefix / "pfx"
    assert resolved_proton == custom_proton


# ---------------------------------------------------------------------------
# 6. _request_github_with_validated_redirects & _download_file
# ---------------------------------------------------------------------------


def _make_response(status_code: int, headers: dict[str, str] | None = None, content: bytes = b"") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.is_redirect = status_code in (301, 302, 303, 307, 308)
    resp.headers = headers or {}
    resp.iter_content.return_value = [content] if content else []
    resp.raise_for_status.return_value = None
    resp.__enter__.return_value = resp
    resp.__exit__.return_value = False
    return resp


@pytest.mark.parametrize(
    "bad_location",
    [
        "https://evil.example.com/payload.tar.gz",
        "http://github.com/owner/repo/releases/download/v1/payload.tar.gz",
    ],
)
def test_request_github_rejects_disallowed_redirects(
    bad_location: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_request_github_with_validated_redirects rejects non-GitHub or http:// redirect targets."""
    redir_resp = _make_response(302, {"Location": bad_location})
    monkeypatch.setattr(rm.requests, "get", lambda *_a, **_kw: redir_resp)

    with pytest.raises(ValueError, match="Disallowed URL"):
        rm._request_github_with_validated_redirects(
            "https://github.com/owner/repo/releases/latest/download/app.tar.gz",
            headers={"User-Agent": "DeckInstall"},
            timeout=10,
        )
    redir_resp.close.assert_called_once()


def test_request_github_allows_objects_githubusercontent_redirect(monkeypatch: pytest.MonkeyPatch) -> None:
    """_request_github_with_validated_redirects allows redirect to objects.githubusercontent.com."""
    calls: list[str] = []
    redir_resp = _make_response(
        302,
        {"Location": "https://objects.githubusercontent.com/github-production-release-asset/123?token=abc"},
    )
    ok_resp = _make_response(200, {"Content-Length": "4"}, b"data")

    def fake_get(url: str, **_kw):
        calls.append(url)
        return redir_resp if len(calls) == 1 else ok_resp

    monkeypatch.setattr(rm.requests, "get", fake_get)

    resp = rm._request_github_with_validated_redirects(
        "https://github.com/owner/repo/releases/download/v1/app.tar.gz",
        headers={"User-Agent": "DeckInstall"},
        timeout=10,
    )
    assert resp is ok_resp
    assert len(calls) == 2
    assert calls[1].startswith("https://objects.githubusercontent.com/")


def test_download_file_rejects_bad_redirect_and_allows_objects_cdn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_download_file rejects non-GitHub redirects and writes content on valid CDN redirects."""
    bad_redir = _make_response(302, {"Location": "https://attacker.invalid/file.tar"})
    monkeypatch.setattr(rm.requests, "get", lambda *_a, **_kw: bad_redir)

    bad_dest = tmp_path / "bad.tar"
    with pytest.raises(ValueError, match="Disallowed URL"):
        rm._download_file("https://github.com/owner/repo/releases/download/v1/bad.tar", bad_dest, "bad")
    assert not bad_dest.exists()

    good_redir = _make_response(302, {"Location": "https://objects.githubusercontent.com/asset/good.tar"})
    good_ok = _make_response(200, {"Content-Length": "11"}, b"hello world")
    seq = iter([good_redir, good_ok])
    monkeypatch.setattr(rm.requests, "get", lambda *_a, **_kw: next(seq))

    good_dest = tmp_path / "good.tar"
    rm._download_file("https://github.com/owner/repo/releases/download/v1/good.tar", good_dest, "good")
    assert good_dest.read_bytes() == b"hello world"


def _make_streaming_response(
    status_code: int,
    headers: dict[str, str] | None = None,
    chunks: list[bytes | Exception] | None = None,
) -> MagicMock:
    resp = _make_response(status_code, headers)

    def _iter(chunk_size: int = 65536):
        for item in chunks or []:
            if isinstance(item, Exception):
                raise item
            yield item

    resp.iter_content.side_effect = _iter
    if status_code >= 400:
        resp.raise_for_status.side_effect = rm.requests.HTTPError(f"HTTP {status_code}", response=resp)
    return resp


def test_download_file_resumes_with_206_after_mid_stream_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-stream drop retries with Range header and 206 resumes into an identical file."""
    payload = b"0123456789abcdef" * 100
    split = 600
    seen_headers: list[dict[str, str]] = []
    sleeps: list[float] = []
    progress: list[tuple[str, int]] = []

    resp1 = _make_streaming_response(
        200,
        {"Content-Length": str(len(payload))},
        [payload[:split], rm.requests.exceptions.ChunkedEncodingError("stream cut")],
    )
    resp2 = _make_streaming_response(
        206,
        {
            "Content-Range": f"bytes {split}-{len(payload) - 1}/{len(payload)}",
            "Content-Length": str(len(payload) - split),
        },
        [payload[split:]],
    )
    answers = iter([resp1, resp2])

    def fake_get(_url: str, *, headers: dict[str, str], **_kw):
        seen_headers.append(dict(headers))
        return next(answers)

    monkeypatch.setattr(rm.requests, "get", fake_get)
    monkeypatch.setattr(rm.time, "sleep", sleeps.append)

    dest = tmp_path / "umu-proton.tar.gz"
    rm._download_file(
        "https://github.com/owner/repo/releases/download/v1/umu.tar.gz",
        dest,
        "UMU-Proton",
        progress_cb=lambda msg, pct: progress.append((msg, pct)),
    )

    assert dest.read_bytes() == payload
    assert "Range" not in seen_headers[0]
    assert seen_headers[1]["Range"] == f"bytes={split}-"
    assert sleeps == [1.0]
    assert progress[0][1] == 0
    assert progress[-1][1] == 100


def test_download_file_restarts_from_zero_when_server_ignores_range_with_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When server responds 200 instead of 206 to a Range request, restart file from byte 0."""
    payload = b"ABCDEFGHIJ" * 50
    resp1 = _make_streaming_response(
        200,
        {"Content-Length": str(len(payload))},
        [payload[:120], rm.requests.ConnectionError("reset")],
    )
    resp2 = _make_streaming_response(
        200,
        {"Content-Length": str(len(payload))},
        [payload],
    )
    answers = iter([resp1, resp2])

    monkeypatch.setattr(rm.requests, "get", lambda *_a, **_kw: next(answers))
    monkeypatch.setattr(rm.time, "sleep", lambda _s: None)

    dest = tmp_path / "runtime.tar"
    rm._download_file("https://github.com/owner/repo/releases/download/v1/runtime.tar", dest, "runtime")
    assert dest.read_bytes() == payload


def test_download_file_propagates_error_after_three_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Three consecutive transient failures exhaust retries and propagate the error."""
    calls = 0
    sleeps: list[float] = []

    def fake_get(*_a, **_kw):
        nonlocal calls
        calls += 1
        raise rm.requests.ReadTimeout("timed out")

    monkeypatch.setattr(rm.requests, "get", fake_get)
    monkeypatch.setattr(rm.time, "sleep", sleeps.append)

    dest = tmp_path / "fail.tar"
    with pytest.raises(rm.requests.ReadTimeout):
        rm._download_file("https://github.com/owner/repo/releases/download/v1/fail.tar", dest, "fail")
    assert calls == 3
    assert sleeps == [1.0, 3.0]


def test_download_file_does_not_retry_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP 404 is not transient and fails on the first attempt without sleeping."""
    calls = 0
    sleeps: list[float] = []

    def fake_get(*_a, **_kw):
        nonlocal calls
        calls += 1
        return _make_streaming_response(404)

    monkeypatch.setattr(rm.requests, "get", fake_get)
    monkeypatch.setattr(rm.time, "sleep", sleeps.append)

    dest = tmp_path / "missing.tar"
    with pytest.raises(rm.requests.HTTPError):
        rm._download_file("https://github.com/owner/repo/releases/download/v1/missing.tar", dest, "missing")
    assert calls == 1
    assert sleeps == []


def test_download_file_restarts_on_incoherent_content_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Incoherent 206 Content-Range discards partial file and restarts from zero."""
    payload = b"XYZ" * 100
    seen_ranges: list[str | None] = []
    resp1 = _make_streaming_response(
        200,
        {"Content-Length": str(len(payload))},
        [payload[:50], rm.requests.ConnectionError("drop")],
    )
    bad_206 = _make_streaming_response(
        206,
        {"Content-Range": f"bytes 0-{len(payload) - 1}/{len(payload)}"},
        [payload],
    )
    resp3 = _make_streaming_response(
        200,
        {"Content-Length": str(len(payload))},
        [payload],
    )
    answers = iter([resp1, bad_206, resp3])

    def fake_get(_url: str, *, headers: dict[str, str], **_kw):
        seen_ranges.append(headers.get("Range"))
        return next(answers)

    monkeypatch.setattr(rm.requests, "get", fake_get)
    monkeypatch.setattr(rm.time, "sleep", lambda _s: None)

    dest = tmp_path / "incoherent.tar"
    rm._download_file("https://github.com/owner/repo/releases/download/v1/incoherent.tar", dest, "incoherent")
    assert dest.read_bytes() == payload
    assert seen_ranges == [None, "bytes=50-", None]


def test_download_file_enforces_max_bytes_across_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """max_bytes is enforced on the combined total of partial + resumed bytes."""
    resp1 = _make_streaming_response(
        200,
        {},
        [b"123456", rm.requests.ConnectionError("drop")],
    )
    resp2 = _make_streaming_response(
        206,
        {"Content-Range": "bytes 6-11/*"},
        [b"789012"],
    )
    answers = iter([resp1, resp2])

    monkeypatch.setattr(rm.requests, "get", lambda *_a, **_kw: next(answers))
    monkeypatch.setattr(rm.time, "sleep", lambda _s: None)

    dest = tmp_path / "toobig.tar"
    with pytest.raises(RuntimeError, match="maximum size limit"):
        rm._download_file(
            "https://github.com/owner/repo/releases/download/v1/toobig.tar",
            dest,
            "toobig",
            max_bytes=10,
        )


# ---------------------------------------------------------------------------
# 7. ensure_umu_run & ensure_optiscaler fail on digest/size mismatch before extracting
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mismatch_kind", ["digest", "size"])
def test_ensure_umu_run_fails_on_integrity_mismatch_before_extract(
    mismatch_kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ensure_umu_run raises RuntimeError on SHA-256 digest or size mismatch before calling _safe_extract_tar."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir(parents=True)
    monkeypatch.setattr(runtime_catalog, "get_runtime_dir", lambda: runtime_dir)
    monkeypatch.setattr(runtime_catalog, "get_umu_dir", lambda: runtime_dir / "umu")
    monkeypatch.setattr(runtime_catalog, "get_umu_run_path", lambda: runtime_dir / "umu" / "umu-run")

    payload = b"fake-umu-tar-payload"
    valid_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    asset = {
        "name": "umu-launcher-1.0-zipapp.tar",
        "browser_download_url": "https://github.com/Open-Wine-Components/umu-launcher/releases/download/1.0/umu-launcher-1.0-zipapp.tar",
        "size": len(payload) if mismatch_kind == "digest" else len(payload) + 100,
        "digest": ("sha256:" + "0" * 64) if mismatch_kind == "digest" else valid_digest,
    }
    monkeypatch.setattr(runtime_catalog, "_fetch_json", lambda _url: {"tag_name": "1.0", "assets": [asset]})
    monkeypatch.setattr(
        runtime_install,
        "_download_file",
        lambda _url, dest, _label, progress_cb=None: dest.write_bytes(payload),
    )

    extract_called = False

    def fail_if_extracted(*_args, **_kwargs):
        nonlocal extract_called
        extract_called = True
        raise AssertionError("_safe_extract_tar must not be called on integrity failure")

    monkeypatch.setattr(runtime_install, "_safe_extract_tar", fail_if_extracted)

    with pytest.raises(RuntimeError, match="mismatch"):
        rm.ensure_umu_run(force_update=True)
    assert extract_called is False


@pytest.mark.parametrize("mismatch_kind", ["digest", "size"])
def test_ensure_optiscaler_fails_on_integrity_mismatch_before_extract(
    mismatch_kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ensure_optiscaler raises RuntimeError on SHA-256 digest or size mismatch before extracting."""
    opti_dir = tmp_path / "runtime" / "optiscaler" / "current"
    monkeypatch.setattr(runtime_catalog, "get_optiscaler_dir", lambda: opti_dir)

    payload = b"fake-optiscaler-zip-payload"
    valid_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    asset = {
        "name": "OptiScaler_v0.7.zip",
        "browser_download_url": "https://github.com/optiscaler/OptiScaler/releases/download/v0.7/OptiScaler_v0.7.zip",
        "size": len(payload) if mismatch_kind == "digest" else len(payload) + 50,
        "digest": ("sha256:" + "f" * 64) if mismatch_kind == "digest" else valid_digest,
    }
    monkeypatch.setattr(runtime_catalog, "_fetch_json", lambda _url: {"tag_name": "v0.7", "assets": [asset]})
    monkeypatch.setattr(
        runtime_install,
        "_download_file",
        lambda _url, dest, _label, progress_cb=None: dest.write_bytes(payload),
    )

    import home2play.extractor as extractor

    extract_called = False

    def fail_if_extracted(*_args, **_kwargs):
        nonlocal extract_called
        extract_called = True
        raise AssertionError("extract_archive_to_dir must not be called on integrity failure")

    monkeypatch.setattr(extractor, "extract_archive_to_dir", fail_if_extracted)

    with pytest.raises(RuntimeError, match="mismatch"):
        rm.ensure_optiscaler(force_update=True)
    assert extract_called is False


# ---------------------------------------------------------------------------
# 8. fix_bwrap_userns
# ---------------------------------------------------------------------------


def test_fix_bwrap_userns_unconfirmed_does_not_invoke_pkexec(monkeypatch: pytest.MonkeyPatch) -> None:
    """fix_bwrap_userns(confirmed=False) returns (False, ...) without invoking pkexec."""
    run_mock = MagicMock()
    monkeypatch.setattr(rm.subprocess, "run", run_mock)

    ok, msg = rm.fix_bwrap_userns(confirmed=False)
    assert ok is False
    assert "confirmation" in msg.lower()
    run_mock.assert_not_called()


def test_fix_bwrap_userns_confirmed_omits_sysctl_userns_disable(monkeypatch: pytest.MonkeyPatch) -> None:
    """fix_bwrap_userns(confirmed=True) installs an AppArmor bwrap profile and never disables kernel userns restriction."""
    monkeypatch.setattr(rm.shutil, "which", lambda name: "/usr/bin/pkexec" if name == "pkexec" else None)

    monkeypatch.setattr(rm, "clean_child_env", lambda: {"LANG": "C"})
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs):
        assert _kwargs["env"] == {"LANG": "C"}
        captured_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(rm.subprocess, "run", fake_run)

    ok, msg = rm.fix_bwrap_userns(confirmed=True)
    assert ok is True
    assert msg == "OK"
    assert len(captured_cmds) == 1
    cmd = captured_cmds[0]
    assert cmd[:3] == ["/usr/bin/pkexec", "sh", "-c"]
    script = cmd[3]
    assert "/etc/apparmor.d/bwrap" in script
    assert "[ -L /etc/apparmor.d/bwrap ]" in script
    assert "apparmor_parser -p" in script
    assert "sysctl -w kernel.apparmor_restrict_unprivileged_userns=0" not in script


def test_reconcile_runtime_publish_restores_backup_after_mid_swap_crash(tmp_path: Path) -> None:
    from home2play import operations

    rt_parent = tmp_path / "rt"
    rt_parent.mkdir()
    target = rt_parent / "optiscaler"
    target.mkdir()
    (target / "dxgi.dll").write_bytes(b"old-runtime")
    backup_id = operations.path_identity(target)
    backup = rt_parent / ".optiscaler_old_abcd1234"
    os.replace(target, backup)

    staged = rt_parent / "staged"
    staged.mkdir()
    (staged / "dxgi.dll").write_bytes(b"new-runtime")
    staged_id = operations.path_identity(staged)

    jpath = operations.journal_dir("runtime_publish") / "mid-swap.json"
    operations.write_journal(jpath, {
        "type": "runtime_publish",
        "lock_name": "optiscaler",
        "target": str(target),
        "backup": str(backup),
        "backup_id": backup_id,
        "staged": str(staged),
        "staged_id": staged_id,
    }, "publishing")

    recovered, pending = operations.reconcile_operations()
    assert recovered == 1 and pending == []
    assert not jpath.exists()
    assert not backup.exists()
    assert (target / "dxgi.dll").read_bytes() == b"old-runtime"


def test_verify_release_asset_integrity_requires_checksum_when_flag_set(tmp_path: Path) -> None:
    """_verify_release_asset_integrity(..., require_checksum=True) raises RuntimeError without checksum."""
    downloaded = tmp_path / "asset.tar.gz"
    downloaded.write_bytes(b"payload")
    release: dict[str, object] = {"assets": []}
    asset: dict[str, object] = {"name": "asset.tar.gz", "size": len(b"payload")}

    with pytest.raises(RuntimeError, match="No checksum published"):
        rm._verify_release_asset_integrity(
            release,
            asset,
            downloaded,
            tmp_path,
            label="test-asset",
            require_checksum=True,
        )


def test_resolve_game_prefix_resolves_builtin_steam_proton(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resolve_game_prefix('steam', appid, paths) resolves built-in proton_10 to Proton 10.0."""
    from home2play import steam_compat, steam_paths

    steam_root = tmp_path / "Steam"
    lib_root = tmp_path / "ExternalLib"
    proton_dir = lib_root / "steamapps" / "common" / "Proton 10.0"
    proton_dir.mkdir(parents=True)
    (proton_dir / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

    compat_dir = steam_root / "steamapps" / "compatdata"
    compat_dir.mkdir(parents=True)
    config_vdf = steam_root / "config" / "config.vdf"
    config_vdf.parent.mkdir(parents=True)
    config_vdf.write_text("", encoding="utf-8")

    paths = SteamPaths(
        steam_root=steam_root,
        user_id="12345",
        userdata_dir=steam_root / "userdata" / "12345",
        shortcuts_vdf=steam_root / "userdata" / "12345" / "config" / "shortcuts.vdf",
        grid_dir=steam_root / "userdata" / "12345" / "config" / "grid",
        config_vdf=config_vdf,
        compatdata_dir=compat_dir,
    )

    monkeypatch.setattr(steam_compat, "get_shortcut_proton", lambda _cfg, _appid: "proton_10")
    monkeypatch.setattr(runtime_catalog, "_all_compat_tool_dirs", lambda _root=None: [])
    monkeypatch.setattr(steam_paths, "_list_steam_library_roots", lambda _root: [steam_root, lib_root])

    prefix_dir, resolved_proton = rm.resolve_game_prefix("steam", 999001, paths)
    assert prefix_dir == compat_dir / "999001" / "pfx"
    assert resolved_proton == proton_dir


def test_umu_cache_detects_replaced_inode_and_rejects_symlink(tmp_path: Path) -> None:
    db = tmp_path / "umu.csv"
    db.write_text("TITLE,UMU_ID\nGame,umu-1\n")
    index = runtime_manager._get_umu_db_index(db)
    assert index is not None and index.umu_ids == ("umu-1",)
    previous = db.stat()
    replacement = tmp_path / "new.csv"
    replacement.write_text("TITLE,UMU_ID\nGame,umu-2\n")
    os.utime(replacement, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    replacement.replace(db)

    updated = runtime_manager._get_umu_db_index(db)
    assert updated is not None and updated.umu_ids == ("umu-2",)
    db.rename(replacement)
    db.symlink_to(replacement)
    assert runtime_manager._get_umu_db_index(db) is None


def test_umu_run_requires_checksum(tmp_path: Path) -> None:
    f = tmp_path / "umu-run"
    f.write_bytes(b"x" * 10)
    with pytest.raises(RuntimeError, match="checksum"):
        runtime_manager._verify_release_asset_integrity(
            {"assets": []}, {"name": "umu-run", "size": 10}, f, tmp_path, label="umu-run", require_checksum=True,
        )


def test_manually_installed_umu_proton_is_preserved(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime_catalog, "get_compat_tools_dir", lambda: tmp_path)
    tool = tmp_path / "UMU-Proton-11.0-42-x86_64"
    tool.mkdir()
    user_file = tool / "my-settings"
    user_file.write_bytes(b"keep")
    monkeypatch.setattr(runtime_catalog, "list_umu_proton_dirs", lambda: [])
    monkeypatch.setattr(runtime_catalog, "_get_arch", lambda: "x86_64")
    monkeypatch.setattr(runtime_catalog, "_fetch_latest_umu_proton_release", lambda: {
        "tag_name": "UMU-Proton-11.0-42",
        "assets": [
            {"name": f"{tool.name}{suffix}", "browser_download_url": "https://github.com/test/test"}
            for suffix in (".tar.gz", ".sha512sum")
        ],
    })
    download = Mock()
    monkeypatch.setattr(runtime_install, "_download_file", download)
    with pytest.raises(ValueError, match="outside home2play"):
        runtime_manager.repair_managed_proton(tool)
    with pytest.raises(ValueError, match="was preserved"):
        runtime_manager.ensure_umu_proton()  # a broken copy someone else put there is never replaced
    assert user_file.read_bytes() == b"keep"
    download.assert_not_called()


@pytest.mark.parametrize("kind", ["standalone", "external"])
def test_empty_prefix_self_link_is_not_returned(kind: str, tmp_path: Path) -> None:
    (tmp_path / "pfx").symlink_to(".")
    path, _ = runtime_manager.resolve_game_prefix(kind, SimpleNamespace(prefix_dir=tmp_path), None)
    assert path == tmp_path


def test_runtime_lock_serializes_updates_for_the_same_package() -> None:
    started, another_entered, finish = Event(), Event(), Event()

    @runtime_manager._serialize_runtime("umu")
    def first() -> None:
        started.set()
        assert finish.wait(5)

    @runtime_manager._serialize_runtime("umu")
    def second() -> None:
        another_entered.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first_job = pool.submit(first)
        assert started.wait(5)
        second_job = pool.submit(second)
        try:
            assert not another_entered.wait(0.1)
        finally:
            finish.set()
        first_job.result(timeout=5)
        second_job.result(timeout=5)
    assert another_entered.is_set()


def test_stream_cancellation_stops_child_that_closed_stdout() -> None:
    proc = subprocess.Popen(
        [sys.executable, "-c", "import os, time; os.close(1); time.sleep(15)"],
        stdout=subprocess.PIPE, start_new_session=True,
    )
    polls = 0

    def cancel() -> bool:
        nonlocal polls
        polls += 1
        return polls >= 3

    try:
        with pytest.raises(RuntimeError, match="cancelled"):
            runtime_manager.drain_stream_lines(proc, cancel, lambda _: None, "cancelled")
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_steamrt4_readonly_check_and_nvidia_corporation_gpu_detection(tmp_path: Path) -> None:
    steamrt4_dir = tmp_path / "steamrt4"
    steamrt4_dir.mkdir()
    (steamrt4_dir / "mtree.txt.gz").write_bytes(b"partial")
    with mock.patch.object(runtime_catalog, "get_steamrt4_dir", return_value=steamrt4_dir):
        assert not runtime_manager.is_steamrt4_valid()
        assert steamrt4_dir.is_dir()  # read-only health check must not delete in-progress runtime

    fake_lspci = subprocess.CompletedProcess(
        ["lspci", "-nn"], 0,
        stdout="01:00.0 VGA compatible controller [0300]: NVIDIA Corporation GA107M [GeForce RTX 3050 Mobile] [10de:25a2]\n",
        stderr="",
    )
    with (
        mock.patch.object(Path, "glob", return_value=()),
        mock.patch("home2play.runtime_manager.subprocess.run", return_value=fake_lspci),
    ):
        prof = runtime_manager.detect_gpu_profile()
    assert prof.has_nvidia and not prof.has_amd and not prof.is_hybrid


class TestRuntimeNewFeatures(unittest.TestCase):
    # 1. umu-database.csv lookup, resolve_umu_game_id, get_umu_protonfix_status
    def test_umu_database_lookup_resolve_and_protonfix_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_csv = tmp_path / "umu-database.csv"
            db_csv.write_text(
                "TITLE,STORE,CODENAME,UMU_ID,COMMON_REDIST,NOTE\n"
                "Cyberpunk 2077,gog,cyberpunk2077,umu-1091500,vcrun2019,Works OOTB\n"
                "Cyberpunk 2077,egs,cyberpunk2077_egs,umu-1091500,,EGS build\n"
                "Hades II,steam,hades2,umu-1145350,,\n",
                encoding="utf-8",
            )

            hit = lookup_umu_database(game_title="Cyberpunk 2077", store="gog", db_path=db_csv)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit.umu_id, "umu-1091500")
            self.assertEqual(hit.store, "gog")
            self.assertEqual(hit.common_redist, "vcrun2019")
            self.assertEqual(hit.match_source, "title")

            exe_hit = lookup_umu_database(
                exe_path=tmp_path / "Games" / "Hades II" / "hades2.exe",
                db_path=db_csv,
            )
            self.assertIsNotNone(exe_hit)
            assert exe_hit is not None
            self.assertEqual(exe_hit.umu_id, "umu-1145350")
            self.assertEqual(exe_hit.match_source, "exe_stem")

            # resolve_umu_game_id prefers positive steam_appid, otherwise falls back to umu-database
            self.assertEqual(resolve_umu_game_id(1091500, store="steam", db_path=db_csv), ("umu-1091500", "steam"))
            self.assertEqual(
                resolve_umu_game_id(None, store="gog", game_title="Cyberpunk 2077", db_path=db_csv),
                ("umu-1091500", "gog"),
            )
            self.assertEqual(
                resolve_umu_game_id(None, game_title="Unknown Game", db_path=db_csv),
                ("umu-default", "none"),
            )

            status = get_umu_protonfix_status("umu-1091500", store="gog", db_path=db_csv)
            self.assertTrue(status["found"])
            self.assertTrue(status["has_protonfix"])
            self.assertEqual(status["umu_id"], "umu-1091500")
            self.assertEqual(status["common_redist"], "vcrun2019")
            self.assertTrue(status["db_cached"])

            missing_status = get_umu_protonfix_status("umu-default", db_path=db_csv)
            self.assertFalse(missing_status["found"])
            self.assertFalse(missing_status["has_protonfix"])

    # 2. validate_proton_integrity
    def test_validate_proton_integrity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            valid_dir = tmp_path / "GE-Proton9-10"
            (valid_dir / "files" / "bin").mkdir(parents=True)
            for rel in ("proton", "compatibilitytool.vdf", "toolmanifest.vdf", "files/bin/wine"):
                (valid_dir / rel).write_bytes(b"ok")

            ok_report = validate_proton_integrity(valid_dir)
            self.assertTrue(ok_report.valid)
            self.assertEqual(ok_report.missing_files, ())
            self.assertEqual(ok_report.broken_symlinks, ())
            self.assertIsNone(ok_report.error)

            # Empty file + broken symlink
            broken_dir = tmp_path / "GE-Proton-Broken"
            (broken_dir / "files" / "bin").mkdir(parents=True)
            (broken_dir / "proton").write_bytes(b"")  # empty
            (broken_dir / "compatibilitytool.vdf").write_bytes(b"ok")
            (broken_dir / "files" / "bin" / "wine").write_bytes(b"ok")
            (broken_dir / "files" / "bin" / "broken_tool").symlink_to(tmp_path / "does_not_exist")

            bad_report = validate_proton_integrity(broken_dir)
            self.assertFalse(bad_report.valid)
            self.assertIn("proton", bad_report.missing_files)
            self.assertIn("toolmanifest.vdf", bad_report.missing_files)
            self.assertIn("files/bin/broken_tool", bad_report.broken_symlinks)
            self.assertIsNotNone(bad_report.error)

            # Missing directory
            missing_report = validate_proton_integrity(tmp_path / "nonexistent")
            self.assertFalse(missing_report.valid)
            self.assertEqual(missing_report.error, "Proton directory does not exist.")


def test_winetricks_verb_regex_rejects_leading_dash() -> None:
    assert runtime_manager._WINETRICKS_VERB_RE.fullmatch("vcrun2022")
    assert runtime_manager._WINETRICKS_VERB_RE.fullmatch("d3dcompiler_47")
    assert not runtime_manager._WINETRICKS_VERB_RE.fullmatch("--self-update")
    assert not runtime_manager._WINETRICKS_VERB_RE.fullmatch("-k")


def test_bwrap_binary_path_ignores_user_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_bin = tmp_path / "bwrap"
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ.get('PATH', '')}")
    resolved = runtime_manager._bwrap_binary_path()
    assert resolved in ("/usr/bin/bwrap", "/bin/bwrap")
    assert str(tmp_path) not in resolved


def test_redirect_drops_authorization_on_cross_host(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_headers: list[dict[str, str]] = []

    class _Resp:
        def __init__(self, status: int, headers: dict[str, str]) -> None:
            self.status_code = status
            self.headers = headers
            self.is_redirect = status in (301, 302, 303, 307, 308)

        def close(self) -> None:
            pass

    calls = 0

    def fake_get(url: str, *, headers: dict[str, str], timeout: float, stream: bool, allow_redirects: bool):
        nonlocal calls
        calls += 1
        seen_headers.append(dict(headers))
        if calls == 1:
            return _Resp(302, {"Location": "https://objects.githubusercontent.com/file.bin"})
        return _Resp(200, {})

    monkeypatch.setattr(runtime_manager.requests, "get", fake_get)
    resp = runtime_manager._request_github_with_validated_redirects(
        "https://api.github.com/repos/a/b/releases/latest",
        headers={"Authorization": "Bearer topsecret", "User-Agent": "DeckInstall"},
        timeout=5,
    )
    assert resp.status_code == 200
    assert "Authorization" in seen_headers[0]
    assert "Authorization" not in seen_headers[1]


class RuntimeManagerV100Tests(unittest.TestCase):
    def test_list_installed_compat_tools_and_remove_guards(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            compat_dir = root / "compatibilitytools.d"
            tool_dir = compat_dir / "GE-Proton11-2"
            tool_dir.mkdir(parents=True)
            (tool_dir / "compatibilitytool.vdf").write_text(
                '"compatibilitytools"\n{\n  "compat_tools"\n  {\n    "GE-Proton11-2"\n    {\n      "display_name" "GE-Proton11-2"\n    }\n  }\n}\n',
                encoding="utf-8",
            )
            (tool_dir / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

            with (
                patch("home2play.runtime_catalog.get_compat_tools_dir", return_value=compat_dir),
                patch("home2play.runtime_catalog._iter_extra_compat_tool_dirs", return_value=[]),
                patch("home2play.steam_paths.find_steam_root", return_value=None),
            ):
                tools = list_installed_compat_tools()
                self.assertEqual(len(tools), 1)
                self.assertEqual(tools[0].folder_name, "GE-Proton11-2")
                self.assertEqual(tools[0].tool_id, "GE-Proton11-2")

            # Symlink guard
            link_path = compat_dir / "GE-Link"
            link_path.symlink_to(tool_dir)
            with self.assertRaises(ValueError):
                remove_compat_tool(link_path)

            # Outside compatibilitytools.d guard
            outside = root / "not_compat"
            outside.mkdir()
            with self.assertRaises(ValueError):
                remove_compat_tool(outside)

            # Valid removal
            with patch("home2play.runtime_catalog.get_compat_tools_dir", return_value=compat_dir):
                remove_compat_tool(tool_dir)
            self.assertFalse(tool_dir.exists())

    def test_resolve_game_prefix_external(self) -> None:
        with TemporaryDirectory() as tmp:
            pfx = Path(tmp) / "ext_pfx"
            (pfx / "pfx").mkdir(parents=True)
            ext = ExternalLauncherGame(
                source="lutris",
                name="Ext",
                exe_path=Path(tmp) / "game.exe",
                game_dir=Path(tmp),
                prefix_dir=pfx,
                runner="wine",
            )
            resolved_pfx, _ = resolve_game_prefix("external", ext, paths=None)
            self.assertEqual(resolved_pfx, pfx / "pfx")


def _home_p4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    h = tmp_path / "home"
    h.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(h))
    monkeypatch.setenv("XDG_DATA_HOME", str(h / ".local" / "share"))
    return h


def test_system_mangohud_and_symlinked_uninstall_mangohud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_sys = tmp_path / "sysdata"
    layer_dir = real_sys / "vulkan" / "implicit_layer.d"
    layer_dir.mkdir(parents=True)
    lib64 = tmp_path / "usr" / "lib64" / "mangohud"
    lib64.mkdir(parents=True)
    (lib64 / "libMangoHud.so").write_bytes(b"ELF")
    (layer_dir / "MangoHud.json").write_text(
        json.dumps({"layer": {"library_path": str(tmp_path / "usr" / "$LIB" / "mangohud" / "libMangoHud.so")}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("XDG_DATA_DIRS", str(real_sys))
    assert rm.system_mangohud_installed() is True

    # Symlinked XDG_DATA_HOME still recognizes and removes DeckInstall's MangoHud layers cleanly.
    real_data = tmp_path / "real_data"
    link_data = tmp_path / "link_data"
    real_data.mkdir()
    link_data.symlink_to(real_data)
    monkeypatch.setenv("XDG_DATA_HOME", str(link_data))

    mh_dir = rm.get_mangohud_dir()
    (mh_dir / "lib64").mkdir(parents=True)
    (mh_dir / "lib64" / "libMangoHud.so").write_bytes(b"ELF")
    user_layers = rm.get_user_vulkan_layer_dir()
    user_layers.mkdir(parents=True)
    (user_layers / "MangoHud.x86_64.json").write_text(
        json.dumps({"layer": {"library_path": str(mh_dir / "lib64" / "libMangoHud.so")}}),
        encoding="utf-8",
    )
    (user_layers / "MangoHud.x86.json").write_text(
        json.dumps({"layer": {"library_path": "/usr/lib32/libMangoHud.so"}}),
        encoding="utf-8",
    )
    assert rm.uninstall_mangohud() is True
    assert not (user_layers / "MangoHud.x86_64.json").exists()
    assert (user_layers / "MangoHud.x86.json").exists()


def test_non_ge_compat_tool_managed_and_orphan_mangohud_in_runtime_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_p4(tmp_path, monkeypatch)
    installed_dir = rm.get_compat_tools_dir() / "Proton-CachyOS-10"  # one DeckInstall installed earlier
    installed_dir.mkdir(parents=True)
    (installed_dir / "proton").write_text("#!/bin/sh\n", encoding="utf-8")
    (installed_dir / ".deckinstall-managed").write_text("Proton-CachyOS-10\n", encoding="utf-8")
    assert (installed_dir / ".deckinstall-managed").is_file()
    assert rm.is_managed_compat_tool(installed_dir)

    # Also add an orphan MangoHud layer pointing at DeckInstall's MangoHud dir even after dir deletion.
    mh_dir = rm.get_mangohud_dir()
    user_layers = rm.get_user_vulkan_layer_dir()
    user_layers.mkdir(parents=True, exist_ok=True)
    (user_layers / "MangoHud.x86_64.json").write_text(
        json.dumps({"layer": {"library_path": str(mh_dir / "lib64" / "libMangoHud.so")}}),
        encoding="utf-8",
    )

    items = {i.name: i for i in ru.list_runtimes(None)}
    assert "Proton-CachyOS-10" in items
    assert "MangoHud" in items
    removed, errors = ru.uninstall([items["Proton-CachyOS-10"], items["MangoHud"]])
    assert sorted(removed) == ["MangoHud", "Proton-CachyOS-10"] and errors == []
    assert not installed_dir.exists()
    assert not (user_layers / "MangoHud.x86_64.json").exists()


def test_run_exe_in_prefix_worker_fails_on_nonzero_and_steam_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_p4(tmp_path, monkeypatch)
    pfx = tmp_path / "pfx"
    exe = tmp_path / "setup.exe"
    exe.write_bytes(b"MZ" + b"\x00" * 58 + (64).to_bytes(4, "little") + b"PE\x00\x00" + b"\x64\x86" + b"\x00" * 40)

    steam_root = tmp_path / "steam"
    proton_dir = steam_root / "steamapps" / "common" / "Proton - Experimental"
    proton_dir.mkdir(parents=True)
    (proton_dir / "proton").write_text("#!/bin/sh\n", encoding="utf-8")

    # Missing umu-run with allow_download=False raises cleanly without downloading.
    with (
        mock.patch("home2play.steam_paths.find_steam_root", return_value=steam_root),
        pytest.raises(RuntimeError, match="umu-run"),
    ):
        rm.run_exe_in_prefix(exe, pfx, allow_download=False)

    # With umu-run present and no UMU-Proton, falls back to official Steam Proton dir.
    umu_dir = rm.get_umu_dir()
    umu_dir.mkdir(parents=True)
    (umu_dir / "umu-run").write_text("#!/bin/sh\n", encoding="utf-8")
    with (
        mock.patch("home2play.steam_paths.find_steam_root", return_value=steam_root),
        mock.patch.object(rm.subprocess, "Popen") as m_sub,
        mock.patch.object(rm, "drain_stream_lines", return_value=2),
    ):
        rc = rm.run_exe_in_prefix(exe, pfx, allow_download=False)
    assert rc == 2
    assert m_sub.call_args.kwargs["env"]["PROTONPATH"] == str(proton_dir)

    # Worker emits failed on nonzero rc.
    failures: list[str] = []
    w = ui_workers.RunExeInPrefixWorker(pfx, exe, proton_dir=proton_dir)
    w.failed.connect(failures.append)
    with mock.patch.object(ui_workers, "run_exe_in_prefix", return_value=3):
        w.run()
    assert failures and "3" in failures[0]


def _make_dummy_pe(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal MZ/PE header so detect_exe_kind recognizes a Windows PE executable
    data = bytearray(0x100)
    data[0:2] = b"MZ"
    data[0x3C:0x40] = (0x80).to_bytes(4, "little")
    data[0x80:0x84] = b"PE\x00\x00"
    data[0x84:0x86] = (0x8664).to_bytes(2, "little")
    path.write_bytes(bytes(data))


class TestRuntimeRegressions(unittest.TestCase):
    def test_is_win32_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            win32_pfx = root / "win32_pfx"
            win32_pfx.mkdir()
            (win32_pfx / "system.reg").write_text(
                "WINE REGISTRY Version 2\n#arch=win32\n",
                encoding="utf-8",
            )

            win64_pfx = root / "win64_pfx"
            win64_pfx.mkdir()
            (win64_pfx / "system.reg").write_text(
                "WINE REGISTRY Version 2\n#arch=win64\n",
                encoding="utf-8",
            )

            missing_pfx = root / "missing_pfx"
            missing_pfx.mkdir()

            self.assertTrue(is_win32_prefix(win32_pfx))
            self.assertFalse(is_win32_prefix(win64_pfx))
            self.assertFalse(is_win32_prefix(missing_pfx))

    def test_run_exe_in_prefix_invokes_umu_and_popen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            game_dir = root / "game"
            game_dir.mkdir()
            exe_path = game_dir / "config.exe"
            _make_dummy_pe(exe_path)
            prefix_dir = root / "pfx"
            proton_dir = root / "GE-Proton10-25"
            proton_dir.mkdir()
            fake_umu = Path("/usr/bin/umu-run")
            with (
                mock.patch("home2play.runtime_install.ensure_umu_run", return_value=fake_umu) as mock_umu,
                mock.patch.object(rm.subprocess, "Popen") as mock_run,
                mock.patch.object(rm, "drain_stream_lines", return_value=42) as drain,
            ):
                rc = run_exe_in_prefix(
                    exe_path=exe_path,
                    prefix_dir=prefix_dir,
                    proton_path=proton_dir,
                    game_id="umu-1234",
                    wait=True,
                )

            self.assertEqual(rc, 42)
            self.assertTrue(prefix_dir.is_dir())
            mock_umu.assert_called_once_with()
            mock_run.assert_called_once()
            call_args, call_kwargs = mock_run.call_args
            self.assertEqual(call_args[0], [str(fake_umu), str(exe_path)])
            self.assertEqual(call_kwargs["cwd"], str(game_dir))
            self.assertTrue(call_kwargs["start_new_session"])
            self.assertEqual(call_kwargs["stdin"], subprocess.DEVNULL)
            self.assertIs(drain.call_args.args[0], mock_run.return_value)
            self.assertEqual(call_kwargs["env"]["WINEPREFIX"], str(prefix_dir))
            self.assertEqual(call_kwargs["env"]["PROTONPATH"], str(proton_dir))
            self.assertEqual(call_kwargs["env"]["GAMEID"], "umu-1234")


@pytest.mark.parametrize("cancel", [True, False])
def test_run_exe_in_prefix_stops_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel: bool,
) -> None:
    umu = tmp_path / "umu-run"
    umu.write_text("#!/bin/sh\nsleep 2 &\nprintf '%s' \"$!\" > child.pid\nwait\n")
    umu.chmod(0o755)
    monkeypatch.setattr(runtime_install, "ensure_umu_run", lambda: umu)
    child_pid = tmp_path / "child.pid"

    def child_started() -> bool:
        return child_pid.is_file() and bool(child_pid.read_text())

    with pytest.raises(RuntimeError, match="canceled" if cancel else "inactivity timeout"):
        rm.run_exe_in_prefix(
            tmp_path / "setup.exe", tmp_path / "pfx", tmp_path / "proton",
            cancel_flag=child_started if cancel else None,
            idle_timeout=None if cancel else 0.5,
        )

    child_stat = Path("/proc") / child_pid.read_text() / "stat"
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        try:
            if child_stat.read_text().split(") ", 1)[1].split()[0] == "Z":
                break
        except FileNotFoundError:
            break
        time.sleep(0.01)
    else:
        pytest.fail("The executable's child is still running")


def test_run_exe_in_prefix_output_resets_idle_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    umu = tmp_path / "umu-run"
    umu.write_text("#!/bin/sh\nfor i in 1 2 3 4 5; do printf .; sleep 0.2; done\nexit 7\n")
    umu.chmod(0o755)
    monkeypatch.setattr(runtime_install, "ensure_umu_run", lambda: umu)

    with caplog.at_level("DEBUG"):
        assert rm.run_exe_in_prefix(
            tmp_path / "setup.exe", tmp_path / "pfx", tmp_path / "proton", idle_timeout=0.75,
        ) == 7
    assert "....." in caplog.messages


def test_github_cache_write_prunes_old_and_excess_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    cache = rm.github_cache_dir()
    cache.mkdir(parents=True)
    now = time.time()
    expired = rm._github_cache_file("https://api.github.com/repos/test/expired")
    expired.touch()
    old_time = now - 31 * 24 * 60 * 60
    os.utime(expired, (old_time, old_time))
    url = "https://api.github.com/repos/test/new"

    rm._write_github_cache(url, '"etag"', {})
    assert not expired.exists()

    files = []
    for i in range(205):
        path = rm._github_cache_file(f"https://api.github.com/repos/test/{i}")
        path.write_text("{}")
        future = now + 600 + i
        os.utime(path, (future, future))
        files.append(path)
    unrelated = cache / "notes.txt"
    unrelated.touch()

    rm._write_github_cache(url, '"etag"', {"tag_name": "new"})

    assert set(cache.glob("*.json")) == {*files[-199:], rm._github_cache_file(url)}
    assert unrelated.exists()
    assert rm._read_github_cache(url) == {"url": url, "etag": '"etag"', "body": {"tag_name": "new"}}


def test_github_cache_revalidation_refreshes_mtime_without_rewriting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    url = "https://api.github.com/repos/test/keep"
    body = {"tag_name": "cached"}
    rm._write_github_cache(url, '"same"', body)
    target = rm._github_cache_file(url)
    old_time = time.time() - 31 * 24 * 60 * 60
    os.utime(target, (old_time, old_time))
    original = target.stat()
    request = mock.MagicMock()
    request.return_value.__enter__.return_value.status_code = 304
    monkeypatch.setattr(runtime_catalog, "_request_github_with_validated_redirects", request)

    assert rm._fetch_json(url) == body
    assert request.call_args.kwargs["headers"]["If-None-Match"] == '"same"'
    refreshed = target.stat()
    assert refreshed.st_mtime > original.st_mtime
    assert refreshed.st_ino == original.st_ino
    rm._write_github_cache("https://api.github.com/repos/test/other", '"new"', {})
    assert target.exists()


def test_network_probe_bounds_stalled_dns_in_a_daemon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    release = threading.Event()
    daemon: list[bool] = []

    def stalled(*_args, **_kwargs):
        daemon.append(threading.current_thread().daemon)
        release.wait(5)
        raise OSError("DNS unavailable")

    monkeypatch.setattr(runtime_catalog.socket, "create_connection", stalled)
    started = time.monotonic()
    try:
        assert not rm.is_network_available(timeout=8)
        assert time.monotonic() - started < 2.5
        assert daemon == [True]
    finally:
        release.set()


@pytest.mark.parametrize("proxy_variable", ["HTTPS_PROXY", "https_proxy"])
def test_network_probe_lets_configured_https_proxy_handle_download(monkeypatch, proxy_variable: str) -> None:
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("https_proxy", raising=False)
    monkeypatch.setenv(proxy_variable, "http://proxy.invalid:3128")
    connect = Mock(side_effect=AssertionError("direct TCP probe should be skipped"))
    monkeypatch.setattr(runtime_catalog.socket, "create_connection", connect)
    assert rm.is_network_available()
    connect.assert_not_called()


def test_download_file_retries_a_server_error_then_succeeds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []
    answers = iter([
        _make_streaming_response(503, {}),
        _make_streaming_response(200, {"Content-Length": "5"}, [b"hello"]),
    ])
    monkeypatch.setattr(rm.requests, "get", lambda *_a, **_kw: next(answers))
    monkeypatch.setattr(rm.time, "sleep", sleeps.append)
    dest = tmp_path / "x.tar"
    rm._download_file("https://github.com/owner/repo/releases/download/v1/x.tar", dest, "x")
    assert dest.read_bytes() == b"hello"
    assert sleeps == [1.0]
