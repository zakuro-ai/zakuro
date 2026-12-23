"""Signed job receipt collection and offline verification (ZC-0026 / ZC-0031)."""

from __future__ import annotations

import base64
import hashlib
import json
import struct

import cloudpickle
import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import zakuro as zk
from zakuro.mesh import NodeInfo
from zakuro.receipts import RECEIPT_DOMAIN, RECEIPT_HEADER, WANT_RECEIPT_HEADER


def _node(i: int) -> NodeInfo:
    return NodeInfo(
        endpoint=f"192.0.2.{i}:9000",
        node_id=f"zc://node-{i:016x}",
        name=f"n{i}",
        workers={f"w{i}"},
    )


def _double(x: int) -> int:
    return x * 2


def _results_frame(ids: list[int]) -> bytes:
    body = b""
    for job_id in ids:
        payload = cloudpickle.dumps(job_id * 2)
        body += struct.pack("<I", job_id) + bytes([0]) + struct.pack("<I", len(payload)) + payload
    return body


def _make_signed_receipt(
    priv: Ed25519PrivateKey,
    *,
    version: int = 2,
    use_domain: bool = True,
    amount: str = "12.500000",
    raw_json_override: str | None = None,
) -> tuple[str, dict[str, object], bytes]:
    raw_pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    kid = hashlib.sha256(raw_pub).hexdigest()[:16]
    body = {
        "schema": "zakuro.job_receipt",
        "v": version,
        "kind": "transaction",
        "issued_at": "2026-12-07T00:00:00Z",
        "issuer": "hub.zakuro-ai.com",
        "signer": {"alg": "Ed25519", "kid": kid},
        "trust_level": "unattested",
        "settlement": {"amount": amount, "currency": "JPY", "status": "completed"},
    }
    receipt_json = raw_json_override or json.dumps(body, sort_keys=True, separators=(",", ":"))
    raw_bytes = receipt_json.encode("utf-8")
    msg = (RECEIPT_DOMAIN + raw_bytes) if use_domain else raw_bytes
    sig_b64 = base64.b64encode(priv.sign(msg)).decode("ascii")
    doc: dict[str, object] = {
        "receipt_hash": hashlib.sha256(raw_bytes).hexdigest(),
        "receipt_json": receipt_json,
        "signature": sig_b64,
        "executor_statement": {"present": False, "reason": "test"},
    }
    header_val = base64.b64encode(json.dumps(doc).encode("utf-8")).decode("ascii")
    return header_val, doc, raw_pub


def test_receipts_collected_from_headers_at_zero_extra_requests(monkeypatch) -> None:
    priv = Ed25519PrivateKey.generate()
    header_val, doc, raw_pub = _make_signed_receipt(priv, amount="75.000000")
    calls: list[tuple[str, dict[str, str]]] = []
    replies = [
        {
            "ids": [0, 2],
            "headers": {
                "X-Zakuro-Cost": "75.0",
                "X-Zakuro-Balance": "1425.0",
                "X-Zakuro-Batch-Id": "b1",
                RECEIPT_HEADER: header_val,
            },
        },
        {
            "ids": [1, 3],
            "headers": {
                "X-Zakuro-Cost": "10.0",
                "X-Zakuro-Balance": "1415.0",
                "X-Zakuro-Batch-Id": "b2",
                RECEIPT_HEADER: "not-valid-base64!!!",  # must not lose job results
            },
        },
    ]

    class FakeClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_e) -> bool:
            return False

        def post(self, url: str, headers: dict[str, str] | None = None, **_kw) -> httpx.Response:
            calls.append((url, dict(headers or {})))
            spec = replies.pop(0)
            return httpx.Response(200, content=_results_frame(spec["ids"]), headers=spec["headers"])

    monkeypatch.setenv("ZAKURO_API_KEY", "k-test")
    monkeypatch.setenv("ZAKURO_ALLOW_INSECURE_HTTP", "1")
    monkeypatch.setattr(httpx, "Client", FakeClient)

    task = zk.Task()
    for i in range(4):
        task.add(_double, i)
    results = task.run([_node(1), _node(2)], reconcile=False)

    assert len(calls) == 2
    assert [r.ok for r in results] == [True] * 4
    collected = task.receipts()
    assert len(collected) == 1
    assert collected[0].receipt_json == doc["receipt_json"]
    assert collected[0].receipt_hash == doc["receipt_hash"]
    assert collected[0].raw_header == header_val
    assert collected[0].batch_id == "b1"
    verdict = zk.verify_receipt(collected[0], public_key=raw_pub)
    assert verdict and verdict.ok
    assert verdict.key_source == "given"
    assert verdict.trust_level == "unattested"


