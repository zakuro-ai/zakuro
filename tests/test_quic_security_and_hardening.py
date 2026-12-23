"""Security & hardening tests for QuicProcessor and WorkerQuicProtocol.

Covers:
- Default TLS verification (CERT_REQUIRED) for remote QUIC hosts, loopback
  self-signed compatibility, and JWT protection against unverified remote TLS
- Immediate error on truncated ``end_stream`` and oversized 4-byte response
  length headers before buffering
- ZAK-0014 non-retry of post-send QUIC failures (the AdaptiveCompute half is in ``test_adaptive_remote_errors.py``)
- GPU capability guard in ``QuicProcessor.connect()``
- Pre-auth & multi-stream aggregate memory DoS caps in ``WorkerQuicProtocol``
- QUIC ``_info_payload`` parity with HTTP ``/info`` (pricing + stripped tags)
"""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
import struct
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from unittest.mock import MagicMock, patch

import cloudpickle
import pytest

pytest.importorskip("aioquic")

from aioquic.quic.events import (  # noqa: E402
    ConnectionTerminated,
    StreamDataReceived,
    StreamReset,
)

from tests.auth.conftest import auth_env as auth_env  # noqa: E402
from tests.auth.conftest import issue_token  # noqa: E402
from tests.auth.conftest import signing_keys as signing_keys  # noqa: E402
from tests.worker.test_worker_tls import _free_port, _udp_loopback_ok  # noqa: E402
from zakuro.auth.frame import AUTH_FLAG, STAT_UNAUTHORIZED, pack_token  # noqa: E402
from zakuro.compute import Compute  # noqa: E402
from zakuro.processors import _gpu_guard
from zakuro.processors import quic as quic_mod  # noqa: E402
from zakuro.processors.base import ProcessorConfig  # noqa: E402
from zakuro.processors.quic import QuicPostSendError, QuicProcessor  # noqa: E402
from zakuro.security import InsecureTransportError  # noqa: E402
from zakuro.worker import quic_server  # noqa: E402

# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


class _FakeClientQuic:
    def __init__(self, *, fail_on_send: Exception | None = None) -> None:
        self._next = 0
        self.sent: list[tuple[int, bytes, bool]] = []
        self.stopped: list[tuple[int, int]] = []
        self._fail_on_send = fail_on_send

    def get_next_available_stream_id(self, is_unidirectional: bool = False) -> int:
        sid = self._next
        self._next += 4
        return sid

    def send_stream_data(self, stream_id: int, data: bytes, end_stream: bool = False) -> None:
        if self._fail_on_send is not None:
            raise self._fail_on_send
        self.sent.append((stream_id, data, end_stream))

    def stop_stream(self, stream_id: int, error_code: int) -> None:
        self.stopped.append((stream_id, error_code))


def _make_client_proto(
    *,
    host: str = "worker.example.com",
    tls_verified: bool = True,
    token: bytes = b"",
    fail_on_send: Exception | None = None,
) -> tuple[Any, _FakeClientQuic]:
    cls = quic_mod._client_protocol_class()
    proto = cls.__new__(cls)
    proto._pending = {}
    proto._bufs = {}
    proto._token = token
    proto._zk_closed = False
    proto._on_close = None
    proto._tls_verified = tls_verified
    proto._peer_host = host
    fake_quic = _FakeClientQuic(fail_on_send=fail_on_send)
    proto._quic = fake_quic
    proto.transmit = lambda: None
    return proto, fake_quic


class _FakeServerQuic:
    def __init__(self) -> None:
        self.sent: list[tuple[int, bytes, bool]] = []
        self.stopped: list[tuple[int, int]] = []

    def send_stream_data(self, stream_id: int, data: bytes, end_stream: bool = False) -> None:
        self.sent.append((stream_id, data, end_stream))

    def stop_stream(self, stream_id: int, error_code: int) -> None:
        self.stopped.append((stream_id, error_code))


