"""One HTTP client per thread per broker (Wave 0, task 1).

Every SDK call used to build a fresh ``httpx.Client`` and close it again, so
each call paid for a new TCP connection to the broker. These tests pin the
reuse, and the two cases where reuse must not happen: another thread, and a
forked child process.
"""

from __future__ import annotations

import contextlib
import http.server
import os
import socket
import threading
from typing import Any

import cloudpickle
import httpx
import pytest

from zakuro.processors import _http_pool


@pytest.fixture(autouse=True)
def _fresh_pool():
    _http_pool.close_all()
    yield
    _http_pool.close_all()


def _client(headers: dict[str, str] | None = None, url: str = "http://127.0.0.1:9") -> httpx.Client:
    return _http_pool.shared_client(
        url, headers or {"Authorization": "Bearer k"}, None, httpx.Timeout(5.0)
    )


def test_same_thread_same_key_reuses_the_client():
    assert _client() is _client()


def test_other_headers_get_another_client():
    assert _client({"Authorization": "Bearer a"}) is not _client({"Authorization": "Bearer b"})


def test_other_thread_gets_another_client():
    mine = _client()
    theirs: list[httpx.Client] = []
    t = threading.Thread(target=lambda: theirs.append(_client()))
    t.start()
    t.join()
    assert theirs and theirs[0] is not mine


def test_a_forked_child_does_not_reuse_the_parent_client(monkeypatch):
    parent = _client()
    monkeypatch.setattr(os, "getpid", lambda: os.getppid() + 999_999)
    assert _client() is not parent


def test_close_all_closes_and_forgets():
    first = _client()
    _http_pool.close_all()
    assert first.is_closed
    assert _client() is not first


class _Stub:
    """An HTTP/1.1 broker stand-in that answers every /execute with 5 and
    counts the TCP connections it accepted."""

    def __init__(self, port: int = 0) -> None:
        self.accepted = 0
        self.sockets: list[socket.socket] = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                stub.accepted += 1
                stub.sockets.append(self.connection)

            def do_POST(self) -> None:  # noqa: N802 (stdlib name)
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                body = cloudpickle.dumps(5)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        """Stop like a restarting broker: the listener and every kept
        connection go away."""
        self.server.shutdown()
        self.server.server_close()
        for s in self.sockets:
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            s.close()


@pytest.fixture
def no_key(monkeypatch):
    import zakuro.mesh

    monkeypatch.setattr(zakuro.mesh, "api_key", lambda: None)


def _add(a: int, b: int) -> int:
    return a + b


def _remote_add(port: int):
    import zakuro
    from zakuro.compute import Compute

    return zakuro.fn(_add).to(Compute(uri=f"zc://127.0.0.1:{port}", verify=False))


def test_two_calls_use_one_tcp_connection(no_key):
    stub = _Stub()
    try:
        add = _remote_add(stub.port)
        assert add(2, 3) == 5
        assert add(2, 3) == 5
        assert stub.accepted == 1
    finally:
        stub.stop()


def test_direct_http_worker_two_calls_use_one_tcp_connection(no_key):
    import zakuro
    from zakuro.compute import Compute

    stub = _Stub()
    try:
        add = zakuro.fn(_add).to(Compute(uri=f"zakuro://127.0.0.1:{stub.port}", verify=False))
        assert add(2, 3) == 5
        assert add(2, 3) == 5
        assert stub.accepted == 1
    finally:
        stub.stop()


def test_verify_key_separates_pooled_clients():
    c_none = _http_pool.shared_client(
        "http://127.0.0.1:9", {}, None, httpx.Timeout(5.0), verify_key=None
    )
    c_mtls = _http_pool.shared_client(
        "http://127.0.0.1:9", {}, None, httpx.Timeout(5.0), verify_key="/tmp/cert-a"
    )
    assert c_none is not c_mtls


def test_a_broker_restart_between_calls_is_survived(no_key):
    stub = _Stub()
    port = stub.port
    add = _remote_add(port)
    assert add(2, 3) == 5
    stub.stop()
    stub = _Stub(port)
    try:
        assert add(2, 3) == 5
    finally:
        stub.stop()


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_fork_while_the_pool_lock_is_held_does_not_hang_the_child():
    # Another thread building a client holds the lock at the moment of the
    # fork: the child inherits it held, and nothing in the child releases it.
    import signal
    import time
    import warnings

    _http_pool._lock.acquire()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            pid = os.fork()
        if pid == 0:  # the child: pure Python only, as anything heavier is
            # unsafe after a fork of a threaded process on macOS
            code = 3
            try:
                free = _http_pool._lock.acquire(timeout=2)
                code = 0 if free and not _http_pool._clients else 4
            finally:
                os._exit(code)
    finally:
        _http_pool._lock.release()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            assert os.waitstatus_to_exitcode(status) == 0
            return
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    pytest.fail("the child hung on the pool lock it inherited")


