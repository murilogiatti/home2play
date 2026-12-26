"""Unit tests for on-demand TLS 1.3 LAN P2P save repository sync."""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
import tracemalloc
import warnings
import zipfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Queue
from unittest.mock import MagicMock, Mock, call

import pytest

from home2play import lan_discovery, lan_identity, lan_sync, play_monitor, save_sync
from home2play.i18n import tr
from home2play.ui_dialogs import lan_sync_dialog, save_sync_dialog


def _valid_rev_bytes(
    rev_id: str,
    files: dict[str, bytes],
    *,
    compression: int = zipfile.ZIP_DEFLATED,
    game_name: str = "",
) -> bytes:
    from home2play import save_sync_repo

    h = hashlib.sha256()
    count = 0
    total = 0
    for rel, data in files.items():
        total += len(data)
        if data:
            h.update(f"{rel}\0{len(data)}\0".encode())
            h.update(data)
            count += 1
    manifest: dict[str, object] = {
        "format": save_sync_repo.FORMAT,
        "rev_id": rev_id,
        "parents": [],
        "content_digest": h.hexdigest(),
        "file_count": count,
        "uncompressed_bytes": total,
        "created_at": 1700000000.0,
    }
    if game_name:
        manifest["game_name"] = game_name
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        zf.writestr(save_sync_repo.REV_MANIFEST, json.dumps(manifest, ensure_ascii=False))
        for rel, data in files.items():
            zf.writestr(f"save/{rel}", data)
    return buf.getvalue()


def _make_rev(repo_root: Path, game: str, rev_id: str, payload: bytes, *, game_name: str = "") -> Path:
    revs = repo_root / game / "revs"
    revs.mkdir(parents=True, exist_ok=True)
    zp = revs / f"{rev_id}.zip"
    zp.write_bytes(_valid_rev_bytes(rev_id, {"save.dat": payload}, game_name=game_name))
    return zp


def _confirm_codes(srv: lan_sync.LanSyncServer) -> Callable[[str, str], bool]:
    def confirm(device: str, sas: str) -> bool:
        activity = srv.activity
        assert activity.pending_pair_id and activity.pending_peer_device
        assert device == srv.device_name
        assert re.fullmatch(r"[0-9]{3} [0-9]{3}", sas)
        assert sas == activity.pending_sas
        assert srv.confirm_pairing(activity.pending_pair_id, True)
        return True

    return confirm


def _address(server: lan_sync.LanSyncServer) -> str:
    return f"127.0.0.1:{server.port}"


def _pair(server: lan_sync.LanSyncServer, client_state: Path, *, local_port: int = lan_sync.DEFAULT_PORT) -> str:
    server.open_pairing()
    return lan_sync.pair_with_peer(
        _address(server), _confirm_codes(server), trusted_path=client_state, local_port=local_port,
    )


def _credentials(client_path: Path) -> tuple[str, ssl.SSLContext]:
    return lan_sync.get_self_device_id(client_path), lan_sync._client_ssl_context(
        lan_sync._ensure_device_tls(client_path),
    )


def _offer(client_state: Path, nonce: bytes) -> dict[str, str | int]:
    cert, _, fingerprint = lan_sync._ensure_device_tls(client_state)
    return {
        "device_id": lan_sync.get_self_device_id(client_state),
        "device": "Client",
        "cert": cert.read_text(),
        "cert_fp": fingerprint,
        "port": lan_sync.DEFAULT_PORT,
        "commitment": hashlib.sha256(nonce).hexdigest(),
    }


def _post_pair(
    server: lan_sync.LanSyncServer, payload: dict[str, object], context: ssl.SSLContext | None = None,
) -> tuple[int, dict[str, object]]:
    status, body, *_ = lan_sync._https_request(
        "127.0.0.1", server.port, "POST", "/pair", context=context,
        expected_fp=server.cert_fp, body=json.dumps(payload).encode(),
    )
    return status, json.loads(body)


def _discovery_query(**overrides: object) -> bytes:
    fields = {"proto": lan_sync.PROTO_VERSION, "type": "discover", "nonce": "a" * 32, **overrides}
    return json.dumps(fields).encode().ljust(256)


def test_discovery_reply_requires_open_pairing_lan_source_and_padding() -> None:
    httpd = Mock(
        stopped=False, pairing_until=time.monotonic() + 10, device_name="🎮" * 64,
        device_id="a" * 64, server_address=("0.0.0.0", 65535), lock=threading.Lock(),
    )
    query = _discovery_query()
    assert lan_sync._discovery_reply(query, "8.8.8.8", httpd) is None
    assert lan_sync._discovery_reply(query.rstrip(), "127.0.0.1", httpd) is None
    assert lan_sync._discovery_reply(query, "100.64.1.2", httpd) is None
    reply = lan_sync._discovery_reply(query, "192.168.1.2", httpd)
    assert reply is not None and len(reply) <= len(query)
    assert 1 <= len(json.loads(reply)["device"]) <= 64
    httpd.device_name = " " * 64 + "Deck"
    reply = lan_sync._discovery_reply(query, "127.0.0.1", httpd)
    assert reply is not None and json.loads(reply)["device"] == "home2play"
    httpd.pairing_until = time.monotonic() - 1
    assert lan_sync._discovery_reply(query, "127.0.0.1", httpd) is None


def test_discovery_validates_and_sends_outside_http_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    lock = threading.Lock()
    httpd = Mock(
        stopped=False, pairing_until=time.monotonic() + 10, device_name="Deck",
        device_id="a" * 32, server_address=("127.0.0.1", 1234), lock=MagicMock(),
    )
    httpd.lock.__enter__.side_effect = lock.acquire
    httpd.lock.__exit__.side_effect = lambda *_: lock.release()
    udp = MagicMock()
    origin = ("127.0.0.1", 4567)
    query = _discovery_query()
    udp.recvfrom.side_effect = [
        (query + b" ", origin), (query, ("8.8.8.8", 4567)), (b"{", origin),
        (_discovery_query(nonce="bad"), origin), (query, origin), OSError(),
    ]

    def outside_lock(fn: Callable) -> Callable:
        def checked(*args: object):
            assert not lock.locked()
            return fn(*args)

        return Mock(side_effect=checked)

    for name in ("_discovery_source_allowed", "_discovery_json", "_pair_field", "_discovery_packet"):
        monkeypatch.setattr(lan_sync, name, outside_lock(getattr(lan_sync, name)))
    udp.sendto.side_effect = outside_lock(lambda *_: None)
    lan_sync._serve_discovery(udp, httpd, threading.Event())
    httpd.lock.__enter__.assert_called_once()
    udp.sendto.assert_called_once()
    assert udp.sendto.call_args.args[1] == origin


def test_discovery_limits_parsing_after_invalid_packet_flood(monkeypatch: pytest.MonkeyPatch) -> None:
    udp = MagicMock()
    query = _discovery_query()
    origin = ("127.0.0.1", 4567)
    packets = iter([(10.0, b"{"), (10.1, b"["), (10.2, query + b" "), (10.3, query), (11.3, query)])
    clock = Mock(return_value=10.0)

    def receive(_size: int) -> tuple[bytes, tuple[str, int]]:
        try:
            now, packet = next(packets)
        except StopIteration:
            raise OSError from None
        clock.return_value = now
        return packet, origin

    udp.recvfrom.side_effect = receive
    monkeypatch.setattr(lan_discovery, "time", Mock(monotonic=clock))
    monkeypatch.setattr(lan_discovery, "_DISCOVERY_QUERIES_PER_SECOND", 3)
    parse = Mock(wraps=lan_discovery._discovery_json)
    monkeypatch.setattr(lan_discovery, "_discovery_json", parse)
    httpd = Mock(
        stopped=False, pairing_until=20.0, device_name="Deck",
        device_id="a" * 32, server_address=("127.0.0.1", 1234), lock=threading.Lock(),
    )
    lan_sync._serve_discovery(udp, httpd, threading.Event())
    assert parse.call_args_list == [call(b"{"), call(b"["), call(query)]
    udp.sendto.assert_called_once()


@pytest.mark.parametrize("udp_start_fails", [False, True])
def test_discovery_bind_is_exclusive_and_repeated_start_reuses_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, udp_start_fails: bool,
) -> None:
    httpd = Mock(server_address=("127.0.0.1", 1234), lock=threading.Lock(), active_tls_sockets=set())
    tcp = Mock(return_value=httpd)
    udp = Mock()
    udp.getsockname.return_value = ("127.0.0.1", 5678)
    udp_socket = Mock(return_value=udp)
    tcp_thread, udp_thread = Mock(), Mock()
    if udp_start_fails:
        udp_thread.start.side_effect = RuntimeError("Unable to start worker")
    thread = Mock(side_effect=[tcp_thread, udp_thread])
    server = lan_sync.LanSyncServer(
        tmp_path / "repo", bind_host="127.0.0.1", discovery_port=0, trusted_path=tmp_path / "host.json",
    )
    monkeypatch.setattr(lan_sync, "_SyncHTTPServer", tcp)
    monkeypatch.setattr(lan_sync, "_ensure_device_tls", lambda _: (Path(), Path(), "fp"))
    monkeypatch.setattr(lan_sync.socket, "socket", udp_socket)
    monkeypatch.setattr(lan_sync, "threading", Mock(wraps=threading, Thread=thread))

    with server:
        server.start()
        assert server.discovery_port == (None if udp_start_fails else 5678)
        tcp.assert_called_once()
        udp_socket.assert_called_once()
        udp.bind.assert_called_once_with(("127.0.0.1", 0))
        udp.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        tcp_thread.start.assert_called_once()
        udp_thread.start.assert_called_once()
    httpd.shutdown.assert_called_once()
    httpd.server_close.assert_called_once()
    if udp_start_fails:
        udp.close.assert_called_once()
        udp_thread.join.assert_not_called()
    else:
        udp_thread.join.assert_called_once()
    assert server.discovery_port is None


def test_discover_and_pair_with_open_device(tmp_path: Path) -> None:
    client = tmp_path / "client.json"
    host = tmp_path / "host.json"
    with lan_sync.LanSyncServer(
        tmp_path / "repo", "Steam Deck", bind_host="127.0.0.1", discovery_port=0, trusted_path=host,
    ) as server:
        udp_port = server.discovery_port
        assert udp_port

        def search() -> list[lan_sync.DiscoveredPeer]:
            return lan_sync.discover_peers(0.3, targets=["127.0.0.1"], port=udp_port, trusted_path=client)

        assert search() == []
        server.open_pairing()
        expected = lan_sync.DiscoveredPeer("Steam Deck", server.device_id, "127.0.0.1", server.port)
        found = search()
        assert found == [expected]
        assert not lan_sync.list_trusted_peers(client)
        address = lan_sync.format_address(found[0].host, found[0].port)
        assert lan_sync.pair_with_peer(address, _confirm_codes(server), trusted_path=client) == expected.device_id
        assert lan_sync.list_trusted_peers(client)[expected.device_id]["address"] == address
        server.close_pairing()
        assert search() == []
    assert server.discovery_port is None
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.bind(("0.0.0.0", udp_port))


def test_discovery_ignores_invalid_queries_and_limits_replies(tmp_path: Path) -> None:
    with (
        lan_sync.LanSyncServer(
            tmp_path / "repo", "🎮" * 64, bind_host="127.0.0.1", discovery_port=0,
            trusted_path=tmp_path / "host.json",
        ) as server,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp,
    ):
        assert server.discovery_port
        addr = ("127.0.0.1", server.discovery_port)
        server.open_pairing()
        query = _discovery_query()

        invalid = [
            b"{", query + b" ", _discovery_query(nonce="!" * 32), _discovery_query(proto="wrong"),
            _discovery_query(type="here"), _discovery_query(extra=True), query.rstrip(),
            b'{"nonce":"bad",' + query.rstrip()[1:],
        ]
        for data in invalid:
            udp.sendto(data, addr)
        udp.settimeout(0.15)
        with pytest.raises(socket.timeout):
            udp.recvfrom(65535)

        udp.sendto(query, addr)
        udp.sendto(query, addr)
        udp.settimeout(1)
        reply, _ = udp.recvfrom(65535)
        assert len(reply) <= len(query)
        assert json.loads(reply)["device"].startswith("🎮")
        assert json.loads(reply)["nonce"] == "a" * 32
        udp.settimeout(0.15)
        with pytest.raises(socket.timeout):
            udp.recvfrom(65535)


def _ip_interface(name: str, ip: str, prefix: int, *flags: str, **address: str) -> dict[str, object]:
    return {
        "ifname": name,
        "flags": list(flags),
        "addr_info": [{"family": "inet", "local": ip, "prefixlen": prefix, **address}],
    }


