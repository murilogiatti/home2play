"""Shared HTTP/TLS 1.3 transport primitives for LAN sync and LAN game transfer.

Pure network/TLS layer with no dependency on standalone, save_sync or lan_sync.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import select
import socket
import ssl
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .fsutil import _safe_chmod
from .i18n import tr
from .lan_transfer.protocol import (
    MAX_GAME_MANIFEST_BYTES,
    PERSIST_PART_MIN_BYTES,
    RETRY_BACKOFF_SECS,
    TRANSFER_CHUNK_BYTES,
    TRANSFER_CONNECT_TIMEOUT_SECS,
    TRANSFER_POLL_SLICE_SECS,
    TRANSFER_SOCKET_IDLE_SECS,
    GameTransferCancelled,
    GameTransferError,
    _part_path_for,
    _sleep_interruptible,
    _strict_content_length,
    _TransientTransferError,
)

# Below Linux's ephemeral range (32768-60999 by default), so an outgoing connection of another
# program never holds the port; if it is still taken, the server falls back to a free port.
DEFAULT_PORT = 28842
PROTO_VERSION = "home2play-sync-v4"
HEADER_DEADLINE_SECS = 30.0
TRANSFER_IDLE_SECS = 60.0
# Total upload deadline: fixed allowance plus the time at a slow-but-acceptable rate.
TRANSFER_BASE_SECS = 120.0
TRANSFER_MIN_BYTES_PER_SEC = 256 * 1024


def format_address(host: str, port: int) -> str:
    """The address to show and type: the default port is left out, so it is just the IP."""
    if port == DEFAULT_PORT:
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def client_ssl_context(identity: tuple[Path, Path, str] | None = None) -> ssl.SSLContext:
    """Build a TLS 1.3 client SSLContext (cert pinning is enforced after handshake)."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    if identity is not None:
        ctx.load_cert_chain(str(identity[0]), str(identity[1]))
    return ctx


def hash_prefix(
    fh: Any,
    length: int,
    cancelled: Callable[[], bool] | None = None,
    *,
    chunk_bytes: int = TRANSFER_CHUNK_BYTES,
) -> Any:
    """Compute SHA-256 of the first *length* bytes of an open binary file."""
    digest = hashlib.sha256()
    fh.seek(0)
    remaining = length
    while remaining > 0:
        if cancelled is not None and cancelled():
            raise GameTransferCancelled("Transfer cancelled")
        chunk = fh.read(min(remaining, chunk_bytes))
        if not chunk:
            raise GameTransferError("Partial file shorter than expected")
        digest.update(chunk)
        remaining -= len(chunk)
    return digest


class DeadlineReader:
    """Buffered reader wrapper enforcing a total monotonic deadline across slow reads."""

    def __init__(self, rfile: Any, sock: Any, *, io_timeout: float = 15.0) -> None:
        self._rfile = rfile
        self._sock = sock
        self._io_timeout = io_timeout
        self._deadline = time.monotonic() + HEADER_DEADLINE_SECS
        self._buf = bytearray()

    def set_deadline(self, deadline: float) -> None:
        self._deadline = deadline

    def set_timeout(self, seconds: float) -> None:
        self._io_timeout = seconds
        self.set_deadline(time.monotonic() + seconds)

    def set_transfer_timeout(self, length: int) -> None:
        self._deadline = time.monotonic() + TRANSFER_BASE_SECS + length / TRANSFER_MIN_BYTES_PER_SEC
        self._io_timeout = TRANSFER_IDLE_SECS

    def read1(self, size: int) -> bytes:
        if self._buf:
            chunk = bytes(self._buf[:size])
            del self._buf[:size]
            return chunk
        return self._fill_chunk(size)

    def set_idle_only(self, idle_seconds: float) -> None:
        self._io_timeout = idle_seconds
        self._deadline = float("inf")
        try:
            self._sock.settimeout(max(0.01, idle_seconds))
        except OSError:
            pass

    def _fill_chunk(self, need: int) -> bytes:
        if self._deadline == float("inf"):
            return bytes(self._rfile.read1(need))
        remaining = self._deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Request deadline exceeded")
        try:
            self._sock.settimeout(min(self._io_timeout, max(0.01, remaining)))
        except OSError:
            pass
        chunk: bytes = self._rfile.read1(need)
        if time.monotonic() > self._deadline:
            raise TimeoutError("Request deadline exceeded")
        return chunk

    def readline(self, limit: int = -1) -> bytes:
        while True:
            nl = self._buf.find(b"\n")
            if nl != -1:
                end = nl + 1 if limit < 0 else min(nl + 1, limit)
                out = bytes(self._buf[:end])
                del self._buf[:end]
                return out
            if limit >= 0 and len(self._buf) >= limit:
                out = bytes(self._buf[:limit])
                del self._buf[:limit]
                return out
            chunk = self._fill_chunk(4096)
            if not chunk:
                out = bytes(self._buf)
                self._buf.clear()
                return out
            self._buf.extend(chunk)

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        while size < 0 or len(self._buf) < size:
            need = 524288 if size < 0 else min(524288, size - len(self._buf))
            chunk = self._fill_chunk(need)
            if not chunk:
                break
            self._buf.extend(chunk)
        if size < 0:
            out = bytes(self._buf)
            self._buf.clear()
            return out
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def __getattr__(self, name: str) -> Any:
        return getattr(self._rfile, name)


