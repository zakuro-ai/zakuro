"""The rate card a worker prices itself with when its owner set no price."""

from __future__ import annotations

from zakuro.worker.pricing import (
    FALLBACK_YEN_PER_HOUR,
    GIB,
    OTHER_GPU_YEN_PER_HOUR,
    advertised_price,
    gpu_rate,
    hardware_price,
)


def test_a_32_thread_box_with_a_2080_ti() -> None:
    # 32 x 2.8 + 20 x 0.5 + 20 = 119.6 -> 120; with 27 GiB it is 123.1 -> 123.
    assert hardware_price(32, 20 * GIB, 1, "NVIDIA GeForce RTX 2080 Ti") == 120.0
    assert hardware_price(32, 27 * GIB, 1, "NVIDIA GeForce RTX 2080 Ti") == 123.0


def test_a_ten_thread_mac_with_3_gib_rounds_half_up_to_30() -> None:
    # 28 + 1.5 = 29.5, rounded half up. Python's round() gives the even 30 here
    # by luck; math.floor(x + 0.5) gives 30 for every .5 case.
    assert hardware_price(10, 3 * GIB, 0, None) == 30.0


def test_an_owner_price_wins_over_the_hardware_price() -> None:
    assert advertised_price("1.25", 123.0) == 1.25
    assert advertised_price("   ", 123.0) == 123.0
    assert advertised_price(None, 123.0) == 123.0


def test_an_unknown_gpu_costs_the_other_gpu_rate() -> None:
    assert gpu_rate("NVIDIA H100 80GB HBM3") == OTHER_GPU_YEN_PER_HOUR == 20.0
    assert gpu_rate(None) == 20.0


def test_gpu_rates_match_case_insensitively_and_count_every_card() -> None:
    assert gpu_rate("nvidia geforce rtx 4090") == 51.0
    assert gpu_rate("Quadro P620") == 3.0
    assert gpu_rate("Apple M2 Pro") == 8.0
    two = hardware_price(8, 32 * GIB, 2, "NVIDIA GeForce RTX 3090")
    assert two == 104.0  # 22.4 + 16 + 66 = 104.4


def test_unreadable_hardware_falls_back_to_a_flat_price() -> None:
    assert hardware_price(None, 8 * GIB) == FALLBACK_YEN_PER_HOUR == 30.0
    assert hardware_price(4, None) == 30.0
    assert hardware_price(0, 8 * GIB) == 30.0


def test_a_tiny_worker_still_asks_at_least_one_yen() -> None:
    assert hardware_price(1, 1) == 3.0
    assert hardware_price(1, 1) >= 1.0
