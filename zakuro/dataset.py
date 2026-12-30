"""Loading a marketplace dataset — ``zk.dataset("zc://owner/name").load()``.

The models half of the marketplace has had :func:`zakuro.model.model` for a
while; datasets had nothing, so the hub's dataset page printed a ``requests``
snippet with a bearer token in it. This is what that page can point at instead.

    >>> import zakuro as zk
    >>> rows = zk.dataset("zc://alice/sentiment-mini").load()
    >>> rows[0]
    {'text': 'The film was fantastic and moving', 'label': 'positive'}

Public datasets work without credentials. Private datasets are read with a
``zk_`` API or device key (via ``api_key=`` or ``ZAKURO_API_KEY``), sent as
``Authorization: Bearer <key>`` to the hub's read routes subject to
:func:`zakuro.security.ensure_secure_for_key`. :class:`DatasetNotFoundError`
explains both cases when a lookup returns 404.

Parsing is the standard library's ``csv`` and ``json``: this module adds no
dependency to the SDK's core install, which is the reason :meth:`Dataset.load`
returns plain dicts and pandas stays an optional extra.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import itertools
import json
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any
from urllib.parse import quote

import httpx

from zakuro.hub import PROD_API_URL as PROD_API_URL
from zakuro.hub import STAGING_API_URL as STAGING_API_URL
from zakuro.hub import resolve_hub_url

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)

_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=60.0, pool=10.0)
_STREAM_CHUNK_BYTES = 64 * 1024

_DELIMITERS = {".csv": ",", ".tsv": "\t", ".tab": "\t"}
_SAFE_DIGEST_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class DatasetError(RuntimeError):
    """Base class for every failure in this module."""


class DatasetPathError(DatasetError, ValueError):
    """A dataset digest or file path failed safety validation."""


class DatasetNotFoundError(DatasetError):
    """No public dataset at that reference."""


class DatasetFormatError(DatasetError):
    """The file has no reader here.

    Raised rather than returning ``[]``: the caller asked for rows, and an
    empty list would claim the dataset is empty when in truth it is parquet.
    """


def resolve_api_url(explicit: str | None = None) -> str:
    """The marketplace base URL, unified with :func:`zakuro.hub.resolve_hub_url`."""
    return resolve_hub_url(explicit)


def _default_cache_dir() -> Path:
    root = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(root) / "zakuro" / "datasets"


def _validate_digest(digest: Any) -> str:
    """Validate that a dataset digest is a single safe path segment."""
    if (
        not isinstance(digest, str)
        or not _SAFE_DIGEST_RE.fullmatch(digest)
        or digest in (".", "..")
    ):
        raise DatasetPathError(f"unsafe dataset digest: {digest!r}")
    return digest


def _safe_subpath(root: Path, *parts: str) -> Path:
    """Resolve *parts* strictly beneath *root*, blocking traversal and escapes."""
    if not parts:
        raise DatasetPathError("empty dataset path")
    root_resolved = root.resolve()
    segments: list[str] = []
    for raw in parts:
        if not isinstance(raw, str) or not raw:
            raise DatasetPathError(f"invalid dataset path component: {raw!r}")
        if "\x00" in raw or "\\" in raw:
            raise DatasetPathError(f"unsafe dataset path: {raw!r}")
        if (
            raw.startswith("/")
            or Path(raw).is_absolute()
            or PurePosixPath(raw).is_absolute()
            or PureWindowsPath(raw).is_absolute()
            or bool(PureWindowsPath(raw).drive)
        ):
            raise DatasetPathError(f"absolute dataset path is forbidden: {raw!r}")
        for seg in raw.split("/"):
            if seg in ("", ".", ".."):
                raise DatasetPathError(f"unsafe dataset path segment in {raw!r}")
            segments.append(seg)
    resolved = root_resolved.joinpath(*segments).resolve()
    try:
        rel = resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise DatasetPathError(f"dataset path escapes target directory: {parts!r}") from exc
    if not rel.parts:
        raise DatasetPathError(f"dataset path resolves to target root: {parts!r}")
    return resolved


def _sha256_file(path: Path, chunk_size: int = _STREAM_CHUNK_BYTES) -> str:
    """Compute SHA-256 hex digest of *path* in fixed-size chunks (O(1) RAM)."""
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def _atomic_write_chunks(
    target: Path,
    chunks: Iterator[bytes],
    *,
    expected_sha256: str = "",
    rel_path: str = "",
) -> None:
    """Stream *chunks* directly to *target* via a sibling temp file, verifying SHA-256."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    hasher = hashlib.sha256() if expected_sha256 else None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            for chunk in chunks:
                if not chunk:
                    continue
                if hasher is not None:
                    hasher.update(chunk)
                tmp.write(chunk)
            tmp.flush()
        if hasher is not None:
            actual = hasher.hexdigest()
            if actual != expected_sha256:
                label = rel_path or target.name
                raise OSError(
                    f"{label}: sha256 mismatch (expected {expected_sha256}, got {actual})"
                )
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)


