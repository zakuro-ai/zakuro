"""What a worker says about itself, over HTTP (``/info``) and QUIC (the INFO op)."""

from __future__ import annotations

import asyncio
import contextlib
import multiprocessing
import os
import platform
import shutil
import subprocess
import time
from typing import Any

from zakuro import __version__

GpuInfo = tuple[int, str | None, int | None]

# When nvidia-smi was asked and what it said (gpu count, model, VRAM in GiB).
# GPUs found stand for the process; a probe that found none (no driver yet, no
# nvidia-smi) is asked again once _GPU_RETRY_SECS have passed.
_GPU_PROBE: tuple[float, GpuInfo] | None = None
_GPU_RETRY_SECS = 60.0


def probe_gpus() -> GpuInfo:
    gpus, gpu_model, gpu_vram_gb = 0, None, None
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            lines = [line.strip() for line in result.stdout.strip().split("\n") if line.strip()]
            gpus = len(lines)
            if lines:
                parts = lines[0].split(", ", 1)
                gpu_model = parts[0].strip()
                if len(parts) > 1:
                    with contextlib.suppress(ValueError):
                        gpu_vram_gb = int(parts[1].strip()) // 1024
    except Exception:
        pass
    return gpus, gpu_model, gpu_vram_gb


async def gpu_info() -> GpuInfo:
    """The broker re-probes /info every few seconds. nvidia-smi is a process
    that takes tens of milliseconds on a GPU host, and ran on the event loop
    each time, every job on this worker waiting behind it: it now runs on a
    thread, and only until it has found the GPUs."""
    global _GPU_PROBE
    now = time.monotonic()
    if _GPU_PROBE is not None:
        asked_at, found = _GPU_PROBE
        if found[0] > 0 or now - asked_at < _GPU_RETRY_SECS:
            return found
    found = await asyncio.to_thread(probe_gpus)
    _GPU_PROBE = (now, found)
    return found


def worker_info(gpu_info: GpuInfo) -> dict[str, Any]:
    """The worker's name, resources, hardware and price, for broker discovery."""
    cpus = multiprocessing.cpu_count()

    # Memory info
    try:
        import psutil

        vm = psutil.virtual_memory()
        memory_total = vm.total
        memory_available = vm.available
    except ImportError:  # pragma: no cover - psutil ships with the [worker] extra
        memory_total = 8 * 1024 * 1024 * 1024
        memory_available = memory_total

    gpus, gpu_model, gpu_vram_gb = gpu_info

    # CPU model
    cpu_model = platform.processor() or platform.machine() or None

    # Available storage on root filesystem
    storage_gb_available = None
    with contextlib.suppress(Exception):
        storage_gb_available = shutil.disk_usage("/").free // (1024**3)

    return {
        "name": os.environ.get("ZAKURO_WORKER_NAME", f"worker-{platform.node()}"),
        "worker_type": os.environ.get("ZAKURO_WORKER_TYPE", "zakuro"),
        "version": __version__,
        # The interpreter that will actually run the job (zc#327).
        #
        # A cloudpickled function carries raw CPython bytecode, and opcode
        # numbers are renumbered between minor versions -- LOAD_FAST is 124 up
        # to 3.12 and 85 from 3.13. A worker on a different minor version than
        # the payload was built for therefore answers EVERY request with
        # `SystemError: unknown opcode`, while being completely healthy.
        #
        # A worker record advertises CPUs, RAM and GPUs but never said this, so
        # a broker could not tell that a worker was incapable of running a
        # given payload and routed to it anyway. Measured on a ten-node mesh:
        # four workers on 3.13.9, the rest on 3.12.3, and 13 of 19 requests
        # failing with nothing wrong on either side.
        "python_version": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "resources": {
            "cpus_total": float(cpus),
            "cpus_available": float(cpus),
            "memory_total": memory_total,
            "memory_available": memory_available,
            "gpus_total": gpus,
            "gpus_available": gpus,
        },
        "hardware": {
            "cpu_model": cpu_model,
            "gpu_model": gpu_model,
            "gpu_vram_gb": gpu_vram_gb,
            "storage_gb": storage_gb_available,
        },
        "pricing": {
            "price_per_hour": float(os.environ.get("ZAKURO_PRICE_PER_HOUR") or "540"),
            "min_charge": float(os.environ.get("ZAKURO_MIN_CHARGE") or "0.15"),
        },
        "tags": [
            t.strip() for t in os.environ.get("ZAKURO_WORKER_TAGS", "").split(",") if t.strip()
        ],
    }
