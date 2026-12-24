"""Centralized on-demand LAN server lifecycle with per-service reference counting.

Allows Settings -> Devices (pairing only), Save Sync (saves + pairing) and
Install from another device (game_receive + pairing) to share one TLS 1.3
listener without port conflicts and without exposing inactive services.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from .app_paths import saves_dir
from .lan_sync import DEFAULT_PORT, DISCOVERY_PORT, LanSyncServer


class LanServiceLease:
    """Handle returned by LanService.acquire(); releasing drops this consumer's services."""

    def __init__(self, manager: LanService, server: LanSyncServer, services: tuple[str, ...]) -> None:
        self._manager = manager
        self.server = server
        self._services = services
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._manager._release(self, self._services)

    def __enter__(self) -> LanServiceLease:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


class LanService:
    """Reference-counted owner of the local LanSyncServer."""

    def __init__(
        self,
        *,
        bind_host: str = "0.0.0.0",
        port: int = DEFAULT_PORT,
        discovery_port: int | None = DISCOVERY_PORT,
        trusted_path: Path | None = None,
    ) -> None:
        self._bind_host = bind_host
        self._port = port
        self._discovery_port = discovery_port
        self._trusted_path = trusted_path
        self._lock = threading.Lock()
        self._server: LanSyncServer | None = None
        self._counts: dict[str, int] = {}
        self._saves_stack: list[tuple[LanServiceLease, Path | None, Any, Any]] = []
        self._game_transfer_stack: list[tuple[LanServiceLease, Any]] = []

    @property
    def server(self) -> LanSyncServer | None:
        with self._lock:
            return self._server

    def acquire(
        self,
        *services: str,
        repo_root: Path | None = None,
        running_slugs: Callable[[], Sequence[str]] | None = None,
        refresh_replica: Callable[[], Sequence[tuple[str, str]]] | None = None,
        game_transfer_handler: Any | None = None,
        server_cls: Any = LanSyncServer,
    ) -> LanServiceLease:
        unique = tuple(dict.fromkeys(services))
        if not unique:
            raise ValueError("At least one service must be requested")
        with self._lock:
            if self._server is None:
                srv = server_cls(
                    repo_root or (saves_dir() / "lan_sync_replica"),
                    bind_host=self._bind_host,
                    port=self._port,
                    discovery_port=self._discovery_port,
                    trusted_path=self._trusted_path,
                    running_slugs=running_slugs if "saves" in unique else None,
                    refresh_replica=refresh_replica if "saves" in unique else None,
                    enabled_services=unique,
                    game_transfer_handler=game_transfer_handler if "game_receive" in unique else None,
                )
                srv.start()
                self._server = srv
            else:
                srv = self._server
                if "saves" in unique:
                    srv.configure_saves(
                        repo_root or srv.repo_root,
                        running_slugs=running_slugs,
                        refresh_replica=refresh_replica,
                    )
                if "game_receive" in unique:
                    srv.configure_game_transfer(game_transfer_handler)
                for svc in unique:
                    srv.set_service_enabled(svc, True)
            lease = LanServiceLease(self, srv, unique)
            if "saves" in unique:
                self._saves_stack.append((lease, repo_root, running_slugs, refresh_replica))
            if "game_receive" in unique:
                self._game_transfer_stack.append((lease, game_transfer_handler))
            for svc in unique:
                self._counts[svc] = self._counts.get(svc, 0) + 1
            return lease

    def _release(self, lease: LanServiceLease, services: tuple[str, ...]) -> None:
        to_stop: LanSyncServer | None = None
        with self._lock:
            srv = self._server
            if "saves" in services:
                self._saves_stack = [entry for entry in self._saves_stack if entry[0] is not lease]
            if "game_receive" in services:
                self._game_transfer_stack = [entry for entry in self._game_transfer_stack if entry[0] is not lease]
            for svc in services:
                rem = self._counts.get(svc, 0) - 1
                if rem > 0:
                    self._counts[svc] = rem
                    if srv is not None:
                        if svc == "game_receive" and self._game_transfer_stack:
                            srv.configure_game_transfer(self._game_transfer_stack[-1][1])
                        elif svc == "saves" and self._saves_stack:
                            _, prev_root, prev_running, prev_refresh = self._saves_stack[-1]
                            srv.configure_saves(
                                prev_root or srv.repo_root,
                                running_slugs=prev_running,
                                refresh_replica=prev_refresh,
                            )
                else:
                    self._counts.pop(svc, None)
                    if srv is not None:
                        srv.set_service_enabled(svc, False)
                        if svc == "pairing":
                            srv.close_pairing()
                        elif svc == "game_receive":
                            srv.configure_game_transfer(None)
                        elif svc == "saves":
                            srv.running_slugs = None
                            srv.refresh_replica = None
                            if srv._httpd is not None:
                                with srv._httpd.lock:
                                    srv._httpd.running_slugs = None
                                    srv._httpd.refresh_replica = None
            if not self._counts and srv is not None:
                self._server = None
                to_stop = srv
        if to_stop is not None:
            to_stop.stop()

    def stop_all(self) -> None:
        with self._lock:
            self._counts.clear()
            self._saves_stack.clear()
            self._game_transfer_stack.clear()
            srv = self._server
            self._server = None
        if srv is not None:
            srv.stop()
