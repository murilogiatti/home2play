"""On-demand LAN save revision exchange over pinned TLS 1.3."""

from __future__ import annotations

import errno
import hashlib
import hmac
import http.client
import http.server
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import zipfile
import zlib
from collections import deque
from collections.abc import Callable, Collection, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from . import save_sync_repo
from .app_paths import config_dir
from .fsutil import FileIdentity, file_identity, file_lock, open_regular_fd
from .i18n import tr

if TYPE_CHECKING:
    from .save_sync import SyncGameTarget

# Below Linux's ephemeral range (32768-60999 by default), so an outgoing connection of another
# program never holds the port; if it is still taken, the server falls back to a free port.
DEFAULT_PORT = 28842
DISCOVERY_PORT = 28842
_DISCOVERY_MAX_BYTES = 256
# Receive a whole UDP datagram so oversize packets can be rejected on every platform.
_DISCOVERY_RECV_BYTES = 65535
_DISCOVERY_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
_DISCOVERY_QUERIES_PER_SECOND = 64
_DISCOVERY_RESPONSES_PER_SECOND = 16
TRUSTED_PEERS_VERSION = 2
PROTO_VERSION = "home2play-sync-v4"
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
PEER_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")
CERT_FP_RE = re.compile(r"^[a-f0-9]{64}$")
PAIR_ID_RE = re.compile(r"[a-f0-9]{32}")
PAIR_TIMEOUT_SECS = 120.0
MANIFEST_TIMEOUT_S = 300.0  # the other device copies its current saves before answering
PAIR_REVEAL_SECS = 15.0
PAIR_POLL_SECS = 1.0
MAX_PAIR_BODY_BYTES = 4096
MAX_ZIP_ENTRIES = save_sync_repo._DEFAULT_MAX_ENTRIES
MAX_ZIP_UNCOMPRESSED_BYTES = save_sync_repo._DEFAULT_MAX_TOTAL_BYTES
MAX_ZIP_FILE_BYTES = save_sync_repo._DEFAULT_MAX_FILE_BYTES
# Allow for two copies of archive paths, ZIP64 headers, and deflate overhead.
MAX_ZIP_DIRECTORY_BYTES = save_sync_repo.MAX_ZIP_DIRECTORY_BYTES
MAX_REV_BYTES = MAX_ZIP_UNCOMPRESSED_BYTES + 2 * MAX_ZIP_DIRECTORY_BYTES
TRANSFER_CHUNK_BYTES = 1024 * 1024
TLS_RECORD_BYTES = 16 * 1024
TRANSFER_IDLE_SECS = 60.0
# Total upload deadline: fixed allowance plus the time at a slow-but-acceptable rate.
TRANSFER_BASE_SECS = 120.0
TRANSFER_MIN_BYTES_PER_SEC = 256 * 1024
MAX_GAME_NAMES = 5000
MAX_GAME_NAME_CHARS = 200
REVISION_CACHE_ENTRIES = 512
NAME_CACHE_ENTRIES = MAX_GAME_NAMES
# Hashing before GET headers and validating after PUT can take minutes on removable media.
REVISION_WORK_BYTES_PER_SEC = 2 * 1024 * 1024
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_COMPLETE_BYTES = 256 * 1024
MAX_COMPLETE_FAILURES = 200
PULL_QUOTA_WINDOW_SECS = 6 * 60 * 60
ORPHAN_TEMP_AGE_SECS = 24 * 60 * 60
LAN_TEMP_RE = re.compile(r"\.(?:lan-[a-z0-9_]{8}|[A-Za-z0-9._-]{1,128}\.[a-f0-9]{8})\.tmp")
MAX_CONCURRENT_CONNS = 16
MAX_ANON_CONNS = 4  # connections without a trusted client certificate, after the handshake
# Handshakes in flight. As many as the old overall cap, so a crowd of unpaired clients needs as
# many addresses as before to stall new handshakes; afterwards they can only fill MAX_ANON_CONNS.
MAX_HANDSHAKES = MAX_CONCURRENT_CONNS
MAX_CONNS_PER_IP = 4
MAX_TRUSTED_CONNS_PER_IP = 8
MAX_PREAUTH_CONNS = 8
HEADER_DEADLINE_SECS = 30.0
MIN_FREE_DISK_BYTES = 1 * 1024 * 1024 * 1024  # 1 GiB minimum free space after PUT
MAX_PEER_SESSION_BYTES = 8 * 1024 * 1024 * 1024
_TRUSTED_PEERS_FILENAME = "lan_trusted_peers.json"
_INITIAL_TRUSTED_PEERS_PATH = config_dir() / _TRUSTED_PEERS_FILENAME
DEFAULT_TRUSTED_PEERS_PATH = _INITIAL_TRUSTED_PEERS_PATH


class LanSyncError(RuntimeError):
    """Raised when LAN sync fails or fails security validation."""


class _ConnectionError(LanSyncError):
    pass


