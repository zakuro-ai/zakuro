"""Tests for zk.Worker — the notebook-friendly CLI wrapper."""

from __future__ import annotations

import zakuro as zk


def test_spawn_and_roundtrip() -> None:
    """zk.Worker.spawn launches the CLI, serves /execute, and stops cleanly."""
    with zk.Worker.spawn(name="unit-test") as worker:
        assert worker.is_running
        assert worker.uri.startswith("zakuro://127.0.0.1:")
        info = worker.info()
        assert info["name"] == "unit-test"

        @zk.fn
        def add(a: int, b: int) -> int:
            return a + b

        assert add.to(worker.compute())(2, 3) == 5

    assert not worker.is_running


def test_compute_reachability_check_succeeds() -> None:
    """Compute(uri=...) probe should succeed against a live spawned worker."""
    with zk.Worker.spawn() as worker:
        compute = zk.Compute(uri=worker.uri, cpus=2)
        assert compute.host == "127.0.0.1"


def test_stateful_cls_roundtrip_http() -> None:
    """@cls create_instance + call_method work over the HTTP worker transport
    (RemoteProxy dispatches through the processor registry)."""
    with zk.Worker.spawn(name="cls-http") as worker:

        @zk.cls
        class Accumulator:
            def __init__(self, start: int = 0) -> None:
                self.total = start

            def add(self, x: int) -> int:
                self.total += x
                return self.total

        acc = Accumulator.to(worker.compute(verify=False))(start=100)
        assert acc.add(1) == 101
        assert acc.add(9) == 110


def test_spawn_cleans_up_on_keyboard_interrupt_and_reuses_http_client(monkeypatch) -> None:
    """KeyboardInterrupt during startup terminates child & removes registry entry;
    _wait_ready_http reuses one httpx.Client with bounded geometric backoff."""
    import httpx
    import pytest

    from zakuro.worker import runner

    class _FakeProc:
        def __init__(self) -> None:
            self.pid = 99999
            self.returncode: int | None = None
            self.terminated = False

        def poll(self) -> int | None:
            return self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        def wait(self, timeout: float | None = None) -> int:
            return -15

        def kill(self) -> None:
            self.returncode = -9

    fake_proc = _FakeProc()
    monkeypatch.setattr(runner, "_locate_zakuro_worker", lambda: "/bin/true")
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: fake_proc)

    def _interrupt(_self, _timeout: float) -> None:
        raise KeyboardInterrupt()

    monkeypatch.setattr(runner.Worker, "_wait_ready", _interrupt)

    before_count = len(runner.Worker._registry)
    with pytest.raises(KeyboardInterrupt):
        runner.Worker.spawn(name="interrupt-test", port=18999)
    assert fake_proc.terminated is True
    assert len(runner.Worker._registry) == before_count

    # _wait_ready_http reuses a single httpx.Client and sleeps with geometric backoff 10ms..100ms.
    client_inits = {"n": 0}
    get_calls = {"n": 0}
    sleeps: list[float] = []

    class _FakeResp:
        def __init__(self, code: int) -> None:
            self.status_code = code

    class _FakeClient:
        def __init__(self, **_kw) -> None:
            client_inits["n"] += 1

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def get(self, _url: str) -> _FakeResp:
            get_calls["n"] += 1
            if get_calls["n"] < 4:
                raise httpx.ConnectError("not yet")
            return _FakeResp(200)

    monkeypatch.setattr(runner.httpx, "Client", _FakeClient)
    monkeypatch.setattr(runner.time, "sleep", lambda s: sleeps.append(s))

    alive_proc = _FakeProc()
    w = runner.Worker(alive_proc, "127.0.0.1", 18999, "backoff-test", "http")
    w._wait_ready_http(timeout=5.0)
    assert client_inits["n"] == 1
    assert get_calls["n"] == 4
    assert len(sleeps) == 3
    assert sleeps[0] == pytest.approx(0.01)
    assert sleeps[0] < sleeps[1] < sleeps[2] <= 0.1
