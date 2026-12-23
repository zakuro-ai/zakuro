"""ZAK-0017: the account key is never sent over plain http to a remote host."""

from __future__ import annotations

import httpx
import pytest

from zakuro.config import Config
from zakuro.model import Model
from zakuro.security import InsecureTransportError, ensure_secure_for_key

UUID = "123e4567-e89b-12d3-a456-426614174000"


def test_default_hub_url_is_https():
    assert Config().hub_url.startswith("https://")


@pytest.mark.parametrize(
    "url",
    [
        "https://hub.zakuro-ai.com",
        "HTTPS://hub.zakuro-ai.com",
        "wss://hub.zakuro-ai.com/ws",
        "WSS://hub.zakuro-ai.com/ws",
        "http://localhost:9000",
        "http://127.0.0.1:9000",
        "http://127.5.6.7:9000",
        "http://[::1]:9000",
        "http://10.13.13.202:3960",
        "ws://localhost:9000/ws",
        "ws://127.0.0.1:9000/ws",
        "ws://[::1]:9000/ws",
        "ws://10.13.13.202:3960/ws",
    ],
)
def test_allowed_urls(url, monkeypatch):
    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    ensure_secure_for_key(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://hub.example.com",
        "ws://hub.example.com/ws",
        "WS://hub.example.com/ws",
    ],
)
def test_plain_http_and_ws_remote_refused(url, monkeypatch):
    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(InsecureTransportError, match="ZAKURO_ALLOW_INSECURE_HTTP"):
        ensure_secure_for_key(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://hub.example.com",
        "ws://hub.example.com/ws",
    ],
)
def test_opt_in_allows_plain_http_and_ws(url, monkeypatch):
    monkeypatch.setenv("ZAKURO_ALLOW_INSECURE_HTTP", "1")
    ensure_secure_for_key(url)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://hub.example.com/data",
        "FTP://localhost/data",
        "file:///etc/passwd",
        "gopher://hub.example.com",
        "tcp://hub.example.com:9000",
        "zc://hub.example.com:9000",
    ],
)
def test_unsupported_schemes_always_refused(url, monkeypatch):
    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(InsecureTransportError, match="unsupported scheme"):
        ensure_secure_for_key(url)

    # ZAKURO_ALLOW_INSECURE_HTTP only opts in to http/ws, never ftp/file/etc.
    monkeypatch.setenv("ZAKURO_ALLOW_INSECURE_HTTP", "1")
    with pytest.raises(InsecureTransportError, match="unsupported scheme"):
        ensure_secure_for_key(url)


def _no_post(monkeypatch):
    calls = []
    monkeypatch.setattr(httpx, "post", lambda *a, **k: calls.append(1))
    return calls


def test_chat_key_not_sent_over_plain_http(monkeypatch):
    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    calls = _no_post(monkeypatch)
    m = Model(UUID, broker="http://broker.example.com:9000", api_key="zk_secret")
    with pytest.raises(InsecureTransportError):
        m.chat([{"role": "user", "content": "hi"}])
    assert calls == []


def test_transcribe_key_not_sent_over_plain_http(monkeypatch, tmp_path):
    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    calls = _no_post(monkeypatch)
    clip = tmp_path / "a.wav"
    clip.write_bytes(b"x")
    m = Model(UUID, hub="http://hub.example.com", api_key="zk_secret")
    with pytest.raises(InsecureTransportError):
        m.transcribe(clip)
    assert calls == []


def test_reconcile_balance_withholds_key_over_plain_http(monkeypatch):
    from zakuro import mesh, reconcile

    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    monkeypatch.setattr(mesh, "api_url", lambda: "http://dash.example.com")
    monkeypatch.setattr(mesh, "api_key", lambda: "zk_secret")
    monkeypatch.setattr(mesh, "account_id", lambda: "u1")
    calls = []
    monkeypatch.setattr(httpx, "get", lambda *a, **k: calls.append(1))
    assert reconcile.dashboard_balance() is None
    assert calls == []


@pytest.mark.parametrize(
    "host",
    [
        "10.13.13.0",
        "10.13.13.1",
        "10.13.13.202",
        "10.13.13.255",
    ],
)
def test_needs_proxy_accepts_strict_mesh_ipv4_cidr(host: str) -> None:
    from zakuro.mesh import _needs_proxy

    assert _needs_proxy(host) is True


@pytest.mark.parametrize(
    "host",
    [
        "10.13.13.evil.com",
        "10.13.13.1.nip.io",
        "10.13.13.1.attacker.example",
        "10.13.13.256",
        "10.13.13.1:9000",
        "10.13.13.01",
        "10.13.13.",
        "10.13.14.1",
        "127.0.0.1",
        "::1",
        "",
    ],
)
def test_needs_proxy_rejects_lookalike_hostnames_and_non_mesh_hosts(host: str) -> None:
    from zakuro.mesh import _needs_proxy

    assert _needs_proxy(host) is False


@pytest.mark.parametrize(
    "url",
    [
        "http://10.13.13.evil.com",
        "http://10.13.13.evil.com:9000/execute",
        "http://10.13.13.1.nip.io",
        "http://10.13.13.1.nip.io:3960/me",
        "ws://10.13.13.evil.com/ws",
        "ws://10.13.13.1.nip.io/ws",
        "http://10.13.13.256:9000",
        "http://10.13.14.1:9000",
    ],
)
def test_mesh_prefix_lookalike_hostnames_refused_for_key_transport(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ZAKURO-0017: attacker domains sharing the mesh prefix cannot bypass cleartext refusal."""
    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(InsecureTransportError, match="ZAKURO_ALLOW_INSECURE_HTTP"):
        ensure_secure_for_key(url)


def test_client_refuses_bearer_token_to_mesh_lookalike_hostname(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from zakuro.client import ZakuroClient
    from zakuro.compute import Compute

    monkeypatch.delenv("ZAKURO_ALLOW_INSECURE_HTTP", raising=False)
    client = ZakuroClient(
        Compute(host="10.13.13.evil.com", port=3960, verify=False),
        config=Config(auth_token="zk_secret"),
    )
    with pytest.raises(InsecureTransportError):
        client._auth_headers()
