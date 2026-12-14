"""Governance policy and approval decisions for Director actions.

Governance decides whether an action has the approvals it needs. It never
executes the action and never grants execution authority. External or
irreversible actions require two distinct approvers; a requester can never
approve their own request.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Any, Sequence


POLICY_SCHEMA = "kdo.governance-policy.v1"
EXTERNAL_ACTIONS = frozenset(
    {
        "content_publish",
        "external_communication",
        "financial_commitment",
        "destructive_change",
        "privilege_change",
    }
)
APPROVAL_MODES = frozenset({"single", "dual"})


class GovernanceError(ValueError):
    pass


class GovernanceDenied(PermissionError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _request_fingerprint(request: "GovernanceRequest") -> str:
    payload = {
        "request_id": request.request_id,
        "workspace_id": request.workspace_id,
        "action": request.action,
        "requested_by": request.requested_by,
        "risk": request.risk,
        "evidence_refs": sorted(request.evidence_refs),
        "break_glass": request.break_glass,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise GovernanceError(f"{name}_required")
    if len(value) > limit:
        raise GovernanceError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class GovernancePolicy:
    workspace_id: str
    policy_version: str
    allowed_actions: tuple[str, ...]
    approval_mode: str = "single"
    required_approvers: int = 1
    external_actions_require_dual: bool = True
    break_glass_allowed: bool = False
    max_approval_ttl_seconds: int = 86400
    enabled: bool = True
    schema_version: str = POLICY_SCHEMA

    def __post_init__(self) -> None:
        _text(self.workspace_id, "governance_workspace_id")
        _text(self.policy_version, "governance_policy_version", limit=64)
        if self.schema_version != POLICY_SCHEMA:
            raise GovernanceError("unsupported_governance_schema")
        actions = tuple(
            dict.fromkeys(str(item).strip() for item in self.allowed_actions if str(item).strip())
        )
        if not actions:
            raise GovernanceError("governance_allowed_actions_required")
        object.__setattr__(self, "allowed_actions", actions)
        if self.approval_mode not in APPROVAL_MODES:
            raise GovernanceError("governance_approval_mode_invalid")
        if (
            isinstance(self.required_approvers, bool)
            or not isinstance(self.required_approvers, int)
            or not 1 <= self.required_approvers <= 5
        ):
            raise GovernanceError("governance_required_approvers_invalid")
        if self.approval_mode == "dual" and self.required_approvers < 2:
            raise GovernanceError("governance_dual_mode_requires_two_approvers")
        if (
            isinstance(self.max_approval_ttl_seconds, bool)
            or not 60 <= self.max_approval_ttl_seconds <= 7 * 24 * 3600
        ):
            raise GovernanceError("governance_ttl_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "workspace_id": self.workspace_id,
            "policy_version": self.policy_version,
            "allowed_actions": list(self.allowed_actions),
            "approval_mode": self.approval_mode,
            "required_approvers": self.required_approvers,
            "external_actions_require_dual": self.external_actions_require_dual,
            "break_glass_allowed": self.break_glass_allowed,
            "max_approval_ttl_seconds": self.max_approval_ttl_seconds,
            "enabled": self.enabled,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class GovernanceRequest:
    request_id: str
    workspace_id: str
    action: str
    requested_by: str
    evidence_refs: tuple[str, ...] = ()
    risk: str = "medium"
    break_glass: bool = False

    def __post_init__(self) -> None:
        _text(self.request_id, "governance_request_id", limit=128)
        _text(self.workspace_id, "governance_request_workspace_id")
        _text(self.action, "governance_action", limit=128)
        _text(self.requested_by, "governance_requested_by")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise GovernanceError("governance_evidence_refs_invalid")
        if self.risk not in {"low", "medium", "high", "critical"}:
            raise GovernanceError("governance_risk_invalid")
        if not isinstance(self.break_glass, bool):
            raise GovernanceError("governance_break_glass_invalid")


@dataclass(frozen=True)
class GovernanceApproval:
    approval_id: str
    workspace_id: str
    request_id: str
    approved_by: str
    approved_at: datetime
    expires_at: datetime
    reason: str
    action: str = ""
    risk: str = ""
    request_fingerprint: str = ""

    def active(self, now: datetime) -> bool:
        if now.tzinfo is None or self.expires_at.tzinfo is None:
            return False
        return now < self.expires_at


@dataclass(frozen=True)
class GovernanceDecision:
    allowed: bool
    reason: str
    request_id: str
    required_approvals: int
    approvals: tuple[str, ...] = ()
    break_glass: bool = False
    audit_required: bool = True
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "request_id": self.request_id,
            "required_approvals": self.required_approvals,
            "approvals": list(self.approvals),
            "break_glass": self.break_glass,
            "audit_required": self.audit_required,
            "execution_authority_granted": False,
        }


class GovernanceAuthority:
    def __init__(self) -> None:
        self._approvals: dict[str, GovernanceApproval] = {}
        self._audit: list[dict[str, Any]] = []

    def approve(
        self,
        *,
        request: GovernanceRequest,
        approved_by: str,
        reason: str,
        now: datetime | None = None,
        ttl_seconds: int = 3600,
    ) -> GovernanceApproval:
        actor = _text(approved_by, "approved_by")
        if actor == request.requested_by:
            raise GovernanceDenied("governance_self_approval_denied")
        if isinstance(ttl_seconds, bool) or not 60 <= ttl_seconds <= 7 * 24 * 3600:
            raise GovernanceError("governance_approval_ttl_invalid")
        current = now or _now()
        approval = GovernanceApproval(
            approval_id="approval:" + hashlib.sha256(
                f"{_request_fingerprint(request)}:{actor}:{current.isoformat()}".encode()
            ).hexdigest()[:32],
            workspace_id=request.workspace_id,
            request_id=request.request_id,
            approved_by=actor,
            approved_at=current,
            expires_at=current + timedelta(seconds=ttl_seconds),
            reason=_text(reason, "governance_reason", limit=500),
            action=request.action,
            risk=request.risk,
            request_fingerprint=_request_fingerprint(request),
        )
        self._approvals[approval.approval_id] = approval
        self._audit.append(
            {
                "event": "governance.approval_granted",
                "approval_id": approval.approval_id,
                "request_id": request.request_id,
                "workspace_id": request.workspace_id,
                "action": request.action,
                "risk": request.risk,
                "request_fingerprint": approval.request_fingerprint,
                "approved_by": actor,
                "reason": approval.reason,
            }
        )
        return approval

    def get(self, approval_id: str) -> GovernanceApproval | None:
        return self._approvals.get(str(approval_id or "").strip())

    def is_issued(self, approval: GovernanceApproval) -> bool:
        """True only when this exact approval was issued by this authority."""
        if not isinstance(approval, GovernanceApproval):
            return False
        return self._approvals.get(approval.approval_id) == approval

    def revoke(self, approval_id: str, *, revoked_by: str, reason: str) -> None:
        """Remove an issued approval so it can no longer satisfy a decision."""
        actor = _text(revoked_by, "revoked_by")
        reason_text = _text(reason, "governance_reason", limit=500)
        approval = self._approvals.pop(str(approval_id or "").strip(), None)
        if approval is None:
            raise GovernanceError("governance_approval_not_found")
        self._audit.append(
            {
                "event": "governance.approval_revoked",
                "approval_id": approval.approval_id,
                "request_id": approval.request_id,
                "workspace_id": approval.workspace_id,
                "revoked_by": actor,
                "reason": reason_text,
            }
        )

    def decide(
        self,
        *,
        request: GovernanceRequest,
        policy: GovernancePolicy | None,
        approvals: Sequence[GovernanceApproval] = (),
        now: datetime | None = None,
    ) -> GovernanceDecision:
        current = now or _now()
        if policy is None:
            return GovernanceDecision(False, "governance_policy_missing", request.request_id, 1)
        if not policy.enabled:
            return GovernanceDecision(False, "governance_policy_disabled", request.request_id, policy.required_approvers)
        if policy.workspace_id != request.workspace_id:
            return GovernanceDecision(False, "governance_workspace_mismatch", request.request_id, policy.required_approvers)
        if request.action not in policy.allowed_actions:
            return GovernanceDecision(False, "governance_action_not_allowed", request.request_id, policy.required_approvers)
        if request.break_glass and not policy.break_glass_allowed:
            return GovernanceDecision(False, "governance_break_glass_not_allowed", request.request_id, policy.required_approvers)

        required = policy.required_approvers
        if request.action in EXTERNAL_ACTIONS and policy.external_actions_require_dual:
            required = max(required, 2)
        if request.risk == "critical":
            required = max(required, 2)

        valid = [
            approval
            for approval in approvals
            if self.is_issued(approval)
            and approval.request_id == request.request_id
            and approval.workspace_id == request.workspace_id
            and approval.action == request.action
            and approval.risk == request.risk
            and approval.request_fingerprint == _request_fingerprint(request)
            and approval.active(current)
            and approval.approved_by != request.requested_by
        ]
        distinct = sorted({approval.approved_by for approval in valid})
        if len(distinct) < required:
            return GovernanceDecision(
                False,
                "governance_insufficient_approvals",
                request.request_id,
                required,
                tuple(distinct),
                break_glass=request.break_glass,
            )
        return GovernanceDecision(
            True,
            "governance_approved",
            request.request_id,
            required,
            tuple(distinct),
            break_glass=request.break_glass,
        )

    @property
    def audit(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._audit)


__all__ = [
    "APPROVAL_MODES",
    "EXTERNAL_ACTIONS",
    "POLICY_SCHEMA",
    "GovernanceApproval",
    "GovernanceAuthority",
    "GovernanceDecision",
    "GovernanceDenied",
    "GovernanceError",
    "GovernancePolicy",
    "GovernanceRequest",
]