def test_network_interfaces_use_live_link_flags_and_prefixes(monkeypatch: pytest.MonkeyPatch) -> None:
    initial = [
        _ip_interface("mesh", "100.70.1.2", 32, "UP", "LOWER_UP", "POINTOPOINT"),
        _ip_interface("wired", "172.20.4.5", 16, "UP", "LOWER_UP", "BROADCAST"),
        _ip_interface("radio", "192.168.5.10", 24, "UP", "LOWER_UP", "BROADCAST", broadcast="192.168.5.250"),
        _ip_interface("short31", "192.168.7.10", 31, "UP", "LOWER_UP", "BROADCAST", broadcast="192.168.7.11"),
        _ip_interface("short32", "192.168.7.12", 32, "UP", "LOWER_UP", "BROADCAST"),
        _ip_interface("carrier-lost", "10.1.0.1", 24, "UP", "BROADCAST"),
        _ip_interface("disabled", "10.2.0.1", 24, "LOWER_UP", "BROADCAST"),
        _ip_interface("local", "127.0.0.1", 8, "UP", "LOWER_UP", "LOOPBACK"),
    ]
    changed = [_ip_interface("other", "192.168.6.18", 25, "UP", "LOWER_UP", "BROADCAST")]
    capture = Mock(side_effect=map(json.dumps, [initial, initial, changed, []]))
    monkeypatch.setattr(lan_discovery.subprocess, "check_output", capture)
    assert lan_sync.list_network_interfaces() == [
        lan_sync.NetworkInterface("wired", "172.20.4.5", 16, "172.20.255.255", False),
        lan_sync.NetworkInterface("radio", "192.168.5.10", 24, "192.168.5.250", False),
        lan_sync.NetworkInterface("mesh", "100.70.1.2", 32, None, True),
        lan_sync.NetworkInterface("short31", "192.168.7.10", 31, None, True),
        lan_sync.NetworkInterface("short32", "192.168.7.12", 32, None, True),
    ]
    assert lan_sync.get_local_ips() == ["172.20.4.5", "192.168.5.10"]
    assert lan_sync.get_local_ips() == ["192.168.6.18"]
    assert lan_sync.get_local_ips() == []
    assert [entry.args[0] for entry in capture.call_args_list] == [["ip", "-j", "-4", "addr", "show", "up"]] * 4


def test_network_interfaces_text_fallback_checks_carrier_and_uses_reported_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture = Mock(side_effect=[
        "invalid JSON",
        "4: cable inet 10.24.1.5/20 scope global cable\n"
        "7: tunnel inet 100.70.1.2 peer 100.70.1.3/30 scope global tunnel\n"
        "8: disconnected inet 10.25.1.5/20 scope global disconnected\n",
        "4: cable: <BROADCAST,UP,LOWER_UP> mtu 1500\n"
        "7: tunnel: <POINTOPOINT,UP,LOWER_UP> mtu 1280\n"
        "8: disconnected: <BROADCAST,UP,NO-CARRIER> mtu 1500\n",
    ])
    monkeypatch.setattr(lan_discovery.subprocess, "check_output", capture)
    assert lan_sync.list_network_interfaces() == [
        lan_sync.NetworkInterface("cable", "10.24.1.5", 20, "10.24.15.255", False),
        lan_sync.NetworkInterface("tunnel", "100.70.1.2", 30, None, True),
    ]
    assert [entry.args[0] for entry in capture.call_args_list] == [
        ["ip", "-j", "-4", "addr", "show", "up"],
        ["ip", "-4", "-o", "addr", "show"],
        ["ip", "-o", "link", "show", "up"],
    ]


def test_network_interfaces_hostname_fallback_has_no_broadcast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lan_discovery.subprocess, "check_output", Mock(side_effect=FileNotFoundError))
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_: [
        (socket.AF_INET, socket.SOCK_DGRAM, 0, "", (ip, 0))
        for ip in ("127.2.3.4", "10.3.4.5", "10.3.4.5")
    ])
    assert lan_sync.list_network_interfaces() == [lan_sync.NetworkInterface(None, "10.3.4.5", None, None, False)]


def test_discovery_rechecks_local_broadcast_networks(monkeypatch: pytest.MonkeyPatch) -> None:
    udp = MagicMock()
    udp.__enter__.return_value = udp
    monkeypatch.setattr(lan_sync.socket, "socket", Mock(return_value=udp))

    networks = iter(json.dumps([_ip_interface("radio", ip, 16, "UP", "LOWER_UP", "BROADCAST")])
                    for ip in ("172.20.1.2", "172.21.1.2"))
    monkeypatch.setattr(lan_discovery.subprocess, "check_output", lambda args, **_kw: next(networks))
    udp.recvfrom.side_effect = TimeoutError
    assert lan_sync.discover_peers() == lan_sync.discover_peers() == []
    assert [entry.args[1][0] for entry in udp.sendto.call_args_list] == [
        "255.255.255.255", "172.20.255.255", "255.255.255.255", "172.21.255.255",
    ]


def test_discover_uses_source_host_and_rejects_forged_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = tmp_path / "client.json"
    own_id = lan_sync.get_self_device_id(client)
    remote_id = "b" * 32
    udp = MagicMock()
    udp.__enter__.return_value = udp
    monkeypatch.setattr(lan_sync.socket, "socket", Mock(return_value=udp))
    interfaces = [
        _ip_interface("radio", "192.168.1.2", 24, "UP", "LOWER_UP", "BROADCAST"),
        _ip_interface("wired", "172.20.1.3", 16, "UP", "LOWER_UP", "BROADCAST"),
        _ip_interface("mesh", "100.70.1.2", 24, "UP", "LOWER_UP", "POINTOPOINT"),
    ]
    monkeypatch.setattr(lan_discovery.subprocess, "check_output", Mock(return_value=json.dumps(interfaces)))

    def reply(query: bytes, _target: tuple[str, int]) -> None:
        request = json.loads(query)
        assert request == {"proto": lan_sync.PROTO_VERSION, "type": "discover", "nonce": request["nonce"]}
        assert re.fullmatch(r"[a-f0-9]{32}", request["nonce"]) and len(query) == 256
        wrong_nonce = ("1" if request["nonce"][0] == "0" else "0") + request["nonce"][1:]
        msg = {
            "proto": lan_sync.PROTO_VERSION, "type": "here", "nonce": request["nonce"],
            "device": "Deck", "device_id": remote_id, "port": 1234, "host": "192.168.7.8",
        }
        udp.recvfrom.side_effect = [
            (json.dumps({**msg, **override}).encode(), ("192.168.1.5", 5678))
            for override in (
                {"nonce": wrong_nonce}, {"device_id": own_id}, {"device_id": "bad"}, {"type": "discover"},
                {"proto": "wrong"}, {"port": True}, {"port": 0}, {"port": 65536}, {"device": ""},
                {"device": "x" * 65}, {"device": "Deck\n"}, {}, {"device": "Duplicate", "port": 5555},
            )
        ] + [TimeoutError()]

    udp.sendto.side_effect = reply
    assert lan_sync.discover_peers(trusted_path=client) == [
        lan_sync.DiscoveredPeer("Deck", remote_id, "192.168.1.5", 1234),
    ]
    udp.setsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    query = udp.sendto.call_args.args[0]
    assert udp.sendto.call_args_list == [
        call(query, (host, lan_sync.DISCOVERY_PORT))
        for host in ("255.255.255.255", "192.168.1.255", "172.20.255.255")
    ]