def _atomic_copy_file(src: Path, dst: Path, chunk_size: int = _STREAM_CHUNK_BYTES) -> None:
    """Atomically copy *src* to *dst* in fixed-size chunks without buffering in RAM."""

    def _file_chunks() -> Iterator[bytes]:
        with open(src, "rb") as fh:
            while True:
                chunk = fh.read(chunk_size)
                if not chunk:
                    break
                yield chunk

    _atomic_write_chunks(dst, _file_chunks())


def _not_found(reference: str) -> DatasetNotFoundError:
    return DatasetNotFoundError(
        f"No accessible dataset at {reference!r}. It may not exist, or it may be "
        "private -- set ZAKURO_API_KEY (or pass api_key=) to access your private "
        "datasets."
    )


def _parse_reference(reference: str) -> tuple[str | None, str | None]:
    """``(canonical_ref, None)`` to resolve by name, or ``(None, uuid)``.

    The two forms are not interchangeable: the marketplace's ``/resolve``
    route requires an ``owner/name`` pair and answers 422 for a bare uuid,
    which is exactly the form the hub shows for an owner with no handle. They
    have to take different routes.
    """
    if not isinstance(reference, str) or not reference:
        raise ValueError("a dataset reference is required")
    body = reference[len("zc://") :] if reference.startswith("zc://") else reference
    if _UUID_RE.match(body):
        return None, body.lower()
    if not reference.startswith("zc://") or "/" not in body:
        raise ValueError(
            f"not a dataset reference: {reference!r}. Expected zc://<owner>/<name> or zc://<uuid>."
        )
    return reference, None


def _get(url: str, **kwargs: Any) -> httpx.Response:
    from zakuro.processors._http_pool import pooled_get

    kwargs.setdefault("timeout", _TIMEOUT)
    kwargs.setdefault("follow_redirects", True)
    return pooled_get(url, **kwargs)


@contextlib.contextmanager
def _stream_get(url: str, **kwargs: Any) -> Iterator[httpx.Response]:
    from zakuro.processors._http_pool import pooled_stream_get

    kwargs.setdefault("timeout", _TIMEOUT)
    kwargs.setdefault("follow_redirects", True)
    with pooled_stream_get(url, **kwargs) as resp:
        yield resp


def _iter_response_bytes(resp: Any, chunk_size: int = _STREAM_CHUNK_BYTES) -> Iterator[bytes]:
    """Yield response body chunks, falling back to ``resp.content`` for test stubs."""
    iter_bytes = getattr(resp, "iter_bytes", None)
    if callable(iter_bytes):
        yield from iter_bytes(chunk_size=chunk_size)
    else:
        yield resp.content


