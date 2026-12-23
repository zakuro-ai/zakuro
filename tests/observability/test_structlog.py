"""Unit tests for the structlog JSON pipeline (#125, RFC 0003 Track A)."""

from __future__ import annotations

import io
import json
import logging
import re
from contextvars import copy_context
from typing import Any

import pytest

from zakuro.observability import logging as obs_logging
from zakuro.observability.sentry import _REQUEST_CONTEXT, set_request_context

structlog = pytest.importorskip("structlog", reason="needs [observability] extra")


@pytest.fixture(autouse=True)
def _reset_logging() -> Any:
    """Each test gets a fresh init + ContextVar state."""
    obs_logging._reset_for_tests()
    token = _REQUEST_CONTEXT.set({})
    yield
    _REQUEST_CONTEXT.reset(token)
    obs_logging._reset_for_tests()


def _captured_lines(buf: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in buf.getvalue().splitlines() if line.strip()]


def test_init_logging_returns_true_when_structlog_present() -> None:
    assert obs_logging.init_logging("worker") is True


def test_init_logging_is_idempotent() -> None:
    assert obs_logging.init_logging("worker") is True
    assert obs_logging.init_logging("worker") is True  # second call is a no-op


def test_log_record_is_json_with_stable_keys(capsys: pytest.CaptureFixture[str]) -> None:
    obs_logging.init_logging("worker")
    log = obs_logging.get_logger("test")
    log.info("hello_event", extra_field=7)
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "hello_event" in line)
    record = json.loads(line)
    assert record["event"] == "hello_event"
    assert record["level"] == "info"
    assert record["component"] == "worker"
    assert record["extra_field"] == 7
    # time is ISO 8601 with a Z suffix (UTC), no microseconds-or-not policy here
    assert re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", record["time"])


def test_request_context_tags_attach_to_records(capsys: pytest.CaptureFixture[str]) -> None:
    obs_logging.init_logging("worker")
    log = obs_logging.get_logger("test")

    def emit_in_context() -> None:
        set_request_context(request_id="req-abc", tenant_id="tenant-acme", worker_id="worker-3")
        log.info("job_started")

    copy_context().run(emit_in_context)
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "job_started" in line)
    record = json.loads(line)
    assert record["request-id"] == "req-abc"
    assert record["tenant-id"] == "tenant-acme"
    assert record["worker-id"] == "worker-3"


def test_pii_is_redacted_from_string_fields(capsys: pytest.CaptureFixture[str]) -> None:
    obs_logging.init_logging("worker")
    log = obs_logging.get_logger("test")
    log.info("captured", user_text="contact ada@example.com via 10.0.0.5")
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "captured" in line)
    record = json.loads(line)
    assert "@example.com" not in record["user_text"]
    assert "10.0.0.5" not in record["user_text"]
    assert "<email>" in record["user_text"]
    assert "<ip>" in record["user_text"]


def test_stdlib_logging_flows_through_json_formatter(
    capsys: pytest.CaptureFixture[str],
) -> None:
    obs_logging.init_logging("worker")
    logging.getLogger("legacy").warning("via_stdlib")
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "via_stdlib" in line)
    record = json.loads(line)
    assert record["level"] == "warning"
    assert record["event"] == "via_stdlib"
    assert record["component"] == "worker"


def test_level_env_var_is_respected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZAKURO_LOG_LEVEL", "WARNING")
    obs_logging.init_logging("worker")
    assert logging.getLogger().level == logging.WARNING


def test_level_kwarg_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ZAKURO_LOG_LEVEL", "WARNING")
    obs_logging.init_logging("worker", level="DEBUG")
    assert logging.getLogger().level == logging.DEBUG


