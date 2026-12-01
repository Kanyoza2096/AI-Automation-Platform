"""Provider-neutral contract for isolated KDO engineering task execution.

The durable worker owns admission, leases, retries, authorization, persistence,
budgets and evidence validation. Providers implement only bounded execution.
This protocol grants no authority to approve or publish external actions.
"""
from __future__ import annotations

from typing import Any, Mapping, Protocol, runtime_checkable


@runtime_checkable
class EngineeringExecutionProvider(Protocol):
    """Minimum host-side lifecycle surface for an execution provider.

    Implementations must fail closed when a lifecycle guarantee is unsupported.
    A provider's reported result is untrusted evidence until the worker validates
    and persists it through the governed workflow.
    """

    def create_execution(self) -> Any:
        """Create one isolated execution container/sandbox."""

    def submit_task(self, execution: Any, task: str) -> Any:
        """Run a bounded task and return provider output."""

    def collect_results(self, result: Any) -> Mapping[str, Any]:
        """Return bounded, explicitly non-authoritative result evidence."""

    def cancel_execution(self, execution: Any) -> None:
        """Stop running work; raise if hard cancellation is not guaranteed."""

    def destroy_execution(self, execution: Any) -> None:
        """Release provider resources; raise if cleanup cannot be confirmed."""

    def get_execution_status(self, execution: Any) -> str:
        """Return succeeded/failed/running/cancelled/unknown without guessing."""
