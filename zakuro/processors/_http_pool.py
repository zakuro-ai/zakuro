"""One HTTP client per thread per broker.

Each SDK call used to build an ``httpx.Client`` and close it afterwards, so
every call opened a new TCP connection to the broker. Clients here are kept
and reused, one per (process, thread, broker URL, headers, proxy):

- per thread, because callers fan calls out over thread pools (``Task``,
  ``AdaptiveCompute``) and a client is cheapest to reason about unshared;
- per process, because a forked child must never write to sockets it
  inherited from its parent.

Idle connections are dropped after 30 s, so a kept connection does not
outlive a broker that restarted for long.
"""

from __future__ import annotations

import atexit
import os
import ssl
import threading

import httpx

_KEEPALIVE_EXPIRY_S = 30.0

_lock = threading.Lock()
_clients: dict[tuple[object, ...], httpx.Client] = {}
_ssl_cache: dict[int, ssl.SSLContext] = {}


def _get_default_ssl_context() -> ssl.SSLContext:
    """Build the default TLS context once per process instead of re-parsing the
    system CA bundle on every new ``httpx.Client``."""
    pid = os.getpid()
    try:
        return _ssl_cache[pid]
    except KeyError:
        import certifi

        ctx = ssl.create_default_context(cafile=certifi.where())
        _ssl_cache[pid] = ctx
        return ctx


def _reset_after_fork() -> None:
    # A fork copies the lock as it is at that moment: held, if another thread
    # was looking up a client, and nothing in the child would ever release it.
    # The child starts with a fresh lock and none of its parent's clients.
    global _lock
    _lock = threading.Lock()
    _clients.clear()
    _ssl_cache.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _lookup(key: tuple[object, ...]) -> httpx.Client | None:
    with _lock:
        client = _clients.get(key)
    if client is not None and not client.is_closed:
        return client
    return None


def _store(key: tuple[object, ...], client: httpx.Client) -> httpx.Client:
    with _lock:
        _clients[key] = client
    return client


def _client_key(
    base_url: str,
    headers: dict[str, str],
    proxy: str | None,
    verify_key: object,
) -> tuple[object, ...]:
    return (
        os.getpid(),
        threading.get_ident(),
        base_url,
        tuple(sorted(headers.items())),
        proxy,
        verify_key,
    )


def shared_client(
    base_url: str,
    headers: dict[str, str],
    proxy: str | None,
    timeout: httpx.Timeout,
    *,
    verify_key: object = None,
) -> httpx.Client:
    """The kept client for this process, thread, endpoint, and credentials."""
    key = _client_key(base_url, headers, proxy, verify_key)
    existing = _lookup(key)
    if existing is not None:
        return existing
    # Reuse one immutable default SSLContext across threads so creating a
    # per-thread httpx.Client does not re-parse the CA bundle (~6-50 ms each).
    client = httpx.Client(
        base_url=base_url,
        headers=headers,
        proxy=proxy,
        timeout=timeout,
        limits=httpx.Limits(keepalive_expiry=_KEEPALIVE_EXPIRY_S),
        verify=_get_default_ssl_context(),
    )
    return _store(key, client)


def shared_client_with_tls(
    base_url: str,
    headers: dict[str, str],
    proxy: str | None,
    timeout: httpx.Timeout,
    *,
    verify_key: object,
    ssl_context: ssl.SSLContext,
) -> httpx.Client:
    """The kept client using an explicit mTLS ``ssl.SSLContext``."""
    key = _client_key(base_url, headers, proxy, verify_key)
    existing = _lookup(key)
    if existing is not None:
        return existing
    client = httpx.Client(
        base_url=base_url,
        headers=headers,
        proxy=proxy,
        timeout=timeout,
        limits=httpx.Limits(keepalive_expiry=_KEEPALIVE_EXPIRY_S),
        verify=ssl_context,
    )
    return _store(key, client)


def close_all() -> None:
    """Close and forget every kept client (at exit, and between tests)."""
    with _lock:
        clients = list(_clients.values())
        _clients.clear()
    for client in clients:
        client.close()


atexit.register(close_all)