def test_discovery_port_in_use_keeps_tcp_pairing_available(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        udp.bind(("0.0.0.0", 0))
        with lan_sync.LanSyncServer(
            tmp_path / "repo", bind_host="127.0.0.1", discovery_port=udp.getsockname()[1],
            trusted_path=tmp_path / "host.json",
        ) as server:
            assert server.discovery_port is None
            assert "Could not listen for LAN discovery" in caplog.text
            assert _pair(server, tmp_path / "client.json") == server.device_id


def test_discover_peers_reuses_local_server_discovery_socket(tmp_path: Path) -> None:
    client_trusted = tmp_path / "client.json"
    host_trusted = tmp_path / "host.json"
    with lan_sync.LanSyncServer(
        tmp_path / "client_repo", device_name="LocalPC", bind_host="127.0.0.1", discovery_port=0,
        trusted_path=client_trusted, enabled_services=("pairing",),
    ) as client_srv:
        assert client_srv.discovery_port is not None
        shared_port = client_srv.discovery_port
        client_srv.open_pairing()
        with lan_sync.LanSyncServer(
            tmp_path / "host_repo", device_name="RemoteDeck", bind_host="127.0.0.2", discovery_port=shared_port,
            trusted_path=host_trusted, enabled_services=("pairing",),
        ) as host_srv:
            assert host_srv.discovery_port == shared_port
            host_srv.open_pairing()
            peers = lan_sync.discover_peers(
                0.5, port=shared_port, targets=["127.0.0.1", "127.0.0.2"], trusted_path=client_trusted,
            )
            assert peers == [
                lan_sync.DiscoveredPeer("RemoteDeck", host_srv.device_id, "127.0.0.2", host_srv.port),
            ]
    assert lan_sync._get_discovery_hub(shared_port, client_srv.device_id) is None


def test_pairing_code_uses_fixed_roles_and_fresh_nonces() -> None:
    client_fp, host_fp, client_nonce, host_nonce = (f"{value:02x}" * 32 for value in (1, 2, 3, 4))
    assert lan_sync._pair_sas(client_fp, host_fp, client_nonce, host_nonce) == "522 641"
    assert lan_sync._pair_sas(host_fp, client_fp, client_nonce, host_nonce) != "522 641"
    assert lan_sync._pair_sas("05" * 32, host_fp, client_nonce, host_nonce) != "522 641"
    assert lan_sync._pair_sas(client_fp, host_fp, client_nonce, "06" * 32) != "522 641"


@pytest.mark.parametrize("invalid_cert", ["malformed", "invalid-der", "different-fingerprint"])
def test_pair_offer_rejects_invalid_or_divergent_certificate(tmp_path: Path, invalid_cert: str) -> None:
    offer = _offer(tmp_path / "client.json", b"n" * 32)
    if invalid_cert == "malformed":
        offer["cert"] = "not a certificate"
    elif invalid_cert == "invalid-der":
        der = b"not DER"
        offer["cert"] = ssl.DER_cert_to_PEM_cert(der)
        offer["cert_fp"] = hashlib.sha256(der).hexdigest()
    else:
        offer["cert_fp"] = lan_sync._ensure_device_tls(tmp_path / "other.json")[2]

    with lan_sync.LanSyncServer(
        tmp_path / "repo", bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as server:
        server.open_pairing()
        status, _ = _post_pair(server, dict(offer))
        assert status == 400
        assert not server.activity.pending_pair_id
        assert server.activity.pairing_open


def test_reveal_requires_the_committed_nonce_and_original_certificate(tmp_path: Path) -> None:
    host_state, original, other = (tmp_path / f"{name}.json" for name in ("host", "original", "other"))
    nonce = b"n" * 32
    with lan_sync.LanSyncServer(tmp_path / "repo", bind_host="127.0.0.1", port=0, trusted_path=host_state) as server:
        _pair(server, other)
        server.open_pairing()
        good_offer = _offer(original, nonce)
        status, reply = _post_pair(server, dict(good_offer))
        assert status == 200
        assert re.fullmatch(r"[a-f0-9]{64}", str(reply["nonce"]))
        assert "nonce" not in good_offer
        activity = server.activity
        assert activity.pending_peer_ip == "127.0.0.1"
        assert not activity.pending_sas
        assert not server.confirm_pairing(activity.pending_pair_id, True)

        reveal = {"pair_id": reply["pair_id"], "nonce": nonce.hex()}
        assert _post_pair(server, reveal, _credentials(other)[1])[0] == 403
        assert server.activity.pending_pair_id == activity.pending_pair_id
        assert not server.activity.pending_sas
        wrong_nonce = {"pair_id": reply["pair_id"], "nonce": (b"x" * 32).hex()}
        assert _post_pair(server, wrong_nonce, _credentials(original)[1])[0] == 400
        assert _post_pair(server, dict(good_offer))[0] == 403
        assert not server.activity.pending_pair_id
        assert server.activity.pairing_open
        assert set(lan_sync.list_trusted_peers(host_state)) == {lan_sync.get_self_device_id(other)}


@pytest.mark.parametrize("release", ["refuse", "cancel", "expire"])
def test_pairing_slot_reopens_during_same_window(tmp_path: Path, release: str) -> None:
    host_state, first, second = (tmp_path / f"{name}.json" for name in ("host", "first", "second"))
    with lan_sync.LanSyncServer(tmp_path / "repo", bind_host="127.0.0.1", port=0, trusted_path=host_state) as server:
        server.open_pairing()
        assert server._httpd is not None
        until = server._httpd.pairing_until
        status, reply = _post_pair(server, dict(_offer(first, b"1" * 32)))
        assert status == 200
        pending = server.activity.pending_pair_id
        assert pending == reply["pair_id"]

        offer = _offer(second, b"2" * 32)
        assert _post_pair(server, dict(offer)) == (409, {"error": "pair_busy"})
        with pytest.raises(lan_sync.LanSyncError, match=re.escape(tr("lan_sync.err.pair_busy"))):
            lan_sync.pair_with_peer(_address(server), _confirm_codes(server), trusted_path=second)
        assert server.activity.pending_pair_id == pending

        if release == "refuse":
            assert server.confirm_pairing(pending, False)
        elif release == "cancel":
            assert _post_pair(server, {"pair_id": pending, "accepted": False}, _credentials(first)[1])[0] == 403
        else:
            with server._httpd.lock:
                assert server._httpd.pending_pair is not None
                server._httpd.pending_pair.expires_at = time.monotonic() - 1
        assert server.activity.pairing_open
        assert not server.activity.pending_pair_id
        assert server._httpd.pairing_until == until
        assert _post_pair(server, dict(offer))[0] == 403  # same IP: a cancel cannot re-take the slot either
        server.open_pairing()
        assert lan_sync.pair_with_peer(_address(server), _confirm_codes(server), trusted_path=second) == server.device_id
        assert set(lan_sync.list_trusted_peers(host_state)) == {lan_sync.get_self_device_id(second)}


def test_tls_pins_each_of_two_saved_peers_and_refreshes_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host_state, a, b, c = (tmp_path / f"{name}.json" for name in ("host", "a", "b", "c"))
    with lan_sync.LanSyncServer(tmp_path / "repo", bind_host="127.0.0.1", port=0, trusted_path=host_state) as server:
        _pair(server, a)
        _pair(server, b)
        a_id, a_context = _credentials(a)
        b_id, b_context = _credentials(b)
        _, untrusted = _credentials(c)
        record = lan_identity._load_trusted_state
        read = Mock(wraps=record)
        monkeypatch.setattr(lan_identity, "_load_trusted_state", read)
        monkeypatch.setattr(lan_sync, "_load_trusted_state", read)

        def request(peer_id: str, context: ssl.SSLContext) -> int:
            status, _, tls_version, _ = lan_sync._https_request(
                "127.0.0.1", server.port, "GET", "/manifest", context=context,
                peer_id=peer_id, expected_fp=server.cert_fp,
            )
            assert tls_version == "TLSv1.3"
            return status

        assert server._httpd is not None
        initial_context = server._httpd._ssl_context()
        read.assert_called_once_with(host_state)
        read.reset_mock()
        assert request(a_id, a_context) == request(b_id, b_context) == 200
        assert request(a_id, b_context) == request(b_id, a_context) == 403
        with pytest.raises(lan_sync.LanSyncError):
            request(a_id, untrusted)
        assert server._httpd._ssl_context() is initial_context
        read.assert_not_called()

        assert lan_sync.edit_trusted_peer_address(a_id, "new-address", host_state)
        read.assert_called_once_with(host_state)
        read.reset_mock()
        assert request(a_id, a_context) == 200
        read.assert_called_once_with(host_state)
        changed_context = server._httpd._ssl_context()
        assert changed_context is not initial_context

        assert lan_sync.forget_trusted_peer(a_id, host_state)
        read.reset_mock()
        with pytest.raises(lan_sync.LanSyncError):
            request(a_id, a_context)
        assert request(a_id, b_context) == 403
        assert request(b_id, b_context) == 200
        read.assert_called_once_with(host_state)
        assert server._httpd._ssl_context() is not changed_context


def test_bidirectional_sync_between_three_devices(tmp_path: Path) -> None:
    repo_pc = tmp_path / "pc"
    repo_deck = tmp_path / "deck"
    repo_laptop = tmp_path / "laptop"
    _make_rev(repo_pc, "kiborg", "0c010c010c010c010c010c010c010c01", b"pc-save")
    _make_rev(repo_deck, "hollow_spire", "dec1dec1dec1dec1dec1dec1dec1dec1", b"deck-save")
    _make_rev(repo_laptop, "cindervale", "1a011a011a011a011a011a011a011a01", b"lap-save")

    # PC <-> Deck
    t_pc, t_deck, t_lap = tmp_path / "t_pc.json", tmp_path / "t_deck.json", tmp_path / "t_lap.json"
    with lan_sync.LanSyncServer(repo_pc, "PC", bind_host="127.0.0.1", port=0, trusted_path=t_pc) as srv:
        peer_id = _pair(srv, t_deck)
        res = lan_sync.sync_with_peer(peer_id, repo_deck, trusted_path=t_deck)
        assert res.pulled == 1 and res.pushed == 1
        assert res.tls_version == "TLSv1.3"

    assert lan_sync.list_repo_revisions(repo_pc) == lan_sync.list_repo_revisions(repo_deck)

    # Deck <-> Laptop (3rd device converges with all 3 games)
    with lan_sync.LanSyncServer(repo_deck, "Deck", bind_host="127.0.0.1", port=0, trusted_path=t_deck) as srv:
        peer_id = _pair(srv, t_lap)
        res = lan_sync.sync_with_peer(peer_id, repo_laptop, trusted_path=t_lap)
        assert res.pulled == 2 and res.pushed == 1

    expected = {
        "cindervale": ["1a011a011a011a011a011a011a011a01"],
        "hollow_spire": ["dec1dec1dec1dec1dec1dec1dec1dec1"],
        "kiborg": ["0c010c010c010c010c010c010c010c01"],
    }
    assert lan_sync.list_repo_revisions(repo_deck) == expected
    assert lan_sync.list_repo_revisions(repo_laptop) == expected


def test_persisted_pair_reconnects_both_ways_after_address_change(tmp_path: Path) -> None:
    repo_a, repo_b = tmp_path / "a", tmp_path / "b"
    state_a, state_b = tmp_path / "a.json", tmp_path / "b.json"
    _make_rev(repo_a, "game", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", b"A")
    with (
        lan_sync.LanSyncServer(repo_b, "B", bind_host="127.0.0.1", port=0, trusted_path=state_b) as b,
        lan_sync.LanSyncServer(repo_a, "A", bind_host="127.0.0.1", port=0, trusted_path=state_a) as a,
    ):
        a_id = _pair(a, state_b, local_port=b.port)
        assert not a.activity.pairing_open
        assert a_id == a.device_id
        assert lan_sync.list_trusted_peers(state_a)[b.device_id]["address"] == _address(b)
        assert lan_sync.list_trusted_peers(state_a)[b.device_id]["cert_fp"] == b.cert_fp
        assert lan_sync.list_trusted_peers(state_b)[a_id]["cert_fp"] == a.cert_fp
        for path in (state_a, state_b):
            assert path.stat().st_mode & 0o777 == 0o600
            assert json.loads(path.read_text())["version"] == lan_sync.TRUSTED_PEERS_VERSION
        before = lan_sync.list_trusted_peers(state_b)[a_id]
        with lan_sync.LanSyncServer(
            repo_a, "A", bind_host="127.0.0.1", port=0, trusted_path=state_a,
        ) as moved:
            assert moved.port != a.port
            assert lan_sync.edit_trusted_peer_address(a_id, f"localhost:{moved.port}", state_b)
            assert lan_sync.list_trusted_peers(state_b)[a_id] == {**before, "address": f"localhost:{moved.port}"}
            assert lan_sync.sync_with_peer(a_id, repo_b, trusted_path=state_b).pulled == 1
            _make_rev(repo_b, "game", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", b"B")
            assert lan_sync.sync_with_peer(b.device_id, repo_a, trusted_path=state_a).pulled == 1

            # Knowing the paired device ID is insufficient without its certificate.
            status, *_ = lan_sync._https_request(
                "127.0.0.1", moved.port, "GET", "/manifest", peer_id=b.device_id, expected_fp=moved.cert_fp,
            )
            assert status == 403
            assert lan_sync.forget_trusted_peer(b.device_id, state_a)
            with pytest.raises(lan_sync.LanSyncError):
                lan_sync.sync_with_peer(a_id, repo_b, trusted_path=state_b)


@pytest.mark.parametrize("rejection", ["host", "client", "different-code", "expired", "disabled"])
def test_pairing_rejection_saves_neither_peer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rejection: str,
) -> None:
    host_state, client_state = tmp_path / "host.json", tmp_path / "client.json"
    monkeypatch.setattr(lan_sync, "PAIR_POLL_SECS", 0.01)
    if rejection == "different-code":
        codes = iter(("012 345", "678 901"))
        monkeypatch.setattr(lan_sync, "_pair_sas", lambda *_: next(codes))

    with lan_sync.LanSyncServer(
        tmp_path / "host", "Host", bind_host="127.0.0.1", port=0, trusted_path=host_state,
    ) as srv:
        if rejection != "disabled":
            srv.open_pairing()

        def compare(_name: str, code: str) -> bool:
            activity = srv.activity
            assert activity.pending_pair_id
            assert not lan_sync.list_trusted_peers(host_state)
            assert not lan_sync.list_trusted_peers(client_state)
            if rejection == "different-code":
                assert code != activity.pending_sas
                assert srv.confirm_pairing(activity.pending_pair_id, True)
                return False
            assert code == activity.pending_sas
            if rejection == "expired":
                assert srv._httpd is not None
                with srv._httpd.lock:
                    srv._httpd.pairing_until = time.monotonic() - 1
                assert not srv.confirm_pairing(activity.pending_pair_id, True)
                return False
            assert rejection != "disabled"
            assert srv.confirm_pairing(activity.pending_pair_id, rejection != "host")
            return rejection != "client"

        key = "lan_sync.err.pair_unavailable" if rejection == "disabled" else "lan_sync.pair_cancelled"
        with pytest.raises(lan_sync.LanSyncError, match=re.escape(tr(key))):
            lan_sync.pair_with_peer(_address(srv), compare, trusted_path=client_state)
        assert srv.activity.pairing_open == (rejection not in ("disabled", "expired"))
        assert not srv.activity.pending_pair_id
        assert not lan_sync.list_trusted_peers(host_state)
        assert not lan_sync.list_trusted_peers(client_state)


def test_host_closing_the_handshake_after_a_rejection_reads_as_declined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the host declines, it may close the TLS handshake (EOF) instead of sending an alert."""
    host_state, client_state = tmp_path / "host.json", tmp_path / "client.json"
    monkeypatch.setattr(lan_sync, "PAIR_POLL_SECS", 0.01)
    real_request = lan_sync._https_request
    declined = threading.Event()

    def request(*args: object, **kwargs: object) -> object:
        if declined.is_set():
            raise lan_sync.LanSyncError("connect failed") from ssl.SSLEOFError(8, "EOF occurred in violation of protocol")
        return real_request(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(lan_sync, "_https_request", request)
    with lan_sync.LanSyncServer(
        tmp_path / "host", "Host", bind_host="127.0.0.1", port=0, trusted_path=host_state,
    ) as srv:
        srv.open_pairing()

        def compare(_name: str, _code: str) -> bool:
            assert srv.confirm_pairing(srv.activity.pending_pair_id, False)
            declined.set()
            return True

        with pytest.raises(lan_sync.LanSyncError, match=re.escape(tr("lan_sync.pair_cancelled"))):
            lan_sync.pair_with_peer(_address(srv), compare, trusted_path=client_state)
    assert not lan_sync.list_trusted_peers(client_state)


def test_pairing_waits_for_receiving_device_confirmation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host_state, client_state = tmp_path / "host.json", tmp_path / "client.json"
    monkeypatch.setattr(lan_sync, "PAIR_POLL_SECS", 0.01)
    polled = threading.Event()
    reply = lan_sync._SyncRequestHandler._pair_reply

    def observe(handler, msg):
        result = reply(handler, msg)
        if result[0] == 202:
            polled.set()
        return result

    monkeypatch.setattr(lan_sync._SyncRequestHandler, "_pair_reply", observe)
    with lan_sync.LanSyncServer(
        tmp_path / "host", "Host", bind_host="127.0.0.1", port=0, trusted_path=host_state,
    ) as srv, ThreadPoolExecutor(1) as pool:
        srv.open_pairing()

        def compare(_name: str, code: str) -> bool:
            assert code == srv.activity.pending_sas
            return True

        future = pool.submit(lan_sync.pair_with_peer, _address(srv), compare, trusted_path=client_state)
        try:
            assert polled.wait(5)
            assert not future.done()
            assert not lan_sync.list_trusted_peers(host_state)
            assert not lan_sync.list_trusted_peers(client_state)
            assert srv.confirm_pairing(srv.activity.pending_pair_id, True)
            assert future.result(timeout=5) == srv.device_id
        finally:
            srv.close_pairing()


def test_server_and_client_reject_tls_1_2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "host.json"
    with lan_sync.LanSyncServer(tmp_path / "host", bind_host="127.0.0.1", port=0, trusted_path=path) as srv:
        client_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        client_tls.check_hostname = False
        client_tls.verify_mode = ssl.CERT_NONE
        client_tls.maximum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_connection(("127.0.0.1", srv.port), timeout=2) as raw:
            with pytest.raises(ssl.SSLError, match="PROTOCOL_VERSION"):
                client_tls.wrap_socket(raw)

        cert, key, _ = lan_sync._ensure_device_tls(path)
        old_tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        old_tls.maximum_version = ssl.TLSVersion.TLSv1_2
        old_tls.load_cert_chain(cert, key)
        monkeypatch.setattr(lan_sync._SyncHTTPServer, "_ssl_context", lambda _: old_tls)
        with pytest.raises(lan_sync.LanSyncError, match="PROTOCOL_VERSION"):
            lan_sync.pair_with_peer(_address(srv), _confirm_codes(srv), trusted_path=tmp_path / "client.json")


def test_other_protocol_reports_upgrade_before_pairing_or_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    host_state, client_state = tmp_path / "host.json", tmp_path / "client.json"
    with lan_sync.LanSyncServer(host, bind_host="127.0.0.1", port=0, trusted_path=host_state) as srv:
        peer_id = _pair(srv, client_state)
        paths: list[str] = []

        def old_info(handler):
            paths.append(handler.path)
            handler._send(200, b'{"proto":"deckinstall-sync-v2"}', "application/json")

        monkeypatch.setattr(lan_sync._SyncRequestHandler, "do_GET", old_info)
        error = re.escape(tr("lan_sync.err.version_mismatch"))
        with pytest.raises(lan_sync.LanSyncError, match=error):
            lan_sync.pair_with_peer(_address(srv), _confirm_codes(srv), trusted_path=tmp_path / "new.json")
        with pytest.raises(lan_sync.LanSyncError, match=error):
            lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        assert paths == ["/info", "/info"]
        assert not client.exists()


def test_old_peer_file_is_ignored_and_replaced_without_following_symlinks(tmp_path: Path) -> None:
    state = tmp_path / "peers.json"
    old = {"self_id": "a" * 32, "peers": {"b" * 32: {"device": "Old", "token": "c" * 64}}}
    state.write_text(json.dumps(old))
    address_link = tmp_path / "link.json"
    address_link.symlink_to(state)
    assert lan_sync.list_trusted_peers(state) == {}
    with pytest.raises(lan_sync.LanSyncError, match="symlink"):
        lan_sync.get_self_device_id(address_link)
    assert json.loads(state.read_text()) == old
    own_id = lan_sync.get_self_device_id(state)
    assert json.loads(state.read_text()) == {"version": lan_sync.TRUSTED_PEERS_VERSION, "self_id": own_id, "peers": {}}
    assert state.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(("address", "expected"), [
    ("deck", ("deck", lan_sync.DEFAULT_PORT)),
    ("192.0.2.1:123", ("192.0.2.1", 123)),
    ("[::1]:123", ("::1", 123)),
    ("::1", ("::1", lan_sync.DEFAULT_PORT)),
    ("fe80::1%eth0", ("fe80::1%eth0", lan_sync.DEFAULT_PORT)),
    ("[fe80::1%ETH0.vlan-2_x]:123", ("fe80::1%ETH0.vlan-2_x", 123)),
])
def test_parse_address(address: str, expected: tuple[str, int]) -> None:
    assert lan_sync.parse_address(address) == expected


@pytest.mark.parametrize("address", [
    "", "deck:", "deck:0", "deck:65536", "a/b", "a b", "a@b", "a#b", "[::1]a",
    "fe80::1%", "fe80::1%eth0/next", "fe80::1%eth 0", "fe80::1%eth0@other", "fe80::1%eth0%wlan0",
    "[fe80::1%]:123", "[fe80::1%eth0!]:123", "[fe80::1%éth0]:123",
])
def test_parse_invalid_address(address: str) -> None:
    with pytest.raises(lan_sync.LanSyncError, match=re.escape(tr("lan_sync.err_addr"))):
        lan_sync.parse_address(address)


def test_security_rejects_traversal_and_zipslip(tmp_path: Path) -> None:
    repo_host = tmp_path / "host"
    repo_client = tmp_path / "client"
    _make_rev(repo_host, "kiborg", "11111111111111111111111111111111", b"ok")

    t_host, t_cli = tmp_path / "t_host.json", tmp_path / "t_cli.json"
    with lan_sync.LanSyncServer(repo_host, "Host", bind_host="127.0.0.1", port=0, trusted_path=t_host) as srv:
        peer_id = _pair(srv, t_cli)
        lan_sync.sync_with_peer(peer_id, repo_client, trusted_path=t_cli)
        client_id, context = _credentials(t_cli)

        # Path traversal & zip-slip rejected
        st, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "GET", "/rev/../../etc/passwd",
            context=context, peer_id=client_id, expected_fp=srv.cert_fp,
        )
        assert st == 400

        bad_zip = io.BytesIO()
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr("../escape.txt", "evil")
        st_zip, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "PUT", "/rev/kiborg/bad0bad0bad0bad0bad0bad0bad0bad0",
            context=context, peer_id=client_id, expected_fp=srv.cert_fp, body=bad_zip.getvalue(),
        )
        assert st_zip == 400
        assert not (repo_host / "kiborg" / "revs" / "bad0bad0bad0bad0bad0bad0bad0bad0.zip").exists()

        # Cert fingerprint mismatch rejected
        with pytest.raises(lan_sync.LanSyncError, match="fingerprint"):
            lan_sync._https_request(
                "127.0.0.1", srv.port, "GET", "/manifest",
                context=context, peer_id=client_id, expected_fp="0" * 64,
            )



def test_prepare_lan_replica_publishes_new_local_saves_automatically(tmp_path: Path) -> None:
    from home2play.save_sync import SyncGameTarget

    pfx = tmp_path / "pfx"
    save_file = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "MyGame" / "slot1.sav"
    save_file.parent.mkdir(parents=True)
    save_file.write_bytes(b"hero-progress-v1")

    replica = tmp_path / "lan_replica"
    targets = [SyncGameTarget("Stellar Blade", pfx)]

    first = lan_sync.prepare_lan_replica(targets, replica)
    assert first == (1, ())
    revs = lan_sync.list_repo_revisions(replica)
    assert "stellar-blade" in revs and len(revs["stellar-blade"]) == 1

    # Second call with unchanged saves publishes nothing new and preserves local save
    second = lan_sync.prepare_lan_replica(targets, replica)
    assert second == (0, ())
    assert save_file.read_bytes() == b"hero-progress-v1"


def test_server_copies_saves_played_after_the_window_opened(tmp_path: Path) -> None:
    """Syncing from the other device brings this device's newest save, not the one from opening time."""
    from home2play.save_sync import SyncGameTarget

    pfx = tmp_path / "pfx"
    save_file = pfx / "drive_c" / "users" / "steamuser" / "Documents" / "MyGame" / "slot1.sav"
    save_file.parent.mkdir(parents=True)
    save_file.write_bytes(b"before-playing")
    host, client = tmp_path / "host", tmp_path / "client"
    targets = [SyncGameTarget("Takeover", pfx)]
    lan_sync.prepare_lan_replica(targets, host)  # the window opens

    def refresh() -> tuple[tuple[str, str], ...]:
        return lan_sync.prepare_lan_replica(targets, host)[1]

    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json", refresh_replica=refresh,
    ) as srv:
        save_file.write_bytes(b"after-playing")  # played while the window stayed open
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
    assert result.pulled == 2
    saves = set()
    for rev in (client / "takeover" / "revs").glob("*.zip"):
        with zipfile.ZipFile(rev) as zf:
            saves |= {zf.read(n) for n in zf.namelist() if n.endswith("slot1.sav")}
    assert saves == {b"before-playing", b"after-playing"}


def test_server_refuses_to_serve_old_saves_when_copying_the_current_ones_fails(tmp_path: Path) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    _make_rev(host, "game", "01d001d001d001d001d001d001d001d0", b"old")

    def broken_refresh() -> tuple[tuple[str, str], ...]:
        raise OSError("disk unplugged")

    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json", refresh_replica=broken_refresh,
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        with pytest.raises(lan_sync.LanSyncError, match=re.escape(tr("lan_sync.err.peer_saves_unavailable"))):
            lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
        deadline = time.monotonic() + 2
        while srv.activity.active_requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert srv.begin_outgoing(120)
        srv.end_outgoing()
    assert not lan_sync.list_repo_revisions(client)


def test_security_impersonation_immutable_revs_and_restore_hardening(tmp_path: Path) -> None:
    from home2play.steam_prefixes import restore_entry_blocked

    # 1. Impersonation with same device_id but different TLS cert is rejected by pinned cert_fp
    repo_real = tmp_path / "real"
    repo_rogue = tmp_path / "rogue"
    repo_cli = tmp_path / "cli"
    t_real = tmp_path / "t_real.json"
    t_rogue = tmp_path / "t_rogue.json"
    t_cli = tmp_path / "t_cli.json"
    _make_rev(repo_real, "stella", "11111111111111111111111111111111", b"real-save")

    with lan_sync.LanSyncServer(repo_real, "RealDeck", bind_host="127.0.0.1", port=0, trusted_path=t_real) as real_srv:
        peer_id = _pair(real_srv, t_cli)
        lan_sync.sync_with_peer(peer_id, repo_cli, trusted_path=t_cli)
        client_id, context = _credentials(t_cli)

        # Immutable revision protection: PUT to existing rev_id returns 409 and preserves original
        tampered = io.BytesIO()
        with zipfile.ZipFile(tampered, "w") as zf:
            zf.writestr("save.dat", b"tampered")
        st_conflict, *_ = lan_sync._https_request(
            "127.0.0.1",
            real_srv.port,
            "PUT",
            "/rev/stella/11111111111111111111111111111111",
            context=context,
            peer_id=client_id,
            expected_fp=real_srv.cert_fp,
            body=tampered.getvalue(),
        )
        assert st_conflict == 409
        with zipfile.ZipFile(repo_real / "stella" / "revs" / "11111111111111111111111111111111.zip") as zf:
            assert zf.read("save/save.dat") == b"real-save"

    # A different certificate is rejected even when the saved address is changed to match.
    with lan_sync.LanSyncServer(
        repo_rogue, "RealDeck", bind_host="127.0.0.1", port=0, trusted_path=t_rogue,
    ) as rogue_srv:
        before = lan_sync.list_trusted_peers(t_cli)[peer_id]
        assert lan_sync.edit_trusted_peer_address(peer_id, _address(rogue_srv), t_cli)
        after = lan_sync.list_trusted_peers(t_cli)[peer_id]
        assert after == {**before, "address": _address(rogue_srv)}
        with pytest.raises(lan_sync.LanSyncError, match="fingerprint"):
            lan_sync.sync_with_peer(peer_id, repo_cli, trusted_path=t_cli)

    # 2. Startup folder and dangerous script/plugin suffixes are blocked
    assert restore_entry_blocked(("users", "steamuser", "Start Menu", "Programs", "Startup", "note.txt"), 0) is True
    assert restore_entry_blocked(("users", "steamuser", "Documents", "mod.asi"), 0) is True
    assert restore_entry_blocked(("users", "steamuser", "Documents", "run.hta"), 0) is True
    assert restore_entry_blocked(("users", "steamuser", "Documents", "slot1.sav"), 0) is False


def test_server_tracks_live_activity_and_sync_complete(tmp_path: Path) -> None:
    repo_host = tmp_path / "host"
    repo_cli = tmp_path / "cli"
    t_host = tmp_path / "t_host.json"
    t_cli = tmp_path / "t_cli.json"
    _make_rev(repo_host, "kiborg", "f051f051f051f051f051f051f051f051", b"host-save")
    _make_rev(repo_cli, "stellar-blade", "dec1dec1dec1dec1dec1dec1dec1dec1", b"deck-save")

    with lan_sync.LanSyncServer(repo_host, "Laptop", bind_host="127.0.0.1", port=0, trusted_path=t_host) as srv:
        assert srv.activity.state == "waiting"
        peer_id = _pair(srv, t_cli)
        assert srv.begin_outgoing(120)
        try:
            with pytest.raises(lan_sync.LanSyncError) as error:
                lan_sync.sync_with_peer(peer_id, repo_cli, trusted_path=t_cli)
            assert str(error.value) == lan_sync.tr("lan_sync.err.busy")
            assert srv.stats == (0, 0)
        finally:
            srv.end_outgoing()
        res = lan_sync.sync_with_peer(peer_id, repo_cli, trusted_path=t_cli)
        assert res.pulled == 1 and res.pushed == 1

        act = srv.activity
        assert act.state == "completed"
        assert act.peer_device  # populated from X-Peer-Name / /sync-complete
        assert act.sent == 1
        assert act.recv == 1
        assert "stellar-blade" in act.games_received
        assert "kiborg" in act.games_sent


def test_save_origin_shows_remote_device_and_ludusavi(tmp_path: Path) -> None:
    from home2play.save_sync import SaveArchiveEntry, snapshot_dir_for
    from home2play.ui_dialogs.save_sync_dialog import (
        SaveTarget,
        _format_save_origin,
        build_save_rows,
    )

    t_deck = SaveTarget("Stellar Blade", tmp_path / "pfx1", None, None, None, "deckinstall")
    t_ludu = SaveTarget("Hollow Knight", tmp_path / "pfx2", None, None, None, "deckinstall")
    t_local = SaveTarget("Kiborg", tmp_path / "pfx3", None, None, None, "deckinstall")
    t_steam = SaveTarget("Returnal", tmp_path / "pfx4", None, 1649240, None, "steam")

    archives = [
        SaveArchiveEntry(
            path=tmp_path / "20261130-190000_ludusavi-import.zip",
            kind="save_snapshot",
            label="ludu",
            game_slug=snapshot_dir_for("Hollow Knight", prefix_dir=t_ludu.prefix_dir).name,
            mtime=200.0,
            size_bytes=1024,
        ),
        SaveArchiveEntry(
            path=tmp_path / "20261130-190000_ludusavi-import.zip",
            kind="save_snapshot",
            label="orphan",
            game_slug="old-game",
            mtime=150.0,
            size_bytes=512,
        ),
    ]
    rows = {r.name: r for r in build_save_rows([t_deck, t_ludu, t_local, t_steam], archives)}
    sync_origins = {"stellar-blade": "Valve Galileo"}
    local_dev = "ROG Strix G16"

    assert _format_save_origin(rows["Stellar Blade"], sync_origins, local_dev)[0] == "Valve Galileo"
    assert _format_save_origin(rows["Hollow Knight"], sync_origins, local_dev)[0] == "Ludusavi"
    assert _format_save_origin(rows["old-game"], sync_origins, local_dev)[0] == "Ludusavi"
    assert _format_save_origin(rows["Kiborg"], sync_origins, local_dev)[0] == "ROG Strix G16"
    assert _format_save_origin(rows["Returnal"], sync_origins, local_dev)[0] == "Steam"


def _zip_ok(data: bytes) -> bool:
    """Whether the checks the LAN receiver runs on every revision accept this ZIP."""
    if not 0 < len(data) <= lan_sync.MAX_REV_BYTES:
        return False
    try:
        lan_sync._check_revision_zip(io.BytesIO(data))
    except (lan_sync._RevisionError, OSError):
        return False
    return True


def test_revision_zip_check_rejects_zip_bombs_and_accepts_normal_zip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    normal_data = _valid_rev_bytes("1" * 32, {"slot1.sav": b"normal-save-payload-12345"})
    assert _zip_ok(normal_data) is True

    # Zero-padded saves compress far beyond 200x and must still be accepted (no ratio cap).
    padded_data = _valid_rev_bytes("2" * 32, {"zeros.bin": b"\x00" * (2 * 1024 * 1024)})
    assert _zip_ok(padded_data) is True

    # Entry count limit (> MAX_ZIP_ENTRIES)
    monkeypatch.setattr(lan_sync, "MAX_ZIP_ENTRIES", 3)
    many_buf = io.BytesIO()
    with zipfile.ZipFile(many_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for i in range(4):
            zf.writestr(f"save/f{i}.txt", b"x")
    assert _zip_ok(many_buf.getvalue()) is False

    # Total uncompressed limit (> MAX_ZIP_UNCOMPRESSED_BYTES)
    monkeypatch.setattr(lan_sync, "MAX_ZIP_ENTRIES", 20_000)
    monkeypatch.setattr(lan_sync, "MAX_ZIP_UNCOMPRESSED_BYTES", 100)
    big_buf = io.BytesIO()
    with zipfile.ZipFile(big_buf, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("save/a.bin", b"a" * 60)
        zf.writestr("save/b.bin", b"b" * 60)
    assert _zip_ok(big_buf.getvalue()) is False


def test_slowloris_header_deadline_closes_slow_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    monkeypatch.setattr(lan_sync, "HEADER_DEADLINE_SECS", 0.3)
    repo_host = tmp_path / "host"
    repo_host.mkdir()
    t_host = tmp_path / "t_host.json"

    with lan_sync.LanSyncServer(
        repo_host, "Host", bind_host="127.0.0.1", port=0, trusted_path=t_host
    ) as srv:
        ctx = lan_sync._client_ssl_context()
        raw = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
        tls = ctx.wrap_socket(raw)
        try:
            tls.sendall(b"GET /info HTTP/1.1\r\n")
            closed = False
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline:
                try:
                    tls.sendall(b"X-Slow: 1\r\n")
                    data = tls.recv(1024)
                    if data == b"":
                        closed = True
                        break
                except (OSError, TimeoutError):
                    closed = True
                    break
                time.sleep(0.1)
            assert closed is True
        finally:
            tls.close()


def test_per_ip_connection_limit_rejects_fifth_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(lan_sync, "MAX_ANON_CONNS", lan_sync.MAX_CONNS_PER_IP + 1)

    repo_host = tmp_path / "host"
    repo_host.mkdir()
    t_host = tmp_path / "t_host.json"

    with lan_sync.LanSyncServer(
        repo_host, "Host", bind_host="127.0.0.1", port=0, trusted_path=t_host
    ) as srv:
        ctx = lan_sync._client_ssl_context()
        held: list[socket.socket] = []
        try:
            for _ in range(4):
                s = ctx.wrap_socket(socket.create_connection(("127.0.0.1", srv.port), timeout=2.0))
                # Leave the request pending so the server keeps each connection open.
                held.append(s)

            # 5th simultaneous connection from 127.0.0.1 should be rejected/closed immediately
            fifth_raw = socket.create_connection(("127.0.0.1", srv.port), timeout=2.0)
            fifth: socket.socket | None = None
            try:
                try:
                    fifth = ctx.wrap_socket(fifth_raw)
                    data = fifth.recv(1024)
                    assert data == b""
                except TimeoutError:
                    pytest.fail("The fifth connection stayed open")
                except OSError:
                    pass
            finally:
                if fifth is not None:
                    fifth.close()
                fifth_raw.close()
        finally:
            for s in held:
                s.close()


@pytest.mark.parametrize("anonymous", [False, True], ids=["preauth_pool", "anonymous_pool"])
def test_connection_limits_preserve_paired_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, anonymous: bool,
) -> None:
    if anonymous:
        monkeypatch.setattr(lan_sync, "MAX_CONCURRENT_CONNS", 1)
        monkeypatch.setattr(lan_sync, "MAX_HANDSHAKES", 1)
    capacity = lan_sync.MAX_ANON_CONNS if anonymous else lan_sync.MAX_PREAUTH_CONNS
    request_waiting: Queue[int] = Queue()
    release_requests = threading.Event()
    trusted_path = tmp_path / "trusted.json"
    peer_id, peer_state = "a" * 32, tmp_path / "peer.json"
    peer_cert, _, _ = lan_sync._ensure_device_tls(peer_state)
    lan_sync._save_trusted_peer(peer_id, "Peer", peer_cert.read_text(), "127.0.0.1", trusted_path)
    peer_der = ssl.PEM_cert_to_DER_cert(peer_cert.read_text())

    def init_http_server(server: lan_sync._SyncHTTPServer, _address: object, handler_class: type) -> None:
        server.RequestHandlerClass = handler_class

    def run_worker(server: lan_sync._SyncHTTPServer, sock: Mock, address: tuple[str, int]) -> None:
        server.process_request_thread(sock, address)

    # Exercise HTTP parsing, authentication and admission without opening a real socket.
    monkeypatch.setattr(lan_sync.http.server.ThreadingHTTPServer, "__init__", init_http_server)
    monkeypatch.setattr(lan_sync.http.server.ThreadingHTTPServer, "process_request", run_worker)
    tls = Mock()
    tls.wrap_socket.side_effect = lambda sock, **_: sock
    repo = tmp_path / "repo"
    repo.mkdir()
    identity = lan_sync._ensure_device_tls(trusted_path)
    server = lan_sync._SyncHTTPServer(
        ("127.0.0.1", 0), repo, "Host", "c" * 32, identity, trusted_path=trusted_path,
    )
    monkeypatch.setattr(server, "_ssl_context", lambda: tls)

    def request(
        path: str, source: int, *, slow_body: bool = False, fail_tls: bool = False,
    ) -> int | None:
        method, body = ("POST", b"[]") if path == "/pair" else ("GET", b"")
        paired = not anonymous or path == "/manifest"
        peer_header = f"X-Peer-Id: {peer_id}\r\n" if paired else ""
        headers = (
            f"{method} {path} HTTP/1.0\r\nContent-Length: {len(body)}\r\n"
            f"X-home2play-Protocol: {lan_sync.PROTO_VERSION}\r\n{peer_header}\r\n"
        ).encode()

        def slow_stream():
            split = len(headers) - 2 if anonymous else len(headers)
            yield headers[:split]
            request_waiting.put(source)
            release_requests.wait(timeout=10)
            yield headers[split:] + body
            yield b""

        response = io.BytesIO()
        sock = Mock()
        sock.sendall.side_effect = response.write
        sock.getpeercert.return_value = peer_der if paired else None
        if fail_tls:
            sock.do_handshake.side_effect = ssl.SSLError("handshake failed")
        if slow_body:
            sock.makefile.return_value.read1.side_effect = slow_stream()
        else:
            sock.makefile.return_value = io.BytesIO(headers + body)
        server.process_request(sock, (f"127.0.0.{source}", 12345))
        sock.close.assert_called()
        wire = response.getvalue()
        return int(wire.split(maxsplit=2)[1]) if wire else None

    if anonymous:
        assert request("/info", 2, fail_tls=True) is None
        assert server.active_ip_conns == {}
        assert server.active_tls_sockets == set()

    with ThreadPoolExecutor(max_workers=capacity) as pool:
        pending = []
        try:
            for index in range(capacity):
                source = 2 + index // lan_sync.MAX_CONNS_PER_IP
                pending.append(pool.submit(request, "/pair", source, slow_body=True))
                assert request_waiting.get(timeout=3) == source
            expected_overflow = None if anonymous else 503
            assert request("/pair", 4) == expected_overflow
            assert request("/info", 4) == expected_overflow
            assert request("/manifest", 4) == 200
        finally:
            release_requests.set()
        assert all(future.result(timeout=5) == 400 for future in pending)
        assert request("/info", 4) == 200


def test_put_returns_507_on_low_disk_or_session_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo_host = tmp_path / "host"
    repo_cli = tmp_path / "cli"
    repo_host.mkdir()
    _make_rev(repo_cli, "kiborg", "c101c101c101c101c101c101c101c101", b"payload-1")
    _make_rev(repo_cli, "kiborg", "c102c102c102c102c102c102c102c102", b"payload-2")

    t_host, t_cli = tmp_path / "t_host.json", tmp_path / "t_cli.json"
    with lan_sync.LanSyncServer(
        repo_host, "Host", bind_host="127.0.0.1", port=0, trusted_path=t_host
    ) as srv:
        zip_bytes = (repo_cli / "kiborg" / "revs" / "c101c101c101c101c101c101c101c101.zip").read_bytes()
        peer_id = _pair(srv, t_cli)
        lan_sync.sync_with_peer(peer_id, tmp_path / "empty", trusted_path=t_cli)
        client_id, context = _credentials(t_cli)

        # Simulate disk below MIN_FREE_DISK_BYTES
        monkeypatch.setattr(lan_sync, "_free_disk_bytes", lambda _p: lan_sync.MIN_FREE_DISK_BYTES)
        st, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "PUT", "/rev/kiborg/c101c101c101c101c101c101c101c101",
            context=context, peer_id=client_id, expected_fp=srv.cert_fp, body=zip_bytes,
        )
        assert st == 507
        result = lan_sync.sync_with_peer(peer_id, repo_cli, trusted_path=t_cli)
        assert result.failures == (("kiborg", "disk_full"),)
        assert srv.activity.failures == result.failures

        # Restore disk space, test per-peer session quota
        monkeypatch.setattr(lan_sync, "_free_disk_bytes", lambda _p: 10 * 1024 * 1024 * 1024)
        monkeypatch.setattr(lan_sync, "MAX_PEER_SESSION_BYTES", len(zip_bytes))
        result = lan_sync.sync_with_peer(peer_id, repo_cli, trusted_path=t_cli)
        assert result.pushed == 1
        assert result.failures == (("kiborg", "quota"),)
        assert srv.activity.state == "completed"
        assert srv.activity.failures == result.failures
        assert (repo_host / "kiborg" / "revs" / "c101c101c101c101c101c101c101c101.zip").is_file()
        assert not (repo_host / "kiborg" / "revs" / "c102c102c102c102c102c102c102c102.zip").exists()



def test_put_body_that_differs_from_declared_sha256_is_rejected(tmp_path: Path) -> None:
    repo_host, repo_client = tmp_path / "host", tmp_path / "client"
    _make_rev(repo_host, "kiborg", "11111111111111111111111111111111", b"ok")
    t_host, t_cli = tmp_path / "t_host.json", tmp_path / "t_cli.json"
    with lan_sync.LanSyncServer(repo_host, "Host", bind_host="127.0.0.1", port=0, trusted_path=t_host) as srv:
        peer_id = _pair(srv, t_cli)
        lan_sync.sync_with_peer(peer_id, repo_client, trusted_path=t_cli)
        client_id, context = _credentials(t_cli)

        def _zip(payload: bytes) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("save.dat", payload)
            return buf.getvalue()

        original, swapped = _zip(b"AAAA"), _zip(b"BBBB")
        assert len(original) == len(swapped) and original != swapped
        path = "/rev/kiborg/5a005a005a005a005a005a005a005a00"
        declared = hashlib.sha256(original).hexdigest()
        conn = http.client.HTTPSConnection("127.0.0.1", srv.port, context=context, timeout=15)
        try:
            conn.request("PUT", path, body=swapped, headers={
                "X-home2play-Protocol": lan_sync.PROTO_VERSION, "X-SHA256": declared, "X-Peer-Id": client_id,
                "Content-Length": str(len(swapped)),
            })
            status = conn.getresponse().status
        finally:
            conn.close()
        assert status == 400
        assert not (repo_host / "kiborg" / "revs" / "5a005a005a005a005a005a005a005a00.zip").exists()


def test_received_revision_is_flushed_before_and_after_it_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from home2play import save_sync_repo

    source = _make_rev(tmp_path / "source", "kiborg", "11111111111111111111111111111111", b"save")
    data = source.read_bytes()
    target = tmp_path / "dest" / "kiborg" / "revs" / "11111111111111111111111111111111.zip"
    calls: list[str] = []

    def fsync(_fd: int) -> None:
        assert not target.exists()
        calls.append("file")

    def fsync_dir(path: Path, directory: bool = False) -> None:
        assert directory and target.read_bytes() == data
        calls.append(path.name)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(save_sync_repo, "_fsync_path", fsync_dir)
    digest = hashlib.sha256(data).hexdigest()
    assert lan_sync._receive_revision(target, len(data), digest, io.BytesIO(data).read)
    assert calls == ["file", "revs", "kiborg"]
    assert not lan_sync._receive_revision(target, 5, "", io.BytesIO(b"other").read)
    assert target.read_bytes() == data


def test_duplicate_revision_manifests_cannot_dodge_the_entry_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    from home2play import save_sync_repo

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf, warnings.catch_warnings():
        warnings.simplefilter("ignore")  # duplicate names
        for _ in range(5):
            zf.writestr(save_sync_repo.REV_MANIFEST, b"{}")
    monkeypatch.setattr(lan_sync, "MAX_ZIP_ENTRIES", 10)
    assert _zip_ok(buf.getvalue()) is False
    one = _valid_rev_bytes("1" * 32, {"users/steamuser/Documents/a.sav": b"x"})
    assert _zip_ok(one) is True


def _make_stored_rev(repo: Path, game: str, size: int, *, game_name: str = "") -> Path:
    from home2play import save_sync_repo

    rev_id = "1" * 32
    path = repo / game / "revs" / f"{rev_id}.zip"
    path.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    if size > 0:
        h.update(f"save.dat\0{size}\0".encode())
    remaining = size
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        with zf.open("save/save.dat", "w") as save:
            while remaining:
                count = min(remaining, 1024 * 1024)
                chunk = os.urandom(count)
                save.write(chunk)
                h.update(chunk)
                remaining -= count
        manifest: dict[str, object] = {
            "format": save_sync_repo.FORMAT,
            "rev_id": rev_id,
            "parents": [],
            "content_digest": h.hexdigest(),
            "file_count": 1 if size > 0 else 0,
            "uncompressed_bytes": size,
            "created_at": 1700000000.0,
        }
        if game_name:
            manifest["game_name"] = game_name
        zf.writestr(save_sync_repo.REV_MANIFEST, json.dumps(manifest, ensure_ascii=False))
    return path


def test_large_revisions_stream_both_ways_with_bounded_memory(tmp_path: Path) -> None:
    from home2play.fsutil import file_sha256

    host, client = tmp_path / "host", tmp_path / "client"
    size = 300 * 1024 * 1024
    host_rev = _make_stored_rev(host, "host-game", size)
    client_rev = _make_stored_rev(client, "client-game", size)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        tracemalloc.start()
        try:
            peer_id = _pair(srv, tmp_path / "client.json")
            result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    assert not result.failures
    assert result.pulled == result.pushed == 1
    assert peak < size // 3
    assert file_sha256(client / host_rev.relative_to(host)) == file_sha256(host_rev)
    assert file_sha256(host / client_rev.relative_to(client)) == file_sha256(client_rev)


@pytest.mark.parametrize("large_first", [True, False])
@pytest.mark.parametrize("limit", ["MAX_REV_BYTES", "MAX_ZIP_UNCOMPRESSED_BYTES", "MAX_ZIP_FILE_BYTES"])
def test_oversize_game_does_not_block_other_games(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, large_first: bool, limit: str,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    large, small = ("a-large", "z-small") if large_first else ("z-large", "a-small")
    _make_stored_rev(host, f"{large}-host", 4096)
    _make_stored_rev(client, f"{large}-client", 4096)
    _make_rev(host, f"{small}-host", "11111111111111111111111111111111", b"host save")
    _make_rev(client, f"{small}-client", "11111111111111111111111111111111", b"client save")
    monkeypatch.setattr(lan_sync, limit, 2048)

    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
        assert srv.activity.state == "completed"
        assert set(srv.activity.failures) == set(result.failures)
    assert set(result.failures) == {(f"{large}-host", "too_large"), (f"{large}-client", "too_large")}
    assert result.pulled == result.pushed == 1
    assert list(lan_sync.list_repo_revisions(host)) == sorted([
        f"{large}-host", f"{small}-client", f"{small}-host",
    ])
    assert list(lan_sync.list_repo_revisions(client)) == sorted([
        f"{large}-client", f"{small}-client", f"{small}-host",
    ])
    assert not list(tmp_path.rglob("*.tmp"))


def test_interrupted_put_discards_temporary_revision(tmp_path: Path) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    client_state = tmp_path / "client.json"
    data = _make_stored_rev(tmp_path / "source", "game", 2 * 1024 * 1024).read_bytes()

    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, client_state)
        lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        client_id, context = _credentials(client_state)
        path = "/rev/game/11111111111111111111111111111111"
        digest = hashlib.sha256(data).hexdigest()
        conn = http.client.HTTPSConnection("127.0.0.1", srv.port, context=context, timeout=5)
        revs_dir = host / "game" / "revs"
        try:
            conn.request("PUT", path, body=data[:len(data) // 2], headers={
                "X-home2play-Protocol": lan_sync.PROTO_VERSION, "X-SHA256": digest, "X-Peer-Id": client_id,
                "Content-Length": str(len(data)),
            })
            deadline = time.monotonic() + 5
            while not list(revs_dir.glob("*.tmp")) and time.monotonic() < deadline:
                time.sleep(0.01)
            assert list(revs_dir.glob("*.tmp"))
            assert not list(revs_dir.glob("*.zip"))
        finally:
            conn.close()
        deadline = time.monotonic() + 5
        while not srv.activity.failures and time.monotonic() < deadline:
            time.sleep(0.01)
        assert srv.activity.failures == (("game", "transfer"),)
        assert not list(revs_dir.iterdir())


@pytest.mark.parametrize("changed_body", [False, True], ids=["interrupted", "hash_mismatch"])
def test_failed_get_discards_temporary_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_body: bool,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    _make_stored_rev(host, "broken", 4 * 1024)
    _make_rev(host, "working", "11111111111111111111111111111111", b"works")
    send_response = lan_sync._SyncRequestHandler._send

    def send(handler, status, body=b"", content_type="", *, revision=None):
        if handler.path == "/rev/broken/11111111111111111111111111111111":
            length, digest, source = revision
            data = source.read()
            altered = data[:-1] + bytes([data[-1] ^ 1]) if changed_body else data[:len(data) // 2]
            revision = (length, digest, io.BytesIO(altered))
        return send_response(handler, status, body, content_type, revision=revision)

    monkeypatch.setattr(lan_sync._SyncRequestHandler, "_send", send)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
        assert srv.activity.state == "completed"
        assert srv.activity.failures == result.failures
    assert result.failures == (("broken", "hash_mismatch" if changed_body else "transfer"),)
    assert result.pulled == 1
    assert not list((client / "broken" / "revs").iterdir())
    assert (client / "working" / "revs" / "11111111111111111111111111111111.zip").is_file()


@pytest.mark.parametrize("direction", ["pull", "push"])
def test_low_disk_space_only_fails_affected_game(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, direction: str,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    sender, receiver = (host, client) if direction == "pull" else (client, host)
    _make_stored_rev(sender, "a-no-room", 8 * 1024 * 1024, game_name="A Game Without Room")
    _make_rev(sender, "small", "11111111111111111111111111111111", b"fits")
    _make_rev(receiver, "return", "11111111111111111111111111111111", b"still sends back")

    def free_disk(path: Path) -> int:
        if receiver in path.parents and "a-no-room" in path.parts:
            return lan_sync.MIN_FREE_DISK_BYTES
        return 16 * 1024**3

    monkeypatch.setattr(lan_sync, "_free_disk_bytes", free_disk)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
        assert srv.activity.state == "completed"
        assert srv.activity.failures == (("a-no-room", "disk_full"),)
        assert dict(srv.activity.game_names)["a-no-room"] == "A Game Without Room"
    if direction == "pull":
        assert dict(result.peer_game_names)["a-no-room"] == "A Game Without Room"
    assert result.failures == (("a-no-room", "disk_full"),)
    assert result.pulled == result.pushed == 1
    assert set(lan_sync.list_repo_revisions(receiver)) == {"small", "return"}
    assert not list(receiver.rglob("*.tmp"))


def test_pull_session_quota_is_cumulative_and_does_not_block_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    _make_stored_rev(host, "a-too-big-for-budget", 4096)
    fits = _make_stored_rev(host, "b-fits", 1024)
    _make_rev(host, "c-no-budget-left", "11111111111111111111111111111111", b"still over quota")
    _make_rev(client, "uploaded", "11111111111111111111111111111111", b"push has a separate receive budget")
    monkeypatch.setattr(lan_sync, "MAX_PEER_SESSION_BYTES", fits.stat().st_size)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
        assert srv.activity.failures == result.failures
    assert result.failures == (("a-too-big-for-budget", "quota"), ("c-no-budget-left", "quota"))
    assert result.pulled == result.pushed == 1
    assert set(lan_sync.list_repo_revisions(client)) == {"b-fits", "uploaded"}
    assert not list(client.rglob("*.tmp"))


def test_manifest_running_metadata_is_available_before_transfer_and_separate_from_revisions(tmp_path: Path) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    _make_rev(host, "playing", "11111111111111111111111111111111", b"save")
    client_state = tmp_path / "client.json"
    seen: list[tuple[str, ...]] = []

    def before_transfer(running: tuple[str, ...]) -> None:
        assert not lan_sync.list_repo_revisions(client)
        seen.append(running)

    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
        running_slugs=lambda: ["playing", "running-without-revision"],
    ) as srv:
        peer_id = _pair(srv, client_state)
        result = lan_sync.sync_with_peer(
            peer_id, client, trusted_path=client_state, on_peer_running=before_transfer,
        )
        client_id, context = _credentials(client_state)
        status, body, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "GET", "/manifest", context=context, peer_id=client_id, expected_fp=srv.cert_fp,
        )
    assert result.peer_running == ("playing", "running-without-revision")
    assert seen == [result.peer_running]
    assert status == 200
    manifest = json.loads(body)
    assert manifest["_running"] == {"slugs": ["playing", "running-without-revision"]}
    assert {
        game: revisions for game, revisions in manifest.items()
        if isinstance(game, str) and isinstance(revisions, list)
    } == {"playing": ["11111111111111111111111111111111"]}


def test_lan_running_linked_game_requires_confirmation_before_pull(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = tmp_path / "host"
    _make_rev(host, "original-game", "11111111111111111111111111111111", b"save")
    prefix = tmp_path / "Prefixes" / "uid"
    prefix.mkdir(parents=True)
    save_sync._record_sync_link(prefix, host, None, "Renamed Game", "original-game", "save-id")
    target = save_sync.SyncGameTarget("Renamed Game", prefix)
    proc = tmp_path / "proc"
    (proc / "123").mkdir(parents=True)
    env = proc / "123" / "environ"
    env.write_bytes(b"WINEPREFIX=" + os.fsencode(prefix) + b"\0")
    monkeypatch.setattr(play_monitor, "_PROC_ROOT", str(proc))

    request = Mock(path="/manifest")
    request.server.repo_root = host
    request.server.running_slugs = lambda: lan_sync_dialog._running_target_slugs([target], host)
    request._authenticate.return_value = True
    lan_sync._SyncRequestHandler.do_GET(request)
    status, body, *_ = request._send.call_args.args
    assert status == 200
    slugs = json.loads(body)["_running"]["slugs"]
    assert slugs == ["original-game"]
    env.unlink()
    item = save_sync.SyncPlanItem("Renamed Game", "original-game", prefix, "PULL", "")
    running = dict.fromkeys(slugs, "Other PC")
    messages: list[str] = []

    def decline(message: str) -> bool:
        messages.append(message)
        return False

    proceed, _ = save_sync_dialog._confirm_sync_game(
        item, sending=False, local_device="This PC", peer_running=running, confirm=decline,
    )
    assert not proceed
    assert messages == [tr("lan_sync.peer_running", name="Renamed Game", device="Other PC")]
    messages.clear()

    def accept_remote_then_launch_locally(message: str) -> bool:
        if not messages:
            env.write_bytes(b"WINEPREFIX=" + os.fsencode(prefix) + b"\0")
            messages.append(message)
            return True
        return decline(message)

    proceed, _ = save_sync_dialog._confirm_sync_game(
        item, sending=False, local_device="This PC", peer_running=running, confirm=accept_remote_then_launch_locally,
    )
    assert not proceed
    assert messages == [
        tr("lan_sync.peer_running", name="Renamed Game", device="Other PC"),
        tr("save_sync.local_running", name="Renamed Game", device="This PC"),
    ]


def test_lan_startup_removes_only_stale_revision_temps(tmp_path: Path) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    for root in (host, client):
        revs = root / "game" / "revs"
        revs.mkdir(parents=True)
        for name in (".lan-aaabbb00.tmp", ".lan-cccddd00.tmp", ".11111111111111111111111111111111.aabbccdd.tmp", "unrelated.tmp"):
            (revs / name).touch()
        for name in (".lan-aaabbb00.tmp", ".11111111111111111111111111111111.aabbccdd.tmp", "unrelated.tmp"):
            os.utime(revs / name, (0, 0))
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
    for root in (host, client):
        assert {file.name for file in (root / "game" / "revs").iterdir()} == {
            ".lan-cccddd00.tmp", "unrelated.tmp",
        }


def test_prepare_lan_replica_reports_push_failure_and_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from home2play import save_sync

    targets = [save_sync.SyncGameTarget(name, tmp_path / name) for name in ("Broken Game", "Other Game")]
    for target in targets:
        save = target.prefix_dir / "drive_c" / "users" / "steamuser" / "Documents" / "slot1.sav"
        save.parent.mkdir(parents=True)
        save.write_bytes(b"save")
    push = save_sync.push_game_saves

    def push_one(game_name, *args, **kwargs):
        if game_name == "Broken Game":
            raise RuntimeError("local save changed on disk")
        return push(game_name, *args, **kwargs)

    monkeypatch.setattr(save_sync, "push_game_saves", push_one)
    replica = tmp_path / "replica"
    assert lan_sync.prepare_lan_replica(targets, replica) == (1, (("broken-game", "prepare"),))
    assert set(lan_sync.list_repo_revisions(replica)) == {"other-game"}


def test_pull_budget_survives_restarts_and_prunes_expired_peers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    host_state, client_state = tmp_path / "host.json", tmp_path / "client.json"
    quota_entries: dict[tuple[str, str], lan_sync._PullQuota] = {}
    monkeypatch.setattr(lan_sync, "_pull_session_bytes", quota_entries)
    other_peer = ("1" * 32, "2" * 32)
    quota_entries[other_peer] = lan_sync._PullQuota(expires_at=time.monotonic() + 20 * 60, used=128)
    first = _make_stored_rev(host, "first-save", 1024)
    monkeypatch.setattr(lan_sync, "MAX_PEER_SESSION_BYTES", first.stat().st_size)
    with lan_sync.LanSyncServer(host, bind_host="127.0.0.1", port=0, trusted_path=host_state) as srv:
        peer_id = _pair(srv, client_state)
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        assert result.pulled == 1 and not result.failures
        later = _make_stored_rev(host, "later-save", 128)
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        assert result.pulled == 0 and result.failures == (("later-save", "quota"),)
        assert not (client / later.relative_to(host)).exists()

    with lan_sync.LanSyncServer(host, bind_host="127.0.0.1", port=0, trusted_path=host_state) as srv:
        assert lan_sync.edit_trusted_peer_address(peer_id, _address(srv), client_state)
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        assert result.pulled == 0 and result.failures == (("later-save", "quota"),)
        assert other_peer in quota_entries

        monotonic = time.monotonic
        monkeypatch.setattr(lan_sync.time, "monotonic", lambda: monotonic() + 6 * 60 * 60 + 1)
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        assert result.pulled == 1 and not result.failures
        assert len(quota_entries) == 1 and other_peer not in quota_entries
    assert (client / later.relative_to(host)).is_file()


def test_revision_work_and_continuous_transfer_can_outlast_control_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    _make_stored_rev(host, "host-game", 12 * 1024)
    _make_stored_rev(client, "client-game", 12 * 1024)
    revision_hash = lan_sync._revision_hash
    check_zip = lan_sync._check_revision_zip
    monkeypatch.setattr(lan_sync, "TRANSFER_IDLE_SECS", 0.8)

    def slow_hash(source):
        time.sleep(0.9)
        return revision_hash(source)

    def slow_check(source, **kwargs):
        time.sleep(0.9)
        check_zip(source, **kwargs)

    def gradual_send(source, length, sock):
        while length:
            chunk = source.read(min(length, 1024))
            assert chunk
            sock.sendall(chunk)
            length -= len(chunk)
            if length:
                time.sleep(0.1)

    monkeypatch.setattr(lan_sync, "_revision_hash", slow_hash)
    monkeypatch.setattr(lan_sync, "_check_revision_zip", slow_check)
    monkeypatch.setattr(lan_sync, "_send_revision", gradual_send)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json", timeout=0.8)
    assert not result.failures
    assert result.pulled == result.pushed == 1


def test_revision_requests_resume_activity_and_keep_totals_from_all_peers(tmp_path: Path) -> None:
    host, client_a = tmp_path / "host", tmp_path / "client-a"
    host_state, a_state = tmp_path / "host.json", tmp_path / "a.json"
    _make_rev(host, "host-game", "11111111111111111111111111111111", b"from host")
    upload = _make_rev(tmp_path / "client-b", "client-game", "11111111111111111111111111111111", b"from client").read_bytes()

    with lan_sync.LanSyncServer(host, bind_host="127.0.0.1", port=0, trusted_path=host_state) as srv:
        peer_id = _pair(srv, a_state)
        result = lan_sync.sync_with_peer(peer_id, client_a, trusted_path=a_state)
        assert result.pulled == 1 and srv.activity.state == "completed"
        a_id, a_context = _credentials(a_state)
        b_state = tmp_path / "b.json"
        _pair(srv, b_state)
        client_b_id, b_context = _credentials(b_state)

        status, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "GET", "/rev/missing-game/11111111111111111111111111111111",
            context=a_context, peer_id=a_id, expected_fp=srv.cert_fp,
        )
        assert status == 404
        assert srv.activity.state == "syncing"

        status, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "POST", "/sync-complete", body=b"{}",
            context=b_context, peer_id=client_b_id, expected_fp=srv.cert_fp,
        )
        assert status == 200 and srv.activity.state == "completed"

        status, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "PUT", "/rev/client-game/11111111111111111111111111111111", body=upload,
            context=b_context, peer_id=client_b_id, expected_fp=srv.cert_fp,
        )
        activity = srv.activity
        assert status == 201 and activity.state == "syncing"
        assert activity.failures == (("missing-game", "missing"),)
        assert (activity.sent, activity.recv) == (1, 1)
        assert activity.games_sent == ("host-game",)
        assert activity.games_received == ("client-game",)


