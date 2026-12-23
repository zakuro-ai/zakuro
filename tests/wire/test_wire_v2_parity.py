"""Wire V2 cross-repo parity tests: binary master keys, finite skew, canonical varints."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from zakuro.wire import (
    WIRE_VERSION_V2,
    ChunkFrame,
    WireDecodeError,
    _dec_varint,
    _dec_varint_u64,
    _enc_varint,
    decode_chunk_frame,
    decode_envelope,
    decode_envelope_v2,
    encode_chunk_frame,
)
from zakuro.wire import keys as wire_keys
from zakuro.wire.keys import WireKeyError, read_master_key, sign_payload_v2
from zakuro.worker import envelope
from zakuro.worker.envelope import DEFAULT_MAX_SKEW_S, EnvelopeRejectedError


@pytest.fixture(autouse=True)
def _clean_wire_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "ZAKURO_WIRE",
        "ZAKURO_HMAC_KEY",
        "ZAKURO_HMAC_KEY_FILE",
        "ZAKURO_TENANT_ID",
        "ZAKURO_WIRE_MAX_SKEW_S",
    ):
        monkeypatch.delenv(var, raising=False)
    wire_keys.clear_key_caches()
    envelope._replay_cache.clear()
    yield
    wire_keys.clear_key_caches()
    envelope._replay_cache.clear()


# --------------------------------------------------------------------------- #
# 4A. Binary 32-byte master key preservation (no .strip() corruption)
# --------------------------------------------------------------------------- #


class TestMasterKeyFileBinaryPreservation:
    @pytest.mark.parametrize(
        "raw_key",
        [
            b"\x20" + b"\xab" * 30 + b"\x0a",  # leading space + trailing LF
            b"\x09" + b"\xcd" * 30 + b"\x0d",  # leading tab + trailing CR
            b"\x0a\x0b" + b"\xef" * 28 + b"\x0c\x20",  # leading LF/VT + trailing FF/space
            b"\x20" * 32,  # extreme edge: 32 bytes all 0x20
        ],
    )
    def test_32_byte_raw_binary_key_with_whitespace_edges_preserved_intact(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw_key: bytes
    ) -> None:
        assert len(raw_key) == 32
        kf = tmp_path / "master.bin"
        kf.write_bytes(raw_key)
        monkeypatch.setenv("ZAKURO_HMAC_KEY_FILE", str(kf))

        loaded = read_master_key()
        assert loaded == raw_key
        assert len(loaded) == 32

        # End-to-end sign & verify using the whitespace-edged 32-byte raw master key.
        monkeypatch.setenv("ZAKURO_WIRE", "v2")
        signed = sign_payload_v2(b"payload", master_key=raw_key, tenant_id="tenant-bin")
        inner, env = envelope.unwrap_payload(signed)
        assert inner == b"payload"
        assert env is not None and env.tenant_id == "tenant-bin"

    def test_non_32_byte_key_file_strips_only_single_trailing_newline(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # 32-byte key + editor-appended LF (33 bytes) -> trims single LF back to 32 bytes.
        raw_32 = b"\x20" + b"\x11" * 30 + b"\x0a"
        kf_lf = tmp_path / "k_lf"
        kf_lf.write_bytes(raw_32 + b"\n")
        monkeypatch.setenv("ZAKURO_HMAC_KEY_FILE", str(kf_lf))
        assert read_master_key() == raw_32

        # 32-byte key + CRLF (34 bytes) -> trims single CRLF back to 32 bytes.
        wire_keys.clear_key_caches()
        kf_crlf = tmp_path / "k_crlf"
        kf_crlf.write_bytes(raw_32 + b"\r\n")
        monkeypatch.setenv("ZAKURO_HMAC_KEY_FILE", str(kf_crlf))
        assert read_master_key() == raw_32

        # Hex text file with trailing LF (65 bytes) -> trims single LF to 64 bytes.
        wire_keys.clear_key_caches()
        hex_bytes = (b"\x42" * 32).hex().encode()
        kf_hex = tmp_path / "k_hex"
        kf_hex.write_bytes(hex_bytes + b"\n")
        monkeypatch.setenv("ZAKURO_HMAC_KEY_FILE", str(kf_hex))
        assert read_master_key() == hex_bytes

    @pytest.mark.parametrize("empty_bytes", [b"", b"\n", b"\r\n"])
    def test_empty_key_file_rejected(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, empty_bytes: bytes
    ) -> None:
        kf = tmp_path / "empty.key"
        kf.write_bytes(empty_bytes)
        monkeypatch.setenv("ZAKURO_HMAC_KEY_FILE", str(kf))
        with pytest.raises(WireKeyError, match="empty"):
            read_master_key()


# --------------------------------------------------------------------------- #
# 4B. Finite positive _max_skew_s() parity with zc/src/wire_v2.rs
# --------------------------------------------------------------------------- #


class TestMaxSkewFiniteValidation:
    @pytest.mark.parametrize(
        "bad_value",
        ["inf", "+inf", "-inf", "Infinity", "nan", "NaN", "-1", "0", "not-a-number"],
    )
    def test_non_finite_or_non_positive_skew_falls_back_to_default(
        self, monkeypatch: pytest.MonkeyPatch, bad_value: str
    ) -> None:
        monkeypatch.setenv("ZAKURO_WIRE_MAX_SKEW_S", bad_value)
        assert envelope._max_skew_s() == float(DEFAULT_MAX_SKEW_S)

    def test_inf_skew_env_does_not_disable_freshness_rejection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key = b"\x22" * 32
        monkeypatch.setenv("ZAKURO_WIRE", "v2")
        monkeypatch.setenv("ZAKURO_HMAC_KEY", key.hex())
        monkeypatch.setenv("ZAKURO_WIRE_MAX_SKEW_S", "inf")

        stale_ms = int((time.time() - 600) * 1000)
        stale = sign_payload_v2(b"old", master_key=key, issued_at_ms=stale_ms)
        with pytest.raises(EnvelopeRejectedError):
            envelope.unwrap_payload(stale)


# --------------------------------------------------------------------------- #
# 4C. Canonical LEB128 varint & u32/u64 overflow parity with zc/src/wire_v2.rs
# --------------------------------------------------------------------------- #


class TestCanonicalVarintParity:
    @pytest.mark.parametrize(
        ("encoded", "expected"),
        [
            (b"\x00", 0),
            (b"\x01", 1),
            (b"\x7f", 127),
            (b"\x80\x01", 128),
            (b"\xff\xff\xff\xff\x0f", 0xFFFF_FFFF),  # u32::MAX
        ],
    )
    def test_u32_canonical_values_decode(self, encoded: bytes, expected: int) -> None:
        val, off = _dec_varint(memoryview(encoded), 0)
        assert val == expected
        assert off == len(encoded)
        assert _enc_varint(expected) == encoded

    @pytest.mark.parametrize(
        ("encoded", "expected"),
        [
            (b"\x00", 0),
            (b"\x80\x01", 128),
            (b"\x80" * 9 + b"\x01", 1 << 63),
            (b"\xff" * 9 + b"\x01", 0xFFFF_FFFF_FFFF_FFFF),  # u64::MAX
        ],
    )
    def test_u64_canonical_values_decode(self, encoded: bytes, expected: int) -> None:
        val, off = _dec_varint_u64(memoryview(encoded), 0)
        assert val == expected
        assert off == len(encoded)
        assert _enc_varint(expected) == encoded

    @pytest.mark.parametrize(
        "non_canonical",
        [
            b"\x80\x00",  # overlong 0 (2 bytes)
            b"\x81\x00",  # overlong 1 (2 bytes)
            b"\x80\x80\x00",  # overlong 0 (3 bytes)
            b"\xff\x80\x00",  # trailing zero group
            b"\x80\x80\x80\x80\x00",  # 5-byte overlong 0
        ],
    )
    def test_non_canonical_varints_rejected_for_u32_and_u64(self, non_canonical: bytes) -> None:
        with pytest.raises(WireDecodeError, match="non-canonical"):
            _dec_varint(memoryview(non_canonical), 0)
        with pytest.raises(WireDecodeError, match="non-canonical"):
            _dec_varint_u64(memoryview(non_canonical), 0)

    def test_u32_overflow_rejected(self) -> None:
        # 2**32 = 0x1_0000_0000 has byte 4 = 0x10 (> 0x0F).
        for bad in (
            b"\x80\x80\x80\x80\x10",
            b"\xff\xff\xff\xff\x7f",
            b"\x80\x80\x80\x80\x80\x01",  # 6 bytes
        ):
            with pytest.raises(WireDecodeError, match="overflow"):
                _dec_varint(memoryview(bad), 0)

    def test_u64_overflow_and_10_byte_non_canonical_rejected(self) -> None:
        # 2**64 has byte 9 = 0x02 (> 1).
        for bad in (
            b"\x80" * 9 + b"\x02",
            b"\xff" * 9 + b"\x7f",
            b"\x80" * 10 + b"\x01",  # 11 bytes
        ):
            with pytest.raises(WireDecodeError, match="overflow"):
                _dec_varint_u64(memoryview(bad), 0)

        # 10-byte trailing zero group.
        with pytest.raises(WireDecodeError, match="non-canonical"):
            _dec_varint_u64(memoryview(b"\x80" * 9 + b"\x00"), 0)

    def test_non_canonical_varint_rejected_inside_envelopes_and_chunk_frames(self) -> None:
        # Non-canonical job_id length (0x80 0x00 instead of 0x00) in v1 and v2 envelopes.
        with pytest.raises(WireDecodeError, match="non-canonical"):
            decode_envelope(b"\x00\x80\x00")
        with pytest.raises(WireDecodeError, match="non-canonical"):
            decode_envelope_v2(b"\x01\x80\x00")

        # Non-canonical stream_id (0x81 0x00) and u64 overflow in ChunkFrame.
        valid = encode_chunk_frame(
            ChunkFrame(version=WIRE_VERSION_V2, stream_id=1, seq=0, last=True, bytes_=b"hi")
        )
        # Replace canonical stream_id byte (0x01 at offset 1) with overlong 0x81 0x00.
        overlong_chunk = valid[:1] + b"\x81\x00" + valid[2:]
        with pytest.raises(WireDecodeError, match="non-canonical"):
            decode_chunk_frame(overlong_chunk)

        overflow_chunk = valid[:1] + (b"\x80" * 9 + b"\x02") + valid[2:]
        with pytest.raises(WireDecodeError, match="overflow"):
            decode_chunk_frame(overflow_chunk)
