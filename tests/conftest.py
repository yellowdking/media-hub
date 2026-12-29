"""Shared test fixtures enforcing offline execution and zero accidental external network calls."""

from __future__ import annotations

import socket
from typing import Any

import pytest

from app.clients.clouddrive2 import CloudDrive2Client
from app.clients.qbittorrent import QbClientPool
from app.clients.rss import RssClient

_ORIG_GETADDRINFO = socket.getaddrinfo
_ORIG_CREATE_CONNECTION = socket.create_connection
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", ""})


@pytest.fixture(autouse=True)
def _block_external_network(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Fail fast on unexpected external DNS/network calls and avoid real sockets for unmocked clients."""
    if "favicon" not in request.node.name.lower() and "icon" not in request.node.name.lower():
        monkeypatch.setattr(RssClient, "fetch_site_favicon", lambda self, *a, **kw: "")

    def _guarded_getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        host_str = str(host or "").strip().lower()
        if host_str in _LOOPBACK_HOSTS:
            return _ORIG_GETADDRINFO(host, port, *args, **kwargs)
        raise RuntimeError(f"Offline test guard blocked DNS lookup for host={host!r}")

    def _guarded_create_connection(address: tuple[Any, Any], *args: Any, **kwargs: Any) -> Any:
        host_str = str(address[0] or "").strip().lower() if address else ""
        if host_str in _LOOPBACK_HOSTS:
            return _ORIG_CREATE_CONNECTION(address, *args, **kwargs)
        raise RuntimeError(f"Offline test guard blocked outbound connection to {address!r}")

    def _fast_fail_qb_connect(self: QbClientPool, cfg: dict[str, Any]) -> Any:
        name = cfg["name"]
        sig = (cfg["host"], cfg.get("username", ""), cfg.get("password", ""))
        with self._lock:
            cached = self._clients.get(name)
        if cached and cached[0] == sig:
            return cached[1]
        raise ConnectionError(f"Offline test stub: qBittorrent {name} unavailable")

    def _fast_fail_cd2_call(self: CloudDrive2Client, method: str, payload: bytes = b"") -> list[bytes]:
        raise ConnectionError(f"Offline test stub: CloudDrive2 {self.url} unavailable ({method})")

    monkeypatch.setattr(socket, "getaddrinfo", _guarded_getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", _guarded_create_connection)
    monkeypatch.setattr(QbClientPool, "_get_or_connect", _fast_fail_qb_connect)
    if "cd2" not in request.node.path.name.lower() and "low_rating" not in request.node.path.name.lower():
        monkeypatch.setattr(CloudDrive2Client, "_call", _fast_fail_cd2_call)