class PinnedKeepAliveClient:
    """Persistent HTTPS (TLS 1.3 mTLS + cert pin) client with automatic reconnect."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        context: ssl.SSLContext,
        peer_id: str,
        expected_fp: str,
    ) -> None:
        self.host = host
        self.port = port
        self.context = context
        self.peer_id = peer_id
        self.expected_fp = expected_fp
        self._conn: http.client.HTTPSConnection | None = None

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except OSError:
                pass
            self._conn = None

    def _ensure_connected(self, timeout: float, *, connect_timeout: float | None = None) -> http.client.HTTPSConnection:
        if self._conn is not None and self._conn.sock is not None:
            self._conn.sock.settimeout(timeout)
            return self._conn
        self.close()
        conn = http.client.HTTPSConnection(
            self.host, self.port, context=self.context, timeout=connect_timeout or timeout,
        )
        try:
            conn.connect()
        except ConnectionRefusedError as exc:
            raise GameTransferError(
                tr("game_transfer.err_not_listening", address=format_address(self.host, self.port))
            ) from exc
        except OSError as exc:
            raise GameTransferError(
                tr("lan_sync.err.connect", host=self.host, port=self.port, detail=exc)
            ) from exc
        sock = conn.sock
        if sock is None:
            conn.close()
            raise GameTransferError(tr("lan_sync.err.tls_failed"))
        peer_der = sock.getpeercert(binary_form=True)
        if not peer_der:
            conn.close()
            raise GameTransferError(tr("lan_sync.err.no_peer_cert"))
        peer_fp = hashlib.sha256(peer_der).hexdigest()
        if not hmac.compare_digest(peer_fp, self.expected_fp):
            conn.close()
            raise GameTransferError(tr("lan_sync.err.tls_fp_mismatch"))
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        sock.settimeout(timeout)
        self._conn = conn
        return conn

    @staticmethod
    def _read_chunk_interruptible(
        resp: http.client.HTTPResponse,
        sock: Any,
        nbytes: int,
        cancelled: Callable[[], bool] | None,
    ) -> bytes:
        """Read up to *nbytes* in short socket slices so Cancel and silent Wi-Fi drops respond quickly."""
        if sock is not None:
            try:
                sock.settimeout(TRANSFER_POLL_SLICE_SECS)
            except OSError:
                pass
        deadline = time.monotonic() + TRANSFER_SOCKET_IDLE_SECS
        while True:
            if cancelled is not None and cancelled():
                raise GameTransferCancelled("Transfer cancelled")
            try:
                return resp.read(nbytes)
            except TimeoutError as exc:
                if cancelled is not None and cancelled():
                    raise GameTransferCancelled("Transfer cancelled") from exc
                if time.monotonic() >= deadline:
                    raise _TransientTransferError("Transfer timed out") from exc

    def json_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        cancelled: Callable[[], bool] | None = None,
        retry: bool = True,
    ) -> tuple[int, dict[str, Any]]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else b""
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            conn = self._ensure_connected(timeout, connect_timeout=min(timeout, TRANSFER_CONNECT_TIMEOUT_SECS))
            headers = {
                "X-home2play-Protocol": PROTO_VERSION,
                "X-Peer-Id": self.peer_id,
                "Connection": "keep-alive",
            }
            if payload is not None:
                headers["Content-Type"] = "application/json"
                headers["Content-Length"] = str(len(body))
            try:
                conn.request(method, path, body=body if payload is not None else None, headers=headers)
                if cancelled is not None and conn.sock is not None:
                    deadline = time.monotonic() + timeout
                    while True:
                        if cancelled():
                            self.close()
                            raise GameTransferCancelled("Transfer cancelled")
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            raise TimeoutError("Request timed out")
                        # Wait for server response bytes via select without calling getresponse() twice.
                        if getattr(conn.sock, "pending", lambda: 0)():
                            break
                        ready, _, _ = select.select([conn.sock], [], [], min(TRANSFER_POLL_SLICE_SECS, rem))
                        if ready:
                            break
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                resp = conn.getresponse()
                raw = resp.read(MAX_GAME_MANIFEST_BYTES)
                status = resp.status
                if resp.will_close:
                    self.close()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return status, parsed if isinstance(parsed, dict) else {}
            except GameTransferCancelled:
                raise
            except TimeoutError:
                self.close()
                raise
            except (http.client.HTTPException, OSError):
                self.close()
                if attempt >= attempts - 1:
                    raise
            except ValueError:
                self.close()
                return 500, {}
        raise GameTransferError("Connection failed")

    def put_file(
        self,
        path: str,
        file_path: Path,
        size: int,
        *,
        cancelled: Callable[[], bool] | None = None,
        offset: int = 0,
        on_chunk: Callable[[int], None] | None = None,
        on_retry: Callable[[], None] | None = None,
        file_obj: Any | None = None,
        digest_box: list[Any] | None = None,
        chunk_bytes: int = TRANSFER_CHUNK_BYTES,
    ) -> tuple[int, dict[str, Any]]:
        reported = 0
        digest_snap = digest_box[0].copy() if (digest_box is not None and digest_box[0] is not None) else None
        max_attempts = len(RETRY_BACKOFF_SECS) + 1
        for attempt in range(max_attempts):
            cur_digest = digest_snap.copy() if digest_snap is not None else None
            try:
                conn = self._ensure_connected(
                    TRANSFER_SOCKET_IDLE_SECS, connect_timeout=TRANSFER_CONNECT_TIMEOUT_SECS,
                )
                conn.putrequest("PUT", path)
                conn.putheader("X-home2play-Protocol", PROTO_VERSION)
                conn.putheader("X-Peer-Id", self.peer_id)
                conn.putheader("Content-Length", str(size))
                if offset:
                    conn.putheader("X-File-Offset", str(offset))
                conn.putheader("Connection", "keep-alive")
                conn.endheaders()
                if conn.sock is not None:
                    conn.sock.settimeout(TRANSFER_SOCKET_IDLE_SECS)
                remaining = size
                if file_obj is not None:
                    fh = file_obj
                    close_fh = False
                else:
                    fd = os.open(str(file_path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
                    fh = os.fdopen(fd, "rb")
                    close_fh = True
                try:
                    fh.seek(offset)
                    while remaining > 0:
                        if cancelled is not None and cancelled():
                            self.close()
                            raise GameTransferCancelled("Transfer cancelled")
                        chunk = fh.read(min(remaining, chunk_bytes))
                        if not chunk:
                            self.close()
                            raise GameTransferError("File shrank during transfer")
                        conn.send(chunk)
                        if cur_digest is not None:
                            cur_digest.update(chunk)
                        remaining -= len(chunk)
                        if on_chunk is not None and size - remaining > reported:
                            on_chunk(size - remaining - reported)
                            reported = size - remaining
                finally:
                    if close_fh:
                        fh.close()
                resp = conn.getresponse()
                raw = resp.read(65536)
                status = resp.status
                if resp.will_close:
                    self.close()
                if digest_box is not None and cur_digest is not None and status in (200, 201):
                    digest_box[0] = cur_digest
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return status, parsed if isinstance(parsed, dict) else {}
            except GameTransferCancelled:
                raise
            except (http.client.HTTPException, OSError, _TransientTransferError):
                self.close()
                if attempt >= max_attempts - 1:
                    raise
                if on_retry is not None:
                    on_retry()
                _sleep_interruptible(RETRY_BACKOFF_SECS[attempt], cancelled)
            except ValueError:
                self.close()
                return 500, {}
        raise GameTransferError("Upload failed")

    def get_file_to_path(
        self,
        path: str,
        dst: Path,
        expected_size: int,
        expected_sha256: str,
        mode: int,
        *,
        cancelled: Callable[[], bool] | None = None,
        on_chunk: Callable[[int], None] | None = None,
        on_remote_paused: Callable[[bool], None] | None = None,
        on_retry: Callable[[], None] | None = None,
        chunk_bytes: int = TRANSFER_CHUNK_BYTES,
    ) -> str:
        dst.parent.mkdir(parents=True, exist_ok=True)
        reported = 0
        max_attempts = len(RETRY_BACKOFF_SECS) + 1
        for attempt in range(max_attempts):
            tmp_path: Path | None = None
            out = None
            try:
                conn = self._ensure_connected(
                    TRANSFER_SOCKET_IDLE_SECS, connect_timeout=TRANSFER_CONNECT_TIMEOUT_SECS,
                )
                conn.request(
                    "GET",
                    path,
                    headers={
                        "X-home2play-Protocol": PROTO_VERSION,
                        "X-Peer-Id": self.peer_id,
                        "Connection": "keep-alive",
                    },
                )
                resp = conn.getresponse()
                if resp.status == 409:
                    resp.read(4096)
                    if resp.will_close:
                        self.close()
                    raise GameTransferCancelled("Transfer cancelled by peer")
                if resp.status != 200:
                    resp.read(4096)
                    if resp.will_close:
                        self.close()
                    raise GameTransferError(f"Download failed (HTTP {resp.status})")
                cl = _strict_content_length(resp.headers)
                if cl is None or cl != expected_size:
                    self.close()
                    raise GameTransferError("Unexpected file size from peer")
                if on_remote_paused is not None and resp.headers.get("X-Transfer-Paused") == "1":
                    on_remote_paused(True)
                fd, tmp_name = tempfile.mkstemp(prefix=".part-", suffix=".tmp", dir=dst.parent)
                tmp_path = Path(tmp_name)
                out = os.fdopen(fd, "wb")
                digest = hashlib.sha256()
                remaining = expected_size
                while remaining > 0:
                    chunk = self._read_chunk_interruptible(
                        resp, conn.sock, min(remaining, chunk_bytes), cancelled,
                    )
                    if not chunk:
                        self.close()
                        raise _TransientTransferError("Unexpected EOF during download")
                    out.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                    got = expected_size - remaining
                    if on_chunk is not None and got > reported:
                        on_chunk(got - reported)
                        reported = got
                out.flush()
                out.close()
                out = None
                if resp.will_close:
                    self.close()
                actual_sha = digest.hexdigest()
                if expected_sha256 and not hmac.compare_digest(actual_sha, expected_sha256):
                    raise GameTransferError("Downloaded file hash mismatch")
                _safe_chmod(tmp_path, mode)
                os.replace(tmp_path, dst)
                tmp_path = None
                return actual_sha
            except GameTransferCancelled:
                self.close()
                raise
            except (http.client.HTTPException, OSError, _TransientTransferError):
                self.close()
                if attempt >= max_attempts - 1:
                    raise
                if on_retry is not None:
                    on_retry()
                _sleep_interruptible(RETRY_BACKOFF_SECS[attempt], cancelled)
            finally:
                if out is not None:
                    out.close()
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)
        raise GameTransferError("Download failed")

    def get_file_blocks_to_path(
        self,
        path: str,
        dst: Path,
        expected_size: int,
        expected_sha256: str,
        mode: int,
        block_size: int,
        *,
        cancelled: Callable[[], bool] | None = None,
        on_chunk: Callable[[int], None] | None = None,
        on_resumed: Callable[[int], None] | None = None,
        before_block: Callable[[bool], None] | None = None,
        on_retry: Callable[[], None] | None = None,
        chunk_bytes: int = TRANSFER_CHUNK_BYTES,
        persist_part_min_bytes: int = PERSIST_PART_MIN_BYTES,
    ) -> tuple[str, bool]:
        """Download a large file in resumable/pausable blocks using X-File-Offset/X-Block-Length."""
        dst.parent.mkdir(parents=True, exist_ok=True)
        part_path = _part_path_for(dst)
        if part_path.is_symlink():
            part_path.unlink(missing_ok=True)
        start_offset = 0
        resumed = False
        if part_path.is_file():
            try:
                existing_sz = part_path.lstat().st_size
                aligned = (existing_sz // chunk_bytes) * chunk_bytes
                if persist_part_min_bytes <= aligned < expected_size:
                    start_offset = aligned
            except OSError:
                start_offset = 0
        out: Any = None
        if start_offset > 0:
            out = part_path.open("r+b")
            digest = hash_prefix(out, start_offset, cancelled=cancelled, chunk_bytes=chunk_bytes)
            out.seek(start_offset)
            out.truncate(start_offset)
            resumed = True
            if on_resumed is not None:
                on_resumed(start_offset)
        else:
            fd = os.open(
                str(part_path),
                os.O_CREAT | os.O_TRUNC | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
            out = os.fdopen(fd, "wb")
            digest = hashlib.sha256()

        tmp_path: Path | None = part_path
        discard_part = False
        max_attempts = len(RETRY_BACKOFF_SECS) + 1
        offset = start_offset
        try:
            remote_paused = False
            while offset < expected_size:
                if before_block is not None:
                    before_block(remote_paused)
                    remote_paused = False
                want = min(block_size, expected_size - offset)
                digest_snap = digest.copy()
                reported = 0
                for attempt in range(max_attempts):
                    try:
                        conn = self._ensure_connected(
                            TRANSFER_SOCKET_IDLE_SECS, connect_timeout=TRANSFER_CONNECT_TIMEOUT_SECS,
                        )
                        conn.request(
                            "GET",
                            path,
                            headers={
                                "X-home2play-Protocol": PROTO_VERSION,
                                "X-Peer-Id": self.peer_id,
                                "X-File-Offset": str(offset),
                                "X-Block-Length": str(want),
                                "Connection": "keep-alive",
                            },
                        )
                        resp = conn.getresponse()
                        if resp.status == 409:
                            resp.read(4096)
                            if resp.will_close:
                                self.close()
                            raise GameTransferCancelled("Transfer cancelled by peer")
                        if resp.status != 200:
                            resp.read(4096)
                            if resp.will_close:
                                self.close()
                            raise GameTransferError(f"Download failed (HTTP {resp.status})")
                        cl = _strict_content_length(resp.headers)
                        if cl is None or cl != want:
                            self.close()
                            raise GameTransferError("Unexpected block size from peer")
                        if resp.headers.get("X-Transfer-Paused") == "1":
                            remote_paused = True
                        out.seek(offset)
                        out.truncate(offset)
                        digest = digest_snap.copy()
                        remaining = want
                        while remaining > 0:
                            chunk = self._read_chunk_interruptible(
                                resp, conn.sock, min(remaining, chunk_bytes), cancelled,
                            )
                            if not chunk:
                                self.close()
                                raise _TransientTransferError("Unexpected EOF during block download")
                            out.write(chunk)
                            digest.update(chunk)
                            remaining -= len(chunk)
                            got = want - remaining
                            if on_chunk is not None and got > reported:
                                on_chunk(got - reported)
                                reported = got
                        if resp.will_close:
                            self.close()
                        break
                    except GameTransferCancelled:
                        self.close()
                        raise
                    except (http.client.HTTPException, OSError, _TransientTransferError):
                        self.close()
                        if attempt >= max_attempts - 1:
                            raise
                        if on_retry is not None:
                            on_retry()
                        _sleep_interruptible(RETRY_BACKOFF_SECS[attempt], cancelled)
                offset += want
            out.flush()
            out.close()
            out = None
            actual_sha = digest.hexdigest()
            if expected_sha256 and not hmac.compare_digest(actual_sha, expected_sha256):
                discard_part = True
                raise GameTransferError("Downloaded file hash mismatch")
            _safe_chmod(part_path, mode)
            os.replace(part_path, dst)
            tmp_path = None
            return actual_sha, resumed
        finally:
            written_pos = offset
            if out is not None:
                try:
                    out.flush()
                    written_pos = out.tell()
                except OSError:
                    pass
                out.close()
            if tmp_path is not None and (discard_part or written_pos < persist_part_min_bytes):
                tmp_path.unlink(missing_ok=True)
