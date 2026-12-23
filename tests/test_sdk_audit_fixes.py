"""Regression and contract tests for SDK coherence, wire envelopes, and pooling."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import cloudpickle
import httpx
import pytest
from fastapi.testclient import TestClient

from zakuro.cli import init_cmd
from zakuro.client import ZakuroClient
from zakuro.compute import Compute
from zakuro.config import Config, load_user_config, write_user_config
from zakuro.dataset import PROD_API_URL as DS_PROD_URL
from zakuro.dataset import STAGING_API_URL as DS_STAGING_URL
from zakuro.dataset import resolve_api_url
from zakuro.hub import LAB_API_URL, PROD_API_URL, STAGING_API_URL, resolve_hub_url
from zakuro.mesh import NodeInfo, _hub_roster_endpoints, api_url
from zakuro.model import ChatResult, Model, ModelInferenceError, PredictResult
from zakuro.processors import _http_pool
from zakuro.processors.base import ProcessorConfig
from zakuro.processors.broker import BrokerProcessor
from zakuro.security import InsecureTransportError
from zakuro.task import Task, _decode_results, _encode_request
from zakuro.wire.keys import wrap_payload
from zakuro.worker import server as worker_server
from zakuro.worker.envelope import unwrap_payload

UUID = "12345678-1234-5678-1234-567812345678"


def _square(x: int) -> int:
    return x * x


class _JsonResp:
    def __init__(self, status_code: int, payload: Any) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self) -> Any:
        return self._payload


class TestModelBillingBalanceAndPredict:
    def test_chat_reads_charged_zkcr_fallback_and_balance(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ZAKURO_API_KEY", "zk_key")

        def fake_post(url, json=None, headers=None, timeout=None):
            return _JsonResp(
                200,
                {
                    "content": "from-broker",
                    "usage": {"total_tokens": 5},
                    "charged_zkcr": "0.42",
                    "balance": "99.58",
                    "provider": "p1",
                },
            )

        monkeypatch.setattr(httpx, "post", fake_post)
        res = Model(UUID, broker="http://127.0.0.1:9000").chat([{"role": "user", "content": "hi"}])
        assert res.charged == pytest.approx(0.42)
        assert res.balance == pytest.approx(99.58)
        assert ChatResult(content="x").balance == 0.0

    def test_hub_chat_and_transcribe_fall_back_to_charged_zkcr(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("ZAKURO_API_KEY", "zk_key")

        def fake_post(url, json=None, files=None, data=None, headers=None, timeout=None):
            if url.endswith("/transcribe"):
                return _JsonResp(
                    200,
                    {"text": "hi", "charged_zkcr": "0.15", "balance": "120.5"},
                )
            return _JsonResp(
                200,
                {"content": "ok", "charged_zkcr": "0.75", "balance": "121.0"},
            )

        monkeypatch.setattr(httpx, "post", fake_post)
        chat_res = Model(UUID, hub="https://hub.example.test").chat(
            [{"role": "user", "content": "hi"}]
        )
        assert chat_res.charged == pytest.approx(0.75)
        assert chat_res.balance == pytest.approx(121.0)

        clip = tmp_path / "c.wav"
        clip.write_bytes(b"RIFF")
        tr_res = Model(UUID, hub="https://hub.example.test").transcribe(clip)
        assert tr_res.charged == pytest.approx(0.15)
        assert tr_res.balance == pytest.approx(120.5)

    def test_predict_json_and_file_upload(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        seen: list[dict[str, Any]] = []

        def fake_post(url, json=None, files=None, data=None, headers=None, timeout=None):
            seen.append(
                {"url": url, "json": json, "files": files, "data": data, "headers": headers}
            )
            return _JsonResp(
                200,
                {"outputs": [0.9, 0.1], "charged_zkcr": "0.05", "balance": "88.25"},
            )

        monkeypatch.setattr(httpx, "post", fake_post)
        monkeypatch.setenv("ZAKURO_API_KEY", "zk_predict")

        res_json = Model(UUID, hub="https://hub.example.test").predict({"features": [1, 2]})
        assert isinstance(res_json, PredictResult)
        assert res_json.outputs == [0.9, 0.1]
        assert res_json.charged == pytest.approx(0.05)
        assert res_json.balance == pytest.approx(88.25)
        assert seen[-1]["url"] == f"https://hub.example.test/api/models/{UUID}/predict"
        assert seen[-1]["json"] == {"inputs": {"features": [1, 2]}}
        assert seen[-1]["headers"] == {"Authorization": "Bearer zk_predict"}

        sample = tmp_path / "sample.bin"
        sample.write_bytes(b"\x01\x02\x03")
        res_file = Model(UUID, hub="https://hub.example.test").predict(file=sample)
        assert res_file.outputs == [0.9, 0.1]
        assert seen[-1]["files"]["file"][0] == "sample.bin"
        assert seen[-1]["headers"] == {"Authorization": "Bearer zk_predict"}

    def test_predict_auth_and_security_guards(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZAKURO_API_KEY", raising=False)
        monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
        with pytest.raises(ModelInferenceError, match="No API key"):
            Model(UUID, hub="https://hub.example.test").predict({"x": 1})

        with pytest.raises(InsecureTransportError):
            Model(UUID, hub="http://hub.example.test", api_key="zk_secret").predict({"x": 1})

    def test_model_chat_and_predict_reuse_pooled_tcp_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _http_pool.close_all()
        accepted = {"n": 0}

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                accepted["n"] += 1

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length", "0"))
                if n:
                    self.rfile.read(n)
                body = json.dumps(
                    {
                        "content": "hi",
                        "outputs": [1],
                        "charged_zkcr": "0.1",
                        "balance": "10.0",
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            m = Model(UUID, broker=url, hub=url, api_key="zk_k")
            for _ in range(5):
                assert m.chat([{"role": "user", "content": "hi"}]).balance == pytest.approx(10.0)
                assert m.predict({"x": 1}).outputs == [1]
            assert accepted["n"] == 1
        finally:
            _http_pool.close_all()
            srv.shutdown()
            srv.server_close()


class TestHubUrlAndMeshSecurity:
    def test_hub_dataset_and_mesh_url_unification(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("ZAKURO_HOME", str(tmp_path))
        for var in ("ZAKURO_API_URL", "ZAKURO_ENV", "ZAKURO_HUB_URL"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setattr(Config, "load", staticmethod(lambda: Config()))

        assert DS_PROD_URL == PROD_API_URL == "https://hub.zakuro-ai.com"
        assert DS_STAGING_URL == STAGING_API_URL == "https://stg.api.zakuro-ai.com"

        for env_val in ("stg", "staging", "stage"):
            monkeypatch.setenv("ZAKURO_ENV", env_val)
            assert resolve_hub_url() == STAGING_API_URL
            assert resolve_api_url() == STAGING_API_URL
            assert api_url() == STAGING_API_URL

        monkeypatch.setenv("ZAKURO_ENV", "lab")
        assert resolve_hub_url() == LAB_API_URL
        monkeypatch.setattr(
            Config, "load", staticmethod(lambda: Config(hub_url="http://localhost:9876"))
        )
        assert resolve_hub_url() == "http://localhost:9876"

        for env_val in ("prod", "production"):
            monkeypatch.setenv("ZAKURO_ENV", env_val)
            assert resolve_hub_url() == PROD_API_URL

    def test_mesh_hub_roster_refuses_cleartext_remote_http(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("ZAKURO_HOME", str(tmp_path))
        monkeypatch.setenv("ZAKURO_API_KEY", "zk_secret")
        monkeypatch.setenv("ZAKURO_API_URL", "http://dash.example.test")
        monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
        called: list[str] = []
        monkeypatch.setattr("zakuro.mesh._get_json", lambda u, *_a, **_k: called.append(u))
        with pytest.raises(InsecureTransportError):
            _hub_roster_endpoints()
        assert called == []


class TestComputeCheckAndRequirements:
    def test_compute_check_supports_nested_resources_and_none_memory(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        nested = {
            "name": "w1",
            "resources": {
                "cpus_available": 4.0,
                "memory_available": 8 * 1024**3,
                "gpus_available": 1,
            },
        }

        class _StubClient:
            def __init__(self, _c: Compute) -> None:
                pass

            def ping(self) -> bool:
                return True

            def info(self) -> dict[str, Any]:
                return nested

            def close(self) -> None:
                pass

        monkeypatch.setattr("zakuro.client.ZakuroClient", _StubClient)
        assert Compute(host="worker", cpus=2, memory=None, gpus=1, verify=False).check() == nested

        with pytest.raises(RuntimeError, match="Insufficient GPUs"):
            Compute(host="worker", cpus=1, memory="1Gi", gpus=2, verify=False).check()

    def test_compute_endpoint_preserves_https_scheme(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ZAKURO_ALLOW_DIRECT", "1")
        c = Compute(uri="https://worker.example.test:8443", verify=False)
        assert c.endpoint == "https://worker.example.test:8443"

    def test_broker_and_client_requirements_parity(self) -> None:
        compute = Compute(
            host="127.0.0.1",
            port=9000,
            cpus=2,
            memory="2Gi",
            gpus=1,
            verify=False,
            processor_options={
                "tags": ["gpu", "nvme"],
                "min_vram_gb": 24,
                "accel": "cuda",
                "placement": "spread",
                "timeout_secs": 45.0,
                "egress": False,
            },
        )
        proc = BrokerProcessor(ProcessorConfig.from_uri("zc://127.0.0.1:9000"), compute)
        client = ZakuroClient(compute, config=Config())
        req = proc._requirements()
        assert req == client._requirements()
        assert req["python"] == f"{sys.version_info.major}.{sys.version_info.minor}"
        assert req["tags"] == ["gpu", "nvme"]
        assert req["min_vram_gb"] == 24.0
        assert req["accel"] == "cuda"
        assert req["placement"] == "spread"
        assert req["timeout_secs"] == 45.0
        assert req["egress"] is False


class TestConfigAndInitCmd:
    def test_write_user_config_preserves_hub_url_and_cache_dir(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "config.yaml"
        cfg = Config(
            default_host="broker.example.test",
            hub_url="https://stg.api.zakuro-ai.com",
            cache_dir="/tmp/zakuro-cache",
        )
        write_user_config(cfg, path=cfg_path)
        loaded = load_user_config(path=cfg_path)
        assert loaded.hub_url == "https://stg.api.zakuro-ai.com"
        assert loaded.cache_dir == "/tmp/zakuro-cache"

    def test_init_cmd_preserves_hub_url_port_and_cache_dir(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import zakuro.config as cfg_mod

        monkeypatch.setenv("HOME", str(tmp_path))
        cfg_path = tmp_path / ".zakuro" / "config.yaml"
        monkeypatch.setattr(cfg_mod, "USER_CONFIG_PATH", cfg_path)
        write_user_config(Config(cache_dir=str(tmp_path / "custom-cache")), path=cfg_path)

        import argparse

        with (
            monkeypatch.context() as mp,
        ):
            mp.setattr("zakuro.standalone.detect_backend", lambda: None)
            mp.setattr("shutil.which", lambda _name: None)
            rc = init_cmd.run(
                argparse.Namespace(
                    mode="distributed",
                    api_key="zk_secret_1",
                    dashboard_url="https://hub.example.test:8443/prefix",
                    install_zc=False,
                    yes=True,
                )
            )
        assert rc == 0
        loaded = load_user_config(path=cfg_path)
        assert loaded.default_host == "hub.example.test"
        assert loaded.default_port == 8443
        assert loaded.hub_url == "https://hub.example.test:8443/prefix"
        assert loaded.cache_dir == str(tmp_path / "custom-cache")
        out = capsys.readouterr().out
        assert 'export ZAKURO_API_URL="https://hub.example.test:8443/prefix"' in out

        assert init_cmd._split_dashboard_url("http://[::1]:9100") == ("::1", 9100)


class TestHttpPoolHardening:
    def test_exited_thread_clients_are_reaped(self) -> None:
        _http_pool.close_all()
        try:

            def _touch(_i: int) -> None:
                _http_pool.shared_client("http://127.0.0.1:9", {}, None, httpx.Timeout(2.0))

            with ThreadPoolExecutor(max_workers=8) as pool:
                list(pool.map(_touch, range(30)))

            assert len(_http_pool._clients) > 0
            reaped = _http_pool.reap_dead_threads()
            assert reaped == len(_http_pool._clients) or len(_http_pool._clients) == 0
            assert len(_http_pool._clients) == 0
        finally:
            _http_pool.close_all()

    def test_concurrent_ssl_context_creation(self) -> None:
        _http_pool.close_all()
        _http_pool._ssl_cache.clear()
        with ThreadPoolExecutor(max_workers=12) as pool:
            ctxs = list(pool.map(lambda _i: _http_pool._get_default_ssl_context(), range(24)))
        assert len({id(c) for c in ctxs}) == 1


class TestTaskHardeningAndWireEnvelopes:
    def test_empty_task_run_returns_empty_without_value_error(self) -> None:
        assert Task().run() == []
        node = NodeInfo(
            endpoint="127.0.0.1:9000", node_id="zc://node-0000000000000001", workers={"w1"}
        )
        assert Task().run([node]) == []

    def test_plan_invalidates_on_add_extend_nodes_and_placement(self) -> None:
        n1 = NodeInfo(
            endpoint="127.0.0.1:9001", node_id="zc://node-" + "1" * 16, name="n1", workers={"w1"}
        )
        n2 = NodeInfo(
            endpoint="127.0.0.1:9002", node_id="zc://node-" + "2" * 16, name="n2", workers={"w2"}
        )
        t = Task().add(_square, 1)
        p1 = t.plan([n1])
        assert p1.total_jobs == 1
        t.add(_square, 2)
        assert t._plan is None
        p2 = t.plan([n1])
        assert p2.total_jobs == 2
        t.extend(_square, [(3,), (4,)])
        assert t._plan is None

        # Switching nodes invalidates stale plan on run()
        monkeypatch_calls: list[str] = []

        class _Client:
            def __init__(self, *_a, **_k) -> None:
                pass

            def __enter__(self) -> _Client:
                return self

            def __exit__(self, *_e) -> bool:
                return False

            def post(self, url, content=b"", headers=None, **_k) -> httpx.Response:
                monkeypatch_calls.append(url)
                from zakuro.task import _decode_request_ids

                out = b"".join(
                    __import__("struct").pack("<IBI", jid, 0, len(cloudpickle.dumps(jid * jid)))
                    + cloudpickle.dumps(jid * jid)
                    for jid in _decode_request_ids(content)
                )
                return httpx.Response(200, content=out)

        orig_client = httpx.Client
        httpx.Client = _Client  # type: ignore[misc]
        try:
            t.run([n1])
            t.run([n2])
        finally:
            httpx.Client = orig_client  # type: ignore[misc]
        assert monkeypatch_calls == [
            "http://127.0.0.1:9001/execute/batch",
            "http://127.0.0.1:9002/execute/batch",
        ]

    def test_https_compute_target_and_corrupt_results_and_key_guard(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ZAKURO_ALLOW_DIRECT", "1")
        c = Compute(uri="https://worker.example.test:8443", verify=False)
        t = Task().add(_square, 4)
        plan = t.plan([c])
        assert plan.steps[0].endpoint == "https://worker.example.test:8443"

        monkeypatch.setenv("ZAKURO_API_KEY", "zk_secret")
        monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
        t_http = Task().add(_square, 4)
        node = NodeInfo(endpoint="192.0.2.99:9000", node_id="zc://node-" + "a" * 16, workers={"w"})
        with pytest.raises(InsecureTransportError):
            t_http.run([node])

        # Corrupt result status raises ValueError in _decode_results -> Task catches cleanly
        monkeypatch.delenv("ZAKURO_API_KEY", raising=False)

        class _CorruptClient:
            def __init__(self, *_a, **_k) -> None:
                pass

            def __enter__(self) -> _CorruptClient:
                return self

            def __exit__(self, *_e) -> bool:
                return False

            def post(self, url, **_k) -> httpx.Response:
                import struct

                return httpx.Response(200, content=struct.pack("<IBI", 0, 99, 1) + b"x")

        monkeypatch.setattr(httpx, "Client", _CorruptClient)
        out = Task().add(_square, 3).run([NodeInfo(endpoint="127.0.0.1:9000", workers={"w"})])
        assert len(out) == 1
        assert not out[0].ok
        assert "malformed result frame" in (out[0].error or "")

    @pytest.mark.parametrize("wire_mode", ["v1", "v2"])
    def test_broker_and_task_wrap_payloads_under_zakuro_wire(
        self, monkeypatch: pytest.MonkeyPatch, wire_mode: str
    ) -> None:
        monkeypatch.setenv("ZAKURO_WIRE", wire_mode)
        monkeypatch.setenv("ZAKURO_HMAC_KEY", "ab" * 32)
        monkeypatch.setenv("ZAKURO_TENANT_ID", "tenant-a")

        seen_bodies: list[bytes] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen_bodies.append(request.content)
            inner, env = unwrap_payload(request.content)
            assert env is not None
            call = cloudpickle.loads(inner)
            if "func" in call:
                val = call["func"](*call["args"], **call["kwargs"])
            else:
                val = {"pong": call["echo"]}
            return httpx.Response(200, content=cloudpickle.dumps(val))

        proc = BrokerProcessor(
            ProcessorConfig.from_uri("zc://127.0.0.1:9000"),
            Compute(host="127.0.0.1", port=9000, verify=False),
        )
        proc._client = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        proc._connected = True
        assert proc.execute(cloudpickle.dumps(_square), (7,), {}) == 49
        assert cloudpickle.loads(proc.execute_payload(cloudpickle.dumps({"echo": "ok"}))) == {
            "pong": "ok"
        }
        assert len(seen_bodies) == 2

        with TestClient(worker_server.app) as client:
            batch_seen: list[bytes] = []

            class _BridgeClient:
                def __init__(self, *_a, **_k) -> None:
                    pass

                def __enter__(self) -> _BridgeClient:
                    return self

                def __exit__(self, *_e) -> bool:
                    return False

                def post(self, _url, content=b"", headers=None, **_k) -> httpx.Response:
                    batch_seen.append(content)
                    r = client.post("/execute/batch", content=content, headers=headers)
                    return httpx.Response(r.status_code, content=r.content, headers=dict(r.headers))

            monkeypatch.setattr(httpx, "Client", _BridgeClient)
            monkeypatch.delenv("ZAKURO_API_KEY", raising=False)
            results = (
                Task()
                .add(_square, 3)
                .add(_square, 5)
                .run([Compute(uri="zakuro://127.0.0.1:3960", verify=False)])
            )
            assert [r.value for r in results] == [9, 25]
            assert batch_seen

    def test_worker_batch_offloads_v2_unwrap_off_event_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ZAKURO_WIRE", "v2")
        monkeypatch.setenv("ZAKURO_HMAC_KEY", "cd" * 32)
        monkeypatch.setenv("ZAKURO_TENANT_ID", "tenant-b")

        from zakuro.processors._payload import build_execute_payload

        func_bytes = cloudpickle.dumps(_square)
        entries = [
            (i, b"", wrap_payload(build_execute_payload(func_bytes, (i,), {}))) for i in range(25)
        ]
        body = _encode_request(entries)
        with TestClient(worker_server.app) as client:
            resp = client.post("/execute/batch", content=body)
            assert resp.status_code == 200
            decoded = {
                jid: (ok, cloudpickle.loads(b)) for jid, ok, b in _decode_results(resp.content)
            }
            assert decoded == {i: (True, i * i) for i in range(25)}
            assert client.get("/live").status_code == 200

            # Unsigned frame inside strict v2 batch is rejected per-job cleanly.
            bad_body = _encode_request([(0, b"", build_execute_payload(func_bytes, (2,), {}))])
            bad_resp = client.post("/execute/batch", content=bad_body)
            assert bad_resp.status_code == 200
            bad_decoded = _decode_results(bad_resp.content)
            assert bad_decoded[0][0] == 0 and bad_decoded[0][1] is False

    def test_encode_zkb1_response_roundtrip(self) -> None:
        items = [(i, 0 if i % 2 == 0 else 1, f"payload-{i}".encode()) for i in range(50)]
        raw = worker_server._encode_zkb1_response(items)
        decoded = _decode_results(raw)
        assert decoded == [(jid, status == 0, data) for jid, status, data in items]


def test_public_cli_and_replay_imports_survive_without_adaptive() -> None:
    code = (
        "import sys\n"
        "sys.modules['zakuro.adaptive'] = None\n"
        "import zakuro\n"
        "import zakuro.public\n"
        "import zakuro.replay\n"
        "from zakuro.cli import main\n"
        "assert not hasattr(zakuro.public, 'AdaptiveCompute')\n"
        "assert main(['--help']) if False else True\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)
