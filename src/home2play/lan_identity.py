"""Device TLS identity, pairing codes/SAS and trusted-peers persistence for LAN sync."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

from .app_paths import config_dir
from .fsutil import file_lock
from .i18n import tr
from .lan_transport import DEFAULT_PORT, format_address

TRUSTED_PEERS_VERSION = 2
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
PEER_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")
CERT_FP_RE = re.compile(r"^[a-f0-9]{64}$")
PAIR_ID_RE = re.compile(r"[a-f0-9]{32}")
_TRUSTED_PEERS_FILENAME = "lan_trusted_peers.json"
_INITIAL_TRUSTED_PEERS_PATH = config_dir() / _TRUSTED_PEERS_FILENAME
DEFAULT_TRUSTED_PEERS_PATH = _INITIAL_TRUSTED_PEERS_PATH


class LanSyncError(RuntimeError):
    """Raised when LAN sync fails or fails security validation."""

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

def ensure_device_tls(trusted_path: Path | None = None) -> tuple[Path, Path, str]:
    """Return a persistent per-device ECDSA P-256 TLS cert/key and SHA-256 fingerprint."""
    return _ensure_device_tls(trusted_path)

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
