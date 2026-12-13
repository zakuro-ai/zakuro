#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["zakuro-ai[worker]>=0.2.24"]
# ///
"""Zakuro in one command: kill a worker mid-job and lose nothing.

    uv run demo.py           # from a fresh clone; installs zakuro-ai from PyPI

Starts three Zakuro workers on this machine, then counts the primes below
100,000,000 by sending 200 chunks of the range across them, one call at a time.
A third of the way in, one worker is killed outright (no warning, no clean
shutdown). The client catches the failed call, retries it on a surviving worker,
and removes the dead worker from rotation. The demo then checks the final count
against the known answer, 5,761,455.

No GPU, no Docker, no account: three local worker processes on loopback.
"""
from __future__ import annotations

import sys
import threading
import time

import zakuro as zk

LIMIT, CHUNKS = 100_000_000, 200
KNOWN_ANSWER = 5_761_455  # number of primes below 10^8
KILL_AT_CHUNK = CHUNKS // 3
REPO = "https://github.com/zakuro-ai/zakuro"


def count_primes(lo: int, hi: int) -> int:
    """Primes in [lo, hi), by a segmented sieve. Runs on a Zakuro worker."""
    import math

    root = math.isqrt(hi - 1) + 1
    base = bytearray([1]) * root
    base[0:2] = b"\x00\x00"
    for p in range(2, math.isqrt(root - 1) + 1):
        if base[p]:
            base[p * p::p] = bytes(len(range(p * p, root, p)))
    seg = bytearray([1]) * (hi - lo)
    for p in (i for i in range(2, root) if base[i]):
        start = max(p * p, (lo + p - 1) // p * p)
        seg[start - lo::p] = bytes(len(range(start, hi, p)))
    for n in range(lo, min(2, hi)):
        seg[n - lo] = 0
    return sum(seg)


def bar(n: int, total: int, width: int = 24) -> str:
    filled = round(width * n / total) if total else 0
    return "#" * filled + "." * (width - filled)


def main() -> int:
    print("\nStarting 3 Zakuro workers on this machine ...")
    workers = [zk.Worker.spawn(name=f"worker-{i}") for i in range(3)]
    computes = [w.compute(verify=False) for w in workers]
    for i, w in enumerate(workers):
        print(f"  worker-{i}  pid {w.pid:<7} {w.uri}")

    task = zk.fn(count_primes)
    alive = [True] * len(workers)
    calls = [0] * len(workers)
    failures = [0] * len(workers)

    victim = 1
    step = LIMIT // CHUNKS
    total = 0
    failed = 0
    cursor = 0
    t0 = time.perf_counter()
    print(f"\nCounting primes below {LIMIT:,} in {CHUNKS} chunks; "
          f"worker-{victim} gets killed at chunk {KILL_AT_CHUNK}.\n")
    try:
        for i in range(CHUNKS):
            if i == KILL_AT_CHUNK:
                # Kill it from another thread a moment after the next call goes out,
                # so it can die with work in flight -- the worst case.
                threading.Timer(0.005, workers[victim]._proc.kill).start()
                print(f"  !! killing worker-{victim} (pid {workers[victim].pid}) mid-job\n")
            lo, hi = i * step, (i + 1) * step
            done = False
            last_exc: Exception | None = None
            for _ in range(len(workers)):
                candidates = [idx for idx, ok in enumerate(alive) if ok]
                if not candidates:
                    break
                idx = candidates[cursor % len(candidates)]
                cursor += 1
                try:
                    total += task.to(computes[idx])(lo, hi)
                    calls[idx] += 1
                    done = True
                    break
                except Exception as exc:
                    failures[idx] += 1
                    alive[idx] = False
                    last_exc = exc
            if not done:
                failed += 1
                print(f"  chunk {i} FAILED: {last_exc!r}")
            if (i + 1) % 25 == 0:
                per = "   ".join(
                    f"w{j} {calls[j]:>3}{' (down)' if not alive[j] else ''}"
                    for j in range(len(workers)))
                print(f"  {i + 1:>3}/{CHUNKS} [{bar(i + 1, CHUNKS)}]   calls sent: {per}")
        elapsed = time.perf_counter() - t0
    finally:
        for w in workers:
            if w.is_running:
                w.stop()

    calls_after_kill_note = (
        f"{failures[victim]} call(s) hit the dead worker and were resent elsewhere"
        if failures[victim] else "the next call was already routed elsewhere"
    )
    ok = total == KNOWN_ANSWER and failed == 0
    print(f"\n  primes below {LIMIT:,}: {total:,}  (known answer {KNOWN_ANSWER:,}) "
          f"{'-- correct' if total == KNOWN_ANSWER else '-- WRONG'}")
    print(f"  {CHUNKS - failed}/{CHUNKS} calls succeeded, {failed} lost; "
          f"{calls_after_kill_note}")
    print(f"  worker-{victim} marked down; finished in {elapsed:.1f} s\n")

    print("The Zakuro part of demo.py:\n")
    print("    worker = zk.Worker.spawn()")
    print("    total += zk.fn(count_primes).to(worker.compute(verify=False))(lo, hi)\n")
    print("To spread work across machines: https://docs.zakuro-ai.com/guides/choosing-a-transport")
    print(f"\nIf this was useful, a star on {REPO} helps others find it,")
    print("and it's the easiest way to follow what we ship next.\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
