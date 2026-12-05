"""Explicit execution-boundary routing for Director capabilities.

The router is a preflight policy layer. It does not execute handlers, grant
authority, or replace the Action Kernel. It makes the declared boundary for
each capability explicit and fails closed for unknown or blocked boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .models import Capability, ExecutionGovernanceMode, Proposal


@dataclass(frozen=True)
class ExecutionDecision:
    allowed: bool
    path: str
    mode: str
    reason: str
    audit_required: bool = False
    proposal_required: bool = False
    governed_handoff_required: bool = False
    receipt_expected: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": bool(self.allowed),
            "path": self.path,
            "mode": self.mode,
            "reason": self.reason,
            "audit_required": bool(self.audit_required),
            "proposal_required": bool(self.proposal_required),
            "governed_handoff_required": bool(self.governed_handoff_required),
            "receipt_expected": bool(self.receipt_expected),
        }


class GovernedExecutionRouter:
    """Route a capability to its declared execution boundary."""

    def preflight(
        self,
        capability: Capability | None,
        *,
        proposal: Proposal | None = None,
        proposal_id: str | None = None,
    ) -> ExecutionDecision:
        if capability is None:
            return ExecutionDecision(
                False, "blocked", ExecutionGovernanceMode.UNCLASSIFIED.value,
                "unknown_capability",
            )

        mode = self._mode(capability)
        if mode == ExecutionGovernanceMode.BLOCKED:
            return ExecutionDecision(
                False, "safety_blocked", mode.value, "capability_safety_blocked",
            )
        if mode == ExecutionGovernanceMode.UNCLASSIFIED:
            return ExecutionDecision(
                False, "blocked", mode.value, "execution_governance_mode_unclassified",
            )
        if mode == ExecutionGovernanceMode.PROPOSAL_ACTION_KERNEL:
            if not proposal_id:
                return ExecutionDecision(
                    False, "proposal_governed_handoff", mode.value,
                    "approved_proposal_required",
                    proposal_required=True,
                    governed_handoff_required=True,
                )
            if proposal is None:
                return ExecutionDecision(
                    False, "proposal_governed_handoff", mode.value,
                    "proposal_not_found",
                    proposal_required=True,
                    governed_handoff_required=True,
                )
            if not callable(getattr(capability, "governed_handoff", None)):
                return ExecutionDecision(
                    False, "proposal_governed_handoff", mode.value,
                    "governed_handoff_not_configured",
                    proposal_required=True,
                    governed_handoff_required=True,
                )
            return ExecutionDecision(
                True, "proposal_governed_handoff", mode.value,
                "approved_proposal_with_governed_handoff",
                proposal_required=True,
                governed_handoff_required=True,
                receipt_expected=True,
            )
        if mode == ExecutionGovernanceMode.LEGACY_DIRECT:
            return ExecutionDecision(
                True, "director_task_handler_legacy", mode.value,
                "explicit_legacy_direct_boundary",
                audit_required=True,
            )
        if mode == ExecutionGovernanceMode.ACTION_KERNEL:
            if not callable(getattr(capability, "action_kernel_handler", None)):
                return ExecutionDecision(
                    False, "blocked", mode.value,
                    "action_kernel_handler_not_configured",
                )
            return ExecutionDecision(
                True, "canonical_action_kernel_handler", mode.value,
                "explicit_action_kernel_handler_bound",
                receipt_expected=True,
            )
        return ExecutionDecision(
            True, "director_task_handler_read_only", mode.value,
            "read_only_handler_boundary",
        )

    @staticmethod
    def _mode(capability: Capability) -> ExecutionGovernanceMode:
        value = getattr(capability, "governance_mode", ExecutionGovernanceMode.UNCLASSIFIED)
        if isinstance(value, ExecutionGovernanceMode):
            return value
        try:
            return ExecutionGovernanceMode(str(value))
        except ValueError:
            return ExecutionGovernanceMode.UNCLASSIFIED

    @staticmethod
    def canonical_receipt(result: Any) -> Mapping[str, Any] | None:
        """Return a canonical Action Kernel receipt if one is present.

        Accepts receipts at the top level or under the handler's ``result``
        envelope. This is read-only inspection; it never authorizes execution.
        """
        if not isinstance(result, Mapping):
            return None
        candidates = [result]
        nested = result.get("result")
        if isinstance(nested, Mapping):
            candidates.append(nested)
        for candidate in candidates:
            if candidate.get("execution_id") and candidate.get("intent_id"):
                return candidate
        return None


__all__ = ["ExecutionDecision", "GovernedExecutionRouter"]
