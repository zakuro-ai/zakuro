#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["zakuro-ai[worker]>=0.2.30"]
# ///
"""Reproduce Zakuro SDK results on Google Colab (via google-colab-cli) or locally.

One-shot execution on a fresh Google Colab VM (provisions VM, runs, tears down):

    uv tool install google-colab-cli
    colab run --timeout 0 examples/colab_repro.py

Run a single suite or tune benchmark parameters:

    colab run --timeout 0 examples/colab_repro.py --suite transport --requests 1000 --concurrency 16
    colab run --timeout 0 examples/colab_repro.py --suite quic

Keep the VM and download structured JSON results:

    colab run --keep -s zakuro-repro --timeout 0 examples/colab_repro.py --output-json /content/zakuro_repro.json
    colab download -s zakuro-repro /content/zakuro_repro.json ./zakuro_repro.json
    colab stop -s zakuro-repro

Run locally without Colab:

    uv run examples/colab_repro.py
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import platform
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

PRIME_LIMIT = 10_000_000
PRIME_CHUNKS = 40
KNOWN_PRIMES_BELOW_10M = 664_579


def _ensure_zakuro_installed(need_worker: bool = True) -> None:
    """Install ``zakuro-ai`` on a fresh Colab VM when not already present."""
    has_pkg = importlib.util.find_spec("zakuro") is not None
    has_worker = (
        shutil.which("zakuro-worker") is not None
        or Path(sys.executable).with_name("zakuro-worker").exists()
    )
    has_quic = importlib.util.find_spec("aioquic") is not None
    if has_pkg and (not need_worker or (has_worker and has_quic)):
        return

    spec = "zakuro-ai[worker]" if need_worker else "zakuro-ai"
    print(f"[setup] installing {spec} ...", flush=True)
    if shutil.which("uv"):
        cmd = ["uv", "pip", "install", "--system", "--quiet", spec]
    else:
        cmd = [sys.executable, "-m", "pip", "install", "--quiet", spec]
    subprocess.run(cmd, check=True)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    k = (len(ordered) - 1) * pct / 100.0
    lo = int(k)
    hi = min(lo + 1, len(ordered) - 1)
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo)


def _count_primes(lo: int, hi: int) -> int:
    """Segmented sieve executed on a remote Zakuro worker."""
    import math

    root = math.isqrt(hi - 1) + 1
    base = bytearray([1]) * root
    base[0:2] = b"\x00\x00"
    for p in range(2, math.isqrt(root - 1) + 1):
        if base[p]:
            base[p * p :: p] = bytes(len(range(p * p, root, p)))
    seg = bytearray([1]) * (hi - lo)
    for p in (i for i in range(2, root) if base[i]):
        start = max(p * p, (lo + p - 1) // p * p)
        seg[start - lo :: p] = bytes(len(range(start, hi, p)))
    for n in range(lo, min(2, hi)):
        seg[n - lo] = 0
    return sum(seg)


def run_quickstart() -> dict[str, Any]:
    """Verify standalone @zk.fn, @zk.cls, advisory hints, and memory enforcement."""
    import zakuro as zk

    prev = os.environ.get("ZAKURO_STANDALONE")
    os.environ["ZAKURO_STANDALONE"] = "force"
    try:

        @zk.fn
        def square(x: int) -> int:
            return x * x

        @zk.cls
        class CounterObj:
            def __init__(self, start: int = 0) -> None:
                self.value = start

            def increment(self, by: int = 1) -> int:
                self.value += by
                return self.value

        @zk.fn
        def observe_env() -> dict[str, str | None]:
            return {
                "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS"),
                "CUDA_VISIBLE_DEVICES": os.environ.get("CUDA_VISIBLE_DEVICES"),
            }

        sq = square.to(zk.Compute())(7)
        assert sq == 49, f"expected 49, got {sq}"

        counter = CounterObj.to(zk.Compute())(start=10)
        v1, v2 = counter.increment(), counter.increment(5)
        assert (v1, v2) == (11, 16), f"unexpected counter values {(v1, v2)}"

        advisory = observe_env.to(zk.Compute(cpus=2, gpus=0))()
        assert advisory["OMP_NUM_THREADS"] == "2"
        assert advisory["CUDA_VISIBLE_DEVICES"] == ""

        memory_refused = False
        try:
            square.to(zk.Compute(memory="2Gi"))(3)
        except RuntimeError:
            memory_refused = True
        assert memory_refused, "standalone mode must refuse explicit memory limits"

        return {
            "standalone": zk.is_standalone(),
            "square_7": sq,
            "counter_values": [v1, v2],
            "advisory_env": advisory,
            "memory_limit_refused": memory_refused,
        }
    finally:
        if prev is None:
            os.environ.pop("ZAKURO_STANDALONE", None)
        else:
            os.environ["ZAKURO_STANDALONE"] = prev


def run_workers() -> dict[str, Any]:
    """Verify cross-process remote execution, chaining, and stateful @zk.cls proxy."""
    import zakuro as zk

    @zk.fn
    def where_am_i(_: int) -> int:
        import os as _os

        return _os.getpid()

    @zk.fn
    def square(x: int) -> int:
        return x * x

    @zk.fn
    def add(a: int, b: int) -> int:
        return a + b

    @zk.cls
    class RemoteAccumulator:
        def __init__(self, start: int = 0) -> None:
            self.total = start

        def push(self, x: int) -> int:
            self.total += x
            return self.total

    w0 = zk.Worker.spawn(name="repro-w0", transport="http")
    w1 = zk.Worker.spawn(name="repro-w1", transport="http")
    try:
        driver_pid = os.getpid()
        pid0 = where_am_i.to(w0.compute(verify=False))(0)
        pid1 = where_am_i.to(w1.compute(verify=False))(1)
        assert pid0 != driver_pid and pid1 != driver_pid and pid0 != pid1

        chained = add.to(w1.compute(verify=False))(square.to(w0.compute(verify=False))(5), 3)
        assert chained == 28

        proxy = RemoteAccumulator.to(w0.compute(verify=False))(start=10)
        acc_vals = [proxy.push(4), proxy.push(6)]
        assert acc_vals == [14, 20]

        return {
            "driver_pid": driver_pid,
            "worker_pids": {"w0": pid0, "w1": pid1},
            "chained_result": chained,
            "remote_cls_values": acc_vals,
        }
    finally:
        for worker in (w0, w1):
            if worker.is_running:
                worker.stop()


def run_transport_benchmark(requests: int = 400, concurrency: int = 16) -> list[dict[str, Any]]:
    """Benchmark Direct HTTP (pooled), Direct QUIC (multiplexed), and ZKB1 Batch (`zk.Task`)."""
    import zakuro as zk
    from zakuro.worker import server as zk_server

    def _tiny(x: int) -> int:
        return x + 1

    prev_fn_cache = os.environ.get("ZAKURO_FN_CACHE")
    os.environ["ZAKURO_FN_CACHE"] = "1"
    rows: list[dict[str, Any]] = []
    http_workers = [zk.Worker.spawn(name=f"bench-http-{i}", transport="http") for i in range(3)]
    quic_worker = zk.Worker.spawn(name="bench-quic-0", transport="quic")
    try:
        # 1. Direct HTTP (pooled across 3 workers, dedicated Fn per worker)
        http_fns = [zk.fn(_tiny).to(w.compute(verify=False)) for w in http_workers]
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            # Warm per-thread keep-alive HTTP connections before timing.
            for fut in [
                pool.submit(http_fns[i % len(http_fns)], 0) for i in range(concurrency * 3)
            ]:
                assert fut.result() == 1

            http_lat: list[float] = []
            lock = threading.Lock()

            def _one_http(i: int) -> None:
                t0 = time.perf_counter()
                out = http_fns[i % len(http_fns)](i)
                dt_ms = (time.perf_counter() - t0) * 1000.0
                assert out == i + 1
                with lock:
                    http_lat.append(dt_ms)

            t_start = time.perf_counter()
            for fut in as_completed([pool.submit(_one_http, i) for i in range(requests)]):
                fut.result()
            http_elapsed = time.perf_counter() - t_start

        rows.append(
            {
                "transport": "http (pooled, 3 workers)",
                "requests": requests,
                "concurrency": concurrency,
                "elapsed_s": round(http_elapsed, 4),
                "rps": round(requests / max(http_elapsed, 1e-9), 1),
                "p50_ms": round(statistics.median(http_lat), 2),
                "p95_ms": round(_percentile(http_lat, 95), 2),
                "p99_ms": round(_percentile(http_lat, 99), 2),
            }
        )

        # 2. Direct QUIC (multiplexed streams over pooled connection)
        quic_fn = zk.fn(_tiny).to(quic_worker.compute(verify=False))
        assert quic_fn(0) == 1  # warm TLS 1.3 + QUIC handshake
        quic_conc = min(concurrency, 8)
        quic_lat: list[float] = []

        def _one_quic(i: int) -> None:
            t0 = time.perf_counter()
            out = quic_fn(i)
            dt_ms = (time.perf_counter() - t0) * 1000.0
            assert out == i + 1
            with lock:
                quic_lat.append(dt_ms)

        t_start = time.perf_counter()
        with ThreadPoolExecutor(max_workers=quic_conc) as pool:
            for fut in as_completed([pool.submit(_one_quic, i) for i in range(requests)]):
                fut.result()
        quic_elapsed = time.perf_counter() - t_start

        rows.append(
            {
                "transport": "quic (multiplexed)",
                "requests": requests,
                "concurrency": quic_conc,
                "elapsed_s": round(quic_elapsed, 4),
                "rps": round(requests / max(quic_elapsed, 1e-9), 1),
                "p50_ms": round(statistics.median(quic_lat), 2),
                "p95_ms": round(_percentile(quic_lat, 95), 2),
                "p99_ms": round(_percentile(quic_lat, 99), 2),
            }
        )

        # 3. Native ZKB1 binary batch (`zk.Task` -> POST /execute/batch, 1 trip/worker)
        if hasattr(zk_server, "_decode_zkb1_batch"):
            warm = zk.Task()
            for i in range(len(http_workers)):
                warm.add(_tiny, i)
            assert [r.value for r in warm.run(nodes=http_workers)] == [
                i + 1 for i in range(len(http_workers))
            ]

            t_start = time.perf_counter()
            batch_task = zk.Task()
            for i in range(requests):
                batch_task.add(_tiny, i)
            batch_res = batch_task.run(nodes=http_workers)
            batch_elapsed = time.perf_counter() - t_start
            assert [r.value for r in batch_res] == [i + 1 for i in range(requests)]
            batch_ms = round(batch_elapsed * 1000.0, 2)
            rows.append(
                {
                    "transport": "zkb1-batch (zk.Task, 3 workers)",
                    "requests": requests,
                    "concurrency": len(http_workers),
                    "elapsed_s": round(batch_elapsed, 4),
                    "rps": round(requests / max(batch_elapsed, 1e-9), 1),
                    "p50_ms": batch_ms,
                    "p95_ms": batch_ms,
                    "p99_ms": batch_ms,
                }
            )
    finally:
        for w in [*http_workers, quic_worker]:
            if w.is_running:
                w.stop()
        if prev_fn_cache is None:
            os.environ.pop("ZAKURO_FN_CACHE", None)
        else:
            os.environ["ZAKURO_FN_CACHE"] = prev_fn_cache
    return rows


def run_fault_tolerance() -> dict[str, Any]:
    """Kill one of three workers mid-job and verify zero lost chunks."""
    import zakuro as zk

    workers = [zk.Worker.spawn(name=f"ft-w{i}", transport="http") for i in range(3)]
    computes = [w.compute(verify=False) for w in workers]
    task = zk.fn(_count_primes)

    alive = [True, True, True]
    calls = Counter[int]()
    retries = 0
    victim = 1
    kill_at = PRIME_CHUNKS // 3
    step = PRIME_LIMIT // PRIME_CHUNKS
    total_primes = 0
    cursor = 0

    t0 = time.perf_counter()
    try:
        for chunk in range(PRIME_CHUNKS):
            if chunk == kill_at and workers[victim]._proc is not None:
                threading.Timer(0.002, workers[victim]._proc.kill).start()
            lo, hi = chunk * step, (chunk + 1) * step
            done = False
            for _ in range(len(workers)):
                candidates = [idx for idx, ok in enumerate(alive) if ok]
                if not candidates:
                    break
                idx = candidates[cursor % len(candidates)]
                cursor += 1
                try:
                    total_primes += task.to(computes[idx])(lo, hi)
                    calls[idx] += 1
                    done = True
                    break
                except Exception:
                    alive[idx] = False
                    retries += 1
            if not done:
                raise RuntimeError(f"chunk {chunk} failed on all workers")
        elapsed = time.perf_counter() - t0
    finally:
        for w in workers:
            if w.is_running:
                w.stop()

    assert total_primes == KNOWN_PRIMES_BELOW_10M, (
        f"prime mismatch: {total_primes} != {KNOWN_PRIMES_BELOW_10M}"
    )
    return {
        "limit": PRIME_LIMIT,
        "chunks": PRIME_CHUNKS,
        "primes_found": total_primes,
        "exact_match": total_primes == KNOWN_PRIMES_BELOW_10M,
        "retries": retries,
        "calls_per_worker": {f"w{i}": calls[i] for i in range(len(workers))},
        "elapsed_s": round(elapsed, 3),
    }


def run_quic_resilience() -> dict[str, Any]:
    """Prove ~5 s QUIC dead-worker detection, respawn recovery, and held-connection retry."""
    import cloudpickle

    import zakuro as zk
    from zakuro.processors.registry import get_processor

    @zk.fn
    def add(a: int, b: int) -> int:
        return a + b

    port = _free_port()
    w1 = zk.Worker.spawn(name="quic-r1", transport="quic", port=port)
    w2 = None
    w3 = None
    uri = w1.uri
    try:
        t0 = time.perf_counter()
        baseline_val = add.to(zk.Compute(uri=uri, verify=False))(40, 2)
        baseline_ms = (time.perf_counter() - t0) * 1000.0
        assert baseline_val == 42

        os.kill(w1.pid, signal.SIGKILL)
        time.sleep(0.3)

        t0 = time.perf_counter()
        try:
            add.to(zk.Compute(uri=uri, verify=False))(1, 1)
            raise AssertionError("expected ConnectionError against killed QUIC worker")
        except ConnectionError:
            detect_s = time.perf_counter() - t0

        w2 = zk.Worker.spawn(name="quic-r2", transport="quic", port=port)
        t0 = time.perf_counter()
        respawn_val = add.to(zk.Compute(uri=uri, verify=False))(40, 2)
        respawn_ms = (time.perf_counter() - t0) * 1000.0
        assert respawn_val == 42

        proc = get_processor(uri, zk.Compute(uri=uri, verify=False))
        proc.connect()
        try:
            assert proc.execute(cloudpickle.dumps(lambda: add(2, 3)), (), {}) == 5
            os.kill(w2.pid, signal.SIGKILL)
            time.sleep(0.3)
            w3 = zk.Worker.spawn(name="quic-r3", transport="quic", port=port)
            recovered = proc.execute(cloudpickle.dumps(lambda: add(10, 20)), (), {})
            assert recovered == 30
        finally:
            proc.disconnect()

        return {
            "baseline_ms": round(baseline_ms, 1),
            "dead_worker_detect_s": round(detect_s, 2),
            "post_respawn_ms": round(respawn_ms, 1),
            "held_connection_recovered": True,
        }
    finally:
        for w in (w1, w2, w3):
            if w is not None and w.is_running:
                w.stop()


def _print_summary(report: dict[str, Any]) -> None:
    env = report["environment"]
    print(
        f"\nZakuro {env['zakuro_version']} | Python {env['python']} | "
        f"{env['platform']} | CPUs: {env['cpus']}\n"
    )
    if "quickstart" in report:
        q = report["quickstart"]
        print(
            f"[quickstart] standalone={q['standalone']} square(7)={q['square_7']} "
            f"counter={q['counter_values']} memory_refused={q['memory_limit_refused']}"
        )
    if "workers" in report:
        w = report["workers"]
        print(
            f"[workers] driver_pid={w['driver_pid']} worker_pids={w['worker_pids']} "
            f"chained={w['chained_result']} remote_cls={w['remote_cls_values']}"
        )
    if "transport" in report:
        print(
            "\n| Transport | Requests | Concurrency | Throughput (rps) | p50 (ms) | p95 (ms) | p99 (ms) |"
        )
        print("|---|---:|---:|---:|---:|---:|---:|")
        for row in report["transport"]:
            print(
                f"| `{row['transport']}` | {row['requests']} | {row['concurrency']} | "
                f"{row['rps']:.1f} | {row['p50_ms']:.2f} | {row['p95_ms']:.2f} | {row['p99_ms']:.2f} |"
            )
    if "fault" in report:
        f = report["fault"]
        print(
            f"\n[fault-tolerance] primes<{f['limit']:,}={f['primes_found']:,} "
            f"(exact={f['exact_match']}) retries={f['retries']} "
            f"calls={f['calls_per_worker']} elapsed={f['elapsed_s']:.2f}s"
        )
    if "quic" in report:
        qr = report["quic"]
        print(
            f"[quic-resilience] baseline={qr['baseline_ms']:.1f}ms "
            f"dead_detect={qr['dead_worker_detect_s']:.2f}s "
            f"respawn={qr['post_respawn_ms']:.1f}ms "
            f"held_conn_recovered={qr['held_connection_recovered']}"
        )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Reproduce Zakuro SDK demos and benchmarks locally or via google-colab-cli."
    )
    parser.add_argument(
        "--suite",
        choices=("all", "quickstart", "workers", "transport", "fault", "quic"),
        default="all",
        help="Which reproduction suite to run (default: all).",
    )
    parser.add_argument(
        "--requests",
        type=int,
        default=400,
        help="Number of RPCs per transport for the transport benchmark (default: 400).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=16,
        help="Client thread concurrency for the transport benchmark (default: 16).",
    )
    parser.add_argument(
        "--output-json",
        type=Path,
        default=None,
        help="Optional path to write structured JSON results (downloadable via `colab download`).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    need_worker = args.suite != "quickstart"
    _ensure_zakuro_installed(need_worker=need_worker)

    import zakuro as zk

    report: dict[str, Any] = {
        "environment": {
            "zakuro_version": zk.__version__,
            "python": platform.python_version(),
            "platform": f"{platform.system()} {platform.machine()}",
            "cpus": os.cpu_count() or 1,
        }
    }

    suites = (
        ("quickstart", "workers", "transport", "fault", "quic")
        if args.suite == "all"
        else (args.suite,)
    )
    for name in suites:
        print(f"==> running suite: {name}", flush=True)
        if name == "quickstart":
            report["quickstart"] = run_quickstart()
        elif name == "workers":
            report["workers"] = run_workers()
        elif name == "transport":
            report["transport"] = run_transport_benchmark(
                requests=args.requests, concurrency=args.concurrency
            )
        elif name == "fault":
            report["fault"] = run_fault_tolerance()
        elif name == "quic":
            report["quic"] = run_quic_resilience()

    _print_summary(report)

    if args.output_json is not None:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"\nWrote JSON report to {args.output_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
