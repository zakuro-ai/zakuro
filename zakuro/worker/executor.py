"""Function execution on the worker's thread pool."""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from typing import Any, cast

import cloudpickle

from zakuro.errors import mark_load_failure


def execute_function(payload: bytes, *, tenant_id: str | None = None) -> bytes:
    """
    Execute a serialized function and return serialized result.

    This runs on a ``ThreadPoolExecutor`` thread inside the worker process, not in
    a subprocess, so it provides no isolation from the worker itself.

    Args:
        payload: cloudpickle-serialized dict with func, args, kwargs
        tenant_id: Verified caller tenant identifier (from JWT claims or HMAC
            wire envelope) used to isolate stateful ``@cls`` instances. ``None``
            in unauthenticated local mode.

    Returns:
        cloudpickle-serialized result or exception
    """
    try:
        try:
            # Functions load through zakuro.worker.fncache (off unless
            # ZAKURO_FN_CACHE=1).
            from zakuro.worker.fncache import loads_payload

            data = loads_payload(payload)
        except Exception as e:
            # This worker could not load the call (a module it lacks, a Python
            # or cloudpickle mismatch): not the user's error, so the SDK may
            # send the call to another worker.
            return cast(bytes, cloudpickle.dumps(mark_load_failure(e)))

        # Handle different action types
        action = data.get("action", "execute")

        if action == "execute" or "func" in data:
            # Standard function execution
            func = data["func"]
            args = data.get("args", ())
            kwargs = data.get("kwargs", {})

            result = func(*args, **kwargs)
            return cast(bytes, cloudpickle.dumps(result))

        elif action == "create_instance":
            # Class instantiation (tenant-scoped, never overwrites live IDs)
            klass = data["klass"]
            args = data.get("args", ())
            kwargs = data.get("kwargs", {})
            client_id = data.get("instance_id")
            return cast(
                bytes,
                cloudpickle.dumps(
                    _create_instance_action(
                        klass, args, kwargs, client_id=client_id, tenant_id=tenant_id
                    )
                ),
            )

        elif action == "call_method":
            # Method call on stored instance (tenant-scoped, public methods only)
            instance_id = data["instance_id"]
            method_name = data["method"]
            args = data.get("args", ())
            kwargs = data.get("kwargs", {})
            result = _call_method_action(
                instance_id, method_name, args, kwargs, tenant_id=tenant_id
            )
            return cast(bytes, cloudpickle.dumps(result))

        elif action == "release_instance":
            return cast(
                bytes,
                cloudpickle.dumps(
                    _release_instance_action(data["instance_id"], tenant_id=tenant_id)
                ),
            )

        else:
            raise ValueError(f"Unknown action: {action}")

    except Exception as e:
        # Return exception to be raised on client
        return cast(bytes, cloudpickle.dumps(e))


# In-memory, node-local, bounded instance store (ZAK-0016).
#
# Tenant-scoped when a verified tenant_id is present (JWT claims or signed
# wire envelope), thread-safe. Bounded by a max count and an idle TTL, both
# read from the environment at use time:
#   ZAKURO_CLS_MAX_INSTANCES  (default 1024)
#   ZAKURO_CLS_IDLE_TTL_S     (default 3600; <= 0 disables the TTL)
# Expired instances are evicted lazily on create/get/release. Creating past the
# cap (after evicting expired ones) is refused; active instances are never
# evicted or overwritten by another create_instance call.
_StoreKey = str | tuple[str, str]
_instances: dict[_StoreKey, Any] = {}
_last_used: OrderedDict[_StoreKey, float] = OrderedDict()
_instance_counter = 0
_lock = threading.RLock()

DEFAULT_MAX_INSTANCES = 1024
DEFAULT_IDLE_TTL_S = 3600.0


class InstanceStoreFullError(RuntimeError):
    """Raised when the worker's instance store is at capacity."""


class InstanceNotFoundError(ValueError):
    """Raised when an instance id is unknown, expired, evicted, or not owned by caller."""


class InstanceAlreadyExistsError(ValueError):
    """Raised when ``create_instance`` targets an instance id that is already live."""


def _validate_instance_id(instance_id: Any) -> str:
    if not isinstance(instance_id, str) or not instance_id:
        raise ValueError("instance_id must be a non-empty string")
    return instance_id


def _store_key(instance_id: str, tenant_id: str | None = None) -> _StoreKey:
    """Build the internal store key: plain ``str`` when anonymous, ``(tenant, id)`` when scoped."""
    validated = _validate_instance_id(instance_id)
    if tenant_id is None:
        return validated
    return (tenant_id, validated)


def _validate_method_name(method_name: Any) -> str:
    """Reject non-string, empty, private, or dunder method names."""
    if not isinstance(method_name, str) or not method_name or method_name.startswith("_"):
        raise PermissionError(f"Calling private or dunder method {method_name!r} is not allowed")
    return method_name


def _resolve_public_method(instance: Any, method_name: Any) -> Any:
    """Resolve a public callable attribute on *instance*, blocking dunder/private access."""
    name = _validate_method_name(method_name)
    method = getattr(instance, name)
    if not callable(method):
        raise TypeError(f"Attribute {name!r} is not callable")
    return method


def _max_instances() -> int:
    try:
        return int(os.environ.get("ZAKURO_CLS_MAX_INSTANCES", DEFAULT_MAX_INSTANCES))
    except ValueError:
        return DEFAULT_MAX_INSTANCES


def _idle_ttl_s() -> float:
    raw = os.environ.get("ZAKURO_CLS_IDLE_TTL_S")
    if raw is None:
        return DEFAULT_IDLE_TTL_S
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_IDLE_TTL_S


