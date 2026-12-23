"""Refuse to send the account key over cleartext or non-allowlisted transports (ZAKURO-0017).

The key is a bearer credential: anyone on the path can read and replay it. It
may therefore only be attached to a request whose URL uses a secure scheme
(``https://`` or ``wss://``), or plain ``http://`` / ``ws://`` to loopback or
a mesh address (reached through the sidecar's encrypted tunnel). A plain
``http://`` or ``ws://`` URL to anything else is refused unless
``ZAKURO_ALLOW_INSECURE_HTTP`` is set to a truthy value. Any other scheme
(such as ``ftp://``) is always refused.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

ALLOW_INSECURE_ENV = "ZAKURO_ALLOW_INSECURE_HTTP"

_SECURE_SCHEMES = frozenset({"https", "wss"})
_CLEARTEXT_SCHEMES = frozenset({"http", "ws"})


class InsecureTransportError(RuntimeError):
    """Raised when the account key would be sent over an insecure transport."""


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def insecure_http_allowed() -> bool:
    return os.environ.get(ALLOW_INSECURE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def ensure_secure_for_key(url: str) -> None:
    """Raise :class:`InsecureTransportError` if the key must not go to ``url``."""
    cleaned = url.strip()
    parts = urlsplit(cleaned if "://" in cleaned else f"http://{cleaned}")
    scheme = parts.scheme.lower()
    if scheme in _SECURE_SCHEMES:
        return
    if scheme not in _CLEARTEXT_SCHEMES:
        raise InsecureTransportError(
            f"Refusing to send the account key over unsupported scheme {scheme!r}. "
            "Use an https:// or wss:// URL."
        )
    host = parts.hostname or ""
    if _is_loopback(host) or insecure_http_allowed():
        return
    from zakuro.mesh import _needs_proxy

    if _needs_proxy(host):
        return
    secure_alt = "wss://" if scheme == "ws" else "https://"
    raise InsecureTransportError(
        f"Refusing to send the account key over plain {scheme} to {host!r}. "
        f"Use an {secure_alt} URL, or set {ALLOW_INSECURE_ENV}=1 to allow it "
        "(self-hosted plain-http hub)."
    )