def _make_server_proto(executor: Any) -> tuple[quic_server.WorkerQuicProtocol, _FakeServerQuic]:
    from zakuro.wire.streaming import ChunkReassembler

    proto = quic_server.WorkerQuicProtocol.__new__(quic_server.WorkerQuicProtocol)
    fake_quic = _FakeServerQuic()
    proto._quic = fake_quic
    proto.transmit = lambda: None
    proto._executor = executor
    proto._streams = {}
    proto._tasks = set()
    proto._active_request_streams = set()
    proto._quic_to_chunk_streams = {}
    proto._chunk_tenants = {}
    proto._reset_streams = set()
    proto._zk_closed = False
    proto._reassembler = ChunkReassembler()
    return proto, fake_quic


# --------------------------------------------------------------------------- #
# 1A. QUIC TLS verification & JWT protection
# --------------------------------------------------------------------------- #


class TestQuicTlsAndJwtProtection:
    @pytest.mark.parametrize(
        "remote_host",
        ["worker.example.com", "203.0.113.10", "2001:db8::1", "[2001:db8::1]"],
    )
    def test_remote_hosts_default_to_cert_required(
        self, monkeypatch: pytest.MonkeyPatch, remote_host: str
    ) -> None:
        for var in ("ZAKURO_CLIENT_CERT_DIR", "ZAKURO_QUIC_CA_FILE", "ZAKURO_INSECURE_QUIC"):
            monkeypatch.delenv(var, raising=False)
        proc = QuicProcessor(
            ProcessorConfig("quic", remote_host, 4433),
            Compute(host=remote_host, port=4433, verify=False),
        )
        cfg = proc._build_quic_config(idle_timeout=60.0)
        assert cfg.verify_mode == ssl.CERT_REQUIRED

    @pytest.mark.parametrize("loopback_host", ["127.0.0.1", "localhost", "::1", "[::1]"])
    def test_loopback_allows_self_signed_by_default_but_honours_verify_tls_true(
        self, monkeypatch: pytest.MonkeyPatch, loopback_host: str
    ) -> None:
        for var in ("ZAKURO_CLIENT_CERT_DIR", "ZAKURO_QUIC_CA_FILE", "ZAKURO_INSECURE_QUIC"):
            monkeypatch.delenv(var, raising=False)
        proc = QuicProcessor(
            ProcessorConfig("quic", loopback_host, 4433),
            Compute(host=loopback_host, port=4433, verify=False),
        )
        assert proc._build_quic_config(idle_timeout=60.0).verify_mode == ssl.CERT_NONE

        strict_compute = Compute(
            host=loopback_host,
            port=4433,
            verify=False,
            processor_options={"verify_tls": True},
        )
        strict_proc = QuicProcessor(ProcessorConfig("quic", loopback_host, 4433), strict_compute)
        assert strict_proc._build_quic_config(idle_timeout=60.0).verify_mode == ssl.CERT_REQUIRED

    def test_custom_ca_file_enforces_cert_required(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path
    ) -> None:
        ca = tmp_path / "ca.pem"
        ca.write_text("dummy")
        monkeypatch.delenv("ZAKURO_CLIENT_CERT_DIR", raising=False)
        monkeypatch.setenv("ZAKURO_QUIC_CA_FILE", str(ca))
        proc = QuicProcessor(
            ProcessorConfig("quic", "127.0.0.1", 4433),
            Compute(host="127.0.0.1", port=4433, verify=False),
        )
        cfg = proc._build_quic_config(idle_timeout=60.0)
        assert cfg.verify_mode == ssl.CERT_REQUIRED
        assert cfg.cafile == str(ca)

    def test_remote_insecure_quic_refuses_to_dial_or_send_jwt(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ZAKURO_CLIENT_CERT_DIR", raising=False)
        monkeypatch.delenv("ZAKURO_QUIC_CA_FILE", raising=False)
        monkeypatch.setenv("ZAKURO_INSECURE_QUIC", "1")
        monkeypatch.setenv("ZAKURO_AUTH", "eyJhbGciOiJFZERTQSJ9.secret.sig")

        proc = QuicProcessor(
            ProcessorConfig("quic", "worker.example.com", 4433),
            Compute(host="worker.example.com", port=4433, verify=False),
        )
        # Dial itself fails closed before opening any socket when a JWT is configured.
        with patch("aioquic.asyncio.connect") as mock_connect:
            with pytest.raises(InsecureTransportError, match="unverified QUIC TLS"):
                asyncio.run(proc._async_dial(("k",), idle_timeout=60.0))
            mock_connect.assert_not_called()

        # Even if a connection was opened unverified before ZAKURO_AUTH was set,
        # _Client.request refuses to transmit the JWT over unverified remote TLS.
        proto, fake_quic = _make_client_proto(host="worker.example.com", tls_verified=False)
        with pytest.raises(InsecureTransportError, match="unverified QUIC TLS"):
            asyncio.run(proto.request(quic_mod.OP_EXECUTE, b"body", token=b"jwt-secret"))
        assert fake_quic.sent == []

    def test_remote_verified_tls_permits_jwt(self) -> None:
        async def scenario() -> None:
            proto, fake_quic = _make_client_proto(host="worker.example.com", tls_verified=True)
            task = asyncio.create_task(
                proto.request(quic_mod.OP_EXECUTE, b"body", token=b"jwt-secret")
            )
            await asyncio.sleep(0)
            assert len(fake_quic.sent) == 1
            sid, frame, end = fake_quic.sent[0]
            assert end is True
            assert frame[0] == (quic_mod.OP_EXECUTE | AUTH_FLAG)
            reply = bytes([quic_mod.STAT_OK]) + (2).to_bytes(4, "big") + b"ok"
            proto.quic_event_received(
                StreamDataReceived(stream_id=sid, data=reply, end_stream=True)
            )
            assert await task == (quic_mod.STAT_OK, b"ok")

        asyncio.run(scenario())

    def test_pool_key_separates_verified_and_unverified_tls(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def scenario() -> None:
            monkeypatch.delenv("ZAKURO_CLIENT_CERT_DIR", raising=False)
            k_req = quic_mod._pool_key("worker.example.com", 4433, verify_mode=ssl.CERT_REQUIRED)
            k_none = quic_mod._pool_key("worker.example.com", 4433, verify_mode=ssl.CERT_NONE)
            assert k_req != k_none

        asyncio.run(scenario())

    @pytest.mark.skipif(not _udp_loopback_ok(), reason="cannot bind loopback UDP")
    def test_self_signed_server_rejected_when_cert_required(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A real QUIC handshake with verify_tls=True fails closed on self-signed server cert."""
        monkeypatch.delenv("ZAKURO_CERT_DIR", raising=False)
        monkeypatch.delenv("ZAKURO_CLIENT_CERT_DIR", raising=False)
        monkeypatch.delenv("ZAKURO_QUIC_CA_FILE", raising=False)

        async def scenario() -> None:
            port = _free_port(socket.SOCK_DGRAM)
            ready = asyncio.Event()
            with ThreadPoolExecutor(max_workers=1) as ex:
                server_task = asyncio.create_task(
                    quic_server._run_server("127.0.0.1", port, ex, ready)
                )
                await asyncio.wait_for(ready.wait(), 10)
                try:
                    compute = Compute(
                        uri=f"quic://127.0.0.1:{port}",
                        verify=False,
                        processor_options={"verify_tls": True},
                    )
                    proc = QuicProcessor(ProcessorConfig("quic", "127.0.0.1", port), compute)
                    with pytest.raises((ConnectionError, OSError, asyncio.TimeoutError)):
                        await asyncio.wait_for(proc._async_connect(), timeout=5)
                finally:
                    server_task.cancel()
                    await asyncio.gather(server_task, return_exceptions=True)

        asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 1B. Truncated end_stream & 4 GiB response OOM guard
# --------------------------------------------------------------------------- #


class TestQuicClientFramingSafety:
    @pytest.mark.parametrize(
        "chunks",
        [
            [b""],  # empty FIN
            [b"\x00\x00\x01"],  # truncated header + FIN
            [bytes([0]) + (100).to_bytes(4, "big") + b"short"],  # truncated body + FIN
            [bytes([0]) + (10).to_bytes(4, "big"), b"1234"],  # split truncated body + FIN
        ],
    )
    def test_truncated_end_stream_fails_immediately_instead_of_hanging(
        self, chunks: list[bytes]
    ) -> None:
        async def scenario() -> None:
            proto, _ = _make_client_proto()
            task = asyncio.create_task(proto.request(quic_mod.OP_EXECUTE, b"payload"))
            await asyncio.sleep(0)
            sid = next(iter(proto._pending))
            for i, chunk in enumerate(chunks):
                proto.quic_event_received(
                    StreamDataReceived(stream_id=sid, data=chunk, end_stream=(i == len(chunks) - 1))
                )
            with pytest.raises(QuicPostSendError, match="Truncated QUIC response stream"):
                await asyncio.wait_for(task, timeout=0.5)
            assert proto._pending == {}
            assert proto._bufs == {}

        asyncio.run(scenario())

    def test_oversized_4gib_response_header_rejected_before_buffering(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ZAKURO_MAX_PAYLOAD_BYTES", "1024")

        async def scenario() -> None:
            proto, fake_quic = _make_client_proto()
            task = asyncio.create_task(proto.request(quic_mod.OP_EXECUTE, b"payload"))
            await asyncio.sleep(0)
            sid = next(iter(proto._pending))

            # 4 GiB declared length + extra data split across chunks.
            header_4gib = bytes([quic_mod.STAT_OK]) + struct.pack(">I", 0xFFFFFFFF)
            proto.quic_event_received(
                StreamDataReceived(stream_id=sid, data=header_4gib[:2], end_stream=False)
            )
            assert sid in proto._pending
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=sid,
                    data=header_4gib[2:] + b"A" * 4096,
                    end_stream=False,
                )
            )
            with pytest.raises(QuicPostSendError, match="exceeds cap 1024"):
                await asyncio.wait_for(task, timeout=0.5)
            assert proto._pending == {}
            assert proto._bufs == {}
            assert (sid, 0) in fake_quic.stopped

        asyncio.run(scenario())


# --------------------------------------------------------------------------- #
# 1C. ZAK-0014 non-idempotent post-send retry prevention
# --------------------------------------------------------------------------- #


class TestQuicPostSendNoRetry:
    @pytest.mark.parametrize(
        "failure_mode", ["terminated", "reset", "connection_lost", "truncated"]
    )
    def test_post_send_failure_raises_post_send_error_and_never_retries(
        self, failure_mode: str
    ) -> None:
        async def scenario() -> None:
            proto, fake_quic = _make_client_proto()
            task = asyncio.create_task(proto.request(quic_mod.OP_EXECUTE, b"non-idempotent"))
            await asyncio.sleep(0)
            assert len(fake_quic.sent) == 1
            sid = fake_quic.sent[0][0]
            if failure_mode == "terminated":
                proto.quic_event_received(
                    ConnectionTerminated(error_code=0, frame_type=None, reason_phrase="drop")
                )
            elif failure_mode == "reset":
                proto.quic_event_received(StreamReset(error_code=1, stream_id=sid))
            elif failure_mode == "connection_lost":
                proto.connection_lost(OSError("udp gone"))
            else:
                proto.quic_event_received(
                    StreamDataReceived(stream_id=sid, data=b"\x00\x00", end_stream=True)
                )
            with pytest.raises(QuicPostSendError):
                await task

        asyncio.run(scenario())

    def test_request_execute_never_retries_post_send_error_but_retries_pre_send(self) -> None:
        proc = QuicProcessor(
            ProcessorConfig("quic", "127.0.0.1", 4455),
            Compute(uri="quic://127.0.0.1:4455", verify=False),
        )
        proc._connected = True
        proc._protocol = MagicMock()
        reconnect_calls: list[int] = []

        with (
            patch(
                "zakuro.processors.quic._run_sync",
                side_effect=QuicPostSendError("QUIC stream reset"),
            ),
            patch.object(proc, "_reconnect", side_effect=lambda: reconnect_calls.append(1) or True),
            pytest.raises(QuicPostSendError),
        ):
            proc._request_execute(b"non-idempotent")
        assert reconnect_calls == []

        # Pre-send failure (connection already closed before transmit) DOES retry once.
        proto, fake_quic = _make_client_proto()
        proto._zk_closed = True
        with pytest.raises(ConnectionError) as exc_info:
            asyncio.run(proto.request(quic_mod.OP_EXECUTE, b"payload"))
        assert not isinstance(exc_info.value, QuicPostSendError)
        assert fake_quic.sent == []

        # Failure inside send_stream_data before transmit completes is also pre-send.
        proto2, _ = _make_client_proto(fail_on_send=OSError("send failed before wire"))
        with pytest.raises(OSError) as exc_info2:
            asyncio.run(proto2.request(quic_mod.OP_EXECUTE, b"payload"))
        assert not isinstance(exc_info2.value, QuicPostSendError)


# --------------------------------------------------------------------------- #
# 1D. Missing GPU guard in QuicProcessor.connect()
# --------------------------------------------------------------------------- #


class TestQuicGpuGuard:
    def test_gpu_compute_refused_on_cpu_quic_worker_and_disconnected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gpu_guard.clear_gpu_info_cache()
        cfg = ProcessorConfig("quic", "127.0.0.1", 4460)
        compute = Compute(uri="quic://127.0.0.1:4460", gpus=1, verify=False)
        proc = QuicProcessor(cfg, compute)

        async def fake_async_connect(*args: Any, **kwargs: Any) -> None:
            proc._protocol = MagicMock()

        monkeypatch.setattr(proc, "_async_connect", fake_async_connect)
        monkeypatch.setattr(quic_mod, "_run_sync", lambda coro, timeout=None: asyncio.run(coro))
        monkeypatch.setattr(proc, "info", lambda: {"resources": {"gpus_total": 0}})

        try:
            with pytest.raises(RuntimeError, match="asks for 1 GPU.*reports 0"):
                proc.connect()
            assert proc.is_connected is False
        finally:
            _gpu_guard.clear_gpu_info_cache()

    def test_gpu_capability_check_caches_and_reprobes_on_higher_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gpu_guard.clear_gpu_info_cache()
        now = [1000.0]
        monkeypatch.setattr(_gpu_guard.time, "monotonic", lambda: now[0])
        info_calls = {"n": 0}
        reported_gpus = {"n": 2}

        async def fake_async_connect(self: QuicProcessor, *args: Any, **kwargs: Any) -> None:
            self._protocol = MagicMock()

        def fake_info(self: QuicProcessor) -> dict[str, Any]:
            info_calls["n"] += 1
            return {"resources": {"gpus_total": reported_gpus["n"]}}

        monkeypatch.setattr(QuicProcessor, "_async_connect", fake_async_connect)
        monkeypatch.setattr(quic_mod, "_run_sync", lambda coro, timeout=None: asyncio.run(coro))
        monkeypatch.setattr(QuicProcessor, "info", fake_info)

        cfg = ProcessorConfig("quic", "127.0.0.1", 4461)
        c1 = Compute(uri="quic://127.0.0.1:4461", gpus=1, verify=False)
        try:
            for _ in range(5):
                p = QuicProcessor(cfg, c1)
                p.connect()
                assert p.is_connected is True
                p.disconnect()
            assert info_calls["n"] == 1

            # Requesting 4 GPUs re-probes and fails closed.
            c4 = Compute(uri="quic://127.0.0.1:4461", gpus=4, verify=False)
            with pytest.raises(RuntimeError, match="asks for 4 GPU"):
                QuicProcessor(cfg, c4).connect()
            assert info_calls["n"] == 2

            # Past TTL -> re-probes.
            now[0] += _gpu_guard._GPU_INFO_CACHE_TTL_SECONDS + 1.0
            p = QuicProcessor(cfg, c1)
            p.connect()
            p.disconnect()
            assert info_calls["n"] == 3

            # CPU-only Compute never probes OP_INFO on connect.
            c0 = Compute(uri="quic://127.0.0.1:4461", gpus=0, verify=False)
            p0 = QuicProcessor(cfg, c0)
            p0.connect()
            p0.disconnect()
            assert info_calls["n"] == 3
        finally:
            _gpu_guard.clear_gpu_info_cache()


# --------------------------------------------------------------------------- #
# 2. Pre-auth aggregate multi-stream memory DoS & /info parity
# --------------------------------------------------------------------------- #


class TestQuicServerDosAndInfoParity:
    def test_oversized_declared_length_rejected_before_buffering(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ZAKURO_AUTH_REQUIRED", raising=False)
        monkeypatch.setenv("ZAKURO_MAX_PAYLOAD_BYTES", "128")
        with ThreadPoolExecutor(max_workers=1) as pool:
            proto, fake_quic = _make_server_proto(pool)
            header = bytes([quic_server.OP_EXECUTE]) + struct.pack(">I", 0xFFFFFFFF)
            proto.quic_event_received(
                StreamDataReceived(stream_id=4, data=header + b"Z" * 10_000, end_stream=False)
            )
            assert 4 not in proto._streams
            assert len(fake_quic.sent) == 1
            sid, frame, end = fake_quic.sent[0]
            assert sid == 4 and end is True
            assert frame[0] == quic_server.STAT_PROTOCOL_ERROR
            assert (4, 0) in fake_quic.stopped

    def test_aggregate_multi_stream_buffer_cap_blocks_memory_amplification(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ZAKURO_AUTH_REQUIRED", raising=False)
        monkeypatch.setenv("ZAKURO_MAX_PAYLOAD_BYTES", "200")
        monkeypatch.setenv("ZAKURO_QUIC_MAX_CONN_BYTES", "250")

        with ThreadPoolExecutor(max_workers=1) as pool:
            proto, fake_quic = _make_server_proto(pool)
            # Each stream declares 150 bytes (under per-stream cap of 200) and sends 100 bytes.
            hdr = bytes([quic_server.OP_EXECUTE]) + struct.pack(">I", 150)
            proto.quic_event_received(
                StreamDataReceived(stream_id=4, data=hdr + b"a" * 100, end_stream=False)
            )
            proto.quic_event_received(
                StreamDataReceived(stream_id=8, data=hdr + b"b" * 100, end_stream=False)
            )
            assert sum(len(s.buf) for s in proto._streams.values()) == 210

            # Stream 12 tries to push aggregate over 250 bytes -> rejected & freed immediately.
            proto.quic_event_received(
                StreamDataReceived(stream_id=12, data=hdr + b"c" * 100, end_stream=False)
            )
            assert 12 not in proto._streams
            assert sum(len(s.buf) for s in proto._streams.values()) <= 250
            assert len(fake_quic.sent) == 1
            sid, frame, end = fake_quic.sent[0]
            assert sid == 12 and end is True
            assert frame[0] == quic_server.STAT_PROTOCOL_ERROR
            assert b"connection buffer limit" in frame[5:]

    def test_max_open_concurrent_streams_cap(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZAKURO_AUTH_REQUIRED", raising=False)
        monkeypatch.setenv("ZAKURO_QUIC_MAX_OPEN_STREAMS", "3")

        with ThreadPoolExecutor(max_workers=1) as pool:
            proto, fake_quic = _make_server_proto(pool)
            for sid in (0, 4, 8):
                proto.quic_event_received(
                    StreamDataReceived(stream_id=sid, data=b"\x01\x00", end_stream=False)
                )
            assert len(proto._streams) == 3

            # 4th concurrent open stream is rejected without allocating a buffer.
            proto.quic_event_received(
                StreamDataReceived(stream_id=12, data=b"\x01\x00", end_stream=False)
            )
            assert 12 not in proto._streams
            assert len(proto._streams) == 3
            assert len(fake_quic.sent) == 1
            assert fake_quic.sent[0][0] == 12
            assert fake_quic.sent[0][1][0] == quic_server.STAT_PROTOCOL_ERROR

    def test_preauth_rejects_missing_or_invalid_jwt_before_buffering_payload(
        self, auth_env: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ZAKURO_MAX_PAYLOAD_BYTES", "1048576")
        monkeypatch.setenv("ZAKURO_QUIC_MAX_PREAUTH_BYTES", "1024")

        with ThreadPoolExecutor(max_workers=1) as pool:
            proto, fake_quic = _make_server_proto(pool)

            # 1) Missing AUTH_FLAG: rejected on 5-byte header alone (0 payload bytes buffered).
            no_auth_hdr = bytes([quic_server.OP_EXECUTE]) + struct.pack(">I", 500_000)
            proto.quic_event_received(
                StreamDataReceived(stream_id=4, data=no_auth_hdr + b"X" * 4096, end_stream=False)
            )
            assert 4 not in proto._streams
            assert fake_quic.sent[-1][0] == 4
            assert fake_quic.sent[-1][1][0] == STAT_UNAUTHORIZED

            # 2) Bad JWT with AUTH_FLAG: rejected as soon as token bytes arrive, before 500 KB body.
            bad_prefix = pack_token("invalid.jwt.token", b"")
            bad_hdr = bytes([quic_server.OP_EXECUTE | AUTH_FLAG]) + struct.pack(
                ">I", len(bad_prefix) + 500_000
            )
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=8, data=bad_hdr + bad_prefix + b"Y" * 4096, end_stream=False
                )
            )
            assert 8 not in proto._streams
            assert fake_quic.sent[-1][0] == 8
            assert fake_quic.sent[-1][1][0] == STAT_UNAUTHORIZED

            # 3) Multi-stream pre-auth trickle capped strictly at ZAKURO_QUIC_MAX_PREAUTH_BYTES.
            # Each stream sends a 400-byte incomplete token header -> 3rd stream crosses 1024 B.
            trickle_hdr = bytes([quic_server.OP_EXECUTE | AUTH_FLAG]) + struct.pack(">I", 900)
            trickle_tok_hdr = struct.pack(">H", 800) + b"t" * 400
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=12, data=trickle_hdr + trickle_tok_hdr, end_stream=False
                )
            )
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=16, data=trickle_hdr + trickle_tok_hdr, end_stream=False
                )
            )
            proto.quic_event_received(
                StreamDataReceived(
                    stream_id=20, data=trickle_hdr + trickle_tok_hdr, end_stream=False
                )
            )
            assert 20 not in proto._streams
            assert sum(len(s.buf) for s in proto._streams.values()) <= 1024
            assert fake_quic.sent[-1][0] == 20
            assert fake_quic.sent[-1][1][0] == quic_server.STAT_PROTOCOL_ERROR

    def test_authenticated_stream_exceeds_preauth_cap_and_executes(
        self, auth_env: bytes, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A valid JWT authenticates early so payloads > ZAKURO_QUIC_MAX_PREAUTH_BYTES succeed."""
        monkeypatch.setenv("ZAKURO_MAX_PAYLOAD_BYTES", "1048576")
        monkeypatch.setenv("ZAKURO_QUIC_MAX_PREAUTH_BYTES", "1024")
        tok = issue_token(auth_env, scopes=["exec:fn"])

        async def scenario() -> None:
            with ThreadPoolExecutor(max_workers=1) as pool:
                proto, fake_quic = _make_server_proto(pool)
                blob = b"x" * 4096
                inner = cloudpickle.dumps({"func": len, "args": (blob,), "kwargs": {}})
                body = pack_token(tok, inner)
                assert len(body) > 1024
                frame = (
                    bytes([quic_server.OP_EXECUTE | AUTH_FLAG])
                    + struct.pack(">I", len(body))
                    + body
                )
                proto.quic_event_received(
                    StreamDataReceived(stream_id=4, data=frame, end_stream=True)
                )
                await asyncio.gather(*list(proto._tasks))
                assert len(fake_quic.sent) == 1
                sid, reply, end = fake_quic.sent[0]
                assert sid == 4 and end is True
                assert reply[0] == quic_server.STAT_OK
                reply_len = int.from_bytes(reply[1:5], "big")
                assert cloudpickle.loads(reply[5 : 5 + reply_len]) == 4096

        asyncio.run(scenario())

    def test_quic_info_payload_includes_pricing_and_stripped_tags(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ZAKURO_PRICE_PER_HOUR", "2.5")
        monkeypatch.setenv("ZAKURO_MIN_CHARGE", "0.25")
        monkeypatch.setenv("ZAKURO_WORKER_TAGS", " eu , spot , , gpu ")
        payload = json.loads(quic_server._info_payload(gpus=(0, None, None)).decode())
        assert payload["pricing"] == {"price_per_hour": 2.5, "min_charge": 0.25}
        assert payload["tags"] == ["eu", "spot", "gpu"]

        monkeypatch.setenv("ZAKURO_WORKER_TAGS", "   ,  ")
        payload_empty = json.loads(quic_server._info_payload(gpus=(0, None, None)).decode())
        assert payload_empty["tags"] == []
