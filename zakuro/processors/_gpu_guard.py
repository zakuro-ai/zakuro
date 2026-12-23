"""Refuse a direct worker that has fewer GPUs than the ``Compute`` asks for."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from zakuro.processors.base import ProcessorConfig

#: TTL for verified worker GPU counts, keyed by transport, host and port.
_GPU_INFO_CACHE_TTL_SECONDS = 30.0
_GPU_INFO_CACHE_MAX_ENTRIES = 256
_GPU_INFO_CACHE_LOCK = threading.Lock()
_GPU_INFO_CACHE: dict[tuple[str, str, int], tuple[float, int]] = {}


def clear_gpu_info_cache() -> None:
    """Clear cached worker GPU capability entries (primarily for tests)."""
    with _GPU_INFO_CACHE_LOCK:
        _GPU_INFO_CACHE.clear()


def refuse_if_too_few_gpus(
    transport: str,
    config: ProcessorConfig,
    gpus: int,
    info: Callable[[], dict[str, Any]],
    *,
    propagate: tuple[type[Exception], ...] = (),
) -> None:
    """Fail loudly when the worker cannot provide what was asked for.

    This path talks to ONE worker directly, so there is no router to match
    a spec against a fleet -- and nothing was checking. `Compute(gpus=1)`
    therefore ran happily on a CPU-only worker and returned a perfectly
    normal-looking answer, which is the worst way to be wrong: the caller
    asked for a GPU, did not get one, and was not told.

    Only GPUs are enforced. CPUs and memory are shared and oversubscribed
    by design, so a shortfall there is scheduling pressure rather than a
    promise the worker cannot keep.

    An ``info`` error of a ``propagate`` type is raised; any other is ignored.
    """
    if gpus <= 0:
        return
    cache_key = (transport, config.host, config.port)
    now = time.monotonic()
    with _GPU_INFO_CACHE_LOCK:
        cached = _GPU_INFO_CACHE.get(cache_key)
        if (
            cached is not None
            and (now - cached[0]) < _GPU_INFO_CACHE_TTL_SECONDS
            and cached[1] >= gpus
        ):
            return
    try:
        reported = info()
    except propagate:
        raise
    except Exception:
        # An unreachable worker is the caller's next error anyway; do not
        # replace it with a confusing one about resources.
        return
    available = int((reported.get("resources") or {}).get("gpus_total", 0) or 0)
    with _GPU_INFO_CACHE_LOCK:
        if available > 0:
            if (
                cache_key not in _GPU_INFO_CACHE
                and len(_GPU_INFO_CACHE) >= _GPU_INFO_CACHE_MAX_ENTRIES
            ):
                _GPU_INFO_CACHE.pop(next(iter(_GPU_INFO_CACHE)))
            _GPU_INFO_CACHE[cache_key] = (time.monotonic(), available)
        else:
            _GPU_INFO_CACHE.pop(cache_key, None)
    if available < gpus:
        raise RuntimeError(
            f"This Compute asks for {gpus} GPU(s) but the worker at "
            f"{config.host}:{config.port} reports {available}. "
            "Running here would silently give you a CPU. Route through a broker "
            "(`zakuro.nodes()` and `Compute(uri=node.uri)`) so the request can be "
            "placed on a node that has one."
        )
