"""Tests for zakuro.dataset — the zk.dataset(ref).load() SDK surface.

Every HTTP call is faked at ``httpx.get``, the same seam ``test_model.py``
uses for ``httpx.post``. What is under test is the client's own behaviour:
which routes it picks for which reference shape, that it verifies what it
downloaded, that it caches by digest, and that it parses each format into
rows rather than handing back bytes.
"""

from __future__ import annotations

import hashlib
import json

import httpx
import pytest

import zakuro as zk
from zakuro.dataset import (
    PROD_API_URL,
    STAGING_API_URL,
    Dataset,
    DatasetError,
    DatasetFormatError,
    DatasetNotFoundError,
    DatasetPathError,
    resolve_api_url,
)

UUID = "e629e662-1d32-4e52-88e9-b0e83416c852"
DIGEST = "f" * 64
CSV = b"text,label\nThe film was fantastic,positive\nTerrible service,negative\n"


@pytest.fixture(autouse=True)
def _clean_auth_env(monkeypatch):
    """Isolate public-dataset tests from any ambient shell API key."""
    monkeypatch.delenv("ZAKURO_API_KEY", raising=False)


def _sha(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


class _Resp:
    def __init__(self, status_code: int, payload=None, content: bytes = b""):
        self.status_code = status_code
        self._payload = payload
        self.content = content
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def _routes(files=None, body=CSV, name="sentiment-mini"):
    """A fake marketplace, plus the call log, for one single-file dataset."""
    files = files or [{"path": "data.csv", "sha256": _sha(body), "size_bytes": len(body)}]
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        if "/resolve" in url:
            return _Resp(
                200,
                {
                    "canonical": f"zc://alice/{name}@sha256:{DIGEST}",
                    "dataset_id": UUID,
                    "digest": DIGEST,
                    "size_bytes": len(body),
                    "owner": "alice",
                    "name": name,
                },
            )
        if url.endswith(f"/api/datasets/{UUID}"):
            return _Resp(
                200,
                {
                    "id": UUID,
                    "name": name,
                    "owner_handle": "alice",
                    "latest_version": {"digest": DIGEST, "size_bytes": len(body), "files": files},
                },
            )
        if f"/versions/{DIGEST}/files/" in url:
            return _Resp(200, content=body)
        if f"/versions/{DIGEST}" in url:
            return _Resp(200, {"digest": DIGEST, "files": files})
        return _Resp(404, {"detail": {"errors": ["not found"]}})

    return fake_get, calls


class TestApiUrlResolution:
    def test_defaults_to_production(self, monkeypatch):
        monkeypatch.delenv("ZAKURO_API_URL", raising=False)
        monkeypatch.delenv("ZAKURO_ENV", raising=False)
        assert resolve_api_url(None) == PROD_API_URL

    def test_production_is_a_host_that_actually_resolves(self):
        # Pin the live production hub host so a stale default cannot slip back in.
        assert PROD_API_URL == "https://hub.zakuro-ai.com"

    def test_zakuro_env_selects_staging(self, monkeypatch):
        monkeypatch.delenv("ZAKURO_API_URL", raising=False)
        monkeypatch.setenv("ZAKURO_ENV", "staging")
        assert resolve_api_url(None) == STAGING_API_URL

    def test_an_explicit_api_url_env_var_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("ZAKURO_ENV", "staging")
        monkeypatch.setenv("ZAKURO_API_URL", "http://localhost:8000")
        assert resolve_api_url(None) == "http://localhost:8000"

    def test_an_argument_beats_every_environment_variable(self, monkeypatch):
        monkeypatch.setenv("ZAKURO_API_URL", "http://localhost:8000")
        assert resolve_api_url("http://other:9000") == "http://other:9000"

    def test_a_trailing_slash_is_trimmed(self):
        assert resolve_api_url("http://x/") == "http://x"


class TestReferenceRouting:
    def test_a_named_reference_goes_through_resolve(self, monkeypatch, tmp_path):
        fake_get, calls = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        zk.dataset("zc://alice/sentiment-mini", api_url="http://x", cache_dir=tmp_path).load()
        assert any("/resolve" in c for c in calls)

    def test_a_uuid_reference_never_calls_resolve(self, monkeypatch, tmp_path):
        # The marketplace's _REF_RE requires owner/name and answers 422 for a
        # bare uuid, so this shape has to take the detail route instead.
        fake_get, calls = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        zk.dataset(f"zc://{UUID}", api_url="http://x", cache_dir=tmp_path).load()
        assert not any("/resolve" in c for c in calls)

    def test_a_bare_uuid_is_accepted(self, monkeypatch, tmp_path):
        fake_get, calls = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        rows = zk.dataset(UUID, api_url="http://x", cache_dir=tmp_path).load()
        assert len(rows) == 2

    def test_a_reference_that_is_not_one_is_rejected(self):
        with pytest.raises(ValueError):
            Dataset("https://example.com/x")


class TestLoad:
    def test_csv_becomes_a_list_of_dicts(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        rows = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load()
        assert rows == [
            {"text": "The film was fantastic", "label": "positive"},
            {"text": "Terrible service", "label": "negative"},
        ]

    def test_tsv_is_split_on_tabs(self, monkeypatch, tmp_path):
        body = b"id\ttext\n1\thi there\n"
        fake_get, _ = _routes(
            files=[{"path": "d.tsv", "sha256": _sha(body), "size_bytes": len(body)}], body=body
        )
        monkeypatch.setattr(httpx, "get", fake_get)
        rows = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load()
        assert rows == [{"id": "1", "text": "hi there"}]

    def test_jsonl_keeps_native_types(self, monkeypatch, tmp_path):
        # Unlike the hub preview, which stringifies for display, the SDK hands
        # back what was in the file.
        body = b'{"id": 1, "ok": true}\n{"id": 2, "ok": false}\n'
        fake_get, _ = _routes(
            files=[{"path": "d.jsonl", "sha256": _sha(body), "size_bytes": len(body)}], body=body
        )
        monkeypatch.setattr(httpx, "get", fake_get)
        rows = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load()
        assert rows == [{"id": 1, "ok": True}, {"id": 2, "ok": False}]

    def test_a_json_array_loads(self, monkeypatch, tmp_path):
        body = b'[{"id": 1}, {"id": 2}]'
        fake_get, _ = _routes(
            files=[{"path": "d.json", "sha256": _sha(body), "size_bytes": len(body)}], body=body
        )
        monkeypatch.setattr(httpx, "get", fake_get)
        rows = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load()
        assert rows == [{"id": 1}, {"id": 2}]

    def test_limit_truncates_the_returned_rows(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        rows = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load(limit=1)
        assert len(rows) == 1

    def test_an_unparseable_format_raises_rather_than_returning_nothing(
        self, monkeypatch, tmp_path
    ):
        # The SDK caller asked for rows; silently handing back [] would be a
        # worse answer than saying the format has no reader.
        body = b"PAR1\x00\x00"
        fake_get, _ = _routes(
            files=[{"path": "d.parquet", "sha256": _sha(body), "size_bytes": len(body)}], body=body
        )
        monkeypatch.setattr(httpx, "get", fake_get)
        with pytest.raises(DatasetFormatError):
            zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load()

    def test_a_named_file_can_be_chosen(self, monkeypatch, tmp_path):
        body = CSV
        files = [
            {"path": "b.csv", "sha256": _sha(body), "size_bytes": len(body)},
            {"path": "a.csv", "sha256": _sha(body), "size_bytes": len(body)},
        ]
        fake_get, _ = _routes(files=files, body=body)
        monkeypatch.setattr(httpx, "get", fake_get)
        rows = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load(path="b.csv")
        assert len(rows) == 2

    def test_an_unknown_file_name_is_an_error(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        with pytest.raises(FileNotFoundError):
            zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load(path="nope.csv")


class TestIntegrity:
    def test_a_corrupted_download_is_refused(self, monkeypatch, tmp_path):
        fake_get, _ = _routes(files=[{"path": "d.csv", "sha256": "0" * 64, "size_bytes": len(CSV)}])
        monkeypatch.setattr(httpx, "get", fake_get)
        with pytest.raises(OSError, match="sha256"):
            zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).download()

    def test_poisoned_cache_file_is_detected_and_refetched_atomically(self, monkeypatch, tmp_path):
        fake_get, calls = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        cache_dir = tmp_path / "cache"
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=cache_dir)
        assert len(d.load()) == 2
        cached_file = cache_dir / DIGEST / "data.csv"
        assert cached_file.read_bytes() == CSV

        # Poison the on-disk cache entry; next fetch must detect sha256 mismatch,
        # re-fetch from remote, and atomically repair the cached file.
        cached_file.write_bytes(b"text,label\npoisoned,bad\n")
        file_calls_before = sum("/files/" in c for c in calls)
        rows = d.load()
        assert len(rows) == 2
        assert rows[0]["label"] == "positive"
        assert sum("/files/" in c for c in calls) == file_calls_before + 1
        assert cached_file.read_bytes() == CSV
        # No leftover temporary files.
        assert [p.name for p in (cache_dir / DIGEST).iterdir()] == ["data.csv"]

    def test_download_repairs_corrupted_dest_file(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        dest = tmp_path / "out"
        dest.mkdir()
        (dest / "data.csv").write_bytes(b"corrupt")
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path / "cache")
        d.download(dest=dest)
        assert (dest / "data.csv").read_bytes() == CSV


class TestPathSafety:
    @pytest.mark.parametrize(
        "bad_path",
        [
            "/etc/passwd",
            "../escape.csv",
            "sub/../../escape.csv",
            "sub\\evil.csv",
            "data\x00.csv",
            "C:/evil.csv",
            "",
            ".",
            "..",
            "a//b.csv",
            "/leading/slash.csv",
        ],
    )
    def test_unsafe_remote_file_paths_are_rejected(self, monkeypatch, tmp_path, bad_path):
        secret = tmp_path / "outside.csv"
        secret.write_bytes(b"secret,data\n1,2\n")
        files = [{"path": bad_path, "sha256": _sha(CSV), "size_bytes": len(CSV)}]
        fake_get, calls = _routes(files=files)
        monkeypatch.setattr(httpx, "get", fake_get)
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path / "cache")
        with pytest.raises((DatasetPathError, DatasetError, ValueError)):
            d.load()
        with pytest.raises((DatasetPathError, DatasetError, ValueError)):
            d.download(dest=tmp_path / "dest")
        # Never even issued a file download for a traversal path.
        assert not any("/files/" in c for c in calls)

    @pytest.mark.parametrize(
        "bad_digest",
        [
            "../escape",
            "a/b",
            "/tmp",
            ".",
            "..",
            "abc\\def",
            "abc\x00def",
            "",
        ],
    )
    def test_unsafe_remote_digest_is_rejected(self, tmp_path, bad_digest):
        d = Dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path / "cache")
        d._meta = {
            "dataset_id": UUID,
            "digest": bad_digest,
            "name": "d",
            "files": [{"path": "data.csv", "sha256": _sha(CSV), "size_bytes": len(CSV)}],
            "size_bytes": len(CSV),
        }
        with pytest.raises(DatasetPathError):
            d.load()
        with pytest.raises(DatasetPathError):
            d.download(dest=tmp_path / "dest")

    def test_symlink_escape_inside_cache_is_rejected(self, monkeypatch, tmp_path):
        outside = tmp_path / "outside.txt"
        outside.write_bytes(b"sensitive")
        cache_dir = tmp_path / "cache"
        version_dir = cache_dir / DIGEST
        version_dir.mkdir(parents=True)
        (version_dir / "data.csv").symlink_to(outside)

        fake_get, calls = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=cache_dir)
        with pytest.raises(DatasetPathError):
            d.load()
        assert not any("/files/" in c for c in calls)

    def test_nested_relative_path_is_allowed(self, monkeypatch, tmp_path):
        files = [{"path": "splits/train/part-0.csv", "sha256": _sha(CSV), "size_bytes": len(CSV)}]
        fake_get, _ = _routes(files=files)
        monkeypatch.setattr(httpx, "get", fake_get)
        out = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path / "cache").download(
            dest=tmp_path / "dest"
        )
        assert (out / "splits" / "train" / "part-0.csv").read_bytes() == CSV


