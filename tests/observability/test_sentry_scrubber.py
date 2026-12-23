"""Unit tests for zakuro.observability.sentry._before_send.

The scrubber is exposed at module level so we can exercise it without
booting the Sentry SDK or hitting the network. Each test feeds a hand-
shaped event dict in and asserts the right thing was scrubbed / kept.
"""

from __future__ import annotations

import pytest

from zakuro.observability import sentry as sentry_obs
from zakuro.observability.sentry import _before_send, set_request_context


@pytest.fixture(autouse=True)
def reset_request_context():
    """Ensure ContextVar state doesn't leak between tests."""
    sentry_obs._REQUEST_CONTEXT.set({})
    yield
    sentry_obs._REQUEST_CONTEXT.set({})


def test_strips_email_from_user_field():
    event = {"user": {"id": "u123", "email": "alice@example.com"}}
    out = _before_send(event)
    assert "email" not in out["user"]
    assert out["user"]["id"] == "u123"


def test_strips_ip_and_username_from_user_field():
    event = {"user": {"ip_address": "192.168.1.42", "username": "alice"}}
    out = _before_send(event)
    assert "ip_address" not in out["user"]
    assert "username" not in out["user"]


def test_drops_request_body_entirely():
    event = {"request": {"data": "secret=hunter2", "method": "POST"}}
    out = _before_send(event)
    assert "data" not in out["request"]
    assert out["request"]["method"] == "POST"  # non-PII preserved


def test_redacts_sensitive_headers_case_insensitive():
    event = {
        "request": {
            "headers": {
                "Authorization": "Bearer secret-token",
                "Cookie": "session=abc",
                "X-API-Key": "k123",
                "User-Agent": "zakuro/1.0",
            }
        }
    }
    out = _before_send(event)
    assert out["request"]["headers"]["Authorization"] == "<redacted>"
    assert out["request"]["headers"]["Cookie"] == "<redacted>"
    assert out["request"]["headers"]["X-API-Key"] == "<redacted>"
    assert out["request"]["headers"]["User-Agent"] == "zakuro/1.0"


def test_redacts_emails_inside_log_messages():
    event = {
        "message": "user alice@example.com hit /api/v1/jobs",
        "extra": {"contact": "Reach me at bob@example.com please"},
    }
    out = _before_send(event)
    assert "<email>" in out["message"]
    assert "alice@example.com" not in out["message"]
    assert "<email>" in out["extra"]["contact"]
    assert "bob@example.com" not in out["extra"]["contact"]


def test_redacts_ipv4_addresses_inside_strings():
    event = {"message": "connection from 10.0.0.4 to 192.168.1.1 failed"}
    out = _before_send(event)
    assert "10.0.0.4" not in out["message"]
    assert "192.168.1.1" not in out["message"]
    assert out["message"].count("<ip>") == 2


def test_redacts_home_paths_inside_strings():
    event = {"message": "wrote checkpoint to /Users/alice/work/run.ckpt"}
    out = _before_send(event)
    assert "/Users/alice" not in out["message"]
    assert "/Users/<user>" in out["message"]


def test_preserves_non_pii_strings():
    event = {
        "message": "job j-42 finished",
        "level": "info",
        "extra": {"version": "0.2.6", "duration_ms": 123},
    }
    out = _before_send(event)
    assert out["message"] == "job j-42 finished"
    assert out["level"] == "info"
    assert out["extra"]["version"] == "0.2.6"
    assert out["extra"]["duration_ms"] == 123


def test_set_request_context_propagates_to_tags():
    set_request_context(
        request_id="req-1",
        tenant_id="tenant-acme",
        worker_id="worker-5",
    )
    event: dict = {}
    out = _before_send(event)
    assert out["tags"]["request-id"] == "req-1"
    assert out["tags"]["tenant-id"] == "tenant-acme"
    assert out["tags"]["worker-id"] == "worker-5"


def test_set_request_context_partial_update():
    set_request_context(request_id="req-1", tenant_id="tenant-acme")
    set_request_context(request_id="req-2")  # only request-id changes
    event: dict = {}
    out = _before_send(event)
    assert out["tags"]["request-id"] == "req-2"
    assert out["tags"]["tenant-id"] == "tenant-acme"


