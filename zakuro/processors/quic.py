"""QUIC client processor.

Talks to a Zakuro QUIC worker using the binary protocol defined in
``docs/PROTOCOL.md``. One connection per ``Compute`` instance, one
bidirectional stream per call. The public ``Processor`` API is sync; this
module owns a background event-loop thread that drives aioquic.
"""

from __future__ import annotations

import asyncio
import atexit
import contextlib
import os
import ssl
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, cast

from zakuro.errors import load_reply, mark_remote
from zakuro.processors._payload import build_execute_payload
from zakuro.processors.base import Processor, ProcessorConfig
from zakuro.wire.keys import wrap_payload

if TYPE_CHECKING:
    from zakuro.compute import Compute

OP_EXECUTE = 1
OP_INFO = 2
OP_HEALTH = 3

STAT_OK = 0
STAT_USER_ERROR = 1
STAT_PROTOCOL_ERROR = 2

ALPN = ["zk-worker"]
DEFAULT_PORT = 4433
_IDLE_TIMEOUT_S = 5.0
_RECONNECT_HANDSHAKE_TIMEOUT_S = 2.0


# --------------------------------------------------------------------------- #
# Shared background event loop & persistent QUIC connection pool.
#
# QUIC natively multiplexes concurrent bidirectional streams over a single
# connection. Previously every ``fn.to(quic_compute)(...)`` ran connect() ->
# 1 RPC -> disconnect(), paying a full TLS 1.3 + QUIC handshake per call.
# Keeping one live connection per (pid, host, port, cert_dir) lets all caller
# threads share a single handshake and multiplex streams concurrently on the
# background event loop.
# --------------------------------------------------------------------------- #

_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_loop_lock = threading.Lock()

# Accessed exclusively from ``_loop`` (except cleared after fork).
_pool: dict[tuple[object, ...], tuple[Any, Any]] = {}
_connect_locks: dict[tuple[object, ...], asyncio.Lock] = {}


def _reset_after_fork() -> None:
    global _loop, _loop_thread, _loop_lock
    _loop = None
    _loop_thread = None
    _loop_lock = threading.Lock()
    _pool.clear()
    _connect_locks.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def _auth_token() -> bytes:
    """Bearer token for the worker (``ZAKURO_AUTH`` / config ``auth``), if any."""
    from zakuro.config import Config

    token = (Config.load().auth_token or "").encode()
    return token if len(token) <= 0xFFFF else b""


def _pool_key(host: str, port: int) -> tuple[object, ...]:
    cert_dir = os.environ.get("ZAKURO_CLIENT_CERT_DIR", "").strip() or None
    loop_id = id(asyncio.get_running_loop())
    return (os.getpid(), loop_id, host, port, cert_dir)


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _loop_lock:
        if _loop is None or _loop.is_closed() or not _loop.is_running():
            _loop = asyncio.new_event_loop()

            def _run() -> None:
                assert _loop is not None
                asyncio.set_event_loop(_loop)
                _loop.run_forever()

            _loop_thread = threading.Thread(target=_run, daemon=True, name="zakuro-quic-loop")
            _loop_thread.start()
    return _loop


def _run_sync(coro: Any, timeout: float | None = None) -> Any:
    loop = _ensure_loop()
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    return fut.result(timeout=timeout)


async def _async_close_all() -> None:
    loop_id = id(asyncio.get_running_loop())
    keys = [k for k in list(_pool) if len(k) > 1 and k[1] == loop_id]
    entries = [_pool.pop(k) for k in keys]
    for k in keys:
        _connect_locks.pop(k, None)
    for cm, _proto in entries:
        with contextlib.suppress(Exception):
            await cm.__aexit__(None, None, None)


def close_all() -> None:
    """Close and forget every pooled QUIC connection (at exit and between tests)."""
    with _loop_lock:
        running = _loop is not None and not _loop.is_closed() and _loop.is_running()
    if not running:
        _pool.clear()
        _connect_locks.clear()
        return
    with contextlib.suppress(Exception):
        _run_sync(_async_close_all(), timeout=3.0)