@pytest.mark.parametrize(
    "manifests",
    [(b"{}", b"{}"), (b"{invalid JSON",), (b" " * (64 * 1024) + b"{}",)],
    ids=["duplicate", "malformed-json", "oversize-manifest"],
)
def test_invalid_revision_manifest_is_rejected(manifests: tuple[bytes, ...]) -> None:
    from home2play.save_sync_repo import REV_MANIFEST

    source = io.BytesIO()
    with zipfile.ZipFile(source, "w") as zf, warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # Duplicate revision manifest.
        zf.writestr("save.dat", b"save")
        for manifest in manifests:
            zf.writestr(REV_MANIFEST, manifest)
    with pytest.raises(lan_sync._RevisionError) as exc:
        lan_sync._check_revision_zip(source)
    assert exc.value.reason == "invalid_zip"


def test_sync_complete_bounds_report_size_and_preserves_local_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    client_state = tmp_path / "client.json"
    for i in range(205):
        _make_rev(client, f"{i:03d}-" + "x" * 124, "11111111111111111111111111111111", b"too large", game_name="🂡" * 256)
    monkeypatch.setattr(lan_sync, "MAX_REV_BYTES", 256)

    reports: list[bytes] = []
    request = lan_sync._https_request

    def observe(host, port, method, path, **kwargs):
        if path == "/sync-complete":
            reports.append(kwargs["body"])
        return request(host, port, method, path, **kwargs)

    monkeypatch.setattr(lan_sync, "_https_request", observe)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, client_state)
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        assert len(result.failures) == 205
        assert len(reports) == 1 and len(reports[0]) <= 256 * 1024
        report = json.loads(reports[0])
        expected = result.failures[:200]
        assert report["failures"] == [list(pair) for pair in expected]
        assert "game_names" not in report
        assert srv.activity.state == "completed" and srv.activity.failures == expected

        # An oversized declared body must be rejected immediately, even with no body bytes arriving.
        conn = http.client.HTTPSConnection(
            "127.0.0.1", srv.port, context=lan_sync._client_ssl_context(), timeout=2.0,
        )
        try:
            conn.request("POST", "/sync-complete", headers={"Content-Length": str(256 * 1024 + 1)})
            assert conn.getresponse().status == 400
        finally:
            conn.close()