def test_verify_receipt_checks_verbatim_bytes_and_rejects_tampering(tmp_path) -> None:
    priv = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    header_val, doc, raw_pub = _make_signed_receipt(priv, version=2, use_domain=True)
    pub_b64 = base64.b64encode(raw_pub).decode("ascii")
    other_hex = other.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()

    # Valid v2 receipt verifies with base64, hex, or raw bytes — also via bare header line.
    ok_res = zk.verify_receipt(f"{RECEIPT_HEADER}: {header_val}", public_key=pub_b64)
    assert ok_res.ok and not ok_res.legacy
    assert ok_res.receipt_hash == doc["receipt_hash"]

    # Re-formatted whitespace (same semantic JSON, different bytes) MUST fail signature check.
    pretty_json = json.dumps(json.loads(str(doc["receipt_json"])), indent=2)
    tampered_doc = {
        "receipt_json": pretty_json,
        "signature": doc["signature"],
    }
    bad_bytes = zk.verify_receipt(tampered_doc, public_key=raw_pub)
    assert not bad_bytes and bad_bytes.error == "bad signature"

    # Unknown key fails cleanly.
    wrong_key = zk.verify_receipt(doc, public_key=other_hex)
    assert not wrong_key and "not in the key set" in (wrong_key.error or "")

    # Legacy v1 bare-bytes signature accepted; v2 body signed without domain tag rejected.
    _, v1_doc, _ = _make_signed_receipt(priv, version=1, use_domain=False)
    v1_res = zk.verify_receipt(v1_doc, public_key=raw_pub)
    assert v1_res.ok and v1_res.legacy

    _, bad_v2_doc, _ = _make_signed_receipt(priv, version=2, use_domain=False)
    bad_v2_res = zk.verify_receipt(bad_v2_doc, public_key=raw_pub)
    assert not bad_v2_res and bad_v2_res.error == "bad signature"

    # Pinned key file in ZAKURO_HOME verifies offline with key_source == "pinned".
    (tmp_path / "receipt_pubkeys.json").write_text(
        json.dumps({"keys": [{"pubkey": pub_b64, "kid": ok_res.kid, "pinned_at": 1}]}),
        encoding="utf-8",
    )
    pinned_res = zk.verify_receipt(doc, pin_dir=tmp_path)
    assert pinned_res.ok and pinned_res.key_source == "pinned"


def test_run_reconcile_requests_and_includes_verified_receipts(monkeypatch) -> None:
    from zakuro import task as task_mod

    priv = Ed25519PrivateKey.generate()
    header_val, doc, raw_pub = _make_signed_receipt(priv, amount="75.000000")
    sent_headers: list[dict[str, str]] = []
    balances = [1500.0, 1425.0]

    class FakeClient:
        def __init__(self, *_a, **_kw) -> None:
            pass

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_e) -> bool:
            return False

        def post(self, _url: str, headers: dict[str, str] | None = None, **_kw) -> httpx.Response:
            sent_headers.append(dict(headers or {}))
            return httpx.Response(
                200,
                content=_results_frame([0, 1]),
                headers={
                    "X-Zakuro-Cost": "75.0",
                    "X-Zakuro-Balance": "1425.0",
                    "X-Zakuro-Batch-Id": "b-rec",
                    RECEIPT_HEADER: header_val,
                },
            )

    monkeypatch.setenv("ZAKURO_API_KEY", "k-test")
    monkeypatch.setenv("ZAKURO_ALLOW_INSECURE_HTTP", "1")
    monkeypatch.setattr(httpx, "Client", FakeClient)
    monkeypatch.setattr(task_mod, "dashboard_balance", lambda *_a, **_k: balances.pop(0))
    monkeypatch.setattr(task_mod, "settled_balance", lambda *_a, **_k: balances.pop(0))

    task = zk.Task().add(_double, 0).add(_double, 1)
    results = task.run([_node(1)], reconcile=True)

    assert [r.value for r in results] == [0, 2]
    assert sent_headers[0].get(WANT_RECEIPT_HEADER) == "1"
    assert task.reconciliation.agrees is True
    assert len(task.reconciliation.receipts) == 1
    assert task.receipts() == task.reconciliation.receipts
    assert "1 receipt(s)" in str(task.reconciliation)
    assert zk.verify_receipt(task.receipts()[0], public_key=raw_pub).ok
    assert task.receipts()[0].receipt_hash == doc["receipt_hash"]


