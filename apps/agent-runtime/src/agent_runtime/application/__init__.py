"""Runtime services, with explicitly requested legacy teaching exports.

Production execution uses agent_runtime.execution_api and the durable graph.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .approval_manager import ApprovalManager, ApprovalStatus
    from .outbox_dispatcher import OutboxDispatcher
    from .state_graph import RunState, StateGraphEngine

__all__ = [
    "ApprovalManager",
    "ApprovalStatus",
    "OutboxDispatcher",
    "RunState",
    "StateGraphEngine",
]


def __getattr__(name: str) -> object:
    """Load legacy exports only when a compatibility consumer requests them."""
    if name in {"StateGraphEngine", "RunState"}:
        from .state_graph import RunState, StateGraphEngine

        return {"StateGraphEngine": StateGraphEngine, "RunState": RunState}[name]
    if name in {"ApprovalManager", "ApprovalStatus"}:
        from .approval_manager import ApprovalManager, ApprovalStatus

        return {"ApprovalManager": ApprovalManager, "ApprovalStatus": ApprovalStatus}[name]
    if name == "OutboxDispatcher":
        from .outbox_dispatcher import OutboxDispatcher

        return OutboxDispatcher
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