def _evict_expired() -> int:
    """Evict instances idle longer than the TTL. Returns how many were evicted."""
    ttl = _idle_ttl_s()
    if ttl <= 0:
        return 0
    cutoff = time.monotonic() - ttl
    evicted = 0
    with _lock:
        # _last_used is maintained in non-decreasing timestamp order via
        # move_to_end() on every insert/touch, so expired entries sit at the
        # head and eviction is amortized O(1).
        while _last_used:
            oldest_id, oldest_ts = next(iter(_last_used.items()))
            if oldest_ts >= cutoff:
                break
            _last_used.popitem(last=False)
            _instances.pop(oldest_id, None)
            evicted += 1
    return evicted


def _ensure_capacity(
    instance_id: str | None = None,
    *,
    tenant_id: str | None = None,
    allow_existing: bool = True,
) -> None:
    """Raise if a new instance cannot be stored.

    Call before constructing the object so a refused create costs nothing.
    When ``allow_existing=False`` (used by ``create_instance``), an existing
    live id for the same tenant raises :class:`InstanceAlreadyExistsError`
    rather than silently overwriting it or bypassing ``max_instances``.
    """
    with _lock:
        _evict_expired()
        if instance_id is not None:
            key = _store_key(instance_id, tenant_id)
            if key in _instances:
                if allow_existing:
                    return
                raise InstanceAlreadyExistsError(f"Instance already exists: {instance_id}")
        if len(_instances) >= _max_instances():
            raise InstanceStoreFullError(
                f"Instance store full ({_max_instances()} instances); "
                "release instances or raise ZAKURO_CLS_MAX_INSTANCES"
            )


def _put_instance(
    instance_id: str,
    instance: Any,
    *,
    tenant_id: str | None = None,
    allow_overwrite: bool = True,
) -> str:
    """Store an instance under a given id (scoped by *tenant_id*), enforcing the cap."""
    with _lock:
        _ensure_capacity(instance_id, tenant_id=tenant_id, allow_existing=allow_overwrite)
        key = _store_key(instance_id, tenant_id)
        _instances[key] = instance
        _last_used[key] = time.monotonic()
        _last_used.move_to_end(key)
    return instance_id


def _store_instance(instance: Any, *, tenant_id: str | None = None) -> str:
    """Store an instance under a fresh id (scoped by *tenant_id*) and return it."""
    global _instance_counter
    with _lock:
        _instance_counter += 1
        return _put_instance(
            f"instance_{_instance_counter}",
            instance,
            tenant_id=tenant_id,
            allow_overwrite=False,
        )


def _get_instance(instance_id: str, *, tenant_id: str | None = None) -> Any:
    """Retrieve an instance by ID within *tenant_id*'s scope, refreshing its idle timer."""
    with _lock:
        _evict_expired()
        key = _store_key(instance_id, tenant_id)
        if key not in _instances:
            raise InstanceNotFoundError(f"Instance not found: {instance_id} (expired or evicted)")
        _last_used[key] = time.monotonic()
        _last_used.move_to_end(key)
        return _instances[key]


def _release_instance(instance_id: str, *, tenant_id: str | None = None) -> None:
    """Remove an instance owned by *tenant_id*; raise if unknown or owned by another tenant."""
    with _lock:
        _evict_expired()
        key = _store_key(instance_id, tenant_id)
        if key not in _instances:
            raise InstanceNotFoundError(f"Instance not found: {instance_id} (expired or evicted)")
        _instances.pop(key, None)
        _last_used.pop(key, None)


def _cleanup_instance(instance_id: _StoreKey, *, tenant_id: str | None = None) -> None:
    """Remove an instance from storage (idempotent helper for internal/test cleanup)."""
    with _lock:
        if isinstance(instance_id, tuple) and tenant_id is None:
            key: _StoreKey = instance_id
        else:
            key = _store_key(cast(str, instance_id), tenant_id)
        _instances.pop(key, None)
        _last_used.pop(key, None)


def _create_instance_action(
    klass: Any,
    args: Any,
    kwargs: Any,
    *,
    client_id: Any = None,
    tenant_id: str | None = None,
) -> dict[str, str]:
    """Handle ``action == 'create_instance'`` with tenant isolation and no overwrite."""
    validated_id = _validate_instance_id(client_id) if client_id is not None else None
    _ensure_capacity(validated_id, tenant_id=tenant_id, allow_existing=False)
    instance = klass(*args, **kwargs)
    if validated_id is not None:
        return {
            "instance_id": _put_instance(
                validated_id, instance, tenant_id=tenant_id, allow_overwrite=False
            )
        }
    return {"instance_id": _store_instance(instance, tenant_id=tenant_id)}


def _call_method_action(
    instance_id: Any,
    method_name: Any,
    args: Any,
    kwargs: Any,
    *,
    tenant_id: str | None = None,
) -> Any:
    """Handle ``action == 'call_method'`` with tenant isolation and dunder/private blocking."""
    validated_id = _validate_instance_id(instance_id)
    validated_method = _validate_method_name(method_name)
    instance = _get_instance(validated_id, tenant_id=tenant_id)
    method = _resolve_public_method(instance, validated_method)
    return method(*args, **kwargs)


def _release_instance_action(
    instance_id: Any,
    *,
    tenant_id: str | None = None,
) -> dict[str, bool]:
    """Handle ``action == 'release_instance'`` strictly within *tenant_id*'s scope."""
    validated_id = _validate_instance_id(instance_id)
    _release_instance(validated_id, tenant_id=tenant_id)
    return {"released": True}