def test_pinned_keys_stat_cache_hits_and_invalidates_on_edit_or_delete(
    monkeypatch, tmp_path
) -> None:
    import os
    from pathlib import Path

    from zakuro import receipts as rec_mod

    rec_mod.reset_cache()
    priv1 = Ed25519PrivateKey.generate()
    priv2 = Ed25519PrivateKey.generate()
    _, doc1, pub1 = _make_signed_receipt(priv1)
    _, doc2, pub2 = _make_signed_receipt(priv2)
    pub1_b64 = base64.b64encode(pub1).decode("ascii")
    pub2_b64 = base64.b64encode(pub2).decode("ascii")

    pin_file = tmp_path / "receipt_pubkeys.json"
    pin_file.write_text(json.dumps({"keys": [{"pubkey": pub1_b64}]}), encoding="utf-8")

    reads = {"n": 0}
    orig_read_text = Path.read_text

    def counting_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self == pin_file:
            reads["n"] += 1
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    try:
        for _ in range(10):
            res = zk.verify_receipt(doc1, pin_dir=tmp_path)
            assert res.ok and res.key_source == "pinned"
        assert reads["n"] == 1

        # Editing the pin file invalidates the stat cache immediately.
        pin_file.write_text(
            json.dumps({"keys": [{"pubkey": pub1_b64}, {"pubkey": pub2_b64}]}),
            encoding="utf-8",
        )
        st = pin_file.stat()
        os.utime(pin_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        res2 = zk.verify_receipt(doc2, pin_dir=tmp_path)
        assert res2.ok and res2.key_source == "pinned"
        assert reads["n"] == 2

        # Removing the pin file invalidates the cache immediately.
        pin_file.unlink()
        assert rec_mod._load_pinned_keys(tmp_path) == []
    finally:
        rec_mod.reset_cache()


def test_hub_pubkey_ttl_cache_rotation_and_cooldown_against_forged_kid_storm(
    monkeypatch, tmp_path
) -> None:
    from zakuro import receipts as rec_mod
    from zakuro.processors import _http_pool

    rec_mod.reset_cache()
    now = [1000.0]
    monkeypatch.setattr(rec_mod.time, "monotonic", lambda: now[0])

    priv_old = Ed25519PrivateKey.generate()
    priv_new = Ed25519PrivateKey.generate()
    priv_forged = Ed25519PrivateKey.generate()
    _, doc_old, pub_old = _make_signed_receipt(priv_old)
    _, doc_new, pub_new = _make_signed_receipt(priv_new)
    _, doc_forged, _ = _make_signed_receipt(priv_forged)

    pub_old_b64 = base64.b64encode(pub_old).decode("ascii")
    pub_new_b64 = base64.b64encode(pub_new).decode("ascii")
    served_keys = [[{"pubkey": pub_old_b64}]]
    gets: list[str] = []

    def fake_pooled_get(url: str, **kwargs: object) -> httpx.Response:
        gets.append(url)
        return httpx.Response(200, json={"keys": served_keys[0]})

    monkeypatch.setattr(_http_pool, "pooled_get", fake_pooled_get)
    hub = "https://hub.example.test"
    try:
        # 20 consecutive verifications against the Hub make only 1 HTTP GET.
        for _ in range(20):
            res = zk.verify_receipt(doc_old, hub_url=hub, pin_dir=tmp_path)
            assert res.ok and res.key_source == "fetched"
        assert len(gets) == 1

        # Hub rotates key: unknown kid triggers ONE forced refresh and succeeds immediately.
        served_keys[0] = [{"pubkey": pub_old_b64}, {"pubkey": pub_new_b64}]
        rot_res = zk.verify_receipt(doc_new, hub_url=hub, pin_dir=tmp_path)
        assert rot_res.ok and rot_res.key_source == "fetched"
        assert len(gets) == 2

        # Subsequent verifications with the rotated key hit the updated cache (0 extra GETs).
        for _ in range(10):
            assert zk.verify_receipt(doc_new, hub_url=hub, pin_dir=tmp_path).ok
        assert len(gets) == 2

        # Forged unknown kid storm within cooldown window triggers 0 extra GETs.
        for _ in range(25):
            bad = zk.verify_receipt(doc_forged, hub_url=hub, pin_dir=tmp_path)
            assert not bad and "not in the key set" in (bad.error or "")
        assert len(gets) == 2

        # Past refresh cooldown: at most ONE forced refresh happens, then cooldown gates again.
        now[0] += rec_mod._HUB_KEY_REFRESH_COOLDOWN_SECONDS + 1.0
        for _ in range(10):
            assert not zk.verify_receipt(doc_forged, hub_url=hub, pin_dir=tmp_path).ok
        assert len(gets) == 3

        # Past full TTL (300s): normal cache expiry refetches.
        now[0] += rec_mod._HUB_KEY_CACHE_TTL_SECONDS + 1.0
        assert zk.verify_receipt(doc_new, hub_url=hub, pin_dir=tmp_path).ok
        assert len(gets) == 4
    finally:
        rec_mod.reset_cache()
