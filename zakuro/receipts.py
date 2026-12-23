"""Offline verification and collection of hub-signed job receipts (ZC-0026 / ZC-0031).

A hub receipt (``zakuro.job_receipt`` v2) is an Ed25519 signature over::

    b"zakuro-receipt:v1\\n" + receipt_json.encode("utf-8")

addressed by the SHA-256 of the verbatim ``receipt_json`` bytes. As in
``zc verify`` (``src/receipt_verify.rs``), verification ALWAYS checks the
signature over the exact bytes received and NEVER re-serializes JSON, so
float formatting and whitespace differences never enter into it.

When a caller sends ``X-Zakuro-Want-Receipt: 1`` on ``/execute`` or
``/execute/batch``, ``zc`` attaches the signed receipt document (base64 of a
JSON object holding ``receipt_json``, ``signature``, ``receipt_hash``, and
``executor_statement``) in the ``X-Zakuro-Receipt`` reply header. The SDK
collects it at zero extra HTTP requests, alongside ``Charge`` headers.
"""

from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import json
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

__all__ = [
    "RECEIPT_HEADER",
    "WANT_RECEIPT_HEADER",
    "RECEIPT_ABSENT_HEADER",
    "RECEIPT_DOMAIN",
    "RECEIPT_SCHEMA",
    "MAX_RECEIPT_BYTES",
    "Receipt",
    "ReceiptVerification",
    "parse_receipt_header",
    "verify_receipt",
]

#: Reply header carrying the base64-encoded hub receipt document.
RECEIPT_HEADER = "X-Zakuro-Receipt"
#: Request header asking zc to deliver and attach the hub receipt on reply.
WANT_RECEIPT_HEADER = "X-Zakuro-Want-Receipt"
#: Reply header carrying the reason a requested receipt was omitted.
RECEIPT_ABSENT_HEADER = "X-Zakuro-Receipt-Absent"

#: Domain-separation prefix prepended to verbatim receipt bytes (v2 receipts).
RECEIPT_DOMAIN = b"zakuro-receipt:v1\n"
#: Required ``schema`` value on verified hub receipts.
RECEIPT_SCHEMA = "zakuro.job_receipt"
#: Maximum receipt JSON size accepted (matches zc's ``MAX_RECEIPT_BYTES``).
MAX_RECEIPT_BYTES = 256_000
#: Maximum base64 signature length accepted (matches zc's cap).
_MAX_SIGNATURE_LEN = 256
_PIN_FILE_NAME = "receipt_pubkeys.json"

#: TTL for Hub receipt public keys fetched over HTTP.
_HUB_KEY_CACHE_TTL_SECONDS = 300.0
#: Minimum interval between forced Hub key refreshes triggered by an unknown kid.
_HUB_KEY_REFRESH_COOLDOWN_SECONDS = 15.0
_MAX_CACHE_ENTRIES = 64

_PIN_CACHE_LOCK = threading.Lock()
_PIN_CACHE: dict[str, tuple[int, int, tuple[_TrustedKey, ...]]] = {}

_HUB_KEY_CACHE_LOCK = threading.Lock()
_HUB_KEY_CACHE: dict[str, tuple[float, tuple[_TrustedKey, ...]]] = {}
_HUB_KEY_REFRESH_AT: dict[str, float] = {}


def _store_bounded(cache: dict[str, Any], key: str, value: Any) -> None:
    if key not in cache and len(cache) >= _MAX_CACHE_ENTRIES:
        cache.pop(next(iter(cache)))
    cache[key] = value


