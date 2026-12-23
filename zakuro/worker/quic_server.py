"""QUIC worker server.

Binary, length-prefixed QUIC protocol replacing the HTTP ``/execute`` hot
path. See ``docs/PROTOCOL.md`` for the full wire spec. The semantics of the
EXECUTE payload are identical to the HTTP worker's ``/execute`` endpoint —
cloudpickle of ``{"func", "args", "kwargs"}`` in, cloudpickle of the result
(or exception) out — so callers can swap transport without touching payload
serialisation.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import json
import logging
import multiprocessing
import os
import secrets
import signal
from collections.abc import Callable
from concurrent.futures import Executor
from pathlib import Path
from typing import Any

import cloudpickle

try:
    from aioquic.asyncio import QuicConnectionProtocol, serve
    from aioquic.quic.configuration import QuicConfiguration
    from aioquic.quic.events import ConnectionTerminated, StreamDataReceived, StreamReset
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "QUIC worker transport requires aioquic; install the `[worker]` extra."
    ) from exc

from zakuro.auth.frame import (
    _SCOPES,
    AUTH_FLAG,
    STAT_UNAUTHORIZED,
    FrameAuthError,
    authorize_frame,
)
from zakuro.auth.jwt import Claims, JwtError, authorize_token
from zakuro.auth.middleware import failure_reason
from zakuro.worker.envelope import EnvelopeRejectedError, unwrap_payload
from zakuro.worker.info import GpuInfo, gpu_info, probe_gpus, worker_info
from zakuro.worker.pool import JobPool
from zakuro.worker.posture import (
    is_auth_required,
    payload_cap_or_default,
    validate_auth_config,
    validate_wire_config,
)

logger = logging.getLogger(__name__)

OP_EXECUTE = 1
OP_INFO = 2
OP_HEALTH = 3
# Streaming chunk for a multi-chunk dispatch (#175). Each frame carries one
# ChunkFrame; the worker reassembles a stream in order via
# zakuro.wire.streaming.ChunkReassembler and, once last=True arrives, treats the
# concatenated bytes exactly like an OP_EXECUTE payload (same envelope gate).
OP_EXECUTE_CHUNK = 4

STAT_OK = 0
STAT_USER_ERROR = 1
STAT_PROTOCOL_ERROR = 2
# A chunk was accepted but more are expected before the stream can be
# assembled; only the final chunk's stream carries the execution result.
# Kept distinct from zakuro.auth.frame.STAT_UNAUTHORIZED (3).
STAT_CHUNK_ACK = 4

ALPN = ["zk-worker"]
DEFAULT_PORT = 4433
_CERT_DIR = Path.home() / ".zakuro"
_CERT_PATH = _CERT_DIR / "quic_worker_cert.pem"
_KEY_PATH = _CERT_DIR / "quic_worker_key.pem"


def _execute_payload(payload: bytes, *, tenant_id: str | None = None) -> tuple[int, bytes]:
    """Run an EXECUTE payload and return ``(status, response_bytes)``.

    Honours the request ``action`` (``execute`` / ``create_instance`` /
    ``call_method`` / ``release_instance``) so stateful ``@cls`` proxies work
    over QUIC exactly as over HTTP, sharing the worker's tenant-scoped
    in-process instance store. Differentiates protocol errors (``stat=2``:
    malformed request) from user errors (``stat=1``: the call raised). Must
    run on a worker thread.
    """
    from zakuro.worker import executor as _executor

    try:
        # ZAKURO_WIRE=v1|v2: verify the HMAC before any unpickling.
        payload, env = unwrap_payload(payload)
    except EnvelopeRejectedError:
        return STAT_PROTOCOL_ERROR, b"unauthorized: invalid or unsigned envelope"
    effective_tenant = (
        tenant_id if tenant_id is not None else (env.tenant_id if env is not None else None)
    )
    try:
        # Functions load through zakuro.worker.fncache (off unless
        # ZAKURO_FN_CACHE=1), matching the HTTP worker hot path.
        from zakuro.worker.fncache import loads_payload

        data = loads_payload(payload)
    except Exception as exc:
        return STAT_PROTOCOL_ERROR, f"malformed cloudpickle: {exc!r}".encode()
    if not isinstance(data, dict):
        return STAT_PROTOCOL_ERROR, b"malformed request: expected a dict payload"

    action = data.get("action", "execute")
    try:
        if action == "execute" or "func" in data:
            func = data["func"]
            args = data.get("args", ())
            kwargs = data.get("kwargs", {})

            def _run() -> Any:
                return func(*args, **kwargs)

        elif action == "create_instance":
            klass = data["klass"]
            args = data.get("args", ())
            kwargs = data.get("kwargs", {})
            client_id = data.get("instance_id")

            def _run() -> Any:
                return _executor._create_instance_action(
                    klass, args, kwargs, client_id=client_id, tenant_id=effective_tenant
                )

        elif action == "release_instance":
            release_id = data["instance_id"]

            def _run() -> Any:
                return _executor._release_instance_action(release_id, tenant_id=effective_tenant)

        elif action == "call_method":
            instance_id = data["instance_id"]
            method_name = data["method"]
            args = data.get("args", ())
            kwargs = data.get("kwargs", {})

            def _run() -> Any:
                return _executor._call_method_action(
                    instance_id, method_name, args, kwargs, tenant_id=effective_tenant
                )

        else:
            return STAT_PROTOCOL_ERROR, f"unknown action: {action!r}".encode()
    except KeyError as exc:
        return STAT_PROTOCOL_ERROR, f"malformed request dict: missing key {exc}".encode()

    try:
        result = _run()
        serialized = cloudpickle.dumps(result)
    except _executor.InstanceStoreFullError as exc:
        return STAT_PROTOCOL_ERROR, str(exc).encode()
    except Exception as exc:
        try:
            return STAT_USER_ERROR, cloudpickle.dumps(exc)
        except Exception:
            return STAT_USER_ERROR, cloudpickle.dumps(RuntimeError(f"{type(exc).__name__}: {exc}"))
    return STAT_OK, serialized


def _execute_payload_job(job: bytes | tuple[bytes, str | None]) -> tuple[int, bytes]:
    """Pool entry point forwarding an optional verified ``tenant_id``."""
    if isinstance(job, tuple):
        payload, tenant_id = job
        return _execute_payload(payload, tenant_id=tenant_id)
    return _execute_payload(job)


def _info_payload(gpus: GpuInfo | None = None) -> bytes:
    """Build the INFO JSON response body. Shape mirrors HTTP ``/info``."""
    info = worker_info(probe_gpus() if gpus is None else gpus)
    return json.dumps({**info, "transport": "quic"}, separators=(",", ":")).encode()


def _frame(status: int, payload: bytes) -> bytes:
    return bytes([status]) + len(payload).to_bytes(4, "big") + payload


_DEFAULT_MAX_OPEN_STREAMS = 128
_DEFAULT_MAX_PREAUTH_BYTES = 64 * 1024  # 64 KiB aggregate pre-auth buffer per connection


def _safe_max_open_streams() -> int:
    raw = os.environ.get("ZAKURO_QUIC_MAX_OPEN_STREAMS", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = int(raw)
            if val > 0:
                return val
    return _DEFAULT_MAX_OPEN_STREAMS


def _safe_max_conn_buffered_bytes() -> int:
    raw = os.environ.get("ZAKURO_QUIC_MAX_CONN_BYTES", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = int(raw)
            if val > 0:
                return val
    # Default: 1x single-frame cap (+ 5-byte frame header) across all concurrent
    # in-flight streams on one connection so multiplexing cannot multiply RAM.
    return payload_cap_or_default() + 5


def _safe_max_preauth_bytes() -> int:
    raw = os.environ.get("ZAKURO_QUIC_MAX_PREAUTH_BYTES", "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            val = int(raw)
            if val > 0:
                return val
    return min(_DEFAULT_MAX_PREAUTH_BYTES, _safe_max_conn_buffered_bytes())


class PayloadTooLargeError(Exception):
    """A frame's declared length or aggregate buffer exceeds the inbound cap."""


