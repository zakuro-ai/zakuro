"""What a worker asks per hour when its owner set no price.

A worker used to advertise a flat ¥540/h whatever it ran on: ¥540 for a
one-core container and for a 32-thread GPU box alike. A worker with no
``ZAKURO_PRICE_PER_HOUR`` now prices itself from its hardware, at market
rates (yen per hour, at ¥150/$, from the providers' official prices on
2026-11-29):

* CPU, per thread: ¥2.8. Vultr Optimized plans imply about ¥2.8; AWS Tokyo
  on-demand (c7i/m7i/r7i) about ¥7.2.
* Memory, per GiB: ¥0.5. Vultr about ¥0.49; AWS Tokyo about ¥0.59.
* GPU, per card, at RunPod Community Cloud prices: RTX 4090 ¥51, RTX 3090
  ¥33. Cards none of them list are scaled from the 3090 by throughput:
  RTX 2080 Ti ¥20, GTX 1070 ¥8, Quadro P620 ¥3. Apple GPUs ¥8. Any other
  GPU ¥20.

An explicit ``ZAKURO_PRICE_PER_HOUR`` always wins. Pure functions only.
"""

from __future__ import annotations

import math

YEN_PER_THREAD_HOUR = 2.8
YEN_PER_GIB_HOUR = 0.5

#: (substring of the model name, lower case) -> yen per card-hour. First match wins.
GPU_YEN_PER_HOUR: tuple[tuple[str, float], ...] = (
    ("4090", 51.0),
    ("3090", 33.0),
    ("2080 ti", 20.0),
    ("1070", 8.0),
    ("p620", 3.0),
    ("apple", 8.0),
)
#: A GPU the table does not name.
OTHER_GPU_YEN_PER_HOUR = 20.0

#: What a worker asks when it cannot read its own hardware.
FALLBACK_YEN_PER_HOUR = 30.0

GIB = 1024**3


def gpu_rate(model: str | None) -> float:
    """Yen per hour for one card of ``model``, matched case-insensitively."""
    name = (model or "").lower()
    for needle, rate in GPU_YEN_PER_HOUR:
        if needle in name:
            return rate
    return OTHER_GPU_YEN_PER_HOUR


def hardware_price(
    cpus: int | None,
    memory_bytes: int | None,
    gpus: int = 0,
    gpu_model: str | None = None,
) -> float:
    """Whole yen per hour for this hardware, at least ¥1.

    ``FALLBACK_YEN_PER_HOUR`` when the CPU count or the memory is unknown.
    Rounds half up (``math.floor(x + 0.5)``), so ¥29.5 is ¥30 on every Python
    rather than banker's-rounded to an even number.
    """
    if not cpus or cpus <= 0 or memory_bytes is None or memory_bytes <= 0:
        return FALLBACK_YEN_PER_HOUR
    raw = cpus * YEN_PER_THREAD_HOUR + memory_bytes / GIB * YEN_PER_GIB_HOUR
    if gpus > 0:
        raw += gpus * gpu_rate(gpu_model)
    return float(max(1, math.floor(raw + 0.5)))


def advertised_price(env_value: str | None, hardware: float) -> float:
    """The owner's ``ZAKURO_PRICE_PER_HOUR`` when set (and not blank), else
    the hardware price."""
    if env_value is not None and env_value.strip():
        return float(env_value)
    return hardware
