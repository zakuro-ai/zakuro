"""ZAK-0014: a batch is retried only when it provably never reached the node."""

from __future__ import annotations

import httpx
import pytest

from tests.task.test_task_zc_placement import frames
from zakuro import task as task_mod
from zakuro.task import Task, _decode_request_ids


def double(x):
    return x * 2


class Flaky:
    """An httpx.Client stand-in that raises `errors` before answering."""

    def __init__(self, errors, status=200):
        self.errors = list(errors)
        self.status = status
        self.posts = 0

    def __call__(self, *_a, **_kw):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_e):
        return False

    def post(self, url, content=b"", headers=None, **_kw):
        self.posts += 1
        if self.errors:
            raise self.errors.pop(0)
        if self.status != 200:
            return httpx.Response(self.status, text="nope")
        return httpx.Response(
            200,
            content=frames(_decode_request_ids(content)),
            headers={"X-Zakuro-Cost": "0.003", "X-Zakuro-Batch-Id": "b1"},
        )


@pytest.fixture(autouse=True)
def env(monkeypatch):
    monkeypatch.setenv("ZAKURO_API_KEY", "k-test")
    monkeypatch.setattr(task_mod, "local_broker", lambda *a, **k: "127.0.0.1:9000")
    monkeypatch.setattr(task_mod.time, "sleep", lambda _s: None)


def run(monkeypatch, fake, **kw):
    monkeypatch.setattr(httpx, "Client", fake)
    task = Task(**kw)
    for i in range(3):
        task.add(double, i)
    return task, task.run()


def test_connect_error_is_retried_and_results_arrive(monkeypatch):
    fake = Flaky([httpx.ConnectError("refused")])
    task, results = run(monkeypatch, fake)
    assert fake.posts == 2
    assert [r.ok for r in results] == [True] * 3
    assert [r.value for r in results] == [0, 2, 4]


def test_reconciliation_counts_the_batch_once(monkeypatch):
    fake = Flaky([httpx.ConnectTimeout("slow"), httpx.PoolTimeout("busy")])
    task, _ = run(monkeypatch, fake)
    assert fake.posts == 3
    assert len(task.reconciliation.charges) == 1
    assert task.cost == pytest.approx(0.003)


def test_retry_budget_is_bounded(monkeypatch):
    fake = Flaky([httpx.ConnectError("x")] * 10)
    _, results = run(monkeypatch, fake, connect_retries=2)
    assert fake.posts == 3
    assert all(not r.ok and "unreachable" in r.error for r in results)


def test_retries_can_be_disabled(monkeypatch):
    fake = Flaky([httpx.ConnectError("x")])
    run(monkeypatch, fake, connect_retries=0)
    assert fake.posts == 1


@pytest.mark.parametrize("status", [402, 404, 500, 503])
def test_http_status_is_never_retried(monkeypatch, status):
    fake = Flaky([], status=status)
    task, results = run(monkeypatch, fake)
    assert fake.posts == 1
    assert all(r.error.startswith(f"HTTP {status}") for r in results)
    assert len(task.reconciliation.ambiguous_batches) == 1
    assert f"HTTP {status}" in task.reconciliation.ambiguous_batches[0]
    assert task.reconciliation.needs_reconciliation is True
    assert task.reconciliation.drift is None
    assert task.reconciliation.agrees is None


@pytest.mark.parametrize(
    "exc",
    [
        httpx.ReadTimeout("t"),
        httpx.WriteTimeout("w"),
        httpx.ReadError("r"),
        httpx.WriteError("we"),
        httpx.CloseError("c"),
        httpx.ProxyError("px"),
        httpx.RemoteProtocolError("p"),
    ],
)
def test_possibly_delivered_failures_are_never_retried(monkeypatch, exc):
    fake = Flaky([exc])
    task, results = run(monkeypatch, fake)
    assert fake.posts == 1
    assert all(not r.ok for r in results)
    assert task.reconciliation.charges == []
    assert len(task.reconciliation.ambiguous_batches) == 1
    assert type(exc).__name__ in task.reconciliation.ambiguous_batches[0]
    assert task.reconciliation.needs_reconciliation is True
    assert task.reconciliation.drift is None
    assert task.reconciliation.agrees is None


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("refused"), httpx.ConnectTimeout("slow"), httpx.PoolTimeout("busy")]
)
def test_each_never_sent_failure_is_retried_on_its_own(monkeypatch, exc):
    fake = Flaky([exc])
    task, results = run(monkeypatch, fake)
    assert fake.posts == 2
    assert [r.value for r in results] == [0, 2, 4]
    assert len(task.reconciliation.charges) == 1