def test_handles_event_with_no_user_or_request():
    """A bare message-only event should survive untouched."""
    event = {"message": "all good"}
    out = _before_send(event)
    assert out["message"] == "all good"
    # tags dict is always created so callers can rely on its presence
    assert "tags" in out


def test_handles_user_field_that_is_not_a_dict():
    """The Sentry schema technically allows `user: None`; don't choke on it."""
    event = {"user": None, "message": "x"}
    out = _before_send(event)
    assert out["message"] == "x"


def test_redacts_pii_inside_breadcrumbs_list():
    """Breadcrumbs are lists of dicts and the scrubber must walk them."""
    event = {
        "breadcrumbs": [
            {"message": "connected from 192.168.1.10"},
            {"message": "user alice@example.com signed in"},
        ]
    }
    out = _before_send(event)
    for crumb in out["breadcrumbs"]:
        assert "192.168.1.10" not in crumb["message"]
        assert "alice@example.com" not in crumb["message"]


def test_redacts_zakuro_specific_sensitive_headers():
    event = {
        "request": {
            "headers": {
                "X-Broker-Api-Key": "zk_broker_12345678",
                "x-zakuro-token": "secret-z-tok",
                "X-Serving-Token": "secret-s-tok",
                "Set-Cookie": "sid=xyz",
                "Content-Type": "application/json",
            }
        }
    }
    out = _before_send(event)
    headers = out["request"]["headers"]
    assert headers["X-Broker-Api-Key"] == "<redacted>"
    assert headers["x-zakuro-token"] == "<redacted>"
    assert headers["X-Serving-Token"] == "<redacted>"
    assert headers["Set-Cookie"] == "<redacted>"
    assert headers["Content-Type"] == "application/json"


def test_redacts_api_keys_and_bearer_tokens_in_strings():
    event = {
        "message": (
            "auth failed for zk_live_abcd1234_ef56 with "
            "Bearer eyJhbGciOiJFZERTQSJ9.eyJzdWIiOiJ1MSJ9.sig_12345678"
        ),
        "extra": {
            "lower_bearer": "header bearer secret_token_value_99",
            "short_prose": "Bearer of good news",
        },
    }
    out = _before_send(event)
    assert "zk_live_abcd1234_ef56" not in out["message"]
    assert "eyJhbGciOiJFZERTQSJ9" not in out["message"]
    assert "<redacted>" in out["message"]
    assert "secret_token_value_99" not in out["extra"]["lower_bearer"]
    assert "Bearer <redacted>" in out["extra"]["lower_bearer"]
    assert out["extra"]["short_prose"] == "Bearer of good news"


@pytest.mark.parametrize(
    "addr",
    [
        "2001:0db8:85a3:0000:0000:8a2e:0370:7334",
        "2001:db8::1",
        "fe80::1",
        "fe80::1%eth0",
        "::1",
        "::ffff:192.0.2.128",
        "64:ff9b::192.0.2.33",
        "2001:db8::",
    ],
)
def test_redacts_genuine_ipv6_addresses(addr: str):
    event = {"message": f"peer {addr} disconnected"}
    out = _before_send(event)
    assert addr not in out["message"]
    assert out["message"] == "peer <ip> disconnected"


@pytest.mark.parametrize(
    "safe_text",
    [
        "started at 12:34:56",
        "ts=2026-12-17T12:34:56Z",
        "ts=2026-12-17T12:34:56.789123+00:00",
        "time 01:02:03 ok",
        "connecting to localhost:9000",
        "connecting to deadbeef:8080",
        "scope exec:fn worker:info metrics:read",
        "mac 00:1a:2b:3c:4d:5e",
        "rust error std::io::Error in foo::bar",
    ],
)
def test_ipv6_scrubber_preserves_timestamps_host_ports_and_identifiers(safe_text: str):
    event = {"message": safe_text}
    out = _before_send(event)
    assert out["message"] == safe_text


def test_scrub_strings_handles_tuples_and_cycles():
    cyclic: dict = {"contact": "alice@example.com", "pair": ("zk_secret_12345678", "ok")}
    cyclic["self"] = cyclic
    event = {"extra": cyclic}
    out = _before_send(event)
    assert out["extra"]["contact"] == "<email>"
    assert out["extra"]["pair"] == ("<redacted>", "ok")
    assert out["extra"]["self"] is out["extra"]
