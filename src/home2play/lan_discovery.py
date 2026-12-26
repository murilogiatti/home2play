"""Local network interface inspection and UDP LAN peer discovery."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import secrets
import socket
import subprocess
import threading
import time
import unicodedata
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .lan_identity import PAIR_ID_RE, PEER_ID_RE, _load_trusted_state, _pair_field
from .lan_transport import DEFAULT_PORT, PROTO_VERSION

if TYPE_CHECKING:
    from .lan_sync import _SyncHTTPServer

DISCOVERY_PORT = DEFAULT_PORT
_DISCOVERY_MAX_BYTES = 256
# Receive a whole UDP datagram so oversize packets can be rejected on every platform.
_DISCOVERY_RECV_BYTES = 65535
_DISCOVERY_CGNAT = ipaddress.IPv4Network("100.64.0.0/10")
_DISCOVERY_QUERIES_PER_SECOND = 64
_DISCOVERY_RESPONSES_PER_SECOND = 16
_DISCOVERY_MAX_PEERS_PER_SEARCH = 64

_DISCOVERY_HUBS_LOCK = threading.Lock()
_DISCOVERY_HUBS: dict[tuple[int, str], _DiscoveryHub] = {}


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