@pytest.mark.parametrize(
    "exc", [httpx.ConnectError("x"), httpx.ConnectTimeout("x"), httpx.PoolTimeout("x")]
)
def test_exhausted_budget_surfaces_the_error_for_every_job(monkeypatch, exc):
    fake = Flaky([exc] * 10)
    task, results = run(monkeypatch, fake, connect_retries=2)
    assert fake.posts == 3  # first attempt + exactly 2 re-sends
    assert len(results) == 3
    for r in results:
        assert not r.ok
        assert f"unreachable: {type(exc).__name__}" in r.error
    assert task.reconciliation.charges == []
    assert task.cost == 0.0
    # Exhausted pre-connect attempts provably never sent bytes, so the batch is
    # NOT ambiguous and does not require reconciliation before retrying.
    assert task.reconciliation.ambiguous_batches == []
    assert task.reconciliation.needs_reconciliation is False


def test_backoff_is_exponential_with_full_jitter(monkeypatch):
    sleeps = []
    monkeypatch.setattr(task_mod.time, "sleep", sleeps.append)
    fake = Flaky([httpx.ConnectError("x")] * 10)
    run(monkeypatch, fake, connect_retries=2, retry_backoff=0.5)
    assert len(sleeps) == 2  # no sleep after the last attempt
    assert 0 <= sleeps[0] <= 0.5
    assert 0 <= sleeps[1] <= 1.0


@pytest.mark.parametrize("status", [402, 500])
def test_possibly_charged_http_status_is_not_retried_and_adds_no_charge(monkeypatch, status):
    # The reply may follow a charge: the batch must never be re-sent (a second
    # send could double-charge), the SDK must not invent a Charge for it, and
    # reconciliation must flag the batch as ambiguous until checked.
    fake = Flaky([], status=status)
    task, results = run(monkeypatch, fake)
    assert fake.posts == 1
    assert all(r.error.startswith(f"HTTP {status}") for r in results)
    assert task.reconciliation.charges == []
    assert task.cost == 0.0
    assert len(task.reconciliation.ambiguous_batches) == 1
    assert f"HTTP {status}" in task.reconciliation.ambiguous_batches[0]
    assert task.reconciliation.needs_reconciliation is True
    assert task.reconciliation.agrees is None


@pytest.mark.parametrize("exc", [httpx.ReadTimeout("t"), httpx.RemoteProtocolError("p")])
def test_failure_after_a_connect_retry_is_not_retried_again(monkeypatch, exc):
    # First attempt never connected (retried), second may have been charged.
    fake = Flaky([httpx.ConnectError("x"), exc])
    task, results = run(monkeypatch, fake, connect_retries=5)
    assert fake.posts == 2
    assert all(not r.ok and "unreachable" in r.error for r in results)
    assert task.reconciliation.charges == []
    assert len(task.reconciliation.ambiguous_batches) == 1
    assert task.reconciliation.needs_reconciliation is True


