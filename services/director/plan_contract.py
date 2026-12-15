"""Plan contract, explicit uncertainty and bounded replanning.

A plan carries its forecast, assumptions and uncertainty. Replanning is an
explicit, evidence-triggered, bounded operation; it never silently rewrites a
plan or grants execution authority.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Mapping, Sequence


PLAN_SCHEMA = "kdo.plan-contract.v1"
REPLAN_SEVERITIES = frozenset({"low", "medium", "high", "critical"})


class PlanContractError(ValueError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, *, limit: int = 4000) -> str:
    value = str(value or "").strip()
    if not value:
        raise PlanContractError(f"{name}_required")
    if len(value) > limit:
        raise PlanContractError(f"{name}_too_long")
    return value


def _confidence(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PlanContractError("plan_confidence_invalid")
    if not 0.0 <= float(value) <= 1.0:
        raise PlanContractError("plan_confidence_invalid")
    return float(value)


@dataclass(frozen=True)
class PlanForecast:
    expected_outcome: str
    confidence: float
    assumptions: tuple[str, ...] = ()
    uncertainty: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _text(self.expected_outcome, "forecast_expected_outcome")
        _confidence(self.confidence)
        if not self.assumptions:
            raise PlanContractError("forecast_assumptions_required")
        if not self.uncertainty:
            raise PlanContractError("forecast_uncertainty_required")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise PlanContractError("forecast_evidence_refs_invalid")

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["assumptions"] = list(self.assumptions)
        value["uncertainty"] = list(self.uncertainty)
        value["evidence_refs"] = list(self.evidence_refs)
        return value


@dataclass(frozen=True)
class PlanStep:
    step_id: str
    task_id: str
    capability: str
    depends_on: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _text(self.step_id, "plan_step_id", limit=128)
        _text(self.task_id, "plan_step_task_id", limit=128)
        _text(self.capability, "plan_step_capability", limit=128)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["depends_on"] = list(self.depends_on)
        return value


@dataclass(frozen=True)
class PlanContract:
    plan_id: str
    workspace_id: str
    mission_id: str
    objective: str
    steps: tuple[PlanStep, ...]
    forecast: PlanForecast
    max_replans: int = 1
    replans_used: int = 0
    decision_memory_influence: Mapping[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_now)
    schema_version: str = PLAN_SCHEMA

    def __post_init__(self) -> None:
        _text(self.plan_id, "plan_id", limit=128)
        _text(self.workspace_id, "plan_workspace_id", limit=128)
        _text(self.mission_id, "plan_mission_id", limit=128)
        _text(self.objective, "plan_objective")
        if self.schema_version != PLAN_SCHEMA:
            raise PlanContractError("unsupported_plan_schema")
        if not isinstance(self.forecast, PlanForecast):
            raise PlanContractError("plan_forecast_required")
        if not self.steps:
            raise PlanContractError("plan_steps_required")
        if any(not isinstance(step, PlanStep) for step in self.steps):
            raise PlanContractError("plan_steps_invalid")
        if (
            isinstance(self.max_replans, bool)
            or not isinstance(self.max_replans, int)
            or not 0 <= self.max_replans <= 5
        ):
            raise PlanContractError("plan_max_replans_invalid")
        if (
            isinstance(self.replans_used, bool)
            or not isinstance(self.replans_used, int)
            or self.replans_used < 0
        ):
            raise PlanContractError("plan_replans_used_invalid")

    def fingerprint(self) -> str:
        payload = self.to_dict()
        payload.pop("created_at", None)
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "plan_id": self.plan_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "objective": self.objective,
            "steps": [step.to_dict() for step in self.steps],
            "forecast": self.forecast.to_dict(),
            "max_replans": self.max_replans,
            "replans_used": self.replans_used,
            "decision_memory_influence": dict(self.decision_memory_influence),
            "created_at": self.created_at,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class ReplanTrigger:
    reason: str
    severity: str
    evidence_refs: tuple[str, ...]
    observed_deviation: str

    def __post_init__(self) -> None:
        _text(self.reason, "replan_reason", limit=500)
        if self.severity not in REPLAN_SEVERITIES:
            raise PlanContractError("replan_severity_invalid")
        if not self.evidence_refs:
            raise PlanContractError("replan_evidence_required")
        if not all(isinstance(item, str) and item.strip() for item in self.evidence_refs):
            raise PlanContractError("replan_evidence_invalid")
        _text(self.observed_deviation, "replan_observed_deviation", limit=2000)


@dataclass(frozen=True)
class ReplanDecision:
    allowed: bool
    reason: str
    attempts_used: int
    max_replans: int
    requires_operator: bool = False
    next_plan: PlanContract | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "attempts_used": self.attempts_used,
            "max_replans": self.max_replans,
            "requires_operator": self.requires_operator,
            "next_plan": self.next_plan.to_dict() if self.next_plan else None,
            "execution_authority_granted": False,
        }


def bounded_replan(
    plan: PlanContract,
    trigger: ReplanTrigger,
    *,
    attempts_used: int,
    new_plan: PlanContract | None = None,
    operator_approved: bool = False,
) -> ReplanDecision:
    if (
        isinstance(attempts_used, bool)
        or not isinstance(attempts_used, int)
        or attempts_used < 0
    ):
        raise PlanContractError("replan_attempts_invalid")
    if attempts_used >= plan.max_replans:
        return ReplanDecision(
            allowed=False,
            reason="replan_budget_exhausted",
            attempts_used=attempts_used,
            max_replans=plan.max_replans,
        )
    if trigger.severity == "critical" and not operator_approved:
        return ReplanDecision(
            allowed=False,
            reason="replan_requires_operator_approval",
            attempts_used=attempts_used,
            max_replans=plan.max_replans,
            requires_operator=True,
        )
    if new_plan is None:
        return ReplanDecision(
            allowed=False,
            reason="replan_replacement_plan_required",
            attempts_used=attempts_used,
            max_replans=plan.max_replans,
        )
    if (
        new_plan.workspace_id != plan.workspace_id
        or new_plan.mission_id != plan.mission_id
        or new_plan.objective != plan.objective
    ):
        return ReplanDecision(
            allowed=False,
            reason="replan_identity_mismatch",
            attempts_used=attempts_used,
            max_replans=plan.max_replans,
        )
    next_plan = replace(
        new_plan,
        plan_id=new_plan.plan_id,
        replans_used=attempts_used + 1,
        max_replans=plan.max_replans,
        decision_memory_influence=dict(plan.decision_memory_influence),
    )
    return ReplanDecision(
        allowed=True,
        reason=f"replan_allowed:{trigger.severity}",
        attempts_used=attempts_used,
        max_replans=plan.max_replans,
        requires_operator=False,
        next_plan=next_plan,
    )


def decision_memory_influence(match: Any) -> dict[str, Any]:
    """Turn a DecisionMemory match into an explicit, non-authoritative influence record."""
    sample_count = int(getattr(match, "sample_count", 0) or 0)
    success_rate = getattr(match, "success_rate", None)
    verified_count = int(getattr(match, "verified_count", 0) or 0)
    used = sample_count > 0 and success_rate is not None
    return {
        "used": used,
        "sample_count": sample_count,
        "verified_count": verified_count,
        "success_rate": float(success_rate) if success_rate is not None else None,
        "effect": "prior_success_rate" if used else "unknown",
        "authority": "none",
    }


__all__ = [
    "PLAN_SCHEMA",
    "PlanContract",
    "PlanContractError",
    "PlanForecast",
    "PlanStep",
    "REPLAN_SEVERITIES",
    "ReplanDecision",
    "ReplanTrigger",
    "bounded_replan",
    "decision_memory_influence",
]
