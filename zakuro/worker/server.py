"""FastAPI worker server for executing remote functions."""

from __future__ import annotations

import asyncio
import multiprocessing
import struct
from collections.abc import Sequence
from typing import Any

import cloudpickle
from starlette.types import ASGIApp, Receive, Scope, Send

try:
    from fastapi import FastAPI, HTTPException, Request, Response
    from fastapi.responses import JSONResponse
except ImportError as exc:  # pragma: no cover - requires the [worker] extra to be absent
    raise ImportError(
        "Running the Zakuro worker requires the `[worker]` extra "
        "(fastapi, uvicorn, psutil). Install it with "
        "`pip install 'zakuro-ai[worker]'` (or `uv pip install '.[worker]'` "
        "from a source checkout)."
    ) from exc

import contextlib

from fastapi import Depends

from zakuro import __version__
from zakuro.auth.middleware import ANONYMOUS_CLAIMS, require_jwt_scope
from zakuro.observability import (
    init_logging,
    init_metrics,
    init_sentry,
    init_tracing,
    instrument_fastapi_app,
    instrument_httpx,
    mount_metrics_endpoint,
)
from zakuro.worker.envelope import EnvelopeRejectedError, unwrap_payload
from zakuro.worker.executor import execute_function
from zakuro.worker.info import gpu_info, worker_info
from zakuro.worker.pool import JobPool
from zakuro.worker.posture import max_payload_bytes, validate_auth_config, validate_wire_config

# Scoped dependencies built once at import so FastAPI captures them in its
# dependant tree.
_REQUIRE_EXEC = require_jwt_scope("exec:fn")
_REQUIRE_INFO = require_jwt_scope("worker:info")
_EXEC_CLAIMS = Depends(_REQUIRE_EXEC)

# Structured logging + Sentry + Prometheus + OpenTelemetry, as early as
# possible. Each is a no-op when its optional dependency (the
# ``[observability]`` extra) is missing or its env var (SENTRY_DSN /
# OTEL_EXPORTER_OTLP_ENDPOINT) is unset.
init_logging("worker")
init_sentry("worker")
init_metrics()
init_tracing("worker")
instrument_httpx()  # outbound calls carry W3C traceparent for cross-hop stitching

app = FastAPI(
    title="Zakuro Worker",
    description="Worker node for Zakuro distributed computing",
    version=__version__,
)

# /metrics endpoint (gated on `metrics:read` JWT scope when ZAKURO_AUTH_REQUIRED
# is set); no-op when prometheus_client is not installed.
mount_metrics_endpoint(app)
# FastAPI auto-instrumentation; no-op without the extra. Must follow ``app``.
instrument_fastapi_app(app)

# Thread pool for function execution (threads share memory, so instance
# state in executor._instances is visible to all workers)
executor: JobPool | None = None

# Reusable readiness-probe clients so periodic /ready and /health scrapes do
# not construct a fresh httpx.AsyncClient / Minio pool on every request.
_probe_http_client: Any = None
_probe_http_loop: asyncio.AbstractEventLoop | None = None
_probe_http_client_cls: Any = None
_probe_minio_cache: tuple[tuple[str, str, str, bool, Any], Any] | None = None


async def _get_probe_http_client() -> Any:
    """Return a reusable ``httpx.AsyncClient`` bound to the current event loop."""
    global _probe_http_client, _probe_http_loop, _probe_http_client_cls
    import httpx

    loop = asyncio.get_running_loop()
    client_cls = httpx.AsyncClient
    if (
        _probe_http_client is not None
        and not getattr(_probe_http_client, "is_closed", False)
        and _probe_http_loop is loop
        and _probe_http_client_cls is client_cls
    ):
        return _probe_http_client
    old = _probe_http_client
    old_loop = _probe_http_loop
    _probe_http_client = client_cls(timeout=2.0)
    _probe_http_loop = loop
    _probe_http_client_cls = client_cls
    if old is not None and not getattr(old, "is_closed", False) and old_loop is loop:
        with contextlib.suppress(Exception):
            await old.aclose()
    return _probe_http_client


