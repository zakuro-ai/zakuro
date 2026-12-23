"""Tests for cross-repo contracts (C1/C5/C6/C8/C9) and SDK correctness/perf (Z4-Z7)."""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import sys
import threading
import time
import tracemalloc
import types
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import cloudpickle
import httpx
import pytest

from zakuro import Compute, mesh
from zakuro._net import bracket_host, format_host_port, format_url, split_host_port
from zakuro.dataset import Dataset
from zakuro.mesh import NodeInfo
from zakuro.model import Model, ModelInferenceError, PredictResult
from zakuro.processors import ray_processor
from zakuro.processors.base import ProcessorConfig
from zakuro.processors.broker import BrokerProcessor, build_resource_requirements
from zakuro.processors.ray_processor import RayProcessor
from zakuro.processors.spark_processor import SparkProcessor, _format_spark_memory
from zakuro.proxy import RemoteProxy
from zakuro.security import InsecureTransportError
from zakuro.standalone import applied_resource_limits
from zakuro.task import Task, _coerce_target, _endpoint_host, _endpoint_url
from zakuro.worker.runner import Worker

MODEL_UUID = "12345678-1234-5678-1234-567812345678"
DS_UUID = "e629e662-1d32-4e52-88e9-b0e83416c852"
DS_DIGEST = "a" * 64


# ---------------------------------------------------------------------------
# C1 + C6: BrokerProcessor min_vram_gb, add_balance X-Api-Key, get_balance /me
# ---------------------------------------------------------------------------