class ConnectionBufferExceededError(PayloadTooLargeError):
    """Aggregate buffered bytes across open streams on one connection exceeded the cap."""


class _StreamBuffer:
    """Per-stream framing state: accumulates bytes until a full request is in."""

    __slots__ = ("buf", "offset", "op", "expected", "authed", "claims", "token_prefix_len")

    def __init__(self) -> None:
        self.buf = bytearray()
        self.offset: int = 0
        self.op: int | None = None
        self.expected: int | None = None
        self.authed: bool = False
        self.claims: Claims | None = None
        self.token_prefix_len: int = 0

    def reset(self) -> None:
        """Clear all buffered bytes and framing state."""
        self.buf.clear()
        self.offset = 0
        self.op = None
        self.expected = None
        self.authed = False
        self.claims = None
        self.token_prefix_len = 0

    def _check_budget(
        self,
        add_bytes: int,
        *,
        other_conn_bytes: int,
        max_conn_bytes: int,
        enforce_preauth: bool,
        other_preauth_bytes: int,
        max_preauth_bytes: int,
    ) -> None:
        if add_bytes <= 0:
            return
        projected_conn = other_conn_bytes + len(self.buf) + add_bytes
        if projected_conn > max_conn_bytes:
            self.reset()
            raise ConnectionBufferExceededError(
                f"connection buffer limit exceeded ({max_conn_bytes} bytes)"
            )
        if enforce_preauth and not self.authed:
            projected_preauth = other_preauth_bytes + len(self.buf) + add_bytes
            if projected_preauth > max_preauth_bytes:
                self.reset()
                raise ConnectionBufferExceededError(
                    f"pre-auth buffer limit exceeded ({max_preauth_bytes} bytes)"
                )

    def feed(self, data: bytes) -> tuple[int, bytes] | None:
        """Append bytes; return ``(op, payload)`` once a full frame is ready."""
        limit = payload_cap_or_default()
        return self.feed_bounded(
            data,
            max_payload=limit,
            other_conn_bytes=0,
            max_conn_bytes=limit + 5,
            enforce_preauth=False,
            other_preauth_bytes=0,
            max_preauth_bytes=limit + 5,
        )

    def feed_bounded(
        self,
        data: bytes,
        *,
        max_payload: int,
        other_conn_bytes: int,
        max_conn_bytes: int,
        enforce_preauth: bool,
        other_preauth_bytes: int,
        max_preauth_bytes: int,
    ) -> tuple[int, bytes] | None:
        """Append bytes with immediate header length validation, pre-auth JWT gate,
        and per-connection aggregate buffer enforcement."""
        rest = data
        if self.op is None:
            have_hdr = len(self.buf) - self.offset
            if have_hdr + len(rest) < 5:
                self._check_budget(
                    len(rest),
                    other_conn_bytes=other_conn_bytes,
                    max_conn_bytes=max_conn_bytes,
                    enforce_preauth=enforce_preauth,
                    other_preauth_bytes=other_preauth_bytes,
                    max_preauth_bytes=max_preauth_bytes,
                )
                self.buf.extend(rest)
                return None
            need_hdr = 5 - have_hdr
            self._check_budget(
                need_hdr,
                other_conn_bytes=other_conn_bytes,
                max_conn_bytes=max_conn_bytes,
                enforce_preauth=enforce_preauth,
                other_preauth_bytes=other_preauth_bytes,
                max_preauth_bytes=max_preauth_bytes,
            )
            self.buf.extend(rest[:need_hdr])
            rest = rest[need_hdr:]
            op_byte = self.buf[self.offset]
            declared = int.from_bytes(self.buf[self.offset + 1 : self.offset + 5], "big")
            # Reject oversized declared frames immediately on the 5-byte prefix
            # before buffering any payload bytes.
            if declared > max_payload:
                self.reset()
                raise PayloadTooLargeError(f"declared payload {declared} exceeds cap {max_payload}")
            if 5 + declared > max_conn_bytes:
                self.reset()
                raise ConnectionBufferExceededError(
                    f"declared frame {5 + declared} exceeds connection cap {max_conn_bytes}"
                )
            self.op = op_byte
            self.expected = declared
            self.offset += 5
            if enforce_preauth:
                base = op_byte & ~AUTH_FLAG & 0xFF
                scope = _SCOPES.get(base)
                if base in _SCOPES and scope is not None:
                    if not (op_byte & AUTH_FLAG):
                        logger.warning("auth refused: missing_token")
                        self.reset()
                        raise FrameAuthError
                    if declared < 2:
                        logger.warning("auth refused: malformed_frame")
                        self.reset()
                        raise FrameAuthError

        assert self.op is not None and self.expected is not None

        # When ZAKURO_AUTH_REQUIRED is set, validate the leading bearer JWT as
        # soon as its bytes arrive so an unauthenticated peer cannot buffer
        # megabytes of payload before authentication runs.
        if enforce_preauth and not self.authed:
            base = self.op & ~AUTH_FLAG & 0xFF
            scope = _SCOPES.get(base)
            if base in _SCOPES and scope is not None:
                payload_have = len(self.buf) - self.offset
                if payload_have < 2:
                    need_tlen = min(2 - payload_have, len(rest))
                    self._check_budget(
                        need_tlen,
                        other_conn_bytes=other_conn_bytes,
                        max_conn_bytes=max_conn_bytes,
                        enforce_preauth=True,
                        other_preauth_bytes=other_preauth_bytes,
                        max_preauth_bytes=max_preauth_bytes,
                    )
                    self.buf.extend(rest[:need_tlen])
                    rest = rest[need_tlen:]
                    payload_have = len(self.buf) - self.offset
                    if payload_have < 2:
                        return None
                token_len = int.from_bytes(self.buf[self.offset : self.offset + 2], "big")
                token_total = 2 + token_len
                if token_total > self.expected or 5 + token_total > max_preauth_bytes:
                    logger.warning("auth refused: malformed_frame")
                    self.reset()
                    raise FrameAuthError
                if payload_have < token_total:
                    need_tok = min(token_total - payload_have, len(rest))
                    self._check_budget(
                        need_tok,
                        other_conn_bytes=other_conn_bytes,
                        max_conn_bytes=max_conn_bytes,
                        enforce_preauth=True,
                        other_preauth_bytes=other_preauth_bytes,
                        max_preauth_bytes=max_preauth_bytes,
                    )
                    self.buf.extend(rest[:need_tok])
                    rest = rest[need_tok:]
                    payload_have = len(self.buf) - self.offset
                    if payload_have < token_total:
                        return None
                token = self.buf[self.offset + 2 : self.offset + token_total].decode(
                    "utf-8", "replace"
                )
                try:
                    claims = authorize_token(token, scope)
                except JwtError as exc:
                    logger.warning("auth refused: %s", failure_reason(exc))
                    self.reset()
                    raise FrameAuthError from None
                self.authed = True
                self.claims = claims
                self.token_prefix_len = token_total

        remaining = self.expected - (len(self.buf) - self.offset)
        take = min(len(rest), remaining)
        if take > 0:
            self._check_budget(
                take,
                other_conn_bytes=other_conn_bytes,
                max_conn_bytes=max_conn_bytes,
                enforce_preauth=enforce_preauth,
                other_preauth_bytes=other_preauth_bytes,
                max_preauth_bytes=max_preauth_bytes,
            )
            self.buf.extend(rest[:take])

        if len(self.buf) - self.offset < self.expected:
            return None
        start = self.offset
        end = start + self.expected
        payload = bytes(self.buf[start:end])
        op = self.op
        self.buf.clear()
        self.offset = 0
        self.op = None
        self.expected = None
        return op, payload