class TestCaching:
    def test_a_second_load_makes_no_new_requests(self, monkeypatch, tmp_path):
        fake_get, calls = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path)
        d.load()
        after_first = len(calls)
        d.load()
        assert len(calls) == after_first

    def test_a_fresh_handle_reuses_the_cached_bytes(self, monkeypatch, tmp_path):
        fake_get, calls = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load()
        downloads = [c for c in calls if "/files/" in c]
        zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path).load()
        # Metadata is fetched again; the bytes are not.
        assert [c for c in calls if "/files/" in c] == downloads


class TestNotFound:
    def test_a_missing_dataset_says_it_may_be_private(self, monkeypatch, tmp_path):
        def fake_get(url, **kwargs):
            return _Resp(404, {"detail": {"errors": ["not found"]}})

        monkeypatch.setattr(httpx, "get", fake_get)
        with pytest.raises(DatasetNotFoundError, match="private"):
            zk.dataset("zc://alice/nope", api_url="http://x", cache_dir=tmp_path).load()


class TestMetadata:
    def test_exposes_the_resolved_facts(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        d = zk.dataset("zc://alice/sentiment-mini", api_url="http://x", cache_dir=tmp_path)
        assert d.name == "sentiment-mini"
        assert d.digest == DIGEST
        assert [f["path"] for f in d.files] == ["data.csv"]

    def test_columns_come_from_the_first_row(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path)
        assert d.columns == ["text", "label"]


class TestPandas:
    def test_to_pandas_explains_the_missing_dependency(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        import builtins

        real_import = builtins.__import__

        def no_pandas(name, *args, **kwargs):
            if name == "pandas":
                raise ImportError("no pandas")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", no_pandas)
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path)
        with pytest.raises(ImportError, match="pip install"):
            d.to_pandas()

    @staticmethod
    def _frame(monkeypatch, tmp_path, body, path="data.csv", **options):
        files = [{"path": path, "sha256": _sha(body), "size_bytes": len(body)}]
        fake_get, _ = _routes(files=files, body=body)
        monkeypatch.setattr(httpx, "get", fake_get)
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path)
        return d.to_pandas(**options)

    @pytest.mark.parametrize(("path", "sep"), [("d.csv", ","), ("d.tsv", "\t"), ("d.tab", "\t")])
    def test_number_columns_are_numbers(self, monkeypatch, tmp_path, path, sep):
        body = "n,x,word\n1,0.5,one\n2,1.5,two\n".replace(",", sep).encode()
        frame = self._frame(monkeypatch, tmp_path, body, path)
        assert frame["n"].sum() == 3
        assert frame["x"].mean() == 1.0
        assert list(frame["word"]) == ["one", "two"]

    def test_only_an_empty_cell_is_missing(self, monkeypatch, tmp_path):
        body = b"country,score\nNA,1\nNone,\nnull,3\n"
        frame = self._frame(monkeypatch, tmp_path, body)
        assert list(frame["country"]) == ["NA", "None", "null"]
        assert list(frame["score"].isna()) == [False, True, False]

    def test_dtype_keeps_leading_zeros(self, monkeypatch, tmp_path):
        frame = self._frame(monkeypatch, tmp_path, b"zip,n\n007,1\n", dtype={"zip": str})
        assert frame["zip"][0] == "007"
        assert frame["n"][0] == 1

    @pytest.mark.parametrize("body", [b"a,b\n1,2\n3,4,5\n", b"a,b\n1,2,9\n3,4,5\n"])
    def test_rows_longer_than_the_header_keep_their_columns(self, monkeypatch, tmp_path, body):
        frame = self._frame(monkeypatch, tmp_path, body)
        assert list(frame["a"]) == ["1", "3"]
        assert list(frame["b"]) == ["2", "4"]

    def test_an_empty_file_is_an_empty_frame(self, monkeypatch, tmp_path):
        assert self._frame(monkeypatch, tmp_path, b"").empty

    def test_a_file_that_is_not_utf8_is_a_format_error(self, monkeypatch, tmp_path):
        with pytest.raises(DatasetFormatError, match="UTF-8"):
            self._frame(monkeypatch, tmp_path, b"a\n\xff\xfe\n")

    def test_jsonl_keeps_its_own_types(self, monkeypatch, tmp_path):
        body = b'{"n": 1, "ok": true}\n{"n": 2, "ok": false}\n'
        frame = self._frame(monkeypatch, tmp_path, body, "d.jsonl")
        assert frame["n"].sum() == 3
        assert list(frame["ok"]) == [True, False]

    def test_csv_options_on_jsonl_are_refused(self, monkeypatch, tmp_path):
        with pytest.raises(TypeError, match="dtype"):
            self._frame(monkeypatch, tmp_path, b'{"n": 1}\n', "d.jsonl", dtype=str)

    def test_a_replaced_fetch_is_used(self, monkeypatch, tmp_path):
        fake_get, _ = _routes()
        monkeypatch.setattr(httpx, "get", fake_get)
        d = zk.dataset("zc://alice/d", api_url="http://x", cache_dir=tmp_path)
        monkeypatch.setattr(d, "_fetch", lambda file: b"n\n4\n", raising=False)
        assert d.to_pandas()["n"].sum() == 4


