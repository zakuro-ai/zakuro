"""HTTP processor using ZakuroClient."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any, ClassVar

from zakuro.errors import load_reply, mark_remote
from zakuro.processors._gpu_guard import refuse_if_too_few_gpus
from zakuro.processors._payload import build_execute_payload
from zakuro.processors.base import Processor, ProcessorConfig

if TYPE_CHECKING:
    from zakuro.client import ZakuroClient
    from zakuro.compute import Compute


class HttpProcessor(Processor):
    """HTTP-based processor using ZakuroClient.

    This is the default processor that communicates with Zakuro workers
    over HTTP. It's always available as it has no external dependencies.

    URI schemes:
        - zakuro://host:port (canonical)
        - http://host:port

    Example:
        >>> config = ProcessorConfig.from_uri("zakuro://worker:3960")
        >>> processor = HttpProcessor(config, compute)
        >>> with processor:
        ...     result = processor.execute(func_bytes, args, kwargs)
    """

    priority: ClassVar[int] = 10
    schemes: ClassVar[tuple[str, ...]] = ("zakuro", "http", "https")

    def __init__(self, config: ProcessorConfig, compute: Compute) -> None:
        super().__init__(config, compute)
        self._client: ZakuroClient | None = None

    @classmethod
    def is_available(cls) -> bool:
        """HTTP processor is always available."""
        return True

    def connect(self) -> None:
        """Initialize HTTP client connection."""
        if self._connected:
            return

        from zakuro.client import ZakuroClient

        # Build a per-connection Compute copy carrying the authoritative URI
        # host/port so shared Compute specs are never mutated in place.
        target = copy.copy(self._compute)
        target.host = self._config.host
        target.port = self._config.port
        target.uri = self._config.endpoint

        self._client = ZakuroClient(target)
        self._connected = True
        refuse_if_too_few_gpus("http", self._config, self._compute.gpus, self.info)

    def disconnect(self) -> None:
        """Close HTTP client connection."""
        if self._client is not None:
            self._client.close()
            self._client = None
        self._connected = False

    def execute(self, func_bytes: bytes, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """Execute function via HTTP worker.

        Args:
            func_bytes: cloudpickle-serialized function
            args: Positional arguments
            kwargs: Keyword arguments

        Returns:
            Deserialized result from worker

        Raises:
            RuntimeError: If not connected
            httpx.HTTPStatusError: If worker returns error
        """
        if not self._connected or self._client is None:
            raise RuntimeError("Processor not connected. Use as context manager.")

        # Carry the already-pickled function bytes without unpickling and
        # re-pickling on the client, matching BrokerProcessor and enabling
        # worker-side ZAKURO_FN_CACHE=1 hits.
        payload = build_execute_payload(func_bytes, args, kwargs)

        # Execute via HTTP client
        result_bytes = self._client.execute(payload)

        # Deserialize result
        result = load_reply(result_bytes)

        if isinstance(result, Exception):
            # Raised by the remote code, not by reaching it: never retried.
            raise mark_remote(result)

        return result

    def execute_payload(self, payload: bytes, extra_headers: dict[str, str] | None = None) -> bytes:
        """Send a raw cloudpickle request payload via the HTTP worker.

        Returns the raw cloudpickle response bytes (result or exception);
        used by stateful ``@cls`` proxies.
        """
        if not self._connected or self._client is None:
            raise RuntimeError("Processor not connected. Use as context manager.")
        return self._client.execute(payload, extra_headers=extra_headers)

    def ping(self) -> bool:
        """Check worker health."""
        if self._client is None:
            return False
        return self._client.ping()

    def info(self) -> dict[str, Any]:
        """Get worker information."""
        if self._client is None:
            raise RuntimeError("Processor not connected.")
        return self._client.info()