class TestBrokerContracts:
    def test_min_vram_gb_serializes_as_integer_for_zc_u32_compat(self) -> None:
        for raw, expected in ((24, 24), (24.0, 24), ("24", 24), (24.5, 25), (0, 0)):
            compute = Compute(
                host="127.0.0.1",
                port=9000,
                verify=False,
                processor_options={"min_vram_gb": raw},
            )
            req = build_resource_requirements(compute)
            assert isinstance(req["min_vram_gb"], int)
            assert req["min_vram_gb"] == expected
            wire = json.dumps(req)
            assert f'"min_vram_gb": {expected}' in wire

    @pytest.mark.parametrize("bad", [-1, -0.5, float("nan"), float("inf")])
    def test_min_vram_gb_rejects_negative_or_non_finite(self, bad: float) -> None:
        compute = Compute(
            host="127.0.0.1",
            port=9000,
            verify=False,
            processor_options={"min_vram_gb": bad},
        )
        with pytest.raises(ValueError, match="min_vram_gb"):
            build_resource_requirements(compute)

    def test_add_balance_sends_x_api_key_header(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZAKURO_MASTER_KEY", raising=False)
        seen_headers: list[dict[str, str]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            assert request.url.path == "/balance/alice/add"
            return httpx.Response(200, json={"status": "ok", "new_balance": 250.0})

        compute = Compute(host="127.0.0.1", port=9000, verify=False)
        proc = BrokerProcessor(ProcessorConfig.from_uri("zc://127.0.0.1:9000"), compute)
        proc._client = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        proc._connected = True
        proc._user_id = "alice"
        proc._api_key = "zk_alice_secret"

        out = proc.add_balance(250.0)
        assert out["new_balance"] == 250.0
        assert seen_headers[-1]["x-api-key"] == "zk_alice_secret"

        # ZAKURO_MASTER_KEY overrides the regular key for local seeding
        monkeypatch.setenv("ZAKURO_MASTER_KEY", "master-key-xyz")
        proc.add_balance(100.0)
        assert seen_headers[-1]["x-api-key"] == "master-key-xyz"

        # Explicit api_key= wins over both
        proc.add_balance(50.0, api_key="explicit-key")
        assert seen_headers[-1]["x-api-key"] == "explicit-key"

    def test_get_balance_resolves_user_id_via_me_on_403(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            if request.url.path == "/balance/localuser":
                return httpx.Response(403, json={"error": "Forbidden: can only view own balance"})
            if request.url.path == "/me":
                return httpx.Response(200, json={"user_id": "42", "balance": 999.0})
            if request.url.path == "/balance/42":
                return httpx.Response(200, json={"user_id": "42", "balance": 999.0})
            return httpx.Response(404)

        compute = Compute(host="127.0.0.1", port=9000, verify=False)
        proc = BrokerProcessor(ProcessorConfig.from_uri("zc://127.0.0.1:9000"), compute)
        proc._client = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        proc._connected = True
        proc._user_id = "localuser"

        res = proc.get_balance()
        assert res == {"user_id": "42", "balance": 999.0}
        assert proc._user_id == "42"
        assert calls == ["/balance/localuser", "/me", "/balance/42"]

        # Subsequent call hits /balance/42 directly with no extra /me round trip.
        calls.clear()
        assert proc.get_balance()["balance"] == 999.0
        assert calls == ["/balance/42"]

    def test_get_balance_explicit_user_id_does_not_rewrite_on_403(self) -> None:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request.url.path)
            return httpx.Response(403, json={"error": "Forbidden"})

        compute = Compute(host="127.0.0.1", port=9000, verify=False)
        proc = BrokerProcessor(ProcessorConfig.from_uri("zc://127.0.0.1:9000"), compute)
        proc._client = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        proc._connected = True
        proc._user_id = "alice"

        with pytest.raises(httpx.HTTPStatusError):
            proc.get_balance(user_id="bob")
        assert calls == ["/balance/bob"]

    def test_broker_connect_brackets_ipv6_base_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ZAKURO_API_KEY", "zk_alice_secret")
        compute = Compute(uri="zc://[::1]:9000", verify=False)
        proc = BrokerProcessor(ProcessorConfig.from_uri("zc://[::1]:9000"), compute)
        proc.connect()
        try:
            assert proc._client is not None
            assert str(proc._client.base_url).rstrip("/") == "http://[::1]:9000"
        finally:
            proc.disconnect()


# ---------------------------------------------------------------------------
# C5 + C8: Model.chat balance header, Model.predict X-Prediction-Id, transcribe fail-fast
# ---------------------------------------------------------------------------


class TestModelContracts:
    def test_chat_via_broker_reads_x_zakuro_balance_header_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def fake_post(url: str, json: Any = None, headers: Any = None, timeout: Any = None):
            return httpx.Response(
                200,
                json={"content": "hi", "provider": "w1", "charged": 0.25},
                headers={"X-Zakuro-Balance": "1499.750000"},
            )

        monkeypatch.setattr(httpx, "post", fake_post)
        res = Model(MODEL_UUID, broker="http://127.0.0.1:9000").chat(
            [{"role": "user", "content": "hi"}]
        )
        assert res.charged == pytest.approx(0.25)
        assert res.balance == pytest.approx(1499.75)

    def test_predict_preserves_x_prediction_id_header(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        def fake_post(
            url: str,
            json: Any = None,
            files: Any = None,
            data: Any = None,
            headers: Any = None,
            timeout: Any = None,
        ):
            return httpx.Response(
                200,
                json={"outputs": [1, 2], "charged": 0.01},
                headers={"X-Prediction-Id": "pred_abc123", "X-Zakuro-Balance": "42.5"},
            )

        monkeypatch.setattr(httpx, "post", fake_post)
        m = Model(MODEL_UUID, hub="https://hub.example.test", api_key="zk_k")

        r_json = m.predict({"x": 1})
        assert isinstance(r_json, PredictResult)
        assert r_json.prediction_id == "pred_abc123"
        assert r_json.balance == pytest.approx(42.5)

        sample = tmp_path / "img.bin"
        sample.write_bytes(b"abc")
        r_file = m.predict(file=sample)
        assert r_file.prediction_id == "pred_abc123"

    def test_transcribe_fails_fast_without_api_key_before_opening_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("ZAKURO_API_KEY", raising=False)
        posted: list[str] = []
        monkeypatch.setattr(httpx, "post", lambda *a, **k: posted.append("called"))

        # Even a missing path must fail on auth BEFORE touching the filesystem.
        missing_audio = tmp_path / "does_not_exist.wav"
        with pytest.raises(ModelInferenceError, match="ZAKURO_API_KEY"):
            Model(MODEL_UUID, hub="https://hub.example.test").transcribe(missing_audio)
        assert posted == []


# ---------------------------------------------------------------------------
# C9 + 2x RAM OOM: Dataset URL encoding, /stream, API key auth, streaming RAM
# ---------------------------------------------------------------------------


class TestDatasetContractsAndStreaming:
    def test_rel_path_special_chars_encoded_and_auth_sent(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        body = b"col\nval\n"
        sha = hashlib.sha256(body).hexdigest()
        special_path = "splits/file #1?v=2%20final.csv"
        seen: list[tuple[str, dict[str, Any]]] = []

        def fake_get(url: str, **kwargs: Any):
            seen.append((url, kwargs))
            if url.endswith(f"/api/datasets/{DS_UUID}"):
                return httpx.Response(
                    200,
                    json={
                        "id": DS_UUID,
                        "name": "priv",
                        "latest_version": {
                            "digest": DS_DIGEST,
                            "size_bytes": len(body),
                            "files": [
                                {"path": special_path, "sha256": sha, "size_bytes": len(body)}
                            ],
                        },
                    },
                )
            if "/versions/" in url and "/files/" in url:
                assert "%23" in url and "%3F" in url and "%2520" in url and "%20" in url
                assert "#" not in url and "?" not in url
                return httpx.Response(200, content=body)
            return httpx.Response(404)

        monkeypatch.setattr(httpx, "get", fake_get)
        ds = Dataset(
            f"zc://{DS_UUID}",
            api_url="https://hub.example.test",
            cache_dir=tmp_path,
            api_key="zk_private_key",
        )
        rows = ds.load()
        assert rows == [{"col": "val"}]
        assert all(
            kw.get("headers", {}).get("Authorization") == "Bearer zk_private_key" for _, kw in seen
        )

    def test_private_dataset_refuses_cleartext_remote_http(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
        ds = Dataset(
            f"zc://{DS_UUID}",
            api_url="http://hub.example.test",
            cache_dir=tmp_path,
            api_key="zk_secret",
        )
        with pytest.raises(InsecureTransportError):
            ds.load()

    def test_stream_route_direct_and_fallback_on_503_or_connect_error(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        body = b"k,v\n1,a\n"
        sha = hashlib.sha256(body).hexdigest()
        rel = "dir/part #1?a=b.csv"
        seen: list[tuple[str, Any]] = []

        def fake_get(url: str, **kwargs: Any):
            seen.append((url, kwargs.get("params")))
            if url.endswith(f"/api/datasets/{DS_UUID}"):
                return httpx.Response(
                    200,
                    json={
                        "id": DS_UUID,
                        "name": "streamed",
                        "latest_version": {
                            "digest": DS_DIGEST,
                            "size_bytes": len(body),
                            "files": [{"path": rel, "sha256": sha, "size_bytes": len(body)}],
                        },
                    },
                )
            if "/files/" in url:
                return httpx.Response(503)
            if url.endswith(f"/versions/{DS_DIGEST}/stream"):
                assert kwargs.get("params") == {"path": rel}
                return httpx.Response(200, content=body)
            return httpx.Response(404)

        monkeypatch.setattr(httpx, "get", fake_get)
        # Fallback from 503 on /files/ -> /stream?path=...
        ds1 = Dataset(f"zc://{DS_UUID}", api_url="http://127.0.0.1:9999", cache_dir=tmp_path / "c1")
        assert ds1.load() == [{"k": "1", "v": "a"}]
        assert any(u.endswith("/stream") and p == {"path": rel} for u, p in seen)

        # Direct stream=True skips /files/ completely
        seen.clear()
        ds2 = Dataset(
            f"zc://{DS_UUID}",
            api_url="http://127.0.0.1:9999",
            cache_dir=tmp_path / "c2",
            stream=True,
        )
        assert ds2.load() == [{"k": "1", "v": "a"}]
        assert not any("/files/" in u for u, _ in seen)
        assert any(u.endswith("/stream") and p == {"path": rel} for u, p in seen)

    def test_streaming_download_keeps_peak_ram_bounded(self, tmp_path: Path) -> None:
        size = 4 * 1024 * 1024  # 4 MiB streamed in 64 KiB chunks
        chunk = b"z" * (64 * 1024)
        hasher = hashlib.sha256()
        for _ in range(size // len(chunk)):
            hasher.update(chunk)
        sha = hasher.hexdigest()

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == f"/api/datasets/{DS_UUID}":
                    payload = json.dumps(
                        {
                            "id": DS_UUID,
                            "name": "large",
                            "latest_version": {
                                "digest": DS_DIGEST,
                                "size_bytes": size,
                                "files": [{"path": "blob.bin", "sha256": sha, "size_bytes": size}],
                            },
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif "/stream" in self.path or "/files/" in self.path:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.end_headers()
                    for _ in range(size // len(chunk)):
                        self.wfile.write(chunk)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        t.start()
        try:
            ds = Dataset(
                DS_UUID,
                api_url=f"http://127.0.0.1:{port}",
                cache_dir=tmp_path / "cache",
                stream=True,
            )
            _ = ds.files
            dest = tmp_path / "dest"
            tracemalloc.start()
            ds.download(dest=dest)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            assert (dest / "blob.bin").stat().st_size == size
            # Streaming should hold well under 2 MiB for a 4 MiB download + copy
            # (old r.content + read_bytes buffered 8+ MiB = 2x file size).
            assert peak < 2 * 1024 * 1024
        finally:
            srv.shutdown()
            srv.server_close()


# ---------------------------------------------------------------------------
# Z4: mesh.py multi-peer /workers, reset_cache, negative TTL for local_broker
# ---------------------------------------------------------------------------


class TestMeshHardening:
    def test_nodes_queries_workers_across_peers_when_no_local_aggregator(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mesh.reset_cache()
        monkeypatch.setattr(mesh, "_endpoints", lambda: ["192.0.2.1:9000", "192.0.2.2:9000"])
        worker_queries: list[str] = []

        def fake_get_json(url: str, timeout: float, headers: Any = None) -> Any:
            if url == "http://192.0.2.1:9000/health":
                return {
                    "service": "zakuro-broker",
                    "node_id": "zc://node-1111111111111111",
                    "node_name": "alpha",
                    "build": {"version": "0.1.0"},
                }
            if url == "http://192.0.2.2:9000/health":
                return {
                    "service": "zakuro-broker",
                    "node_id": "zc://node-2222222222222222",
                    "node_name": "beta",
                    "build": {"version": "0.1.0"},
                }
            if url == "http://192.0.2.1:9000/workers":
                worker_queries.append(url)
                return {"workers": [{"name": "alpha-w0", "node": "zc://node-1111111111111111"}]}
            if url == "http://192.0.2.2:9000/workers":
                worker_queries.append(url)
                return {"workers": [{"name": "beta-w0", "node": "zc://node-2222222222222222"}]}
            return None

        monkeypatch.setattr(mesh, "_get_json", fake_get_json)
        try:
            found = mesh.nodes(refresh=True)
            by_name = {n.name: n for n in found}
            assert by_name["alpha"].workers == {"alpha-w0"}
            assert by_name["beta"].workers == {"beta-w0"}
            assert len(worker_queries) == 2

            # Both nodes are now usable by Task.plan(nodes=zk.nodes()).
            plan = Task().add(lambda x: x, 1).add(lambda x: x, 2).plan(nodes=found)
            assert len(plan.steps) == 2
            assert plan.skipped == []
        finally:
            mesh.reset_cache()

    def test_local_broker_caches_negative_misses_and_reset_cache_clears_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mesh.reset_cache()
        now = [100.0]
        monkeypatch.setattr(mesh.time, "monotonic", lambda: now[0])

        probes: list[str] = []
        up = [False]

        def fake_get_json(url: str, timeout: float, headers: Any = None) -> Any:
            probes.append(url)
            if up[0] and ":9000/" in url:
                return {"service": "zakuro-broker"}
            return None

        monkeypatch.setattr(mesh, "_get_json", fake_get_json)
        try:
            # First call scans 11 ports (9000..9010) and caches miss.
            assert mesh.local_broker() is None
            assert len(probes) == 11

            # Next 10 calls within TTL do 0 probes.
            for _ in range(10):
                assert mesh.local_broker() is None
            assert len(probes) == 11

            # reset_cache() immediately invalidates negative cache.
            up[0] = True
            mesh.reset_cache()
            assert mesh.local_broker() == "127.0.0.1:9000"
            assert len(probes) == 12

            # reset_cache() also clears positive cache.
            up[0] = False
            mesh.reset_cache()
            assert mesh.local_broker() is None
            assert len(probes) == 23

            # Advancing past miss TTL re-probes and picks up recovery.
            up[0] = True
            now[0] += mesh._LOCAL_BROKER_MISS_TTL_SECONDS + 1.0
            assert mesh.local_broker() == "127.0.0.1:9000"
            assert len(probes) == 24
        finally:
            mesh.reset_cache()


# ---------------------------------------------------------------------------
# Z5: standalone.applied_resource_limits thread-safety & re-entrancy
# ---------------------------------------------------------------------------


class TestStandaloneConcurrency:
    def test_concurrent_applied_resource_limits_never_corrupts_env(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
        monkeypatch.setenv("OMP_NUM_THREADS", "42")
        errors: list[str] = []

        def worker(idx: int) -> None:
            gpus = 0 if idx % 2 == 0 else 1
            cpus = (idx % 4) + 1
            compute = Compute(cpus=cpus, gpus=gpus)
            for _ in range(15):
                with applied_resource_limits(compute):
                    if os.environ.get("OMP_NUM_THREADS") != str(cpus):
                        errors.append(
                            f"OMP mismatch: got {os.environ.get('OMP_NUM_THREADS')}, want {cpus}"
                        )
                    if gpus == 0 and os.environ.get("CUDA_VISIBLE_DEVICES") != "":
                        errors.append(
                            f"CUDA not hidden: {os.environ.get('CUDA_VISIBLE_DEVICES')!r}"
                        )
                    time.sleep(0.0005)

        with ThreadPoolExecutor(max_workers=12) as pool:
            list(pool.map(worker, range(12)))

        assert errors == []
        assert os.environ["CUDA_VISIBLE_DEVICES"] == "0,1"
        assert os.environ["OMP_NUM_THREADS"] == "42"

    def test_nested_applied_resource_limits_is_reentrant(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
        monkeypatch.setenv("OMP_NUM_THREADS", "8")
        with applied_resource_limits(Compute(cpus=4, gpus=0)):
            assert os.environ["OMP_NUM_THREADS"] == "4"
            assert os.environ["CUDA_VISIBLE_DEVICES"] == ""
            with applied_resource_limits(Compute(cpus=2, gpus=1)):
                assert os.environ["OMP_NUM_THREADS"] == "2"
            assert os.environ["OMP_NUM_THREADS"] == "4"
            assert os.environ["CUDA_VISIBLE_DEVICES"] == ""
        assert os.environ["OMP_NUM_THREADS"] == "8"
        assert os.environ["CUDA_VISIBLE_DEVICES"] == "0,1"


# ---------------------------------------------------------------------------
# Z6: IPv6 bracketing/parsing, proxy load_reply, Task pure-Python deal()
# ---------------------------------------------------------------------------


class TestIPv6AndSafety:
    def test_net_helpers(self) -> None:
        assert bracket_host("::1") == "[::1]"
        assert bracket_host("[::1]") == "[::1]"
        assert bracket_host("127.0.0.1") == "127.0.0.1"
        assert format_host_port("::1", 3960) == "[::1]:3960"
        assert format_url("http", "fd00::1", 9000, "/health") == "http://[fd00::1]:9000/health"
        assert split_host_port("[::1]:3960") == ("::1", 3960)
        assert split_host_port("[fd00::1]:9000") == ("fd00::1", 9000)
        assert split_host_port("[::1]", default_port=9000) == ("::1", 9000)
        assert split_host_port("fd00::1", default_port=9000) == ("fd00::1", 9000)
        assert split_host_port("http://[::1]:3960/info") == ("::1", 3960)
        assert split_host_port("127.0.0.1:9000") == ("127.0.0.1", 9000)

    def test_compute_node_uri_with_ipv6_endpoint(self, monkeypatch: pytest.MonkeyPatch) -> None:
        node = NodeInfo(
            endpoint="[fd00::1]:9000",
            node_id="zc://node-e18d8c0ed6ec7b5a",
            name="ipv6-node",
            workers={"w0"},
        )
        monkeypatch.setattr("zakuro.mesh.nodes", lambda timeout=4.0, refresh=False: [node])
        c = Compute(uri="zc://node-e18d8c0ed6ec7b5a")
        assert c.host == "fd00::1"
        assert c.port == 9000
        assert c.uri == "zc://[fd00::1]:9000"
        assert c.endpoint == "http://[fd00::1]:9000"

    def test_task_ipv6_endpoints_and_targets(self) -> None:
        assert _endpoint_host("[::1]:9000") == "::1"
        assert _endpoint_host("http://[fd00::1]:9000") == "fd00::1"
        assert _endpoint_url("[::1]:9000", "/execute/batch") == "http://[::1]:9000/execute/batch"

        c = Compute(uri="zakuro://[::1]:3960", verify=False)
        nid, name, ep = _coerce_target(c)
        assert nid == "compute:[::1]:3960"
        assert name == "[::1]:3960"
        assert ep == "[::1]:3960"

    def test_worker_runner_ipv6_urls(self) -> None:
        dummy_proc = types.SimpleNamespace(pid=1234, poll=lambda: None)
        w_http = Worker(dummy_proc, "::1", 3960, "w6", "http")  # type: ignore[arg-type]
        assert w_http.uri == "zakuro://[::1]:3960"
        w_quic = Worker(dummy_proc, "::1", 4433, "w6q", "quic")  # type: ignore[arg-type]
        assert w_quic.uri == "quic://[::1]:4433"

    def test_proxy_ipv6_uri_and_safe_close_unpickle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        class Dummy:
            pass

        def fake_send(self: RemoteProxy, payload: bytes, action: str, iid: str | None) -> bytes:
            if action == "create_instance":
                return cloudpickle.dumps({"instance_id": iid})
            # Corrupt bytes on release_instance -> load_reply raises RemoteReplyError,
            # which close() catches and swallows cleanly.
            return b"not-valid-pickle"

        monkeypatch.setattr(RemoteProxy, "_send", fake_send)
        c = Compute(host="::1", port=3960, verify=False)
        c.uri = None  # exercise the host:port fallback branch in _resolved_uri()
        proxy = RemoteProxy(Dummy, (), {}, c)
        assert proxy._resolved_uri() == "zakuro://[::1]:3960"
        proxy.close()  # must not raise on corrupt release payload

    def test_task_pure_python_deal_fallback_matches_rust(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import zakuro.task as task_mod

        zak_core_rs = pytest.importorskip("zak_core_rs")
        monkeypatch.setattr(task_mod, "_placement_mod", None)

        assert task_mod.deal(5, []) == []
        assert task_mod.deal(0, [2, 2]) == [[], []]

        cases = [
            (10, [4, 3, 3]),
            (10, [5, 3, 2]),
            (10, [7, 2, 1]),
            (10, [0, 5, 5]),
            (5, [5, 0, 0]),
            (10, [1, 1, 8]),
            (16, [3, 7, 2, 4]),
            (10, [2, 2]),
            (3, [5, 5]),
        ]
        for n_jobs, shares in cases:
            assert task_mod.deal(n_jobs, shares) == zak_core_rs.scheduling.deal(n_jobs, shares)


# ---------------------------------------------------------------------------
# Z7: Spark mapPartitions / conf fixes & Ray @ray.remote LRU cache
# ---------------------------------------------------------------------------


class _FakeRDD:
    def __init__(self, data: list[Any], num_slices: int = 4) -> None:
        n = max(1, num_slices)
        chunk = (len(data) + n - 1) // n if data else 1
        self._parts = [data[i : i + chunk] for i in range(0, len(data), chunk)] if data else []

    def map(self, func: Any) -> _FakeRDD:
        out = _FakeRDD([])
        out._parts = [[func(x) for x in p] for p in self._parts]
        return out

    def mapPartitions(self, func: Any) -> _FakeRDD:  # noqa: N802
        out = _FakeRDD([])
        out._parts = [list(func(iter(p))) for p in self._parts]
        return out

    def collect(self) -> list[Any]:
        return [x for p in self._parts for x in p]


class _FakeSparkContext:
    defaultParallelism = 4  # noqa: N815

    def __init__(self) -> None:
        self.parallelize_calls: list[tuple[int, int | None]] = []

    def parallelize(self, data: Iterable[Any], numSlices: int | None = None) -> _FakeRDD:  # noqa: N803
        items = list(data)
        self.parallelize_calls.append((len(items), numSlices))
        return _FakeRDD(items, numSlices or self.defaultParallelism)


class TestSparkAndRayPerfFixes:
    def test_spark_map_and_submit_batch_unpickle_once_per_partition(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        sc = _FakeSparkContext()
        proc = SparkProcessor(
            ProcessorConfig.from_uri("spark://127.0.0.1:7077"),
            Compute(uri="spark://127.0.0.1:7077", verify=False),
        )
        proc._sc = sc  # type: ignore[assignment]
        proc._connected = True

        orig_loads = cloudpickle.loads
        unpickles = {"n": 0}

        def counted_loads(b: bytes) -> Any:
            unpickles["n"] += 1
            return orig_loads(b)

        monkeypatch.setattr(cloudpickle, "loads", counted_loads)
        fn_bytes = cloudpickle.dumps(lambda x: x * 3)

        out = proc.map(fn_bytes, list(range(1000)))
        assert out == [i * 3 for i in range(1000)]
        assert unpickles["n"] == 4  # 4 partitions, NOT 1000!

        unpickles["n"] = 0
        batch_out = proc.submit_batch(fn_bytes, [(i,) for i in range(1000)])
        assert batch_out == [i * 3 for i in range(1000)]
        assert unpickles["n"] == 4

    def test_spark_empty_batch_and_map_skip_parallelize(self) -> None:
        sc = _FakeSparkContext()
        proc = SparkProcessor(
            ProcessorConfig.from_uri("spark://127.0.0.1:7077"),
            Compute(uri="spark://127.0.0.1:7077", verify=False),
        )
        proc._sc = sc  # type: ignore[assignment]
        proc._connected = True

        assert proc.submit_batch(b"", []) == []
        assert proc.map(b"", []) == []
        assert sc.parallelize_calls == []

    def test_spark_conf_cores_memory_and_ipv6(self, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _format_spark_memory("1Gi") == "1g"
        assert _format_spark_memory("1GiB") == "1g"
        assert _format_spark_memory("512MiB") == "512m"
        assert _format_spark_memory("256KiB") == "256k"
        assert _format_spark_memory("2GB") == "2g"

        class _FakeSparkConf:
            def __init__(self) -> None:
                self.values: dict[str, str] = {}
                self.master = ""
                self.app_name = ""

            def setMaster(self, m: str) -> _FakeSparkConf:  # noqa: N802
                self.master = m
                return self

            def setAppName(self, n: str) -> _FakeSparkConf:  # noqa: N802
                self.app_name = n
                return self

            def set(self, k: str, v: str) -> _FakeSparkConf:
                self.values[k] = v
                return self

        fake_pyspark = types.ModuleType("pyspark")
        fake_pyspark.SparkConf = _FakeSparkConf  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "pyspark", fake_pyspark)

        compute = Compute(uri="spark://[::1]:7077", cpus=0.5, memory="2Gi", gpus=1, verify=False)
        proc = SparkProcessor(ProcessorConfig.from_uri("spark://[::1]:7077"), compute)
        conf = proc._build_spark_conf()
        assert conf.master == "spark://[::1]:7077"
        assert conf.values["spark.executor.cores"] == "1"  # max(1, int(0.5))
        assert conf.values["spark.executor.memory"] == "2g"
        assert conf.values["spark.executor.resource.gpu.amount"] == "1"

    def test_ray_processor_caches_remote_wrapper_with_bounded_lru(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ray_processor.clear_remote_cache()
        registrations: list[dict[str, Any]] = []

        class _FakeRemoteFn:
            def __init__(self, fn: Any) -> None:
                self._fn = fn

            def remote(self, *args: Any) -> Any:
                return self._fn(*args)

        class _FakeRay:
            def remote(self, **options: Any) -> Any:
                registrations.append(dict(options))
                return lambda fn: _FakeRemoteFn(fn)

            def get(self, obj: Any) -> Any:
                return obj

        fake_ray = _FakeRay()
        fn_bytes = cloudpickle.dumps(lambda x: x + 1)

        proc1 = RayProcessor(
            ProcessorConfig.from_uri("ray://127.0.0.1:10001"),
            Compute(uri="ray://127.0.0.1:10001", cpus=1, verify=False),
        )
        proc1._ray = fake_ray
        proc1._connected = True

        # Equivalent float cpus=1.0 shares the same cached remote registration.
        proc2 = RayProcessor(
            ProcessorConfig.from_uri("ray://127.0.0.1:10001"),
            Compute(uri="ray://127.0.0.1:10001", cpus=1.0, verify=False),
        )
        proc2._ray = fake_ray
        proc2._connected = True

        try:
            for i in range(10):
                assert proc1.execute(fn_bytes, (i,), {}) == i + 1
            assert proc2.execute(fn_bytes, (99,), {}) == 100
            assert proc1.submit_batch(fn_bytes, [(1,), (2,)]) == [2, 3]
            assert proc1.submit_batch(fn_bytes, []) == []
            assert len(registrations) == 1

            # Different options register a distinct remote task.
            proc3 = RayProcessor(
                ProcessorConfig.from_uri("ray://127.0.0.1:10001"),
                Compute(uri="ray://127.0.0.1:10001", cpus=2.0, gpus=1, verify=False),
            )
            proc3._ray = fake_ray
            proc3._connected = True
            assert proc3.execute(fn_bytes, (5,), {}) == 6
            assert len(registrations) == 2

            # Bounded LRU evicts oldest when exceeding cache size.
            monkeypatch.setattr(ray_processor, "_MAX_REMOTE_CACHE_SIZE", 2)
            proc4 = RayProcessor(
                ProcessorConfig.from_uri("ray://127.0.0.1:10001"),
                Compute(uri="ray://127.0.0.1:10001", cpus=4.0, verify=False),
            )
            proc4._ray = fake_ray
            proc4._connected = True
            assert proc4.execute(fn_bytes, (1,), {}) == 2
            assert len(ray_processor._remote_cache) == 2
        finally:
            ray_processor.clear_remote_cache()
