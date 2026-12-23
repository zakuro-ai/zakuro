"""Tests for the /live, /ready, /health probes (closes #126)."""

from __future__ import annotations

import pytest

try:
    from fastapi.testclient import TestClient
except ImportError:  # pragma: no cover
    pytest.skip("FastAPI testclient not available", allow_module_level=True)

from zakuro.worker import server as worker_server


@pytest.fixture
def client():
    """Boot the FastAPI app once per test with a clean executor state."""
    with TestClient(worker_server.app) as c:
        yield c


# ---------------------------------------------------------------------------
# /live
# ---------------------------------------------------------------------------


def test_live_returns_200_when_loop_is_responsive(client):
    r = client.get("/live")
    assert r.status_code == 200
    assert r.json() == {"status": "alive"}


def test_live_returns_503_when_loop_check_fails(client, monkeypatch):
    async def _hung():
        return False

    monkeypatch.setattr(worker_server, "_check_event_loop_responsive", _hung)
    r = client.get("/live")
    assert r.status_code == 503
    assert "unresponsive" in r.json()["detail"]


# ---------------------------------------------------------------------------
# /ready — happy path
# ---------------------------------------------------------------------------


def test_ready_returns_200_when_no_deps_configured(client, monkeypatch):
    """No broker / no storage env vars → ready cares only about executor."""
    for var in (
        "ZAKURO_BROKER_URL",
        "ZAKURO_S3_ENDPOINT",
        "ZAKURO_S3_ACCESS_KEY",
        "ZAKURO_S3_SECRET_KEY",
    ):
        monkeypatch.delenv(var, raising=False)

    r = client.get("/ready")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ready"
    assert body["checks"]["executor"] == "ready"
    assert body["checks"]["broker"] == "ready"
    assert body["checks"]["storage"] == "ready"
    assert body["failures"] == []


# ---------------------------------------------------------------------------
# /ready — deep-probe failure modes
# ---------------------------------------------------------------------------


def test_ready_returns_503_when_executor_not_initialised(client, monkeypatch):
    """If the FastAPI startup event hasn't wired the executor, we are not ready."""
    monkeypatch.setattr(worker_server, "executor", None)

    r = client.get("/ready")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "not-ready"
    assert body["checks"]["executor"] == "not-ready"
    assert any("executor" in f for f in body["failures"])


def test_ready_returns_503_when_broker_unreachable(client, monkeypatch):
    """Broker configured but failing → /ready 503."""

    async def _broker_fail():
        return False, "broker http://broker:9000 unreachable: ConnectionRefusedError"

    monkeypatch.setattr(worker_server, "_check_broker_reachable", _broker_fail)
    monkeypatch.setenv("ZAKURO_BROKER_URL", "http://broker:9000")

    r = client.get("/ready")
    assert r.status_code == 503
    body = r.json()
    assert "unreachable" in body["checks"]["broker"]
    assert any("unreachable" in f for f in body["failures"])


def test_ready_returns_503_when_storage_unreachable(client, monkeypatch):
    """MinIO chaos test: storage down → /ready 503, but /live still 200."""

    async def _storage_fail():
        return False, "storage minio:9000 timed out (2s)"

    monkeypatch.setattr(worker_server, "_check_storage_reachable", _storage_fail)
    monkeypatch.setenv("ZAKURO_S3_ENDPOINT", "minio:9000")
    monkeypatch.setenv("ZAKURO_S3_ACCESS_KEY", "x")
    monkeypatch.setenv("ZAKURO_S3_SECRET_KEY", "y")

    # /ready fails
    r_ready = client.get("/ready")
    assert r_ready.status_code == 503
    assert "timed out" in r_ready.json()["checks"]["storage"]

    # /live still passes — this is the key invariant of #126
    r_live = client.get("/live")
    assert r_live.status_code == 200


def test_ready_aggregates_multiple_failures(client, monkeypatch):
    """Both broker and storage down → both failures listed."""

    async def _broker_fail():
        return False, "broker unreachable"

    async def _storage_fail():
        return False, "storage unreachable"

    monkeypatch.setattr(worker_server, "_check_broker_reachable", _broker_fail)
    monkeypatch.setattr(worker_server, "_check_storage_reachable", _storage_fail)

    r = client.get("/ready")
    assert r.status_code == 503
    body = r.json()
    assert len(body["failures"]) == 2


# ---------------------------------------------------------------------------
# /health — backwards compatibility
# ---------------------------------------------------------------------------