def _rows_from_bytes(path: str, payload: bytes) -> list[dict]:
    """Parse one file's bytes into rows.

    Native types where the format has them: a JSON ``true`` comes back as
    ``True``, not ``"true"``. That is the opposite of the hub's preview, which
    stringifies for display -- here the caller is going to compute on these.
    """
    suffix = Path(path).suffix.lower()
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise DatasetFormatError(f"{path} is not UTF-8 text; no reader for it here.") from exc

    if suffix in _DELIMITERS:
        reader = csv.DictReader(io.StringIO(text), delimiter=_DELIMITERS[suffix])
        return [dict(row) for row in reader]

    if suffix in {".jsonl", ".ndjson"}:
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if isinstance(record, dict):
                rows.append(record)
        return rows

    if suffix == ".json":
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [r for r in parsed if isinstance(r, dict)]
        raise DatasetFormatError(f"{path} is JSON, but not rows.")

    raise DatasetFormatError(
        f"No reader for {path}. load() handles .csv, .tsv, .json and .jsonl; "
        "use download() to fetch the file and parse it yourself."
    )


def _rows_from_file(
    rel_path: str,
    disk_path: Path,
    *,
    limit: int | None = None,
) -> list[dict]:
    """Stream rows directly from a cached file on disk.

    For ``.csv`` / ``.tsv`` / ``.tab`` and ``.jsonl`` / ``.ndjson``, stops
    reading as soon as ``limit`` rows are collected so ``Dataset.load(limit=N)``
    and ``Dataset.columns`` stay O(limit) in time and memory instead of parsing
    the entire file into RAM.
    """
    suffix = Path(rel_path).suffix.lower()

    if suffix in _DELIMITERS:
        if limit is not None and limit == 0:
            return []
        try:
            with open(disk_path, encoding="utf-8", newline="") as fh:
                reader = csv.DictReader(fh, delimiter=_DELIMITERS[suffix])
                if limit is not None and limit > 0:
                    return [dict(row) for row in itertools.islice(reader, limit)]
                rows = [dict(row) for row in reader]
                return rows[:limit] if limit is not None else rows
        except UnicodeDecodeError as exc:
            raise DatasetFormatError(
                f"{rel_path} is not UTF-8 text; no reader for it here."
            ) from exc

    if suffix in {".jsonl", ".ndjson"}:
        if limit is not None and limit == 0:
            return []
        rows = []
        try:
            with open(disk_path, encoding="utf-8") as fh:
                for line in fh:
                    stripped = line.strip()
                    if not stripped:
                        continue
                    record = json.loads(stripped)
                    if isinstance(record, dict):
                        rows.append(record)
                        if limit is not None and limit > 0 and len(rows) >= limit:
                            break
        except UnicodeDecodeError as exc:
            raise DatasetFormatError(
                f"{rel_path} is not UTF-8 text; no reader for it here."
            ) from exc
        return rows[:limit] if (limit is not None and limit < 0) else rows

    if suffix == ".json":
        rows = _rows_from_bytes(rel_path, disk_path.read_bytes())
        return rows[:limit] if limit is not None else rows

    raise DatasetFormatError(
        f"No reader for {rel_path}. load() handles .csv, .tsv, .json and .jsonl; "
        "use download() to fetch the file and parse it yourself."
    )


