"""HMAC key handling and client-side signing for the ``ZAKURO_WIRE=v1`` envelope.

The shared secret (the "master key") comes from ``ZAKURO_HMAC_KEY`` (hex) or
``ZAKURO_HMAC_KEY_FILE`` (raw bytes); setting both is an error. Each tenant
verifies against ``HKDF-SHA256(master, salt="zakuro-wire-v1",
info="payload:<tenant_id>")`` (RFC 5869, implemented with the stdlib so no new
dependency is needed). The key is never logged and never appears in error text.
"""

from __future__ import annotations

import functools
import hashlib
import hmac
import os
import threading
import time
import uuid
from pathlib import Path

from zakuro.wire import (
    WIRE_VERSION_V1,
    Envelope,
    EnvelopeV2,
    ResourceLimits,
    WireError,
    compute_hmac,
    compute_hmac_v2,
    encode_envelope,
    encode_envelope_v2,
)

_HKDF_SALT = b"zakuro-wire-v1"
_HMAC_KEY_LENGTH = 32
_DERIVED_KEY_CACHE_MAX = 1024
DEFAULT_TENANT_ID = "default"

_master_key_lock = threading.Lock()
# Cached ((source_tag, value_or_path, st_ino, st_mtime_ns, st_size), key_bytes)
_master_key_cache: tuple[tuple[str, str, int, int, int], bytes] | None = None


class WireKeyError(WireError):
    """The HMAC master key is missing or misconfigured."""


def clear_key_caches() -> None:
    """Clear the cached master key and derived per-tenant HMAC keys."""
    global _master_key_cache
    with _master_key_lock:
        _master_key_cache = None
    _derive_key_cached.cache_clear()


def wire_mode() -> str:
    """The configured ``ZAKURO_WIRE`` mode: ``"v1"``, ``"v2"``, or ``""`` (off/unknown)."""
    raw = os.environ.get("ZAKURO_WIRE")
    if not raw:
        return ""
    mode = raw.strip().lower()
    return mode if mode in ("v1", "v2") else ""


def is_wire_strict() -> bool:
    """True iff ``ZAKURO_WIRE`` is ``v1`` or ``v2`` -- the signed envelope is required."""
    return wire_mode() != ""


def read_master_key() -> bytes:
    """Read the per-mesh HMAC master key from the environment. Fails closed.

    Stat-cached by ``(env_hex, key_file_path, st_ino, st_mtime_ns, st_size)`` so
    large batches do not re-read disk or re-decode hex on every envelope.
    """
    global _master_key_cache
    hex_key = os.environ.get("ZAKURO_HMAC_KEY", "").strip()
    key_file = os.environ.get("ZAKURO_HMAC_KEY_FILE", "").strip()
    if hex_key and key_file:
        raise WireKeyError("Both ZAKURO_HMAC_KEY and ZAKURO_HMAC_KEY_FILE are set; pick one.")
    if hex_key:
        cache_key = ("env", hex_key, 0, 0, 0)
        with _master_key_lock:
            cached = _master_key_cache
            if cached is not None and cached[0] == cache_key:
                return cached[1]
        try:
            key = bytes.fromhex(hex_key)
        except ValueError:
            raise WireKeyError("ZAKURO_HMAC_KEY is not valid hex") from None
        if not key:
            raise WireKeyError("HMAC master key is empty")
        with _master_key_lock:
            _master_key_cache = (cache_key, key)
        return key
    if key_file:
        expanded = os.path.expanduser(key_file) if key_file.startswith("~") else key_file
        try:
            st = os.stat(expanded)
        except OSError as exc:
            raise WireKeyError(f"could not read ZAKURO_HMAC_KEY_FILE: {exc.strerror}") from None
        cache_key = ("file", expanded, st.st_ino, st.st_mtime_ns, st.st_size)
        with _master_key_lock:
            cached = _master_key_cache
            if cached is not None and cached[0] == cache_key:
                return cached[1]
        try:
            raw = Path(expanded).read_bytes()
        except OSError as exc:
            raise WireKeyError(f"could not read ZAKURO_HMAC_KEY_FILE: {exc.strerror}") from None
        # Raw 32-byte binary master keys must never be .strip()-ed: ~12% of
        # random 32-byte keys begin or end with ASCII whitespace (0x09..0x0d,
        # 0x20). Only trim a single trailing newline from non-32-byte files
        # (e.g. text/hex key files or editor-saved keys with a trailing LF/CRLF).
        if len(raw) == _HMAC_KEY_LENGTH:
            key = raw
        elif raw.endswith(b"\r\n"):
            key = raw[:-2]
        elif raw.endswith(b"\n"):
            key = raw[:-1]
        else:
            key = raw
        if not key:
            raise WireKeyError("HMAC master key is empty")
        with _master_key_lock:
            _master_key_cache = (cache_key, key)
        return key
    raise WireKeyError(
        "ZAKURO_WIRE is set but no HMAC master key configured; set ZAKURO_HMAC_KEY "
        "or ZAKURO_HMAC_KEY_FILE."
    )


