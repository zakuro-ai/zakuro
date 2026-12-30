"""A Task: one or more jobs, planned once, dispatched in as few trips as possible.

On a mesh the round trip *is* the cost. A worker answers `add(2, 3)` in about a
millisecond while reaching it takes hundreds, so submitting one job per request
caps a requester at `concurrency ÷ RTT` no matter how fast the fleet is. zc's
``/execute/batch`` exists for exactly this -- many jobs per trip, one
reservation -- and the SDK was not using it, so every `@zk.fn` call paid a full
round trip on its own.

A Task fixes the shape rather than the constant:

    task = zk.Task()
    for x in range(1000):
        task.add(square, x)

    print(task.plan())      # what it intends to do -- costs nothing
    results = task.run()    # one request per node, not one per job

**Planning must not itself be chatty**, or it just moves the overhead. So the
plan is computed from the node view the SDK already caches (:func:`zakuro.nodes`,
30s TTL) and asks the mesh nothing. It is a statement of intent you can inspect
and act on before committing work, not a negotiation.

Verification is the dispatch. Each broker takes its whole share in one request
and answers with one reservation, so a plan that cannot be honoured is refused
once, by the node that would have run it, rather than after a round of
questions to every node in the mesh. For 1000 jobs across 6 nodes that is
**6 requests, not 1000, and not 1006**.

Reconciliation follows the same rule and comes free. Every reply already says
what it charged and what the account holds afterwards, so `task.reconciliation`
compares the two without a single added request -- see :mod:`zakuro.reconcile`.
Sampling *during* a long Task does cost a request per tick, so it is opt-in via
`run(reconcile_every=...)` and priced per Task, never per job.
"""

from __future__ import annotations

import importlib
import json
import os
import random
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import cloudpickle

from zakuro._net import bracket_host, format_host_port, split_host_port
from zakuro.mesh import local_broker
from zakuro.receipts import (
    RECEIPT_HEADER,
    WANT_RECEIPT_HEADER,
    Receipt,
    parse_receipt_header,
)
from zakuro.reconcile import (
    BalancePoller,
    Charge,
    Reconciliation,
    dashboard_balance,
    settled_balance,
)

_placement_mod: Any | None
try:
    import importlib.util as _importlib_util

    _placement_mod = (
        importlib.import_module("zakuro.placement")
        if _importlib_util.find_spec("zak_core_rs") is not None
        else None
    )
except ImportError:
    _placement_mod = None

OBSERVED: Any | None = getattr(_placement_mod, "OBSERVED", None)


