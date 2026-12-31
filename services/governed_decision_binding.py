"""Single authoritative binding from approved handoffs to DecisionGate decisions.

Director is the orchestration authority. A proposal id, governance decision id, or
Director approval id is a *reference*, not DecisionGate authority. Governed
inline actions must be authorized by a decision that exists in the DecisionGate
registry, is approved, and is bound to the action and workspace. This module is
the one place that mints or resolves that decision and records an explicit,
auditable mapping from the originating identity to the DecisionGate decision id.

governance binding is retained only as a compatibility/audit adapter. governance is
not an approval authority and must not be the sole source of a decision.

Callers must never pass a reference id straight through as a decision id.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping, Optional

from core.decision_gate import Decision, DecisionGate, DecisionSource

logger = logging.getLogger("kanyoza.governed_decision_binding")


class DecisionBindingError(PermissionError):
    """Raised when a proposal/governance identity cannot bind to a valid decision."""


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _correlation_id(
    *,
    proposal_id: str = "",
    governance_decision_id: str = "",
    director_approval_id: str = "",
    action_name: str,
) -> str:
    if proposal_id:
        return f"proposal:{proposal_id}:{action_name}"
    if governance_decision_id:
        return f"governance:{governance_decision_id}:{action_name}"
    if director_approval_id:
        return f"director:{director_approval_id}:{action_name}"
    raise DecisionBindingError("proposal_governance_or_director_identity_required")


def _validate_existing(
    existing: Decision,
    *,
    workspace_id: str,
    action_name: str,
    consumption_key: str | None = None,
    parameter_digest: str | None = None,
) -> Decision:
    """Reuse an existing decision only for its exact original intent replay.

    Consumed decisions remain reusable only when the caller proves the same
    ActionIntent key, action, workspace and canonical parameter digest. A
    different intent never receives a replacement approval.
    """
    if not existing.approved:
        raise DecisionBindingError("existing_decision_not_approved")
    if existing.action_name != action_name:
        raise DecisionBindingError("existing_decision_action_mismatch")
    if existing.workspace_id not in (workspace_id, "platform"):
        raise DecisionBindingError("existing_decision_workspace_mismatch")
    meta = existing.metadata or {}
    allow_consumed_replay = bool(
        consumption_key
        and parameter_digest
        and meta.get("consumption_key") == consumption_key
        and meta.get("consumed_action") == action_name
        and meta.get("consumed_workspace_id") == workspace_id
        and meta.get("consumed_parameter_digest") == parameter_digest
    )
    DecisionGate._assert_active(existing, allow_consumed_replay=allow_consumed_replay)
    return existing


def _mint(
    gate: DecisionGate,
    *,
    workspace_id: str,
    action_name: str,
    source: DecisionSource,
    correlation_id: str,
    risk_level: str,
    reason: str,
    metadata: Mapping[str, Any],
    parameter_digest: str | None = None,
) -> Decision:
    if not callable(getattr(gate, "issue", None)):
        raise DecisionBindingError("decision_gate_required")
    return gate.issue(
        source=source,
        workspace_id=workspace_id,
        action_name=action_name,
        approved=True,
        correlation_id=correlation_id,
        risk_level=risk_level,
        reason=reason,
        parameter_digest=parameter_digest,
        metadata=dict(metadata),
    )


def resolve_or_mint_proposal_decision(
    gate: DecisionGate,
    *,
    proposal_id: str,
    workspace_id: str,
    action_name: str,
    approved: bool,
    approved_by: str,
    source: DecisionSource = DecisionSource.DIRECTOR_AUTO,
    risk_level: str = "medium",
    reason: str = "",
    correlation_id: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    parameter_digest: str | None = None,
    consumption_key: str | None = None,
) -> Decision:
    """Resolve the DecisionGate decision for an approved proposal, minting once.

    Idempotency is anchored on a deterministic correlation id so re-running the
    same approved handoff reuses the same decision instead of minting a new
    authority.
    """
    proposal_key = _text(proposal_id)
    ws = _text(workspace_id)
    action = _text(action_name)
    approver = _text(approved_by)
    if not proposal_key or not ws or not action:
        raise DecisionBindingError("proposal_workspace_and_action_required")
    if approved is not True:
        raise DecisionBindingError("proposal_approval_not_confirmed")
    if not approver:
        raise DecisionBindingError("proposal_approver_required")

    corr = _text(correlation_id) or _correlation_id(
        proposal_id=proposal_key, action_name=action
    )
    existing = gate.find_by_correlation(corr, workspace_id=ws)
    if existing is not None:
        return _validate_existing(
            existing,
            workspace_id=ws,
            action_name=action,
            consumption_key=consumption_key,
            parameter_digest=parameter_digest,
        )

    binding = {
        "kind": "proposal_handoff",
        "proposal_id": proposal_key,
        "action_name": action,
        "workspace_id": ws,
        "approved_by": approver,
        "correlation_id": corr,
    }
    decision = _mint(
        gate,
        workspace_id=ws,
        action_name=action,
        source=source,
        correlation_id=corr,
        risk_level=_text(risk_level) or "medium",
        reason=_text(reason) or f"proposal_approved:{proposal_key}",
        metadata={**dict(metadata or {}), "decision_binding": binding},
        parameter_digest=parameter_digest,
    )
    logger.info(
        "Minted DecisionGate decision from proposal: proposal_id=%s decision_id=%s "
        "action=%s workspace=%s",
        proposal_key,
        decision.decision_id,
        action,
        ws,
    )
    return decision


def resolve_or_mint_director_decision(
    gate: DecisionGate,
    *,
    director_approval_id: str,
    workspace_id: str,
    action_name: str,
    approved: bool,
    approved_by: str,
    source: DecisionSource = DecisionSource.DIRECTOR_AUTO,
    risk_level: str = "high",
    reason: str = "",
    correlation_id: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    parameter_digest: str | None = None,
    consumption_key: str | None = None,
) -> Decision:
    """Resolve the DecisionGate decision for a Director-approved action.

    Director is the orchestration authority. The approval id is an auditable
    reference, not DecisionGate authority; the returned decision is what the
    Action Kernel validates. Idempotency is anchored on a deterministic
    correlation id so replaying the same approval reuses one decision.
    """
    approval_key = _text(director_approval_id)
    ws = _text(workspace_id)
    action = _text(action_name)
    approver = _text(approved_by)
    if not approval_key or not ws or not action:
        raise DecisionBindingError("director_approval_workspace_and_action_required")
    if approved is not True:
        raise DecisionBindingError("director_approval_not_confirmed")
    if not approver:
        raise DecisionBindingError("director_approver_required")

    corr = _text(correlation_id) or _correlation_id(
        director_approval_id=approval_key, action_name=action
    )
    existing = gate.find_by_correlation(corr, workspace_id=ws)
    if existing is not None:
        return _validate_existing(existing, workspace_id=ws, action_name=action)

    binding = {
        "kind": "director_handoff",
        "director_approval_id": approval_key,
        "action_name": action,
        "workspace_id": ws,
        "approved_by": approver,
        "correlation_id": corr,
    }
    decision = _mint(
        gate,
        workspace_id=ws,
        action_name=action,
        source=source,
        correlation_id=corr,
        risk_level=_text(risk_level) or "high",
        reason=_text(reason) or f"director_approved:{approver}",
        metadata={**dict(metadata or {}), "decision_binding": binding},
        parameter_digest=parameter_digest,
    )
    logger.info(
        "Minted DecisionGate decision from Director approval: approval_id=%s "
        "decision_id=%s action=%s workspace=%s",
        approval_key,
        decision.decision_id,
        action,
        ws,
    )
    return decision


def resolve_or_mint_governance_decision(
    gate: DecisionGate,
    *,
    governance_decision_id: str,
    workspace_id: str,
    action_name: str,
    approved: bool,
    source: DecisionSource = DecisionSource.GOVERNANCE,
    risk_level: str = "high",
    reason: str = "",
    correlation_id: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
) -> Decision:
    """Reject governance-only authorization.

    governance is advisory. A governance decision id is evidence, never authority.
    Callers must present an existing Director-bound decision for the same
    workspace and action.
    """
    governance_key = _text(governance_decision_id)
    ws = _text(workspace_id)
    action = _text(action_name)
    if not governance_key or not ws or not action:
        raise DecisionBindingError("governance_workspace_and_action_required")
    if approved is not True:
        raise DecisionBindingError("governance_approval_not_confirmed")

    existing = gate.get(governance_key)
    if existing is not None:
        validated = _validate_existing(existing, workspace_id=ws, action_name=action)
        if validated.source is DecisionSource.GOVERNANCE:
            raise DecisionBindingError("governance_is_advisory_not_authority")
        return validated

    corr = _text(correlation_id) or _correlation_id(
        governance_decision_id=governance_key, action_name=action
    )
    existing = gate.find_by_correlation(corr, workspace_id=ws)
    if existing is not None:
        validated = _validate_existing(existing, workspace_id=ws, action_name=action)
        if validated.source is DecisionSource.GOVERNANCE:
            raise DecisionBindingError("governance_is_advisory_not_authority")
        return validated

    raise DecisionBindingError("governance_is_advisory_use_director_binding")


__all__ = [
    "DecisionBindingError",
    "resolve_or_mint_proposal_decision",
    "resolve_or_mint_director_decision",
    "resolve_or_mint_governance_decision",
]
