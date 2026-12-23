"""IPv6-safe host:port parsing and URI formatting helpers."""

from __future__ import annotations

from urllib.parse import urlsplit


def bracket_host(host: str) -> str:
    """Wrap an IPv6 literal in brackets if not already bracketed."""
    cleaned = host.strip()
    if ":" in cleaned and not (cleaned.startswith("[") and cleaned.endswith("]")):
        return f"[{cleaned.strip('[]')}]"
    return cleaned


def format_host_port(host: str, port: int) -> str:
    """Format ``host`` and ``port`` as ``host:port`` or ``[ipv6]:port``."""
    return f"{bracket_host(host)}:{port}"


def format_url(scheme: str, host: str, port: int, path: str = "") -> str:
    """Format ``scheme://host:port[path]`` with IPv6 bracketing."""
    return f"{scheme}://{format_host_port(host, port)}{path}"


def split_host_port(endpoint: str, default_port: int | None = None) -> tuple[str, int | None]:
    """Parse ``host[:port]``, ``[ipv6][:port]``, or a full URL into ``(host, port)``.

    Returns the unbracketed host string (matching ``urllib.parse.urlsplit.hostname``)
    and an integer port (or ``default_port`` when no port is present).
    """
    text = endpoint.strip()
    if not text:
        return "", default_port

    if "://" in text:
        parsed = urlsplit(text)
        host = parsed.hostname or ""
        port = parsed.port if parsed.port is not None else default_port
        return host, port

    authority = text.split("/", 1)[0]
    if authority.startswith("["):
        end = authority.find("]")
        if end != -1:
            host = authority[1:end]
            rest = authority[end + 1 :]
            if rest.startswith(":") and rest[1:]:
                return host, int(rest[1:])
            return host, default_port

    # Bare IPv6 literal without brackets (two or more colons) has no port.
    if authority.count(":") > 1:
        return authority, default_port

    if ":" in authority:
        host, port_s = authority.rsplit(":", 1)
        if port_s:
            return host, int(port_s)
        return host, default_port

    return authority, default_port