class WorkerQuicProtocol(QuicConnectionProtocol):
    """One instance per accepted QUIC connection.

    Streams are independent; each carries exactly one request/response pair.
    """

    def __init__(self, *args: Any, executor: Executor, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._executor: Executor = executor
        self._streams: dict[int, _StreamBuffer] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._active_request_streams: set[int] = set()
        self._quic_to_chunk_streams: dict[int, set[int]] = {}
        self._reset_streams: set[int] = set()
        self._zk_closed = False
        # Multi-chunk dispatches span several QUIC streams sharing one
        # ChunkFrame.stream_id; reassembly state is per connection. Capped at
        # the same inbound payload limit as a single frame.
        from zakuro.wire.streaming import ChunkReassembler

        self._reassembler = ChunkReassembler(max_stream_bytes=payload_cap_or_default())

    def _active_req_set(self) -> set[int]:
        active = getattr(self, "_active_request_streams", None)
        if active is None:
            active = set()
            self._active_request_streams = active
        return active

    def _chunk_stream_map(self) -> dict[int, set[int]]:
        mapping = getattr(self, "_quic_to_chunk_streams", None)
        if mapping is None:
            mapping = {}
            self._quic_to_chunk_streams = mapping
        return mapping

    def _drop_stream_buf(self, stream_id: int) -> None:
        sb = self._streams.pop(stream_id, None)
        if sb is not None:
            sb.reset()

    def _stop_peer_stream(self, stream_id: int) -> None:
        stop_fn = getattr(self._quic, "stop_stream", None)
        if callable(stop_fn):
            with contextlib.suppress(Exception):
                stop_fn(stream_id, 0)

    def _cleanup_connection(self) -> None:
        self._zk_closed = True
        for sb in self._streams.values():
            sb.reset()
        self._streams.clear()
        self._active_req_set().clear()
        self._chunk_stream_map().clear()
        self._reset_streams.clear()
        self._reassembler.reset()
        for task in list(self._tasks):
            if not task.done():
                task.cancel()
        self._tasks.clear()

    def connection_lost(self, exc: Exception | None) -> None:
        self._cleanup_connection()
        super().connection_lost(exc)

    def quic_event_received(self, event: Any) -> None:
        if isinstance(event, StreamDataReceived):
            if self._zk_closed:
                return
            sb = self._streams.get(event.stream_id)
            if sb is None:
                max_open = _safe_max_open_streams()
                if len(self._streams) >= max_open:
                    self._stop_peer_stream(event.stream_id)
                    self._quic.send_stream_data(
                        event.stream_id,
                        _frame(STAT_PROTOCOL_ERROR, b"too many concurrent open streams"),
                        end_stream=True,
                    )
                    self.transmit()
                    return
                sb = _StreamBuffer()
                self._streams[event.stream_id] = sb
            max_payload = payload_cap_or_default()
            max_conn = _safe_max_conn_buffered_bytes()
            enforce_preauth = is_auth_required()
            max_preauth = _safe_max_preauth_bytes()
            other_conn_bytes = sum(
                len(s.buf) for sid, s in self._streams.items() if sid != event.stream_id
            )
            other_preauth_bytes = (
                sum(
                    len(s.buf)
                    for sid, s in self._streams.items()
                    if sid != event.stream_id and not s.authed
                )
                if enforce_preauth
                else 0
            )
            try:
                frame = sb.feed_bounded(
                    event.data,
                    max_payload=max_payload,
                    other_conn_bytes=other_conn_bytes,
                    max_conn_bytes=max_conn,
                    enforce_preauth=enforce_preauth,
                    other_preauth_bytes=other_preauth_bytes,
                    max_preauth_bytes=max_preauth,
                )
            except FrameAuthError:
                self._drop_stream_buf(event.stream_id)
                self._stop_peer_stream(event.stream_id)
                self._quic.send_stream_data(
                    event.stream_id, _frame(STAT_UNAUTHORIZED, b""), end_stream=True
                )
                self.transmit()
                return
            except PayloadTooLargeError as exc:
                self._drop_stream_buf(event.stream_id)
                self._stop_peer_stream(event.stream_id)
                self._quic.send_stream_data(
                    event.stream_id,
                    _frame(STAT_PROTOCOL_ERROR, str(exc).encode()),
                    end_stream=True,
                )
                self.transmit()
                return
            if frame is None:
                if getattr(event, "end_stream", False):
                    self._drop_stream_buf(event.stream_id)
                return
            self._streams.pop(event.stream_id, None)
            jwt_tenant: str | None = None
            if sb.authed:
                op = frame[0] & ~AUTH_FLAG & 0xFF
                payload = frame[1][sb.token_prefix_len :]
                jwt_tenant = sb.claims.tenant_id if sb.claims is not None else None
            else:
                try:
                    op, payload = authorize_frame(frame[0], frame[1])
                except FrameAuthError:
                    # Refuse before anything is deserialized or executed.
                    self._quic.send_stream_data(
                        event.stream_id, _frame(STAT_UNAUTHORIZED, b""), end_stream=True
                    )
                    self.transmit()
                    return
            active_reqs = self._active_req_set()
            active_reqs.add(event.stream_id)
            task = asyncio.ensure_future(
                self._handle_request(event.stream_id, op, payload, jwt_tenant=jwt_tenant)
            )
            self._tasks.add(task)

            def _on_done(t: asyncio.Task[Any], sid: int = event.stream_id) -> None:
                self._tasks.discard(t)
                active_reqs.discard(sid)
                self._reset_streams.discard(sid)
                self._chunk_stream_map().pop(sid, None)

            task.add_done_callback(_on_done)
        elif isinstance(event, ConnectionTerminated):
            self._cleanup_connection()
        elif isinstance(event, StreamReset):
            sid = getattr(event, "stream_id", None)
            if sid is not None:
                self._drop_stream_buf(sid)
                if sid in self._active_req_set():
                    self._reset_streams.add(sid)
                chunk_sids = self._chunk_stream_map().pop(sid, None)
                if chunk_sids:
                    for csid in chunk_sids:
                        self._reassembler.drop_stream(csid)

    async def _run_in_pool(
        self, fn: Callable[[Any], tuple[int, bytes]], arg: Any
    ) -> tuple[int, bytes]:
        if isinstance(self._executor, JobPool):
            return await self._executor.run(fn, arg)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, fn, arg)

    async def _handle_request(
        self,
        stream_id: int,
        op: int,
        payload: bytes,
        *,
        jwt_tenant: str | None = None,
    ) -> None:
        if self._zk_closed or stream_id in self._reset_streams:
            self._reset_streams.discard(stream_id)
            return
        try:
            if op == OP_EXECUTE:
                job_arg: bytes | tuple[bytes, str | None] = (
                    payload if jwt_tenant is None else (payload, jwt_tenant)
                )
                status, body = await self._run_in_pool(_execute_payload_job, job_arg)
            elif op == OP_EXECUTE_CHUNK:
                status, body = await self._handle_chunk(
                    payload, quic_stream_id=stream_id, jwt_tenant=jwt_tenant
                )
            elif op == OP_INFO:
                status, body = STAT_OK, _info_payload(await gpu_info())
            elif op == OP_HEALTH:
                status, body = STAT_OK, b'{"status":"ok"}'
            else:
                status, body = (
                    STAT_PROTOCOL_ERROR,
                    f"unknown opcode: {op}".encode(),
                )
        except asyncio.CancelledError:
            return
        except Exception as exc:  # defensive — worker bug
            logger.exception("unhandled server error")
            status, body = STAT_PROTOCOL_ERROR, f"server: {exc!r}".encode()

        if self._zk_closed or stream_id in self._reset_streams:
            self._reset_streams.discard(stream_id)
            return
        try:
            self._quic.send_stream_data(stream_id, _frame(status, body), end_stream=True)
            self.transmit()
        except Exception:
            logger.debug("dropping reply for closed QUIC stream %s", stream_id)

    async def _handle_chunk(
        self,
        payload: bytes,
        *,
        quic_stream_id: int | None = None,
        jwt_tenant: str | None = None,
    ) -> tuple[int, bytes]:
        """Decode a ChunkFrame, feed the reassembler, execute on ``last=True``.

        Returns ``(STAT_CHUNK_ACK, b"")`` while more chunks are expected,
        ``(STAT_PROTOCOL_ERROR, reason)`` on a malformed / out-of-order chunk,
        and on the final chunk the result of :func:`_execute_payload` on the
        reassembled bytes -- which passes them through the same
        ``unwrap_payload`` gate (HMAC under ``ZAKURO_WIRE``) as OP_EXECUTE.
        """
        from zakuro.wire import WireError, decode_chunk_frame
        from zakuro.wire.streaming import ChunkTenantMismatchError, StreamingError

        try:
            chunk = decode_chunk_frame(payload)
        except WireError as exc:
            return STAT_PROTOCOL_ERROR, f"malformed chunk: {exc!r}".encode()
        try:
            assembled = self._reassembler.feed(chunk, tenant_id=jwt_tenant)
        except ChunkTenantMismatchError:
            return STAT_PROTOCOL_ERROR, b"chunk rejected: tenant mismatch on stream"
        except StreamingError as exc:
            return STAT_PROTOCOL_ERROR, f"chunk rejected: {exc!r}".encode()
        if assembled is None:
            if quic_stream_id is not None:
                self._chunk_stream_map().setdefault(quic_stream_id, set()).add(chunk.stream_id)
            return STAT_CHUNK_ACK, b""
        job_arg: bytes | tuple[bytes, str | None] = (
            assembled if jwt_tenant is None else (assembled, jwt_tenant)
        )
        return await self._run_in_pool(_execute_payload_job, job_arg)