def test_health_aliases_ready(client, monkeypatch):
    """Existing Docker HEALTHCHECK consumers must keep working."""
    r_health = client.get("/health")
    r_ready = client.get("/ready")
    assert r_health.status_code == r_ready.status_code
    assert r_health.json()["status"] == r_ready.json()["status"]


# ---------------------------------------------------------------------------
# Z14 — concurrent /ready probes + cached httpx.AsyncClient & Minio clients
# ---------------------------------------------------------------------------


def test_ready_runs_broker_and_storage_probes_concurrently(client, monkeypatch):
    """Broker and storage probes run via asyncio.gather instead of sequentially."""
    import asyncio

    broker_started: asyncio.Event | None = None
    storage_started: asyncio.Event | None = None

    def _ensure_events() -> tuple[asyncio.Event, asyncio.Event]:
        nonlocal broker_started, storage_started
        if broker_started is None or storage_started is None:
            broker_started = asyncio.Event()
            storage_started = asyncio.Event()
        return broker_started, storage_started

    async def _slow_broker():
        b_ev, s_ev = _ensure_events()
        b_ev.set()
        await asyncio.wait_for(s_ev.wait(), timeout=1.0)
        return True, None

    async def _slow_storage():
        b_ev, s_ev = _ensure_events()
        s_ev.set()
        await asyncio.wait_for(b_ev.wait(), timeout=1.0)
        return True, None

    monkeypatch.setattr(worker_server, "_check_broker_reachable", _slow_broker)
    monkeypatch.setattr(worker_server, "_check_storage_reachable", _slow_storage)

    r = client.get("/ready")
    assert r.status_code == 200
    assert r.json()["status"] == "ready"


def test_ready_caches_probe_http_client_and_closes_on_shutdown(monkeypatch):
    """Repeated broker probes reuse one httpx.AsyncClient and shutdown closes it."""
    import httpx

    created: list[object] = []
    closed: list[object] = []

    class _FakeAsyncClient:
        def __init__(self, *, timeout: float = 2.0) -> None:
            self.timeout = timeout
            self.is_closed = False
            self.gets = 0
            created.append(self)

        async def get(self, url: str, timeout: float | None = None):
            self.gets += 1
            return httpx.Response(200)

        async def aclose(self) -> None:
            self.is_closed = True
            closed.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setenv("ZAKURO_BROKER_URL", "http://127.0.0.1:9000")
    for var in ("ZAKURO_S3_ENDPOINT", "ZAKURO_S3_ACCESS_KEY", "ZAKURO_S3_SECRET_KEY"):
        monkeypatch.delenv(var, raising=False)

    with TestClient(worker_server.app) as c:
        for _ in range(5):
            r = c.get("/ready")
            assert r.status_code == 200
        assert len(created) == 1
        assert created[0].gets == 5  # type: ignore[attr-defined]
        assert closed == []

    # FastAPI shutdown closed and cleared the cached probe client.
    assert len(closed) == 1
    assert created[0].is_closed is True  # type: ignore[attr-defined]
    assert worker_server._probe_http_client is None


def test_ready_caches_minio_client_by_connection_tuple_and_clears_on_shutdown(monkeypatch):
    """Repeated storage probes reuse Minio per connection tuple and rebuild on config change."""
    import sys
    import types

    created: list[tuple[str, str, str, bool]] = []

    class _FakeMinio:
        def __init__(
            self, endpoint: str, *, access_key: str, secret_key: str, secure: bool
        ) -> None:
            created.append((endpoint, access_key, secret_key, secure))
            self.calls = 0

        def list_buckets(self) -> list[str]:
            self.calls += 1
            return []

    fake_minio = types.ModuleType("minio")
    fake_minio.Minio = _FakeMinio  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "minio", fake_minio)
    monkeypatch.delenv("ZAKURO_BROKER_URL", raising=False)
    monkeypatch.setenv("ZAKURO_S3_ENDPOINT", "s3.example.test:9000")
    monkeypatch.setenv("ZAKURO_S3_ACCESS_KEY", "ak1")
    monkeypatch.setenv("ZAKURO_S3_SECRET_KEY", "sk1")
    monkeypatch.setenv("ZAKURO_S3_SECURE", "true")

    with TestClient(worker_server.app) as c:
        for _ in range(4):
            assert c.get("/ready").status_code == 200
        assert len(created) == 1

        # Changing credentials/endpoint invalidates the cached Minio instance.
        monkeypatch.setenv("ZAKURO_S3_ACCESS_KEY", "ak2")
        assert c.get("/ready").status_code == 200
        assert len(created) == 2

    assert worker_server._probe_minio_cache is None