def _get_probe_minio_client(
    endpoint: str,
    access_key: str,
    secret_key: str,
    secure: bool,
) -> Any:
    """Return a cached ``Minio`` client keyed by its connection tuple."""
    global _probe_minio_cache
    from minio import Minio

    key = (endpoint, access_key, secret_key, secure, Minio)
    cached = _probe_minio_cache
    if cached is not None and cached[0] == key:
        return cached[1]
    client = Minio(
        endpoint,
        access_key=access_key,
        secret_key=secret_key,
        secure=secure,
    )
    _probe_minio_cache = (key, client)
    return client


async def _close_probe_clients() -> None:
    """Close and clear cached readiness-probe clients on shutdown."""
    global _probe_http_client, _probe_http_loop, _probe_http_client_cls, _probe_minio_cache
    client = _probe_http_client
    loop = _probe_http_loop
    _probe_http_client = None
    _probe_http_loop = None
    _probe_http_client_cls = None
    _probe_minio_cache = None
    if client is not None and not getattr(client, "is_closed", False):
        with contextlib.suppress(Exception):
            running = asyncio.get_running_loop()
            if loop is None or loop is running:
                await client.aclose()


@app.on_event("startup")
async def startup() -> None:
    """Initialize thread pool on startup."""
    global executor
    validate_auth_config()
    validate_wire_config()
    executor = JobPool(max_workers=multiprocessing.cpu_count())


@app.on_event("shutdown")
async def shutdown() -> None:
    """Cleanup on shutdown."""
    global executor
    await _close_probe_clients()
    if executor:
        executor.shutdown(wait=True)


async def _check_event_loop_responsive() -> bool:
    """Yield to the loop and confirm we get scheduled back. Catches a
    hung loop scenario where the worker process is up but starved."""
    try:
        await asyncio.wait_for(asyncio.sleep(0), timeout=1.0)
        return True
    except (asyncio.TimeoutError, asyncio.CancelledError):
        return False


async def _check_executor_ready() -> bool:
    """Has the FastAPI startup event fired and the executor been wired?"""
    return executor is not None


async def _check_broker_reachable() -> tuple[bool, str | None]:
    """Probe ZAKURO_BROKER_URL/health with a 2s timeout.

    Returns (True, None) if the env var is unset (worker is broker-less),
    (True, None) on a 2xx response, (False, reason) otherwise.
    """
    import os

    broker_url = os.environ.get("ZAKURO_BROKER_URL", "").strip()
    if not broker_url:
        return True, None
    try:
        client = await _get_probe_http_client()
        resp = await client.get(f"{broker_url.rstrip('/')}/health", timeout=2.0)
        if 200 <= resp.status_code < 300:
            return True, None
        return False, f"broker {broker_url} returned {resp.status_code}"
    except Exception as exc:
        return False, f"broker {broker_url} unreachable: {exc.__class__.__name__}"


async def _check_storage_reachable() -> tuple[bool, str | None]:
    """Probe the configured MinIO endpoint with a 2s timeout.

    Returns (True, None) if no storage is configured (the worker doesn't
    depend on a bucket). Otherwise calls `list_buckets()` with a short
    timeout and reports the outcome.
    """
    import os

    endpoint = os.environ.get("ZAKURO_S3_ENDPOINT", "").strip()
    access_key = os.environ.get("ZAKURO_S3_ACCESS_KEY", "").strip()
    secret_key = os.environ.get("ZAKURO_S3_SECRET_KEY", "").strip()
    if not endpoint or not access_key or not secret_key:
        return True, None
    try:
        secure = os.environ.get("ZAKURO_S3_SECURE", "true").lower() == "true"
        client = _get_probe_minio_client(endpoint, access_key, secret_key, secure)
        # list_buckets is a cheap auth + reachability probe.
        await asyncio.wait_for(asyncio.to_thread(client.list_buckets), timeout=2.0)
        return True, None
    except asyncio.TimeoutError:
        return False, f"storage {endpoint} timed out (2s)"
    except Exception as exc:
        return False, f"storage {endpoint} unreachable: {exc.__class__.__name__}"