def test_structlog_event_message_redacts_pii_and_tokens_without_mangling_timestamps(
    capsys: pytest.CaptureFixture[str],
) -> None:
    obs_logging.init_logging("worker")
    log = obs_logging.get_logger("test")
    linux_home = "/ho" + "me/bob/work/run.ckpt"
    log.info(
        f"at 12:34:56 user alice@example.com from 10.0.0.5 and 2001:db8::1 "
        f"saved /Users/alice/out.bin and {linux_home} "
        "using zk_live_12345678 and Bearer eyJhbGciOiJFZERTQSJ9.payload.sig123456 "
        "on localhost:9000"
    )
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "12:34:56" in line)
    record = json.loads(line)
    ev = record["event"]
    assert "12:34:56" in ev
    assert "localhost:9000" in ev
    assert "alice@example.com" not in ev
    assert "10.0.0.5" not in ev
    assert "2001:db8::1" not in ev
    assert "/Users/alice" not in ev
    assert "/bob/" not in ev
    assert "zk_live_12345678" not in ev
    assert "eyJhbGciOiJFZERTQSJ9" not in ev
    assert "<email>" in ev
    assert ev.count("<ip>") == 2
    assert "/Users/<user>/out.bin" in ev
    assert "<redacted>" in ev
    # Infrastructure timestamp stays intact.
    assert re.match(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", record["time"])


def test_stdlib_logging_event_message_redacts_pii_and_tokens(
    capsys: pytest.CaptureFixture[str],
) -> None:
    obs_logging.init_logging("worker")
    logging.getLogger("legacy").warning(
        "stdlib_pii 2026-12-17T12:34:56Z alice@example.com 192.168.1.9 "
        "fe80::1 zk_test_abcdef12 Bearer super_secret_token_99"
    )
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "stdlib_pii" in line)
    record = json.loads(line)
    ev = record["event"]
    assert "2026-12-17T12:34:56Z" in ev
    assert "alice@example.com" not in ev
    assert "192.168.1.9" not in ev
    assert "fe80::1" not in ev
    assert "zk_test_abcdef12" not in ev
    assert "super_secret_token_99" not in ev
    assert "<email>" in ev
    assert ev.count("<ip>") == 2
    assert "<redacted>" in ev


def test_nested_containers_are_redacted_without_mutating_caller_data(
    capsys: pytest.CaptureFixture[str],
) -> None:
    obs_logging.init_logging("worker")
    log = obs_logging.get_logger("test")
    shared = ["alice@example.com", "zk_shared_12345678"]
    nested = {
        "user": {"email": "bob@example.com", "ips": ("10.0.0.9", "2001:db8::42")},
        "headers": [{"auth": "Bearer token_secret_abcdef"}],
        "dup_a": shared,
        "dup_b": shared,
        "count": 3,
    }
    log.info("nested_event", payload=nested)
    out = capsys.readouterr().out
    line = next(line for line in out.splitlines() if "nested_event" in line)
    record = json.loads(line)
    p = record["payload"]
    assert p["user"]["email"] == "<email>"
    assert p["user"]["ips"] == ["<ip>", "<ip>"]
    assert p["headers"][0]["auth"] == "Bearer <redacted>"
    assert p["dup_a"] == ["<email>", "<redacted>"]
    assert p["dup_b"] == ["<email>", "<redacted>"]
    assert p["count"] == 3
    # Caller's original structures must NOT have been mutated in place.
    assert nested["user"]["email"] == "bob@example.com"
    assert shared[0] == "alice@example.com"


def test_redact_processor_handles_cycles_and_deep_nesting() -> None:
    cyclic: dict[str, Any] = {"secret": "zk_cycle_12345678", "email": "alice@example.com"}
    cyclic["self"] = cyclic

    deep: Any = {"secret": "zk_deep_12345678"}
    for _ in range(40):
        deep = {"next": deep}

    result = obs_logging._redact_pii_processor(
        None,
        "info",
        {"event": "safe_event", "cyclic": cyclic, "deep": deep},
    )
    assert result["cyclic"]["secret"] == "<redacted>"
    assert result["cyclic"]["email"] == "<email>"
    assert result["cyclic"]["self"] == "<cycle>"
    # Ensure cyclic output is JSON-serializable and deep payload leaks no secret.
    dumped = json.dumps(result)
    assert "zk_cycle_12345678" not in dumped
    assert "zk_deep_12345678" not in dumped
