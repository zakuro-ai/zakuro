"""Ed25519 JWT verification (ADR 0013 / #84).

Design notes
------------

* The worker only ever **verifies** JWTs — it never issues them. The
  broker (zc) is the issuer (RFC 0002 §"JWT issuance"). The worker's
  public verification key is bundled at build time + can be rotated
  via the gossip handshake (RFC 0008).
* Verification uses PyJWT with `algorithms=["EdDSA"]` exclusively to
  block the classic alg-confusion attacks (`{"alg": "none"}`,
  `{"alg": "HS256"}` against a public key, etc.).
* Required claims: ``aud``, ``exp``, ``nbf``, ``jti``, ``tenant_id``,
  ``worker_id``, ``scopes``. Verification fails closed if any are
  absent or malformed.
* :func:`authorize_token` is the transport-agnostic entry point shared by
  the HTTP dependency and the QUIC frame guard.
"""

from __future__ import annotations

import functools
import os
import threading
from dataclasses import dataclass
from typing import Any

try:
    import jwt as _pyjwt
    from cryptography.exceptions import UnsupportedAlgorithm
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.serialization import load_pem_public_key
    from jwt.exceptions import (
        ExpiredSignatureError,
        InvalidAudienceError,
        InvalidSignatureError,
        InvalidTokenError,
        MissingRequiredClaimError,
    )
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    raise ImportError(
        "Verifying Zakuro JWTs requires the `[worker]` extra "
        "(PyJWT[crypto]), required when ZAKURO_AUTH_REQUIRED is set. Install it with `pip install 'zakuro-ai[worker]'`."
    ) from exc

_HMAC_KEY_LENGTH = 32
_HKDF_SALT = b"zakuro-wire-v1"


class JwtError(Exception):
    """Base for any JWT-related failure."""


class JwtExpiredError(JwtError):
    """Token's ``exp`` claim has passed."""


class JwtSignatureError(JwtError):
    """Token signature did not validate against the configured public key."""


class JwtScopeError(JwtError):
    """Token did not include the required scope."""


@dataclass(frozen=True)
class Claims:
    """The validated claims a Zakuro JWT carries."""

    tenant_id: str
    worker_id: str
    scopes: frozenset[str]
    jti: str
    exp: int
    nbf: int
    aud: str

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


_pub_key_lock = threading.Lock()
# Cached ((source_tag, value_or_path, st_ino, st_mtime_ns, st_size), Ed25519PublicKey)
_env_pub_key_cache: tuple[tuple[str, str, int, int, int], Ed25519PublicKey] | None = None


def clear_public_key_cache() -> None:
    """Clear cached parsed Ed25519 public keys (env and explicit PEM)."""
    global _env_pub_key_cache
    with _pub_key_lock:
        _env_pub_key_cache = None
    _parse_ed25519_public_key.cache_clear()