class _RevisionError(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


@dataclass
class _PullQuota:
    expires_at: float
    used: int = 0


_pull_quota_lock = threading.Lock()
# Held while saves are copied into the replica. Reentrant so a caller can check which games are
# running under it and then call prepare_lan_replica (a game started meanwhile is not copied).
replica_prepare_lock = threading.RLock()
_pull_session_bytes: dict[tuple[str, str], _PullQuota] = {}


def _reserve_pull_bytes(quota_key: tuple[str, str], length: int) -> _PullQuota:
    with _pull_quota_lock:
        now = time.monotonic()
        quota = _pull_session_bytes.get(quota_key)
        if quota is None or quota.expires_at <= now:
            if length > MAX_PEER_SESSION_BYTES:
                raise _RevisionError("quota")
            for key, entry in list(_pull_session_bytes.items()):
                if entry.expires_at <= now:
                    del _pull_session_bytes[key]
            quota = _PullQuota(expires_at=now + PULL_QUOTA_WINDOW_SECS)
            _pull_session_bytes[quota_key] = quota
        if quota.used + length > MAX_PEER_SESSION_BYTES:
            raise _RevisionError("quota")
        quota.used += length
        return quota


_REVISION_STATUS = {
    "too_large": 413,
    "invalid_zip": 400,
    "hash_mismatch": 400,
    "missing": 404,
    "disk_full": 507,
    "quota": 507,
    "transfer": 400,
}


@dataclass(frozen=True)
class LanSyncResult:
    """Summary of a bidirectional revision exchange with a peer."""

    pulled: int
    pushed: int
    games_touched: tuple[str, ...]
    peer_device: str
    tls_version: str
    failures: tuple[tuple[str, str], ...] = ()
    peer_running: tuple[str, ...] = ()
    peer_game_names: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class LanSyncActivity:
    """Live server-side session status for real-time feedback on the receiving device."""

    state: str = "waiting"  # "waiting" | "syncing" | "completed"
    peer_device: str = ""
    sent: int = 0
    recv: int = 0
    games_received: tuple[str, ...] = ()
    games_sent: tuple[str, ...] = ()
    updated_at: float = 0.0
    pairing_open: bool = False
    pending_pair_id: str = ""
    pending_peer_device: str = ""
    pending_peer_ip: str = ""
    pending_sas: str = ""
    pending_pair_accepted: bool = False
    failures: tuple[tuple[str, str], ...] = ()
    game_names: tuple[tuple[str, str], ...] = ()
    active_requests: int = 0


@dataclass
class _PendingPair:
    pair_id: str
    peer_id: str
    device: str
    cert_pem: str
    cert_fp: str
    ip: str
    offer_ip: str
    port: int
    commitment: str
    server_nonce: str
    expires_at: float
    sas: str = ""
    accepted: bool = False


def _pair_sas(client_fp: str, server_fp: str, client_nonce: str, server_nonce: str) -> str:
    digest = hashlib.sha256(bytes.fromhex(client_fp + server_fp + client_nonce + server_nonce)).digest()
    code = f"{int.from_bytes(digest, 'big') % 1_000_000:06d}"
    return f"{code[:3]} {code[3:]}"


def parse_address(address: str) -> tuple[str, int]:
    """Parse a hostname or IP with an optional port (brackets for IPv6 with a port)."""
    address = address.strip()
    try:
        if address.count(":") > 1 and not address.startswith("["):
            host, port = address, DEFAULT_PORT
        else:
            if (
                any(c.isspace() or not c.isprintable() or c in "/\\?#@" for c in address)
                or not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?|[^:\[\]]+(?::[0-9]+)?", address)
            ):
                raise ValueError
            parsed = urllib.parse.urlsplit(f"//{address}")
            host = parsed.hostname or ""
            port = parsed.port if parsed.port is not None else DEFAULT_PORT
        if ":" in host:
            ip, separator, zone = host.partition("%")
            socket.inet_pton(socket.AF_INET6, ip)
            if separator and not re.fullmatch(r"[A-Za-z0-9_.-]+", zone):
                raise ValueError
        elif not host or "%" in host or address.startswith("["):
            raise ValueError
        if not 0 < port <= 65535:
            raise ValueError
        return host, port
    except (ValueError, OSError) as exc:
        raise LanSyncError(tr("lan_sync.err_addr")) from exc


def format_address(host: str, port: int) -> str:
    """The address to show and type: the default port is left out, so it is just the IP."""
    if port == DEFAULT_PORT:
        return host
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _certificate_fingerprint(pem: str) -> str:
    return hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest()


def _pair_field(msg: dict[str, Any], field: str, pattern: re.Pattern[str]) -> str:
    value = msg.get(field)
    return value if isinstance(value, str) and pattern.fullmatch(value) else ""


def _pair_json(body: bytes) -> dict[str, Any]:
    msg = json.loads(body.decode("utf-8"))
    if not isinstance(msg, dict):
        raise ValueError("Expected a JSON object")
    return msg


def _trusted_path(path: Path | None = None) -> Path:
    if path is not None:
        return path
    if DEFAULT_TRUSTED_PEERS_PATH != _INITIAL_TRUSTED_PEERS_PATH:
        return DEFAULT_TRUSTED_PEERS_PATH
    return config_dir() / _TRUSTED_PEERS_FILENAME


def _load_trusted_state(path: Path | None = None) -> dict[str, Any]:
    target = _trusted_path(path)
    if target.is_symlink() or not target.is_file():
        return {"self_id": "", "peers": {}}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {"self_id": "", "peers": {}}
    if not isinstance(data, dict) or data.get("version") != TRUSTED_PEERS_VERSION:
        return {"self_id": "", "peers": {}}
    self_id = str(data.get("self_id") or "")
    peers_raw = data.get("peers")
    peers = peers_raw if isinstance(peers_raw, dict) else {}
    return {"self_id": self_id if PEER_ID_RE.fullmatch(self_id) else "", "peers": peers}


def _save_trusted_state(state: dict[str, Any], path: Path | None = None) -> None:
    target = _trusted_path(path)
    if target.is_symlink():
        raise LanSyncError(tr("lan_sync.err.symlink_peers"))
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.{secrets.token_hex(4)}.tmp"
    payload = json.dumps({**state, "version": TRUSTED_PEERS_VERSION}, indent=2, sort_keys=True).encode("utf-8")
    try:
        fd = os.open(str(tmp_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _trusted_lock(path: Path | None = None) -> Path:
    target = _trusted_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    return target.with_suffix(".lock")


def get_self_device_id(path: Path | None = None) -> str:
    """Return this device's persistent LAN sync ID, creating it on first use."""
    with file_lock(_trusted_lock(path)):
        state = _load_trusted_state(path)
        if state["self_id"]:
            return str(state["self_id"])
        state["self_id"] = secrets.token_hex(16)
        _save_trusted_state(state, path)
        return str(state["self_id"])


def _validated_trusted_peers(entries: dict[str, Any]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for pid, entry in entries.items():
        if not PEER_ID_RE.fullmatch(pid) or not isinstance(entry, dict):
            continue
        fp, pem, address = (entry.get(key) for key in ("cert_fp", "cert_pem", "address"))
        if not isinstance(fp, str) or not isinstance(pem, str) or not isinstance(address, str):
            continue
        try:
            if not CERT_FP_RE.fullmatch(fp) or _certificate_fingerprint(pem) != fp:
                continue
            parse_address(address)
        except (ValueError, LanSyncError):
            continue
        out[pid] = {
            "device": str(entry.get("device") or pid[:8])[:64],
            "cert_fp": fp, "cert_pem": pem, "address": address,
        }
    return out


def list_trusted_peers(path: Path | None = None) -> dict[str, dict[str, str]]:
    with file_lock(_trusted_lock(path)):
        return _validated_trusted_peers(_load_trusted_state(path)["peers"])


def _save_trusted_peer(
    peer_id: str, device: str, cert_pem: str, address: str, path: Path | None,
) -> None:
    fp = _certificate_fingerprint(cert_pem)
    with file_lock(_trusted_lock(path)):
        state = _load_trusted_state(path)
        existing = state["peers"].get(peer_id)
        if isinstance(existing, dict) and existing.get("cert_fp") != fp:
            raise LanSyncError(tr("lan_sync.err.tls_fp_mismatch"))
        state["peers"][peer_id] = {
            "device": device, "cert_fp": fp, "cert_pem": cert_pem, "address": address,
        }
        _save_trusted_state(state, path)


def edit_trusted_peer_address(peer_id: str, address: str, path: Path | None = None) -> bool:
    host, port = parse_address(address)
    with file_lock(_trusted_lock(path)):
        state = _load_trusted_state(path)
        peers = state["peers"]
        if peer_id not in peers or not _validated_trusted_peers({peer_id: peers[peer_id]}):
            return False
        peers[peer_id]["address"] = format_address(host, port)
        _save_trusted_state(state, path)
        return True


def forget_trusted_peer(peer_id: str, path: Path | None = None) -> bool:
    """Revoke a previously paired device."""
    with file_lock(_trusted_lock(path)):
        state = _load_trusted_state(path)
        if peer_id not in state["peers"]:
            return False
        del state["peers"][peer_id]
        _save_trusted_state(state, path)
        return True


def is_safe_id(value: str) -> bool:
    """Validate a game slug or revision ID against path traversal."""
    return bool(SAFE_ID_RE.fullmatch(value)) and value not in (".", "..") and ".." not in value


def _check_revision_zip(source: BinaryIO, *, expected_rev_id: str | None = None) -> None:
    expected_path = Path(f"{expected_rev_id}.zip") if expected_rev_id is not None else None
    try:
        save_sync_repo.verify_revision_zip(
            source,
            expected_path,
            max_entries=MAX_ZIP_ENTRIES,
            max_file_bytes=MAX_ZIP_FILE_BYTES,
            max_total_bytes=MAX_ZIP_UNCOMPRESSED_BYTES,
        )
    except (save_sync_repo._ZipDirectoryTooLarge, save_sync_repo._ZipLimitExceeded) as exc:
        raise _RevisionError("too_large") from exc
    except (
        save_sync_repo.RevisionInvalid, zipfile.BadZipFile, EOFError, ValueError, RuntimeError, zlib.error
    ) as exc:
        raise _RevisionError("invalid_zip") from exc



def list_repo_pruned(repo_root: Path) -> dict[str, list[str]]:
    """Revisions this replica's cleanup removed: never fetched or accepted again."""
    return list_repo_revisions(repo_root, save_sync_repo.PRUNED_SUFFIX)


def list_repo_revisions(repo_root: Path, suffix: str = ".zip") -> dict[str, list[str]]:
    """List {game_slug: [rev_id, ...]} for valid revision ZIPs (or other files by suffix) in repo_root."""
    out: dict[str, list[str]] = {}
    if not repo_root.is_dir() or repo_root.is_symlink():
        return out
    for game_dir in sorted(repo_root.iterdir()):
        if game_dir.is_symlink() or not game_dir.is_dir() or not is_safe_id(game_dir.name):
            continue
        revs_dir = game_dir / "revs"
        if revs_dir.is_symlink() or not revs_dir.is_dir():
            continue
        revs = sorted(
            p.name[: -len(suffix)]
            for p in revs_dir.glob(f"*{suffix}")
            if not p.is_symlink() and p.is_file() and is_safe_id(p.name[: -len(suffix)])
        )
        if revs:
            out[game_dir.name] = revs
    return out


def _clean_game_name(name: str) -> str:
    return "".join(c for c in name[:MAX_GAME_NAME_CHARS] if c.isprintable())


# Revisions are immutable, so (path, size, mtime_ns) identifies the name inside the ZIP.
_name_cache: dict[tuple[str, int, int], str] = {}
_name_cache_lock = threading.Lock()


def _game_names(repo_root: Path, revisions: dict[str, list[str]]) -> dict[str, str]:
    names: dict[str, str] = {}
    for game, revs in revisions.items():
        if not revs:
            continue
        if len(names) >= MAX_GAME_NAMES:
            break
        try:
            path = _revision_path(repo_root, game, revs[-1])
            stat = path.stat()
            key = (str(path), stat.st_size, stat.st_mtime_ns)
            with _name_cache_lock:
                cached = _name_cache.get(key)
            if cached is None:
                with os.fdopen(open_regular_fd(path), "rb") as source, save_sync_repo._open_revision_zip(source) as zf:
                    name = save_sync_repo._read_manifest(zf).get("game_name")
                cached = _clean_game_name(name) if isinstance(name, str) else ""
                with _name_cache_lock:
                    if len(_name_cache) >= NAME_CACHE_ENTRIES:
                        del _name_cache[next(iter(_name_cache))]
                    _name_cache[key] = cached
        except (_RevisionError, OSError, EOFError, ValueError, RuntimeError, zipfile.BadZipFile, zlib.error):
            continue
        if cached:
            names[game] = cached
    return names


def _read_game_names(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    names: dict[str, str] = {}
    for game, name in raw.items():
        if len(names) >= MAX_GAME_NAMES:
            break
        if isinstance(game, str) and is_safe_id(game) and isinstance(name, str):
            names[game] = _clean_game_name(name)
    return names


def _revision_path(repo_root: Path, game: str, rev_id: str) -> Path:
    game_dir = repo_root / game
    revs = game_dir / "revs"
    target = revs / f"{rev_id}.zip"
    if any(path.is_symlink() for path in (repo_root, game_dir, revs, target)):
        raise _RevisionError("transfer")
    return target


def _atomic_write_rev(tmp_path: Path, target: Path, *, new_dir: bool) -> bool:
    """Publish a validated, flushed revision without overwriting an existing one."""
    try:
        os.link(tmp_path, target)
    except FileExistsError:
        return False
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK, errno.ENOSYS):
            raise
        # exFAT and other filesystems without hardlinks.
        with save_sync_repo.game_lock(target.parent.parent):
            if target.exists() or target.is_symlink():
                return False
            os.replace(tmp_path, target)
    save_sync_repo._fsync_path(target.parent, directory=True)
    if new_dir:
        save_sync_repo._fsync_path(target.parent.parent, directory=True)
    return True


def _revision_chunks(read_chunk: Callable[[int], bytes], length: int) -> Iterator[bytes]:
    while length:
        size = min(length, TRANSFER_CHUNK_BYTES)
        chunk = read_chunk(size)
        if not 0 < len(chunk) <= size:
            raise _RevisionError("transfer")
        yield chunk
        length -= len(chunk)


def _send_revision(source: BinaryIO, length: int, sock: ssl.SSLSocket) -> None:
    deadline = time.monotonic() + TRANSFER_BASE_SECS + length / TRANSFER_MIN_BYTES_PER_SEC
    for chunk in _revision_chunks(source.read, length):
        # sendall's deadline is per call. Use one TLS record so progress renews it.
        data = memoryview(chunk)
        for offset in range(0, len(data), TLS_RECORD_BYTES):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Transfer deadline exceeded")
            sock.settimeout(min(TRANSFER_IDLE_SECS, remaining))
            sock.sendall(data[offset:offset + TLS_RECORD_BYTES])


def _receive_revision(
    target: Path, length: int, declared_sha: str, read_chunk: Callable[[int], bytes],
    *, ready: Callable[[], None] | None = None,
) -> bool:
    pruned = target.with_name(target.name[: -len(".zip")] + save_sync_repo.PRUNED_SUFFIX)
    if target.exists() or pruned.exists():
        return False  # already here, or cleaned up here: a peer must not bring it back
    revs_dir = target.parent
    if _free_disk_bytes(revs_dir) < length + MIN_FREE_DISK_BYTES:
        raise _RevisionError("disk_full")
    new_dir = not revs_dir.is_dir()
    revs_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".lan-", suffix=".tmp", dir=revs_dir)
    tmp_path = Path(tmp)
    try:
        with os.fdopen(fd, "w+b") as stream:
            if ready is not None:
                ready()
            digest = hashlib.sha256()
            for chunk in _revision_chunks(read_chunk, length):
                stream.write(chunk)
                digest.update(chunk)
            if not hmac.compare_digest(digest.hexdigest(), declared_sha):
                raise _RevisionError("hash_mismatch")
            stream.flush()
            _check_revision_zip(stream, expected_rev_id=target.stem)
            os.fsync(stream.fileno())
        if pruned.exists():
            return False  # cleaned up here while it was arriving
        return _atomic_write_rev(tmp_path, target, new_dir=new_dir)
    finally:
        tmp_path.unlink(missing_ok=True)


def _clean_revision_temps(repo_root: Path) -> None:
    try:
        if repo_root.is_symlink() or not repo_root.is_dir():
            return
    except OSError:
        logging.warning("Unable to check %s for LAN temporary files", repo_root, exc_info=True)
        return
    cutoff = time.time() - ORPHAN_TEMP_AGE_SECS
    try:
        game_dirs = list(repo_root.iterdir())
    except OSError:
        logging.warning("Unable to scan %s for LAN temporary files", repo_root, exc_info=True)
        return
    for game_dir in game_dirs:
        revs_dir = game_dir / "revs"
        try:
            if game_dir.is_symlink() or revs_dir.is_symlink() or not revs_dir.is_dir():
                continue
            temps = list(revs_dir.glob(".*.tmp"))
        except OSError:
            logging.warning("Unable to scan %s for LAN temporary files", revs_dir, exc_info=True)
            continue
        for path in temps:
            if LAN_TEMP_RE.fullmatch(path.name):
                try:
                    if not path.is_symlink() and path.stat().st_mtime < cutoff:
                        path.unlink(missing_ok=True)
                except OSError:
                    logging.warning("Unable to remove LAN temporary file %s", path, exc_info=True)


def _revision_hash(source: BinaryIO) -> tuple[int, str]:
    stat = os.fstat(source.fileno())
    if not 0 < stat.st_size <= MAX_REV_BYTES:
        raise _RevisionError("too_large")
    source.seek(0)
    digest = hashlib.sha256()
    for chunk in _revision_chunks(source.read, stat.st_size):
        digest.update(chunk)
    if file_identity(stat) != file_identity(os.fstat(source.fileno())):
        raise _RevisionError("transfer")
    source.seek(0)
    return stat.st_size, digest.hexdigest()


def _revision_io_reason(exc: OSError | http.client.HTTPException) -> str:
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return "disk_full"
    return "transfer"


def _ensure_device_tls(trusted_path: Path | None = None) -> tuple[Path, Path, str]:
    """Return a persistent per-device ECDSA P-256 TLS cert/key and SHA-256 fingerprint."""
    base = _trusted_path(trusted_path)
    base.parent.mkdir(parents=True, exist_ok=True)
    stem = "lan_device" if trusted_path is None else f"{base.stem}_tls"
    cert = base.parent / f"{stem}_cert.pem"
    key = base.parent / f"{stem}_key.pem"
    with file_lock(_trusted_lock(trusted_path)):
        if cert.is_file() and key.is_file() and not cert.is_symlink() and not key.is_symlink():
            try:
                der = ssl.PEM_cert_to_DER_cert(cert.read_text(encoding="utf-8"))
                return cert, key, hashlib.sha256(der).hexdigest()
            except (OSError, ValueError) as exc:
                logging.debug("Existing LAN sync certificate %s unreadable (%s); regenerating", cert, exc)
        openssl = shutil.which("openssl")
        if not openssl:
            raise LanSyncError(tr("lan_sync.err.no_openssl"))
        tmp_cert = base.parent / f".{stem}.{secrets.token_hex(4)}.cert.tmp"
        tmp_key = base.parent / f".{stem}.{secrets.token_hex(4)}.key.tmp"
        try:
            # Pre-create key with 0600 so private key is never world-readable
            fd = os.open(str(tmp_key), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            res = subprocess.run(
                [
                    openssl, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
                    "-keyout", str(tmp_key), "-out", str(tmp_cert), "-days", "3650", "-nodes",
                    "-subj", "/CN=deckinstall-lan-sync",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if res.returncode != 0 or not tmp_cert.is_file() or not tmp_key.is_file():
                raise LanSyncError(tr("lan_sync.err.cert_gen", detail=res.stderr.strip()))
            os.chmod(tmp_key, 0o600)
            der = ssl.PEM_cert_to_DER_cert(tmp_cert.read_text(encoding="utf-8"))
            os.replace(tmp_key, key)
            os.replace(tmp_cert, cert)
            return cert, key, hashlib.sha256(der).hexdigest()
        finally:
            for p in (tmp_cert, tmp_key):
                if p.exists():
                    try:
                        p.unlink()
                    except OSError:
                        pass


@dataclass(frozen=True)
class NetworkInterface:
    name: str | None
    ip: str
    prefixlen: int | None
    broadcast: str | None
    point_to_point: bool


def _connected_interface(flags: set[str]) -> bool:
    return {"UP", "LOWER_UP"} <= flags and "LOOPBACK" not in flags


def _network_interface(
    name: str, cidr: str, flags: set[str], broadcast: object = None,
) -> NetworkInterface | None:
    try:
        address = ipaddress.IPv4Interface(cidr)
    except ValueError:
        return None
    if address.ip.is_loopback or address.ip.is_unspecified:
        return None
    point_to_point = address.network.prefixlen >= 31 or "POINTOPOINT" in flags or "BROADCAST" not in flags
    if point_to_point:
        return NetworkInterface(name, str(address.ip), address.network.prefixlen, None, True)
    try:
        target = ipaddress.IPv4Address(broadcast) if isinstance(broadcast, str) else address.network.broadcast_address
    except ValueError:
        target = address.network.broadcast_address
    return NetworkInterface(name, str(address.ip), address.network.prefixlen, str(target), False)


def _network_interfaces_json() -> list[NetworkInterface]:
    interfaces = json.loads(subprocess.check_output(
        ["ip", "-j", "-4", "addr", "show", "up"], stderr=subprocess.DEVNULL, text=True, timeout=2,
    ))
    if not isinstance(interfaces, list):
        raise ValueError("Expected a list of network interfaces")
    result = []
    for interface in interfaces:
        if not isinstance(interface, dict):
            continue
        name, flags, addresses = (interface.get(key) for key in ("ifname", "flags", "addr_info"))
        if not isinstance(name, str) or not isinstance(flags, list) or not isinstance(addresses, list):
            continue
        link_flags = {flag for flag in flags if isinstance(flag, str)}
        if not _connected_interface(link_flags):
            continue
        for address in addresses:
            if not isinstance(address, dict) or address.get("family") != "inet":
                continue
            ip, prefix = address.get("local"), address.get("prefixlen")
            if isinstance(ip, str) and type(prefix) is int:
                entry = _network_interface(name, f"{ip}/{prefix}", link_flags, address.get("broadcast"))
                if entry is not None:
                    result.append(entry)
    return result


def _network_interfaces_text() -> list[NetworkInterface]:
    addresses = subprocess.check_output(
        ["ip", "-4", "-o", "addr", "show"], stderr=subprocess.DEVNULL, text=True, timeout=2,
    )
    links = subprocess.check_output(
        ["ip", "-o", "link", "show", "up"], stderr=subprocess.DEVNULL, text=True, timeout=2,
    )
    # The address listing has prefixes and broadcast addresses. The link listing has carrier flags.
    connected = {}
    for line in links.splitlines():
        match = re.match(r"^(\d+): ([^:]+):\s+<([^>]*)>", line)
        if match:
            index, name, flags = match.groups()
            link_flags = set(flags.split(","))
            if _connected_interface(link_flags):
                connected[index] = (name.partition("@")[0], link_flags)

    result = []
    for line in addresses.splitlines():
        parts = line.split()
        if len(parts) < 4 or parts[2] != "inet" or parts[0].rstrip(":") not in connected:
            continue
        name, flags = connected[parts[0].rstrip(":")]
        cidr = parts[3]
        if "/" not in cidr and len(parts) >= 6 and parts[4] == "peer" and "/" in parts[5]:
            cidr = f"{cidr}/{parts[5].split('/')[-1]}"
        if "/" not in cidr:
            continue
        broadcast = parts[5] if len(parts) >= 6 and parts[4] == "brd" else None
        entry = _network_interface(name, cidr, flags, broadcast)
        if entry is not None:
            result.append(entry)
    return result


def list_network_interfaces() -> list[NetworkInterface]:
    """Read connected IPv4 interfaces, with broadcast-capable links first."""
    for probe in (_network_interfaces_json, _network_interfaces_text):
        try:
            return sorted(probe(), key=lambda interface: interface.broadcast is None)
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            logging.debug("Could not list local network interfaces: %s", exc)
    try:
        ips = dict.fromkeys(
            ipaddress.IPv4Address(info[4][0]) for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
        )
        return [
            NetworkInterface(None, str(ip), None, None, False) for ip in ips
            if not ip.is_loopback and not ip.is_unspecified
        ]
    except (OSError, ValueError) as exc:
        logging.debug("Fallback local IP detection failed: %s", exc)
        return []


def lan_interfaces(interfaces: Sequence[NetworkInterface]) -> list[NetworkInterface]:
    """Keep LAN links only, including when the hostname fallback lacks link flags."""
    return [
        link for link in interfaces
        if not link.point_to_point and not (link.name or "").startswith("tailscale")
        and ipaddress.IPv4Address(link.ip) not in _DISCOVERY_CGNAT
    ]


def get_local_ips() -> list[str]:
    return list(dict.fromkeys(link.ip for link in lan_interfaces(list_network_interfaces())))


@dataclass(frozen=True)
class DiscoveredPeer:
    name: str
    device_id: str
    host: str
    port: int


def _discovery_source_allowed(host: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return (
        not ip.is_unspecified and not ip.is_multicast and ip != ipaddress.IPv4Address("255.255.255.255")
        and ip not in _DISCOVERY_CGNAT
        and (ip.is_private or ip.is_link_local or ip.is_loopback)
    )


def _discovery_json(data: bytes) -> dict[str, Any]:
    def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return result

    if len(data) <= _DISCOVERY_MAX_BYTES:
        try:
            msg = json.loads(data.decode("utf-8"), object_pairs_hook=unique_keys)
            if isinstance(msg, dict) and msg.get("proto") == PROTO_VERSION:
                return msg
        except ValueError:
            pass
    return {}


def _discovery_packet(msg: dict[str, object]) -> bytes:
    return json.dumps(msg, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _discovery_name_char(char: str) -> bool:
    return unicodedata.category(char) not in {"Cc", "Cf", "Cs"}


def _parse_discovered_peer(msg: dict[str, Any], host: str, nonce: str) -> DiscoveredPeer | None:
    if msg.get("type") != "here" or msg.get("nonce") != nonce or not _discovery_source_allowed(host):
        return None
    peer_id = _pair_field(msg, "device_id", PEER_ID_RE)
    name, tcp_port = msg.get("device"), msg.get("port")
    if (
        peer_id
        and isinstance(name, str) and 1 <= len(name) <= 64 and all(map(_discovery_name_char, name))
        and type(tcp_port) is int and 1 <= tcp_port <= 65535
    ):
        return DiscoveredPeer(name, peer_id, host, tcp_port)
    return None


_DISCOVERY_MAX_PEERS_PER_SEARCH = 64


class _DiscoveryHub:
    """Share the server's UDP discovery socket with outgoing searches so replies return to port 28842."""

    def __init__(self, udp: socket.socket, device_id: str) -> None:
        self._udp = udp
        self.device_id = device_id
        self._lock = threading.Lock()
        self._waiters: dict[str, tuple[threading.Event, dict[str, DiscoveredPeer]]] = {}
        self._closed = False

    def deliver(self, data: bytes, host: str) -> bool:
        with self._lock:
            if not self._waiters:
                return False
        if len(data) > _DISCOVERY_MAX_BYTES or not _discovery_source_allowed(host):
            return False
        msg = _discovery_json(data)
        if msg.get("type") != "here":
            return False
        nonce = msg.get("nonce")
        if not isinstance(nonce, str):
            return True
        peer = _parse_discovered_peer(msg, host, nonce)
        if peer is not None:
            with self._lock:
                waiter = self._waiters.get(nonce)
                if waiter is not None:
                    _event, peers = waiter
                    if peer.device_id not in peers and len(peers) < _DISCOVERY_MAX_PEERS_PER_SEARCH:
                        peers[peer.device_id] = peer
        return True

    def discover(
        self, query: bytes, nonce: str, targets: Sequence[str], port: int, timeout: float,
    ) -> dict[str, DiscoveredPeer] | None:
        event = threading.Event()
        peers: dict[str, DiscoveredPeer] = {}
        with self._lock:
            if self._closed:
                return None
            self._waiters[nonce] = (event, peers)
        try:
            sent = False
            for host in targets:
                try:
                    self._udp.sendto(query, (host, port))
                    sent = True
                except OSError as exc:
                    logging.debug("Could not send LAN discovery query to %s: %s", host, exc)
            if not sent:
                return {}
            event.wait(max(0.0, timeout))
            with self._lock:
                return dict(peers)
        finally:
            with self._lock:
                self._waiters.pop(nonce, None)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            waiters = list(self._waiters.values())
            self._waiters.clear()
        for event, _peers in waiters:
            event.set()


_DISCOVERY_HUBS_LOCK = threading.Lock()
_DISCOVERY_HUBS: dict[tuple[int, str], _DiscoveryHub] = {}


def _register_discovery_hub(port: int, hub: _DiscoveryHub) -> None:
    with _DISCOVERY_HUBS_LOCK:
        _DISCOVERY_HUBS[(port, hub.device_id)] = hub


def _unregister_discovery_hub(port: int, hub: _DiscoveryHub) -> None:
    with _DISCOVERY_HUBS_LOCK:
        if _DISCOVERY_HUBS.get((port, hub.device_id)) is hub:
            del _DISCOVERY_HUBS[(port, hub.device_id)]


def _get_discovery_hub(port: int, device_id: str) -> _DiscoveryHub | None:
    with _DISCOVERY_HUBS_LOCK:
        return _DISCOVERY_HUBS.get((port, device_id))


def discover_peers(
    timeout: float = 1.5, *, port: int = DISCOVERY_PORT, targets: Sequence[str] | None = None,
    trusted_path: Path | None = None, interfaces: Sequence[NetworkInterface] | None = None,
) -> list[DiscoveredPeer]:
    """Find devices with pairing open on the local network. Results only supply addresses for TLS pairing."""
    nonce = secrets.token_hex(16)
    # JSON permits trailing whitespace, so padding leaves the request schema unchanged.
    query = _discovery_packet({"proto": PROTO_VERSION, "type": "discover", "nonce": nonce})
    query = query.ljust(_DISCOVERY_MAX_BYTES)
    if targets is None:
        if interfaces is None:
            interfaces = list_network_interfaces()
        broadcasts = [
            interface.broadcast for interface in lan_interfaces(interfaces) if interface.broadcast is not None
        ]
        targets = list(dict.fromkeys(["255.255.255.255", *broadcasts]))

    self_id: str | None = None
    with _DISCOVERY_HUBS_LOCK:
        has_hubs = bool(_DISCOVERY_HUBS)
    if has_hubs:
        self_id = _load_trusted_state(trusted_path)["self_id"]
        hub = _get_discovery_hub(port, self_id)
        if hub is not None:
            shared_peers = hub.discover(query, nonce, targets, port, timeout)
            if shared_peers is not None:
                shared_peers.pop(self_id, None)
                return list(shared_peers.values())

    peers: dict[str, DiscoveredPeer] = {}
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
            udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            udp.bind(("0.0.0.0", 0))
            sent = False
            for host in targets:
                try:
                    udp.sendto(query, (host, port))
                    sent = True
                except OSError as exc:
                    logging.debug("Could not send LAN discovery query to %s: %s", host, exc)
            if not sent:
                return []
            deadline = time.monotonic() + timeout
            while (remaining := deadline - time.monotonic()) > 0:
                udp.settimeout(remaining)
                try:
                    data, (host, _) = udp.recvfrom(_DISCOVERY_RECV_BYTES)
                except TimeoutError:
                    break
                peer = _parse_discovered_peer(_discovery_json(data), host, nonce)
                if peer is not None and peer.device_id not in peers and len(peers) < _DISCOVERY_MAX_PEERS_PER_SEARCH:
                    peers[peer.device_id] = peer
    except OSError as exc:
        logging.debug("LAN discovery failed: %s", exc)
        return []
    if peers:
        if self_id is None:
            self_id = _load_trusted_state(trusted_path)["self_id"]
        peers.pop(self_id, None)
    return list(peers.values())


def _discovery_reply(data: bytes, host: str, httpd: _SyncHTTPServer) -> bytes | None:
    if len(data) > _DISCOVERY_MAX_BYTES or not _discovery_source_allowed(host):
        return None
    msg = _discovery_json(data)
    nonce = _pair_field(msg, "nonce", PAIR_ID_RE)
    if not nonce or msg.keys() != {"proto", "type", "nonce"} or msg["type"] != "discover":
        return None
    with httpd.lock:
        stopped, pairing_until = httpd.stopped, httpd.pairing_until
        device_name, device_id, port = httpd.device_name, httpd.device_id, httpd.server_address[1]
    if stopped or time.monotonic() >= pairing_until:
        return None
    name = "".join(filter(_discovery_name_char, device_name[:64])).strip() or "home2play"
    reply: dict[str, object] = {
        "proto": PROTO_VERSION, "type": "here", "nonce": nonce, "device": name,
        "device_id": device_id, "port": port,
    }
    packet = _discovery_packet(reply)
    # A multibyte name may need shortening to fit the datagram budget.
    while len(packet) > _DISCOVERY_MAX_BYTES and name != "home2play":
        name = name[:-1].rstrip() or "home2play"
        reply["device"] = name
        packet = _discovery_packet(reply)
    return packet if len(packet) <= min(len(data), _DISCOVERY_MAX_BYTES) else None


def _serve_discovery(
    udp: socket.socket,
    httpd: _SyncHTTPServer,
    stopping: threading.Event,
    hub: _DiscoveryHub | None = None,
    bound_port: int | None = None,
) -> None:
    queries: deque[float] = deque()
    recent: deque[tuple[float, str]] = deque()
    try:
        with udp:
            while not stopping.is_set():
                try:
                    data, origin = udp.recvfrom(_DISCOVERY_RECV_BYTES)
                except TimeoutError:
                    continue
                except OSError as exc:
                    logging.debug("LAN discovery socket failed: %s", exc)
                    return
                if hub is not None and hub.deliver(data, origin[0]):
                    continue
                now = time.monotonic()
                while queries and now - queries[0] >= 1:
                    queries.popleft()
                if len(queries) >= _DISCOVERY_QUERIES_PER_SECOND:
                    continue
                queries.append(now)  # All datagrams count, including malformed and oversized queries.
                while recent and now - recent[0][0] >= 1:
                    recent.popleft()
                if len(recent) >= _DISCOVERY_RESPONSES_PER_SECOND or any(
                    host == origin[0] and now - sent < 0.5 for sent, host in recent
                ):
                    continue
                reply = _discovery_reply(data, origin[0], httpd)
                if reply is not None:
                    try:
                        udp.sendto(reply, origin)
                        recent.append((time.monotonic(), origin[0]))
                    except OSError as exc:
                        logging.debug("Could not send LAN discovery reply: %s", exc)
    finally:
        if hub is not None:
            if bound_port is not None:
                _unregister_discovery_hub(bound_port, hub)
            hub.close()


class _SyncHTTPServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        addr: tuple[str, int],
        repo_root: Path,
        device_name: str,
        device_id: str,
        identity: tuple[Path, Path, str],
        trusted_path: Path | None = None,
        running_slugs: Callable[[], Sequence[str]] | None = None,
        refresh_replica: Callable[[], Sequence[tuple[str, str]]] | None = None,
        enabled_services: Collection[str] = ("pairing", "saves"),
        game_transfer_handler: Any | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.device_name = device_name
        self.device_id = device_id
        self.refresh_replica = refresh_replica
        self.enabled_services: set[str] = set(enabled_services)
        self.game_transfer_handler: Any | None = game_transfer_handler
        self.cert, self.key_file, self.cert_fp = identity
        self.cert_pem = self.cert.read_text(encoding="ascii")
        self.tls_context: ssl.SSLContext | None = None
        self.pair_tls_context: ssl.SSLContext | None = None
        self.trusted_path = trusted_path
        self.trusted_identity: FileIdentity | None = None
        self.trusted_peers: dict[str, dict[str, str]] = {}
        self.running_slugs = running_slugs
        self.pulled_by_peers = 0
        self.pushed_by_peers = 0
        self.activity_state = "waiting"
        self.activity_peer = ""
        self.activity_failures: dict[str, set[tuple[str, str]]] = {}
        self.activity_game_names: dict[str, str] = {}
        self.games_received: set[str] = set()
        self.games_sent: set[str] = set()
        self.activity_updated_at = 0.0
        self.active_requests = 0
        self.outgoing = False
        self.sync_requests = 0
        self.revision_hashes: dict[tuple[str, int, int, int, int], str] = {}
        self.lock = threading.Lock()
        self.blocked_pair_ips: set[str] = set()
        self.pending_pair: _PendingPair | None = None
        self.completed_pair: _PendingPair | None = None
        self.completed_until = 0.0
        self.pairing_until = 0.0
        self.stopped = False
        self.conn_sem = threading.BoundedSemaphore(MAX_CONCURRENT_CONNS)
        self.anon_sem = threading.BoundedSemaphore(MAX_ANON_CONNS)
        self.handshake_sem = threading.BoundedSemaphore(MAX_HANDSHAKES)
        self.preauth_sem = threading.BoundedSemaphore(MAX_PREAUTH_CONNS)
        self.active_ip_conns: dict[str, int] = {}
        self.active_tls_sockets: set[ssl.SSLSocket] = set()
        self.peer_bytes_uploaded: dict[str, int] = {}
        self.peer_upload_quota_expires: dict[str, float] = {}
        self._ssl_context()
        super().__init__(addr, _SyncRequestHandler)

    def record_activity(
        self,
        *,
        state: str | None = None,
        peer_device: str = "",
        sent_game: str = "",
        recv_game: str = "",
        peer_id: str = "",
        reset_failures: bool = False,
        failures: Sequence[tuple[str, str]] = (),
        game_names: dict[str, str] | None = None,
    ) -> None:
        with self.lock:
            if state is not None:
                self.activity_state = state
            if peer_device:
                self.activity_peer = peer_device[:64]
            if peer_id:
                if reset_failures:
                    self.activity_failures.pop(peer_id, None)
                if failures:
                    self.activity_failures.setdefault(peer_id, set()).update(failures)
            if game_names is not None:
                for game, name in game_names.items():
                    if game in self.activity_game_names or len(self.activity_game_names) < MAX_GAME_NAMES:
                        self.activity_game_names[game] = name[:MAX_GAME_NAME_CHARS]
            if sent_game:
                self.pulled_by_peers += 1
                self.games_sent.add(sent_game)
            if recv_game:
                self.pushed_by_peers += 1
                self.games_received.add(recv_game)
            self.activity_updated_at = time.monotonic()

    def snapshot_activity(self) -> LanSyncActivity:
        with self.lock:
            now = time.monotonic()
            pair = self._active_pair(now)
            return LanSyncActivity(
                state="syncing" if self.sync_requests else self.activity_state,
                peer_device=self.activity_peer,
                sent=self.pulled_by_peers,
                recv=self.pushed_by_peers,
                games_received=tuple(sorted(self.games_received)),
                games_sent=tuple(sorted(self.games_sent)),
                updated_at=self.activity_updated_at,
                pairing_open=now < self.pairing_until,
                pending_pair_id=pair.pair_id if pair else "",
                pending_peer_device=pair.device if pair else "",
                pending_peer_ip=pair.ip if pair else "",
                pending_sas=pair.sas if pair else "",
                pending_pair_accepted=pair is not None and pair.accepted is True,
                failures=tuple(sorted({
                    failure for peer_failures in self.activity_failures.values() for failure in peer_failures
                })),
                game_names=tuple(self.activity_game_names.items()),
                active_requests=self.active_requests,
            )

    def request_started(self) -> None:
        with self.lock:
            self.active_requests += 1

    def request_finished(self, sync_request: bool) -> None:
        with self.lock:
            self.active_requests -= 1
            # Only the syncing peer's own requests count as activity: /info polls must not keep it "syncing".
            if sync_request:
                self.sync_requests -= 1
                if self.activity_state == "syncing":
                    self.activity_updated_at = time.monotonic()

    def _clear_pair(self, *, block: bool = False) -> None:
        if block and self.pending_pair is not None:
            self.blocked_pair_ips.add(self.pending_pair.offer_ip)
        self.pending_pair = None
        self.pair_tls_context = None

    def _active_pair(self, now: float) -> _PendingPair | None:
        pair = self.pending_pair
        if pair is not None and now >= min(pair.expires_at, self.pairing_until):
            logging.info("LAN pairing expired for %s (%s)", pair.device, pair.ip)
            self._clear_pair(block=True)
            return None
        return pair

    def _trusted_file_identity(self) -> FileIdentity | None:
        try:
            return file_identity(_trusted_path(self.trusted_path).lstat())
        except FileNotFoundError:
            return None

    def _make_ssl_context(
        self, peers: dict[str, dict[str, str]], pending_cert: str = "",
    ) -> ssl.SSLContext:
        certificates = {entry["cert_pem"] for entry in peers.values()}
        if pending_cert:
            certificates.add(pending_cert)
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(str(self.cert), str(self.key_file))
        ctx.verify_mode = ssl.CERT_OPTIONAL
        if certificates:
            ctx.load_verify_locations(cadata="\n".join(sorted(certificates)))
        return ctx

    def _refresh_trust(self) -> ssl.SSLContext:
        # Call with self.lock held. Only read the file when its identity changes.
        if self.tls_context is None or self._trusted_file_identity() != self.trusted_identity:
            with file_lock(_trusted_lock(self.trusted_path)):
                identity = self._trusted_file_identity()
                peers = _validated_trusted_peers(_load_trusted_state(self.trusted_path)["peers"])
            self.tls_context = self._make_ssl_context(peers)
            self.trusted_peers = peers
            self.trusted_identity = identity
            self.pair_tls_context = None
        return self.tls_context

    def _ssl_context(self) -> ssl.SSLContext:
        with self.lock:
            context = self._refresh_trust()
            pair = self._active_pair(time.monotonic())
            if pair is None:
                return context
            if self.pair_tls_context is None:
                self.pair_tls_context = self._make_ssl_context(self.trusted_peers, pair.cert_pem)
            return self.pair_tls_context

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        client_ip = str(client_address[0]) if client_address else ""
        ip_counted = False
        tls_sock: Any = request
        connection_slot: threading.BoundedSemaphore | None = None
        try:
            if not self.handshake_sem.acquire(blocking=False):
                return
            try:
                with self.lock:
                    cur_ip = self.active_ip_conns.get(client_ip, 0)
                    ip_cap = MAX_TRUSTED_CONNS_PER_IP if self.trusted_peers else MAX_CONNS_PER_IP
                    if self.stopped or cur_ip >= ip_cap:
                        return
                    self.active_ip_conns[client_ip] = cur_ip + 1
                    ip_counted = True
                request.settimeout(10.0)
                try:
                    request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    request.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    if hasattr(socket, "TCP_KEEPIDLE"):
                        request.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
                    if hasattr(socket, "TCP_KEEPINTVL"):
                        request.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
                    if hasattr(socket, "TCP_KEEPCNT"):
                        request.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
                except OSError:
                    pass
                tls_sock = self._ssl_context().wrap_socket(request, server_side=True, do_handshake_on_connect=False)
                with self.lock:
                    if self.stopped:
                        return
                    self.active_tls_sockets.add(tls_sock)
                tls_sock.do_handshake()
            finally:
                self.handshake_sem.release()

            try:
                cert = tls_sock.getpeercert(binary_form=True)
            except (AttributeError, ValueError):
                return  # closed by stop() right after the handshake
            fingerprint = hashlib.sha256(cert).hexdigest() if cert else ""
            with self.lock:
                if self.stopped:
                    return
                pair = self._active_pair(time.monotonic())
                trusted = bool(fingerprint) and (
                    (pair is not None and fingerprint == pair.cert_fp)
                    or any(fingerprint == peer["cert_fp"] for peer in self.trusted_peers.values())
                )
                if not trusted and self.active_ip_conns.get(client_ip, 0) > MAX_CONNS_PER_IP:
                    return
                pool = self.conn_sem if trusted else self.anon_sem
                if not pool.acquire(blocking=False):
                    return
                connection_slot = pool
            tls_sock.settimeout(15.0)
            super().process_request_thread(tls_sock, client_address)
        except OSError:
            pass
        finally:
            try:
                tls_sock.close()
            except OSError:
                pass
            finally:
                if ip_counted:
                    with self.lock:
                        self.active_tls_sockets.discard(tls_sock)
                        rem = self.active_ip_conns[client_ip] - 1
                        if rem:
                            self.active_ip_conns[client_ip] = rem
                        else:
                            del self.active_ip_conns[client_ip]
                if connection_slot is not None:
                    connection_slot.release()


def _free_disk_bytes(path: Path) -> int:
    """Return free bytes on the filesystem containing *path* (or its nearest existing ancestor)."""
    probe = path
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


class _DeadlineReader:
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


class _SyncRequestHandler(http.server.BaseHTTPRequestHandler):
    server: _SyncHTTPServer
    protocol_version = "HTTP/1.1"
    timeout = 15.0

    def setup(self) -> None:
        super().setup()
        self.rfile = _DeadlineReader(self.rfile, self.connection, io_timeout=self.timeout)  # type: ignore[assignment]

    def handle_one_request(self) -> None:
        if isinstance(self.rfile, _DeadlineReader):
            self.rfile.set_deadline(time.monotonic() + HEADER_DEADLINE_SECS)
        self._preauth_slot = False
        self._request_counted = False
        self._sync_request = False
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, ssl.SSLError):
            self.close_connection = True
        finally:
            if self._request_counted:
                self.server.request_finished(self._sync_request)
            if self._preauth_slot:
                self.server.preauth_sem.release()

    def parse_request(self) -> bool:
        if not super().parse_request():
            return False
        if self.path == "/info" or self.path == "/pair":
            self._preauth_slot = self.server.preauth_sem.acquire(blocking=False)
            if not self._preauth_slot:
                self.send_error(503)
                return False
        self._request_counted = True
        self.server.request_started()
        return True

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _client_fingerprint(self) -> str:
        cert = self.connection.getpeercert(binary_form=True)
        return hashlib.sha256(cert).hexdigest() if cert else ""

    def _check_protocol(self) -> bool:
        if self.headers.get("X-home2play-Protocol") != PROTO_VERSION:
            self.send_error(426)
            return False
        return True

    def _required_service(self) -> str:
        if self.path == "/info":
            return ""
        if self.path == "/pair":
            return "pairing"
        if self.path.startswith("/game-transfer/"):
            return "game_receive"
        if self.path in ("/manifest", "/sync-complete") or self._parse_rev_path() is not None:
            return "saves"
        return ""

    def _authenticate(self, *, service: str | None = None) -> bool:
        if not self._check_protocol():
            return False
        required = self._required_service() if service is None else service
        peer_id = self.headers.get("X-Peer-Id", "")
        client_fp = self._client_fingerprint()
        with self.server.lock:
            self.server._refresh_trust()
            trusted = self.server.trusted_peers.get(peer_id)
            service_ok = not required or required in self.server.enabled_services
        if trusted is None or not hmac.compare_digest(trusted["cert_fp"], client_fp):
            self.send_error(403)
            return False
        if not service_ok:
            self.send_error(403)
            return False
        if required == "saves" and self.path != "/info":
            # Claim the incoming session under the same lock as the local Sync button.
            with self.server.lock:
                busy = self.server.outgoing
                if not busy and (self.path == "/manifest" or self._parse_rev_path() is not None):
                    self._sync_request = True
                    self.server.sync_requests += 1
            if busy:
                self.send_error(423)
                return False
        self._peer_name = trusted["device"]
        self._peer_quota_key = peer_id
        self._peer_fingerprint = client_fp
        return True

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self.close_connection = True
        super().send_error(code, message, explain)

    def _send(
        self, status: int, body: bytes = b"", content_type: str = "",
        *, revision: tuple[int, str, BinaryIO] | None = None, keep_alive: bool = False,
    ) -> None:
        if not keep_alive or status >= 400:
            self.close_connection = True
        self.send_response(status)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(revision[0] if revision else len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        else:
            self.send_header("Connection", "keep-alive")
        if revision:
            self.send_header("X-SHA256", revision[1])
        self.end_headers()
        if revision:
            _send_revision(revision[2], revision[0], self.connection)
        elif body:
            self.wfile.write(body)

    def _revision_hash(self, target: Path, source: BinaryIO) -> tuple[int, str]:
        stat = os.fstat(source.fileno())
        # Inode and ctime change when a file is replaced, even with the same size and preserved mtime.
        key = (str(target), stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_ctime_ns)
        with self.server.lock:
            digest = self.server.revision_hashes.get(key)
        if digest is not None and 0 < stat.st_size <= MAX_REV_BYTES:
            source.seek(0)
            return stat.st_size, digest
        length, digest = _revision_hash(source)
        with self.server.lock:
            cache = self.server.revision_hashes
            cache.pop(key, None)
            while len(cache) >= REVISION_CACHE_ENTRIES:
                del cache[next(iter(cache))]
            cache[key] = digest
        return length, digest

    def _parse_rev_path(self) -> tuple[str, str] | None:
        raw = urllib.parse.unquote(self.path)
        parts = raw.strip("/").split("/")
        if len(parts) != 3 or parts[0] != "rev":
            return None
        game, rev_id = parts[1], parts[2]
        if not is_safe_id(game) or not is_safe_id(rev_id):
            return None
        return game, rev_id

    def do_GET(self) -> None:
        if self.path == "/info":
            # Unauthenticated version checks reveal only the protocol.
            info: dict[str, Any] = {"proto": PROTO_VERSION}
            if self.headers.get("X-Peer-Id"):
                if not self._authenticate(service=""):
                    return
                info["device_id"] = self.server.device_id
                with self.server.lock:
                    caps: list[str] = []
                    if "saves" in self.server.enabled_services:
                        caps.append("saves-v4")
                    if (
                        "game_receive" in self.server.enabled_services
                        and self.server.game_transfer_handler is not None
                    ):
                        caps.append("games-v1")
                info["capabilities"] = caps
            self._send(200, json.dumps(info).encode(), "application/json")
            return

        if self.path.startswith("/game-transfer/"):
            if not self._authenticate(service="game_receive"):
                return
            with self.server.lock:
                handler = self.server.game_transfer_handler
            if handler is None:
                self.send_error(403)
                return
            handler.handle_request(self, "GET")
            return

        if not self._authenticate():
            return

        if self.path == "/manifest":
            # Copy this device's current saves first: games played after the window opened count too.
            refresh_failures: Sequence[tuple[str, str]] = ()
            if self.server.refresh_replica is not None:
                try:
                    refresh_failures = self.server.refresh_replica()
                except Exception:
                    # Never answer with older saves as if they were the current ones.
                    logging.exception("Could not copy the current saves for the LAN manifest")
                    self.send_error(503)
                    return
            revs = list_repo_revisions(self.server.repo_root)
            try:
                names = _game_names(self.server.repo_root, revs)
            except Exception:
                logging.exception("Could not read LAN game names")
                names = {}
            running: Sequence[str] = ()
            if self.server.running_slugs is not None:
                try:
                    running = self.server.running_slugs()
                except Exception:
                    logging.exception("Could not list running games for LAN manifest")
            payload = json.dumps({
                **revs,
                "_running": {"slugs": [s for s in running if is_safe_id(s)]},
                "_names": names,
                "_pruned": list_repo_pruned(self.server.repo_root),
            }).encode("utf-8")
            self.server.record_activity(
                state="syncing", peer_device=self._peer_name, peer_id=self._peer_quota_key,
                reset_failures=True, failures=refresh_failures, game_names=names,
            )
            client_ip = self.client_address[0] if isinstance(self.client_address, tuple) else ""
            logging.info("LAN sync session started with %s (%s)", self._peer_name, client_ip)
            self._send(200, payload, "application/json")
            return

        parsed = self._parse_rev_path()
        if parsed is None:
            self.send_error(400)
            return
        game, rev_id = parsed
        self.server.record_activity(state="syncing", peer_device=self._peer_name)
        sending = False
        try:
            target = _revision_path(self.server.repo_root, game, rev_id)
            if not target.is_file():
                raise _RevisionError("missing")
            with os.fdopen(open_regular_fd(target), "rb") as source:
                length, digest = self._revision_hash(target, source)
                self.connection.settimeout(TRANSFER_IDLE_SECS)
                sending = True
                self._send(200, content_type="application/zip", revision=(length, digest, source))
        except (_RevisionError, OSError) as exc:
            if not sending:
                reason = exc.reason if isinstance(exc, _RevisionError) else _revision_io_reason(exc)
                self._reject_revision(game, reason)
            return
        self.server.record_activity(sent_game=game)

    def _reject_revision(self, game: str, reason: str) -> None:
        self.server.record_activity(
            peer_device=self._peer_name, peer_id=self._peer_quota_key, failures=((game, reason),),
        )
        try:
            self._send(_REVISION_STATUS[reason], reason.encode("ascii"), "text/plain")
        except OSError:
            pass  # An interrupted upload can leave no connection to report the failure on.

    def do_PUT(self) -> None:
        if self.path.startswith("/game-transfer/"):
            if not self._authenticate(service="game_receive"):
                return
            with self.server.lock:
                handler = self.server.game_transfer_handler
            if handler is None:
                self.send_error(403)
                return
            handler.handle_request(self, "PUT")
            return
        if not self._authenticate():
            return
        declared_sha = self.headers.get("X-SHA256", "")
        if not CERT_FP_RE.fullmatch(declared_sha):
            self.send_error(400)
            return
        parsed = self._parse_rev_path()
        if parsed is None:
            self.send_error(400)
            return
        game, rev_id = parsed
        self.server.record_activity(state="syncing", peer_device=self._peer_name)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        if not 0 < length <= MAX_REV_BYTES:
            self._reject_revision(game, "too_large")
            return

        quota_key = self._peer_quota_key
        with self.server.lock:
            now_q = time.monotonic()
            exp = self.server.peer_upload_quota_expires.get(quota_key, 0.0)
            if exp <= now_q:
                for k_exp, ts_exp in list(self.server.peer_upload_quota_expires.items()):
                    if ts_exp <= now_q:
                        self.server.peer_upload_quota_expires.pop(k_exp, None)
                        self.server.peer_bytes_uploaded.pop(k_exp, None)
                self.server.peer_upload_quota_expires[quota_key] = now_q + PULL_QUOTA_WINDOW_SECS
                self.server.peer_bytes_uploaded[quota_key] = 0
            used = self.server.peer_bytes_uploaded.get(quota_key, 0)
            reserved = used + length <= MAX_PEER_SESSION_BYTES
            if reserved:
                self.server.peer_bytes_uploaded[quota_key] = used + length
        if not reserved:
            self._reject_revision(game, "quota")
            return
        created = False
        reason = ""
        try:
            target = _revision_path(self.server.repo_root, game, rev_id)
            if isinstance(self.rfile, _DeadlineReader):
                self.rfile.set_transfer_timeout(length)
            ready = self._continue_upload if self.headers.get("Expect") == "100-continue" else None
            created = _receive_revision(target, length, declared_sha, self.rfile.read1, ready=ready)
        except (_RevisionError, OSError) as exc:
            reason = exc.reason if isinstance(exc, _RevisionError) else _revision_io_reason(exc)
        finally:
            if not created:
                with self.server.lock:
                    cur_used = self.server.peer_bytes_uploaded.get(quota_key, 0)
                    self.server.peer_bytes_uploaded[quota_key] = max(0, cur_used - length)
        if reason:
            self._reject_revision(game, reason)
            return
        if not created:
            self._send(409)
            return
        self.server.record_activity(recv_game=game)
        self._send(201)

    def _continue_upload(self) -> None:
        self.wfile.write(b"HTTP/1.1 100 Continue\r\n\r\n")

    def do_POST(self) -> None:
        if self.path.startswith("/game-transfer/"):
            if not self._authenticate(service="game_receive"):
                return
            with self.server.lock:
                handler = self.server.game_transfer_handler
            if handler is None:
                self.send_error(403)
                return
            handler.handle_request(self, "POST")
            return
        if self.path == "/sync-complete":
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self.send_error(400)
                return
            if length < 0 or length > MAX_COMPLETE_BYTES:
                self.send_error(400)
                return
            if not self._authenticate():
                return
            if isinstance(self.rfile, _DeadlineReader):
                self.rfile.set_deadline(time.monotonic() + HEADER_DEADLINE_SECS)
            body = self.rfile.read(length) if length > 0 else b""
            if len(body) != length:
                self.send_error(400)
                return
            peer_name = self._peer_name
            failures: list[tuple[str, str]] = []
            names: dict[str, str] = {}
            if body:
                try:
                    msg = json.loads(body.decode("utf-8"))
                    if isinstance(msg, dict):
                        raw = str(msg.get("device", ""))
                        peer_name = "".join(c for c in raw if c.isprintable())[:64] or peer_name
                        reported = msg.get("failures")
                        if isinstance(reported, list):
                            for pair in reported[:MAX_COMPLETE_FAILURES]:
                                if (
                                    isinstance(pair, list) and len(pair) == 2
                                    and isinstance(pair[0], str) and is_safe_id(pair[0])
                                    and isinstance(pair[1], str)
                                    and (pair[1] in _REVISION_STATUS or pair[1] == "peer_limit")
                                ):
                                    failures.append((pair[0], pair[1]))
                        names = _read_game_names(msg.get("game_names"))
                except (UnicodeDecodeError, ValueError, RecursionError) as exc:
                    logging.debug("Could not parse /sync-complete payload: %s", exc)
            self.server.record_activity(
                state="completed", peer_device=peer_name, peer_id=self._peer_quota_key,
                failures=failures, game_names=names,
            )
            act = self.server.snapshot_activity()
            client_ip = self.client_address[0] if isinstance(self.client_address, tuple) else ""
            if failures:
                logging.info(
                    "LAN sync session ended with %s (%s): sent=%d, received=%d, failures=%d",
                    peer_name, client_ip, act.sent, act.recv, len(failures),
                )
            else:
                logging.info(
                    "LAN sync session ended with %s (%s): sent=%d, received=%d",
                    peer_name, client_ip, act.sent, act.recv,
                )
            self._send(200)
            return

        if self.path != "/pair":
            self.send_error(404)
            return
        if not self._check_protocol():
            return
        with self.server.lock:
            pairing_allowed = "pairing" in self.server.enabled_services
        if not pairing_allowed:
            self.send_error(403)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_PAIR_BODY_BYTES:
                raise ValueError
            if isinstance(self.rfile, _DeadlineReader):
                self.rfile.set_deadline(time.monotonic() + HEADER_DEADLINE_SECS)
            body = self.rfile.read(length)
            if len(body) != length:
                raise ValueError
            msg = _pair_json(body)
            status, reply = self._pair_reply(msg)
        except (ValueError, RecursionError):
            self.send_error(400)
            return
        self._send(status, json.dumps(reply).encode(), "application/json")

    def _pair_reply(self, msg: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        srv = self.server
        with srv.lock:
            if srv.stopped:
                return 403, {}
            srv._refresh_trust()
            now = time.monotonic()
            pair_id = msg.get("pair_id")
            completed = srv.completed_pair
            if (
                completed is not None
                and isinstance(pair_id, str)
                and hmac.compare_digest(pair_id.encode("utf-8"), completed.pair_id.encode("utf-8"))
                and msg.get("accepted") is True and self._client_fingerprint() == completed.cert_fp
                and now < srv.completed_until
                and srv.trusted_peers.get(completed.peer_id, {}).get("cert_fp") == completed.cert_fp
            ):
                return 200, {}
            pair = srv._active_pair(now)
            if now >= srv.pairing_until:
                return 403, {}
            if "pair_id" not in msg:
                if self.client_address[0] in srv.blocked_pair_ips:
                    return 403, {}
                if pair is not None:
                    return 409, {"error": "pair_busy"}
                return self._pair_offer(msg, now)
            if (
                pair is None
                or not isinstance(pair_id, str)
                or not hmac.compare_digest(pair.pair_id.encode("utf-8"), pair_id.encode("utf-8"))
                or self._client_fingerprint() != pair.cert_fp
            ):
                return 403, {}
            if msg.get("accepted") is False:
                logging.info("LAN pairing declined by %s (%s)", pair.device, pair.ip)
                srv._clear_pair(block=True)  # else cancel-and-reoffer keeps the only slot taken
                return 403, {}
            if "nonce" in msg:
                nonce = _pair_field(msg, "nonce", CERT_FP_RE)
                if not nonce or not hmac.compare_digest(
                    hashlib.sha256(bytes.fromhex(nonce)).hexdigest(), pair.commitment,
                ):
                    srv._clear_pair(block=True)
                    return 400, {}
                if not pair.sas:
                    pair.ip = self.client_address[0]
                    pair.sas = _pair_sas(pair.cert_fp, srv.cert_fp, nonce, pair.server_nonce)
                    pair.expires_at = srv.pairing_until
                return 200, {"seconds": max(0, pair.expires_at - time.monotonic())}
            if msg.get("accepted") is not True or not pair.sas:
                return 400, {}
            if not pair.accepted:
                return 202, {}
            try:
                address = format_address(pair.ip, pair.port)
                _save_trusted_peer(pair.peer_id, pair.device, pair.cert_pem, address, srv.trusted_path)
            except (LanSyncError, OSError):
                logging.exception("Could not persist incoming LAN pairing")
                return 500, {}
            srv.completed_pair = pair
            srv.completed_until = srv.pairing_until
            srv._clear_pair()
            srv.pairing_until = 0.0
            logging.info("LAN pairing completed with %s (%s)", pair.device, pair.ip)
            return 200, {}

    def _pair_offer(self, msg: dict[str, Any], now: float) -> tuple[int, dict[str, Any]]:
        srv = self.server
        peer_id = _pair_field(msg, "device_id", PEER_ID_RE)
        fp = _pair_field(msg, "cert_fp", CERT_FP_RE)
        commitment = _pair_field(msg, "commitment", CERT_FP_RE)
        name, pem, port = msg.get("device"), msg.get("cert"), msg.get("port")
        if (
            not peer_id or peer_id == srv.device_id or not fp or not commitment
            or not isinstance(name, str) or not isinstance(pem, str) or type(port) is not int or not 0 < port <= 65535
        ):
            return 400, {}
        trusted = srv.trusted_peers.get(peer_id)
        if fp == srv.cert_fp or (trusted is not None and fp != trusted["cert_fp"]):
            return 403, {}
        try:
            der = ssl.PEM_cert_to_DER_cert(pem)
            if not hmac.compare_digest(hashlib.sha256(der).hexdigest(), fp):
                return 400, {}
            pem = ssl.DER_cert_to_PEM_cert(der)
            ctx = srv._make_ssl_context(srv.trusted_peers, pem)
        except (ValueError, ssl.SSLError):
            return 400, {}
        pair = _PendingPair(
            pair_id=secrets.token_hex(16), peer_id=peer_id, cert_pem=pem, cert_fp=fp,
            device="".join(c for c in name if c.isprintable())[:64] or peer_id[:8],
            offer_ip=self.client_address[0], ip=self.client_address[0], port=port,
            commitment=commitment, server_nonce=secrets.token_hex(32),
            expires_at=min(srv.pairing_until, now + PAIR_REVEAL_SECS),
        )
        srv.pending_pair = pair
        srv.pair_tls_context = ctx
        return 200, {
            "pair_id": pair.pair_id, "device_id": srv.device_id, "device": srv.device_name,
            "cert": srv.cert_pem, "nonce": pair.server_nonce,
        }


class LanSyncServer:
    """On-demand TLS 1.3 LAN sync server with opt-in UDP discovery."""

    def __init__(
        self,
        repo_root: Path,
        device_name: str = "",
        *,
        bind_host: str = "0.0.0.0",
        port: int = 0,
        discovery_port: int | None = None,
        trusted_path: Path | None = None,
        running_slugs: Callable[[], Sequence[str]] | None = None,
        refresh_replica: Callable[[], Sequence[tuple[str, str]]] | None = None,
        enabled_services: Collection[str] = ("pairing", "saves"),
        game_transfer_handler: Any | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.device_name = (device_name or socket.gethostname())[:64] or "home2play"
        self.trusted_path = trusted_path
        self.running_slugs = running_slugs
        self.refresh_replica = refresh_replica
        self._enabled_services: set[str] = set(enabled_services)
        self.game_transfer_handler: Any | None = game_transfer_handler
        self.device_id = get_self_device_id(trusted_path)
        self._bind_host = bind_host
        self._requested_port = port
        self._requested_discovery_port = discovery_port
        self._lifecycle_lock = threading.Lock()
        self._discovery_stop = threading.Event()
        self._discovery_thread: threading.Thread | None = None
        self._discovery_hub: _DiscoveryHub | None = None
        self.discovery_port: int | None = None
        self._httpd: _SyncHTTPServer | None = None
        self.cert_fp = ""
        self.port = 0

    def begin_outgoing(self, idle_seconds: float) -> bool:
        """Reserve the replica without holding a mutex during network I/O."""
        srv = self._httpd
        if srv is None:
            return False
        with srv.lock:
            if srv.outgoing or srv.sync_requests or (
                srv.activity_state == "syncing"
                and (srv.active_requests or time.monotonic() - srv.activity_updated_at < idle_seconds)
            ):
                return False
            srv.outgoing = True
            return True

    def end_outgoing(self) -> None:
        srv = self._httpd
        if srv is not None:
            with srv.lock:
                srv.outgoing = False

    @property
    def stats(self) -> tuple[int, int]:
        if self._httpd is None:
            return (0, 0)
        with self._httpd.lock:
            return (self._httpd.pulled_by_peers, self._httpd.pushed_by_peers)

    @property
    def activity(self) -> LanSyncActivity:
        if self._httpd is None:
            return LanSyncActivity()
        return self._httpd.snapshot_activity()

    def open_pairing(self) -> None:
        if (httpd := self._httpd) is not None:
            with httpd.lock:
                httpd._clear_pair()
                httpd.blocked_pair_ips.clear()
                httpd.pairing_until = time.monotonic() + PAIR_TIMEOUT_SECS
            logging.info("LAN pairing mode opened")

    def close_pairing(self) -> None:
        if (httpd := self._httpd) is not None:
            with httpd.lock:
                httpd._clear_pair()
                httpd.pairing_until = 0.0
            logging.info("LAN pairing mode closed")

    def confirm_pairing(self, pair_id: str, accepted: bool) -> bool:
        if (httpd := self._httpd) is None:
            return False
        with httpd.lock:
            pair = httpd._active_pair(time.monotonic())
            if pair is None or pair.pair_id != pair_id or (accepted and not pair.sas):
                return False
            if accepted:
                pair.accepted = True
            else:
                logging.info("LAN pairing declined for %s (%s)", pair.device, pair.ip)
                httpd._clear_pair(block=True)
            return True

    def set_service_enabled(self, service: str, enabled: bool) -> None:
        if enabled:
            self._enabled_services.add(service)
        else:
            self._enabled_services.discard(service)
        if (httpd := self._httpd) is not None:
            with httpd.lock:
                if enabled:
                    httpd.enabled_services.add(service)
                else:
                    httpd.enabled_services.discard(service)

    def configure_saves(
        self,
        repo_root: Path,
        *,
        running_slugs: Callable[[], Sequence[str]] | None = None,
        refresh_replica: Callable[[], Sequence[tuple[str, str]]] | None = None,
    ) -> None:
        self.repo_root = repo_root
        self.running_slugs = running_slugs
        self.refresh_replica = refresh_replica
        repo_root.mkdir(parents=True, exist_ok=True)
        _clean_revision_temps(repo_root)
        if (httpd := self._httpd) is not None:
            with httpd.lock:
                httpd.repo_root = repo_root
                httpd.running_slugs = running_slugs
                httpd.refresh_replica = refresh_replica
                httpd.enabled_services.add("saves")
        self._enabled_services.add("saves")

    def configure_game_transfer(self, handler: Any | None) -> None:
        self.game_transfer_handler = handler
        if (httpd := self._httpd) is not None:
            with httpd.lock:
                httpd.game_transfer_handler = handler
                if handler is not None:
                    httpd.enabled_services.add("game_receive")
                else:
                    httpd.enabled_services.discard("game_receive")
        if handler is not None:
            self._enabled_services.add("game_receive")
        else:
            self._enabled_services.discard("game_receive")

    def reset_saves_activity(self) -> None:
        if (httpd := self._httpd) is not None:
            with httpd.lock:
                httpd.pulled_by_peers = 0
                httpd.pushed_by_peers = 0
                httpd.activity_state = "waiting"
                httpd.activity_peer = ""
                httpd.activity_failures.clear()
                httpd.activity_game_names.clear()
                httpd.games_received.clear()
                httpd.games_sent.clear()
                httpd.activity_updated_at = 0.0

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._httpd is not None:
                return
            if "saves" in self._enabled_services:
                self.repo_root.mkdir(parents=True, exist_ok=True)
                _clean_revision_temps(self.repo_root)
            identity = _ensure_device_tls(self.trusted_path)
            self.cert_fp = identity[2]
            def make(port: int) -> _SyncHTTPServer:
                return _SyncHTTPServer(
                    (self._bind_host, port),
                    self.repo_root, self.device_name, self.device_id, identity,
                    trusted_path=self.trusted_path, running_slugs=self.running_slugs,
                    refresh_replica=self.refresh_replica,
                    enabled_services=self._enabled_services,
                    game_transfer_handler=self.game_transfer_handler,
                )

            try:
                httpd = make(self._requested_port)
            except OSError as exc:
                if exc.errno != errno.EADDRINUSE or self._requested_port == 0:
                    raise
                logging.warning("LAN sync port %s is in use; using a free port instead", self._requested_port)
                httpd = make(0)
            try:
                threading.Thread(
                    target=httpd.serve_forever, kwargs={"poll_interval": 0.1},
                    name="lan-sync-server", daemon=True,
                ).start()
            except RuntimeError:
                httpd.server_close()
                raise
            self._httpd = httpd
            self.port = int(httpd.server_address[1])
            if self._requested_discovery_port is not None:
                self._start_discovery(httpd, self._requested_discovery_port)
            if self.discovery_port is not None:
                logging.info(
                    "LAN sync server started on TCP port %s (UDP discovery port %s)",
                    self.port, self.discovery_port,
                )
            else:
                logging.info("LAN sync server started on TCP port %s (no discovery)", self.port)

    def _start_discovery(self, httpd: _SyncHTTPServer, port: int) -> None:
        udp = None
        hub: _DiscoveryHub | None = None
        bound_port: int | None = None
        try:
            udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            except OSError as exc:
                logging.debug("Could not enable SO_BROADCAST on LAN discovery socket: %s", exc)
            # The UDP port is exclusive. If occupied, TCP stays available without discovery.
            udp.bind((self._bind_host, port))
            udp.settimeout(0.1)
            bound_port = udp.getsockname()[1]
            hub = _DiscoveryHub(udp, self.device_id)
            _register_discovery_hub(bound_port, hub)
            self._discovery_stop.clear()
            thread = threading.Thread(
                target=_serve_discovery, args=(udp, httpd, self._discovery_stop, hub, bound_port),
                name="lan-sync-discovery", daemon=True,
            )
            thread.start()
        except (OSError, RuntimeError) as exc:
            if hub is not None and bound_port is not None:
                _unregister_discovery_hub(bound_port, hub)
                hub.close()
            if udp is not None:
                udp.close()
            logging.warning("Could not listen for LAN discovery on UDP port %s: %s", port, exc)
            return
        self.discovery_port = bound_port
        self._discovery_hub = hub
        self._discovery_thread = thread

    def stop(self) -> None:
        with self._lifecycle_lock:
            if (hub := self._discovery_hub) is not None:
                if self.discovery_port is not None:
                    _unregister_discovery_hub(self.discovery_port, hub)
                hub.close()
                self._discovery_hub = None
            if (httpd := self._httpd) is not None:
                with httpd.lock:
                    httpd.stopped = True
                    httpd._clear_pair()
                    httpd.pairing_until = 0.0
                    connections = tuple(httpd.active_tls_sockets)
                for connection in connections:
                    # server_close only closes the listener. Wake peers that are still reading or writing.
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                self._discovery_stop.set()
                httpd.shutdown()
                httpd.server_close()
                self._httpd = None
                logging.info("LAN sync server stopped (TCP port %s)", self.port)
            if self._discovery_thread is not None:
                self._discovery_thread.join()
                self._discovery_thread = None
                self.discovery_port = None

    def __enter__(self) -> LanSyncServer:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop()


def _client_ssl_context(identity: tuple[Path, Path, str] | None = None) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    if identity is not None:
        ctx.load_cert_chain(str(identity[0]), str(identity[1]))
    return ctx


@contextmanager
def _https_response(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    context: ssl.SSLContext | None,
    peer_id: str,
    expected_fp: str | None,
    body: bytes = b"",
    timeout: float,
    download: bool = False,
    upload: tuple[int, str, BinaryIO] | None = None,
) -> Iterator[tuple[http.client.HTTPResponse, str, str]]:
    conn = http.client.HTTPSConnection(host, port, context=context or _client_ssl_context(), timeout=timeout)
    streaming = download or upload is not None
    try:
        try:
            conn.connect()
        except ConnectionRefusedError as exc:
            raise _ConnectionError(tr("lan_sync.err.peer_not_listening", address=format_address(host, port))) from exc
        except ssl.SSLEOFError as exc:
            raise LanSyncError(tr("lan_sync.err.closed")) from exc
        except OSError as exc:
            error = LanSyncError if streaming or isinstance(exc, ssl.SSLError) else _ConnectionError
            raise error(tr("lan_sync.err.connect", host=host, port=port, detail=exc)) from exc
        sock = conn.sock
        if sock is None:
            raise LanSyncError(tr("lan_sync.err.tls_failed"))
        peer_der = sock.getpeercert(binary_form=True)
        if not peer_der:
            raise LanSyncError(tr("lan_sync.err.no_peer_cert"))
        peer_fp = hashlib.sha256(peer_der).hexdigest()
        if expected_fp is not None and not hmac.compare_digest(peer_fp, expected_fp):
            raise LanSyncError(tr("lan_sync.err.tls_fp_mismatch"))
        tls_ver = sock.version() or ""
        headers = {"X-home2play-Protocol": PROTO_VERSION}
        if peer_id:
            headers["X-Peer-Id"] = peer_id
        send_body = body if method in ("PUT", "POST") and upload is None else None
        if upload is not None:
            headers["Content-Length"] = str(upload[0])
            headers["X-SHA256"] = upload[1]
            headers["Expect"] = "100-continue"
        elif send_body is not None:
            headers["Content-Length"] = str(len(send_body))
            if method == "PUT":
                headers["X-SHA256"] = hashlib.sha256(send_body).hexdigest()
        if streaming:
            sock.settimeout(TRANSFER_IDLE_SECS)
        conn.request(method, path, body=send_body, headers=headers)
        class BoundedResponse(http.client.HTTPResponse):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                limit = timeout
                if download:
                    # Allow the peer to hash the revision before its response starts.
                    limit = TRANSFER_IDLE_SECS + MAX_REV_BYTES / REVISION_WORK_BYTES_PER_SEC
                elif upload is not None:
                    limit = TRANSFER_IDLE_SECS
                self.reader = _DeadlineReader(self.fp, sock)
                self.reader.set_timeout(limit)
                self.fp = self.reader  # type: ignore[assignment]

            def _read_status(self) -> tuple[str, int, str]:
                version, status, reason = super()._read_status()  # type: ignore[misc]
                if status == 100 and upload is not None:
                    length, _digest, source = upload
                    if source.tell() == 0:
                        try:
                            _send_revision(source, length, sock)
                        except (BrokenPipeError, ConnectionResetError, ssl.SSLEOFError) as exc:
                            logging.debug("Revision upload interrupted before completion: %s", exc)
                        # Wait for the receiver to validate and persist the ZIP.
                        work = max(length, MAX_ZIP_UNCOMPRESSED_BYTES) / REVISION_WORK_BYTES_PER_SEC
                        self.reader.set_timeout(TRANSFER_IDLE_SECS + work)
                return version, status, reason

        conn.response_class = BoundedResponse
        with conn.getresponse() as resp:
            if download and isinstance(resp.fp, _DeadlineReader):
                resp.fp.set_transfer_timeout(resp.length or 0)
            yield resp, tls_ver, peer_fp
    except (OSError, http.client.HTTPException) as exc:
        if streaming and (not isinstance(exc, ssl.SSLError) or isinstance(exc, ssl.SSLEOFError)):
            raise _RevisionError(_revision_io_reason(exc)) from exc
        if isinstance(exc, ssl.SSLEOFError):
            raise LanSyncError(tr("lan_sync.err.closed")) from exc
        error = LanSyncError if isinstance(exc, ssl.SSLError) else _ConnectionError
        raise error(tr("lan_sync.err.connect", host=host, port=port, detail=exc)) from exc
    finally:
        conn.close()


def _https_request(
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    context: ssl.SSLContext | None = None,
    peer_id: str = "",
    expected_fp: str | None = None,
    body: bytes = b"",
    timeout: float = 15.0,
) -> tuple[int, bytes, str, str]:
    with _https_response(
        host, port, method, path, context=context, peer_id=peer_id,
        expected_fp=expected_fp, body=body, timeout=timeout,
    ) as (resp, tls_ver, peer_fp):
        limit = MAX_MANIFEST_BYTES if path == "/manifest" else MAX_PAIR_BODY_BYTES
        data = resp.read(limit + 1)
        if len(data) > limit:
            raise LanSyncError(tr("lan_sync.err.resp_too_big"))
        return resp.status, data, tls_ver, peer_fp


def _check_status(status: int) -> None:
    if status == 423:
        raise LanSyncError(tr("lan_sync.err.busy"))
    if status == 426:
        raise LanSyncError(tr("lan_sync.err.version_mismatch"))
    if status in (401, 403):
        raise LanSyncError(tr("lan_sync.err.revoked"))


def _revision_http_error(resp: http.client.HTTPResponse) -> _RevisionError:
    _check_status(resp.status)
    message = resp.read(MAX_PAIR_BODY_BYTES).decode("ascii", "replace")
    if _REVISION_STATUS.get(message) == resp.status:
        return _RevisionError(message)
    return _RevisionError({400: "invalid_zip", 404: "missing", 413: "too_large", 507: "disk_full"}.get(
        resp.status, "transfer",
    ))


def _peer_info(
    host: str, port: int, *, timeout: float, expected_fp: str | None = None,
    context: ssl.SSLContext | None = None, peer_id: str = "",
) -> tuple[dict[str, Any], str]:
    status, body, _ver, fp = _https_request(
        host, port, "GET", "/info", timeout=timeout, expected_fp=expected_fp, context=context, peer_id=peer_id,
    )
    _check_status(status)
    if status != 200:
        raise LanSyncError(tr("lan_sync.err.handshake_http", status=status))
    try:
        msg = _pair_json(body)
    except (ValueError, RecursionError) as exc:
        raise LanSyncError(tr("lan_sync.err.handshake_bad")) from exc
    if msg.get("proto") != PROTO_VERSION:
        raise LanSyncError(tr("lan_sync.err.version_mismatch"))
    return msg, fp


def pair_with_peer(
    address: str,
    confirm_sas: Callable[[str, str], bool],
    *,
    trusted_path: Path | None = None,
    local_port: int = DEFAULT_PORT,
    timeout: float = 10.0,
) -> str:
    """Pair with an address in pairing mode, then return the saved device ID."""
    host, port = parse_address(address)
    _, host_fp = _peer_info(host, port, timeout=timeout)
    self_id = get_self_device_id(trusted_path)
    identity = _ensure_device_tls(trusted_path)
    cert, _, client_fp = identity
    context = _client_ssl_context(identity)
    nonce = secrets.token_bytes(32)
    offer = {
        "device_id": self_id, "device": socket.gethostname(), "cert": cert.read_text(), "port": local_port,
        "cert_fp": client_fp, "commitment": hashlib.sha256(nonce).hexdigest(),
    }
    status, body, _, _ = _https_request(
        host, port, "POST", "/pair", expected_fp=host_fp, body=json.dumps(offer).encode(), timeout=timeout,
    )
    if status == 403:
        logging.info("LAN pairing unavailable on %s:%s", host, port)
        raise LanSyncError(tr("lan_sync.err.pair_unavailable"))
    if status == 409:
        raise LanSyncError(tr("lan_sync.err.pair_busy"))
    _check_status(status)
    if status != 200:
        raise LanSyncError(tr("lan_sync.err.pair_http", status=status))
    try:
        msg = _pair_json(body)
        pair_id = _pair_field(msg, "pair_id", PAIR_ID_RE)
        peer_id = _pair_field(msg, "device_id", PEER_ID_RE)
        server_nonce = _pair_field(msg, "nonce", CERT_FP_RE)
        pem, name = msg["cert"], msg["device"]
        if (
            not pair_id or not peer_id or not server_nonce or peer_id == self_id or client_fp == host_fp
            or not isinstance(name, str) or not 0 < len(name) <= 64
            or not isinstance(pem, str) or _certificate_fingerprint(pem) != host_fp
        ):
            raise ValueError
        pem = ssl.DER_cert_to_PEM_cert(ssl.PEM_cert_to_DER_cert(pem))
    except (KeyError, ValueError, RecursionError) as exc:
        raise LanSyncError(tr("lan_sync.err.pair_resp")) from exc
    trusted = list_trusted_peers(trusted_path).get(peer_id)
    if trusted is not None and host_fp != trusted["cert_fp"]:
        raise LanSyncError(tr("lan_sync.err.tls_fp_mismatch"))
    def follow_up(payload: dict[str, str | bool], request_timeout: float) -> tuple[int, bytes]:
        try:
            status, response, _, _ = _https_request(
                host, port, "POST", "/pair", context=context, expected_fp=host_fp,
                body=json.dumps({"pair_id": pair_id, **payload}).encode(), timeout=request_timeout,
            )
        except LanSyncError as exc:
            # A refused or expired offer is removed from the temporary trust store: depending on timing
            # the host answers with an unknown-CA alert or just closes the handshake (EOF).
            cause = exc.__cause__
            if isinstance(cause, ssl.SSLEOFError) or (
                isinstance(cause, ssl.SSLError) and cause.reason == "TLSV1_ALERT_UNKNOWN_CA"
            ):
                return 403, b""
            raise
        return status, response

    status, body = follow_up({"nonce": nonce.hex()}, timeout)
    if status == 403:
        logging.info("LAN pairing declined or expired with %s (%s)", name, host)
        raise LanSyncError(tr("lan_sync.pair_cancelled"))
    _check_status(status)
    if status != 200:
        raise LanSyncError(tr("lan_sync.err.pair_http", status=status))
    try:
        remaining = _pair_json(body)["seconds"]
        if type(remaining) not in (int, float) or not 0 < remaining <= PAIR_TIMEOUT_SECS:
            raise ValueError
    except (KeyError, ValueError, RecursionError) as exc:
        raise LanSyncError(tr("lan_sync.err.pair_resp")) from exc
    deadline = time.monotonic() + remaining

    def decision(accepted: bool, request_timeout: float) -> int:
        status, _ = follow_up({"accepted": accepted}, request_timeout)
        return status

    if not confirm_sas(name, _pair_sas(client_fp, host_fp, nonce.hex(), server_nonce)):
        logging.info("LAN pairing declined locally for %s (%s)", name, host)
        try:
            decision(False, min(timeout, 2.0))
        except LanSyncError as exc:
            logging.debug("Could not notify peer of pairing cancellation: %s", exc)
        raise LanSyncError(tr("lan_sync.pair_cancelled"))
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            status = decision(True, min(timeout, remaining))
        except _ConnectionError:
            if time.monotonic() >= deadline:
                break
            time.sleep(min(PAIR_POLL_SECS, max(0.0, deadline - time.monotonic())))
            continue
        if status == 200:
            _save_trusted_peer(peer_id, name, pem, format_address(host, port), trusted_path)
            logging.info("LAN pairing completed with %s (%s)", name, host)
            return peer_id
        if status == 403:
            logging.info("LAN pairing declined by %s (%s)", name, host)
            raise LanSyncError(tr("lan_sync.pair_cancelled"))
        if status != 202:
            _check_status(status)
            raise LanSyncError(tr("lan_sync.err.pair_http", status=status))
        time.sleep(min(PAIR_POLL_SECS, max(0.0, deadline - time.monotonic())))
    logging.info("LAN pairing expired with %s (%s)", name, host)
    raise LanSyncError(tr("lan_sync.pair_cancelled"))


def sync_with_peer(
    peer_id: str,
    local_repo_root: Path,
    *,
    timeout: float = 20.0,
    on_peer_running: Callable[[tuple[str, ...]], None] | None = None,
    trusted_path: Path | None = None,
    excluded_slugs: Collection[str] = (),
) -> LanSyncResult:
    """Exchange missing revisions with a saved device, pinning its certificate."""
    trusted = list_trusted_peers(trusted_path).get(peer_id)
    if trusted is None:
        raise LanSyncError(tr("lan_sync.err.revoked"))
    host, port = parse_address(trusted["address"])
    pinned_fp = trusted["cert_fp"]
    self_id = get_self_device_id(trusted_path)
    context = _client_ssl_context(_ensure_device_tls(trusted_path))
    _clean_revision_temps(local_repo_root)
    logging.info("LAN sync started with %s (%s)", trusted["device"], host)
    try:
        return _run_sync_with_peer(
            peer_id, trusted, host, port, pinned_fp, self_id, context,
            local_repo_root, timeout=timeout, on_peer_running=on_peer_running,
            excluded_slugs=excluded_slugs,
        )
    except Exception as exc:
        logging.info("LAN sync failed with %s (%s): %s", trusted["device"], host, exc)
        raise


def _run_sync_with_peer(
    peer_id: str,
    trusted: dict[str, str],
    host: str,
    port: int,
    pinned_fp: str,
    self_id: str,
    context: ssl.SSLContext,
    local_repo_root: Path,
    *,
    timeout: float,
    on_peer_running: Callable[[tuple[str, ...]], None] | None,
    excluded_slugs: Collection[str] = (),
) -> LanSyncResult:

    info, _ = _peer_info(host, port, timeout=timeout, expected_fp=pinned_fp, context=context, peer_id=self_id)
    if info.get("device_id") != peer_id:
        raise LanSyncError(tr("lan_sync.err.peer_identity"))
    caps = info.get("capabilities")
    if isinstance(caps, list) and "saves-v4" not in caps:
        raise LanSyncError(tr("lan_sync.err.peer_not_syncing", device=trusted["device"]))
    status, body, tls_ver, _ = _https_request(
        host, port, "GET", "/manifest",
        context=context, peer_id=self_id, expected_fp=pinned_fp, timeout=max(timeout, MANIFEST_TIMEOUT_S),
    )
    _check_status(status)
    if status == 503:
        raise LanSyncError(tr("lan_sync.err.peer_saves_unavailable"))
    if status != 200:
        raise LanSyncError(tr("lan_sync.err.manifest_http", status=status))

    try:
        raw_revs = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise LanSyncError(tr("lan_sync.err.manifest_bad")) from exc
    if not isinstance(raw_revs, dict):
        raise LanSyncError(tr("lan_sync.err.manifest_struct"))
    remote_revs: dict[str, list[str]] = {
        str(g): [str(r) for r in rlist if isinstance(r, str)]
        for g, rlist in raw_revs.items()
        if isinstance(g, str) and isinstance(rlist, list)
    }
    running = raw_revs.get("_running")
    if not isinstance(running, dict):
        raise LanSyncError(tr("lan_sync.err.version_mismatch"))
    slugs = running.get("slugs")
    peer_running = tuple(dict.fromkeys(
        slug for slug in slugs if isinstance(slug, str) and is_safe_id(slug)
    )) if isinstance(slugs, list) else ()
    peer_names = _read_game_names(raw_revs.get("_names"))
    if on_peer_running is not None:
        on_peer_running(peer_running)

    local_repo_root.mkdir(parents=True, exist_ok=True)
    local_revs = list_repo_revisions(local_repo_root)
    local_pruned = list_repo_pruned(local_repo_root)
    raw_pruned = raw_revs.get("_pruned")
    remote_pruned: dict[str, list[str]] = {
        g: [r for r in rlist if isinstance(r, str)]
        for g, rlist in raw_pruned.items()
        if isinstance(g, str) and isinstance(rlist, list)
    } if isinstance(raw_pruned, dict) else {}

    pulled = 0
    pushed = 0
    quota_key = (self_id, peer_id)
    touched: set[str] = set()
    failures: dict[tuple[str, str], None] = {}
    excluded = set(excluded_slugs)

    for game, revs in remote_revs.items():
        if not is_safe_id(game) or game in excluded:
            continue
        have = set(local_revs.get(game, [])) | set(local_pruned.get(game, []))
        for rev_id in revs:
            if not is_safe_id(rev_id) or rev_id in have:
                continue
            try:
                target = _revision_path(local_repo_root, game, rev_id)
                with _https_response(
                    host, port, "GET", f"/rev/{game}/{rev_id}",
                    context=context, peer_id=self_id, expected_fp=pinned_fp, timeout=timeout, download=True,
                ) as (resp, _tls, _fp):
                    if resp.status != 200:
                        raise _revision_http_error(resp)
                    declared_sha = resp.getheader("X-SHA256") or ""
                    if not CERT_FP_RE.fullmatch(declared_sha):
                        raise _RevisionError("hash_mismatch")
                    length = resp.length
                    if length is None or length <= 0 or resp.chunked:
                        raise _RevisionError("transfer")
                    if length > MAX_REV_BYTES:
                        raise _RevisionError("too_large")
                    quota = _reserve_pull_bytes(quota_key, length)
                    created = False
                    try:
                        created = _receive_revision(target, length, declared_sha, resp.read1)
                    finally:
                        if not created:
                            with _pull_quota_lock:
                                quota.used -= length
                    if created:
                        pulled += 1
                        touched.add(game)
                    have.add(rev_id)
            except (_RevisionError, OSError) as exc:
                reason = exc.reason if isinstance(exc, _RevisionError) else _revision_io_reason(exc)
                failures[game, reason] = None

    for game, revs in local_revs.items():
        if not is_safe_id(game) or game in excluded:
            continue
        remote_have = set(remote_revs.get(game, [])) | set(remote_pruned.get(game, []))
        for rev_id in revs:
            if not is_safe_id(rev_id) or rev_id in remote_have:
                continue
            try:
                target = _revision_path(local_repo_root, game, rev_id)
                with os.fdopen(open_regular_fd(target), "rb") as source:
                    length = os.fstat(source.fileno()).st_size
                    if not 0 < length <= MAX_REV_BYTES:
                        raise _RevisionError("too_large")
                    _check_revision_zip(source, expected_rev_id=rev_id)
                    length, digest = _revision_hash(source)
                    with _https_response(
                        host, port, "PUT", f"/rev/{game}/{rev_id}",
                        context=context, peer_id=self_id, expected_fp=pinned_fp, timeout=timeout,
                        upload=(length, digest, source),
                    ) as (resp, _tls, _fp):
                        if resp.status not in (201, 409):
                            raise _revision_http_error(resp)
                        if resp.status == 201:
                            pushed += 1
                            touched.add(game)
            except (_RevisionError, OSError) as exc:
                reason = exc.reason if isinstance(exc, _RevisionError) else _revision_io_reason(exc)
                failures[game, reason] = None

    try:
        done: dict[str, object] = {"device": socket.gethostname()[:64], "pulled": pulled, "pushed": pushed}
        if failures:
            reported = list(islice(failures, MAX_COMPLETE_FAILURES))
            done["failures"] = reported
            done["game_names"] = _game_names(
                local_repo_root, {game: local_revs[game] for game, _ in reported if game in local_revs},
            )
        done_body = json.dumps(done).encode("utf-8")
        if len(done_body) > MAX_COMPLETE_BYTES:
            # Keep the failure codes and slugs even if the optional display names are large.
            done.pop("game_names", None)
            done_body = json.dumps(done).encode("utf-8")
        status, _body, _tls, _fp = _https_request(
            host, port, "POST", "/sync-complete",
            context=context, peer_id=self_id, expected_fp=pinned_fp, body=done_body, timeout=5.0,
        )
    except _ConnectionError as exc:
        logging.debug("Could not send /sync-complete to %s:%s: %s", host, port, exc)
    else:
        _check_status(status)

    if failures:
        logging.info(
            "LAN sync finished with %s (%s): sent=%d, received=%d, failures=%d",
            trusted["device"], host, pushed, pulled, len(failures),
        )
    else:
        logging.info(
            "LAN sync completed with %s (%s): sent=%d, received=%d",
            trusted["device"], host, pushed, pulled,
        )

    return LanSyncResult(
        pulled=pulled,
        pushed=pushed,
        games_touched=tuple(sorted(touched)),
        peer_device=trusted["device"],
        tls_version=tls_ver,
        failures=tuple(failures),
        peer_running=peer_running,
        peer_game_names=tuple(peer_names.items()),
    )


def prepare_lan_replica(
    targets: Sequence[SyncGameTarget], replica_root: Path,
) -> tuple[int, tuple[tuple[str, str], ...]]:
    """Publish any locally newer (PUSH) saves into *replica_root* before LAN exchange.

    Never pulls, never overwrites local saves, and never auto-resolves conflicts.
    Returns the number of game revisions published and any per-game failures.
    """
    with replica_prepare_lock:  # the window's own Sync and a peer's request may both ask at once
        return _prepare_lan_replica(targets, replica_root)


def _prepare_lan_replica(
    targets: Sequence[SyncGameTarget], replica_root: Path,
) -> tuple[int, tuple[tuple[str, str], ...]]:
    from . import save_sync

    replica_root.mkdir(parents=True, exist_ok=True)
    save_sync_repo.open_sync_root(replica_root, initialize=True)
    if not targets:
        return 0, ()
    by_name = {t.game_name: t for t in targets}
    plan = save_sync.plan_sync_all(targets, replica_root)
    published = 0
    failures: list[tuple[str, str]] = []
    for item in plan:
        if item.action != "PUSH":
            continue
        target = by_name.get(item.game_name)
        if target is None:
            continue
        try:
            res = save_sync.push_game_saves(
                target.game_name,
                target.prefix_dir,
                replica_root,
                game_dir=target.game_dir,
                steam_appid=target.steam_appid,
                extra_dirs=target.extra_dirs,
            )
            if res is not None:
                published += 1
        except Exception as exc:
            logging.warning("LAN replica pre-push skipped for %s: %s", target.game_name, exc)
            reason = _revision_io_reason(exc) if isinstance(exc, OSError) else "prepare"
            failures.append((item.slug, "prepare" if reason == "transfer" else reason))
    return published, tuple(failures)