atexit.register(close_all)


# --------------------------------------------------------------------------- #
# Client-side aioquic protocol: one future per outstanding stream.
# --------------------------------------------------------------------------- #


class WorkerQuicClientProtocol:
    """Lazy imports for aioquic; constructed only when the module is used."""

    __slots__ = ()


def _build_client_protocol_class() -> type:
    from aioquic.asyncio import QuicConnectionProtocol
    from aioquic.quic.events import (
        ConnectionTerminated,
        StreamDataReceived,
        StreamReset,
    )

    class _Client(QuicConnectionProtocol):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._pending: dict[int, asyncio.Future] = {}
            self._bufs: dict[int, bytearray] = {}
            self._token = _auth_token()
            self._zk_closed = False
            self._on_close: Callable[[], None] | None = None

        def _fail_all(self, reason: str) -> None:
            self._zk_closed = True
            err = ConnectionError(f"QUIC connection terminated: {reason}")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            if self._on_close is not None:
                cb = self._on_close
                self._on_close = None
                cb()

        def connection_lost(self, exc: Exception | None) -> None:
            super().connection_lost(exc)
            self._fail_all(str(exc) if exc else "transport closed")

        def quic_event_received(self, event: Any) -> None:  # noqa: D401
            if isinstance(event, StreamDataReceived):
                buf = self._bufs.setdefault(event.stream_id, bytearray())
                buf.extend(event.data)
                if len(buf) < 5:
                    return
                expected = int.from_bytes(buf[1:5], "big")
                if len(buf) < 5 + expected:
                    return
                status = buf[0]
                payload = bytes(buf[5 : 5 + expected])
                self._bufs.pop(event.stream_id, None)
                fut = self._pending.pop(event.stream_id, None)
                if fut is not None and not fut.done():
                    fut.set_result((status, payload))
            elif isinstance(event, ConnectionTerminated):
                reason = getattr(event, "reason_phrase", "") or "QUIC connection dropped"
                self._fail_all(reason)
            elif isinstance(event, StreamReset):
                # Reset fails only the affected stream when identifiable.
                sid = getattr(event, "stream_id", None)
                err = ConnectionError("QUIC stream reset")
                if sid is not None and sid in self._pending:
                    fut = self._pending.pop(sid)
                    self._bufs.pop(sid, None)
                    if not fut.done():
                        fut.set_exception(err)
                else:
                    self._fail_all("QUIC stream reset")

        async def request(
            self,
            op: int,
            payload: bytes,
            *,
            token: bytes | None = None,
        ) -> tuple[int, bytes]:
            if self._zk_closed:
                raise ConnectionError("QUIC connection is closed")
            stream_id = self._quic.get_next_available_stream_id(is_unidirectional=False)
            fut: asyncio.Future = asyncio.get_event_loop().create_future()
            self._pending[stream_id] = fut
            active_token = self._token if token is None else token
            if active_token:
                # Bearer JWT for workers running with ZAKURO_AUTH_REQUIRED=1:
                # high bit of the opcode + a length-prefixed token (see zakuro.auth.frame).
                op |= 0x80
                payload = len(active_token).to_bytes(2, "big") + active_token + payload
            frame = bytes([op]) + len(payload).to_bytes(4, "big") + payload
            self._quic.send_stream_data(stream_id, frame, end_stream=True)
            self.transmit()
            return cast("tuple[int, bytes]", await fut)

    return _Client


_ClientProtocolClass: type | None = None


def _client_protocol_class() -> type:
    global _ClientProtocolClass
    if _ClientProtocolClass is None:
        _ClientProtocolClass = _build_client_protocol_class()
    return _ClientProtocolClass


# --------------------------------------------------------------------------- #
# Processor
# --------------------------------------------------------------------------- #