@pytest.mark.skipif(
    task_mod.OBSERVED is None,
    reason="weighted placement is proprietary and excluded from public builds",
)
def test_observed_throughput_excludes_retry_backoff_and_failed_attempts(monkeypatch):
    # ZAK-0014: only the answering attempt is timed for OBSERVED; backoff sleeps
    # on pre-charge connect retries must not distort observed throughput.
    from zakuro.mesh import NodeInfo

    now = [10.0]
    monkeypatch.setattr(task_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(task_mod.time, "sleep", lambda _s: now.__setitem__(0, now[0] + 5.0))
    recorded: list[tuple[str, int, float]] = []
    monkeypatch.setattr(
        task_mod.OBSERVED, "record", lambda nid, n, secs: recorded.append((nid, n, secs))
    )

    class TimedFlaky(Flaky):
        def post(self, url, content=b"", headers=None, **kw):
            reply = super().post(url, content=content, headers=headers, **kw)
            now[0] += 0.2
            return reply

    fake = TimedFlaky([httpx.ConnectError("refused")])
    monkeypatch.setenv("ZAKURO_ALLOW_INSECURE_HTTP", "1")
    monkeypatch.setattr(httpx, "Client", fake)
    node = NodeInfo(
        endpoint="192.0.2.1:9000",
        node_id="zc://node-0000000000000001",
        name="n1",
        workers={"w1"},
    )
    task = Task(retry_backoff=-1.0)  # negative backoff clamped to 0.0
    assert task.retry_backoff == 0.0
    for i in range(3):
        task.add(double, i)
    results = task.run([node])

    assert fake.posts == 2
    assert [r.ok for r in results] == [True] * 3
    assert task.reconciliation.ambiguous_batches == []
    assert task.reconciliation.needs_reconciliation is False
    assert len(recorded) == 1
    assert recorded[0][0] == node.node_id
    assert recorded[0][1] == 3
    assert recorded[0][2] == pytest.approx(0.2)


def test_ambiguous_failure_reconciles_instead_of_double_charging(monkeypatch):
    # Ambiguous ReadTimeout is never auto-retried; with reconcile=True,
    # authoritative dashboard readings expose a charge that landed server-side.
    balances = [1500.0, 1425.0]
    monkeypatch.setattr(task_mod, "dashboard_balance", lambda *_a, **_k: balances.pop(0))
    monkeypatch.setattr(task_mod, "settled_balance", lambda *_a, **_k: balances.pop(0))

    fake = Flaky([httpx.ReadTimeout("timed out after send")])
    monkeypatch.setattr(httpx, "Client", fake)
    task = Task(connect_retries=3)
    for i in range(2):
        task.add(double, i)
    results = task.run(reconcile=True)

    assert fake.posts == 1
    assert all(not r.ok for r in results)
    assert len(task.reconciliation.ambiguous_batches) == 1
    assert task.reconciliation.needs_reconciliation is False  # reconciled authoritatively
    assert task.reconciliation.drift == pytest.approx(75.0)
    assert task.reconciliation.agrees is False


def test_negative_connect_retries_is_clamped_to_zero(monkeypatch):
    fake = Flaky([httpx.ConnectError("refused")])
    task, results = run(monkeypatch, fake, connect_retries=-3)
    assert task.connect_retries == 0
    assert fake.posts == 1
    assert all(not r.ok for r in results)
    assert task.reconciliation.ambiguous_batches == []
    assert task.reconciliation.needs_reconciliation is False


def test_partial_node_ambiguous_failure_suppresses_header_only_agreement(monkeypatch):
    # ZAK-0014: when node 1 succeeds (with balance headers) and node 2 fails
    # ambiguously without reconcile=True, header-only reconciliation must NOT
    # claim agrees=True — it must flag needs_reconciliation and report None.
    from zakuro.mesh import NodeInfo

    monkeypatch.setenv("ZAKURO_ALLOW_INSECURE_HTTP", "1")
    calls = {"n1": 0, "n2": 0}

    class PartialFlaky:
        def __call__(self, *_a, **_kw):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *_e):
            return False

        def post(self, url, content=b"", headers=None, **_kw):
            if "192.0.2.1" in url:
                calls["n1"] += 1
                if calls["n1"] == 1:
                    raise httpx.ConnectError("transient blip")
                return httpx.Response(
                    200,
                    content=frames(_decode_request_ids(content)),
                    headers={
                        "X-Zakuro-Cost": "75.0",
                        "X-Zakuro-Balance": "1425.0",
                        "X-Zakuro-Batch-Id": "b-n1",
                    },
                )
            calls["n2"] += 1
            raise httpx.ReadTimeout("timed out after send")

    monkeypatch.setattr(httpx, "Client", PartialFlaky())
    n1 = NodeInfo(endpoint="192.0.2.1:9000", node_id="zc://node-1", name="n1", workers={"w1"})
    n2 = NodeInfo(endpoint="192.0.2.2:9000", node_id="zc://node-2", name="n2", workers={"w2"})
    task = Task(placement="even", connect_retries=2)
    for i in range(4):
        task.add(double, i)
    results = task.run([n1, n2], reconcile=False)

    assert calls == {"n1": 2, "n2": 1}
    assert sum(1 for r in results if r.ok) == 2
    assert sum(1 for r in results if not r.ok) == 2
    assert len(task.reconciliation.charges) == 1
    assert task.cost == pytest.approx(75.0)
    assert task.reconciliation.ambiguous_batches == ["n2: ReadTimeout"]
    assert task.reconciliation.needs_reconciliation is True
    assert task.reconciliation.drift is None
    assert task.reconciliation.agrees is None
    summary = str(task.reconciliation)
    assert "ambiguous" in summary
    assert "n2: ReadTimeout" in summary
    assert "run(reconcile=True)" in summary