class Dataset:
    """A handle on one marketplace dataset.

    Metadata is fetched once, lazily, on the first attribute that needs it.
    Bytes are cached on disk under the version digest, which is content-
    addressed -- so a cache hit is the same bytes by construction, and a new
    version simply lands beside the old one rather than invalidating it.
    """

    def __init__(
        self,
        reference: str,
        api_url: str | None = None,
        cache_dir: str | Path | None = None,
        api_key: str | None = None,
        *,
        stream: bool = False,
    ) -> None:
        self._reference = reference
        self._canonical, self._uuid = _parse_reference(reference)
        self._api_url = resolve_api_url(api_url)
        self._cache_root = Path(cache_dir) if cache_dir else _default_cache_dir()
        self._api_key = api_key
        self._prefer_stream = stream
        self._meta: dict | None = None

    def _auth_headers(self) -> dict[str, str]:
        """Optional ``Authorization: Bearer <key>`` header for private dataset reads."""
        key = self._api_key or (os.environ.get("ZAKURO_API_KEY") or "").strip() or None
        if not key:
            return {}
        from zakuro.security import ensure_secure_for_key

        ensure_secure_for_key(self._api_url)
        return {"Authorization": f"Bearer {key}"}

    # -- metadata ---------------------------------------------------------

    def _resolved(self) -> dict[str, Any]:
        if self._meta is not None:
            return self._meta
        self._meta = self._resolve_by_uuid() if self._uuid else self._resolve_by_name()
        return self._meta

    def _resolve_by_name(self) -> dict:
        headers = self._auth_headers()
        kwargs: dict[str, Any] = {"params": {"ref": self._canonical}}
        if headers:
            kwargs["headers"] = headers
        r = _get(f"{self._api_url}/api/datasets/resolve", **kwargs)
        if r.status_code in (404, 422):
            raise _not_found(self._reference)
        if r.status_code != 200:
            raise DatasetError(f"resolve failed ({r.status_code})")
        body = r.json()
        dataset_id, digest = body["dataset_id"], body["digest"]
        files = self._version_files(dataset_id, digest)
        return {
            "dataset_id": dataset_id,
            "digest": digest,
            "name": body.get("name", "dataset"),
            "files": files,
            "size_bytes": body.get("size_bytes", 0),
        }

    def _resolve_by_uuid(self) -> dict:
        headers = self._auth_headers()
        kwargs: dict[str, Any] = {"headers": headers} if headers else {}
        r = _get(f"{self._api_url}/api/datasets/{self._uuid}", **kwargs)
        if r.status_code == 404:
            raise _not_found(self._reference)
        if r.status_code != 200:
            raise DatasetError(f"lookup failed ({r.status_code})")
        body = r.json()
        latest = body.get("latest_version")
        if not latest:
            raise DatasetError(f"dataset {self._uuid} has no published version")
        return {
            "dataset_id": body["id"],
            "digest": latest["digest"],
            "name": body.get("name", "dataset"),
            "files": latest.get("files", []),
            "size_bytes": latest.get("size_bytes", 0),
        }

    def _version_files(self, dataset_id: str, digest: str) -> list[dict]:
        safe_digest = _validate_digest(digest)
        headers = self._auth_headers()
        kwargs: dict[str, Any] = {"headers": headers} if headers else {}
        r = _get(f"{self._api_url}/api/datasets/{dataset_id}/versions/{safe_digest}", **kwargs)
        if r.status_code != 200:
            raise DatasetError(f"could not list files ({r.status_code})")
        files: list[dict] = r.json().get("files", [])
        return files

    @property
    def name(self) -> str:
        return str(self._resolved()["name"])

    @property
    def digest(self) -> str:
        """The version digest -- the thing that makes the cache safe."""
        return str(self._resolved()["digest"])

    @property
    def size_bytes(self) -> int:
        return int(self._resolved()["size_bytes"])

    @property
    def files(self) -> list[dict]:
        return list(self._resolved()["files"])

    @property
    def columns(self) -> list[str]:
        rows = self.load(limit=1)
        return list(rows[0]) if rows else []

    # -- bytes ------------------------------------------------------------

    def _pick(self, path: str | None) -> dict:
        files: list[dict] = self._resolved()["files"]
        if not files:
            raise DatasetError(f"{self._reference} has no files")
        if path is None:
            # Lowest-sorting path, the same tie-break the marketplace's own
            # download route uses, so a single-file dataset always means its
            # one file and a multi-file one is at least predictable.
            chosen: dict = min(files, key=lambda f: f["path"])
            return chosen
        for f in files:
            if f["path"] == path:
                return f
        raise FileNotFoundError(
            f"{path!r} is not in {self._reference}. Available: {sorted(f['path'] for f in files)}"
        )

    def _download_via_stream_route(
        self,
        dataset_id: str,
        digest: str,
        rel_path: str,
        target: Path,
        expected: str,
        headers: dict[str, str],
    ) -> Path:
        stream_url = f"{self._api_url}/api/datasets/{dataset_id}/versions/{digest}/stream"
        stream_kwargs: dict[str, Any] = {"params": {"path": rel_path}}
        if headers:
            stream_kwargs["headers"] = headers
        with _stream_get(stream_url, **stream_kwargs) as r:
            if r.status_code == 404:
                raise _not_found(self._reference)
            if r.status_code != 200:
                raise DatasetError(f"{rel_path}: HTTP {r.status_code}")
            _atomic_write_chunks(
                target,
                _iter_response_bytes(r),
                expected_sha256=expected,
                rel_path=rel_path,
            )
            return target

    def _ensure_cached(self, file: dict) -> Path:
        """Stream this file into the content-addressed cache if missing or corrupt.

        URL-encodes ``rel_path`` cleanly (handling ``?``, ``#``, ``%``, spaces)
        and streams bytes straight to disk in fixed 64 KiB chunks while hashing
        incrementally so large datasets never buffer 2x in RAM. Supports the
        hub's ``/versions/{digest}/stream?path=...`` route directly (when
        ``stream=True``) and automatically falls back to it when the presigned
        ``/files/{path}`` redirect is unreachable (e.g. off-LAN S3) or returns
        502/503/504.
        """
        digest = _validate_digest(self.digest)
        rel_path = file["path"]
        target = _safe_subpath(self._cache_root, digest, rel_path)
        expected = (file.get("sha256") or "").lower()
        if target.is_file() and (not expected or _sha256_file(target) == expected):
            return target

        dataset_id = self._resolved()["dataset_id"]
        headers = self._auth_headers()
        if self._prefer_stream:
            return self._download_via_stream_route(
                dataset_id, digest, rel_path, target, expected, headers
            )

        encoded_path = quote(rel_path, safe="/")
        files_url = (
            f"{self._api_url}/api/datasets/{dataset_id}/versions/{digest}/files/{encoded_path}"
        )
        files_kwargs: dict[str, Any] = {"headers": headers} if headers else {}
        try:
            with _stream_get(files_url, **files_kwargs) as r:
                if r.status_code == 200:
                    _atomic_write_chunks(
                        target,
                        _iter_response_bytes(r),
                        expected_sha256=expected,
                        rel_path=rel_path,
                    )
                    return target
                if r.status_code in (502, 503, 504):
                    return self._download_via_stream_route(
                        dataset_id, digest, rel_path, target, expected, headers
                    )
                if r.status_code == 404:
                    raise _not_found(self._reference)
                raise DatasetError(f"{rel_path}: HTTP {r.status_code}")
        except httpx.HTTPError:
            # Presigned redirect target may be unreachable off-LAN; relay via hub /stream.
            return self._download_via_stream_route(
                dataset_id, digest, rel_path, target, expected, headers
            )

    def _fetch(self, file: dict) -> bytes:
        """This file's bytes, from the cache when they are already there."""
        return self._ensure_cached(file).read_bytes()

    def download(self, dest: str | Path | None = None) -> Path:
        """Fetch every file by streaming to disk, returning the directory holding them."""
        digest = _validate_digest(self.digest)
        out = Path(dest) if dest is not None else _safe_subpath(self._cache_root, digest)
        out.mkdir(parents=True, exist_ok=True)
        for file in self._resolved()["files"]:
            rel_path = file["path"]
            target = _safe_subpath(out, rel_path)
            cache_target = self._ensure_cached(file)
            if target != cache_target:
                expected = (file.get("sha256") or "").lower()
                if not target.is_file() or (expected and _sha256_file(target) != expected):
                    _atomic_copy_file(cache_target, target)
        return out

    # -- rows -------------------------------------------------------------

    def load(self, limit: int | None = None, path: str | None = None) -> list[dict]:
        """The dataset's rows.

        ``limit`` truncates what is returned and streams only the first
        ``limit`` rows from the cached file on disk for delimited and JSONL
        formats. The whole file is still downloaded into the content-addressed
        cache on a cache miss, because storing a partial fetch under the version
        digest would poison every later read.
        """
        file = self._pick(path)
        if "_fetch" in self.__dict__ or type(self)._fetch is not _UNPATCHED_FETCH:
            rows = _rows_from_bytes(file["path"], self._fetch(file))
            return rows[:limit] if limit is not None else rows
        disk_path = self._ensure_cached(file)
        return _rows_from_file(file["path"], disk_path, limit=limit)

    def to_pandas(self, path: str | None = None, **read_csv_options: Any) -> Any:
        """The rows as a ``pandas.DataFrame``, with a type for each column.

        pandas parses ``.csv``, ``.tsv`` and ``.tab`` files itself, so a column
        of numbers is numeric, not text as in :meth:`load`. Only an empty cell
        is a missing value: text such as ``NA`` or ``None`` stays text.

        ``read_csv_options`` go to ``pandas.read_csv``. An identifier with
        leading zeros needs one, because ``007`` reads as the number 7:
        ``to_pandas(dtype={"zip": str})``. ``dtype=str`` keeps every column as
        text.

        pandas is not a dependency of the SDK -- the core install is five
        light packages and this module deliberately does not add a sixth -- so
        this asks for it only when called.
        """
        try:
            import pandas
        except ImportError as exc:
            raise ImportError(
                "to_pandas() needs pandas, which zakuro-ai does not install. pip install pandas"
            ) from exc
        file = self._pick(path)
        rel_path = file["path"]
        suffix = Path(rel_path).suffix.lower()
        if suffix not in _DELIMITERS:
            if read_csv_options:
                raise TypeError(
                    f"{rel_path} is not a CSV or TSV file; to_pandas() takes no "
                    f"{', '.join(sorted(read_csv_options))} for it."
                )
            return pandas.DataFrame(self.load(path=path))

        options: dict[str, Any] = {
            "sep": _DELIMITERS[suffix],
            "encoding": "utf-8",
            "keep_default_na": False,
            "na_values": [""],
            # One type per column: the default guesses for each chunk.
            "low_memory": False,
            **read_csv_options,
        }
        source: Any
        if "_fetch" in self.__dict__ or type(self)._fetch is not _UNPATCHED_FETCH:
            payload = self._fetch(file)
            first = _rows_from_bytes(rel_path, payload)[:1]
            source = io.BytesIO(payload)
        else:
            source = self._ensure_cached(file)
            first = _rows_from_file(rel_path, source, limit=1)
        if first and None in first[0] and not read_csv_options:
            # The rows have more cells than the header. pandas would use the
            # first cells as the index; load() keeps the columns in place.
            return pandas.DataFrame(self.load(path=path))
        try:
            return pandas.read_csv(source, **options)
        except pandas.errors.EmptyDataError:
            return pandas.DataFrame()
        except UnicodeDecodeError as exc:
            raise DatasetFormatError(
                f"{rel_path} is not UTF-8 text; no reader for it here."
            ) from exc
        except pandas.errors.ParserError:
            if read_csv_options:
                raise
            return pandas.DataFrame(self.load(path=path))

    def __repr__(self) -> str:
        return f"Dataset({self._reference!r})"


_UNPATCHED_FETCH = Dataset._fetch


def dataset(
    reference: str,
    api_url: str | None = None,
    cache_dir: str | Path | None = None,
    api_key: str | None = None,
    *,
    stream: bool = False,
) -> Dataset:
    """A handle on a marketplace dataset (public, or private with ``api_key``).

    >>> rows = dataset("zc://alice/sentiment-mini").load()
    """
    return Dataset(reference, api_url=api_url, cache_dir=cache_dir, api_key=api_key, stream=stream)
