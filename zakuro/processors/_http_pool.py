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
import contextlib
import os
import ssl
import threading
import weakref
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

import httpx

_KEEPALIVE_EXPIRY_S = 30.0
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=60.0, pool=10.0)

# Captured at import time so tests that monkeypatch httpx.Client / httpx.get /
# httpx.post continue to intercept pooled SDK calls transparently.
_REAL_HTTPX_CLIENT = httpx.Client
_REAL_HTTPX_GET = httpx.get
_REAL_HTTPX_POST = httpx.post

_lock = threading.Lock()
_clients: dict[tuple[object, ...], httpx.Client] = {}
_client_threads: dict[tuple[object, ...], weakref.ref[threading.Thread]] = {}
_ssl_cache: dict[int, ssl.SSLContext] = {}


def _close_quietly(client: httpx.Client) -> None:
    with contextlib.suppress(Exception):
        client.close()


def _get_default_ssl_context() -> ssl.SSLContext:
    """Build the default TLS context once per process instead of re-parsing the
    system CA bundle on every new ``httpx.Client``."""
    pid = os.getpid()
    with _lock:
        cached = _ssl_cache.get(pid)
    if cached is not None:
        return cached
    import certifi

    ctx = ssl.create_default_context(cafile=certifi.where())
    with _lock:
        existing = _ssl_cache.get(pid)
        if existing is not None:
            return existing
        _ssl_cache[pid] = ctx
        return ctx


def _reset_after_fork() -> None:
    # A fork copies the lock as it is at that moment: held, if another thread
    # was looking up a client, and nothing in the child would ever release it.
    # The child starts with a fresh lock and none of its parent's clients.
    global _lock
    _lock = threading.Lock()
    _clients.clear()
    _client_threads.clear()
    _ssl_cache.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _reap_dead_clients_locked() -> list[httpx.Client]:
    """Pop clients belonging to exited/collected threads or already closed."""
    dead_keys: list[tuple[object, ...]] = []
    for k, client in _clients.items():
        if client.is_closed:
            dead_keys.append(k)
            continue
        ref = _client_threads.get(k)
        owner = ref() if ref is not None else None
        if owner is None or not owner.is_alive():
            dead_keys.append(k)
    stale: list[httpx.Client] = []
    for k in dead_keys:
        c = _clients.pop(k, None)
        _client_threads.pop(k, None)
        if c is not None and not c.is_closed:
            stale.append(c)
    return stale


def reap_dead_threads() -> int:
    """Close and evict pooled clients whose owning thread has exited."""
    with _lock:
        stale = _reap_dead_clients_locked()
    for client in stale:
        _close_quietly(client)
    return len(stale)


def _lookup(key: tuple[object, ...]) -> httpx.Client | None:
    curr = threading.current_thread()
    stale: list[httpx.Client] = []
    with _lock:
        client = _clients.get(key)
        ref = _client_threads.get(key)
        if client is not None:
            owner = ref() if ref is not None else None
            # Reject both closed clients and entries left behind if the OS
            # recycled an exited thread's ident onto a brand-new Thread object.
            if owner is curr and owner.is_alive() and not client.is_closed:
                return client
            _clients.pop(key, None)
            _client_threads.pop(key, None)
            if not client.is_closed:
                stale.append(client)
    for c in stale:
        _close_quietly(c)
    return None


def _store(key: tuple[object, ...], client: httpx.Client) -> httpx.Client:
    curr = threading.current_thread()
    ref = weakref.ref(curr)
    with _lock:
        stale = _reap_dead_clients_locked()
        prev = _clients.get(key)
        if prev is not None and prev is not client and not prev.is_closed:
            stale.append(prev)
        _clients[key] = client
        _client_threads[key] = ref
    for c in stale:
        _close_quietly(c)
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
    timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
    *,
    verify_key: object = None,
) -> httpx.Client:
    """The kept client for this process, thread, endpoint, and credentials.

    The underlying ``httpx.Client`` is always constructed with
    ``_DEFAULT_TIMEOUT`` so a short-timeout health probe never poisons the
    pooled client's default timeout for subsequent long-running RPCs. Callers
    must pass their desired ``timeout`` per request.
    """
    del timeout  # Per-request timeouts prevent pool poisoning.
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
        timeout=_DEFAULT_TIMEOUT,
        limits=httpx.Limits(keepalive_expiry=_KEEPALIVE_EXPIRY_S),
        verify=_get_default_ssl_context(),
    )
    return _store(key, client)


def shared_client_with_tls(
    base_url: str,
    headers: dict[str, str],
    proxy: str | None,
    timeout: httpx.Timeout = _DEFAULT_TIMEOUT,
    *,
    verify_key: object,
    ssl_context: ssl.SSLContext | None = None,
    ssl_context_factory: Callable[[], ssl.SSLContext] | None = None,
) -> httpx.Client:
    """The kept client using an explicit mTLS ``ssl.SSLContext``.

    Pass ``ssl_context_factory`` so pooled hits skip reading cert/key/CA files
    from disk and parsing them through OpenSSL. The pooled client uses
    ``_DEFAULT_TIMEOUT``; callers pass per-request timeouts on each call.
    """
    del timeout  # Per-request timeouts prevent pool poisoning.
    key = _client_key(base_url, headers, proxy, verify_key)
    existing = _lookup(key)
    if existing is not None:
        return existing
    if ssl_context_factory is not None:
        ctx = ssl_context_factory()
    elif ssl_context is not None:
        ctx = ssl_context
    else:
        raise TypeError("shared_client_with_tls requires ssl_context or ssl_context_factory")
    if not isinstance(ctx, ssl.SSLContext):
        raise TypeError("ssl_context must be an ssl.SSLContext")
    client = httpx.Client(
        base_url=base_url,
        headers=headers,
        proxy=proxy,
        timeout=_DEFAULT_TIMEOUT,
        limits=httpx.Limits(keepalive_expiry=_KEEPALIVE_EXPIRY_S),
        verify=ctx,
    )
    return _store(key, client)