def test_settled_balance_ambiguous_waits_for_delayed_debit(monkeypatch):
    # ZAK-0014: when an ambiguous batch left expected=0.0, settled_balance must
    # not exit immediately at t=0 on an unchanged reading; it must poll until a
    # delayed debit arrives (exposing the charge) or the deadline expires.
    import time as time_mod

    from zakuro import reconcile as rec_mod

    now = [0.0]
    sleeps: list[float] = []

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        now[0] += secs

    monkeypatch.setattr(time_mod, "monotonic", lambda: now[0])
    monkeypatch.setattr(time_mod, "sleep", fake_sleep)

    # First two readings show no movement yet (broker hasn't flushed); third
    # shows the delayed ¥75 debit.
    readings = [1500.0, 1500.0, 1425.0]
    monkeypatch.setattr(rec_mod, "dashboard_balance", lambda *_a, **_k: readings.pop(0))

    after = rec_mod.settled_balance(1500.0, expected=0.0, deadline=60.0, poll=6.0, ambiguous=True)
    assert after == pytest.approx(1425.0)
    assert sleeps == [6.0, 6.0]


def test_settled_balance_ambiguous_waits_out_deadline_when_no_charge_lands(monkeypatch):
    import time as time_mod

    from zakuro import reconcile as rec_mod

    now = [0.0]
    sleeps: list[float] = []

    def fake_sleep(secs: float) -> None:
        sleeps.append(secs)
        now[0] += secs

    monkeypatch.setattr(time_mod, "monotonic", lambda: now[0])
    monkeypatch.setattr(time_mod, "sleep", fake_sleep)
    monkeypatch.setattr(rec_mod, "dashboard_balance", lambda *_a, **_k: 1500.0)

    after = rec_mod.settled_balance(1500.0, expected=0.0, deadline=18.0, poll=6.0, ambiguous=True)
    assert after == pytest.approx(1500.0)
    assert sleeps == [6.0, 6.0, 6.0]


