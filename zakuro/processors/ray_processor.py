"""Ray processor for distributed computing."""

from __future__ import annotations

import threading
from collections import OrderedDict
from typing import TYPE_CHECKING, Any, ClassVar, cast

import cloudpickle

from zakuro._net import format_url
from zakuro.processors.base import Processor, ProcessorConfig

if TYPE_CHECKING:
    from zakuro.compute import Compute

_MAX_REMOTE_CACHE_SIZE = 128
_remote_cache_lock = threading.Lock()
_remote_cache: OrderedDict[tuple[int, tuple[tuple[str, Any], ...]], tuple[Any, Any]] = OrderedDict()


def _execute_serialized_task(
    serialized_func: bytes,
    task_args: tuple[Any, ...],
    task_kwargs: dict[str, Any],
) -> Any:
    """Top-level Ray remote worker entrypoint for cloudpickled callables."""
    func = cloudpickle.loads(serialized_func)
    return func(*task_args, **task_kwargs)


def _normalize_options_key(options: dict[str, Any]) -> tuple[tuple[str, Any], ...]:
    """Normalize Ray remote resource options into a stable hashable cache key."""
    items: list[tuple[str, Any]] = []
    for key in sorted(options):
        val = options[key]
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            val = float(val) if key in ("num_cpus", "num_gpus") else int(val)
        elif isinstance(val, dict):
            val = tuple(sorted(val.items()))
        elif isinstance(val, list):
            val = tuple(val)
        items.append((key, val))
    return tuple(items)


def _get_remote_executor(ray_mod: Any, options: dict[str, Any]) -> Any:
    """Return a cached ``@ray.remote`` task handle for ``(ray_mod, options)``.

    Reusing a bounded LRU of registered remote functions avoids registering a
    brand-new task definition in Ray's GCS on every ``execute()`` /
    ``submit_batch()`` call.
    """
    cache_key = (id(ray_mod), _normalize_options_key(options))
    with _remote_cache_lock:
        entry = _remote_cache.get(cache_key)
        if entry is not None and entry[0] is ray_mod:
            _remote_cache.move_to_end(cache_key)
            return entry[1]

    remote_fn = ray_mod.remote(**options)(_execute_serialized_task)
    with _remote_cache_lock:
        entry = _remote_cache.get(cache_key)
        if entry is not None and entry[0] is ray_mod:
            _remote_cache.move_to_end(cache_key)
            return entry[1]
        _remote_cache[cache_key] = (ray_mod, remote_fn)
        _remote_cache.move_to_end(cache_key)
        while len(_remote_cache) > _MAX_REMOTE_CACHE_SIZE:
            _remote_cache.popitem(last=False)
    return remote_fn


def clear_remote_cache() -> None:
    """Clear cached ``@ray.remote`` wrappers (primarily for tests)."""
    with _remote_cache_lock:
        _remote_cache.clear()


class RayProcessor(Processor):
    """Ray-based processor for distributed computing.

    Uses Ray's @ray.remote decorator for task execution with automatic
    resource allocation based on Compute specification.

    URI schemes:
        - ray://host:port

    Resource mapping:
        - cpus -> num_cpus
        - memory -> memory (bytes)
        - gpus -> num_gpus

    Example:
        >>> config = ProcessorConfig.from_uri("ray://head:10001")
        >>> processor = RayProcessor(config, compute)
        >>> with processor:
        ...     result = processor.execute(func_bytes, args, kwargs)
    """

    priority: ClassVar[int] = 50
    schemes: ClassVar[tuple[str, ...]] = ("ray",)

    def __init__(self, config: ProcessorConfig, compute: Compute) -> None:
        super().__init__(config, compute)
        self._ray: Any = None

    @classmethod
    def is_available(cls) -> bool:
        """Check if Ray is installed."""
        try:
            import ray  # noqa: F401

            return True
        except ImportError:
            return False

    def connect(self) -> None:
        """Connect to Ray cluster."""
        if self._connected:
            return

        import ray

        self._ray = ray

        # Build connection address (IPv6-safe bracketing)
        address = format_url("ray", self._config.host, self._config.port)

        # Check if already connected
        if not ray.is_initialized():
            ray.init(address=address, ignore_reinit_error=True)

        self._connected = True

    def disconnect(self) -> None:
        """Disconnect from Ray cluster.

        Note: We don't call ray.shutdown() as it would affect other users.
        """
        self._connected = False

    def execute(self, func_bytes: bytes, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        """Execute function on Ray cluster.

        Args:
            func_bytes: cloudpickle-serialized function
            args: Positional arguments
            kwargs: Keyword arguments

        Returns:
            Result from Ray execution

        Raises:
            RuntimeError: If not connected
        """
        if not self._connected or self._ray is None:
            raise RuntimeError("Processor not connected. Use as context manager.")

        ray = self._ray

        # Build resource options and reuse a cached @ray.remote wrapper
        options = self._build_ray_options()
        remote_task = _get_remote_executor(ray, options)

        # Submit and wait for result
        future = remote_task.remote(func_bytes, args, kwargs)
        return ray.get(future)

    def _build_ray_options(self) -> dict[str, Any]:
        """Build Ray remote options from Compute resources."""
        options: dict[str, Any] = {}

        if self._compute.cpus > 0:
            options["num_cpus"] = self._compute.cpus

        if self._compute.gpus > 0:
            options["num_gpus"] = self._compute.gpus

        # Convert memory string to bytes for Ray
        if self._compute.memory:
            options["memory"] = self._compute.memory_bytes()

        return options

    def submit_batch(
        self,
        func_bytes: bytes,
        batch_args: list[tuple[Any, ...]],
        batch_kwargs: list[dict[str, Any]] | None = None,
    ) -> list[Any]:
        """Submit multiple tasks in parallel.

        Args:
            func_bytes: cloudpickle-serialized function
            batch_args: List of args tuples for each invocation
            batch_kwargs: Optional list of kwargs dicts

        Returns:
            List of results in same order as inputs
        """
        if not self._connected or self._ray is None:
            raise RuntimeError("Processor not connected. Use as context manager.")

        if not batch_args:
            if batch_kwargs is not None and len(batch_kwargs) != 0:
                raise ValueError("batch_args and batch_kwargs must have the same length")
            return []

        ray = self._ray

        if batch_kwargs is None:
            batch_kwargs = [{} for _ in batch_args]

        options = self._build_ray_options()
        remote_task = _get_remote_executor(ray, options)

        # Submit all tasks
        futures = [
            remote_task.remote(func_bytes, args, kwargs)
            for args, kwargs in zip(batch_args, batch_kwargs, strict=True)
        ]

        # Wait for all results
        return cast("list[Any]", ray.get(futures))
