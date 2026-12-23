"""Hardening tests for QuicProcessor pooling, timeouts, retries, and QUIC worker info."""

from __future__ import annotations

import asyncio
import json
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from zakuro.auth.frame import STAT_UNAUTHORIZED
from zakuro.compute import Compute
from zakuro.processors import quic as quic_mod
from zakuro.processors.base import ProcessorConfig
from zakuro.processors.quic import QuicProcessor


class TestQuicProcessorHardening:
    def test_idle_timeout_default_and_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ZAKURO_QUIC_IDLE_TIMEOUT_S", raising=False)
        assert quic_mod._DEFAULT_IDLE_TIMEOUT_S == 60.0
        assert quic_mod._idle_timeout_s() == 60.0

        monkeypatch.setenv("ZAKURO_QUIC_IDLE_TIMEOUT_S", "12.5")
        assert quic_mod._idle_timeout_s() == 12.5

    def test_reconnect_uses_configured_idle_timeout_not_handshake_timeout(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ZAKURO_QUIC_IDLE_TIMEOUT_S", "45.0")
        proc = QuicProcessor(
            ProcessorConfig("quic", "127.0.0.1", 4433), Compute(host="127.0.0.1", verify=False)
        )
        seen: dict[str, float] = {}

        async def fake_async_connect(*, force_new=False, stale_protocol=None, idle_timeout=None):
            seen["idle_timeout"] = (
                quic_mod._idle_timeout_s() if idle_timeout is None else idle_timeout
            )

        monkeypatch.setattr(proc, "_async_connect", fake_async_connect)

        def fake_run_sync(coro, timeout=None):
            seen["run_timeout"] = float(timeout or 0.0)
            asyncio.run(coro)

        monkeypatch.setattr(quic_mod, "_run_sync", fake_run_sync)
        assert proc._reconnect() is True
        assert seen["idle_timeout"] == 45.0
        assert seen["run_timeout"] == quic_mod._RECONNECT_HANDSHAKE_TIMEOUT_S + 1.0

    @pytest.mark.parametrize("exc", [RuntimeError("boom"), TimeoutError("slow")])
    def test_request_execute_never_retries_runtime_or_timeout_error(
        self, exc: BaseException
    ) -> None:
        proc = QuicProcessor(
            ProcessorConfig("quic", "127.0.0.1", 4455),
            Compute(uri="quic://127.0.0.1:4455", verify=False),
        )
        proc._connected = True
        proc._protocol = MagicMock()
        reconnect_calls: list[int] = []

        def fail_sync(_coro, timeout=None):
            raise exc

        with (
            patch("zakuro.processors.quic._run_sync", side_effect=fail_sync),
            patch.object(proc, "_reconnect", side_effect=lambda: reconnect_calls.append(1) or True),
            pytest.raises(type(exc)),
        ):
            proc._request_execute(b"payload")
        assert reconnect_calls == []

    def test_execute_surfaces_stat_unauthorized_clearly(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        proc = QuicProcessor.__new__(QuicProcessor)
        monkeypatch.setattr(proc, "_request_execute", lambda _p: (STAT_UNAUTHORIZED, b""))
        with pytest.raises(RuntimeError, match="unauthorized"):
            proc.execute(b"fn", (), {})

    def test_async_close_all_keeps_in_use_locks_and_dial_closes_displaced(self) -> None:
        quic_mod.close_all()

        async def scenario() -> None:
            loop_id = id(asyncio.get_running_loop())
            busy_key = (0, loop_id, "h1", 4433, None)
            idle_key = (0, loop_id, "h2", 4433, None)

            closed_cms: list[str] = []

            class _FakeCm:
                def __init__(self, tag: str) -> None:
                    self.tag = tag

                async def __aexit__(self, *_a) -> None:
                    closed_cms.append(self.tag)

            busy_lock = asyncio.Lock()
            await busy_lock.acquire()
            idle_lock = asyncio.Lock()
            quic_mod._connect_locks[busy_key] = busy_lock
            quic_mod._connect_locks[idle_key] = idle_lock
            quic_mod._pool[busy_key] = (_FakeCm("busy"), object())
            quic_mod._pool[idle_key] = (_FakeCm("idle"), object())

            await quic_mod._async_close_all()
            assert busy_key in quic_mod._connect_locks
            assert idle_key not in quic_mod._connect_locks
            assert set(closed_cms) == {"busy", "idle"}
            busy_lock.release()
            quic_mod._connect_locks.pop(busy_key, None)

            # Displaced entry in _async_dial must be exited cleanly.
            aioquic = pytest.importorskip("aioquic")
            assert aioquic is not None
            old_cm = _FakeCm("old")
            old_proto = object()
            key = (0, loop_id, "127.0.0.1", 4433, None)
            quic_mod._pool[key] = (old_cm, old_proto)

            class _NewProto:
                _on_close = None

            new_proto = _NewProto()

            class _ConnectCm:
                async def __aenter__(self):
                    return new_proto

                async def __aexit__(self, *_a) -> None:
                    closed_cms.append("new")

            proc = QuicProcessor(
                ProcessorConfig("quic", "127.0.0.1", 4433),
                Compute(host="127.0.0.1", verify=False),
            )
            with patch("aioquic.asyncio.connect", return_value=_ConnectCm()):
                _cm, _p = await proc._async_dial(key, idle_timeout=60.0)
            assert "old" in closed_cms
            quic_mod._pool.pop(key, None)

        asyncio.run(scenario())
        quic_mod.close_all()


def test_quic_worker_info_and_stat_chunk_ack_parity(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("aioquic")
    import platform

    from zakuro.worker import quic_server

    assert quic_server.STAT_CHUNK_ACK != STAT_UNAUTHORIZED

    class _Completed:
        returncode = 0
        stdout = "NVIDIA L40S, 46068\n"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: _Completed())
    payload = json.loads(quic_server._info_payload().decode())
    assert payload["python_version"] == platform.python_version()
    assert payload["python_implementation"] == platform.python_implementation()
    assert payload["resources"]["gpus_total"] == 1
    assert payload["resources"]["gpus_available"] == 1
    assert payload["hardware"]["gpu_model"] == "NVIDIA L40S"
    assert payload["hardware"]["gpu_vram_gb"] == 44


def test_quic_client_request_cleans_pending_and_bufs_on_timeout_and_fail_all() -> None:
    aioquic = pytest.importorskip("aioquic")
    assert aioquic is not None
    from aioquic.quic.events import StreamDataReceived

    async def scenario() -> None:
        cls = quic_mod._client_protocol_class()
        proto = cls.__new__(cls)
        proto._pending = {}
        proto._bufs = {}
        proto._token = b""
        proto._zk_closed = False
        proto._on_close = None

        class _FakeQuic:
            def __init__(self) -> None:
                self._next = 0

            def get_next_available_stream_id(self, is_unidirectional: bool = False) -> int:
                sid = self._next
                self._next += 4
                return sid

            def send_stream_data(
                self, stream_id: int, data: bytes, end_stream: bool = False
            ) -> None:
                return None

        proto._quic = _FakeQuic()
        proto.transmit = lambda: None

        # Timeout cancels request() -> finally cleans up both _pending and _bufs.
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(proto.request(quic_mod.OP_EXECUTE, b"hello"), timeout=0.02)
        assert proto._pending == {}
        assert proto._bufs == {}

        # Late StreamDataReceived for a cancelled/unknown stream does not leak into _bufs.
        proto.quic_event_received(
            StreamDataReceived(stream_id=0, data=b"\x00\x00\x00", end_stream=False)
        )
        assert proto._bufs == {}

        # _fail_all clears partial receive buffers as well as pending futures.
        fut = asyncio.get_running_loop().create_future()
        proto._pending[4] = fut
        proto._bufs[4] = bytearray(b"partial-frame")
        proto._fail_all("connection dropped")
        assert proto._pending == {}
        assert proto._bufs == {}
        assert fut.done() and isinstance(fut.exception(), ConnectionError)

    asyncio.run(scenario())


def test_quic_processor_v2_retry_wraps_with_fresh_nonce(monkeypatch: pytest.MonkeyPatch) -> None:
    import cloudpickle

    from zakuro.wire import decode_envelope_v2
    from zakuro.worker import envelope

    monkeypatch.setenv("ZAKURO_WIRE", "v2")
    monkeypatch.setenv("ZAKURO_HMAC_KEY", "77" * 32)
    monkeypatch.setenv("ZAKURO_TENANT_ID", "tenant-retry")
    envelope._replay_cache.clear()

    proc = QuicProcessor(
        ProcessorConfig("quic", "127.0.0.1", 4455),
        Compute(uri="quic://127.0.0.1:4455", verify=False),
    )
    proc._connected = True

    seen_payloads: list[bytes] = []

    class _FakeProto:
        async def request(self, _op: int, payload: bytes, *, token: bytes | None = None):
            seen_payloads.append(payload)
            if len(seen_payloads) == 1:
                raise ConnectionError("dropped")
            return (0, cloudpickle.dumps("ok"))

    proc._protocol = _FakeProto()

    def fake_run_sync(coro, timeout=None):
        return asyncio.run(coro)

    with (
        patch("zakuro.processors.quic._run_sync", side_effect=fake_run_sync),
        patch.object(proc, "_reconnect", return_value=True),
    ):
        status, body = proc._request_execute(b"raw-call-bytes")

    assert status == 0 and cloudpickle.loads(body) == "ok"
    assert len(seen_payloads) == 2
    env1 = decode_envelope_v2(seen_payloads[0])
    env2 = decode_envelope_v2(seen_payloads[1])
    assert env1.job_id != env2.job_id
    # Both wrapped payloads pass replay-protected unwrap_payload cleanly.
    assert envelope.unwrap_payload(seen_payloads[0])[0] == b"raw-call-bytes"
    assert envelope.unwrap_payload(seen_payloads[1])[0] == b"raw-call-bytes"


def test_quic_server_cleans_streams_reassembler_cancels_tasks_and_handles_bad_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("aioquic")
    from aioquic.quic.events import ConnectionTerminated, StreamDataReceived, StreamReset

    from zakuro.wire import WIRE_VERSION_V2, ChunkFrame, encode_chunk_frame
    from zakuro.worker import quic_server
    from zakuro.worker.pool import JobPool

    # Malformed ZAKURO_MAX_PAYLOAD_BYTES falls back to default cleanly (no StartupConfigError).
    monkeypatch.setenv("ZAKURO_MAX_PAYLOAD_BYTES", "not-an-int")
    sb = quic_server._StreamBuffer()
    header = bytes([quic_server.OP_HEALTH]) + (4).to_bytes(4, "big")
    assert sb.feed(header[:3]) is None
    assert sb.feed(header[3:] + b"ping") == (quic_server.OP_HEALTH, b"ping")
    assert sb.offset == 0 and len(sb.buf) == 0

    async def scenario() -> None:
        pool = JobPool(max_workers=2)
        sent: list[tuple[int, bytes]] = []
        started = asyncio.Event()
        release = asyncio.Event()

        class _FakeQuic:
            def send_stream_data(
                self, stream_id: int, data: bytes, end_stream: bool = False
            ) -> None:
                sent.append((stream_id, data))

        proto = quic_server.WorkerQuicProtocol.__new__(quic_server.WorkerQuicProtocol)
        proto._quic = _FakeQuic()
        proto.transmit = lambda: None
        proto._executor = pool
        proto._streams = {}
        proto._tasks = set()
        proto._reset_streams = set()
        proto._zk_closed = False
        from zakuro.wire.streaming import ChunkReassembler

        proto._reassembler = ChunkReassembler()

        # Partial stream + partial chunk reassembly state + in-flight task.
        proto.quic_event_received(
            StreamDataReceived(stream_id=4, data=b"\x01\x00", end_stream=False)
        )
        assert 4 in proto._streams
        # App chunk stream_id=4 collides numerically with QUIC transport stream_id=4.
        proto._reassembler.feed(
            ChunkFrame(version=WIRE_VERSION_V2, stream_id=4, seq=0, last=False, bytes_=b"part0")
        )
        assert proto._reassembler.active_streams == 1

        # StreamReset on a merely-buffered (non-task) QUIC stream cleans up _streams,
        # does NOT leak into _reset_streams, and does NOT collide with unrelated
        # app chunk stream_id=4.
        proto.quic_event_received(StreamReset(error_code=0, stream_id=4))
        assert 4 not in proto._streams
        assert 4 not in proto._reset_streams
        assert proto._reassembler.active_streams == 1

        # StreamReset on an active QUIC stream associated with chunk stream 88
        # marks the QUIC stream reset AND drops only its mapped chunk stream 88.
        proto._reassembler.feed(
            ChunkFrame(version=WIRE_VERSION_V2, stream_id=88, seq=0, last=False, bytes_=b"c88")
        )
        proto._active_req_set().add(12)
        proto._chunk_stream_map()[12] = {88}
        proto.quic_event_received(StreamReset(error_code=0, stream_id=12))
        assert 12 in proto._reset_streams
        assert proto._reassembler.active_streams == 1  # stream 4 intact, stream 88 dropped
        proto._active_req_set().discard(12)
        proto._reset_streams.discard(12)

        # Spawn a tracked task via ConnectionTerminated cleanup check.
        async def slow_handler() -> None:
            started.set()
            await release.wait()

        t = asyncio.create_task(slow_handler())
        proto._tasks.add(t)
        t.add_done_callback(proto._tasks.discard)
        await started.wait()

        proto.quic_event_received(
            ConnectionTerminated(error_code=0, frame_type=None, reason_phrase="bye")
        )
        await asyncio.gather(t, return_exceptions=True)
        assert t.cancelled()
        assert proto._streams == {}
        assert proto._reassembler.active_streams == 0
        assert proto._tasks == set()
        assert sent == []

        # Also verify JobPool works end-to-end with _handle_chunk on a fresh protocol.
        proto2 = quic_server.WorkerQuicProtocol.__new__(quic_server.WorkerQuicProtocol)
        proto2._executor = pool
        proto2._reassembler = ChunkReassembler()
        import cloudpickle

        payload = cloudpickle.dumps({"func": lambda x: x + 1, "args": (41,)})
        frame = encode_chunk_frame(
            ChunkFrame(version=WIRE_VERSION_V2, stream_id=1, seq=0, last=True, bytes_=payload)
        )
        status, body = await proto2._handle_chunk(frame)
        assert status == quic_server.STAT_OK
        assert cloudpickle.loads(body) == 42
        pool.shutdown(wait=True)

    asyncio.run(scenario())


def test_quic_ensure_certificate_writes_both_files_0600_atomically(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    pytest.importorskip("aioquic")
    import stat

    from zakuro.worker import quic_server

    cert_dir = tmp_path / "certs"
    cert_path = cert_dir / "quic_worker_cert.pem"
    key_path = cert_dir / "quic_worker_key.pem"
    monkeypatch.setattr(quic_server, "_CERT_DIR", cert_dir)
    monkeypatch.setattr(quic_server, "_CERT_PATH", cert_path)
    monkeypatch.setattr(quic_server, "_KEY_PATH", key_path)

    got_cert, got_key = quic_server._ensure_certificate()
    assert got_cert == cert_path and got_key == key_path
    assert cert_path.is_file() and key_path.is_file()
    for path in (key_path, cert_path):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    # No leftover temporary files.
    assert sorted(p.name for p in cert_dir.iterdir()) == [
        "quic_worker_cert.pem",
        "quic_worker_key.pem",
    ]


def test_quic_execute_payload_unpicklable_result_returns_user_error() -> None:
    pytest.importorskip("aioquic")
    import threading

    import cloudpickle

    from zakuro.worker import quic_server

    def _returns_lock() -> object:
        return threading.Lock()

    payload = cloudpickle.dumps({"func": _returns_lock, "args": (), "kwargs": {}})
    status, body = quic_server._execute_payload(payload)
    assert status == quic_server.STAT_USER_ERROR
    err = cloudpickle.loads(body)
    assert isinstance(err, Exception)


def test_quic_ensure_loop_concurrent_cold_start_creates_single_running_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Concurrent _ensure_loop() calls from a cold state share one running loop without racing."""
    import concurrent.futures
    import threading

    # Save existing background loop state so we can restore cleanly after test.
    saved_loop = quic_mod._loop
    saved_thread = quic_mod._loop_thread
    created: list[asyncio.AbstractEventLoop] = []
    orig_new_event_loop = asyncio.new_event_loop

    def tracking_new_event_loop() -> asyncio.AbstractEventLoop:
        loop = orig_new_event_loop()
        created.append(loop)
        return loop

    monkeypatch.setattr(asyncio, "new_event_loop", tracking_new_event_loop)
    with quic_mod._loop_lock:
        quic_mod._loop = None
        quic_mod._loop_thread = None

    try:
        n_threads = 16
        barrier = threading.Barrier(n_threads)

        def worker(i: int) -> tuple[asyncio.AbstractEventLoop, bool, int]:
            barrier.wait(timeout=5.0)
            loop = quic_mod._ensure_loop()
            running = loop.is_running()

            async def echo(v: int) -> int:
                return v * 2

            res = quic_mod._run_sync(echo(i), timeout=5.0)
            return loop, running, res

        with concurrent.futures.ThreadPoolExecutor(max_workers=n_threads) as pool:
            outcomes = list(pool.map(worker, range(n_threads)))

        loops = [o[0] for o in outcomes]
        assert len(created) == 1
        assert len({id(lp) for lp in loops}) == 1
        assert all(o[1] is True for o in outcomes)
        assert [o[2] for o in outcomes] == [i * 2 for i in range(n_threads)]
    finally:
        # Stop the test-created loop cleanly and restore original global state.
        for lp in created:
            if lp.is_running():
                lp.call_soon_threadsafe(lp.stop)
        if quic_mod._loop_thread is not None and quic_mod._loop_thread is not saved_thread:
            quic_mod._loop_thread.join(timeout=2.0)
        for lp in created:
            if not lp.is_closed():
                lp.close()
        with quic_mod._loop_lock:
            quic_mod._loop = saved_loop
            quic_mod._loop_thread = saved_thread


def test_quic_run_sync_cancels_future_and_coroutine_on_timeout() -> None:
    """Timing out in _run_sync() cancels the background coroutine instead of leaking it."""
    import concurrent.futures
    import threading

    cancelled = threading.Event()
    started = threading.Event()

    async def hang_forever() -> None:
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    with pytest.raises((TimeoutError, concurrent.futures.TimeoutError)):
        quic_mod._run_sync(hang_forever(), timeout=0.05)

    assert started.is_set()
    assert cancelled.wait(timeout=2.0), "timed-out coroutine was not cancelled"