def reset_cache() -> None:
    """Clear stat-cached pin files, TTL Hub key cache, and Ed25519 key cache."""
    with _PIN_CACHE_LOCK:
        _PIN_CACHE.clear()
    with _HUB_KEY_CACHE_LOCK:
        _HUB_KEY_CACHE.clear()
        _HUB_KEY_REFRESH_AT.clear()
    _load_ed25519_public_key.cache_clear()


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class _TrustedKey:
    """An Ed25519 public key and its ``kid`` (first 8 bytes of SHA-256, hex)."""

    raw: bytes
    kid: str

    @classmethod
    def from_raw(cls, raw: bytes) -> _TrustedKey:
        if len(raw) != 32:
            raise ValueError(f"an Ed25519 public key is 32 bytes, this one is {len(raw)}")
        kid = hashlib.sha256(raw).hexdigest()[:16]
        return cls(raw=raw, kid=kid)

    @classmethod
    def parse(cls, key: Any) -> _TrustedKey:
        if isinstance(key, cls):
            return key
        if isinstance(key, (bytes, bytearray)):
            raw_bytes = bytes(key)
            if raw_bytes.lstrip().startswith(b"-----BEGIN"):
                return cls._from_pem(raw_bytes)
            if len(raw_bytes) == 32:
                return cls.from_raw(raw_bytes)
            try:
                text = raw_bytes.decode("ascii")
            except UnicodeDecodeError as exc:
                raise ValueError(
                    f"an Ed25519 public key is 32 raw bytes, 64 hex chars, base64, or PEM (got {len(raw_bytes)} bytes)"
                ) from exc
            return cls._parse_str(text)
        if isinstance(key, str):
            s = key.strip()
            if s.startswith("-----BEGIN"):
                return cls._from_pem(s.encode("utf-8"))
            return cls._parse_str(s)
        if hasattr(key, "public_bytes"):
            return cls._from_crypto_key(key)
        raise ValueError(f"unsupported public key type: {type(key).__name__}")

    @classmethod
    def _parse_str(cls, text: str) -> _TrustedKey:
        s = text.strip()
        if len(s) == 64:
            try:
                return cls.from_raw(bytes.fromhex(s))
            except ValueError:
                pass
        try:
            raw = base64.b64decode(s, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(
                "a public key is 64 hex characters, base64 of 32 bytes, raw 32 bytes, or PEM"
            ) from exc
        return cls.from_raw(raw)

    @classmethod
    def _from_pem(cls, pem_bytes: bytes) -> _TrustedKey:
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.hazmat.primitives.serialization import (
                Encoding,
                PublicFormat,
                load_pem_public_key,
            )
        except ImportError as exc:  # pragma: no cover - worker/crypto extra absent
            raise ImportError(
                "Loading PEM Ed25519 keys requires 'cryptography' "
                "(install with `pip install cryptography` or `pip install 'zakuro-ai[worker]'`)."
            ) from exc
        loaded = load_pem_public_key(pem_bytes)
        if not isinstance(loaded, Ed25519PublicKey):
            raise ValueError("PEM key is not an Ed25519 public key")
        raw = loaded.public_bytes(Encoding.Raw, PublicFormat.Raw)
        return cls.from_raw(raw)

    @classmethod
    def _from_crypto_key(cls, key_obj: Any) -> _TrustedKey:
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
            from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        except ImportError as exc:  # pragma: no cover - worker/crypto extra absent
            raise ImportError(
                "Verifying Ed25519 keys requires 'cryptography' "
                "(install with `pip install cryptography` or `pip install 'zakuro-ai[worker]'`)."
            ) from exc
        if not isinstance(key_obj, Ed25519PublicKey):
            raise ValueError("public key object is not an Ed25519PublicKey")
        raw = key_obj.public_bytes(Encoding.Raw, PublicFormat.Raw)
        return cls.from_raw(raw)


def _decode_header_text(text: str) -> str | None:
    """Decode an ``X-Zakuro-Receipt`` header value (bare base64 or full header line)."""
    t = text.strip()
    if ":" in t:
        name, rest = t.split(":", 1)
        if name.strip().lower() == RECEIPT_HEADER.lower():
            t = rest.strip()
    try:
        raw = base64.b64decode(t, validate=True)
    except (binascii.Error, ValueError):
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _parse_document_dict(data: str | bytes | Mapping[str, Any]) -> dict[str, Any]:
    """Parse a hub receipt document from JSON text, base64 header, or mapping."""
    doc: Any
    if isinstance(data, Mapping):
        doc = dict(data)
    else:
        if isinstance(data, bytes):
            try:
                text = data.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("receipt document is not valid UTF-8") from exc
        elif isinstance(data, str):
            text = data
        else:
            raise ValueError(f"unsupported receipt input type: {type(data).__name__}")

        doc = None
        try:
            loaded = json.loads(text)
            if isinstance(loaded, dict):
                doc = loaded
        except ValueError:
            doc = None

        if doc is None:
            decoded = _decode_header_text(text)
            if decoded is not None:
                try:
                    loaded = json.loads(decoded)
                    if isinstance(loaded, dict):
                        doc = loaded
                except ValueError:
                    doc = None

        if not isinstance(doc, dict):
            raise ValueError("not a receipt document")

    if "share_id" in doc and "receipt_json" not in doc:
        raise ValueError(
            "this is an executor's batch share receipt (zakuro-share-receipt:v1), not a hub receipt"
        )
    if not isinstance(doc.get("receipt_json"), str):
        raise ValueError("no `receipt_json` string in the document")
    if not isinstance(doc.get("signature"), str):
        raise ValueError("no `signature` string in the document")
    return dict(doc)


@dataclass(frozen=True)
class Receipt:
    """A hub-signed job receipt collected from an execution reply.

    ``receipt_json`` holds the exact canonical JSON string as emitted and signed
    by the hub. Verification hashes and verifies ``receipt_json.encode("utf-8")``
    verbatim without ever re-serializing ``body``.
    """

    receipt_json: str
    signature: str
    receipt_hash: str
    raw_header: str = ""
    executor_statement: dict[str, Any] | None = None
    node_name: str = ""
    node_id: str = ""
    batch_id: str = ""
    body: dict[str, Any] = field(default_factory=dict)

    @property
    def raw_bytes(self) -> bytes:
        """Exact UTF-8 bytes that were signed by the hub."""
        return self.receipt_json.encode("utf-8")

    @property
    def schema(self) -> str | None:
        val = self.body.get("schema")
        return val if isinstance(val, str) else None

    @property
    def version(self) -> int | None:
        val = self.body.get("v")
        return val if type(val) is int else None

    @property
    def kind(self) -> str | None:
        val = self.body.get("kind")
        return val if isinstance(val, str) else None

    @property
    def kid(self) -> str | None:
        signer = self.body.get("signer")
        if isinstance(signer, dict):
            val = signer.get("kid")
            if isinstance(val, str):
                return val
        return None

    @property
    def trust_level(self) -> str | None:
        val = self.body.get("trust_level")
        return val if isinstance(val, str) else None

    @property
    def cost(self) -> str | None:
        settlement = self.body.get("settlement")
        if isinstance(settlement, dict):
            val = settlement.get("amount")
            if isinstance(val, str):
                return val
        return None

    def to_document(self) -> dict[str, Any]:
        """Return a JSON-serializable receipt document compatible with ``zc verify``."""
        doc: dict[str, Any] = {
            "receipt_hash": self.receipt_hash,
            "receipt_json": self.receipt_json,
            "signature": self.signature,
        }
        if self.executor_statement is not None:
            doc["executor_statement"] = self.executor_statement
        return doc

    @classmethod
    def from_document(
        cls,
        data: str | bytes | Mapping[str, Any],
        *,
        raw_header: str = "",
        node_name: str = "",
        node_id: str = "",
        batch_id: str = "",
    ) -> Receipt:
        """Build a :class:`Receipt` from a JSON document, dict, or ``X-Zakuro-Receipt`` header."""
        doc = _parse_document_dict(data)
        receipt_json: str = doc["receipt_json"]
        signature: str = doc["signature"]
        declared_hash = doc.get("receipt_hash")
        receipt_hash = (
            declared_hash
            if isinstance(declared_hash, str) and declared_hash.strip()
            else _sha256_hex(receipt_json.encode("utf-8"))
        )
        statement_raw = doc.get("executor_statement")
        statement = statement_raw if isinstance(statement_raw, dict) else None
        body: dict[str, Any] = {}
        try:
            parsed_body = json.loads(receipt_json)
            if isinstance(parsed_body, dict):
                body = parsed_body
        except ValueError:
            body = {}
        return cls(
            receipt_json=receipt_json,
            signature=signature,
            receipt_hash=receipt_hash,
            raw_header=raw_header,
            executor_statement=statement,
            node_name=node_name,
            node_id=node_id,
            batch_id=batch_id,
            body=body,
        )

    @classmethod
    def from_header(
        cls,
        value: str,
        *,
        node_name: str = "",
        node_id: str = "",
        batch_id: str = "",
    ) -> Receipt:
        """Decode an ``X-Zakuro-Receipt`` reply header value."""
        return cls.from_document(
            value,
            raw_header=value,
            node_name=node_name,
            node_id=node_id,
            batch_id=batch_id,
        )


def parse_receipt_header(
    value: str | Mapping[str, Any],
    *,
    node_name: str = "",
    node_id: str = "",
    batch_id: str = "",
) -> Receipt | None:
    """Defensively parse a receipt header or embedded receipt object.

    Returns ``None`` on malformed input so a corrupt header never loses job
    results from the reply that carried it.
    """
    try:
        if isinstance(value, str):
            return Receipt.from_header(
                value,
                node_name=node_name,
                node_id=node_id,
                batch_id=batch_id,
            )
        return Receipt.from_document(
            value,
            node_name=node_name,
            node_id=node_id,
            batch_id=batch_id,
        )
    except ValueError:
        return None


@dataclass(frozen=True)
class ReceiptVerification:
    """Outcome of verifying a hub-signed job receipt.

    Evaluates truthy when ``ok`` is ``True`` and falsy otherwise, so callers
    may inspect structured fields or write ``if zk.verify_receipt(...):``.
    """

    ok: bool
    receipt_hash: str | None = None
    kid: str | None = None
    legacy: bool = False
    key_source: str | None = None
    trust_level: str | None = None
    body: dict[str, Any] | None = None
    error: str | None = None

    def __bool__(self) -> bool:
        return self.ok


@functools.lru_cache(maxsize=256)
def _load_ed25519_public_key(raw_pubkey: bytes) -> Any:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:  # pragma: no cover - worker/crypto extra absent
        raise ImportError(
            "Verifying Zakuro receipts requires 'cryptography' "
            "(install with `pip install cryptography` or `pip install 'zakuro-ai[worker]'`)."
        ) from exc
    return Ed25519PublicKey.from_public_bytes(raw_pubkey)


def _verify_ed25519(raw_pubkey: bytes, message: bytes, signature: bytes) -> bool:
    """Verify an Ed25519 signature over ``message`` using ``cryptography``."""
    try:
        from cryptography.exceptions import InvalidSignature
    except ImportError as exc:  # pragma: no cover - worker/crypto extra absent
        raise ImportError(
            "Verifying Zakuro receipts requires 'cryptography' "
            "(install with `pip install cryptography` or `pip install 'zakuro-ai[worker]'`)."
        ) from exc
    if len(signature) != 64:
        return False
    pk = _load_ed25519_public_key(raw_pubkey)
    try:
        pk.verify(signature, message)
        return True
    except InvalidSignature:
        return False


def _usable_keys(entries: list[Any]) -> list[_TrustedKey]:
    """The keys in a ``{"pubkey": ...}`` list that parse, each once."""
    out: list[_TrustedKey] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        pk = entry.get("pubkey")
        if not isinstance(pk, str):
            continue
        try:
            key = _TrustedKey.parse(pk)
        except ValueError:
            continue
        if key.kid not in seen:
            seen.add(key.kid)
            out.append(key)
    return out


def _load_pinned_keys(pin_dir: Path | None = None) -> list[_TrustedKey]:
    """Load pinned hub receipt keys from ``<state dir>/receipt_pubkeys.json``.

    Stat-cached by ``(path, st_mtime_ns, st_size)`` so batch verification does
    not re-read and re-parse the pin file from disk on every receipt.
    """
    from zakuro.mesh import _home

    directory = pin_dir if pin_dir is not None else _home()
    path = directory / _PIN_FILE_NAME
    cache_key = str(path)
    try:
        st = path.stat()
    except OSError:
        with _PIN_CACHE_LOCK:
            _PIN_CACHE.pop(cache_key, None)
        return []

    mtime_ns, size = st.st_mtime_ns, st.st_size
    with _PIN_CACHE_LOCK:
        cached = _PIN_CACHE.get(cache_key)
        if cached is not None and cached[0] == mtime_ns and cached[1] == size:
            return list(cached[2])

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return []
    except ValueError:
        with _PIN_CACHE_LOCK:
            _store_bounded(_PIN_CACHE, cache_key, (mtime_ns, size, ()))
        return []

    entries = raw.get("keys") if isinstance(raw, dict) else None
    out = _usable_keys(entries) if isinstance(entries, list) else []

    with _PIN_CACHE_LOCK:
        _store_bounded(_PIN_CACHE, cache_key, (mtime_ns, size, tuple(out)))
    return out


def _check_hub_url(base: str) -> str:
    """Allow HTTPS, or plain HTTP only for loopback (matches zc's ``check_hub_url``)."""
    trimmed = base.strip().rstrip("/")
    parts = urlsplit(trimmed)
    scheme = parts.scheme.lower()
    if scheme == "https":
        if not parts.netloc:
            raise ValueError("empty hub URL")
        return trimmed
    if scheme == "http":
        host = (parts.hostname or "").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError(f"{trimmed}: receipts and keys are fetched over HTTPS only")
        return trimmed
    raise ValueError(f"{trimmed}: not an http(s) URL")


def _fetch_hub_pubkeys_live(base: str, timeout: float = 15.0) -> list[_TrustedKey]:
    """Uncached fetch of hub receipt signing keys from ``GET {base}/api/receipts/pubkeys``."""
    from zakuro.processors._http_pool import pooled_get

    url = f"{base}/api/receipts/pubkeys"
    reply = pooled_get(url, timeout=timeout)
    if reply.status_code != 200:
        raise RuntimeError(f"{url} answered HTTP {reply.status_code}")
    data = reply.json()
    entries = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise RuntimeError(f"{url}: unreadable answer")
    out = _usable_keys(entries)
    if not out:
        raise RuntimeError(f"{url}: no usable key in the answer")
    return out


def _fetch_hub_pubkeys(
    hub_url: str,
    timeout: float = 15.0,
    *,
    force_refresh: bool = False,
) -> list[_TrustedKey]:
    """Fetch hub receipt signing keys from ``GET {hub}/api/receipts/pubkeys`` (TTL-cached)."""
    base = _check_hub_url(hub_url)
    now = time.monotonic()
    if not force_refresh:
        with _HUB_KEY_CACHE_LOCK:
            cached = _HUB_KEY_CACHE.get(base)
            if cached is not None and (now - cached[0]) < _HUB_KEY_CACHE_TTL_SECONDS:
                return list(cached[1])

    out = _fetch_hub_pubkeys_live(base, timeout=timeout)
    with _HUB_KEY_CACHE_LOCK:
        _store_bounded(_HUB_KEY_CACHE, base, (time.monotonic(), tuple(out)))
    return out


def _has_fresh_hub_keys(hub_url: str) -> bool:
    try:
        base = _check_hub_url(hub_url)
    except ValueError:
        return False
    now = time.monotonic()
    with _HUB_KEY_CACHE_LOCK:
        cached = _HUB_KEY_CACHE.get(base)
        return cached is not None and (now - cached[0]) < _HUB_KEY_CACHE_TTL_SECONDS


def _maybe_refresh_hub_pubkeys(hub_url: str, timeout: float = 15.0) -> list[_TrustedKey] | None:
    """Perform at most one forced refresh per cooldown window on unknown ``kid``."""
    base = _check_hub_url(hub_url)
    now = time.monotonic()
    with _HUB_KEY_CACHE_LOCK:
        last_refresh = _HUB_KEY_REFRESH_AT.get(base)
        if last_refresh is not None and (now - last_refresh) < _HUB_KEY_REFRESH_COOLDOWN_SECONDS:
            return None
        _store_bounded(_HUB_KEY_REFRESH_AT, base, now)
    return _fetch_hub_pubkeys(base, timeout=timeout, force_refresh=True)


def _parse_key_set(public_key: Any) -> list[_TrustedKey]:
    if isinstance(public_key, (str, bytes, bytearray, _TrustedKey)) or hasattr(
        public_key, "public_bytes"
    ):
        return [_TrustedKey.parse(public_key)]
    if isinstance(public_key, Iterable):
        keys: list[_TrustedKey] = []
        seen: set[str] = set()
        for item in public_key:
            parsed = _TrustedKey.parse(item)
            if parsed.kid not in seen:
                seen.add(parsed.kid)
                keys.append(parsed)
        if not keys:
            raise ValueError("public_key set is empty")
        return keys
    raise ValueError(f"unsupported public_key: {type(public_key).__name__}")


def _verify_against_keys(
    receipt_json: str,
    signature_b64: str,
    declared_hash: str | None,
    keys: list[_TrustedKey],
    key_source: str,
) -> tuple[ReceiptVerification, bool]:
    """Core verification matching ``zc/src/receipt_verify.rs::verify``.

    Returns ``(result, unknown_key)`` so callers can distinguish a missing
    ``kid`` from a bad signature under a known key.
    """
    raw_bytes = receipt_json.encode("utf-8")
    if len(raw_bytes) > MAX_RECEIPT_BYTES:
        return (
            ReceiptVerification(ok=False, key_source=key_source, error="receipt is too large"),
            False,
        )
    if len(signature_b64) > _MAX_SIGNATURE_LEN:
        return (
            ReceiptVerification(ok=False, key_source=key_source, error="signature is too long"),
            False,
        )
    try:
        sig = base64.b64decode(signature_b64.strip(), validate=True)
    except (binascii.Error, ValueError):
        return (
            ReceiptVerification(ok=False, key_source=key_source, error="signature is not base64"),
            False,
        )
    # Parse only to read signer.kid for key selection; nothing from body is
    # trusted until the Ed25519 signature over the verbatim raw_bytes verifies.
    try:
        body = json.loads(raw_bytes)
    except ValueError:
        return (
            ReceiptVerification(ok=False, key_source=key_source, error="receipt is not JSON"),
            False,
        )
    if not isinstance(body, dict):
        return (
            ReceiptVerification(ok=False, key_source=key_source, error="receipt is not JSON"),
            False,
        )
    signer = body.get("signer")
    kid = signer.get("kid") if isinstance(signer, dict) else None
    if not isinstance(kid, str) or not kid:
        return (
            ReceiptVerification(ok=False, key_source=key_source, error="receipt has no signer"),
            False,
        )

    matched = next((k for k in keys if k.kid == kid), None)
    if matched is None:
        return (
            ReceiptVerification(
                ok=False,
                kid=kid,
                key_source=key_source,
                error=f"the receipt was signed by key {kid}, which is not in the key set used",
            ),
            True,
        )

    if _verify_ed25519(matched.raw, RECEIPT_DOMAIN + raw_bytes, sig):
        legacy = False
    elif _verify_ed25519(matched.raw, raw_bytes, sig):
        legacy = True
    else:
        return (
            ReceiptVerification(
                ok=False,
                kid=kid,
                key_source=key_source,
                error="bad signature",
            ),
            False,
        )

    if body.get("schema") != RECEIPT_SCHEMA:
        return (
            ReceiptVerification(
                ok=False,
                kid=kid,
                key_source=key_source,
                error="unknown receipt schema or version",
            ),
            False,
        )

    want_v = 1 if legacy else 2
    v = body.get("v")
    if type(v) is not int or v != want_v:
        # A v2 body under a bare-bytes signature (or the reverse) is rejected.
        return (
            ReceiptVerification(
                ok=False,
                kid=kid,
                key_source=key_source,
                error="bad signature" if legacy else "unknown receipt schema or version",
            ),
            False,
        )

    computed_hash = _sha256_hex(raw_bytes)
    if declared_hash is not None and declared_hash.strip().lower() != computed_hash:
        return (
            ReceiptVerification(
                ok=False,
                receipt_hash=computed_hash,
                kid=kid,
                key_source=key_source,
                error="receipt hash does not match the signed bytes",
            ),
            False,
        )

    trust_raw = body.get("trust_level")
    trust_level = trust_raw if isinstance(trust_raw, str) else None
    return (
        ReceiptVerification(
            ok=True,
            receipt_hash=computed_hash,
            kid=kid,
            legacy=legacy,
            key_source=key_source,
            trust_level=trust_level,
            body=body,
        ),
        False,
    )


def verify_receipt(
    receipt: Receipt | str | bytes | Mapping[str, Any],
    public_key: Any = None,
    *,
    hub_url: str | None = None,
    pin_dir: Path | None = None,
    timeout: float = 15.0,
) -> ReceiptVerification:
    """Verify a hub-signed job receipt offline over its exact signed bytes.

    Matches ``zc verify`` (ADR ZC-0026 / ZC-0031):

    - ``receipt`` may be a :class:`Receipt` (from :meth:`Task.receipts`), an
      ``X-Zakuro-Receipt`` header value (base64, bare or with header name), a
      JSON receipt document string/bytes, or a dict holding ``receipt_json``
      and ``signature``.
    - ``public_key`` may be a single Ed25519 public key (32 raw bytes, 64 hex
      chars, base64 of 32 bytes, PEM, or ``Ed25519PublicKey``) or an iterable
      of keys. When supplied, verification is strictly offline (no network).
    - When ``public_key`` is ``None``, checks pinned keys in
      ``<ZAKURO_HOME>/receipt_pubkeys.json`` first; only an unknown ``kid``
      falls back to ``GET {hub_url}/api/receipts/pubkeys`` over HTTPS (or
      loopback). A bad signature under a pinned key is final and never fetches.
    """
    declared_hash: str | None = None
    if isinstance(receipt, Receipt):
        receipt_json = receipt.receipt_json
        signature = receipt.signature
        declared_hash = receipt.receipt_hash or None
    else:
        try:
            doc = _parse_document_dict(receipt)
        except ValueError as exc:
            return ReceiptVerification(ok=False, error=str(exc))
        receipt_json = doc["receipt_json"]
        signature = doc["signature"]
        raw_hash = doc.get("receipt_hash")
        if isinstance(raw_hash, str) and raw_hash.strip():
            declared_hash = raw_hash

    if public_key is not None:
        try:
            keys = _parse_key_set(public_key)
        except ValueError as exc:
            return ReceiptVerification(ok=False, key_source="given", error=str(exc))
        verdict, _ = _verify_against_keys(receipt_json, signature, declared_hash, keys, "given")
        return verdict

    pinned = _load_pinned_keys(pin_dir)
    if pinned:
        verdict, unknown = _verify_against_keys(
            receipt_json, signature, declared_hash, pinned, "pinned"
        )
        if verdict.ok or not unknown:
            return verdict

    from zakuro.mesh import api_url

    base = hub_url or api_url()
    if not base:
        return ReceiptVerification(
            ok=False,
            error="no public_key provided, no pinned receipt key matched, and no hub_url configured",
        )
    was_cached = _has_fresh_hub_keys(base)
    try:
        fetched = _fetch_hub_pubkeys(base, timeout=timeout)
    except Exception as exc:
        return ReceiptVerification(
            ok=False,
            error=f"could not get the hub's receipt keys: {exc}",
        )
    verdict, unknown = _verify_against_keys(
        receipt_json, signature, declared_hash, fetched, "fetched"
    )
    if unknown and was_cached:
        try:
            refreshed = _maybe_refresh_hub_pubkeys(base, timeout=timeout)
        except Exception:
            refreshed = None
        if refreshed is not None:
            verdict, _ = _verify_against_keys(
                receipt_json, signature, declared_hash, refreshed, "fetched"
            )
    return verdict