def allocate(n_jobs: int, n_nodes: int, weights: list[float] | None = None) -> list[int]:
    if _placement_mod is not None:
        return [int(v) for v in _placement_mod.allocate(n_jobs, n_nodes, weights)]
    if n_nodes <= 0 or n_jobs <= 0:
        return [0] * max(n_nodes, 0)
    return [n_jobs // n_nodes + (1 if i < n_jobs % n_nodes else 0) for i in range(n_nodes)]


def deal(n_jobs: int, shares: list[int]) -> list[list[int]]:
    if _placement_mod is not None:
        return [[int(i) for i in bucket] for bucket in _placement_mod.deal(n_jobs, shares)]
    if not shares or n_jobs <= 0:
        return [[] for _ in shares]
    remaining = [max(0, int(s)) for s in shares]
    out: list[list[int]] = [[] for _ in shares]
    active = [i for i, rem in enumerate(remaining) if rem > 0]
    job = 0
    while job < n_jobs and active:
        next_active: list[int] = []
        for i in active:
            if job >= n_jobs:
                break
            out[i].append(job)
            job += 1
            remaining[i] -= 1
            if remaining[i] > 0:
                next_active.append(i)
        active = next_active
    return out


__all__ = ["Task", "Job", "JobResult", "Plan", "PlanStep", "Reconciliation"]

#: Batch request magic, and the caps zc enforces on the other side. Matching
#: them here turns a frame zc would reject into a local error naming the job.
_MAGIC = b"ZKB1"
_MAX_FIELD_BYTES = 64 * 1024 * 1024
_MAX_TASKS = 10_000
_REQ_HEAD_STRUCT = struct.Struct("<4sI")
_REQ_JOB_HDR = struct.Struct("<II")
_REQ_EMPTY_HDR = struct.Struct("<III")
_U32_STRUCT = struct.Struct("<I")
_RES_HDR_STRUCT = struct.Struct("<IBI")


@dataclass
class Job:
    """One unit of work: a function and its arguments."""

    func: Callable[..., Any]
    args: tuple = ()
    kwargs: dict = field(default_factory=dict)
    #: Per-job requirement overrides. Empty means "inherit the batch's", which
    #: is the common case and keeps a batch of identical jobs from repeating
    #: itself N times on the wire.
    requirements: dict | None = None

    def payload(self) -> bytes:
        # cloudpickle is untyped, so pin the boundary here rather than letting
        # Any leak out of a function that promises bytes.
        blob: bytes = cloudpickle.dumps(
            {"func": self.func, "args": self.args, "kwargs": self.kwargs}
        )
        return blob


@dataclass
class JobResult:
    """How one job turned out."""

    index: int
    ok: bool
    value: Any = None
    error: str | None = None


@dataclass
class PlanStep:
    """What one node has been asked to do."""

    node_id: str
    node_name: str
    endpoint: str
    job_indices: list[int]

    @property
    def jobs(self) -> int:
        return len(self.job_indices)


@dataclass
class Plan:
    """What a Task intends to do, before it does any of it.

    Derived from the cached node view, so building one costs no network at all.
    Read it, change your mind, or run it.
    """

    steps: list[PlanStep]
    total_jobs: int
    #: Requests the run will make. The number to look at: it should track the
    #: number of NODES, never the number of jobs.
    round_trips: int
    #: Nodes that were considered and left out, with the reason.
    skipped: list[tuple[str, str]] = field(default_factory=list)
    #: True when zc places the jobs (an unpinned Task): the split is known only
    #: afterwards, from `Task.reconciliation.charges`.
    by_zc: bool = False

    def __str__(self) -> str:  # pragma: no cover - display only
        lines = [
            f"{self.total_jobs} job(s) over {len(self.steps)} node(s) "
            f"in {self.round_trips} request(s)"
        ]
        for s in self.steps:
            lines.append(f"  {s.node_name:26} {s.jobs:5d} job(s)")
        for name, why in self.skipped:
            lines.append(f"  {name:26}    -- skipped: {why}")
        return "\n".join(lines)


def _encode_request(entries: Sequence[tuple[int, bytes, bytes]]) -> bytes:
    """Frame jobs as zc's `ZKB1`: magic, count, then (id, requirements, payload).

    Binary rather than JSON because payloads are cloudpickle, and base64 would
    inflate every one by a third on exactly the links where bandwidth counts.
    """
    if len(entries) > _MAX_TASKS:
        raise ValueError(
            f"{len(entries)} jobs in one frame; zc accepts at most {_MAX_TASKS}. "
            "Split the Task, or let run() chunk it."
        )
    total = 8
    for job_id, requirements, payload in entries:
        rlen = len(requirements)
        plen = len(payload)
        if rlen > _MAX_FIELD_BYTES:
            raise ValueError(
                f"job {job_id}'s requirements is {rlen} bytes; zc caps a field at "
                f"{_MAX_FIELD_BYTES}. A payload that large usually means a closure "
                "captured something it did not need."
            )
        if plen > _MAX_FIELD_BYTES:
            raise ValueError(
                f"job {job_id}'s payload is {plen} bytes; zc caps a field at "
                f"{_MAX_FIELD_BYTES}. A payload that large usually means a closure "
                "captured something it did not need."
            )
        total += 12 + rlen + plen

    buf = bytearray(total)
    _REQ_HEAD_STRUCT.pack_into(buf, 0, _MAGIC, len(entries))
    off = 8
    pack_empty = _REQ_EMPTY_HDR.pack_into
    pack_job = _REQ_JOB_HDR.pack_into
    pack_u32 = _U32_STRUCT.pack_into
    for job_id, requirements, payload in entries:
        rlen = len(requirements)
        plen = len(payload)
        if not rlen:
            pack_empty(buf, off, job_id, 0, plen)
            off += 12
        else:
            pack_job(buf, off, job_id, rlen)
            off += 8
            buf[off : off + rlen] = requirements
            off += rlen
            pack_u32(buf, off, plen)
            off += 4
        if plen:
            buf[off : off + plen] = payload
            off += plen
    return bytes(buf)


def _decode_request_ids(body: bytes) -> list[int]:
    """The job ids in a `ZKB1` request (tests and diagnostics)."""
    out, off = [], 4  # b"ZKB1"
    (count,) = _U32_STRUCT.unpack_from(body, off)
    off += 4
    for _ in range(count):
        job_id, rlen = _REQ_JOB_HDR.unpack_from(body, off)
        off += 8 + rlen
        (plen,) = _U32_STRUCT.unpack_from(body, off)
        off += 4 + plen
        out.append(job_id)
    return out


def _decode_results(body: bytes) -> list[tuple[int, bool, bytes]]:
    """Read result frames: `(id, status, body)`, in COMPLETION order.

    A short trailing frame is not an error -- zc streams results as they finish,
    so a partial tail simply means more is coming.
    """
    header = 9
    out: list[tuple[int, bool, bytes]] = []
    at = 0
    total = len(body)
    is_bytes = isinstance(body, bytes)
    while total - at >= header:
        job_id, status, length = _RES_HDR_STRUCT.unpack_from(body, at)
        if status not in (0, 1):
            raise ValueError(f"result frame for job {job_id} has status {status}")
        payload_start = at + header
        if total - payload_start < length:
            break  # partial tail
        chunk = body[payload_start : payload_start + length]
        out.append((job_id, status == 0, chunk if is_bytes else bytes(chunk)))
        at = payload_start + length
    return out


def _endpoint_url(endpoint: str, path: str) -> str:
    cleaned = endpoint.rstrip("/")
    if cleaned.startswith(("http://", "https://")):
        return f"{cleaned}{path}"
    if cleaned.count(":") > 1 and not cleaned.startswith("["):
        cleaned = bracket_host(cleaned)
    return f"http://{cleaned}{path}"


def _endpoint_host(endpoint: str) -> str:
    host, _ = split_host_port(endpoint)
    return host


def _nodes_signature(nodes: Sequence[Any] | None) -> tuple[Any, ...] | None:
    if nodes is None:
        return None
    return tuple(
        (
            type(n).__qualname__,
            getattr(n, "node_id", None),
            getattr(n, "endpoint", None),
            getattr(n, "uri", None),
            getattr(n, "host", None),
            getattr(n, "port", None),
            getattr(n, "transport", None),
        )
        for n in nodes
    )


def _coerce_target(target: Any) -> tuple[str, str, str] | tuple[None, str, str]:
    """Normalize a ``NodeInfo``, ``Worker``, or ``Compute`` target for ``Task.plan``.

    Returns ``(node_id, name, endpoint)`` for a usable target, or
    ``(None, label, reason)`` if the target should be skipped.
    """
    # Direct Worker handle (e.g. from ``zk.Worker.spawn()``)
    if hasattr(target, "transport") and hasattr(target, "host") and hasattr(target, "port"):
        base_ep = format_host_port(target.host, target.port)
        name = str(getattr(target, "name", base_ep))
        if target.transport != "http":
            return (None, name, f"ZKB1 batch requires http transport (got {target.transport!r})")
        endpoint = f"https://{base_ep}" if getattr(target, "scheme", "") == "https" else base_ep
        return (f"worker:{name}", name, endpoint)

    # Direct Compute handle (e.g. ``zk.Compute(uri="zakuro://host:3960")``)
    if hasattr(target, "endpoint") and hasattr(target, "cpus") and not hasattr(target, "node_id"):
        uri = str(getattr(target, "uri", None) or target.endpoint)
        host = getattr(target, "host", None)
        port = getattr(target, "port", None)
        if uri.startswith("quic://"):
            return (None, uri, "ZKB1 batch requires http/zakuro/zc transport")
        if host and port:
            base_ep = format_host_port(host, port)
            scheme = getattr(target, "scheme", "")
            endpoint = (
                f"https://{base_ep}" if scheme == "https" or uri.startswith("https://") else base_ep
            )
            return (f"compute:{base_ep}", base_ep, endpoint)
        return (None, uri, "no host:port configured on Compute target")

    # Mesh NodeInfo (default)
    if not getattr(target, "workers", None):
        return (None, str(getattr(target, "name", target)), "no workers of its own")
    return (str(target.node_id), str(target.name), str(target.endpoint))


def _as_float(raw: Any) -> float | None:
    """A header value as a number, or `None` when it is not one.

    Headers are strings from another machine. A broker that sends `""`, or a
    build that stops sending the header at all, must read as "did not say" —
    never as `0.0`, which in a ledger is a claim.
    """
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _never_sent() -> tuple[type[BaseException], ...]:
    import httpx

    return (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


_NEVER_SENT = _never_sent()


class Task:
    """One or more jobs, planned together and dispatched together.

    Retry policy and execution semantics (ZAK-0014):
        Each node batch runs **at most once** per :meth:`run`. A batch is
        retried (up to ``connect_retries`` times with full-jitter exponential
        backoff ``uniform(0, retry_backoff * 2**attempt)``) **only** when no
        request bytes could have reached the broker (``ConnectError``,
        ``ConnectTimeout``, ``PoolTimeout``). Post-connect transport failures
        (e.g. ``ReadTimeout``, ``WriteTimeout``, ``WriteError``, ``ReadError``,
        ``RemoteProtocolError``) and all non-200 HTTP statuses are never
        retried; they are recorded in
        :attr:`reconciliation.ambiguous_batches` so callers can reconcile
        against the dashboard (``run(reconcile=True)``) before any manual
        retry.
    """

    #: Nodes dispatched to at once. The requests go to DIFFERENT machines, so
    #: this is not load on any one of them — it is the difference between six
    #: round trips end to end and six round trips overlapped. Bounded anyway:
    #: a mesh can be large, and a thread per node stops being free.
    MAX_PARALLEL = 16

    def __init__(
        self,
        requirements: dict | None = None,
        timeout: float = 300.0,
        placement: str = "weighted",
        connect_retries: int = 2,
        retry_backoff: float = 0.25,
        want_receipt: bool = False,
    ) -> None:
        self.jobs: list[Job] = []
        self.requirements = requirements or {}
        self.timeout = timeout
        #: Re-sends of a batch whose connection could not be made (ZAK-0014).
        #: Never applied once a request may have been delivered.
        self.connect_retries = max(0, connect_retries)
        #: Base of the exponential backoff between those re-sends, seconds.
        self.retry_backoff = max(0.0, float(retry_backoff))
        #: When True, sends ``X-Zakuro-Want-Receipt: 1`` on every batch so zc
        #: attaches the hub-signed receipt in ``X-Zakuro-Receipt`` (ZC-0031).
        #: Any ``X-Zakuro-Receipt`` header returned by a broker is still
        #: collected even when this is False.
        self.want_receipt = want_receipt
        #: ``"weighted"`` splits by observed throughput and falls back to an
        #: even split until there is something to observe; ``"even"`` pins the
        #: split regardless, for a reproducible plan.
        self.placement = placement
        #: Total (yen) the brokers charged for this task, summed across
        #: batches. Zero is a real answer, and correct on your own hardware.
        self.cost: float = 0.0
        #: What the brokers charged, against what the balance actually did.
        #: Populated by `run()` from headers the replies already carry, so it
        #: costs nothing. See :mod:`zakuro.reconcile`.
        self.reconciliation = Reconciliation()
        self._plan: Plan | None = None
        self._plan_placement: str | None = None
        self._plan_nodes_sig: tuple[Any, ...] | None = None
        #: Guards `cost`, charges, and receipts while nodes answer in parallel.
        self._lock = threading.Lock()
        #: Effective receipt-request flag for the active `run()` call.
        self._request_receipt: bool = False
        #: Decision-log destination; ``None`` (the default) means no I/O at all.
        self._log_path: Path | None = None
        self._log_lock = threading.Lock()
        #: Per-thread hand-off from `_dispatch` (cost, charges) to the logger.
        self._batch_local = threading.local()

    def add(self, func: Callable[..., Any], *args: Any, **kwargs: Any) -> Task:
        """Queue one job. Returns self, so calls chain."""
        self.jobs.append(Job(func=func, args=args, kwargs=kwargs))
        self._plan = None
        self._plan_placement = None
        self._plan_nodes_sig = None
        return self

    def extend(self, func: Callable[..., Any], arg_sets: Iterable[tuple]) -> Task:
        """Queue the same function over many argument tuples."""
        for a in arg_sets:
            self.jobs.append(Job(func=func, args=tuple(a)))
        self._plan = None
        self._plan_placement = None
        self._plan_nodes_sig = None
        return self

    def __len__(self) -> int:
        return len(self.jobs)

    def receipts(self) -> list[Receipt]:
        """Hub-signed job receipts collected from this Task's batch replies.

        Receipts are read from ``X-Zakuro-Receipt`` reply headers at zero extra
        HTTP requests, alongside :attr:`reconciliation` charges. Verify any
        returned receipt offline with :func:`zakuro.verify_receipt`.
        """
        with self._lock:
            return list(self.reconciliation.receipts)

    # -- decision log -------------------------------------------------------

    def enable_decision_log(self, path: str | None = None) -> Path:
        """Append one JSON row per dispatched batch (ZAK-0019). Off by default.

        Same file and path rules as ``AdaptiveCompute.enable_decision_log``
        (``$ZAKURO_DECISION_LOG`` or ``~/.zakuro/allocator.jsonl``); rows carry
        ``"kind": "task_batch"``. Never records payloads or the API key. The
        file is append-only and unrotated: one row per batch, not per job.
        """
        if path is None:
            path = os.environ.get("ZAKURO_DECISION_LOG") or str(
                Path(os.environ.get("HOME") or os.environ.get("USERPROFILE") or "/tmp")
                / ".zakuro"
                / "allocator.jsonl"
            )
        log_path = Path(path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._log_path = log_path
        return log_path

    def disable_decision_log(self) -> None:
        self._log_path = None

    def _log_batch(
        self,
        step: PlanStep,
        indices: list[int],
        results: list[JobResult | None],
        elapsed: float,
        cost: float,
        charges: list[Charge],
    ) -> None:
        """Best-effort append of one batch row; never raises."""
        if self._log_path is None:
            return
        try:
            done = [results[i] for i in indices]
            ok_jobs = sum(1 for r in done if r is not None and r.ok)
            err = next((r.error for r in done if r is not None and r.error), None)
            if ok_jobs == len(indices):
                outcome = "ok"
            elif err and "unreachable" in err:
                outcome = "unreachable"
            else:
                outcome = "partial" if ok_jobs else "failed"
            first = charges[0] if charges else None
            row = {
                "kind": "task_batch",
                "t": time.time(),
                "node_id": step.node_id,
                "node_name": step.node_name,
                "worker": first.worker if first else None,
                "batch_id": first.batch_id if first else None,
                "jobs": len(indices),
                "ok_jobs": ok_jobs,
                "cost": cost,
                "remaining": first.remaining if first else None,
                "service_ms": first.service_ms if first else None,
                "placement": "mesh" if step.node_id == "zc" else "pinned",
                "python": f"{sys.version_info.major}.{sys.version_info.minor}",
                "outcome": outcome,
                "elapsed_secs": elapsed,
                "error": err[:200] if err else None,
            }
            line = json.dumps(row, default=str) + "\n"
            with self._log_lock, open(self._log_path, "a", encoding="utf-8") as fp:
                fp.write(line)
        except Exception:
            # Observability must never break the dispatch path.
            pass

    def _dispatch_logged(
        self, step: PlanStep, indices: list[int], results: list[JobResult | None]
    ) -> None:
        """`_dispatch`, then one decision-log row for the batch."""
        if self._log_path is None:
            self._dispatch(step, indices, results)
            return
        self._batch_local.outcome = (0.0, [])
        started = time.monotonic()
        try:
            self._dispatch(step, indices, results)
        finally:
            cost, charges = self._batch_local.outcome
            self._log_batch(step, indices, results, time.monotonic() - started, cost, charges)

    # -- planning -----------------------------------------------------------

    def plan(self, nodes: Sequence[Any] | None = None) -> Plan:
        """Decide where the jobs go. Costs no network.

        Uses the cached node view, so planning a thousand jobs is as cheap as
        planning one. A node with no workers of its own is left out with a
        reason rather than silently dropped -- on a mesh the interesting
        question is usually why something was NOT used.
        """
        if nodes is None:
            # Unpinned: zc places it. The split is known only afterwards, in
            # `reconciliation.charges`.
            endpoint = local_broker()
            if endpoint is None:
                self._plan = Plan(
                    steps=[],
                    total_jobs=len(self.jobs),
                    round_trips=0,
                    skipped=[("local broker", "no zc broker is running on this machine")],
                )
                self._plan_placement = self.placement
                self._plan_nodes_sig = None
                return self._plan
            self._plan = Plan(
                steps=[
                    PlanStep(
                        node_id="zc",
                        node_name="local broker (zc places)",
                        endpoint=endpoint,
                        job_indices=list(range(len(self.jobs))),
                    )
                ],
                total_jobs=len(self.jobs),
                round_trips=-(-len(self.jobs) // _MAX_TASKS) if self.jobs else 0,
                by_zc=True,
            )
            self._plan_placement = self.placement
            self._plan_nodes_sig = None
            return self._plan

        from zakuro.mesh import nodes as discover

        candidates = list(nodes) if nodes is not None else discover()
        usable: list[tuple[str, str, str]] = []
        skipped: list[tuple[str, str]] = []
        for n in candidates:
            node_id, name, endpoint_or_reason = _coerce_target(n)
            if node_id is None:
                skipped.append((name, endpoint_or_reason))
            else:
                usable.append((node_id, name, endpoint_or_reason))

        if not usable:
            self._plan = Plan(steps=[], total_jobs=len(self.jobs), round_trips=0, skipped=skipped)
            self._plan_placement = self.placement
            self._plan_nodes_sig = _nodes_signature(nodes)
            return self._plan

        # Weighted by what these nodes have actually been seen to do, which
        # costs nothing: the rates come from batches this process already ran
        # (see :mod:`zakuro.placement`). With nothing measured yet the weights
        # are None and the split is even -- exactly the round-robin this
        # started as. A Task waits for all of its batches, so an even split
        # across an uneven mesh makes every Task as slow as its slowest node.
        #
        # Still a purely local decision. The moment planning asks the mesh
        # anything, the round trips it saves are the round trips it spends.
        steps = [
            PlanStep(node_id=nid, node_name=name, endpoint=endpoint, job_indices=[])
            for nid, name, endpoint in usable
        ]
        weights = (
            None
            if self.placement == "even" or OBSERVED is None
            else OBSERVED.weights([nid for nid, _name, _ep in usable])
        )
        shares = allocate(len(self.jobs), len(steps), weights)
        for step, indices in zip(steps, deal(len(self.jobs), shares), strict=True):
            step.job_indices.extend(indices)
        steps = [s for s in steps if s.job_indices]

        # One request per node, plus one more per node for every full frame
        # beyond zc's cap.
        trips = sum(-(-s.jobs // _MAX_TASKS) for s in steps)
        self._plan = Plan(
            steps=steps, total_jobs=len(self.jobs), round_trips=trips, skipped=skipped
        )
        self._plan_placement = self.placement
        self._plan_nodes_sig = _nodes_signature(nodes)
        return self._plan

    # -- running ------------------------------------------------------------

    def run(
        self,
        nodes: Sequence[Any] | None = None,
        reconcile_every: float | None = None,
        reconcile: bool = False,
        want_receipt: bool | None = None,
    ) -> list[JobResult]:
        """Dispatch the plan and collect results, in submission order.

        One request per node (per full frame), not one per job.

        `reconcile` checks the charges against the **dashboard**, which is the
        only authority on what an account holds. A broker's own number is not
        one: balances are sharded and each broker caches its view, so on a live
        9-broker mesh four different balances were reported at the same
        instant, ¥102.75 apart, and none of them moved for 45s after a
        Task they had charged for. The dashboard's did.

        It is off by default because it is not free in the way the charges
        are. Brokers forward to the dashboard in batches, so the number has to
        be given time to settle — about 14s on the measured mesh — and that is
        latency added to a Task that may itself have taken 4. Two requests
        plus a wait, per Task, when you want the answer.

        Without it the per-broker charges are still recorded from the reply
        headers, free, and `reconciliation.charged` is still what the brokers
        said they took.

        `reconcile_every` additionally samples the balance on a timer, which
        costs a request per tick — again one, against a single broker — so it
        is worth it only for a Task long enough that finding out at the end is
        finding out too late.
        """
        if not self.jobs:
            self.cost = 0.0
            self.reconciliation = Reconciliation()
            self._plan = None
            self._plan_placement = None
            self._plan_nodes_sig = None
            return []

        nodes_sig = _nodes_signature(nodes)
        plan_stale = (
            self._plan is None
            or self._plan.total_jobs != len(self.jobs)
            or self._plan_placement != self.placement
            or (nodes is not None and self._plan_nodes_sig != nodes_sig)
        )
        plan = self.plan(nodes) if plan_stale else self._plan
        assert plan is not None
        if not plan.steps:
            why = "; ".join(f"{n}: {w}" for n, w in plan.skipped) or "no nodes reachable"
            raise RuntimeError(f"nothing to run this Task on ({why})")

        results: list[JobResult | None] = [None] * len(self.jobs)
        self.cost = 0.0
        self.reconciliation = Reconciliation()
        self._request_receipt = (
            bool(want_receipt) if want_receipt is not None else (self.want_receipt or reconcile)
        )

        endpoint = plan.steps[0].endpoint
        # The dashboard, not a broker. See `reconcile` above.
        before = dashboard_balance() if reconcile else None
        poller = (
            BalancePoller(lambda: self._balance(endpoint), reconcile_every)
            if reconcile_every
            else None
        )
        units = [(step, chunk) for step in plan.steps for chunk in self._chunks(step.job_indices)]
        if poller is None:
            self._dispatch_all(units, results)
        else:
            with poller:
                self._dispatch_all(units, results)
            self.reconciliation.samples = poller.samples

        if before is not None:
            # Wait for the dashboard to stop moving rather than a fixed sleep:
            # too short is wrong, too long is unusable. When an ambiguous
            # failure occurred, wait for any unacknowledged charge to flush
            # rather than returning immediately at `expected`.
            after = (
                settled_balance(before, self.cost, ambiguous=True)
                if self.reconciliation.ambiguous_batches
                else settled_balance(before, self.cost)
            )
            if after is not None:
                self.reconciliation.authoritative = (before, after)

        # A job whose frame never came back is a failure, not a silent None.
        return [
            r
            if r is not None
            else JobResult(index=i, ok=False, error="no result frame returned for this job")
            for i, r in enumerate(results)
        ]

    @staticmethod
    def _chunks(indices: list[int]) -> Iterable[list[int]]:
        for i in range(0, len(indices), _MAX_TASKS):
            yield indices[i : i + _MAX_TASKS]

    def _dispatch_all(
        self, units: list[tuple[PlanStep, list[int]]], results: list[JobResult | None]
    ) -> None:
        """Send every batch, overlapping the ones bound for different nodes.

        Batching fixed the number of requests; this fixes when they happen.
        Six nodes used to mean six round trips end to end, which on a mesh
        where the trip is the cost made the fleet no faster than its slowest
        link times its node count. They go to different machines, so there is
        nothing to serialise.
        """
        if not units:
            return
        if len(units) == 1:
            self._dispatch_logged(*units[0], results)
            return
        with ThreadPoolExecutor(max_workers=min(len(units), self.MAX_PARALLEL)) as pool:
            for future in [pool.submit(self._dispatch_logged, s, c, results) for s, c in units]:
                # `_dispatch` reports failure through `results` and does not
                # raise; this re-raises anything that escaped it anyway rather
                # than letting a silently dead thread look like success.
                future.result()

    def _post_batch(self, host: str, url: str, content: bytes, headers: dict[str, str]) -> Any:
        """POST one batch, retrying only where it provably never arrived.

        See ZAK-0014. A connect failure or a pool-acquire timeout means no
        request bytes were sent, so the batch cannot have run or been charged
        and re-sending it is safe. Anything after that (a read timeout, a
        dropped connection, any HTTP status) may have executed the pickled
        jobs, so it is surfaced to the caller instead of retried.
        """
        import httpx

        from zakuro.mesh import proxy_for
        from zakuro.processors._http_pool import (
            _get_default_ssl_context,
            is_client_patched,
            shared_client,
            shared_client_with_tls,
        )

        proxy = proxy_for(host)
        timeout_obj = httpx.Timeout(self.timeout)
        attempt = 0
        while True:
            attempt_started = time.monotonic()
            try:
                if is_client_patched():
                    with httpx.Client(
                        proxy=proxy,
                        timeout=self.timeout,
                        verify=_get_default_ssl_context(),
                    ) as client:
                        reply = client.post(url, content=content, headers=headers)
                else:
                    parts = urlsplit(url)
                    origin = f"{parts.scheme}://{parts.netloc}"
                    cert_dir = (
                        (os.environ.get("ZAKURO_CLIENT_CERT_DIR", "").strip() or None)
                        if parts.scheme.lower() == "https"
                        else None
                    )
                    if cert_dir is not None:
                        from zakuro.client_tls import require_client_ssl_context

                        client = shared_client_with_tls(
                            origin,
                            {},
                            proxy,
                            timeout_obj,
                            verify_key=cert_dir,
                            ssl_context_factory=require_client_ssl_context,
                        )
                    else:
                        client = shared_client(origin, {}, proxy, timeout_obj)
                    reply = client.post(url, content=content, headers=headers, timeout=self.timeout)
                self._batch_local.attempt_elapsed = time.monotonic() - attempt_started
                return reply
            except _NEVER_SENT:
                if attempt >= self.connect_retries:
                    raise
                # Exponential backoff with full jitter, so nodes that blip
                # together do not all come back together.
                time.sleep(random.uniform(0, self.retry_backoff * (2**attempt)))
                attempt += 1

    def _dispatch(
        self, step: PlanStep, indices: list[int], results: list[JobResult | None]
    ) -> None:
        from zakuro.mesh import api_key
        from zakuro.processors._payload import build_execute_payload
        from zakuro.security import ensure_secure_for_key
        from zakuro.wire.keys import wrap_payload

        # Pickle each distinct callable once per batch and embed it via
        # PrepickledFunction so workers with ZAKURO_FN_CACHE=1 hit their cache
        # across every job in the batch (and client encoding is ~5-10x faster).
        fn_cache: dict[int, bytes] = {}
        entries = []
        for i in indices:
            job = self.jobs[i]
            per_job = json.dumps(job.requirements).encode() if job.requirements else b""
            fn_id = id(job.func)
            func_bytes = fn_cache.get(fn_id)
            if func_bytes is None:
                func_bytes = cloudpickle.dumps(job.func)
                fn_cache[fn_id] = func_bytes
            raw_payload = build_execute_payload(func_bytes, job.args, job.kwargs)
            entries.append((i, per_job, wrap_payload(raw_payload)))

        batch_url = _endpoint_url(step.endpoint, "/execute/batch")
        host = _endpoint_host(step.endpoint)
        headers = {
            "Content-Type": "application/octet-stream",
            "X-Zakuro-Requirements": json.dumps(self._batch_requirements()),
        }
        key = api_key()
        if key:
            ensure_secure_for_key(batch_url)
            headers["Authorization"] = f"Bearer {key}"
        if step.node_id == "zc":
            headers["X-Zakuro-Placement"] = "mesh"
        if self._request_receipt:
            headers[WANT_RECEIPT_HEADER] = "1"

        body = _encode_request(entries)
        self._batch_local.attempt_elapsed = None
        started = time.monotonic()
        try:
            reply = self._post_batch(host, batch_url, body, headers)
        except Exception as exc:
            if not isinstance(exc, _NEVER_SENT):
                # Bytes may have been delivered and charged: never retried, and
                # flagged so callers reconcile before any manual retry (ZAK-0014).
                with self._lock:
                    self.reconciliation.ambiguous_batches.append(
                        f"{step.node_name}: {type(exc).__name__}"
                    )
            # One unreachable node must not lose the work every other node
            # already did. It used to: the exception escaped `run()` and took
            # the whole result set with it, including the batches that landed.
            for i in indices:
                results[i] = JobResult(
                    index=i,
                    ok=False,
                    error=f"{step.node_name} unreachable: {type(exc).__name__}: {exc}",
                )
            return

        if reply.status_code != 200:
            detail = reply.text[:160].strip()
            with self._lock:
                self.reconciliation.ambiguous_batches.append(
                    f"{step.node_name}: HTTP {reply.status_code}"
                )
            for i in indices:
                results[i] = JobResult(
                    index=i, ok=False, error=f"HTTP {reply.status_code}: {detail}"
                )
            return

        # A malformed header must not lose the results that came with it, so
        # every one of these is read defensively and independently.
        cost = _as_float(reply.headers.get("X-Zakuro-Cost")) or 0.0
        placed = reply.headers.get("X-Zakuro-Placement") == "mesh"
        charge_entries: list[Any] = []
        if placed:
            # zc placed it: one charge per node, from the node's own broker.
            try:
                charge_entries = json.loads(reply.headers.get("X-Zakuro-Charges") or "[]")
            except ValueError:
                charge_entries = []
            if not isinstance(charge_entries, list):
                charge_entries = []
            # Read defensively: an entry we do not understand costs that
            # charge, never the results that came with the reply.
            charges = [
                Charge(
                    node_name=str(entry.get("name") or ""),
                    batch_id=str(entry.get("batch_id") or ""),
                    jobs=int(_as_float(entry.get("jobs")) or 0),
                    cost=_as_float(entry.get("cost")) or 0.0,
                    remaining=_as_float(entry.get("remaining")),
                    service_ms=_as_float(entry.get("service_ms")),
                    at=time.time(),
                    worker=str(entry.get("worker")) if entry.get("worker") else None,
                    node_id=str(entry.get("node") or ""),
                )
                for entry in charge_entries
                if isinstance(entry, dict)
            ]
        else:
            charges = [
                Charge(
                    node_name=step.node_name,
                    batch_id=reply.headers.get("X-Zakuro-Batch-Id", ""),
                    jobs=len(indices),
                    cost=cost,
                    remaining=_as_float(reply.headers.get("X-Zakuro-Balance")),
                    service_ms=_as_float(reply.headers.get("X-Zakuro-Service-Ms")),
                    at=time.time(),
                    worker=reply.headers.get("X-Zakuro-Worker") or None,
                    node_id=step.node_id,
                )
            ]
        batch_receipts: list[Receipt] = []
        raw_receipt = reply.headers.get(RECEIPT_HEADER)
        if raw_receipt:
            parsed_receipt = parse_receipt_header(
                raw_receipt,
                node_name=step.node_name,
                node_id=step.node_id,
                batch_id=reply.headers.get("X-Zakuro-Batch-Id", ""),
            )
            if parsed_receipt is not None:
                batch_receipts.append(parsed_receipt)
        if placed:
            for entry in charge_entries:
                if not isinstance(entry, dict):
                    continue
                embedded = entry.get("receipt")
                if isinstance(embedded, (str, dict)):
                    parsed_embedded = parse_receipt_header(
                        embedded,
                        node_name=str(entry.get("name") or step.node_name),
                        node_id=str(entry.get("node") or step.node_id),
                        batch_id=str(entry.get("batch_id") or ""),
                    )
                    if parsed_embedded is not None:
                        batch_receipts.append(parsed_embedded)

        with self._lock:
            self.cost += cost
            self.reconciliation.charges.extend(charges)
            if batch_receipts:
                self.reconciliation.receipts.extend(batch_receipts)
        self._batch_local.outcome = (cost, charges)  # read by `_dispatch_logged`

        # Throughput is observed only where the SDK chose the node (a pinned
        # split); an unpinned batch was placed by zc. Only the attempt that
        # answered is timed, excluding failed pre-connect attempts and backoff
        # sleeps (ZAK-0014).
        if step.node_id != "zc" and OBSERVED is not None:
            attempt_elapsed = getattr(self._batch_local, "attempt_elapsed", None)
            elapsed = (
                attempt_elapsed
                if isinstance(attempt_elapsed, float)
                else (time.monotonic() - started)
            )
            OBSERVED.record(step.node_id, len(indices), elapsed)

        try:
            decoded_frames = _decode_results(reply.content)
        except (ValueError, struct.error) as exc:
            for i in indices:
                if results[i] is None:
                    results[i] = JobResult(
                        index=i,
                        ok=False,
                        error=f"malformed result frame from {step.node_name}: {exc}",
                    )
            return

        for job_id, ok, body in decoded_frames:
            if not (0 <= job_id < len(self.jobs)):
                continue  # a frame for a job we did not send
            if ok:
                try:
                    value = cloudpickle.loads(body)
                except Exception as exc:
                    results[job_id] = JobResult(
                        index=job_id, ok=False, error=f"undecodable result: {exc}"
                    )
                    continue
                if isinstance(value, BaseException):
                    # The worker answered, with the job's exception as its
                    # result: the job failed (a crashed process pool, say).
                    results[job_id] = JobResult(
                        index=job_id, ok=False, error=f"{type(value).__name__}: {value}"
                    )
                else:
                    results[job_id] = JobResult(index=job_id, ok=True, value=value)
            else:
                results[job_id] = JobResult(
                    index=job_id,
                    ok=False,
                    error=body.decode("utf-8", "replace")[:200] or "job failed",
                )

    def _balance(self, endpoint: str) -> float | None:
        """The account balance, from one broker, in one request.

        Used only by `reconcile_every`. The end-of-run reconciliation does not
        call this — it reads the balance off headers the replies already
        carried, which is why it is free.
        """
        from zakuro.mesh import api_key
        from zakuro.processors._http_pool import pooled_get
        from zakuro.security import ensure_secure_for_key

        key = api_key()
        if not key:
            return None
        url = _endpoint_url(endpoint, "/me")
        try:
            ensure_secure_for_key(url)
            reply = pooled_get(
                url,
                headers={"Authorization": f"Bearer {key}"},
                timeout=10.0,
            )
            if reply.status_code != 200:
                return None
            return _as_float(reply.json().get("balance"))
        except Exception:
            # An observation of the run must never be what fails it.
            return None

    def _batch_requirements(self) -> dict:
        from zakuro.processors.broker import DEFAULT_MEMORY_BYTES

        base = {
            "cpus": 0.1,
            "memory_bytes": DEFAULT_MEMORY_BYTES,
            "gpus": 0,
            "estimated_duration_secs": 1.0,
            "timeout_secs": float(self.timeout),
            # A cloudpickled payload runs only on the CPython major.minor that
            # built it; zc routes on this so a job never lands on a worker
            # whose interpreter would crash running it.
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
        }
        base.update(self.requirements)
        return base