def _wait_for(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert condition()


def test_manifest_survives_running_slugs_and_game_name_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    _make_rev(host, "game", "11111111111111111111111111111111", b"save")

    def broken_running() -> list[str]:
        raise RuntimeError("proc scan failed")

    def broken_names(*_args: object) -> dict[str, str]:
        raise RuntimeError("zip exploded")

    monkeypatch.setattr(lan_sync, "_game_names", broken_names)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
        running_slugs=broken_running,
    ) as srv:
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
    assert result.pulled == 1 and result.peer_running == () and result.peer_game_names == ()


def test_game_names_are_cached_per_revision_file_and_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def make(name: str) -> None:
        _make_rev(tmp_path, "game", "11111111111111111111111111111111", b"save", game_name=name)

    reads: list[object] = []
    read_manifest = lan_sync.save_sync_repo._read_manifest

    def counting(zf: zipfile.ZipFile) -> dict[str, object]:
        reads.append(zf)
        return read_manifest(zf)

    monkeypatch.setattr(lan_sync.save_sync_repo, "_read_manifest", counting)
    make("Old Name")
    revs = {"game": ["11111111111111111111111111111111"]}
    assert lan_sync._game_names(tmp_path, revs) == {"game": "Old Name"}
    assert lan_sync._game_names(tmp_path, revs) == {"game": "Old Name"}
    assert len(reads) == 1
    (tmp_path / "game" / "revs" / "11111111111111111111111111111111.zip").unlink()
    make("N" * 500)
    assert lan_sync._game_names(tmp_path, revs) == {"game": "N" * 200}
    assert len(reads) == 2


