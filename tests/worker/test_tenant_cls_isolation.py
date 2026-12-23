"""Cross-tenant @cls instance isolation, overwrite prevention, dunder blocking & HTTP tags."""

from __future__ import annotations

import asyncio
import struct
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import cloudpickle
import pytest
from fastapi.testclient import TestClient

from tests.auth.conftest import auth_env as auth_env
from tests.auth.conftest import signing_keys as signing_keys
from zakuro.worker import executor as ex
from zakuro.worker import server

jwt = pytest.importorskip("jwt")


class _TrackedBox:
    ctor_calls = 0

    def __init__(self, tag: str) -> None:
        _TrackedBox.ctor_calls += 1
        self.tag = tag

    def get_tag(self) -> str:
        return self.tag


class SecretBox:
    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.calls = 0

    def read(self) -> str:
        self.calls += 1
        return self.secret

    def _private_leak(self) -> str:
        return f"leaked:{self.secret}"


def _issue_tenant_token(private_pem: bytes, *, tenant_id: str, scopes: list[str]) -> str:
    now = int(time.time())
    return str(
        jwt.encode(
            {
                "aud": "zakuro-worker",
                "exp": now + 900,
                "nbf": now,
                "jti": f"j-{tenant_id}-{now}",
                "tenant_id": tenant_id,
                "worker_id": "worker-1",
                "scopes": scopes,
            },
            private_pem,
            algorithm="EdDSA",
        )
    )


@pytest.fixture(autouse=True)
def _clean_instance_store() -> Any:
    for k in list(ex._instances):
        ex._cleanup_instance(k)
    yield
    for k in list(ex._instances):
        ex._cleanup_instance(k)


def _exec(payload: dict[str, Any], *, tenant_id: str | None = None) -> Any:
    return cloudpickle.loads(ex.execute_function(cloudpickle.dumps(payload), tenant_id=tenant_id))


# --------------------------------------------------------------------------- #
# Executor-level tenant isolation, overwrite/cap enforcement & dunder blocking
# --------------------------------------------------------------------------- #


def test_cross_tenant_cannot_call_overwrite_or_release_instance() -> None:
    created = _exec(
        {
            "action": "create_instance",
            "instance_id": "shared_id",
            "klass": SecretBox,
            "args": ("alpha-secret",),
        },
        tenant_id="tenant-alpha",
    )
    assert created == {"instance_id": "shared_id"}

    # Tenant beta cannot call methods on tenant alpha's instance.
    res_call = _exec(
        {"action": "call_method", "instance_id": "shared_id", "method": "read"},
        tenant_id="tenant-beta",
    )
    assert isinstance(res_call, ex.InstanceNotFoundError)

    # Anonymous caller cannot access tenant alpha's instance either.
    res_anon = _exec(
        {"action": "call_method", "instance_id": "shared_id", "method": "read"},
        tenant_id=None,
    )
    assert isinstance(res_anon, ex.InstanceNotFoundError)

    # Tenant beta cannot release tenant alpha's instance.
    res_rel = _exec(
        {"action": "release_instance", "instance_id": "shared_id"},
        tenant_id="tenant-beta",
    )
    assert isinstance(res_rel, ex.InstanceNotFoundError)

    # Tenant alpha's instance is still intact and untouched.
    assert (
        _exec(
            {"action": "call_method", "instance_id": "shared_id", "method": "read"},
            tenant_id="tenant-alpha",
        )
        == "alpha-secret"
    )

    # Tenant beta creating the same id gets its own isolated namespace, never overwriting alpha.
    created_b = _exec(
        {
            "action": "create_instance",
            "instance_id": "shared_id",
            "klass": SecretBox,
            "args": ("beta-secret",),
        },
        tenant_id="tenant-beta",
    )
    assert created_b == {"instance_id": "shared_id"}
    assert (
        _exec(
            {"action": "call_method", "instance_id": "shared_id", "method": "read"},
            tenant_id="tenant-alpha",
        )
        == "alpha-secret"
    )
    assert (
        _exec(
            {"action": "call_method", "instance_id": "shared_id", "method": "read"},
            tenant_id="tenant-beta",
        )
        == "beta-secret"
    )


