"""
Zakuro - Distributed computing made simple.

A kubetorch-like distributed computing library for the Zakuro platform.

Example:
    >>> import zakuro as zk
    >>>
    >>> def hello_world():
    ...     return "Hello from Zakuro!"
    >>>
    >>> compute = zk.Compute(cpus=0.5, memory="2Gi")
    >>> remote_fn = zk.fn(hello_world).to(compute)
    >>> result = remote_fn()  # Runs on Zakuro cluster
"""

__version__ = "0.2.34"
__build__ = "2026-10-04T00:00:00+0000"

import importlib as _importlib
from typing import Any as _Any

# Stable subset — see `docs/stability.md`. `zakuro.public` is the preferred
# import for applications that want a stability guarantee.
from zakuro import public as public  # noqa: F401
from zakuro.compute import Compute
from zakuro.config import Config
from zakuro.dataset import Dataset, dataset
from zakuro.decision_replay import DecisionReplay, replay_decisions
from zakuro.fn import Fn, cls, fn
from zakuro.mesh import NodeInfo, nodes, resolve_node
from zakuro.model import ChatResult, Model, PredictResult, TranscriptResult, model
from zakuro.processors.broker import BrokerError
from zakuro.processors.registry import available_processors
from zakuro.receipts import Receipt, ReceiptVerification, verify_receipt
from zakuro.reconcile import Charge, Reconciliation
from zakuro.standalone import detect_backend, is_standalone
from zakuro.task import Job, JobResult, Plan, PlanStep, Task
from zakuro.worker.runner import Worker

__all__ = [
    "DecisionReplay",
    "replay_decisions",
    "BrokerError",
    "Compute",
    "Config",
    "Fn",
    "fn",
    "Dataset",
    "dataset",
    "nodes",
    "Task",
    "Receipt",
    "ReceiptVerification",
    "verify_receipt",
    "Reconciliation",
    "Charge",
    "Job",
    "JobResult",
    "Plan",
    "PlanStep",
    "NodeInfo",
    "resolve_node",
    "cls",
    "ChatResult",
    "Model",
    "model",
    "PredictResult",
    "TranscriptResult",
    "available_processors",
    "detect_backend",
    "is_standalone",
    "Worker",
    "__version__",
]

# Proprietary multi-worker adaptive allocator (internal builds backed by zak-core-rs).
AdaptiveCompute: _Any
try:
    AdaptiveCompute = _importlib.import_module("zakuro.adaptive").AdaptiveCompute
except ImportError:
    pass
else:
    __all__.insert(0, "AdaptiveCompute")


def __getattr__(name: str) -> _Any:
    if name == "AdaptiveCompute":
        raise AttributeError(
            "zk.AdaptiveCompute is not part of the public zakuro package. To resend a "
            "call when a worker dies, catch the error and send it to another worker "
            "(see demo.py in https://github.com/zakuro-ai/zakuro)."
        )
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