def test_game_name_reports_are_capped_in_count_and_length(tmp_path: Path) -> None:
    raw = {f"game-{i}": "x" * 500 for i in range(6000)}
    names = lan_sync._read_game_names(raw)
    assert len(names) == 5000 and all(len(name) == 200 for name in names.values())
    with lan_sync.LanSyncServer(
        tmp_path / "host", bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        assert srv._httpd is not None
        srv._httpd.record_activity(game_names=raw)
        srv._httpd.record_activity(game_names={"late-game": "y" * 500, "game-1": "z" * 500})
        recorded = dict(srv.activity.game_names)
    assert len(recorded) == 5000 and "late-game" not in recorded
    assert recorded["game-1"] == "z" * 200 and all(len(name) <= 200 for name in recorded.values())


def test_revision_hash_is_cached_until_the_file_changes_and_cache_is_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    client_state = tmp_path / "client.json"
    rev = _make_rev(host, "game", "11111111111111111111111111111111", b"save")
    for i in range(2, 5):
        _make_rev(host, f"extra-{i}", "11111111111111111111111111111111", b"save %d" % i)
    hashed: list[object] = []
    revision_hash = lan_sync._revision_hash

    def counting(source):
        hashed.append(source)
        return revision_hash(source)

    monkeypatch.setattr(lan_sync, "_revision_hash", counting)
    monkeypatch.setattr(lan_sync, "REVISION_CACHE_ENTRIES", 3)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, client_state)
        lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        assert len(hashed) == 4  # one per revision pulled by the first client
        client_id, context = _credentials(client_state)
        assert srv._httpd is not None and len(srv._httpd.revision_hashes) == 3
        before = len(hashed)
        for _ in range(2):
            status, *_ = lan_sync._https_request(
                "127.0.0.1", srv.port, "GET", "/rev/extra-4/11111111111111111111111111111111",
                context=context, peer_id=client_id, expected_fp=srv.cert_fp,
            )
            assert status == 200
        assert len(hashed) == before  # extra-4 was the newest cached entry

        rev.unlink()
        _make_rev(host, "game", "11111111111111111111111111111111", b"changed save contents")
        status, *_ = lan_sync._https_request(
            "127.0.0.1", srv.port, "GET", "/rev/game/11111111111111111111111111111111",
            context=context, peer_id=client_id, expected_fp=srv.cert_fp,
        )
        assert status == 200 and len(hashed) == before + 1


