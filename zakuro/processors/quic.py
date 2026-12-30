"""QUIC client processor.

Talks to a Zakuro QUIC worker using the binary protocol defined in
``docs/PROTOCOL.md``. One connection per ``Compute`` instance, one
bidirectional stream per call. The public ``Processor`` API is sync; this
module owns a background event-loop thread that drives aioquic.
"""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextlib
import ipaddress
import os
import ssl
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar, cast

from zakuro.errors import load_reply, mark_remote
from zakuro.processors._gpu_guard import refuse_if_too_few_gpus
from zakuro.processors._payload import build_execute_payload
from zakuro.processors.base import Processor, ProcessorConfig
from zakuro.security import InsecureTransportError
from zakuro.wire.keys import wrap_payload
from zakuro.worker.posture import payload_cap_or_default

if TYPE_CHECKING:
    from zakuro.compute import Compute

OP_EXECUTE = 1
OP_INFO = 2
OP_HEALTH = 3

STAT_OK = 0
STAT_USER_ERROR = 1
STAT_PROTOCOL_ERROR = 2
# Same value as zakuro.auth.frame.STAT_UNAUTHORIZED, not imported from there: zakuro.auth loads FastAPI,
# and processor discovery imports this module on the first remote call, whatever the transport.
STAT_UNAUTHORIZED = 3

ALPN = ["zk-worker"]
DEFAULT_PORT = 4433
_DEFAULT_IDLE_TIMEOUT_S = 60.0
_RECONNECT_HANDSHAKE_TIMEOUT_S = 2.0
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


class QuicPostSendError(ConnectionError):
    """Transport failure after a QUIC request frame was already transmitted.

    Subclasses ``ConnectionError`` while signalling to :class:`QuicProcessor`
    and :class:`~zakuro.adaptive.AdaptiveCompute` (ZAK-0014) that the worker
    may already be executing the call and retrying risks double-execution.
    """


def _is_loopback_host(host: str) -> bool:
    cleaned = host.strip().lower()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    if cleaned == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _insecure_quic_allowed() -> bool:
    return os.environ.get("ZAKURO_INSECURE_QUIC", "").strip().lower() in _TRUE_VALUES


def _resolve_quic_tls_settings(
    host: str,
    processor_options: dict[str, Any] | None = None,
) -> tuple[int, str | None]:
    """Return ``(verify_mode, cafile)`` for a QUIC dial to *host*.

    Defaults to ``ssl.CERT_REQUIRED`` for all non-loopback hosts so remote
    workers are verified against system / configured / mTLS CAs and a MITM
    cannot impersonate a worker or inject malicious cloudpickle replies.
    ``ssl.CERT_NONE`` is permitted only for loopback self-signed workers (when
    no mTLS/CA/``verify_tls=True`` is configured) or when explicitly opted in
    via ``ZAKURO_INSECURE_QUIC=1`` (or ``processor_options={"verify_tls": False}``).
    """
    opts = processor_options or {}
    if os.environ.get("ZAKURO_CLIENT_CERT_DIR", "").strip():
        return ssl.CERT_REQUIRED, None
    cafile = os.environ.get("ZAKURO_QUIC_CA_FILE", "").strip() or opts.get("cafile") or None
    if cafile:
        return ssl.CERT_REQUIRED, str(cafile)
    verify_opt = opts.get("verify_tls")
    if verify_opt is True:
        return ssl.CERT_REQUIRED, None
    if _is_loopback_host(host):
        return ssl.CERT_NONE, None
    if _insecure_quic_allowed() or verify_opt is False:
        return ssl.CERT_NONE, None
    return ssl.CERT_REQUIRED, None


def _ensure_safe_for_token(host: str, tls_verified: bool) -> None:
    """Refuse to send a bearer JWT over unverified TLS to a non-loopback peer."""
    if tls_verified or _is_loopback_host(host):
        return
    raise InsecureTransportError(
        f"Refusing to send auth token over unverified QUIC TLS to {host!r}. "
        "Configure trusted TLS certificates, ZAKURO_QUIC_CA_FILE, or "
        "ZAKURO_CLIENT_CERT_DIR instead of disabling certificate verification."
    )