def test_create_instance_refuses_overwrite_and_cannot_bypass_max_instances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ZAKURO_CLS_MAX_INSTANCES", "1")
    _TrackedBox.ctor_calls = 0

    assert _exec(
        {
            "action": "create_instance",
            "instance_id": "only",
            "klass": _TrackedBox,
            "args": ("orig",),
        },
        tenant_id="tenant-a",
    ) == {"instance_id": "only"}
    assert _TrackedBox.ctor_calls == 1

    # Same tenant trying to overwrite an existing live id is refused BEFORE constructor runs.
    dup = _exec(
        {
            "action": "create_instance",
            "instance_id": "only",
            "klass": _TrackedBox,
            "args": ("pwn",),
        },
        tenant_id="tenant-a",
    )
    assert isinstance(dup, ex.InstanceAlreadyExistsError)
    assert _TrackedBox.ctor_calls == 1
    assert (
        _exec(
            {"action": "call_method", "instance_id": "only", "method": "get_tag"},
            tenant_id="tenant-a",
        )
        == "orig"
    )

    # Another tenant passing the same client_id CANNOT bypass ZAKURO_CLS_MAX_INSTANCES!
    cross = _exec(
        {
            "action": "create_instance",
            "instance_id": "only",
            "klass": _TrackedBox,
            "args": ("other",),
        },
        tenant_id="tenant-b",
    )
    assert isinstance(cross, ex.InstanceStoreFullError)
    assert _TrackedBox.ctor_calls == 1


def test_expired_instance_id_can_be_recreated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZAKURO_CLS_IDLE_TTL_S", "10")
    now = [500.0]
    monkeypatch.setattr(ex.time, "monotonic", lambda: now[0])

    assert _exec(
        {
            "action": "create_instance",
            "instance_id": "ephemeral",
            "klass": SecretBox,
            "args": ("v1",),
        },
        tenant_id="tenant-a",
    ) == {"instance_id": "ephemeral"}

    now[0] += 11.0
    assert _exec(
        {
            "action": "create_instance",
            "instance_id": "ephemeral",
            "klass": SecretBox,
            "args": ("v2",),
        },
        tenant_id="tenant-a",
    ) == {"instance_id": "ephemeral"}
    assert (
        _exec(
            {"action": "call_method", "instance_id": "ephemeral", "method": "read"},
            tenant_id="tenant-a",
        )
        == "v2"
    )


@pytest.mark.parametrize(
    "bad_method",
    ["__class__", "__init__", "__reduce__", "__getattribute__", "__dict__", "_private_leak", ""],
)
def test_call_method_blocks_dunder_and_private_methods(bad_method: str) -> None:
    _exec(
        {
            "action": "create_instance",
            "instance_id": "box1",
            "klass": SecretBox,
            "args": ("top-secret",),
        },
        tenant_id="tenant-a",
    )
    res = _exec(
        {"action": "call_method", "instance_id": "box1", "method": bad_method},
        tenant_id="tenant-a",
    )
    assert isinstance(res, PermissionError)


def test_call_method_rejects_non_callable_public_attribute() -> None:
    _exec(
        {"action": "create_instance", "instance_id": "box2", "klass": SecretBox, "args": ("s",)},
        tenant_id="tenant-a",
    )
    res = _exec(
        {"action": "call_method", "instance_id": "box2", "method": "secret"},
        tenant_id="tenant-a",
    )
    assert isinstance(res, TypeError)


def test_tuple_instance_id_key_confusion_rejected() -> None:
    _exec(
        {"action": "create_instance", "instance_id": "x", "klass": SecretBox, "args": ("secret",)},
        tenant_id="tenant-a",
    )
    # An anonymous caller passing the raw internal tuple key ("tenant-a", "x") is rejected.
    res = _exec(
        {"action": "call_method", "instance_id": ("tenant-a", "x"), "method": "read"},
        tenant_id=None,
    )
    assert isinstance(res, ValueError)


# --------------------------------------------------------------------------- #
# HTTP worker end-to-end (JWT + Wire V2 + /execute/batch + /info tags)
# --------------------------------------------------------------------------- #