def _atomic_write_private_file(path: Path, data: bytes) -> None:
    """Atomically write *data* to *path*, readable only by its owner from creation."""
    path.parent.mkdir(parents=True, exist_ok=True)
    last_err: OSError | None = None
    for _ in range(16):
        tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
        try:
            fd = os.open(
                str(tmp_path),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError as exc:
            last_err = exc
            continue
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
            os.replace(tmp_path, path)
            return
        except BaseException:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
    raise OSError(f"failed to create temp file for {path}") from last_err


def _ensure_certificate() -> tuple[Path, Path]:
    """Generate a self-signed cert + key if absent; return their paths."""
    if _CERT_PATH.exists() and _KEY_PATH.exists():
        return _CERT_PATH, _KEY_PATH

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    _CERT_DIR.mkdir(parents=True, exist_ok=True)

    key = ec.generate_private_key(ec.SECP256R1())
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365 * 5))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost")]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    _atomic_write_private_file(_KEY_PATH, key_pem)
    _atomic_write_private_file(_CERT_PATH, cert_pem)
    return _CERT_PATH, _KEY_PATH


async def _run_server(
    host: str,
    port: int,
    executor: Executor,
    ready: asyncio.Event | None,
) -> None:
    validate_auth_config()
    validate_wire_config()
    config = QuicConfiguration(
        alpn_protocols=ALPN,
        is_client=False,
        max_datagram_frame_size=65536,
    )
    from zakuro.worker.tls import (
        apply_quic_mtls,
        load_server_tls,
        mtls_enabled,
        require_quic_client_cert,
    )

    mtls_material = load_server_tls() if mtls_enabled() else None
    if mtls_material is not None:
        # ZAKURO_CERT_DIR: serve the configured cert and require client certs.
        apply_quic_mtls(config, mtls_material)
    else:
        cert_path, key_path = _ensure_certificate()
        config.load_cert_chain(str(cert_path), str(key_path))

    def _factory(*args: Any, **kwargs: Any) -> WorkerQuicProtocol:
        if mtls_material is not None:
            require_quic_client_cert(args[0], mtls_material)
        return WorkerQuicProtocol(*args, executor=executor, **kwargs)

    server = await serve(
        host=host,
        port=port,
        configuration=config,
        create_protocol=_factory,
    )
    logger.info("QUIC worker listening on %s:%s", host, port)
    if ready is not None:
        ready.set()

    stop_event = asyncio.Event()
    try:
        loop = asyncio.get_event_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Windows or sub-thread: callers drive the stop via ready/cancel.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop_event.set)
        await stop_event.wait()
    finally:
        server.close()


def run_quic_worker(
    host: str = "0.0.0.0",
    port: int = DEFAULT_PORT,
    max_workers: int | None = None,
) -> None:
    """Blocking entry point. Runs the QUIC worker until SIGINT/SIGTERM."""
    executor = JobPool(
        max_workers=max_workers or multiprocessing.cpu_count(),
    )
    try:
        asyncio.run(_run_server(host, port, executor, ready=None))
    finally:
        executor.shutdown(wait=True)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Zakuro QUIC worker")
    parser.add_argument("--host", default=os.environ.get("ZAKURO_HOST", "0.0.0.0"))
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("ZAKURO_PORT", str(DEFAULT_PORT))),
    )
    parser.add_argument("--worker-name", default=None)
    args = parser.parse_args()
    if args.worker_name:
        os.environ["ZAKURO_WORKER_NAME"] = args.worker_name
    logging.basicConfig(level=logging.INFO)
    from zakuro.worker.posture import InsecureBindError, StartupConfigError, resolve_listener

    try:
        host = resolve_listener(args.host, args.port)
    except (InsecureBindError, StartupConfigError) as exc:
        raise SystemExit(str(exc)) from exc
    run_quic_worker(host=host, port=args.port)


if __name__ == "__main__":
    main()