class TestExports:
    def test_dataset_is_on_the_top_level_namespace(self):
        assert hasattr(zk, "dataset")
        assert "dataset" in zk.__all__

    def test_dataset_is_on_the_stable_public_surface(self):
        from zakuro import public

        assert hasattr(public, "dataset")


class TestStreamingLoad:
    def _dataset_with_file(self, tmp_path, filename: str, content: bytes) -> Dataset:
        ver_dir = tmp_path / DIGEST
        ver_dir.mkdir(parents=True, exist_ok=True)
        (ver_dir / filename).write_bytes(content)
        d = Dataset("zc://alice/stream", api_url="http://x", cache_dir=tmp_path)
        d._meta = {
            "dataset_id": UUID,
            "digest": DIGEST,
            "name": "stream",
            "files": [{"path": filename, "sha256": "", "size_bytes": len(content)}],
            "size_bytes": len(content),
        }
        return d

    def test_csv_load_with_limit_stops_before_reading_tail(self, tmp_path):
        # Put valid header + 3 rows followed by >64 KiB of padding and invalid UTF-8 at the tail.
        # If load(limit=2) read the full file it would decode the invalid UTF-8 tail and fail.
        head = b"id,label\n1,a\n2,b\n3,c\n"
        filler = b"99,ok\n" * 20_000
        body = head + filler + b"\xff\xfe\xfa\n"
        d = self._dataset_with_file(tmp_path, "large.csv", body)

        assert d.load(limit=2) == [{"id": "1", "label": "a"}, {"id": "2", "label": "b"}]
        assert d.columns == ["id", "label"]
        assert d.load(limit=0) == []

    def test_tsv_and_tab_stream_with_limit(self, tmp_path):
        body = b"k\tv\n1\tone\n2\ttwo\n3\tthree\n"
        for ext in (".tsv", ".tab"):
            d = self._dataset_with_file(tmp_path, f"data{ext}", body)
            assert d.load(limit=1) == [{"k": "1", "v": "one"}]
            assert d.load(limit=-1) == [{"k": "1", "v": "one"}, {"k": "2", "v": "two"}]

    def test_jsonl_load_with_limit_breaks_early_skipping_blank_and_non_dict(self, tmp_path):
        # Line 6 is deliberately malformed JSON: early-break streaming must stop after 2 dicts.
        body = (
            b"\n"
            b"[1, 2, 3]\n"
            b'{"id": 1, "ok": true}\n'
            b'"scalar"\n'
            b'{"id": 2, "ok": false}\n'
            b"{NOT VALID JSON\n"
        )
        for ext in (".jsonl", ".ndjson"):
            d = self._dataset_with_file(tmp_path, f"events{ext}", body)
            assert d.load(limit=2) == [{"id": 1, "ok": True}, {"id": 2, "ok": False}]
            assert d.columns == ["id", "ok"]
            assert d.load(limit=0) == []

    def test_non_utf8_stream_raises_dataset_format_error(self, tmp_path):
        d_csv = self._dataset_with_file(tmp_path, "bad.csv", b"\xff\xfe\x00\x01")
        with pytest.raises(DatasetFormatError, match="not UTF-8"):
            d_csv.load(limit=1)
        d_jsonl = self._dataset_with_file(tmp_path, "bad.jsonl", b"\xff\xfe\x00\x01")
        with pytest.raises(DatasetFormatError, match="not UTF-8"):
            d_jsonl.load(limit=1)

    def test_parquet_with_limit_zero_still_raises_format_error(self, tmp_path):
        d = self._dataset_with_file(tmp_path, "data.parquet", b"PAR1\x00\x00")
        with pytest.raises(DatasetFormatError):
            d.load(limit=0)

    def test_monkeypatched_fetch_falls_back_to_rows_from_bytes(self, monkeypatch, tmp_path):
        d = self._dataset_with_file(tmp_path, "data.csv", b"a,b\n1,2\n")
        monkeypatch.setattr(d, "_fetch", lambda _f: b"a,b\n9,10\n11,12\n")
        assert d.load(limit=1) == [{"a": "9", "b": "10"}]

        d2 = self._dataset_with_file(tmp_path, "data.csv", b"a,b\n1,2\n")
        monkeypatch.setattr(Dataset, "_fetch", lambda _self, _f: b"a,b\n7,8\n")
        assert d2.load() == [{"a": "7", "b": "8"}]