def _idle_timeout_s() -> float:
    raw = os.environ.get("ZAKURO_QUIC_IDLE_TIMEOUT_S", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = float(raw)
            if val > 0:
                return val
    return _IDLE_TIMEOUT_S


_IDLE_TIMEOUT_S = _DEFAULT_IDLE_TIMEOUT_S
_IDLE_TIMEOUT_S = _idle_timeout_s()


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


def _pool_key(
    host: str,
    port: int,
    *,
    verify_mode: int | None = None,
    cafile: str | None = None,
) -> tuple[object, ...]:
    cert_dir = os.environ.get("ZAKURO_CLIENT_CERT_DIR", "").strip() or None
    loop_id = id(asyncio.get_running_loop())
    return (os.getpid(), loop_id, host, port, cert_dir, verify_mode, cafile)


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _loop_lock:
        if _loop is None or _loop.is_closed() or not _loop.is_running():
            loop = asyncio.new_event_loop()
            started = threading.Event()
            loop.call_soon(started.set)

            def _run(target_loop: asyncio.AbstractEventLoop = loop) -> None:
                asyncio.set_event_loop(target_loop)
                target_loop.run_forever()

            thread = threading.Thread(target=_run, daemon=True, name="zakuro-quic-loop")
            thread.start()
            started.wait()
            _loop = loop
            _loop_thread = thread
        return _loop


def _run_sync(coro: Any, timeout: float | None = None) -> Any:
    loop = _ensure_loop()
    fut = asyncio.run_coroutine_threadsafe(coro, loop)
    try:
        return fut.result(timeout=timeout)
    except (TimeoutError, concurrent.futures.TimeoutError):
        fut.cancel()
        raise


async def _async_close_all() -> None:
    loop_id = id(asyncio.get_running_loop())
    keys = [k for k in list(_pool) if len(k) > 1 and k[1] == loop_id]
    entries = [_pool.pop(k) for k in keys]
    for k in keys:
        # Leave any lock currently held by an in-flight dial in place so
        # concurrent _async_connect callers serialize cleanly on the same Lock.
        lock = _connect_locks.get(k)
        if lock is not None and not lock.locked():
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
            self._tls_verified: bool = True
            self._peer_host: str = ""

        def _fail_stream(self, stream_id: int, exc: Exception) -> None:
            self._bufs.pop(stream_id, None)
            fut = self._pending.pop(stream_id, None)
            if fut is not None and not fut.done():
                fut.set_exception(exc)

        def _fail_all(self, reason: str) -> None:
            self._zk_closed = True
            err = ConnectionError(f"QUIC connection terminated: {reason}")
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(err)
            self._pending.clear()
            self._bufs.clear()
            if self._on_close is not None:
                cb = self._on_close
                self._on_close = None
                cb()

        def connection_lost(self, exc: Exception | None) -> None:
            super().connection_lost(exc)
            self._fail_all(str(exc) if exc else "transport closed")

        def quic_event_received(self, event: Any) -> None:  # noqa: D401
            if isinstance(event, StreamDataReceived):
                sid = event.stream_id
                if sid not in self._pending:
                    self._bufs.pop(sid, None)
                    return
                buf = self._bufs.setdefault(sid, bytearray())
                data = event.data
                end_stream = bool(getattr(event, "end_stream", False))
                if len(buf) < 5:
                    if len(buf) + len(data) < 5:
                        buf.extend(data)
                        if end_stream:
                            self._fail_stream(
                                sid, QuicPostSendError("Truncated QUIC response stream")
                            )
                        return
                    need_hdr = 5 - len(buf)
                    buf.extend(data[:need_hdr])
                    rest = data[need_hdr:]
                else:
                    rest = data
                expected = int.from_bytes(buf[1:5], "big")
                limit = payload_cap_or_default()
                if expected > limit:
                    stop_fn = getattr(self._quic, "stop_stream", None)
                    if callable(stop_fn):
                        with contextlib.suppress(Exception):
                            stop_fn(sid, 0)
                    self._fail_stream(
                        sid,
                        QuicPostSendError(f"QUIC response payload {expected} exceeds cap {limit}"),
                    )
                    return
                remaining = (5 + expected) - len(buf)
                if remaining > 0 and rest:
                    buf.extend(rest[:remaining])
                if len(buf) < 5 + expected:
                    if end_stream:
                        self._fail_stream(sid, QuicPostSendError("Truncated QUIC response stream"))
                    return
                status = buf[0]
                payload = bytes(buf[5 : 5 + expected])
                self._bufs.pop(sid, None)
                fut = self._pending.pop(sid, None)
                if fut is not None and not fut.done():
                    fut.set_result((status, payload))
            elif isinstance(event, ConnectionTerminated):
                reason = getattr(event, "reason_phrase", "") or "QUIC connection dropped"
                self._fail_all(reason)
            elif isinstance(event, StreamReset):
                # Reset fails only the affected stream when identifiable.
                reset_sid = getattr(event, "stream_id", None)
                err = QuicPostSendError("QUIC stream reset")
                if reset_sid is not None and reset_sid in self._pending:
                    self._fail_stream(reset_sid, err)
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
            active_token = self._token if token is None else token
            if active_token:
                _ensure_safe_for_token(
                    getattr(self, "_peer_host", ""),
                    getattr(self, "_tls_verified", True),
                )
                # Bearer JWT for workers running with ZAKURO_AUTH_REQUIRED=1:
                # high bit of the opcode + a length-prefixed token (see zakuro.auth.frame).
                op |= 0x80
                payload = len(active_token).to_bytes(2, "big") + active_token + payload
            stream_id = self._quic.get_next_available_stream_id(is_unidirectional=False)
            fut: asyncio.Future = asyncio.get_running_loop().create_future()
            self._pending[stream_id] = fut
            sent = False
            try:
                frame = bytes([op]) + len(payload).to_bytes(4, "big") + payload
                self._quic.send_stream_data(stream_id, frame, end_stream=True)
                self.transmit()
                sent = True
                return cast("tuple[int, bytes]", await fut)
            except (ConnectionError, OSError) as exc:
                if sent and not isinstance(exc, (QuicPostSendError, TimeoutError)):
                    raise QuicPostSendError(str(exc)) from exc
                raise
            finally:
                self._pending.pop(stream_id, None)
                self._bufs.pop(stream_id, None)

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
        _run_sync(self._async_connect())
        self._connected = True
        try:
            refuse_if_too_few_gpus(
                "quic",
                self._config,
                self._compute.gpus,
                self.info,
                propagate=(InsecureTransportError,),
            )
        except Exception:
            self.disconnect()
            raise

    def _build_quic_config(self, *, idle_timeout: float) -> Any:
        from aioquic.quic.configuration import QuicConfiguration

        from zakuro.client_tls import apply_quic_client_tls

        verify_mode, cafile = _resolve_quic_tls_settings(
            self._config.host,
            getattr(self._compute, "processor_options", None),
        )
        config = QuicConfiguration(
            is_client=True,
            alpn_protocols=ALPN,
            verify_mode=verify_mode,
            idle_timeout=idle_timeout,
        )
        if cafile is not None:
            config.load_verify_locations(cafile=cafile)
        # Opt-in mTLS (ZAKURO_CLIENT_CERT_DIR); overrides verify_mode to CERT_REQUIRED.
        apply_quic_client_tls(config)
        return config

    async def _async_dial(self, key: tuple[object, ...], *, idle_timeout: float) -> tuple[Any, Any]:
        from aioquic.asyncio import connect

        config = self._build_quic_config(idle_timeout=idle_timeout)
        tls_verified = config.verify_mode == ssl.CERT_REQUIRED
        if _auth_token():
            _ensure_safe_for_token(self._config.host, tls_verified)
        cm = connect(
            self._config.host,
            self._config.port,
            configuration=config,
            create_protocol=_client_protocol_class(),
        )
        proto: Any = await cm.__aenter__()
        proto._tls_verified = tls_verified
        proto._peer_host = self._config.host

        def _evict() -> None:
            current = _pool.get(key)
            if current is not None and current[1] is proto:
                _pool.pop(key, None)

        displaced = _pool.get(key)
        proto._on_close = _evict
        _pool[key] = (cm, proto)
        if displaced is not None and displaced[1] is not proto:
            with contextlib.suppress(Exception):
                await displaced[0].__aexit__(None, None, None)
        return cm, proto

    async def _async_connect(
        self,
        *,
        force_new: bool = False,
        stale_protocol: Any = None,
        idle_timeout: float | None = None,
    ) -> None:
        verify_mode, cafile = _resolve_quic_tls_settings(
            self._config.host,
            getattr(self._compute, "processor_options", None),
        )
        key = _pool_key(
            self._config.host,
            self._config.port,
            verify_mode=verify_mode,
            cafile=cafile,
        )
        lock = _connect_locks.setdefault(key, asyncio.Lock())
        effective_idle = _idle_timeout_s() if idle_timeout is None else idle_timeout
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

            cm, proto = await self._async_dial(key, idle_timeout=effective_idle)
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
        token = _auth_token()
        try:
            # Wrap per send attempt so ZAKURO_WIRE=v2 retries carry a fresh
            # job_id nonce + issued_at_ms timestamp instead of hitting replay.
            return cast(
                "tuple[int, bytes]",
                _run_sync(self._protocol.request(OP_EXECUTE, wrap_payload(payload), token=token)),
            )
        except (ConnectionError, OSError) as first_exc:
            if isinstance(first_exc, (TimeoutError, QuicPostSendError)):
                # Per ZAK-0014, never retry once the OP_EXECUTE frame has been
                # transmitted (or timed out awaiting a reply).
                raise
            if not self._reconnect():
                # Propagate the original failure — caller can decide what
                # to do. Reconnect attempt itself logs via Worker / Adaptive.
                raise first_exc
            return cast(
                "tuple[int, bytes]",
                _run_sync(self._protocol.request(OP_EXECUTE, wrap_payload(payload), token=token)),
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
        if status == STAT_UNAUTHORIZED:
            detail = body.decode(errors="replace").strip()
            raise RuntimeError(
                f"QUIC protocol error (unauthorized): {detail or 'worker rejected credentials'}"
            )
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
        if status == STAT_UNAUTHORIZED:
            detail = body.decode(errors="replace").strip()
            raise RuntimeError(
                f"QUIC protocol error (unauthorized): {detail or 'worker rejected credentials'}"
            )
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
                    idle_timeout=_idle_timeout_s(),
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