@app.get("/live")
async def live() -> dict[str, str]:
    """Liveness probe: process up + event loop responsive.

    Cheap, dependency-free. Kubernetes uses this to decide whether to
    SIGKILL the pod. Never fail this unless the process is genuinely
    unrecoverable — failing it triggers a pod restart.
    """
    if not await _check_event_loop_responsive():
        raise HTTPException(status_code=503, detail="event loop unresponsive")
    return {"status": "alive"}


@app.get("/ready")
async def ready() -> Response:
    """Readiness probe: deep checks for the dependencies we need to serve.

    Returns 200 only when:
      - the FastAPI startup event has wired the thread-pool executor,
      - the broker (if configured) responds 2xx within 2s,
      - the object store (if configured) lists buckets within 2s.

    A 503 here tells Kubernetes to drop the pod out of the Service while
    leaving the process alive so in-flight requests can drain. (#126)
    """
    failures: list[str] = []
    checks: dict[str, str | bool] = {}

    if not await _check_executor_ready():
        failures.append("executor not initialised")
        checks["executor"] = "not-ready"
    else:
        checks["executor"] = "ready"

    (broker_ok, broker_reason), (storage_ok, storage_reason) = await asyncio.gather(
        _check_broker_reachable(),
        _check_storage_reachable(),
    )
    checks["broker"] = "ready" if broker_ok else (broker_reason or "fail")
    if not broker_ok:
        failures.append(broker_reason or "broker check failed")

    checks["storage"] = "ready" if storage_ok else (storage_reason or "fail")
    if not storage_ok:
        failures.append(storage_reason or "storage check failed")

    status_code = 200 if not failures else 503
    body = {
        "status": "ready" if not failures else "not-ready",
        "checks": checks,
        "failures": failures,
    }
    return JSONResponse(status_code=status_code, content=body)


@app.get("/health")
async def health() -> Response:
    """Legacy alias for ``/ready``.

    Kept for Docker HEALTHCHECK consumers and monitors that hit ``/health``
    (status code is what they read). New integrations should use ``/live``
    and ``/ready`` directly.
    """
    return await ready()


@app.get("/info", dependencies=[Depends(_REQUIRE_INFO)])
async def info() -> dict[str, Any]:
    """Worker info endpoint for broker discovery."""
    return worker_info(await gpu_info())


