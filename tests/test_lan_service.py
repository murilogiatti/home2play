"""Tests for LanService reference counting and per-service route isolation."""

from __future__ import annotations

import json
from pathlib import Path

from home2play import lan_sync
from home2play.lan_service import LanService


def _pair_client(server: lan_sync.LanSyncServer, client_trusted: Path) -> str:
    server.open_pairing()

    def confirm(_device: str, _sas: str) -> bool:
        act = server.activity
        assert act.pending_pair_id
        assert server.confirm_pairing(act.pending_pair_id, True)
        return True

    return lan_sync.pair_with_peer(f"127.0.0.1:{server.port}", confirm, trusted_path=client_trusted)


def test_pairing_only_lease_does_not_create_saves_repo_or_expose_saves(tmp_path: Path) -> None:
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"
    repo_root = tmp_path / "never_created_repo"
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)

    with svc.acquire("pairing", repo_root=repo_root) as lease:
        assert not repo_root.exists()
        peer_id = _pair_client(lease.server, client_trusted)
        assert peer_id == lease.server.device_id
        client_id = lan_sync.get_self_device_id(client_trusted)
        ctx = lan_sync._client_ssl_context(lan_sync._ensure_device_tls(client_trusted))
        fp = lease.server.cert_fp

        # Unauthenticated /info never leaks capabilities.
        status, body, _, _ = lan_sync._https_request("127.0.0.1", lease.server.port, "GET", "/info")
        assert status == 200
        assert "capabilities" not in json.loads(body)

        # Authenticated /info reports empty capabilities when only pairing is active.
        status, body, _, _ = lan_sync._https_request(
            "127.0.0.1", lease.server.port, "GET", "/info",
            context=ctx, peer_id=client_id, expected_fp=fp,
        )
        assert status == 200
        assert json.loads(body)["capabilities"] == []

        # Saves endpoints must be denied (403) when 'saves' capability is not acquired.
        for method, path in (("GET", "/manifest"), ("POST", "/sync-complete"), ("GET", "/rev/game/r1")):
            status, _, _, _ = lan_sync._https_request(
                "127.0.0.1", lease.server.port, method, path,
                context=ctx, peer_id=client_id, expected_fp=fp,
            )
            assert status == 403

    assert svc.server is None
    assert not repo_root.exists()


def test_shared_leases_reference_count_services_without_port_conflict(tmp_path: Path) -> None:
    host_trusted = tmp_path / "host_peers.json"
    client_trusted = tmp_path / "client_peers.json"
    repo_root = tmp_path / "saves_repo"
    svc = LanService(bind_host="127.0.0.1", port=0, discovery_port=None, trusted_path=host_trusted)

    lease_pair = svc.acquire("pairing")
    port = lease_pair.server.port
    _pair_client(lease_pair.server, client_trusted)
    client_id = lan_sync.get_self_device_id(client_trusted)
    ctx = lan_sync._client_ssl_context(lan_sync._ensure_device_tls(client_trusted))
    fp = lease_pair.server.cert_fp

    lease_saves = svc.acquire("saves", "pairing", repo_root=repo_root)
    assert lease_saves.server is lease_pair.server
    assert lease_saves.server.port == port
    assert repo_root.is_dir()

    status, body, _, _ = lan_sync._https_request(
        "127.0.0.1", port, "GET", "/info", context=ctx, peer_id=client_id, expected_fp=fp,
    )
    assert status == 200
    assert "saves-v4" in json.loads(body)["capabilities"]

    # Releasing the pairing-only lease keeps the server alive for saves.
    lease_pair.release()
    assert svc.server is not None
    status, _, _, _ = lan_sync._https_request(
        "127.0.0.1", port, "GET", "/manifest", context=ctx, peer_id=client_id, expected_fp=fp,
    )
    assert status == 200

    # Releasing the last lease stops the server cleanly.
    lease_saves.release()
    assert svc.server is None