def test_upload_total_deadline_aborts_trickling_put_and_releases_quota(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    client_state = tmp_path / "client.json"
    data = _make_stored_rev(tmp_path / "source", "game", 2 * 1024 * 1024).read_bytes()
    monkeypatch.setattr(lan_sync, "TRANSFER_BASE_SECS", 0.6)
    monkeypatch.setattr(lan_sync, "TRANSFER_MIN_BYTES_PER_SEC", 10**12)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, client_state)
        lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        client_id, context = _credentials(client_state)
        path = "/rev/game/11111111111111111111111111111111"
        digest = hashlib.sha256(data).hexdigest()

        def trickle() -> object:
            for i in range(30):  # Each pause is far below the idle limit; only the total deadline can stop it.
                yield data[i * 100:(i + 1) * 100]
                time.sleep(0.1)

        conn = http.client.HTTPSConnection("127.0.0.1", srv.port, context=context, timeout=5)
        try:
            conn.request("PUT", path, body=trickle(), headers={
                "X-home2play-Protocol": lan_sync.PROTO_VERSION, "X-SHA256": digest, "X-Peer-Id": client_id,
                "Content-Length": str(len(data)),
            })
        except OSError:
            pass  # The host hangs up once the deadline passes.
        finally:
            conn.close()
        _wait_for(lambda: bool(srv.activity.failures))
        assert srv.activity.failures == (("game", "transfer"),)
        assert not list((host / "game" / "revs").iterdir())
        assert srv._httpd is not None and srv._httpd.peer_bytes_uploaded[client_id] == 0


def test_active_requests_count_open_transfers(tmp_path: Path) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    client_state = tmp_path / "client.json"
    data = _make_stored_rev(tmp_path / "source", "game", 2 * 1024 * 1024).read_bytes()
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        peer_id = _pair(srv, client_state)
        lan_sync.sync_with_peer(peer_id, client, trusted_path=client_state)
        # The server thread decrements after the client already has the response: wait for it.
        deadline = time.monotonic() + 5
        while srv.activity.active_requests and time.monotonic() < deadline:
            time.sleep(0.01)
        assert srv.activity.active_requests == 0
        client_id, context = _credentials(client_state)
        path = "/rev/game/11111111111111111111111111111111"
        digest = hashlib.sha256(data).hexdigest()
        conn = http.client.HTTPSConnection("127.0.0.1", srv.port, context=context, timeout=5)
        try:
            conn.request("PUT", path, body=data[:1000], headers={
                "X-home2play-Protocol": lan_sync.PROTO_VERSION, "X-SHA256": digest, "X-Peer-Id": client_id,
                "Content-Length": str(len(data)),
            })
            _wait_for(lambda: srv.activity.active_requests == 1)
            assert srv.activity.state == "syncing"
        finally:
            conn.close()
        _wait_for(lambda: srv.activity.active_requests == 0)
        assert srv.activity.state == "syncing"


@pytest.mark.parametrize("failing", ["iterdir", "glob"])
def test_revision_temp_cleanup_errors_never_block_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str,
) -> None:
    host, client = tmp_path / "host", tmp_path / "client"
    _make_rev(host, "game", "11111111111111111111111111111111", b"save")
    original = getattr(Path, failing)

    def guarded(self: Path, *args: object):
        if (failing == "iterdir" and self == host) or (failing == "glob" and self.name == "revs"):
            raise PermissionError("denied")
        return original(self, *args)

    monkeypatch.setattr(Path, failing, guarded)
    lan_sync._clean_revision_temps(host)
    with lan_sync.LanSyncServer(
        host, bind_host="127.0.0.1", port=0, trusted_path=tmp_path / "host.json",
    ) as srv:
        monkeypatch.setattr(Path, failing, original)
        peer_id = _pair(srv, tmp_path / "client.json")
        result = lan_sync.sync_with_peer(peer_id, client, trusted_path=tmp_path / "client.json")
    assert result.pulled == 1


