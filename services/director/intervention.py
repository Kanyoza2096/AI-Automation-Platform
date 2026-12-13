"""Human intervention controls for Director missions.

Operators can pause, resume, cancel, reassign or escalate a mission. Every
transition is explicit, idempotent and audited. Intervention never executes
work or grants authority; it only changes the control state that the runtime
must honour.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence


INTERVENTION_SCHEMA = "kdo.intervention.v1"
ACTIONS = frozenset({"pause", "resume", "cancel", "reassign", "escalate"})
STATES = frozenset({"running", "paused", "cancelled", "escalated", "completed", "failed"})
_APPROVAL_REQUIRED = frozenset({"cancel", "reassign"})
_TRANSITIONS = {
    ("running", "pause"): "paused",
    ("paused", "resume"): "running",
    ("running", "cancel"): "cancelled",
    ("paused", "cancel"): "cancelled",
    ("running", "escalate"): "escalated",
    ("paused", "escalate"): "escalated",
}


class InterventionError(ValueError):
    pass


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise InterventionError(f"{name}_required")
    if len(value) > limit:
        raise InterventionError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class InterventionRequest:
    request_id: str
    idempotency_key: str
    workspace_id: str
    mission_id: str
    actor_id: str
    action: str
    reason: str
    expected_state: str
    evidence_refs: tuple[str, ...] = ()
    schema_version: str = INTERVENTION_SCHEMA

    def __post_init__(self) -> None:
        _text(self.request_id, "intervention_request_id", limit=128)
        _text(self.idempotency_key, "intervention_idempotency_key", limit=128)
        _text(self.workspace_id, "intervention_workspace_id")
        _text(self.mission_id, "intervention_mission_id")
        _text(self.actor_id, "intervention_actor_id")
        _text(self.reason, "intervention_reason", limit=500)
        if self.schema_version != INTERVENTION_SCHEMA:
            raise InterventionError("unsupported_intervention_schema")
        if self.action not in ACTIONS:
            raise InterventionError("intervention_action_invalid")
        if self.expected_state not in STATES:
            raise InterventionError("intervention_expected_state_invalid")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise InterventionError("intervention_evidence_refs_invalid")


@dataclass(frozen=True)
class InterventionDecision:
    allowed: bool
    reason: str
    request_id: str
    previous_state: str
    resulting_state: str
    requires_approval: bool = False
    audit_required: bool = True
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "request_id": self.request_id,
            "previous_state": self.previous_state,
            "resulting_state": self.resulting_state,
            "requires_approval": self.requires_approval,
            "audit_required": self.audit_required,
            "execution_authority_granted": False,
        }


class InterventionController:
    def __init__(self) -> None:
        self._decisions: dict[str, InterventionDecision] = {}
        self._audit: list[dict[str, Any]] = []

    def apply(
        self,
        request: InterventionRequest,
        *,
        current_state: str,
        workspace_id: str,
        approvals: Sequence[str] = (),
    ) -> InterventionDecision:
        existing = self._decisions.get(request.idempotency_key)
        if existing is not None:
            return existing
        state = str(current_state or "").strip()
        if state not in STATES:
            raise InterventionError("intervention_current_state_invalid")
        if request.workspace_id != str(workspace_id or "").strip():
            decision = InterventionDecision(
                False, "intervention_workspace_mismatch", request.request_id, state, state
            )
        elif request.action in _APPROVAL_REQUIRED and len(set(approvals)) < 1:
            decision = InterventionDecision(
                False,
                "intervention_requires_approval",
                request.request_id,
                state,
                state,
                requires_approval=True,
            )
        else:
            resulting = _TRANSITIONS.get((state, request.action))
            if resulting is None:
                decision = InterventionDecision(
                    False, "intervention_transition_invalid", request.request_id, state, state
                )
            else:
                decision = InterventionDecision(
                    True,
                    f"intervention_{request.action}_allowed",
                    request.request_id,
                    state,
                    resulting,
                )
        self._decisions[request.idempotency_key] = decision
        self._audit.append(
            {
                "event": "intervention.decided",
                "request_id": request.request_id,
                "idempotency_key": request.idempotency_key,
                "workspace_id": request.workspace_id,
                "mission_id": request.mission_id,
                "actor_id": request.actor_id,
                "action": request.action,
                "reason": request.reason,
                "decision": decision.to_dict(),
            }
        )
        return decision

    @property
    def audit(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._audit)


__all__ = [
    "ACTIONS",
    "INTERVENTION_SCHEMA",
    "InterventionController",
    "InterventionDecision",
    "InterventionError",
    "InterventionRequest",
    "STATES",
]
