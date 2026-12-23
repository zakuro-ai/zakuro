"""Tests for the v0.2 chunk reassembler (#175 Phase 2)."""

from __future__ import annotations

import pytest

from zakuro.wire import WIRE_VERSION_V2, ChunkFrame
from zakuro.wire.streaming import (
    ChunkBufferOverflow,
    ChunkOrderError,
    ChunkReassembler,
    DuplicateLastChunk,
)


def _chunk(stream_id: int, seq: int, payload: bytes, *, last: bool = False) -> ChunkFrame:
    return ChunkFrame(
        version=WIRE_VERSION_V2,
        stream_id=stream_id,
        seq=seq,
        last=last,
        bytes_=payload,
    )


# ---- happy path -------------------------------------------------------------


def test_single_chunk_stream_returns_payload() -> None:
    r = ChunkReassembler()
    out = r.feed(_chunk(stream_id=1, seq=0, payload=b"hello", last=True))
    assert out == b"hello"
    assert r.active_streams == 0


def test_multi_chunk_round_trip_concatenates_in_seq_order() -> None:
    r = ChunkReassembler()
    payload = b"the quick brown fox jumps over the lazy dog" * 10
    chunks: list[ChunkFrame] = []
    for i in range(0, len(payload), 50):
        slice_ = payload[i : i + 50]
        is_last = i + 50 >= len(payload)
        chunks.append(_chunk(stream_id=99, seq=i // 50, payload=slice_, last=is_last))

    out = None
    for c in chunks:
        out = r.feed(c)
    assert out == payload
    assert r.active_streams == 0


def test_intermediate_chunks_return_none() -> None:
    r = ChunkReassembler()
    assert r.feed(_chunk(1, 0, b"a")) is None
    assert r.feed(_chunk(1, 1, b"b")) is None
    assert r.active_streams == 1
    out = r.feed(_chunk(1, 2, b"c", last=True))
    assert out == b"abc"
    assert r.active_streams == 0


def test_concurrent_streams_isolated() -> None:
    r = ChunkReassembler()
    assert r.feed(_chunk(stream_id=10, seq=0, payload=b"AAA")) is None
    assert r.feed(_chunk(stream_id=20, seq=0, payload=b"XXX")) is None
    assert r.active_streams == 2
    out_a = r.feed(_chunk(stream_id=10, seq=1, payload=b"BBB", last=True))
    out_b = r.feed(_chunk(stream_id=20, seq=1, payload=b"YYY", last=True))
    assert out_a == b"AAABBB"
    assert out_b == b"XXXYYY"


# ---- error paths ------------------------------------------------------------


def test_out_of_order_chunk_rejected_and_drops_stream() -> None:
    r = ChunkReassembler()
    assert r.feed(_chunk(1, 0, b"a")) is None
    with pytest.raises(ChunkOrderError, match="expected seq=1"):
        r.feed(_chunk(1, 5, b"e"))
    # Stream is dropped so an attacker can't keep retrying with wrong seqs.
    assert r.active_streams == 0


def test_skipping_seq_0_rejected() -> None:
    r = ChunkReassembler()
    with pytest.raises(ChunkOrderError, match="expected seq=0"):
        r.feed(_chunk(1, 3, b"x"))
    assert r.active_streams == 0


def test_buffer_overflow_drops_stream() -> None:
    r = ChunkReassembler(max_stream_bytes=100)
    assert r.feed(_chunk(1, 0, b"x" * 40)) is None
    assert r.feed(_chunk(1, 1, b"y" * 40)) is None
    with pytest.raises(ChunkBufferOverflow, match="exceeded"):
        r.feed(_chunk(1, 2, b"z" * 40))
    assert r.active_streams == 0


def test_duplicate_last_raises() -> None:
    r = ChunkReassembler()
    out = r.feed(_chunk(1, 0, b"a", last=True))
    assert out == b"a"
    # Replaying the exact single-chunk last=True frame or sending any trailing
    # chunk for the completed stream_id raises DuplicateLastChunk instead of
    # silently re-executing the job.
    with pytest.raises(DuplicateLastChunk, match="already terminated"):
        r.feed(_chunk(1, 0, b"a", last=True))
    with pytest.raises(DuplicateLastChunk, match="already terminated"):
        r.feed(_chunk(1, 5, b"b", last=True))


def test_multi_chunk_duplicate_last_raises_and_expires_after_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_clock = [100.0]
    monkeypatch.setattr("zakuro.wire.streaming.time.monotonic", lambda: fake_clock[0])

    r = ChunkReassembler(stream_timeout=5.0)
    assert r.feed(_chunk(7, 0, b"hi")) is None
    assert r.feed(_chunk(7, 1, b"!", last=True)) == b"hi!"
    assert r.total_bytes == 0

    with pytest.raises(DuplicateLastChunk, match="already terminated"):
        r.feed(_chunk(7, 0, b"hi", last=True))
    with pytest.raises(DuplicateLastChunk, match="already terminated"):
        r.feed(_chunk(7, 1, b"!", last=True))

    # Once the tombstone TTL elapses, stream_id=7 may be cleanly reused.
    fake_clock[0] += 6.0
    assert r.feed(_chunk(7, 0, b"fresh", last=True)) == b"fresh"


def test_closed_stream_tombstone_table_is_bounded() -> None:
    r = ChunkReassembler(max_closed_streams=4)
    for sid in range(1, 10):
        assert r.feed(_chunk(sid, 0, b"x", last=True)) == b"x"
    assert len(r._closed_streams) == 4
    # Most recent 4 are still tombstoned; oldest evicted.
    with pytest.raises(DuplicateLastChunk):
        r.feed(_chunk(9, 0, b"x", last=True))
    assert r.feed(_chunk(1, 0, b"reused", last=True)) == b"reused"


def test_max_active_streams_cap_prevents_stream_flood() -> None:
    r = ChunkReassembler(max_active_streams=3)
    for sid in range(3):
        assert r.feed(_chunk(sid, 0, b"a")) is None
    assert r.active_streams == 3
    with pytest.raises(ChunkBufferOverflow, match="active stream limit"):
        r.feed(_chunk(99, 0, b"b"))
    assert r.active_streams == 3
    # Completing one stream frees capacity for a new stream.
    assert r.feed(_chunk(0, 1, b"z", last=True)) == b"az"
    assert r.feed(_chunk(99, 0, b"b")) is None
    assert r.active_streams == 3


def test_max_total_bytes_cap_across_streams_and_accounting_invariant() -> None:
    r = ChunkReassembler(max_stream_bytes=100, max_total_bytes=150)
    assert r.feed(_chunk(1, 0, b"a" * 60)) is None
    assert r.feed(_chunk(2, 0, b"b" * 60)) is None
    assert r.total_bytes == 120
    # Stream 3 pushes aggregate over 150 even though stream 3 itself is < 100.
    with pytest.raises(ChunkBufferOverflow, match="total buffered bytes"):
        r.feed(_chunk(3, 0, b"c" * 40))
    assert r.active_streams == 2
    assert r.total_bytes == 120
    # Overflowing an existing stream drops it and reclaims its bytes.
    with pytest.raises(ChunkBufferOverflow, match="total buffered bytes"):
        r.feed(_chunk(2, 1, b"d" * 40))
    assert r.active_streams == 1
    assert r.total_bytes == 60
    # Dropping and completing keep total_bytes exact.
    assert r.feed(_chunk(1, 1, b"e" * 10, last=True)) == b"a" * 60 + b"e" * 10
    assert r.total_bytes == 0


def test_lru_ordering_preserves_active_streams_during_gc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_clock = [100.0]
    monkeypatch.setattr("zakuro.wire.streaming.time.monotonic", lambda: fake_clock[0])

    r = ChunkReassembler(stream_timeout=5.0)
    r.feed(_chunk(1, 0, b"s1"))
    fake_clock[0] = 102.0
    r.feed(_chunk(2, 0, b"s2"))
    # Refresh stream 1 at t=104; now stream 2 (t=102) is oldest and stream 1 (t=104) is newest.
    fake_clock[0] = 104.0
    r.feed(_chunk(1, 1, b"-more"))
    fake_clock[0] = 107.5  # cutoff = 102.5 -> stream 2 stale, stream 1 fresh
    assert r.gc() == 1
    assert r.active_streams == 1
    assert r.total_bytes == len(b"s1-more")
    assert r.feed(_chunk(1, 2, b"!", last=True)) == b"s1-more!"
    assert r.total_bytes == 0


# ---- timeout / gc -----------------------------------------------------------


def test_gc_reaps_stale_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    r = ChunkReassembler(stream_timeout=1.0)
    # First chunk arrives "now". Override the monotonic clock to fast-
    # forward past the timeout and trigger gc.
    fake_clock = [100.0]
    monkeypatch.setattr("zakuro.wire.streaming.time.monotonic", lambda: fake_clock[0])

    r.feed(_chunk(1, 0, b"a"))
    assert r.active_streams == 1

    fake_clock[0] += 1.5  # past the 1-second timeout
    reaped = r.gc()
    assert reaped == 1
    assert r.active_streams == 0


def test_gc_runs_on_feed_so_zombie_streams_self_clean(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = ChunkReassembler(stream_timeout=1.0)
    fake_clock = [100.0]
    monkeypatch.setattr("zakuro.wire.streaming.time.monotonic", lambda: fake_clock[0])

    # Stream 1 starts but goes silent
    r.feed(_chunk(1, 0, b"a"))
    fake_clock[0] += 5  # well past timeout
    # Stream 2 arrives. feed() runs gc() first, which reaps stream 1.
    r.feed(_chunk(2, 0, b"b"))
    assert r.active_streams == 1
    # stream_id=1 has been cleared, so a fresh seq=0 there starts a new stream
    r.feed(_chunk(1, 0, b"new"))
    assert r.active_streams == 2


def test_drop_stream_explicit() -> None:
    r = ChunkReassembler()
    r.feed(_chunk(1, 0, b"a"))
    r.feed(_chunk(2, 0, b"b"))
    assert r.drop_stream(1) is True
    assert r.drop_stream(1) is False
    assert r.active_streams == 1


def test_reset_clears_all_streams() -> None:
    r = ChunkReassembler()
    r.feed(_chunk(1, 0, b"a"))
    r.feed(_chunk(2, 0, b"b"))
    r.reset()
    assert r.active_streams == 0


# ---- construction validation ------------------------------------------------


def test_constructor_rejects_non_positive_max_bytes() -> None:
    with pytest.raises(ValueError, match="positive"):
        ChunkReassembler(max_stream_bytes=0)


def test_constructor_rejects_non_positive_timeout() -> None:
    with pytest.raises(ValueError, match="positive"):
        ChunkReassembler(stream_timeout=0)


def test_constructor_rejects_non_positive_stream_and_total_caps() -> None:
    with pytest.raises(ValueError, match="positive"):
        ChunkReassembler(max_active_streams=0)
    with pytest.raises(ValueError, match="positive"):
        ChunkReassembler(max_total_bytes=0)
    with pytest.raises(ValueError, match="positive"):
        ChunkReassembler(max_closed_streams=0)


# ---- per-stream tenant binding & cleanup ------------------------------------


def test_tenant_mismatch_rejected_without_corrupting_owner_stream() -> None:
    from zakuro.wire.streaming import ChunkTenantMismatchError

    r = ChunkReassembler()
    assert r.feed(_chunk(10, 0, b"hello "), tenant_id="tenant-a") is None
    with pytest.raises(ChunkTenantMismatchError):
        r.feed(_chunk(10, 1, b"evil", last=True), tenant_id="tenant-b")
    # Owner stream is intact and completes cleanly.
    assert r.active_streams == 1
    assert r.feed(_chunk(10, 1, b"world", last=True), tenant_id="tenant-a") == b"hello world"
    assert r.active_streams == 0


def test_stream_id_reusable_by_other_tenant_after_streaming_error() -> None:
    r = ChunkReassembler(max_stream_bytes=16)
    # Out-of-order error evicts stream & tenant binding immediately.
    assert r.feed(_chunk(20, 0, b"abcd"), tenant_id="tenant-a") is None
    with pytest.raises(ChunkOrderError):
        r.feed(_chunk(20, 5, b"bad"), tenant_id="tenant-a")
    assert r.active_streams == 0
    assert r.feed(_chunk(20, 0, b"ok-b", last=True), tenant_id="tenant-b") == b"ok-b"

    # Overflow error also evicts stream & tenant binding immediately.
    assert r.feed(_chunk(21, 0, b"12345678"), tenant_id="tenant-a") is None
    with pytest.raises(ChunkBufferOverflow):
        r.feed(_chunk(21, 1, b"x" * 20), tenant_id="tenant-a")
    assert r.active_streams == 0
    assert r.feed(_chunk(21, 0, b"ok-b2", last=True), tenant_id="tenant-b") == b"ok-b2"


def test_stream_id_reusable_by_other_tenant_after_gc_and_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = ChunkReassembler(stream_timeout=2.0)
    clock = [100.0]
    monkeypatch.setattr("zakuro.wire.streaming.time.monotonic", lambda: clock[0])

    assert r.feed(_chunk(30, 0, b"stale"), tenant_id="tenant-a") is None
    clock[0] += 10.0  # past stream_timeout -> gc() inside feed() reaps stream 30
    assert r.feed(_chunk(30, 0, b"fresh-b", last=True), tenant_id="tenant-b") == b"fresh-b"

    assert r.feed(_chunk(31, 0, b"dropped"), tenant_id="tenant-a") is None
    assert r.drop_stream(31) is True
    assert r.feed(_chunk(31, 0, b"after-drop", last=True), tenant_id="tenant-b") == b"after-drop"
