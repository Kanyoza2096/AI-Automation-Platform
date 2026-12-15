"""Policy-bounded autonomy with independent approval and revocation.

Autonomy level is a policy input. It never grants execution authority. Every
allowed decision still requires the DecisionGate and Action Kernel, and high or
critical risk requires independent approvals from the existing governance
authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence

from .governance_policy import (
    GovernanceApproval,
    GovernanceAuthority,
    GovernancePolicy,
    GovernanceRequest,
)


AUTONOMY_LEVELS = frozenset({"L0", "L1", "L2", "L3", "L4"})
RISK_ORDER = {"low": 0, "medium": 1, "high": 2, "critical": 3}
_LEVEL_CEILING = {"L0": -1, "L1": 1, "L2": 1, "L3": 2, "L4": 3}


class AutonomyError(ValueError):
    pass


class AutonomyDenied(PermissionError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise AutonomyError(f"{name}_required")
    if len(value) > limit:
        raise AutonomyError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class AutonomyPolicy:
    workspace_id: str
    level: str
    policy_version: str
    risk_ceiling: str
    expires_at: datetime
    revoked: bool = False
    enabled: bool = True
    schema_version: str = "kdo.autonomy-policy.v1"

    def __post_init__(self) -> None:
        _text(self.workspace_id, "autonomy_workspace_id")
        _text(self.policy_version, "autonomy_policy_version")
        if self.level not in AUTONOMY_LEVELS:
            raise AutonomyError("autonomy_level_invalid")
        if self.risk_ceiling not in RISK_ORDER:
            raise AutonomyError("autonomy_risk_ceiling_invalid")
        if not isinstance(self.revoked, bool) or not isinstance(self.enabled, bool):
            raise AutonomyError("autonomy_flags_invalid")

    def active(self, now: datetime) -> bool:
        return self.enabled and not self.revoked and now < self.expires_at

    def allows(self, risk: str) -> bool:
        return RISK_ORDER[risk] <= min(
            RISK_ORDER[self.risk_ceiling], _LEVEL_CEILING[self.level]
        )


@dataclass(frozen=True)
class AutonomyRequest:
    request_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    action: str
    risk: str
    requested_by: str
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "request_id",
            "workspace_id",
            "mission_id",
            "task_id",
            "action",
            "requested_by",
        ):
            _text(getattr(self, name), f"autonomy_{name}")
        if self.risk not in RISK_ORDER:
            raise AutonomyError("autonomy_risk_invalid")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise AutonomyError("autonomy_evidence_refs_invalid")


@dataclass(frozen=True)
class AutonomyDecision:
    allowed: bool
    reason: str
    request_id: str
    level: str
    risk: str
    requires_decision_gate: bool = True
    approvals: tuple[str, ...] = ()
    execution_authority_granted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "request_id": self.request_id,
            "level": self.level,
            "risk": self.risk,
            "requires_decision_gate": True,
            "approvals": list(self.approvals),
            "execution_authority_granted": False,
        }


class ControlledAutonomy:
    def __init__(self, *, governance: GovernanceAuthority | None = None) -> None:
        self._governance = governance or GovernanceAuthority()
        self._policies: dict[str, AutonomyPolicy] = {}
        self._governance_policies: dict[str, GovernancePolicy] = {}
        self._audit: list[dict[str, Any]] = []

    def configure(
        self,
        policy: AutonomyPolicy,
        *,
        allowed_actions: Sequence[str],
        approval_mode: str = "single",
    ) -> None:
        if not isinstance(policy, AutonomyPolicy):
            raise AutonomyError("autonomy_policy_required")
        self._policies[policy.workspace_id] = policy
        self._governance_policies[policy.workspace_id] = GovernancePolicy(
            workspace_id=policy.workspace_id,
            policy_version=policy.policy_version,
            allowed_actions=tuple(allowed_actions),
            approval_mode=approval_mode,
            required_approvers=2 if approval_mode == "dual" else 1,
        )

    def revoke(self, workspace_id: str, *, reason: str) -> AutonomyPolicy:
        policy = self._policies.get(str(workspace_id))
        if policy is None:
            raise AutonomyError("autonomy_policy_missing")
        revoked = AutonomyPolicy(
            **{**policy.__dict__, "revoked": True}
        )
        self._policies[workspace_id] = revoked
        self._audit.append(
            {
                "event": "autonomy.revoked",
                "workspace_id": str(workspace_id),
                "reason": _text(reason, "autonomy_revoke_reason", limit=500),
            }
        )
        return revoked

    def preflight(
        self,
        request: AutonomyRequest,
        *,
        policy: AutonomyPolicy,
        allowed_actions: Sequence[str],
        now: datetime | None = None,
    ) -> AutonomyDecision:
        """Apply autonomy ceilings while leaving approvals to the canonical Action Kernel.

        This method never accepts or evaluates approval objects. A permitted
        high-risk action still has to pass ActionKernel's existing DecisionGate
        and durable approval-consumption boundary.
        """
        current = now or _now()
        if not isinstance(policy, AutonomyPolicy):
            return self._decision(False, "autonomy_policy_missing", request, "L0")
        if policy.workspace_id != request.workspace_id:
            return self._decision(False, "autonomy_policy_scope_mismatch", request, policy.level)
        if not policy.enabled:
            return self._decision(False, "autonomy_policy_disabled", request, policy.level)
        if policy.revoked:
            return self._decision(False, "autonomy_revoked", request, policy.level)
        if current >= policy.expires_at:
            return self._decision(False, "autonomy_policy_expired", request, policy.level)
        actions = frozenset(
            str(item).strip() for item in allowed_actions if str(item).strip()
        )
        if request.action not in actions:
            return self._decision(False, "autonomy_action_not_allowlisted", request, policy.level)
        if not policy.allows(request.risk):
            return self._decision(False, "autonomy_risk_exceeds_policy", request, policy.level)
        return self._decision(
            True,
            "autonomy_policy_allows_action_kernel_governance",
            request,
            policy.level,
        )

    def decide(
        self,
        request: AutonomyRequest,
        *,
        approvals: Sequence[GovernanceApproval] = (),
        now: datetime | None = None,
    ) -> AutonomyDecision:
        current = now or _now()
        policy = self._policies.get(request.workspace_id)
        if policy is None:
            return self._decision(False, "autonomy_policy_missing", request, "L0")
        if not policy.enabled:
            return self._decision(False, "autonomy_policy_disabled", request, policy.level)
        if policy.revoked:
            return self._decision(False, "autonomy_revoked", request, policy.level)
        if current >= policy.expires_at:
            return self._decision(False, "autonomy_policy_expired", request, policy.level)
        if policy.level == "L0":
            return self._decision(False, "autonomy_level_zero_denies_execution", request, policy.level)
        if not policy.allows(request.risk):
            return self._decision(False, "autonomy_risk_exceeds_policy", request, policy.level)

        if request.risk in {"high", "critical"} or policy.level == "L1":
            governance_request = GovernanceRequest(
                request_id=request.request_id,
                workspace_id=request.workspace_id,
                action=request.action,
                requested_by=request.requested_by,
                evidence_refs=request.evidence_refs,
                risk=request.risk,
            )
            decision = self._governance.decide(
                request=governance_request,
                policy=self._governance_policies.get(request.workspace_id),
                approvals=approvals,
                now=current,
            )
            return self._decision(
                decision.allowed,
                decision.reason,
                request,
                policy.level,
                approvals=decision.approvals,
            )

        return self._decision(
            True,
            "autonomy_policy_allows_bounded_risk",
            request,
            policy.level,
        )

    def _decision(
        self,
        allowed: bool,
        reason: str,
        request: AutonomyRequest,
        level: str,
        *,
        approvals: tuple[str, ...] = (),
    ) -> AutonomyDecision:
        decision = AutonomyDecision(
            allowed=allowed,
            reason=reason,
            request_id=request.request_id,
            level=level,
            risk=request.risk,
            approvals=approvals,
        )
        self._audit.append(
            {
                "event": "autonomy.decision",
                "allowed": decision.allowed,
                "reason": decision.reason,
                "request_id": request.request_id,
                "workspace_id": request.workspace_id,
                "level": level,
                "risk": request.risk,
            }
        )
        return decision

    @property
    def audit(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._audit)


__all__ = [
    "AUTONOMY_LEVELS",
    "AutonomyDecision",
    "AutonomyDenied",
    "AutonomyError",
    "AutonomyPolicy",
    "AutonomyRequest",
    "ControlledAutonomy",
]