def test_task_run_passes_ambiguous_flag_to_settled_balance(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(task_mod, "dashboard_balance", lambda *_a, **_k: 1500.0)

    def spy_settled(before, expected, **kw):
        captured.append({"before": before, "expected": expected, **kw})
        return 1425.0 if kw.get("ambiguous") else 1499.997

    monkeypatch.setattr(task_mod, "settled_balance", spy_settled)

    # Ambiguous ReadTimeout -> ambiguous=True
    fake_ambig = Flaky([httpx.ReadTimeout("late")])
    monkeypatch.setattr(httpx, "Client", fake_ambig)
    t1 = Task(connect_retries=2)
    t1.add(double, 1)
    t1.run(reconcile=True)
    assert captured[-1]["ambiguous"] is True

    # Pre-connect retry that succeeds -> ambiguous kwarg omitted
    fake_ok = Flaky([httpx.ConnectError("blip")])
    monkeypatch.setattr(httpx, "Client", fake_ok)
    t2 = Task(connect_retries=2)
    t2.add(double, 1)
    t2.run(reconcile=True)
    assert "ambiguous" not in captured[-1]


def test_local_framing_error_is_not_classified_as_ambiguous_batch(monkeypatch):
    # A local _encode_request ValueError fails before touching the network, so
    # it must propagate directly and never pollute ambiguous_batches.
    fake = Flaky([])
    monkeypatch.setattr(httpx, "Client", fake)
    monkeypatch.setattr(task_mod, "_MAX_FIELD_BYTES", 16)
    task = Task()
    task.add(double, "x" * 64)
    with pytest.raises(ValueError, match="caps a field"):
        task.run()
    assert fake.posts == 0
    assert task.reconciliation.ambiguous_batches == []
    assert task.reconciliation.needs_reconciliation is False


def test_pooled_client_path_obeys_zak0014_retry_contract(monkeypatch):
    # Exercise the unpatched shared_client() code path (is_client_patched() == False)
    # to confirm retries and non-retries match the monkeypatched httpx.Client path.
    from zakuro.processors import _http_pool

    class FakePooled:
        def __init__(self, errors, status=200):
            self.errors = list(errors)
            self.status = status
            self.posts = 0

        def post(self, url, content=b"", headers=None, timeout=None):
            self.posts += 1
            if self.errors:
                raise self.errors.pop(0)
            if self.status != 200:
                return httpx.Response(self.status, text="err")
            return httpx.Response(
                200,
                content=frames(_decode_request_ids(content)),
                headers={"X-Zakuro-Cost": "0.003", "X-Zakuro-Batch-Id": "b-pool"},
            )

    monkeypatch.setattr(_http_pool, "is_client_patched", lambda: False)

    # ConnectError retries and single-counts
    pooled_ok = FakePooled([httpx.ConnectError("refused")])
    monkeypatch.setattr(_http_pool, "shared_client", lambda *_a, **_k: pooled_ok)
    t_ok = Task(connect_retries=2)
    t_ok.extend(double, [(0,), (1,), (2,)])
    res_ok = t_ok.run()
    assert pooled_ok.posts == 2
    assert [r.value for r in res_ok] == [0, 2, 4]
    assert len(t_ok.reconciliation.charges) == 1
    assert t_ok.reconciliation.ambiguous_batches == []

    # ReadTimeout is never retried and flags ambiguous_batches
    pooled_bad = FakePooled([httpx.ReadTimeout("timed out")])
    monkeypatch.setattr(_http_pool, "shared_client", lambda *_a, **_k: pooled_bad)
    t_bad = Task(connect_retries=2)
    t_bad.add(double, 1)
    res_bad = t_bad.run()
    assert pooled_bad.posts == 1
    assert not res_bad[0].ok
    assert len(t_bad.reconciliation.ambiguous_batches) == 1
    assert t_bad.reconciliation.needs_reconciliation is True


def test_unpinned_mesh_retry_single_counts_per_node_charges_and_decision_log(monkeypatch, tmp_path):
    # When zc places a batch across multiple nodes and the initial connect fails,
    # the retry single-counts all X-Zakuro-Charges entries and writes one log row.
    import json

    class MeshFlaky(Flaky):
        def post(self, url, content=b"", headers=None, **_kw):
            self.posts += 1
            if self.errors:
                raise self.errors.pop(0)
            return httpx.Response(
                200,
                content=frames(_decode_request_ids(content)),
                headers={
                    "X-Zakuro-Cost": "0.006",
                    "X-Zakuro-Placement": "mesh",
                    "X-Zakuro-Charges": json.dumps(
                        [
                            {
                                "name": "n1",
                                "node": "zc://node-1",
                                "batch_id": "b1",
                                "jobs": 2,
                                "cost": 0.004,
                            },
                            {
                                "name": "n2",
                                "node": "zc://node-2",
                                "batch_id": "b2",
                                "jobs": 1,
                                "cost": 0.002,
                            },
                        ]
                    ),
                },
            )

    fake = MeshFlaky([httpx.ConnectError("refused"), httpx.ConnectTimeout("slow")])
    monkeypatch.setattr(httpx, "Client", fake)
    log_path = tmp_path / "decisions.jsonl"
    task = Task(connect_retries=2)
    task.enable_decision_log(str(log_path))
    for i in range(3):
        task.add(double, i)
    results = task.run()

    assert fake.posts == 3
    assert [r.value for r in results] == [0, 2, 4]
    assert task.cost == pytest.approx(0.006)
    assert len(task.reconciliation.charges) == 2
    assert task.reconciliation.ambiguous_batches == []
    rows = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]["kind"] == "task_batch"
    assert rows[0]["outcome"] == "ok"
    assert rows[0]["cost"] == pytest.approx(0.006)