def test_shared_client_with_tls_lazy_factory_invoked_only_on_miss():
    import ssl

    builds = {"n": 0}

    def factory() -> ssl.SSLContext:
        builds["n"] += 1
        return ssl.create_default_context()

    first = _http_pool.shared_client_with_tls(
        "https://127.0.0.1:8443",
        {},
        None,
        httpx.Timeout(5.0),
        verify_key="dir-a",
        ssl_context_factory=factory,
    )
    for _ in range(10):
        again = _http_pool.shared_client_with_tls(
            "https://127.0.0.1:8443",
            {},
            None,
            httpx.Timeout(5.0),
            verify_key="dir-a",
            ssl_context_factory=factory,
        )
        assert again is first
    assert builds["n"] == 1

    # Different verify_key triggers a fresh build.
    second = _http_pool.shared_client_with_tls(
        "https://127.0.0.1:8443",
        {},
        None,
        httpx.Timeout(5.0),
        verify_key="dir-b",
        ssl_context_factory=factory,
    )
    assert second is not first
    assert builds["n"] == 2

    with pytest.raises(TypeError, match="ssl_context"):
        _http_pool.shared_client_with_tls(
            "https://127.0.0.1:8444",
            {},
            None,
            httpx.Timeout(5.0),
            verify_key="dir-c",
        )


def test_short_probe_timeout_does_not_poison_pooled_client_or_subsequent_calls():
    """A 0.3s probe must not poison the pooled client's timeout for later requests."""
    import time

    class _SlowStub:
        def __init__(self) -> None:
            class Handler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def do_GET(self) -> None:  # noqa: N802
                    if self.path == "/slow":
                        time.sleep(0.25)
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_POST(self) -> None:  # noqa: N802
                    length = int(self.headers.get("Content-Length", "0"))
                    self.rfile.read(length)
                    if self.path == "/slow":
                        time.sleep(0.25)
                    body = b"ok"
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *args: Any) -> None:
                    pass

            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            self.server.daemon_threads = True
            self.port = self.server.server_address[1]
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()

        def stop(self) -> None:
            self.server.shutdown()
            self.server.server_close()

    stub = _SlowStub()
    try:
        base = f"http://127.0.0.1:{stub.port}"
        # Fast probe with 0.1s timeout populates the pool for this origin.
        r_probe = _http_pool.pooled_get(f"{base}/health", timeout=0.1)
        assert r_probe.status_code == 200

        # Pooled client itself retains _DEFAULT_TIMEOUT, NOT 0.1s.
        pooled = _http_pool._client_for_url(f"{base}/health")
        assert pooled.timeout == _http_pool._DEFAULT_TIMEOUT

        # A subsequent call with default timeout (longer than 0.1s) succeeds.
        r_get = _http_pool.pooled_get(f"{base}/slow")
        assert r_get.status_code == 200

        r_post = _http_pool.pooled_post(f"{base}/slow", content=b"hi")
        assert r_post.status_code == 200

        with _http_pool.pooled_stream_get(f"{base}/slow") as r_stream:
            assert r_stream.status_code == 200
            assert r_stream.read() == b'{"ok":true}'

        # Per-request short timeout still enforces on the individual call.
        with pytest.raises(httpx.ReadTimeout):
            _http_pool.pooled_get(f"{base}/slow", timeout=0.05)

        # shared_client directly with a short timeout still stores _DEFAULT_TIMEOUT.
        c = _http_pool.shared_client("http://127.0.0.1:19999", {}, None, httpx.Timeout(0.3))
        assert c.timeout == _http_pool._DEFAULT_TIMEOUT
    finally:
        stub.stop()


def test_zakuro_client_and_broker_pass_explicit_timeout_on_every_request(monkeypatch):
    """ZakuroClient and BrokerProcessor always pass explicit timeout=self._timeout."""
    from zakuro.client import ZakuroClient
    from zakuro.compute import Compute
    from zakuro.config import Config
    from zakuro.processors.base import ProcessorConfig
    from zakuro.processors.broker import BrokerProcessor

    seen_timeouts: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_timeouts.append((request.url.path, dict(request.extensions.get("timeout") or {})))
        if request.url.path == "/execute":
            return httpx.Response(200, content=cloudpickle.dumps(42))
        if request.url.path == "/me":
            return httpx.Response(200, json={"user_id": "alice"})
        if request.url.path == "/workers":
            return httpx.Response(200, json={"workers": []})
        return httpx.Response(200, json={"ok": True})

    # Attach an intentionally poisoned 0.01s client to verify per-request timeout overrides it.
    poisoned = httpx.Client(
        base_url="http://127.0.0.1:9000",
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(0.01),
    )
    try:
        zc = ZakuroClient(
            Compute(host="127.0.0.1", port=9000, verify=False),
            config=Config(auth_token=None),
        )
        zc._client = poisoned
        zc._pooled_client = poisoned
        assert zc.execute(b"p") == cloudpickle.dumps(42)
        assert zc.ping() is True
        assert zc.info() == {"ok": True}

        bp = BrokerProcessor(
            ProcessorConfig.from_uri("zc://127.0.0.1:9000"),
            Compute(host="127.0.0.1", port=9000, verify=False),
        )
        bp._client = poisoned
        bp._connected = True
        bp._user_id = "alice"
        assert bp.execute(cloudpickle.dumps(lambda: 42), (), {}) == 42
        assert bp.execute_payload(b"p") == cloudpickle.dumps(42)
        assert bp.get_balance() == {"ok": True}
        assert bp.add_balance(10.0) == {"ok": True}
        assert bp.list_workers() == []
        assert bp.estimate_price() == {"ok": True}
        assert bp.whoami() == {"user_id": "alice"}
        assert bp.ping() is True

        assert len(seen_timeouts) == 11
        for path, ext in seen_timeouts:
            assert ext.get("read") == 300.0, f"{path} used poisoned timeout: {ext}"
            assert ext.get("connect") == 10.0, f"{path} used poisoned timeout: {ext}"
    finally:
        poisoned.close()