class QuicProcessor(Processor):
    """Processor using QUIC transport to a Zakuro worker.

    URI scheme: ``quic://host:4433``.

    The processor is priority 20 (above HTTP's 10) so a worker advertising
    both should default to QUIC. Connections are pooled per target worker and
    multiplex concurrent bidirectional streams over a single TLS 1.3 handshake.
    """

    priority: ClassVar[int] = 20
    schemes: ClassVar[tuple[str, ...]] = ("quic",)

    def __init__(self, config: ProcessorConfig, compute: Compute) -> None:
        super().__init__(config, compute)
        self._cm: Any = None
        self._protocol: Any = None
        self._pool_key: tuple[object, ...] | None = None

    @classmethod
    def is_available(cls) -> bool:
        try:
            import aioquic  # noqa: F401

            return True
        except ImportError:
            return False

    def connect(self) -> None:
        if self._connected:
            return
        # Fast path: reuse an already-live pooled connection on the shared loop
        # without paying an extra cross-thread asyncio round-trip per RPC.
        loop = _ensure_loop()
        cert_dir = os.environ.get("ZAKURO_CLIENT_CERT_DIR", "").strip() or None
        key: tuple[object, ...] = (
            os.getpid(),
            id(loop),
            self._config.host,
            self._config.port,
            cert_dir,
        )
        entry = _pool.get(key)
        if entry is not None:
            cm, proto = entry
            if not getattr(proto, "_zk_closed", False):
                self._cm = cm
                self._protocol = proto
                self._pool_key = key
                self._connected = True
                return
        _run_sync(self._async_connect())
        self._connected = True

    async def _async_dial(self, key: tuple[object, ...], *, idle_timeout: float) -> tuple[Any, Any]:
        from aioquic.asyncio import connect
        from aioquic.quic.configuration import QuicConfiguration

        from zakuro.client_tls import apply_quic_client_tls

        config = QuicConfiguration(
            is_client=True,
            alpn_protocols=ALPN,
            verify_mode=ssl.CERT_NONE,
            # Default aioquic idle timeout is very long (30–60 s). For a
            # distributed-compute pool, 5 s is plenty — anything longer is
            # an unrecoverable failure and the caller would rather see
            # ConnectionError quickly so the allocator can route around it.
            idle_timeout=idle_timeout,
        )
        # Opt-in mTLS (ZAKURO_CLIENT_CERT_DIR); no-op when unset.
        apply_quic_client_tls(config)
        cm = connect(
            self._config.host,
            self._config.port,
            configuration=config,
            create_protocol=_client_protocol_class(),
        )
        proto: Any = await cm.__aenter__()

        def _evict() -> None:
            current = _pool.get(key)
            if current is not None and current[1] is proto:
                _pool.pop(key, None)

        proto._on_close = _evict
        _pool[key] = (cm, proto)
        return cm, proto

    async def _async_connect(
        self,
        *,
        force_new: bool = False,
        stale_protocol: Any = None,
        idle_timeout: float = _IDLE_TIMEOUT_S,
    ) -> None:
        key = _pool_key(self._config.host, self._config.port)
        lock = _connect_locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = _pool.get(key)
            if entry is not None:
                cm, proto = entry
                is_stale = (
                    force_new and (stale_protocol is None or proto is stale_protocol)
                ) or getattr(proto, "_zk_closed", False)
                if not is_stale:
                    self._cm = cm
                    self._protocol = proto
                    self._pool_key = key
                    return
                _pool.pop(key, None)
                with contextlib.suppress(Exception):
                    await cm.__aexit__(None, None, None)

            cm, proto = await self._async_dial(key, idle_timeout=idle_timeout)
            self._cm = cm
            self._protocol = proto
            self._pool_key = key

    def disconnect(self) -> None:
        """Release the processor's handle; the pooled QUIC connection stays warm."""
        self._protocol = None
        self._cm = None
        self._pool_key = None
        self._connected = False

    async def _async_disconnect(self) -> None:
        """Explicitly tear down this processor's connection and evict it from the pool."""
        key = self._pool_key
        proto = self._protocol
        cm = self._cm
        self._protocol = None
        self._cm = None
        self._pool_key = None
        self._connected = False
        if key is not None:
            current = _pool.get(key)
            if current is not None and current[1] is proto:
                _pool.pop(key, None)
        if cm is not None:
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)

    def _request_execute(self, payload: bytes) -> tuple[int, bytes]:
        """Send one OP_EXECUTE frame and return ``(status, body)``.

        One retry on connection-level failure: if the underlying QUIC
        connection dropped (worker bounced, network blip, stale pool
        connection), tear it down, dial again, and re-dispatch once.
        Protocol-level errors from the worker (stat != OK) are NOT retried —
        that's a deterministic failure the caller should see.
        """
        if not self._connected or self._protocol is None:
            raise RuntimeError("QuicProcessor not connected; use as a context manager.")
        payload = wrap_payload(payload)
        token = _auth_token()
        try:
            return cast(
                "tuple[int, bytes]",
                _run_sync(self._protocol.request(OP_EXECUTE, payload, token=token)),
            )
        except (ConnectionError, OSError, RuntimeError) as first_exc:
            if not self._reconnect():
                # Propagate the original failure — caller can decide what
                # to do. Reconnect attempt itself logs via Worker / Adaptive.
                raise first_exc
            return cast(
                "tuple[int, bytes]",
                _run_sync(self._protocol.request(OP_EXECUTE, payload, token=token)),
            )

    def execute(
        self,
        func_bytes: bytes,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> Any:
        # Carry the already-pickled function bytes without unpickling and
        # re-pickling on the client, enabling worker-side ZAKURO_FN_CACHE=1 hits.
        payload = build_execute_payload(func_bytes, args, kwargs)
        status, body = self._request_execute(payload)
        if status == STAT_OK:
            return load_reply(body)
        if status == STAT_USER_ERROR:
            # Raised by the remote code, not by reaching it: never retried.
            raise mark_remote(load_reply(body))
        raise RuntimeError(f"QUIC protocol error from worker: {body.decode(errors='replace')}")

    def execute_payload(self, payload: bytes, extra_headers: dict[str, str] | None = None) -> bytes:
        """Send a raw cloudpickle request payload via OP_EXECUTE and return the
        raw cloudpickle response bytes (result or exception object).

        Used by stateful ``@cls`` proxies. ``extra_headers`` is accepted for
        interface parity but unused — QUIC affinity is per-connection.
        """
        status, body = self._request_execute(payload)
        if status in (STAT_OK, STAT_USER_ERROR):
            return body
        raise RuntimeError(f"QUIC protocol error from worker: {body.decode(errors='replace')}")

    def _reconnect(self) -> bool:
        """Evict the broken pooled connection and dial a fresh one. Returns ``True``
        on success."""
        stale = self._protocol
        self._connected = False
        try:
            _run_sync(
                self._async_connect(
                    force_new=True,
                    stale_protocol=stale,
                    idle_timeout=_RECONNECT_HANDSHAKE_TIMEOUT_S,
                ),
                timeout=_RECONNECT_HANDSHAKE_TIMEOUT_S + 1.0,
            )
            self._connected = True
            return True
        except Exception:
            self._protocol = None
            self._cm = None
            return False

    def info(self) -> dict[str, Any]:
        if not self._connected or self._protocol is None:
            raise RuntimeError("QuicProcessor not connected.")
        import json

        status, body = _run_sync(self._protocol.request(OP_INFO, b"", token=_auth_token()))
        if status != STAT_OK:
            raise RuntimeError(f"info failed: {body!r}")
        return cast("dict[str, Any]", json.loads(body.decode()))

    def ping(self) -> bool:
        if not self._connected or self._protocol is None:
            return False
        try:
            status, _ = _run_sync(self._protocol.request(OP_HEALTH, b"", token=_auth_token()))
            return bool(status == STAT_OK)
        except Exception:
            return False