@functools.lru_cache(maxsize=_DERIVED_KEY_CACHE_MAX)
def _derive_key_cached(master_key: bytes, tenant_id: str, version: int) -> bytes:
    prk = hmac.new(_HKDF_SALT, master_key, hashlib.sha256).digest()
    prefix = "payload-v2:" if version == 2 else "payload:"
    info = f"{prefix}{tenant_id}".encode()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:_HMAC_KEY_LENGTH]


def derive_payload_hmac_key(*, master_key: bytes, tenant_id: str) -> bytes:
    """HKDF-SHA256 per-tenant key (RFC 5869, one 32-byte block)."""
    if not master_key:
        raise WireKeyError("master key must not be empty")
    return _derive_key_cached(bytes(master_key), tenant_id, 1)


def derive_payload_hmac_key_v2(*, master_key: bytes, tenant_id: str) -> bytes:
    """v2 per-tenant key: same HKDF, info ``payload-v2:<tenant>`` so v1/v2 MACs differ."""
    if not master_key:
        raise WireKeyError("master key must not be empty")
    return _derive_key_cached(bytes(master_key), tenant_id, 2)


def sign_payload_v2(
    callable_bytes: bytes,
    *,
    master_key: bytes,
    args: bytes = b"",
    job_id: str | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
    issued_at_ms: int | None = None,
) -> bytes:
    """Encode and sign *callable_bytes* as a v2 envelope (ZAK-0020)."""
    job_id = job_id or uuid.uuid4().hex
    if issued_at_ms is None:
        issued_at_ms = int(time.time() * 1000)
    key = derive_payload_hmac_key_v2(master_key=master_key, tenant_id=tenant_id)
    mac = compute_hmac_v2(
        hmac_key=key,
        tenant_id=tenant_id,
        job_id=job_id,
        issued_at_ms=issued_at_ms,
        callable_bytes=callable_bytes,
        args=args,
    )
    return encode_envelope_v2(
        EnvelopeV2(
            job_id=job_id,
            tenant_id=tenant_id,
            issued_at_ms=issued_at_ms,
            callable=callable_bytes,
            args=args,
            hmac=mac,
        )
    )


def sign_payload(
    callable_bytes: bytes,
    *,
    master_key: bytes,
    args: bytes = b"",
    job_id: str | None = None,
    tenant_id: str = DEFAULT_TENANT_ID,
) -> bytes:
    """Encode and sign *callable_bytes* as a v1 envelope ready to POST."""
    job_id = job_id or uuid.uuid4().hex
    tenant_key = derive_payload_hmac_key(master_key=master_key, tenant_id=tenant_id)
    mac = compute_hmac(hmac_key=tenant_key, callable_bytes=callable_bytes, args=args, job_id=job_id)
    return encode_envelope(
        Envelope(
            version=WIRE_VERSION_V1,
            job_id=job_id,
            tenant_id=tenant_id,
            callable=callable_bytes,
            args=args,
            hmac=mac,
            resource_limits=ResourceLimits(cpus=1.0, memory_mb=1024, gpus=0, timeout_seconds=60),
        )
    )


def wrap_payload(payload: bytes) -> bytes:
    """Client hook: sign *payload* when ``ZAKURO_WIRE`` is ``v1``/``v2``, else return it unchanged."""
    mode = wire_mode()
    if not mode:
        return payload
    tenant = os.environ.get("ZAKURO_TENANT_ID", "").strip() or DEFAULT_TENANT_ID
    if mode == "v2":
        return sign_payload_v2(payload, master_key=read_master_key(), tenant_id=tenant)
    return sign_payload(payload, master_key=read_master_key(), tenant_id=tenant)