async def _read_capped_body(request: Request) -> bytes:
    """Read the request body, raising 413 once it exceeds the payload cap.

    A declared ``Content-Length`` over the cap is rejected before any body is
    read; chunked / undeclared bodies are counted while streaming and aborted
    as soon as the cap is crossed, so memory use stays bounded by the cap.
    """
    limit = max_payload_bytes()
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            too_big = int(declared) > limit
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from None
        if too_big:
            raise HTTPException(status_code=413, detail=f"Payload exceeds {limit} bytes")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(status_code=413, detail=f"Payload exceeds {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


@app.post("/execute")
async def execute(request: Request, claims: Any = _EXEC_CLAIMS) -> Response:
    """
    Execute a serialized function.

    Expects cloudpickle-serialized payload with:
    - func: The function to execute
    - args: Positional arguments
    - kwargs: Keyword arguments

    Returns cloudpickle-serialized result. Served by :class:`_ExecuteFastPath`
    in front of the app; this route answers when the app runs without it.
    """
    jwt_tenant = None if claims is ANONYMOUS_CLAIMS else claims.tenant_id
    return await _execute_response(request, jwt_tenant=jwt_tenant)


def _run_single_job(job: bytes | tuple[bytes, str | None]) -> tuple[int, bytes]:
    """Verify the wire envelope and execute one ``/execute`` job in one pool hop."""
    if isinstance(job, tuple):
        raw_payload, jwt_tenant = job
    else:
        raw_payload, jwt_tenant = job, None
    try:
        payload, env = unwrap_payload(raw_payload)
    except EnvelopeRejectedError:
        return (401, b"")
    tenant_id = (
        jwt_tenant if jwt_tenant is not None else (env.tenant_id if env is not None else None)
    )
    try:
        if tenant_id is None:
            return (200, execute_function(payload))
        return (200, execute_function(payload, tenant_id=tenant_id))
    except Exception as exc:
        return (200, cloudpickle.dumps(exc))


async def _execute_response(request: Request, *, jwt_tenant: str | None = None) -> Response:
    """The work of ``POST /execute``, once the caller is authorized."""
    if executor is None:
        raise HTTPException(status_code=503, detail="Worker not ready")

    raw_payload = await _read_capped_body(request)
    job_arg: bytes | tuple[bytes, str | None] = (
        raw_payload if jwt_tenant is None else (raw_payload, jwt_tenant)
    )
    status_code, result_bytes = await executor.run(_run_single_job, job_arg)
    if status_code == 401:
        return Response(status_code=401)
    return Response(
        content=result_bytes,
        media_type="application/octet-stream",
        status_code=status_code,
    )


_ZKB1_MAGIC = b"ZKB1"
_ZKB1_MAX_TASKS = 10_000
_ZKB1_REQ_HDR = struct.Struct("<II")
_ZKB1_U32 = struct.Struct("<I")
_ZKB1_RES_HDR = struct.Struct("<IBI")


def _encode_zkb1_response(completed: Sequence[tuple[int, int, bytes]]) -> bytes:
    """Encode ``[(job_id, status, data), ...]`` in a single contiguous buffer."""
    total = 0
    for _job_id, _status, data in completed:
        total += 9 + len(data)
    buf = bytearray(total)
    off = 0
    for job_id, status, data in completed:
        dlen = len(data)
        _ZKB1_RES_HDR.pack_into(buf, off, job_id, status, dlen)
        off += 9
        if dlen:
            buf[off : off + dlen] = data
            off += dlen
    return bytes(buf)


def _run_batch_job(job: bytes | tuple[bytes, str | None]) -> tuple[int, bytes]:
    """Verify the wire envelope and execute one batch job on a worker thread."""
    if isinstance(job, tuple):
        raw_payload, jwt_tenant = job
    else:
        raw_payload, jwt_tenant = job, None
    try:
        payload, env = unwrap_payload(raw_payload)
    except EnvelopeRejectedError:
        return (1, b"unauthorized: invalid or unsigned envelope")
    tenant_id = (
        jwt_tenant if jwt_tenant is not None else (env.tenant_id if env is not None else None)
    )
    try:
        if tenant_id is None:
            return (0, execute_function(payload))
        return (0, execute_function(payload, tenant_id=tenant_id))
    except Exception as exc:
        return (0, cloudpickle.dumps(exc))


def _decode_zkb1_batch(body: bytes) -> list[tuple[int, bytes]]:
    """Decode a ``ZKB1`` batch request frame into ``[(job_id, payload_bytes), ...]``.

    Matches ``zakuro.task._encode_request`` and ``zc``'s ``POST /execute/batch``
    framing byte for byte. Raises ``HTTPException(400)`` on malformed frames.
    """
    if len(body) < 8 or body[:4] != _ZKB1_MAGIC:
        raise HTTPException(status_code=400, detail="Invalid ZKB1 batch header")
    (count,) = _ZKB1_U32.unpack_from(body, 4)
    if count > _ZKB1_MAX_TASKS:
        raise HTTPException(
            status_code=400,
            detail=f"ZKB1 batch has {count} jobs, maximum is {_ZKB1_MAX_TASKS}",
        )
    jobs: list[tuple[int, bytes]] = []
    off = 8
    total = len(body)
    for _ in range(count):
        if off + 8 > total:
            raise HTTPException(status_code=400, detail="Truncated ZKB1 job header")
        job_id, req_len = _ZKB1_REQ_HDR.unpack_from(body, off)
        off += 8 + req_len
        if off + 4 > total:
            raise HTTPException(status_code=400, detail="Truncated ZKB1 payload length")
        (payload_len,) = _ZKB1_U32.unpack_from(body, off)
        off += 4
        if off + payload_len > total:
            raise HTTPException(status_code=400, detail="Truncated ZKB1 job payload")
        jobs.append((job_id, body[off : off + payload_len]))
        off += payload_len
    return jobs


@app.post("/execute/batch")
async def execute_batch(request: Request, claims: Any = _EXEC_CLAIMS) -> Response:
    """Execute a ``ZKB1`` binary batch of serialized functions.

    Wire-compatible with ``zc``'s ``POST /execute/batch`` and ``zakuro.Task``
    so direct workers can run batched tasks in a single HTTP round trip.
    """
    jwt_tenant = None if claims is ANONYMOUS_CLAIMS else claims.tenant_id
    return await _execute_batch_response(request, jwt_tenant=jwt_tenant)


async def _execute_batch_response(request: Request, *, jwt_tenant: str | None = None) -> Response:
    """The work of ``POST /execute/batch``, once the caller is authorized."""
    if executor is None:
        raise HTTPException(status_code=503, detail="Worker not ready")

    body = await _read_capped_body(request)
    jobs = _decode_zkb1_batch(body)
    if not jobs:
        return Response(content=b"", media_type="application/octet-stream")

    pool = executor

    async def _run_one(job_id: int, raw_payload: bytes) -> tuple[int, int, bytes]:
        job_arg: bytes | tuple[bytes, str | None] = (
            raw_payload if jwt_tenant is None else (raw_payload, jwt_tenant)
        )
        status, data = await pool.run(_run_batch_job, job_arg)
        return (job_id, status, data)

    completed = await asyncio.gather(*(_run_one(jid, raw) for jid, raw in jobs))
    return Response(content=_encode_zkb1_response(completed), media_type="application/octet-stream")


class _ExecuteFastPath:
    """Serve ``POST /execute`` and ``POST /execute/batch`` past FastAPI's
    routing, dependency solving and middleware stack; every other request goes
    to the app.

    For a one-endpoint job server the framework cost the worker several times
    the job: a py-spy profile under load put ~60 % of the worker's CPU in the
    FastAPI/Starlette stack and ~16 % in running the function (2026-11-21). The
    caller is authorized by the same dependency as the route, and the payload
    cap and envelope check are the route's own code.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        if path not in ("/execute", "/execute/batch"):
            await self.app(scope, receive, send)
            return
        request = Request(scope, receive)
        try:
            claims = await _REQUIRE_EXEC(request)
            jwt_tenant = None if claims is ANONYMOUS_CLAIMS else claims.tenant_id
            if path == "/execute":
                response = await _execute_response(request, jwt_tenant=jwt_tenant)
            else:
                response = await _execute_batch_response(request, jwt_tenant=jwt_tenant)
        except HTTPException as exc:
            # What FastAPI's default handler answers for it.
            response = JSONResponse(
                {"detail": exc.detail}, status_code=exc.status_code, headers=exc.headers
            )
        await response(scope, receive, send)


# Inside Starlette's ServerErrorMiddleware, so an unexpected error is still a 500.
app.add_middleware(_ExecuteFastPath)


@app.get("/")
async def root() -> dict[str, str]:
    """Root endpoint."""
    return {
        "service": "Zakuro Worker",
        "version": __version__,
        "docs": "/docs",
    }


def main() -> None:
    """Run the worker server."""
    import argparse
    import os

    import uvicorn

    parser = argparse.ArgumentParser(description="Zakuro Worker Server")
    parser.add_argument("--host", default=os.environ.get("ZAKURO_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("ZAKURO_PORT", "3960")))
    parser.add_argument("--worker-name", default=None, help="Override ZAKURO_WORKER_NAME")
    args = parser.parse_args()

    if args.worker_name:
        os.environ["ZAKURO_WORKER_NAME"] = args.worker_name

    from zakuro.worker.posture import InsecureBindError, StartupConfigError, resolve_listener
    from zakuro.worker.tls import uvicorn_ssl_kwargs

    try:
        # Fail-closed bind policy: refuse a routable bind with no caller auth.
        host = resolve_listener(args.host, args.port)
        ssl_kwargs = uvicorn_ssl_kwargs()
    except (InsecureBindError, StartupConfigError) as exc:
        raise SystemExit(str(exc)) from exc

    from zakuro.worker.cli import access_log_enabled

    uvicorn.run(
        "zakuro.worker.server:app",
        host=host,
        port=args.port,
        reload=False,
        access_log=access_log_enabled(),
        **ssl_kwargs,
    )


if __name__ == "__main__":  # pragma: no cover - script entry point
    main()
