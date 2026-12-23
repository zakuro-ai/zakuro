"""Worker-side reassembly for v0.2 streaming chunks (#175 Phase 2).

The wire format defines :class:`zakuro.wire.ChunkFrame` for multi-chunk
dispatches. This module accumulates those chunks per ``stream_id`` and
exposes the reassembled :class:`zakuro.wire.EnvelopeV2` once the final
chunk arrives.

Design notes
------------

* Per-stream state lives in a :class:`_StreamBuffer` keyed by
  ``stream_id``. The buffer enforces:

    - **In-order arrival.** Chunks must arrive with monotonically
      increasing ``seq`` starting at 0. Out-of-order chunks reject the
      whole stream with :class:`ChunkOrderError` — the QUIC layer
      already guarantees per-stream ordering, so out-of-order arrival
      here is a protocol bug, not a transient network event.
    - **Memory bound.** A stream that exceeds ``max_stream_bytes``
      (default 4 GiB) is dropped with :class:`ChunkBufferOverflow`.
      Protects against an attacker submitting a stream that never ends.
    - **Timeout.** A stream that goes silent for ``stream_timeout``
      seconds is reaped. The reassembler holds a single timer; orphan
      streams free their buffers on garbage collection.

* The reassembler is **single-threaded** by design — pyo3-aioquic
  pushes chunks one at a time from the connection's task. Callers that
  want concurrent reassembly across connections should instantiate one
  ``ChunkReassembler`` per connection.

* When the final chunk arrives, :meth:`feed` returns the reassembled
  envelope bytes. The caller decodes them via
  :func:`zakuro.wire.decode_envelope_v2` and forwards to the executor.

The companion design for delta-encoded payloads (#174 Phase 2) lives in
``zakuro/wire/cache.py`` — separate concern with its own algorithm
choice (bsdiff vs xdelta vs zstd-dict) that this module does not need
to know about.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field

from zakuro.wire import ChunkFrame, WireError

# Defaults follow the headline numbers in the RFC 0001 amendment.
DEFAULT_MAX_STREAM_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB
DEFAULT_STREAM_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_ACTIVE_STREAMS = 1024
DEFAULT_MAX_CLOSED_STREAMS = 4096


class StreamingError(WireError):
    """Base for all reassembly failures."""


class ChunkOrderError(StreamingError):
    """A chunk arrived with the wrong ``seq`` for its stream."""


class ChunkBufferOverflowError(StreamingError):
    """Stream or aggregate buffer exceeded its configured cap."""


class StreamTimeoutError(StreamingError):
    """Stream went silent past ``stream_timeout``."""


class DuplicateLastChunkError(StreamingError):
    """Two chunks of the same stream arrived with ``last=True`` (or after termination)."""


class ChunkTenantMismatchError(StreamingError):
    """A chunk arrived for an active stream owned by a different tenant."""


# Aliases (without the N818 Error suffix) kept so external callers can
# write `except ChunkBufferOverflow` etc. Not removed for backwards
# compat with first-pass test imports.
ChunkBufferOverflow = ChunkBufferOverflowError
StreamTimeout = StreamTimeoutError
DuplicateLastChunk = DuplicateLastChunkError


@dataclass
class _StreamBuffer:
    stream_id: int
    chunks: list[bytes] = field(default_factory=list)
    expected_seq: int = 0
    last_activity: float = field(default_factory=time.monotonic)
    bytes_accumulated: int = 0
    closed: bool = False
    tenant_id: str | None = None


class ChunkReassembler:
    """Per-connection reassembly buffer for :class:`ChunkFrame` streams.

    Parameters
    ----------
    max_stream_bytes
        Per-stream byte ceiling. Exceeded streams raise
        :class:`ChunkBufferOverflow` and are dropped.
    stream_timeout
        Per-stream idle timeout in seconds. Streams whose
        ``last_activity`` is older than ``now - stream_timeout`` are
        reaped on the next :meth:`gc` call.
    max_active_streams
        Maximum number of concurrent in-progress streams allowed before
        new streams are rejected with :class:`ChunkBufferOverflow`.
    max_total_bytes
        Aggregate buffered byte cap across all active streams. Defaults
        to ``max_stream_bytes``.
    max_closed_streams
        Upper bound on the TTL tombstone table tracking recently completed
        ``stream_id`` values so duplicate/replayed final chunks raise
        :class:`DuplicateLastChunk`.
    """

    def __init__(
        self,
        *,
        max_stream_bytes: int = DEFAULT_MAX_STREAM_BYTES,
        stream_timeout: float = DEFAULT_STREAM_TIMEOUT_SECONDS,
        max_active_streams: int = DEFAULT_MAX_ACTIVE_STREAMS,
        max_total_bytes: int | None = None,
        max_closed_streams: int = DEFAULT_MAX_CLOSED_STREAMS,
    ) -> None:
        if max_stream_bytes <= 0:
            raise ValueError("max_stream_bytes must be positive")
        if stream_timeout <= 0:
            raise ValueError("stream_timeout must be positive")
        if max_active_streams <= 0:
            raise ValueError("max_active_streams must be positive")
        effective_total = max_stream_bytes if max_total_bytes is None else max_total_bytes
        if effective_total <= 0:
            raise ValueError("max_total_bytes must be positive")
        if max_closed_streams <= 0:
            raise ValueError("max_closed_streams must be positive")
        self._max_stream_bytes = max_stream_bytes
        self._stream_timeout = stream_timeout
        self._max_active_streams = max_active_streams
        self._max_total_bytes = effective_total
        self._max_closed_streams = max_closed_streams
        # Maintained in ascending last_activity (LRU) order so gc() pops
        # expired entries from the front in O(1) amortized time.
        self._streams: OrderedDict[int, _StreamBuffer] = OrderedDict()
        # Bounded TTL tombstones for recently completed stream_ids (LRU order).
        self._closed_streams: OrderedDict[int, float] = OrderedDict()
        self._total_bytes: int = 0

    @property
    def active_streams(self) -> int:
        return len(self._streams)

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def _evict_stream(self, stream_id: int) -> None:
        removed = self._streams.pop(stream_id, None)
        if removed is not None:
            self._total_bytes -= removed.bytes_accumulated

    def _record_closed(self, stream_id: int, now: float) -> None:
        self._closed_streams[stream_id] = now
        self._closed_streams.move_to_end(stream_id)
        while len(self._closed_streams) > self._max_closed_streams:
            self._closed_streams.popitem(last=False)

    def _gc_closed(self, cutoff: float) -> None:
        while self._closed_streams:
            if next(iter(self._closed_streams.values())) < cutoff:
                self._closed_streams.popitem(last=False)
            else:
                break

    def feed(self, chunk: ChunkFrame, *, tenant_id: str | None = None) -> bytes | None:
        """Append *chunk* to its stream. Return reassembled bytes on the last chunk.

        Returns ``None`` while more chunks are expected. When the chunk
        carries ``last=True`` and arrives in order, returns the
        concatenated payload bytes (caller decodes via
        :func:`decode_envelope_v2`) and drops the stream's buffer.

        When *tenant_id* is supplied, stream ownership is bound to the
        creating tenant for the lifetime of the active buffer (and automatically
        reclaimed on completion, eviction, ``drop_stream``, or ``gc``). A chunk
        from another tenant for an active stream raises
        :class:`ChunkTenantMismatchError` without disturbing the owner's buffer.

        Raises :class:`ChunkOrderError` on out-of-order arrival,
        :class:`ChunkBufferOverflow` on per-stream, aggregate-byte, or
        active-stream cap violation, :class:`DuplicateLastChunk` if a
        completed stream receives another chunk before its tombstone
        expires, and :class:`ChunkTenantMismatchError` on cross-tenant
        interference.
        """
        now = time.monotonic()
        # Reap any stale streams *before* checking this chunk's stream
        # state — protects against a stream_id reuse where the prior
        # stream timed out without ever sending last=True.
        self.gc(now=now)

        sid = chunk.stream_id
        if sid in self._closed_streams:
            raise DuplicateLastChunk(f"stream {sid} already terminated; got seq={chunk.seq}")

        chunk_len = len(chunk.bytes_)
        stream = self._streams.get(sid)
        if stream is None:
            if chunk.seq != 0:
                raise ChunkOrderError(f"stream {sid} expected seq=0, got seq={chunk.seq}")
            if len(self._streams) >= self._max_active_streams:
                raise ChunkBufferOverflow(
                    f"active stream limit ({self._max_active_streams}) exceeded"
                )
            if chunk_len > self._max_stream_bytes:
                raise ChunkBufferOverflow(f"stream {sid} exceeded {self._max_stream_bytes} bytes")
            if self._total_bytes + chunk_len > self._max_total_bytes:
                raise ChunkBufferOverflow(
                    f"total buffered bytes exceeded {self._max_total_bytes} bytes"
                )
            if chunk.last:
                self._record_closed(sid, now)
                return chunk.bytes_
            stream = _StreamBuffer(
                stream_id=sid,
                chunks=[chunk.bytes_],
                expected_seq=1,
                last_activity=now,
                bytes_accumulated=chunk_len,
                tenant_id=tenant_id,
            )
            self._streams[sid] = stream
            self._total_bytes += chunk_len
            return None

        if stream.closed:
            raise DuplicateLastChunk(f"stream {sid} already terminated; got seq={chunk.seq}")

        if stream.tenant_id != tenant_id:
            raise ChunkTenantMismatchError(f"stream {sid} belongs to a different tenant")

        if chunk.seq != stream.expected_seq:
            # Drop the bad stream so an attacker can't keep a half-built
            # buffer alive by retrying with wrong seqs.
            self._evict_stream(sid)
            raise ChunkOrderError(
                f"stream {sid} expected seq={stream.expected_seq}, got seq={chunk.seq}"
            )

        new_total = stream.bytes_accumulated + chunk_len
        if new_total > self._max_stream_bytes:
            self._evict_stream(sid)
            raise ChunkBufferOverflow(f"stream {sid} exceeded {self._max_stream_bytes} bytes")

        new_global = self._total_bytes + chunk_len
        if new_global > self._max_total_bytes:
            self._evict_stream(sid)
            raise ChunkBufferOverflow(
                f"total buffered bytes exceeded {self._max_total_bytes} bytes"
            )

        stream.chunks.append(chunk.bytes_)
        stream.bytes_accumulated = new_total
        self._total_bytes = new_global
        stream.expected_seq += 1
        stream.last_activity = now

        if chunk.last:
            stream.closed = True
            assembled = b"".join(stream.chunks)
            self._evict_stream(sid)
            self._record_closed(sid, now)
            return assembled

        self._streams.move_to_end(sid)
        return None

    def gc(self, *, now: float | None = None) -> int:
        """Reap streams idle past ``stream_timeout``. Returns count reaped."""
        now_ts = now if now is not None else time.monotonic()
        cutoff = now_ts - self._stream_timeout
        reaped = 0
        while self._streams:
            stream = next(iter(self._streams.values()))
            if stream.last_activity < cutoff:
                self._streams.popitem(last=False)
                self._total_bytes -= stream.bytes_accumulated
                reaped += 1
            else:
                break
        if self._closed_streams:
            self._gc_closed(cutoff)
        return reaped

    def drop_stream(self, stream_id: int) -> bool:
        """Forget *stream_id* unconditionally. Returns True if a stream was present."""
        removed = self._streams.pop(stream_id, None)
        if removed is None:
            return False
        self._total_bytes -= removed.bytes_accumulated
        return True

    def reset(self) -> None:
        """Drop every in-progress stream and tombstone. Test-only — production
        reassemblers keep state across requests."""
        self._streams.clear()
        self._closed_streams.clear()
        self._total_bytes = 0