def is_client_patched() -> bool:
    """Return True if a test has monkeypatched ``httpx.Client``."""
    return httpx.Client is not _REAL_HTTPX_CLIENT


def _coerce_timeout(timeout: object) -> httpx.Timeout:
    if timeout is None:
        return _DEFAULT_TIMEOUT
    if isinstance(timeout, httpx.Timeout):
        return timeout
    if isinstance(timeout, (int, float)):
        return httpx.Timeout(float(timeout))
    return _DEFAULT_TIMEOUT


def _client_for_url(
    url: str,
    timeout: object = None,
    *,
    use_mtls: bool = False,
) -> httpx.Client:
    from zakuro.mesh import proxy_for

    del timeout  # Pooled clients always use _DEFAULT_TIMEOUT; callers pass per-request timeouts.
    parts = urlsplit(url)
    origin = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else url
    host = parts.hostname or ""
    proxy = proxy_for(host)
    if use_mtls:
        cert_dir = os.environ.get("ZAKURO_CLIENT_CERT_DIR", "").strip() or None
        if cert_dir is not None:
            from zakuro.client_tls import require_client_ssl_context

            return shared_client_with_tls(
                origin,
                {},
                proxy,
                _DEFAULT_TIMEOUT,
                verify_key=cert_dir,
                ssl_context_factory=require_client_ssl_context,
            )
    return shared_client(origin, {}, proxy, _DEFAULT_TIMEOUT)


def pooled_get(url: str, *, use_mtls: bool = False, **kwargs: Any) -> httpx.Response:
    """GET ``url`` through the per-thread HTTP pool while honouring test patches."""
    if httpx.get is not _REAL_HTTPX_GET:
        return httpx.get(url, **kwargs)
    if httpx.Client is not _REAL_HTTPX_CLIENT:
        timeout = kwargs.get("timeout")
        client_kwargs = {"timeout": timeout} if timeout is not None else {}
        with httpx.Client(**client_kwargs) as client:
            return client.get(url, **kwargs)
    req_kwargs = dict(kwargs)
    req_kwargs["timeout"] = _coerce_timeout(req_kwargs.get("timeout"))
    client = _client_for_url(url, use_mtls=use_mtls)
    return client.get(url, **req_kwargs)


def pooled_post(url: str, *, use_mtls: bool = False, **kwargs: Any) -> httpx.Response:
    """POST ``url`` through the per-thread HTTP pool while honouring test patches."""
    if httpx.post is not _REAL_HTTPX_POST:
        return httpx.post(url, **kwargs)
    if httpx.Client is not _REAL_HTTPX_CLIENT:
        timeout = kwargs.get("timeout")
        client_kwargs = {"timeout": timeout} if timeout is not None else {}
        with httpx.Client(**client_kwargs) as client:
            return client.post(url, **kwargs)
    req_kwargs = dict(kwargs)
    req_kwargs["timeout"] = _coerce_timeout(req_kwargs.get("timeout"))
    client = _client_for_url(url, use_mtls=use_mtls)
    return client.post(url, **req_kwargs)


@contextlib.contextmanager
def pooled_stream_get(
    url: str, *, use_mtls: bool = False, **kwargs: Any
) -> Iterator[httpx.Response]:
    """Stream GET ``url`` through the per-thread HTTP pool while honouring test patches."""
    if httpx.get is not _REAL_HTTPX_GET:
        yield httpx.get(url, **kwargs)
        return
    if httpx.Client is not _REAL_HTTPX_CLIENT:
        timeout = kwargs.get("timeout")
        client_kwargs = {"timeout": timeout} if timeout is not None else {}
        with httpx.Client(**client_kwargs) as client:
            if hasattr(client, "stream"):
                with client.stream("GET", url, **kwargs) as resp:
                    yield resp
            else:
                yield client.get(url, **kwargs)
        return
    req_kwargs = dict(kwargs)
    req_kwargs["timeout"] = _coerce_timeout(req_kwargs.get("timeout"))
    client = _client_for_url(url, use_mtls=use_mtls)
    with client.stream("GET", url, **req_kwargs) as resp:
        yield resp


def close_all() -> None:
    """Close and forget every kept client (at exit, and between tests)."""
    with _lock:
        clients = list(_clients.values())
        _clients.clear()
        _client_threads.clear()
    for client in clients:
        _close_quietly(client)


def _atexit_close_all() -> None:
    import logging

    # At interpreter/pytest shutdown, logging streams (e.g. pytest's capture
    # buffer) may already be closed when httpcore emits debug close traces.
    prev = logging.raiseExceptions
    logging.raiseExceptions = False
    try:
        close_all()
    finally:
        logging.raiseExceptions = prev


atexit.register(_atexit_close_all)
