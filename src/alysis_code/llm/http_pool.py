"""Reusable HTTP clients with exclusive, cancellation-safe request ownership."""

from __future__ import annotations

import ssl
import threading
import time
import weakref
from collections.abc import Iterator
from contextlib import contextmanager

import httpx

from ..http_env import EnvProxyClient
from .http_cancellation import _arm_client_network_backends

_KEEPALIVE_SECONDS = 60


def _close_clients(clients: list[httpx.Client]) -> None:
    for client in clients:
        client.close()


class ProviderHTTPPool:
    """Keep a small idle pool; never lend one client to concurrent requests.

    Cancelling an owned request may close all of its client's sockets. Exclusive
    leases preserve that contract even for HTTP/2. Protected async requests and
    caller-supplied transports retain their separate ownership paths.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._idle: list[httpx.Client] = []
        # Plan, effort and compaction copies share this pool. A lease also holds
        # the pool alive. Finalize only its idle list, without retaining the pool.
        weakref.finalize(self, _close_clients, self._idle)
        # Wall clock: the transport's own expiry uses a clock that can stop while
        # the computer sleeps, so it would lend a connection that died overnight.
        self._last_returned_at = 0.0
        self._scope: str | None = None
        self._generation = 0
        self._closed = False

    def _retire_locked(self) -> list[httpx.Client]:
        self._generation += 1
        idle = self._idle.copy()
        self._idle.clear()
        return idle

    @contextmanager
    def lease(
        self, *, scope: str, timeout: httpx.Timeout, verify: ssl.SSLContext | None = None
    ) -> Iterator[httpx.Client]:
        stale: list[httpx.Client] = []
        with self._lock:
            if self._closed:
                raise RuntimeError("Provider HTTP pool is closed")
            idle_too_long = time.time() - self._last_returned_at > _KEEPALIVE_SECONDS
            if self._scope != scope or (self._idle and idle_too_long):
                stale = self._retire_locked()
                self._scope = scope
            generation = self._generation
            client = self._idle.pop() if self._idle else None
        _close_clients(stale)
        if client is None:
            client = EnvProxyClient(
                http2=True,
                timeout=timeout,
                **({"verify": verify} if verify is not None else {}),
                limits=httpx.Limits(
                    max_connections=1,
                    max_keepalive_connections=1,
                    keepalive_expiry=_KEEPALIVE_SECONDS,
                ),
            )
            # Arm before the first request, including requests without a token:
            # a later lease may be cancellable and reuse this same socket.
            _arm_client_network_backends(client)
        else:
            # Request deadlines can change per turn; they must not defeat reuse.
            client.timeout = timeout
        healthy = False
        try:
            yield client
            healthy = True
        finally:
            with self._lock:
                reuse = (
                    healthy
                    and not client.is_closed
                    and not self._closed
                    and generation == self._generation
                    and len(self._idle) < 2
                )
                if reuse:
                    # Keep only transport state, not provider-issued cookies.
                    client.cookies.clear()
                    self._idle.append(client)
                    self._last_returned_at = time.time()
            if not reuse:
                client.close()

    def clear(self) -> None:
        """Retire idle clients now and active leases when they return."""
        with self._lock:
            idle = self._retire_locked()
        _close_clients(idle)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.clear()