def test_address_shows_the_default_port_only_when_it_is_not_the_default() -> None:
    """The user types what the other screen shows: a plain IP for the default port."""
    assert lan_sync.format_address("192.168.0.31", lan_sync.DEFAULT_PORT) == "192.168.0.31"
    assert lan_sync.format_address("192.168.0.31", 5000) == "192.168.0.31:5000"
    assert lan_sync.format_address("fe80::1", 5000) == "[fe80::1]:5000"
    for host, port in (("192.168.0.31", lan_sync.DEFAULT_PORT), ("fe80::1", lan_sync.DEFAULT_PORT),
                       ("deck.local", 5000), ("fe80::1", 5000)):
        assert lan_sync.parse_address(lan_sync.format_address(host, port)) == (host, port)


def test_lan_sync_logs_lifecycle_pairing_and_sync_totals(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    host_repo, client_repo = tmp_path / "host", tmp_path / "client"
    _make_rev(host_repo, "game-a", "11111111111111111111111111111111", b"from-host")
    _make_rev(client_repo, "game-b", "22222222222222222222222222222222", b"from-client")
    host_trust = tmp_path / "host.json"
    client_trust = tmp_path / "client.json"
    seen_sas: list[str] = []

    with lan_sync.LanSyncServer(
        host_repo, "HostDeck", bind_host="127.0.0.1", port=0, trusted_path=host_trust,
    ) as srv:
        port = srv.port
        srv.open_pairing()

        base_confirm = _confirm_codes(srv)

        def confirm(device: str, sas: str) -> bool:
            seen_sas.append(sas)
            return base_confirm(device, sas)

        peer_id = lan_sync.pair_with_peer(_address(srv), confirm, trusted_path=client_trust)
        result = lan_sync.sync_with_peer(peer_id, client_repo, trusted_path=client_trust)
        assert (result.pushed, result.pulled) == (1, 1)
        srv.close_pairing()

    info_messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    joined = "\n".join(info_messages)
    assert f"LAN sync server started on TCP port {port} (no discovery)" in joined
    assert f"LAN sync server stopped (TCP port {port})" in joined
    assert "LAN pairing mode opened" in joined
    assert "LAN pairing mode closed" in joined
    assert "LAN pairing completed with HostDeck (127.0.0.1)" in joined
    assert "LAN sync started with HostDeck (127.0.0.1)" in joined
    assert "LAN sync completed with HostDeck (127.0.0.1): sent=1, received=1" in joined
    assert "LAN sync session started with " in joined
    assert "sent=1, received=1" in joined
    assert "LAN sync session ended with " in joined
    for sas in seen_sas:
        assert sas not in joined
    assert srv.cert_fp not in joined


def test_server_falls_back_to_a_free_port_when_the_default_is_taken(tmp_path: Path) -> None:
    """Another program may hold the port (error 98): the sync window must still open."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        taken = busy.getsockname()[1]
        with lan_sync.LanSyncServer(
            tmp_path / "repo", "Host", bind_host="127.0.0.1", port=taken,
            trusted_path=tmp_path / "trusted.json", discovery_port=None,
        ) as srv:
            assert srv.port not in (0, taken)
            with socket.create_connection(("127.0.0.1", srv.port), timeout=2):
                pass


def test_default_port_is_outside_the_linux_ephemeral_range() -> None:
    assert 1024 < lan_sync.DEFAULT_PORT < 32768
    assert lan_sync.DISCOVERY_PORT == lan_sync.DEFAULT_PORT


def test_closing_share_disconnects_live_tls_socket_and_can_reopen_same_port(tmp_path: Path) -> None:
    trusted = tmp_path / "host-trust.json"
    root = tmp_path / "saves"
    with lan_sync.LanSyncServer(root, bind_host="127.0.0.1", trusted_path=trusted) as server:
        port = server.port
        ctx = lan_sync._client_ssl_context()
        # An established connection waiting to send its first request must not linger until I/O timeout.
        with ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), timeout=1)) as sock:
            server.stop()
            assert sock.recv(1) == b""
        with pytest.raises(lan_sync._ConnectionError) as refused:
            lan_sync._https_request("127.0.0.1", port, "GET", "/info", timeout=1)
        assert str(refused.value) == tr("lan_sync.err.peer_not_listening", address=f"127.0.0.1:{port}")
    with lan_sync.LanSyncServer(root, bind_host="127.0.0.1", port=port, trusted_path=trusted) as reopened:
        assert port == reopened.port
        status, *_ = lan_sync._https_request("127.0.0.1", port, "GET", "/info", timeout=1)
        assert status == 200


def test_lan_copies_backups_for_games_absent_on_the_other_device(tmp_path: Path) -> None:
    left, right = tmp_path / "deck-replica", tmp_path / "dell-replica"
    deck_copy = _make_rev(left, "deck-only-game", "1" * 32, b"Deck backup")
    dell_copy = _make_rev(right, "dell-only-game", "2" * 32, b"Dell backup")
    with lan_sync.LanSyncServer(right, device_name="Dell", bind_host="127.0.0.1",
                               trusted_path=tmp_path / "dell-trust.json") as dell:
        deck_state = tmp_path / "deck-trust.json"
        peer = _pair(dell, deck_state)
        result = lan_sync.sync_with_peer(peer, left, trusted_path=deck_state)
    assert (result.pulled, result.pushed) == (1, 1)
    assert (left / dell_copy.relative_to(right)).read_bytes() == dell_copy.read_bytes()
    assert (right / deck_copy.relative_to(left)).read_bytes() == deck_copy.read_bytes()
    assert not list(tmp_path.rglob("drive_c"))


def test_revision_pruned_on_either_side_is_never_brought_back(tmp_path: Path) -> None:
    """A revision one replica's cleanup removed (only its .pruned.json is left) is not sent again."""
    repo_pc, repo_deck = tmp_path / "pc", tmp_path / "deck"
    _make_rev(repo_pc, "game", "01d001d001d001d001d001d001d001d0", b"old-save")  # the PC still has the ZIP
    _make_rev(repo_pc, "game", "0c020c020c020c020c020c020c020c02", b"pc-new")
    _make_rev(repo_deck, "game", "dec0dec0dec0dec0dec0dec0dec0dec0", b"deck-zip")
    (repo_deck / "game" / "revs" / "01d001d001d001d001d001d001d001d0.pruned.json").write_text("{}")  # the Deck cleaned it up
    (repo_pc / "game" / "revs" / "dec0dec0dec0dec0dec0dec0dec0dec0.pruned.json").write_text("{}")  # and the PC this one

    t_pc, t_deck = tmp_path / "t_pc.json", tmp_path / "t_deck.json"
    for server_repo, client_repo in ((repo_pc, repo_deck), (repo_deck, repo_pc)):  # either side serving
        with lan_sync.LanSyncServer(server_repo, "srv", bind_host="127.0.0.1", port=0, trusted_path=t_pc) as srv:
            peer_id = _pair(srv, t_deck)
            lan_sync.sync_with_peer(peer_id, client_repo, trusted_path=t_deck)
        t_pc.unlink()
        t_deck.unlink()

    assert not (repo_deck / "game" / "revs" / "01d001d001d001d001d001d001d001d0.zip").exists()
    assert not (repo_pc / "game" / "revs" / "dec0dec0dec0dec0dec0dec0dec0dec0.zip").exists()
    assert (repo_deck / "game" / "revs" / "0c020c020c020c020c020c020c020c02.zip").is_file()  # the rest still flows
    assert lan_sync.list_repo_pruned(repo_deck) == {"game": ["01d001d001d001d001d001d001d001d0"]}


def test_receiver_refuses_a_revision_it_pruned(tmp_path: Path) -> None:
    revs = tmp_path / "game" / "revs"
    revs.mkdir(parents=True)
    (revs / "11111111111111111111111111111111.pruned.json").write_text("{}")
    called = []
    assert not lan_sync._receive_revision(
        revs / "11111111111111111111111111111111.zip", 10, "0" * 64, lambda n: called.append(n) or b"x" * n,
    )
    assert not called and not (revs / "11111111111111111111111111111111.zip").exists()


@pytest.mark.parametrize("failure", ["refuse", "expire", "nonce"])
def test_pair_block_by_offer_ip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    host = tmp_path / "host.json"
    server = lan_sync.LanSyncServer(tmp_path, trusted_path=host)
    monkeypatch.setattr(lan_sync.http.server.ThreadingHTTPServer, "__init__", lambda *args: None)
    server._httpd = srv = lan_sync._SyncHTTPServer(
        ("127.0.0.1", 0), tmp_path, "Host", server.device_id, lan_sync._ensure_device_tls(host), host,
    )
    handler = object.__new__(lan_sync._SyncRequestHandler)
    handler.server = srv
    handler.client_address = ("192.0.2.1", 1234)
    nonce = b"x" * 32
    offer = _offer(tmp_path / "client.json", nonce)
    monkeypatch.setattr(handler, "_client_fingerprint", lambda: offer["cert_fp"])
    server.open_pairing()
    status, reply = handler._pair_reply(dict(offer))
    assert status == 200
    pair_id = reply["pair_id"]
    if failure == "expire":
        assert srv.pending_pair
        srv.pending_pair.expires_at = 0
    elif failure == "nonce":
        assert handler._pair_reply({"pair_id": pair_id, "nonce": "00" * 32})[0] == 400
    else:
        assert handler._pair_reply({"pair_id": pair_id, "nonce": nonce.hex()})[0] == 200
        assert server.confirm_pairing(pair_id, False)
    assert handler._pair_reply(dict(offer))[0] == 403
    handler.client_address = ("192.0.2.2", 1234)
    assert handler._pair_reply(dict(offer))[0] == 200
    server.open_pairing()
    handler.client_address = ("192.0.2.1", 1234)
    status, reply = handler._pair_reply(dict(offer))
    assert status == 200
    pair_id = reply["pair_id"]
    assert handler._pair_reply({"pair_id": pair_id, "nonce": nonce.hex()})[0] == 200
    assert server.confirm_pairing(pair_id, True)
    assert handler._pair_reply({"pair_id": pair_id, "accepted": True})[0] == 200


def test_receiver_rejects_missing_manifest_mismatched_id_digest_or_duplicates(tmp_path: Path) -> None:
    from home2play import save_sync_repo

    rev_id = "1" * 32
    target = tmp_path / "game" / "revs" / f"{rev_id}.zip"

    # 1) Missing manifest
    no_manifest = io.BytesIO()
    with zipfile.ZipFile(no_manifest, "w") as zf:
        zf.writestr("save/slot.sav", b"data")
    raw = no_manifest.getvalue()
    with pytest.raises(lan_sync._RevisionError) as exc:
        lan_sync._receive_revision(target, len(raw), hashlib.sha256(raw).hexdigest(), io.BytesIO(raw).read)
    assert exc.value.reason == "invalid_zip" and not target.exists()

    # 2) Manifest rev_id does not match target filename
    wrong_id = _valid_rev_bytes("2" * 32, {"slot.sav": b"data"})
    with pytest.raises(lan_sync._RevisionError) as exc:
        lan_sync._receive_revision(target, len(wrong_id), hashlib.sha256(wrong_id).hexdigest(), io.BytesIO(wrong_id).read)
    assert exc.value.reason == "invalid_zip" and not target.exists()

    # 3) Payload tampered relative to manifest content_digest
    valid_bytes = _valid_rev_bytes(rev_id, {"slot.sav": b"good"})
    with zipfile.ZipFile(io.BytesIO(valid_bytes)) as src:
        manifest_bytes = src.read(save_sync_repo.REV_MANIFEST)
    tampered = io.BytesIO()
    with zipfile.ZipFile(tampered, "w") as zf:
        zf.writestr(save_sync_repo.REV_MANIFEST, manifest_bytes)
        zf.writestr("save/slot.sav", b"evil")
    raw_t = tampered.getvalue()
    with pytest.raises(lan_sync._RevisionError) as exc:
        lan_sync._receive_revision(target, len(raw_t), hashlib.sha256(raw_t).hexdigest(), io.BytesIO(raw_t).read)
    assert exc.value.reason == "invalid_zip" and not target.exists()

    # 4) Case-insensitive duplicate entry names
    dup = io.BytesIO()
    with zipfile.ZipFile(dup, "w") as zf:
        zf.writestr(save_sync_repo.REV_MANIFEST, manifest_bytes)
        zf.writestr("save/Slot.sav", b"good")
        zf.writestr("save/slot.sav", b"good")
    raw_d = dup.getvalue()
    with pytest.raises(lan_sync._RevisionError) as exc:
        lan_sync._receive_revision(target, len(raw_d), hashlib.sha256(raw_d).hexdigest(), io.BytesIO(raw_d).read)
    assert exc.value.reason == "invalid_zip" and not target.exists()


def test_sync_with_peer_reports_when_peer_saves_service_is_closed(tmp_path: Path) -> None:
    host_trusted = tmp_path / "host.json"
    client_trusted = tmp_path / "client.json"
    with lan_sync.LanSyncServer(
        tmp_path / "host_repo", device_name="SteamDeck", bind_host="127.0.0.1",
        discovery_port=None, trusted_path=host_trusted, enabled_services=("pairing",),
    ) as server:
        peer_id = _pair(server, client_trusted)
        with pytest.raises(lan_sync.LanSyncError) as exc:
            lan_sync.sync_with_peer(peer_id, tmp_path / "client_repo", trusted_path=client_trusted)
        assert str(exc.value) == tr("lan_sync.err.peer_not_syncing", device="SteamDeck")
