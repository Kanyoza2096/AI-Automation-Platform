"""Decision trace primitives for the Director.

A trace records what the Director considered, what it selected, and why. It
does not grant authority: candidates are advisory unless the existing task
lifecycle approves and executes them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Mapping, Optional, Tuple

DECISION_TRACE_SCHEMA = "kdo.director.decision-trace.v2"


def _parse_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            pass
    return datetime.now().astimezone()


@dataclass(frozen=True)
class DecisionCandidate:
    """A scored alternative considered in one Director decision cycle."""

    candidate_id: str
    kind: str
    capability: Optional[str]
    sector: str
    description: str
    authority: str
    risk: str
    task_status: str
    confidence: float
    impact_score: float
    mission_priority: float
    evidence_quality: float
    evidence_basis: str
    reversibility: float
    blast_radius: int
    base_priority: float
    advisory_score: float
    selection_score: float
    selected: bool = False
    eligible: bool = True
    rejection_reason: Optional[str] = None
    sources: Tuple[str, ...] = ()
    task_id: Optional[str] = None
    target: Optional[str] = None
    calibrated_confidence: float = 0.0
    confidence_calibration_state: str = "uncalibrated"
    advisory_calibrated_confidence: float | None = None
    advisory_calibration_state: str = "uncalibrated"
    advisory_calibration_applied: bool = False
    memory_success_rate: Optional[float] = None
    memory_sample_count: int = 0
    world_confidence: float = 0.0
    goal_alignment: float = 0.0
    goal_ids: Tuple[str, ...] = ()
    utility_score: float = 0.0
    utility_components: Dict[str, float] = field(default_factory=dict)
    utility_rationale: str = ""
    admission: str = "shadow"
    admission_reason: Optional[str] = None
    cost: float = 0.0
    reliability: float = 0.0
    forecast_risk: float = 0.0
    exploration_bonus: float = 0.0
    utility_features: Dict[str, float] = field(default_factory=dict)
    plan_role: Optional[str] = None
    workspace_id: Optional[str] = None
    scope_type: str = "legacy_unclassified"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "kind": self.kind,
            "capability": self.capability,
            "sector": self.sector,
            "description": self.description,
            "authority": self.authority,
            "risk": self.risk,
            "task_status": self.task_status,
            "confidence": round(float(self.confidence), 6),
            "impact_score": round(float(self.impact_score), 6),
            "mission_priority": round(float(self.mission_priority), 6),
            "evidence_quality": round(float(self.evidence_quality), 6),
            "evidence_basis": self.evidence_basis,
            "reversibility": round(float(self.reversibility), 6),
            "blast_radius": int(self.blast_radius),
            "base_priority": round(float(self.base_priority), 6),
            "advisory_score": round(float(self.advisory_score), 6),
            "selection_score": round(float(self.selection_score), 6),
            "selected": bool(self.selected),
            "eligible": bool(self.eligible),
            "rejection_reason": self.rejection_reason,
            "sources": list(self.sources),
            "task_id": self.task_id,
            "target": self.target,
            "calibrated_confidence": round(float(self.calibrated_confidence), 6),
            "confidence_calibration_state": self.confidence_calibration_state,
            "advisory_calibrated_confidence": (
                round(float(self.advisory_calibrated_confidence), 6)
                if self.advisory_calibrated_confidence is not None else None
            ),
            "advisory_calibration_state": self.advisory_calibration_state,
            "advisory_calibration_applied": bool(self.advisory_calibration_applied),
            "memory_success_rate": (
                round(float(self.memory_success_rate), 6)
                if self.memory_success_rate is not None else None
            ),
            "memory_sample_count": int(self.memory_sample_count),
            "world_confidence": round(float(self.world_confidence), 6),
            "goal_alignment": round(float(self.goal_alignment), 6),
            "goal_ids": list(self.goal_ids),
            "utility_score": round(float(self.utility_score), 6),
            "utility_components": {
                key: round(float(value), 6)
                for key, value in sorted(self.utility_components.items())
            },
            "utility_rationale": self.utility_rationale,
            "admission": self.admission,
            "admission_reason": self.admission_reason,
            "cost": round(float(self.cost), 6),
            "reliability": round(float(self.reliability), 6),
            "forecast_risk": round(float(self.forecast_risk), 6),
            "exploration_bonus": round(float(self.exploration_bonus), 6),
            "utility_features": {
                key: round(float(value), 6)
                for key, value in sorted(self.utility_features.items())
            },
            "plan_role": self.plan_role,
            "workspace_id": self.workspace_id,
            "scope_type": self.scope_type,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DecisionCandidate":
        return cls(
            candidate_id=str(raw.get("candidate_id") or "unknown"),
            kind=str(raw.get("kind") or "task"),
            capability=raw.get("capability"),
            sector=str(raw.get("sector") or "unknown"),
            description=str(raw.get("description") or ""),
            authority=str(raw.get("authority") or "suggest"),
            risk=str(raw.get("risk") or "medium"),
            task_status=str(raw.get("task_status") or "planned"),
            confidence=float(raw.get("confidence") or 0.0),
            impact_score=float(raw.get("impact_score") or 0.0),
            mission_priority=float(raw.get("mission_priority") or 0.0),
            evidence_quality=float(raw.get("evidence_quality") or 0.0),
            evidence_basis=str(raw.get("evidence_basis") or "unknown"),
            reversibility=float(raw.get("reversibility") or 0.0),
            blast_radius=int(raw.get("blast_radius") or 1),
            base_priority=float(raw.get("base_priority") or 0.0),
            advisory_score=float(raw.get("advisory_score") or 0.0),
            selection_score=float(raw.get("selection_score") or 0.0),
            selected=bool(raw.get("selected")),
            eligible=bool(raw.get("eligible", True)),
            rejection_reason=raw.get("rejection_reason"),
            sources=tuple(str(item) for item in (raw.get("sources") or [])),
            task_id=raw.get("task_id"),
            target=raw.get("target"),
            calibrated_confidence=float(raw.get("calibrated_confidence") or 0.0),
            confidence_calibration_state=str(raw.get("confidence_calibration_state") or "uncalibrated"),
            advisory_calibrated_confidence=(
                float(raw["advisory_calibrated_confidence"])
                if raw.get("advisory_calibrated_confidence") is not None else None
            ),
            advisory_calibration_state=str(raw.get("advisory_calibration_state") or "uncalibrated"),
            advisory_calibration_applied=bool(raw.get("advisory_calibration_applied")),
            memory_success_rate=(
                float(raw["memory_success_rate"])
                if raw.get("memory_success_rate") is not None else None
            ),
            memory_sample_count=int(raw.get("memory_sample_count") or 0),
            world_confidence=float(raw.get("world_confidence") or 0.0),
            goal_alignment=float(raw.get("goal_alignment") or 0.0),
            goal_ids=tuple(str(item) for item in (raw.get("goal_ids") or [])),
            utility_score=float(raw.get("utility_score") or 0.0),
            utility_components={
                str(key): float(value)
                for key, value in (raw.get("utility_components") or {}).items()
            },
            utility_rationale=str(raw.get("utility_rationale") or ""),
            admission=str(raw.get("admission") or "shadow"),
            admission_reason=raw.get("admission_reason"),
            cost=float(raw.get("cost") or 0.0),
            reliability=float(raw.get("reliability") or 0.0),
            forecast_risk=float(raw.get("forecast_risk") or 0.0),
            exploration_bonus=float(raw.get("exploration_bonus") or 0.0),
            utility_features={
                str(key): float(value)
                for key, value in (raw.get("utility_features") or {}).items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            },
            plan_role=raw.get("plan_role"),
            workspace_id=raw.get("workspace_id"),
            scope_type=str(raw.get("scope_type") or "legacy_unclassified"),
        )


@dataclass(frozen=True)
class DecisionTrace:
    """The explainable record of one Director decision cycle."""

    trace_id: str
    cycle_id: str
    created_at: datetime
    policy_version: str
    mode: str
    candidates: Tuple[DecisionCandidate, ...]
    returned_task_ids: Tuple[str, ...]
    chosen_task_ids: Tuple[str, ...]
    chosen_candidate_ids: Tuple[str, ...]
    no_op_recommended: bool
    human_review_required: bool
    advisory_order_changed: bool
    evidence_summary: Dict[str, Any] = field(default_factory=dict)
    explanation: str = ""
    schema_version: str = DECISION_TRACE_SCHEMA
    authoritative: bool = False
    admitted_task_ids: Tuple[str, ...] = ()
    suppressed_task_ids: Tuple[str, ...] = ()
    authority: Dict[str, Any] = field(default_factory=dict)
    world_model: Dict[str, Any] = field(default_factory=dict)
    calibration: Dict[str, Any] = field(default_factory=dict)
    goal_gaps: Tuple[Dict[str, Any], ...] = ()
    memory_matches: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    utility_model_version: str = ""
    calibration_version: str = ""
    memory_version: str = ""
    scoped_calibration: Dict[str, Any] = field(default_factory=dict)
    forecast: Dict[str, Any] = field(default_factory=dict)
    attribution: Dict[str, Any] = field(default_factory=dict)
    plan_candidates: Tuple[Dict[str, Any], ...] = ()
    chosen_plan: Dict[str, Any] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)
    learned_weights: Dict[str, Any] = field(default_factory=dict)
    exploration: Dict[str, Any] = field(default_factory=dict)
    # Top-level trace ownership remains explicit even when a cycle has no tasks.
    workspace_id: Optional[str] = None
    scope_type: str = "legacy_unclassified"

    @property
    def candidate_count(self) -> int:
        return len(self.candidates)

    @property
    def chosen_count(self) -> int:
        return len(self.chosen_task_ids)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "trace_id": self.trace_id,
            "cycle_id": self.cycle_id,
            "created_at": self.created_at.isoformat(),
            "policy_version": self.policy_version,
            "mode": self.mode,
            "authoritative": bool(self.authoritative),
            "candidate_count": self.candidate_count,
            "chosen_count": self.chosen_count,
            "returned_task_ids": list(self.returned_task_ids),
            "chosen_task_ids": list(self.chosen_task_ids),
            "chosen_candidate_ids": list(self.chosen_candidate_ids),
            "admitted_task_ids": list(self.admitted_task_ids),
            "suppressed_task_ids": list(self.suppressed_task_ids),
            "authority": dict(self.authority),
            "no_op_recommended": bool(self.no_op_recommended),
            "human_review_required": bool(self.human_review_required),
            "advisory_order_changed": bool(self.advisory_order_changed),
            "evidence_summary": dict(self.evidence_summary),
            "world_model": dict(self.world_model),
            "calibration": dict(self.calibration),
            "goal_gaps": list(self.goal_gaps),
            "memory_matches": dict(self.memory_matches),
            "utility_model_version": self.utility_model_version,
            "calibration_version": self.calibration_version,
            "memory_version": self.memory_version,
            "explanation": self.explanation,
            "candidates": [candidate.to_dict() for candidate in self.candidates],
            "scoped_calibration": dict(self.scoped_calibration),
            "forecast": dict(self.forecast),
            "attribution": dict(self.attribution),
            "plan_candidates": [dict(item) for item in self.plan_candidates],
            "chosen_plan": dict(self.chosen_plan),
            "meta": dict(self.meta),
            "learned_weights": dict(self.learned_weights),
            "exploration": dict(self.exploration),
            "workspace_id": self.workspace_id,
            "scope_type": self.scope_type,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DecisionTrace":
        return cls(
            trace_id=str(raw.get("trace_id") or "trace_unknown"),
            cycle_id=str(raw.get("cycle_id") or "cycle_unknown"),
            created_at=_parse_datetime(raw.get("created_at")),
            policy_version=str(raw.get("policy_version") or "unknown"),
            mode=str(raw.get("mode") or "shadow"),
            candidates=tuple(
                DecisionCandidate.from_dict(item)
                for item in (raw.get("candidates") or [])
                if isinstance(item, Mapping)
            ),
            returned_task_ids=tuple(str(item) for item in (raw.get("returned_task_ids") or [])),
            chosen_task_ids=tuple(str(item) for item in (raw.get("chosen_task_ids") or [])),
            chosen_candidate_ids=tuple(str(item) for item in (raw.get("chosen_candidate_ids") or [])),
            no_op_recommended=bool(raw.get("no_op_recommended")),
            human_review_required=bool(raw.get("human_review_required")),
            advisory_order_changed=bool(raw.get("advisory_order_changed")),
            evidence_summary=dict(raw.get("evidence_summary") or {}),
            explanation=str(raw.get("explanation") or ""),
            schema_version=str(raw.get("schema_version") or DECISION_TRACE_SCHEMA),
            authoritative=bool(raw.get("authoritative")),
            admitted_task_ids=tuple(str(item) for item in (raw.get("admitted_task_ids") or [])),
            suppressed_task_ids=tuple(str(item) for item in (raw.get("suppressed_task_ids") or [])),
            authority=dict(raw.get("authority") or {}),
            world_model=dict(raw.get("world_model") or {}),
            calibration=dict(raw.get("calibration") or {}),
            goal_gaps=tuple(
                dict(item) for item in (raw.get("goal_gaps") or [])
                if isinstance(item, Mapping)
            ),
            memory_matches={
                str(key): dict(value)
                for key, value in (raw.get("memory_matches") or {}).items()
                if isinstance(value, Mapping)
            },
            utility_model_version=str(raw.get("utility_model_version") or ""),
            calibration_version=str(raw.get("calibration_version") or ""),
            memory_version=str(raw.get("memory_version") or ""),
            scoped_calibration=dict(raw.get("scoped_calibration") or {}),
            forecast=dict(raw.get("forecast") or {}),
            attribution=dict(raw.get("attribution") or {}),
            plan_candidates=tuple(
                dict(item) for item in (raw.get("plan_candidates") or [])
                if isinstance(item, Mapping)
            ),
            chosen_plan=dict(raw.get("chosen_plan") or {}),
            meta=dict(raw.get("meta") or {}),
            learned_weights=dict(raw.get("learned_weights") or {}),
            exploration=dict(raw.get("exploration") or {}),
            workspace_id=(str(raw.get("workspace_id")).strip() if raw.get("workspace_id") else None),
            scope_type=str(
                raw.get("scope_type")
                or ("workspace" if raw.get("workspace_id") else "legacy_unclassified")
            ),
        )

    def to_summary(self) -> Dict[str, Any]:
        """Bounded trace summary suitable for status/event payloads."""
        advisory_ranked = sorted(
            self.candidates,
            key=lambda candidate: (-candidate.utility_score, -candidate.advisory_score, candidate.candidate_id),
        )
        return {
            "schema_version": self.schema_version,
            "trace_id": self.trace_id,
            "cycle_id": self.cycle_id,
            "created_at": self.created_at.isoformat(),
            "policy_version": self.policy_version,
            "mode": self.mode,
            "authoritative": bool(self.authoritative),
            "authority": dict(self.authority),
            "candidate_count": self.candidate_count,
            "chosen_count": self.chosen_count,
            "returned_task_count": len(self.returned_task_ids),
            "admitted_task_count": len(self.admitted_task_ids),
            "suppressed_task_count": len(self.suppressed_task_ids),
            "no_op_recommended": bool(self.no_op_recommended),
            "human_review_required": bool(self.human_review_required),
            "advisory_order_changed": bool(self.advisory_order_changed),
            "evidence_summary": dict(self.evidence_summary),
            "world_model": {
                key: self.world_model.get(key)
                for key in (
                    "global_status", "confidence", "uncertainty",
                    "entity_count", "operational_entity_count",
                    "non_blocking_entity_count", "sector_count", "conflicts",
                    "stale_entities", "unknown_entities",
                    "non_blocking_entities", "non_blocking_unknown_entities",
                    "non_blocking_stale_entities", "diagnostic_metric_sample_count",
                )
                if key in self.world_model
            },
            "calibration": dict(self.calibration),
            "goal_gap_count": len(self.goal_gaps),
            "goal_gaps": [dict(item) for item in self.goal_gaps[:8]],
            "memory_match_count": len(self.memory_matches),
            "utility_model_version": self.utility_model_version,
            "calibration_version": self.calibration_version,
            "memory_version": self.memory_version,
            "explanation": self.explanation,
            "scoped_calibration": dict(self.scoped_calibration),
            "forecast": dict(self.forecast),
            "attribution": dict(self.attribution),
            "plan_candidates": [dict(item) for item in self.plan_candidates[:6]],
            "chosen_plan": dict(self.chosen_plan),
            "meta": dict(self.meta),
            "learned_weights": dict(self.learned_weights),
            "exploration": dict(self.exploration),
            "top_candidates": [
                {
                    "candidate_id": candidate.candidate_id,
                    "kind": candidate.kind,
                    "capability": candidate.capability,
                    "utility_score": round(float(candidate.utility_score), 3),
                    "advisory_score": round(float(candidate.advisory_score), 3),
                    "selection_score": round(float(candidate.selection_score), 3),
                    "admission": candidate.admission,
                    "selected": bool(candidate.selected),
                    "reliability": round(float(candidate.reliability), 3),
                    "forecast_risk": round(float(candidate.forecast_risk), 3),
                    "exploration_bonus": round(float(candidate.exploration_bonus), 3),
                    "plan_role": candidate.plan_role,
                }
                for candidate in advisory_ranked[:8]
            ],
        }


__all__ = [
    "DECISION_TRACE_SCHEMA",
    "DecisionCandidate",
    "DecisionTrace",
]