def test_http_jwt_isolates_cls_instances_across_tenants(auth_env: bytes) -> None:
    tok_a = _issue_tenant_token(auth_env, tenant_id="tenant-alpha", scopes=["exec:fn"])
    tok_b = _issue_tenant_token(auth_env, tenant_id="tenant-beta", scopes=["exec:fn"])
    hdr_a = {"Authorization": f"Bearer {tok_a}"}
    hdr_b = {"Authorization": f"Bearer {tok_b}"}

    with TestClient(server.app) as c:
        r_create = c.post(
            "/execute",
            content=cloudpickle.dumps(
                {
                    "action": "create_instance",
                    "instance_id": "http_box",
                    "klass": SecretBox,
                    "args": ("alpha-http",),
                }
            ),
            headers=hdr_a,
        )
        assert r_create.status_code == 200
        assert cloudpickle.loads(r_create.content) == {"instance_id": "http_box"}

        # Tenant B cannot call, release, or invoke dunders.
        r_call_b = c.post(
            "/execute",
            content=cloudpickle.dumps(
                {"action": "call_method", "instance_id": "http_box", "method": "read"}
            ),
            headers=hdr_b,
        )
        assert isinstance(cloudpickle.loads(r_call_b.content), ex.InstanceNotFoundError)

        r_rel_b = c.post(
            "/execute",
            content=cloudpickle.dumps({"action": "release_instance", "instance_id": "http_box"}),
            headers=hdr_b,
        )
        assert isinstance(cloudpickle.loads(r_rel_b.content), ex.InstanceNotFoundError)

        # Tenant A still reads its intact instance and cannot invoke __reduce__.
        r_call_a = c.post(
            "/execute",
            content=cloudpickle.dumps(
                {"action": "call_method", "instance_id": "http_box", "method": "read"}
            ),
            headers=hdr_a,
        )
        assert cloudpickle.loads(r_call_a.content) == "alpha-http"

        r_dunder = c.post(
            "/execute",
            content=cloudpickle.dumps(
                {"action": "call_method", "instance_id": "http_box", "method": "__reduce__"}
            ),
            headers=hdr_a,
        )
        assert isinstance(cloudpickle.loads(r_dunder.content), PermissionError)

        # /execute/batch also respects JWT tenant isolation.
        from zakuro.task import _decode_results, _encode_request

        batch_req = _encode_request(
            [
                (
                    1,
                    b"",
                    cloudpickle.dumps(
                        {"action": "call_method", "instance_id": "http_box", "method": "read"}
                    ),
                )
            ]
        )
        r_batch_b = c.post("/execute/batch", content=batch_req, headers=hdr_b)
        assert r_batch_b.status_code == 200
        decoded_b = list(_decode_results(r_batch_b.content))
        assert isinstance(cloudpickle.loads(decoded_b[0][2]), ex.InstanceNotFoundError)

        r_batch_a = c.post("/execute/batch", content=batch_req, headers=hdr_a)
        decoded_a = list(_decode_results(r_batch_a.content))
        assert cloudpickle.loads(decoded_a[0][2]) == "alpha-http"