@functools.lru_cache(maxsize=32)
def _parse_ed25519_public_key(pem: bytes) -> Ed25519PublicKey:
    try:
        key = load_pem_public_key(pem)
    except (ValueError, TypeError, UnsupportedAlgorithm) as exc:
        raise JwtSignatureError(f"invalid Ed25519 public key PEM: {exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise JwtSignatureError(f"expected Ed25519 public key, got {type(key).__name__}")
    return key


def _public_key_from_env() -> Ed25519PublicKey:
    """Read and parse the broker's Ed25519 public key from ``ZAKURO_JWT_PUBLIC_KEY_PEM``.

    The env var may carry either the PEM string directly (multi-line) or a
    filesystem path. Stat-validated / env-keyed caching avoids repeated disk
    I/O and OpenSSL ASN.1 PEM parsing on every authenticated request while
    immediately reflecting env updates or key rotations on disk.
    """
    global _env_pub_key_cache
    raw = os.environ.get("ZAKURO_JWT_PUBLIC_KEY_PEM", "").strip()
    if not raw:
        raise JwtSignatureError(
            "ZAKURO_JWT_PUBLIC_KEY_PEM is unset — refusing all JWTs. Configure "
            "the worker with the broker's Ed25519 public key (PEM)."
        )
    if raw.startswith("-----BEGIN"):
        cache_key = ("pem", raw, 0, 0, 0)
        with _pub_key_lock:
            cached = _env_pub_key_cache
            if cached is not None and cached[0] == cache_key:
                return cached[1]
        parsed = _parse_ed25519_public_key(raw.encode("utf-8"))
        with _pub_key_lock:
            _env_pub_key_cache = (cache_key, parsed)
        return parsed
    # treat as a path
    try:
        st = os.stat(raw)
    except OSError as exc:
        raise JwtSignatureError(f"could not read public key from {raw}: {exc}") from exc
    cache_key = ("file", raw, st.st_ino, st.st_mtime_ns, st.st_size)
    with _pub_key_lock:
        cached = _env_pub_key_cache
        if cached is not None and cached[0] == cache_key:
            return cached[1]
    try:
        with open(raw, "rb") as f:
            pem_bytes = f.read()
    except OSError as exc:
        raise JwtSignatureError(f"could not read public key from {raw}: {exc}") from exc
    parsed = _parse_ed25519_public_key(pem_bytes)
    with _pub_key_lock:
        _env_pub_key_cache = (cache_key, parsed)
    return parsed


def verify_jwt(
    token: str,
    *,
    expected_audience: str,
    expected_worker_id: str | None = None,
    public_key_pem: bytes | None = None,
    leeway_seconds: int = 0,
) -> Claims:
    """Verify a JWT and return its :class:`Claims`.

    Parameters
    ----------
    token
        The bearer token (no ``"Bearer "`` prefix).
    expected_audience
        Required ``aud`` claim. A token issued for another component
        (e.g. the dashboard) fails verification.
    expected_worker_id
        If set, the token's ``worker_id`` claim must match. Prevents
        replay against a different worker in the same tenant.
    public_key_pem
        Override the env-resolved public key. Test-only.
    leeway_seconds
        Clock-skew tolerance for ``exp`` / ``nbf``.

    Raises :class:`JwtSignatureError`, :class:`JwtExpiredError`, or
    :class:`JwtError` on any failure. Returns the parsed claims on
    success.
    """
    key: Ed25519PublicKey = (
        _parse_ed25519_public_key(public_key_pem)
        if public_key_pem is not None
        else _public_key_from_env()
    )
    try:
        payload: dict[str, Any] = _pyjwt.decode(
            token,
            key,
            algorithms=["EdDSA"],
            audience=expected_audience,
            leeway=leeway_seconds,
            options={
                "require": ["exp", "nbf", "jti", "aud"],
                "verify_aud": True,
                "verify_exp": True,
                "verify_nbf": True,
            },
        )
    except ExpiredSignatureError as exc:
        raise JwtExpiredError(str(exc)) from exc
    except (InvalidSignatureError, InvalidTokenError, InvalidAudienceError) as exc:
        raise JwtSignatureError(str(exc)) from exc
    except MissingRequiredClaimError as exc:
        raise JwtError(str(exc)) from exc

    try:
        tenant_id = str(payload["tenant_id"])
        worker_id = str(payload["worker_id"])
        scopes_raw = payload["scopes"]
        if not isinstance(scopes_raw, (list, tuple)):
            raise JwtError("scopes claim must be an array")
        scopes = frozenset(str(s) for s in scopes_raw)
        jti = str(payload["jti"])
        exp = int(payload["exp"])
        nbf = int(payload["nbf"])
        aud_claim = str(payload["aud"])
    except (KeyError, TypeError, ValueError) as exc:
        raise JwtError(f"malformed claim set: {exc}") from exc

    if expected_worker_id is not None and worker_id != expected_worker_id:
        raise JwtSignatureError(
            f"token issued for worker_id={worker_id!r}, this worker is {expected_worker_id!r}"
        )

    return Claims(
        tenant_id=tenant_id,
        worker_id=worker_id,
        scopes=scopes,
        jti=jti,
        exp=exp,
        nbf=nbf,
        aud=aud_claim,
    )


def authorize_token(token: str, required_scope: str) -> Claims:
    """Verify *token* against this worker's env config and require *required_scope*.

    Shared by the HTTP dependency and the QUIC frame guard. Reads
    ``ZAKURO_WORKER_ID`` (optional worker pin), ``ZAKURO_JWT_AUDIENCE``
    (default ``zakuro-worker``) and ``ZAKURO_JWT_LEEWAY_SECONDS`` (default 5).
    Raises a :class:`JwtError` subclass on any failure; the token is never
    echoed in the error.
    """
    worker_id = os.environ.get("ZAKURO_WORKER_ID") or None
    audience = os.environ.get("ZAKURO_JWT_AUDIENCE", "zakuro-worker")
    try:
        leeway = int(os.environ.get("ZAKURO_JWT_LEEWAY_SECONDS", "5"))
    except ValueError:
        leeway = 5
    claims = verify_jwt(
        token,
        expected_audience=audience,
        expected_worker_id=worker_id,
        leeway_seconds=leeway,
    )
    if not claims.has_scope(required_scope):
        raise JwtScopeError(f"missing scope {required_scope!r}")
    return claims


def derive_payload_hmac_key(*, jwt_signing_key: bytes, tenant_id: str) -> bytes:
    """HKDF-derive the per-tenant key used to verify postcard-envelope HMACs.

    Matches the Rust crate's derivation:
    ``HKDF-SHA256(jwt_signing_key, salt="zakuro-wire-v1", info=f"payload:{tenant_id}")``
    -- the same algorithm as :func:`zakuro.wire.keys.derive_payload_hmac_key`,
    which takes the mesh master key. Kept for the public 0.2.24 API.
    """
    if not jwt_signing_key:
        raise JwtError("jwt_signing_key must not be empty")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=_HMAC_KEY_LENGTH,
        salt=_HKDF_SALT,
        info=f"payload:{tenant_id}".encode(),
    )
    return hkdf.derive(jwt_signing_key)
