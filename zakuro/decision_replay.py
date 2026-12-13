"""Structured replay of allocator decision logs (JSONL)."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class WorkerReplayStats:
    """Per-worker aggregate from a decision-log replay (#222)."""

    idx: int
    picks: int = 0
    ok: int = 0
    failed: int = 0
    # Sum of observed latencies for OK dispatches — used to derive the mean.
    _actual_sum: float = 0.0
    _actual_n: int = 0

    @property
    def failure_rate(self) -> float:
        return self.failed / self.picks if self.picks else 0.0

    @property
    def mean_actual_secs(self) -> float | None:
        return self._actual_sum / self._actual_n if self._actual_n else None


@dataclass
class DecisionReplay:
    """Structured summary of an allocator decision log (#222, NF1).

    Produced by :func:`replay_decisions`. Aggregates a JSONL decision log
    into per-worker pick/failure counts and an allocator calibration estimate,
    without holding every record in memory unless ``keep_records=True``.
    """

    path: str
    schema: str | None = None
    total: int = 0
    ok: int = 0
    failed: int = 0
    dropped: int = 0
    workers: dict[int, WorkerReplayStats] = field(default_factory=dict)
    fn_counts: dict[str, int] = field(default_factory=dict)
    t_start: float | None = None
    t_end: float | None = None
    # Running sums for the calibration estimate (expected vs actual seconds).
    _expected_sum: float = 0.0
    _actual_sum: float = 0.0
    _abs_error_sum: float = 0.0
    _calib_n: int = 0
    records: list[dict[str, Any]] = field(default_factory=list)
    # Lazily-built :func:`zakuro.replay.summarize_decisions` dict backing the
    # mapping interface below (``replay["task_batches"]`` etc.).
    _summary: dict[str, Any] | None = field(default=None, repr=False, compare=False)

    def _summary_dict(self) -> dict[str, Any]:
        if self._summary is None:
            from zakuro.replay import load_decisions, summarize_decisions

            self._summary = summarize_decisions(load_decisions(self.path))
        return self._summary

    def __getitem__(self, key: str) -> Any:
        return self._summary_dict()[key]

    def __contains__(self, key: object) -> bool:
        return key in self._summary_dict()

    def get(self, key: str, default: Any = None) -> Any:
        return self._summary_dict().get(key, default)

    def keys(self) -> Any:
        return self._summary_dict().keys()

    @property
    def mean_expected_secs(self) -> float | None:
        return self._expected_sum / self._calib_n if self._calib_n else None

    @property
    def mean_actual_secs(self) -> float | None:
        return self._actual_sum / self._calib_n if self._calib_n else None

    @property
    def calibration_error_secs(self) -> float | None:
        """Mean absolute error between the allocator estimate and reality."""
        return self._abs_error_sum / self._calib_n if self._calib_n else None

    @property
    def duration_secs(self) -> float | None:
        if self.t_start is None or self.t_end is None:
            return None
        return self.t_end - self.t_start

    def summary(self) -> str:
        """Human-readable multi-line summary for ``zakuro allocator replay``."""
        lines = [
            f"Decision log: {self.path}",
            f"  schema={self.schema}  records={self.total}  "
            f"ok={self.ok}  failed={self.failed}  dropped={self.dropped}",
        ]
        dur = self.duration_secs
        if dur is not None:
            lines.append(f"  span={dur:.1f}s")
        me, ma, ce = (
            self.mean_expected_secs,
            self.mean_actual_secs,
            self.calibration_error_secs,
        )
        if ce is not None and me is not None and ma is not None:
            lines.append(
                f"  calibration: expected={me:.4f}s  actual={ma:.4f}s  mean_abs_error={ce:.4f}s"
            )
        lines.append("  workers:")
        for idx in sorted(self.workers):
            w = self.workers[idx]
            ma_w = w.mean_actual_secs
            ma_str = f"{ma_w:.4f}s" if ma_w is not None else "n/a"
            lines.append(
                f"    [{idx}] picks={w.picks}  ok={w.ok}  failed={w.failed}  "
                f"fail_rate={w.failure_rate:.1%}  mean_actual={ma_str}"
            )
        if self.fn_counts:
            fns = ", ".join(f"{k}×{v}" for k, v in sorted(self.fn_counts.items()))
            lines.append(f"  fns: {fns}")
        return "\n".join(lines)


def _iter_decision_records(path: Path) -> Iterator[dict[str, Any]]:
    """Yield parsed JSON objects from a decision-log JSONL file."""
    with open(path, encoding="utf-8") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                yield obj


def replay_decisions(path: str | Path, *, keep_records: bool = False) -> DecisionReplay:
    """Replay an allocator decision log into a :class:`DecisionReplay` summary."""
    log_path = Path(path).expanduser()
    if not log_path.exists():
        raise FileNotFoundError(f"decision log not found: {log_path}")

    replay = DecisionReplay(path=str(log_path))
    for rec in _iter_decision_records(log_path):
        if rec.get("kind", "adaptive") != "adaptive":
            continue
        replay.total += 1
        if replay.schema is None:
            replay.schema = rec.get("schema")
        if keep_records:
            replay.records.append(rec)

        t = rec.get("t")
        if isinstance(t, (int, float)):
            replay.t_start = t if replay.t_start is None else min(replay.t_start, t)
            replay.t_end = t if replay.t_end is None else max(replay.t_end, t)

        dropped = rec.get("dropped_since_last")
        if isinstance(dropped, int):
            replay.dropped += dropped

        fn_name = rec.get("fn")
        if isinstance(fn_name, str):
            replay.fn_counts[fn_name] = replay.fn_counts.get(fn_name, 0) + 1

        ok = bool(rec.get("ok"))
        replay.ok += int(ok)
        replay.failed += int(not ok)

        idx = rec.get("picked")
        if isinstance(idx, int):
            w = replay.workers.get(idx)
            if w is None:
                w = replay.workers[idx] = WorkerReplayStats(idx=idx)
            w.picks += 1
            w.ok += int(ok)
            w.failed += int(not ok)

        raw_expected = rec.get("expected_secs")
        raw_actual = rec.get("actual_secs")
        actual: float | None = (
            float(raw_actual)
            if isinstance(raw_actual, (int, float)) and math.isfinite(raw_actual)
            else None
        )
        expected: float | None = (
            float(raw_expected)
            if isinstance(raw_expected, (int, float)) and math.isfinite(raw_expected)
            else None
        )
        if ok and isinstance(idx, int) and actual is not None:
            w = replay.workers[idx]
            w._actual_sum += actual
            w._actual_n += 1
        if ok and expected is not None and actual is not None:
            replay._expected_sum += expected
            replay._actual_sum += actual
            replay._abs_error_sum += abs(actual - expected)
            replay._calib_n += 1

    return replay


__all__ = ["DecisionReplay", "WorkerReplayStats", "replay_decisions"]