def test_http_wire_v2_isolates_cls_instances_across_tenants(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zakuro.wire.keys import sign_payload_v2

    master_key = b"\x33" * 32
    monkeypatch.delenv("ZAKURO_AUTH_REQUIRED", raising=False)
    monkeypatch.setenv("ZAKURO_WIRE", "v2")
    monkeypatch.setenv("ZAKURO_HMAC_KEY", master_key.hex())

    with TestClient(server.app) as c:
        create_a = sign_payload_v2(
            cloudpickle.dumps(
                {
                    "action": "create_instance",
                    "instance_id": "wire_box",
                    "klass": SecretBox,
                    "args": ("wire-alpha",),
                }
            ),
            master_key=master_key,
            tenant_id="tenant-wire-a",
        )
        assert cloudpickle.loads(c.post("/execute", content=create_a).content) == {
            "instance_id": "wire_box"
        }

        call_b = sign_payload_v2(
            cloudpickle.dumps(
                {"action": "call_method", "instance_id": "wire_box", "method": "read"}
            ),
            master_key=master_key,
            tenant_id="tenant-wire-b",
        )
        assert isinstance(
            cloudpickle.loads(c.post("/execute", content=call_b).content),
            ex.InstanceNotFoundError,
        )


def test_http_info_strips_worker_tags_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ZAKURO_AUTH_REQUIRED", raising=False)
    monkeypatch.setenv("ZAKURO_WORKER_TAGS", " eu-west , spot , , a100 ")
    with TestClient(server.app) as c:
        info = c.get("/info").json()
    assert info["tags"] == ["eu-west", "spot", "a100"]


# --------------------------------------------------------------------------- #
# QUIC worker end-to-end (JWT + Wire V2 + chunk tenant mismatch)
# --------------------------------------------------------------------------- #


def test_quic_jwt_and_wire_isolate_cls_instances_and_block_dunders(auth_env: bytes) -> None:
    pytest.importorskip("aioquic")
    from aioquic.quic.events import StreamDataReceived

    from zakuro.auth.frame import AUTH_FLAG, pack_token
    from zakuro.wire import WIRE_VERSION_V2, ChunkFrame, encode_chunk_frame
    from zakuro.wire.streaming import ChunkReassembler
    from zakuro.worker import quic_server

    tok_a = _issue_tenant_token(auth_env, tenant_id="quic-alpha", scopes=["exec:fn"])
    tok_b = _issue_tenant_token(auth_env, tenant_id="quic-beta", scopes=["exec:fn"])

    class _FakeQuic:
        def __init__(self) -> None:
            self.sent: dict[int, bytes] = {}

        def send_stream_data(self, stream_id: int, data: bytes, end_stream: bool = False) -> None:
            self.sent[stream_id] = data

    def _frame(op: int, tok: str, inner: dict[str, Any]) -> bytes:
        body = pack_token(tok, cloudpickle.dumps(inner))
        return bytes([op | AUTH_FLAG]) + struct.pack(">I", len(body)) + body

    async def scenario() -> None:
        with ThreadPoolExecutor(max_workers=2) as pool:
            proto = quic_server.WorkerQuicProtocol.__new__(quic_server.WorkerQuicProtocol)
            fq = _FakeQuic()
            proto._quic = fq
            proto.transmit = lambda: None
            proto._executor = pool
            proto._streams = {}
            proto._tasks = set()
            proto._active_request_streams = set()
            proto._quic_to_chunk_streams = {}
            proto._chunk_tenants = {}
            proto._reset_streams = set()
            proto._zk_closed = False
            proto._reassembler = ChunkReassembler()

            # Tenant A creates instance on stream 4.
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=4,
                    data=_frame(
                        quic_server.OP_EXECUTE,
                        tok_a,
                        {
                            "action": "create_instance",
                            "instance_id": "qbox",
                            "klass": SecretBox,
                            "args": ("quic-secret",),
                        },
                    ),
                    end_stream=True,
                )
            )
            await asyncio.gather(*list(proto._tasks))
            assert fq.sent[4][0] == quic_server.STAT_OK

            # Tenant B tries call_method, release_instance, and dunder on qbox.
            for sid, req in (
                (8, {"action": "call_method", "instance_id": "qbox", "method": "read"}),
                (12, {"action": "release_instance", "instance_id": "qbox"}),
            ):
                proto.quic_event_received(
                    StreamDataReceived(
                        stream_id=sid,
                        data=_frame(quic_server.OP_EXECUTE, tok_b, req),
                        end_stream=True,
                    )
                )
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=16,
                    data=_frame(
                        quic_server.OP_EXECUTE,
                        tok_a,
                        {"action": "call_method", "instance_id": "qbox", "method": "__init__"},
                    ),
                    end_stream=True,
                )
            )
            await asyncio.gather(*list(proto._tasks))

            assert fq.sent[8][0] == quic_server.STAT_USER_ERROR
            assert isinstance(cloudpickle.loads(fq.sent[8][5:]), ex.InstanceNotFoundError)
            assert fq.sent[12][0] == quic_server.STAT_USER_ERROR
            assert isinstance(cloudpickle.loads(fq.sent[12][5:]), ex.InstanceNotFoundError)
            assert fq.sent[16][0] == quic_server.STAT_USER_ERROR
            assert isinstance(cloudpickle.loads(fq.sent[16][5:]), PermissionError)

            # Tenant A can still call read() successfully.
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=20,
                    data=_frame(
                        quic_server.OP_EXECUTE,
                        tok_a,
                        {"action": "call_method", "instance_id": "qbox", "method": "read"},
                    ),
                    end_stream=True,
                )
            )
            await asyncio.gather(*list(proto._tasks))
            assert fq.sent[20][0] == quic_server.STAT_OK
            assert cloudpickle.loads(fq.sent[20][5:]) == "quic-secret"

            # Multi-chunk stream rejects cross-tenant chunk injection.
            c0 = encode_chunk_frame(
                ChunkFrame(version=WIRE_VERSION_V2, stream_id=99, seq=0, last=False, bytes_=b"a")
            )
            c1 = encode_chunk_frame(
                ChunkFrame(version=WIRE_VERSION_V2, stream_id=99, seq=1, last=True, bytes_=b"b")
            )
            st0, _ = await proto._handle_chunk(c0, jwt_tenant="quic-alpha")
            assert st0 == quic_server.STAT_CHUNK_ACK
            st1, msg1 = await proto._handle_chunk(c1, jwt_tenant="quic-beta")
            assert st1 == quic_server.STAT_PROTOCOL_ERROR
            assert b"tenant mismatch" in msg1

    asyncio.run(scenario())
