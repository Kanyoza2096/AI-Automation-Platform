"""Director cognition engine.

This is the control-plane coordinator. It builds a world model, detects
measurable goal gaps, retrieves decision memory, calibrates confidence and
scores candidates with an explicit utility model. It then emits a trace and
decides whether the utility ranking is advisory (shadow) or authoritative.

The engine never executes capabilities. Authority remains with the Director
task lifecycle, the proposal boundary and the Action Kernel.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from ..models import Authority, Observation, Risk, Status, Task
from .advisory_calibration import AdvisoryCalibrationSeries
from .authority import AUTHORITY_VERSION, AuthorityDecision, AuthorityGovernor
from .calibration import (
    CALIBRATION_VERSION,
    CalibrationReport,
    ConfidenceCalibrator,
    ScopedConfidenceCalibrator,
)
from .causality import AttributionReport, OutcomeAttributor
from .forecast import ForecastModel, ForecastReport
from .goals import GoalGap, GoalGapDetector
from .learning import UtilityWeightLearner
from .meta import DecisionQualityReport, ExplorationPolicy, MetaCognition
from .planning import PlanEvaluator, PlanReport
from .memory import MEMORY_VERSION, DecisionMemory, MemoryMatch, OutcomeRecord
from .trace import DecisionCandidate, DecisionTrace
from .utility import (
    UTILITY_MODEL_VERSION,
    UtilityInput,
    UtilityModel,
    reversibility_for_risk,
)
from .world_model import WorldModel, build_world_model

COGNITION_POLICY_VERSION = "director-cognition-v2.0"
_COGNITION_MODES = {"off", "shadow", "enforce", "adaptive"}
COGNITION_MODES = frozenset(_COGNITION_MODES)
_RISK_PENALTY = {
    Risk.LOW: 0.0,
    Risk.MEDIUM: 5.0,
    Risk.HIGH: 12.0,
    Risk.CRITICAL: 25.0,
}
_INELIGIBLE_STATUSES = {
    # Pending operator approval is a governance boundary, not a utility signal.
    # Cognition must neither admit nor suppress a task awaiting explicit approval.
    Status.APPROVAL: "awaiting_explicit_approval",
    Status.SKIPPED: "skipped_by_learning_policy",
    Status.BLOCKED: "blocked_by_dependency",
    Status.CANCELLED: "cancelled",
    Status.FAILED: "failed_terminal",
    Status.INEFFECTIVE: "ineffective_terminal",
    Status.COMPLETED: "already_terminal",
    Status.VERIFIED: "already_terminal",
}


def _enum_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, float(value)))


@dataclass(frozen=True)
class CognitionCycle:
    trace: DecisionTrace
    world_model: WorldModel
    calibration: CalibrationReport
    goal_gaps: Tuple[GoalGap, ...]
    memory_matches: Dict[str, Dict[str, Any]]
    mode: str
    authoritative: bool
    admitted_task_ids: Tuple[str, ...]
    suppressed_task_ids: Tuple[str, ...]
    authority: Optional[AuthorityDecision] = None
    forecast: Optional[ForecastReport] = None
    attribution: Optional[AttributionReport] = None
    plan: Optional[PlanReport] = None
    meta: Optional[DecisionQualityReport] = None
    scoped_calibration: Dict[str, Any] = field(default_factory=dict)
    advisory_calibration: Dict[str, Any] = field(default_factory=dict)
    learned_weights: Dict[str, Any] = field(default_factory=dict)
    exploration: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trace": self.trace.to_dict(),
            "world_model": self.world_model.to_dict(),
            "calibration": self.calibration.to_dict(),
            "goal_gaps": [gap.to_dict() for gap in self.goal_gaps],
            "memory_matches": dict(self.memory_matches),
            "mode": self.mode,
            "authoritative": bool(self.authoritative),
            "admitted_task_ids": list(self.admitted_task_ids),
            "suppressed_task_ids": list(self.suppressed_task_ids),
            "authority": self.authority.to_dict() if self.authority else {},
            "forecast": self.forecast.to_dict() if self.forecast else {},
            "attribution": self.attribution.to_dict() if self.attribution else {},
            "plan": self.plan.to_dict() if self.plan else {},
            "meta": self.meta.to_dict() if self.meta else {},
            "scoped_calibration": dict(self.scoped_calibration),
            "advisory_calibration": dict(self.advisory_calibration),
            "learned_weights": dict(self.learned_weights),
            "exploration": dict(self.exploration),
        }

    def to_summary(self) -> Dict[str, Any]:
        return {
            "trace": self.trace.to_summary(),
            "world_model": self.world_model.to_dict(),
            "calibration": self.calibration.to_dict(),
            "goal_gap_count": len(self.goal_gaps),
            "goal_gaps": [gap.to_dict() for gap in self.goal_gaps[:8]],
            "memory_match_count": len(self.memory_matches),
            "mode": self.mode,
            "authoritative": bool(self.authoritative),
            "admitted_task_ids": list(self.admitted_task_ids),
            "suppressed_task_ids": list(self.suppressed_task_ids),
            "authority": self.authority.to_dict() if self.authority else {},
            "forecast": self.forecast.to_dict() if self.forecast else {},
            "attribution": self.attribution.to_dict() if self.attribution else {},
            "plan": self.plan.to_dict() if self.plan else {},
            "meta": self.meta.to_dict() if self.meta else {},
            "scoped_calibration": dict(self.scoped_calibration),
            "advisory_calibration": dict(self.advisory_calibration),
            "learned_weights": dict(self.learned_weights),
            "exploration": dict(self.exploration),
        }


class DirectorCognitionEngine:
    def __init__(
        self,
        topology: Any = None,
        *,
        workspace_id: Optional[str] = None,
        memory: Optional[DecisionMemory] = None,
        calibrator: Optional[ConfidenceCalibrator] = None,
        utility_model: Optional[UtilityModel] = None,
        goal_detector: Optional[GoalGapDetector] = None,
        mode: Optional[str] = None,
        max_actions_per_cycle: int = 12,
    ) -> None:
        self.topology = topology
        self.workspace_id = str(workspace_id or "").strip() or None
        if self.workspace_id and self.workspace_id.lower() in {"platform", "unbound", "legacy_unclassified"}:
            raise ValueError("workspace cognition requires a concrete workspace_id")
        self.scope_type = "workspace" if self.workspace_id else "platform"
        self.memory = memory or DecisionMemory()
        self.calibrator = calibrator or ConfidenceCalibrator()
        self.scoped_calibrator = ScopedConfidenceCalibrator(self.calibrator)
        # Advisory series: graded labels only, never written to the verified
        # calibrator above. It annotates and tie-breaks candidates; it grants no
        # execution or publish authority.
        self.advisory_calibration = AdvisoryCalibrationSeries()
        self.utility_model = utility_model or UtilityModel()
        self.weight_learner = UtilityWeightLearner(self.utility_model.weights)
        self.authority_governor = AuthorityGovernor()
        self.goal_detector = goal_detector or GoalGapDetector()
        self.attributor = OutcomeAttributor()
        self.forecaster = ForecastModel()
        self.exploration_policy = ExplorationPolicy()
        self.plan_evaluator = PlanEvaluator()
        self.meta_cognition = MetaCognition()
        self.max_actions_per_cycle = max(1, int(max_actions_per_cycle))
        self.mode = self._normalize_mode(mode or os.getenv("KDO_DIRECTOR_CONTROL_PLANE_MODE", "shadow"))
        self.last_cycle: Optional[CognitionCycle] = None
        self.last_pending_records: Tuple[OutcomeRecord, ...] = ()
        self.last_forecast: Optional[ForecastReport] = None
        self.last_attribution: Optional[AttributionReport] = None
        self.last_plan: Optional[PlanReport] = None
        self.last_meta: Optional[DecisionQualityReport] = None
        self._calibrated_task_ids: set = set()

    @staticmethod
    def _normalize_mode(mode: str) -> str:
        normalized = str(mode or "shadow").strip().lower()
        return normalized if normalized in _COGNITION_MODES else "shadow"

    def set_mode(self, mode: str) -> str:
        self.mode = self._normalize_mode(mode)
        self.authority_governor.reset()
        return self.mode

    def restore_authority_state(self, trace: Optional[DecisionTrace]) -> Dict[str, Any]:
        """Restore prior decision-quality evidence and promotion hysteresis."""
        if trace is None:
            return {"restored": False, "promotion_streak": 0, "prior_decision_confidence": None}
        authority = getattr(trace, "authority", {}) or {}
        streak = (
            self.authority_governor.restore(authority)
            if isinstance(authority, Mapping) else 0
        )
        meta_payload = getattr(trace, "meta", {}) or {}
        if isinstance(meta_payload, Mapping) and meta_payload:
            try:
                self.last_meta = DecisionQualityReport.from_dict(meta_payload)
            except (TypeError, ValueError):
                self.last_meta = None
        return {
            "restored": bool(authority),
            "promotion_streak": streak,
            "prior_decision_confidence": (
                float(self.last_meta.decision_confidence)
                if self.last_meta is not None else None
            ),
        }

    def build_world_model(
        self,
        observations: Mapping[str, Observation],
        health: Mapping[str, Any],
        now: Optional[datetime] = None,
    ) -> WorldModel:
        return build_world_model(observations, health, self.topology, now=now)

    def observe_forecast(
        self,
        world_model: WorldModel,
        health: Mapping[str, Any],
        now: Optional[datetime] = None,
    ) -> ForecastReport:
        self.forecaster.observe(world_model, health, now=now)
        report = self.forecaster.forecast(horizon=3)
        self.last_forecast = report
        return report

    def detect_goal_gaps(
        self,
        goals: Any,
        world_model: WorldModel,
        *,
        forecast_model: Optional[ForecastModel] = None,
        forecast_horizon: int = 3,
    ) -> Tuple[GoalGap, ...]:
        return self.goal_detector.detect(
            goals or {},
            world_model,
            forecast_model=forecast_model or self.forecaster,
            forecast_horizon=forecast_horizon,
        )

    def build_trace(
        self,
        *,
        tasks: Sequence[Task],
        observations: Mapping[str, Observation],
        health: Mapping[str, Any],
        engine_signals: Any = None,
        base_priority_fn: Optional[Callable[[Task], float]] = None,
        target_resolver: Optional[Callable[[Task], Optional[str]]] = None,
        goals: Any = None,
        world_model: Optional[WorldModel] = None,
        goal_gaps: Optional[Sequence[GoalGap]] = None,
        task_universe: Optional[Mapping[str, Task]] = None,
        forecast: Optional[ForecastReport] = None,
        now: Optional[datetime] = None,
    ) -> DecisionTrace:
        return self.build_cycle(
            tasks=tasks,
            observations=observations,
            health=health,
            engine_signals=engine_signals,
            base_priority_fn=base_priority_fn,
            target_resolver=target_resolver,
            goals=goals,
            world_model=world_model,
            goal_gaps=goal_gaps,
            task_universe=task_universe,
            forecast=forecast,
            now=now,
        ).trace

    def build_cycle(
        self,
        *,
        tasks: Sequence[Task],
        observations: Mapping[str, Observation],
        health: Mapping[str, Any],
        engine_signals: Any = None,
        base_priority_fn: Optional[Callable[[Task], float]] = None,
        target_resolver: Optional[Callable[[Task], Optional[str]]] = None,
        goals: Any = None,
        world_model: Optional[WorldModel] = None,
        goal_gaps: Optional[Sequence[GoalGap]] = None,
        task_universe: Optional[Mapping[str, Task]] = None,
        forecast: Optional[ForecastReport] = None,
        now: Optional[datetime] = None,
        advance_authority_hysteresis: bool = True,
        record_runtime_state: bool = True,
    ) -> CognitionCycle:
        def matches_engine_scope(item) -> bool:
            item_scope = str(getattr(item, "scope_type", "") or "")
            item_workspace = str(getattr(item, "workspace_id", "") or "").strip() or None
            return item_scope == self.scope_type and item_workspace == self.workspace_id

        out_of_scope_tasks = [task for task in tasks if not matches_engine_scope(task)]
        out_of_scope_observations = [
            observation for observation in (observations or {}).values()
            if not matches_engine_scope(observation)
        ]
        out_of_scope_universe = [
            task for task in (task_universe or {}).values()
            if not matches_engine_scope(task)
        ]
        if out_of_scope_tasks or out_of_scope_observations or out_of_scope_universe:
            if self.scope_type == "platform" and any(
                getattr(item, "workspace_id", None)
                for item in (
                    out_of_scope_tasks + out_of_scope_observations + out_of_scope_universe
                )
            ):
                raise ValueError(
                    "workspace cognition requires an isolated workspace engine"
                )
            raise ValueError(
                f"Director cognition engine scope mismatch: expected {self.scope_type}"
                + (f" workspace {self.workspace_id}" if self.workspace_id else "")
            )
        current = now or datetime.now(timezone.utc)
        world = world_model or self.build_world_model(observations, health, now=current)
        if forecast is None:
            if record_runtime_state:
                forecast = self.observe_forecast(world, health, now=current)
            else:
                forecast = self.forecaster.forecast(horizon=3)
        elif record_runtime_state:
            self.last_forecast = forecast
        gaps = tuple(goal_gaps) if goal_gaps is not None else self.detect_goal_gaps(
            goals, world, forecast_model=self.forecaster,
        )
        calibration = self.calibrator.evaluate()
        scoped_calibration = self.scoped_calibrator.summary()
        advisory_calibration = self.advisory_calibration.summary()
        attribution = self.attributor.analyze(self.memory.records)
        if record_runtime_state:
            self.last_attribution = attribution
        learned_weights = self.weight_learner.snapshot()
        cycle_utility_model = UtilityModel(self.weight_learner.weights())
        authority = self.authority_governor.decide(
            self.mode,
            calibration,
            prior_meta=self.last_meta,
            forecast=forecast,
            advance_hysteresis=advance_authority_hysteresis,
        )
        authoritative = authority.authoritative
        priority_fn = base_priority_fn or self._default_priority
        gap_map = {gap.goal_id: gap for gap in gaps}
        task_map = dict(task_universe or {})
        for task in tasks:
            task_map[str(task.id)] = task

        task_candidates: list[DecisionCandidate] = []
        memory_matches: Dict[str, Dict[str, Any]] = {}
        for task in tasks:
            candidate, match = self._candidate_for_task(
                task,
                world=world,
                gap_map=gap_map,
                priority_fn=priority_fn,
                target_resolver=target_resolver,
                authoritative=authoritative,
                utility_model=cycle_utility_model,
                attribution=attribution,
                forecast=forecast,
            )
            task_candidates.append(candidate)
            if candidate.task_id:
                memory_matches[candidate.task_id] = match.to_dict()

        evidence_state = self._evidence_state(world)
        eligible = [candidate for candidate in task_candidates if candidate.eligible]
        if authoritative:
            actionable = [candidate for candidate in eligible if candidate.admission == "admitted"]
            suppressed = [candidate for candidate in eligible if candidate.admission == "rejected"]
            actionable.sort(key=self._rank_sort_key)
            plan_report = self.plan_evaluator.build(
                task_candidates,
                task_map,
                root_candidates=actionable,
                max_actions=self.max_actions_per_cycle,
            )
            promoted = set(plan_report.promoted_task_ids)
            blocked = set(plan_report.blocked_task_ids)
            capacity = set(plan_report.capacity_suppressed_ids)
            updated_candidates: list[DecisionCandidate] = []
            for candidate in task_candidates:
                if candidate.task_id in promoted:
                    candidate = replace(
                        candidate,
                        admission="admitted",
                        admission_reason="dependency_prerequisite",
                        plan_role="prerequisite",
                    )
                elif candidate.task_id in blocked:
                    candidate = replace(
                        candidate,
                        admission="rejected",
                        admission_reason="plan_infeasible",
                        plan_role="root",
                    )
                elif candidate.task_id in capacity:
                    candidate = replace(
                        candidate,
                        admission="rejected",
                        admission_reason="capacity_exceeded",
                        plan_role="root",
                    )
                elif candidate.task_id in plan_report.chosen_task_ids:
                    candidate = replace(candidate, plan_role="root")
                updated_candidates.append(candidate)
            task_candidates = updated_candidates
            eligible = [candidate for candidate in task_candidates if candidate.eligible]
            actionable = [candidate for candidate in eligible if candidate.admission == "admitted"]
            suppressed = [candidate for candidate in eligible if candidate.admission == "rejected"]
            actionable.sort(key=self._rank_sort_key)
            chosen_ids = list(plan_report.chosen_task_ids)
            if not chosen_ids:
                chosen_ids = self._chosen_candidate_ids(actionable, evidence_state)
        else:
            actionable = list(eligible)
            suppressed = []
            plan_report = self.plan_evaluator.build(
                task_candidates,
                task_map,
                root_candidates=eligible,
                max_actions=self.max_actions_per_cycle,
            )
            chosen_ids = self._chosen_candidate_ids(actionable, evidence_state)
        suppressed_ids = [candidate.candidate_id for candidate in suppressed]

        alternatives = self._alternatives(evidence_state, actionable)
        all_candidates = [*task_candidates, *alternatives]
        chosen_set = set(chosen_ids)
        all_candidates = [
            replace(candidate, selected=candidate.candidate_id in chosen_set)
            for candidate in all_candidates
        ]
        selected_tasks = [
            candidate for candidate in all_candidates
            if candidate.candidate_id in chosen_set and candidate.kind == "task"
        ]
        if authoritative:
            chosen_order = {
                candidate_id: index for index, candidate_id in enumerate(chosen_ids)
            }
            selected_tasks.sort(
                key=lambda candidate: (
                    chosen_order.get(candidate.candidate_id, 10 ** 9),
                    candidate.candidate_id,
                )
            )
        else:
            selected_tasks.sort(
                key=self._rank_sort_key
            )

        advisory_ranked = sorted(
            actionable,
            key=lambda candidate: (-candidate.advisory_score, candidate.candidate_id),
        )
        legacy_order = [candidate.candidate_id for candidate in actionable]
        advisory_order = [candidate.candidate_id for candidate in advisory_ranked]
        advisory_order_changed = bool(advisory_order and advisory_order != legacy_order)
        human_review_required = any(
            candidate.authority in {Authority.SUGGEST.value, Authority.ALERT.value}
            or candidate.risk == Risk.CRITICAL.value
            or candidate.task_status == Status.APPROVAL.value
            for candidate in actionable
        )
        no_op_recommended = not actionable and "no_op" in chosen_ids
        mode_label = "authoritative_utility" if authoritative else "trace_only_legacy_priority"
        exploration = {
            "total_bonus": round(sum(
                float(candidate.exploration_bonus) for candidate in task_candidates
            ), 6),
            "boosted_candidates": [
                {
                    "candidate_id": candidate.candidate_id,
                    "bonus": round(float(candidate.exploration_bonus), 6),
                }
                for candidate in task_candidates
                if candidate.exploration_bonus > 0
            ],
        }
        meta = self.meta_cognition.evaluate(
            plan_report,
            calibration_readiness=calibration.readiness,
            forecast_risk=forecast.health_risk,
            exploration_bonus=exploration["total_bonus"],
        )
        if record_runtime_state:
            self.last_plan = plan_report
            self.last_meta = meta

        trace = DecisionTrace(
            trace_id="trace_" + uuid.uuid4().hex[:16],
            cycle_id=self._cycle_id(tasks, observations, health),
            created_at=current,
            policy_version=COGNITION_POLICY_VERSION,
            mode=mode_label,
            candidates=tuple(all_candidates),
            returned_task_ids=tuple(str(task.id) for task in tasks),
            chosen_task_ids=tuple(
                candidate.task_id for candidate in selected_tasks
                if candidate.task_id is not None
            ),
            chosen_candidate_ids=tuple(chosen_ids),
            no_op_recommended=no_op_recommended,
            human_review_required=human_review_required,
            advisory_order_changed=advisory_order_changed,
            evidence_summary=self._evidence_summary(world, engine_signals, evidence_state),
            explanation=self._explain(actionable, advisory_ranked, chosen_ids, evidence_state, authoritative),
            authoritative=authoritative,
            admitted_task_ids=tuple(
                candidate.task_id for candidate in actionable if candidate.task_id is not None
            ),
            suppressed_task_ids=tuple(suppressed_ids),
            authority=authority.to_dict(),
            world_model=world.to_dict(),
            calibration=calibration.to_dict(),
            goal_gaps=tuple(gap.to_dict() for gap in gaps),
            memory_matches=memory_matches,
            utility_model_version=UTILITY_MODEL_VERSION,
            calibration_version=CALIBRATION_VERSION,
            memory_version=MEMORY_VERSION,
            scoped_calibration=scoped_calibration,
            forecast=forecast.to_dict(),
            attribution=attribution.to_dict(),
            plan_candidates=tuple(plan.to_dict() for plan in plan_report.plans),
            chosen_plan=plan_report.chosen_plan.to_dict() if plan_report.chosen_plan else {},
            meta=meta.to_dict(),
            learned_weights=learned_weights.to_dict(),
            exploration=exploration,
            workspace_id=self.workspace_id,
            scope_type=self.scope_type,
        )
        if record_runtime_state:
            self.last_pending_records = self.memory.record_trace(
                trace, scope_type=self.scope_type, workspace_id=self.workspace_id,
            )
        cycle = CognitionCycle(
            trace=trace,
            world_model=world,
            calibration=calibration,
            goal_gaps=gaps,
            memory_matches=memory_matches,
            mode=self.mode,
            authoritative=authoritative,
            admitted_task_ids=trace.admitted_task_ids,
            suppressed_task_ids=trace.suppressed_task_ids,
            authority=authority,
            forecast=forecast,
            attribution=attribution,
            plan=plan_report,
            meta=meta,
            scoped_calibration=scoped_calibration,
            advisory_calibration=advisory_calibration,
            learned_weights=learned_weights.to_dict(),
            exploration=exploration,
        )
        if record_runtime_state:
            self.last_cycle = cycle
        return cycle

    def _candidate_for_task(
        self,
        task: Task,
        *,
        world: WorldModel,
        gap_map: Mapping[str, GoalGap],
        priority_fn: Callable[[Task], float],
        target_resolver: Optional[Callable[[Task], Optional[str]]],
        authoritative: bool,
        utility_model: UtilityModel,
        attribution: AttributionReport,
        forecast: ForecastReport,
    ) -> Tuple[DecisionCandidate, MemoryMatch]:
        sources = tuple(str(source) for source in (getattr(task, "sources", None) or []))
        evidence_quality, evidence_basis = world.evidence_quality_for_sources(sources)
        risk = getattr(task, "risk", Risk.MEDIUM)
        authority = getattr(task, "authority", Authority.SUGGEST)
        status = getattr(task, "status", Status.PLANNED)
        capability = str(getattr(task, "capability", "") or "")
        sector = _enum_value(getattr(task, "sector", "unknown"))
        risk_value = _enum_value(risk)
        target = None
        if target_resolver is not None:
            try:
                target = target_resolver(task)
            except Exception:
                target = None
        blast_radius = world.blast_radius_for(target, self.topology)
        reversibility = reversibility_for_risk(risk_value)
        base_priority = float(priority_fn(task))
        raw_confidence = float(getattr(task, "confidence", 0.0) or 0.0)
        calibrated = self.scoped_calibrator.calibrate(
            raw_confidence,
            capability=capability,
            sector=sector,
            risk=risk_value,
        )
        # Advisory calibration is consulted separately and never replaces the
        # verified value above. It only annotates and tie-breaks candidates.
        advisory = self.advisory_calibration.calibrate(
            raw_confidence,
            capability=capability,
            sector=sector,
            risk=risk_value,
        )
        goal_ids = self._goal_ids_for_task(task)
        match = self.memory.retrieve(
            capability=capability,
            sector=sector,
            target=target,
            goal_ids=goal_ids,
        )
        goal_alignment = self._goal_alignment(task, goal_ids, gap_map)
        reliability = attribution.capability_reliability(capability)
        forecast_risk = self._forecast_risk(forecast, sector)
        exploration = self.exploration_policy.bonus(capability, risk_value, match)
        features = self._utility_features(
            impact_score=float(getattr(task, "impact_score", 50.0) or 0.0),
            mission_priority=float(getattr(task, "mission_priority", 50.0) or 0.0),
            confidence=calibrated.value,
            evidence_quality=evidence_quality,
            reversibility=reversibility,
            memory_success_rate=match.success_rate,
            memory_sample_count=match.sample_count,
            goal_alignment=goal_alignment,
            reliability=reliability,
            risk=risk_value,
            blast_radius=blast_radius,
            world_confidence=world.confidence,
            forecast_risk=forecast_risk,
        )
        utility = utility_model.score(
            UtilityInput(
                impact_score=float(getattr(task, "impact_score", 50.0) or 0.0),
                mission_priority=float(getattr(task, "mission_priority", 50.0) or 0.0),
                calibrated_confidence=calibrated.value,
                evidence_quality=evidence_quality,
                reversibility=reversibility,
                memory_success_rate=match.success_rate,
                memory_sample_count=match.sample_count,
                goal_alignment=goal_alignment,
                risk=risk_value,
                blast_radius=blast_radius,
                world_confidence=world.confidence,
                reliability=reliability,
                forecast_risk=forecast_risk,
                exploration_bonus=exploration.bonus,
            ),
            authoritative=authoritative,
        )
        eligible, rejection_reason = self._eligibility(status)
        advisory_score = self._advisory_score(task, evidence_quality, reversibility, blast_radius)
        selection_score = utility.score if authoritative else base_priority
        return DecisionCandidate(
            candidate_id=str(task.id),
            kind="task",
            capability=capability or None,
            sector=sector,
            description=str(getattr(task, "description", "") or ""),
            authority=_enum_value(authority),
            risk=risk_value,
            task_status=_enum_value(status),
            confidence=raw_confidence,
            impact_score=float(getattr(task, "impact_score", 50.0) or 0.0),
            mission_priority=float(getattr(task, "mission_priority", 50.0) or 0.0),
            evidence_quality=evidence_quality,
            evidence_basis=evidence_basis,
            reversibility=reversibility,
            blast_radius=blast_radius,
            base_priority=base_priority,
            advisory_score=advisory_score,
            selection_score=selection_score,
            eligible=eligible,
            rejection_reason=rejection_reason,
            sources=sources,
            task_id=str(task.id),
            target=target,
            calibrated_confidence=calibrated.value,
            confidence_calibration_state=calibrated.state,
            advisory_calibrated_confidence=(advisory.value if advisory.applied else None),
            advisory_calibration_state=advisory.state,
            advisory_calibration_applied=advisory.applied,
            memory_success_rate=match.success_rate,
            memory_sample_count=match.sample_count,
            world_confidence=world.confidence,
            goal_alignment=goal_alignment,
            goal_ids=goal_ids,
            utility_score=utility.score,
            utility_components=utility.components,
            utility_rationale=utility.rationale,
            admission=utility.admission,
            admission_reason=utility.admission_reason,
            reliability=reliability,
            forecast_risk=forecast_risk,
            exploration_bonus=exploration.bonus,
            utility_features=features,
            workspace_id=(str(task.workspace_id).strip() if getattr(task, "workspace_id", None) else None),
            scope_type=(
                "workspace" if getattr(task, "workspace_id", None)
                else str(getattr(task, "scope_type", "platform") or "legacy_unclassified")
            ),
        ), match

    @staticmethod
    def _forecast_risk(forecast: ForecastReport, sector: str) -> float:
        risk = forecast.sector_risk.get(str(sector))
        if risk is None:
            risk = forecast.health_risk * 0.5
        return max(0.0, min(1.0, float(risk)))

    @staticmethod
    def _utility_features(
        *,
        impact_score: float,
        mission_priority: float,
        confidence: float,
        evidence_quality: float,
        reversibility: float,
        memory_success_rate: Optional[float],
        memory_sample_count: int,
        goal_alignment: float,
        reliability: float,
        risk: str,
        blast_radius: int,
        world_confidence: float,
        forecast_risk: float,
    ) -> Dict[str, float]:
        memory = 0.5
        if memory_success_rate is not None and memory_sample_count > 0:
            memory_confidence = min(1.0, float(memory_sample_count) / 10.0)
            memory = 0.5 + (float(memory_success_rate) - 0.5) * memory_confidence
        return {
            "impact": _clamp(impact_score / 100.0, 0.0, 1.0),
            "mission": _clamp(mission_priority / 100.0, 0.0, 1.0),
            "confidence": _clamp(confidence, 0.0, 1.0),
            "evidence": _clamp(evidence_quality, 0.0, 1.0),
            "reversibility": _clamp(reversibility, 0.0, 1.0),
            "memory": _clamp(memory, 0.0, 1.0),
            "goal_alignment": _clamp(goal_alignment, 0.0, 1.0),
            "reliability": _clamp(reliability, 0.0, 1.0),
            "risk": {"low": 0.0, "medium": 0.33, "high": 0.66, "critical": 1.0}.get(
                str(risk or "").lower(), 0.33,
            ),
            "blast_radius": _clamp(max(0, int(blast_radius) - 1) / 10.0, 0.0, 1.0),
            "uncertainty": _clamp(
                max(1.0 - evidence_quality, 1.0 - world_confidence), 0.0, 1.0,
            ),
            "cost": 0.0,
            "forecast_risk": _clamp(forecast_risk, 0.0, 1.0),
        }

    @staticmethod
    def _eligibility(status: Status) -> Tuple[bool, Optional[str]]:
        reason = _INELIGIBLE_STATUSES.get(status)
        if reason is not None:
            return False, reason
        return True, None

    @staticmethod
    def _goal_ids_for_task(task: Task) -> Tuple[str, ...]:
        goal_ids = {str(item) for item in (getattr(task, "goal_ids", None) or [])}
        for source in getattr(task, "sources", None) or []:
            text = str(source)
            if text.startswith("goal_gap:"):
                goal_ids.add(text.split(":", 1)[1])
        return tuple(sorted(goal_ids))

    @staticmethod
    def _goal_alignment(
        task: Task,
        goal_ids: Sequence[str],
        gap_map: Mapping[str, GoalGap],
    ) -> float:
        alignment = 0.0
        for goal_id in goal_ids:
            gap = gap_map.get(goal_id)
            if gap is not None:
                alignment = max(alignment, gap.severity * (gap.priority / 100.0))
        if alignment == 0.0:
            capability = str(getattr(task, "capability", "") or "")
            for gap in gap_map.values():
                if gap.capability == capability:
                    alignment = max(alignment, gap.severity * (gap.priority / 100.0) * 0.75)
        return min(1.0, alignment)

    @staticmethod
    def _advisory_score(
        task: Task,
        evidence_quality: float,
        reversibility: float,
        blast_radius: int,
    ) -> float:
        impact = _clamp(getattr(task, "impact_score", 50.0) or 0.0)
        mission = _clamp(getattr(task, "mission_priority", 50.0) or 0.0)
        confidence = _clamp(float(getattr(task, "confidence", 0.0) or 0.0) * 100.0)
        base = (
            0.30 * impact
            + 0.20 * mission
            + 0.20 * confidence
            + 0.15 * (evidence_quality * 100.0)
            + 0.15 * (reversibility * 100.0)
        )
        risk = getattr(task, "risk", Risk.MEDIUM)
        risk_penalty = _RISK_PENALTY.get(risk, 5.0)
        blast_penalty = min(20.0, max(0, int(blast_radius) - 1) * 2.0)
        return _clamp(base - risk_penalty - blast_penalty)

    @staticmethod
    def _evidence_state(world: WorldModel) -> str:
        if not any(
            entity.readiness_scope == "required"
            for entity in world.entities.values()
        ):
            return "unknown"
        if world.conflicts or world.stale_entities or world.unknown_entities:
            return "partial"
        return "present"

    @staticmethod
    def _evidence_summary(
        world: WorldModel,
        engine_signals: Any,
        evidence_state: str,
    ) -> Dict[str, Any]:
        accepted, rejected = _signal_counts(engine_signals)
        operational_entities = [
            entity for entity in world.entities.values()
            if entity.readiness_scope == "required"
        ]
        return {
            "observation_count": len(operational_entities),
            "non_blocking_observer_count": len(world.non_blocking_entities),
            "non_blocking_unknown_observers": len(world.non_blocking_unknown_entities),
            "fresh_observers": sum(
                1 for entity in operational_entities if entity.freshness == "fresh"
            ),
            "stale_observers": len(world.stale_entities),
            "unknown_observers": len(world.unknown_entities),
            "conflicting_sectors": list(world.conflicts),
            "engine_signals_accepted": accepted,
            "engine_signals_rejected": rejected,
            "evidence_state": evidence_state,
            "health_score": world.health_score,
            "health_status": world.global_status,
            "world_confidence": round(float(world.confidence), 6),
        }

    @staticmethod
    def _alternatives(evidence_state: str, actionable: Sequence[DecisionCandidate]) -> list[DecisionCandidate]:
        alternatives = [
            DecisionCandidate(
                candidate_id="no_op",
                kind="no_op",
                capability=None,
                sector="self",
                description="Take no action this cycle",
                authority=Authority.AUTO.value,
                risk=Risk.LOW.value,
                task_status="control",
                confidence=1.0,
                impact_score=0.0,
                mission_priority=0.0,
                evidence_quality=1.0,
                evidence_basis="policy_control",
                reversibility=1.0,
                blast_radius=0,
                base_priority=0.0,
                advisory_score=0.0,
                selection_score=0.0,
                eligible=True,
                admission="admitted",
            )
        ]
        if evidence_state != "present":
            alternatives.append(DecisionCandidate(
                candidate_id="collect_evidence",
                kind="evidence",
                capability="collect_evidence",
                sector="self",
                description="Collect fresh evidence before acting",
                authority=Authority.AUTO.value,
                risk=Risk.LOW.value,
                task_status="control",
                confidence=1.0,
                impact_score=40.0,
                mission_priority=30.0,
                evidence_quality=1.0,
                evidence_basis="policy_control",
                reversibility=1.0,
                blast_radius=0,
                base_priority=0.0,
                advisory_score=35.0,
                selection_score=0.0,
                eligible=True,
                admission="admitted",
            ))
        if any(
            candidate.authority in {Authority.SUGGEST.value, Authority.ALERT.value}
            or candidate.risk == Risk.CRITICAL.value
            or candidate.task_status == Status.APPROVAL.value
            for candidate in actionable
        ):
            alternatives.append(DecisionCandidate(
                candidate_id="ask_human",
                kind="human_review",
                capability="ask_human",
                sector="self",
                description="Request human review for approval-required actions",
                authority=Authority.AUTO.value,
                risk=Risk.LOW.value,
                task_status="control",
                confidence=1.0,
                impact_score=20.0,
                mission_priority=20.0,
                evidence_quality=1.0,
                evidence_basis="policy_control",
                reversibility=1.0,
                blast_radius=0,
                base_priority=0.0,
                advisory_score=30.0,
                selection_score=0.0,
                eligible=True,
                admission="admitted",
            ))
        return alternatives

    @staticmethod
    def _rank_sort_key(candidate: DecisionCandidate):
        """Rank by selection score, then advisory confidence, then id.

        Advisory confidence is a *tie-break only* and only when the advisory
        series cleared its sample threshold (``applied``). Without it the key is
        exactly ``(-selection_score, candidate_id)``, so default behaviour is
        unchanged.
        """
        advisory = 0.0
        if (
            candidate.advisory_calibration_applied
            and candidate.advisory_calibrated_confidence is not None
        ):
            advisory = -float(candidate.advisory_calibrated_confidence)
        return (-candidate.selection_score, advisory, candidate.candidate_id)

    @staticmethod
    def _chosen_candidate_ids(
        actionable: Sequence[DecisionCandidate],
        evidence_state: str,
    ) -> list[str]:
        if actionable:
            return [candidate.candidate_id for candidate in actionable]
        if evidence_state != "present":
            return ["collect_evidence"]
        return ["no_op"]

    @staticmethod
    def _explain(
        actionable: Sequence[DecisionCandidate],
        advisory_ranked: Sequence[DecisionCandidate],
        chosen_ids: Sequence[str],
        evidence_state: str,
        authoritative: bool,
    ) -> str:
        if actionable:
            first = advisory_ranked[0] if advisory_ranked else actionable[0]
            ordering = "utility" if authoritative else "legacy priority"
            return (
                f"Selected {len(actionable)} actionable candidate(s) using {ordering} "
                f"order. Advisory ranking would place '{first.description}' first."
            )
        if "collect_evidence" in chosen_ids:
            return (
                "No actionable task candidate. Selected evidence collection "
                f"because evidence state is {evidence_state}."
            )
        return "No actionable task candidate and no evidence gap. Selected no-op."

    @staticmethod
    def _cycle_id(
        tasks: Sequence[Task],
        observations: Mapping[str, Observation],
        health: Mapping[str, Any],
    ) -> str:
        task_ids = sorted(str(getattr(task, "id", "")) for task in tasks)
        observer_names = sorted(str(name) for name in (observations or {}).keys())
        payload = "|".join((
            ",".join(task_ids),
            ",".join(observer_names),
            str(health.get("status") if isinstance(health, Mapping) else "unknown"),
            str(health.get("score") if isinstance(health, Mapping) else "unknown"),
        ))
        return "cycle_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _default_priority(task: Task) -> float:
        authority = getattr(task, "authority", Authority.SUGGEST)
        risk = getattr(task, "risk", Risk.MEDIUM)
        return (
            {
                Authority.ALERT: 1000,
                Authority.SUGGEST: 700,
                Authority.NOTIFY: 500,
                Authority.AUTO: 300,
            }.get(authority, 300)
            + {Risk.CRITICAL: 100, Risk.HIGH: 70, Risk.MEDIUM: 40, Risk.LOW: 10}.get(risk, 40)
            + float(getattr(task, "confidence", 0.0) or 0.0) * 100
            + float(getattr(task, "impact_score", 50.0) or 0.0) * 0.5
            + float(getattr(task, "mission_priority", 50.0) or 0.0) * 0.25
        )

    def record_task_outcome(
        self,
        task: Task,
        *,
        outcome: str,
        evidence_state: str = "unknown",
        duration_ms: float = 0.0,
        error_class: Optional[str] = None,
        target: Optional[str] = None,
    ) -> OutcomeRecord:
        workspace_id = (
            str(getattr(task, "workspace_id", "") or "").strip() or None
        )
        scope_type = "workspace" if workspace_id else str(
            getattr(task, "scope_type", "platform") or "legacy_unclassified"
        )
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            scope_type = "legacy_unclassified"
        if scope_type == "workspace" and not workspace_id:
            scope_type = "legacy_unclassified"

        record_id = (
            f"task:{workspace_id}:{task.id}" if workspace_id
            else f"task:{task.id}"
        )
        # The pending record is the durable origin pointer for this task. A
        # later Director cycle may have replaced last_cycle by the time an
        # execution result arrives, so never infer origin from "latest cycle".
        prior_record = (
            self.memory.get_record(record_id)
            if scope_type == self.scope_type and workspace_id == self.workspace_id
            else None
        )
        trace = self.last_cycle.trace if self.last_cycle is not None else None
        candidate = None
        if trace is not None:
            candidate = next(
                (
                    item for item in trace.candidates
                    if item.task_id == task.id
                    and str(getattr(item, "scope_type", "legacy_unclassified")) == scope_type
                    and getattr(item, "workspace_id", None) == workspace_id
                ),
                None,
            )
        origin_trace_id = (
            prior_record.trace_id
            if prior_record is not None and prior_record.trace_id
            else (getattr(trace, "trace_id", None) if candidate is not None else None)
        )
        origin_cycle_id = (
            prior_record.cycle_id
            if prior_record is not None and prior_record.cycle_id
            else (getattr(trace, "cycle_id", None) if candidate is not None else None)
        )
        verified = task.status == Status.VERIFIED or outcome == "verified"
        capability = str(getattr(task, "capability", "") or "")
        sector = _enum_value(getattr(task, "sector", "unknown"))
        risk_value = _enum_value(getattr(task, "risk", "medium"))
        raw_confidence = float(getattr(task, "confidence", 0.0) or 0.0)
        calibrated = (
            self.scoped_calibrator.calibrate(
                raw_confidence,
                capability=capability,
                sector=sector,
                risk=risk_value,
            )
            if scope_type == self.scope_type and workspace_id == self.workspace_id
            else None
        )
        record = OutcomeRecord(
            record_id=record_id,
            timestamp=datetime.now(timezone.utc),
            task_id=str(task.id),
            trace_id=origin_trace_id,
            cycle_id=origin_cycle_id,
            capability=capability,
            sector=sector,
            target=(
                target
                or (prior_record.target if prior_record is not None else None)
                or (getattr(candidate, "target", None) if candidate else None)
            ),
            description=str(getattr(task, "description", "") or ""),
            outcome=str(outcome or "unknown"),
            verified=verified,
            raw_confidence=raw_confidence,
            calibrated_confidence=calibrated.value if calibrated is not None else None,
            utility_score=(
                prior_record.utility_score
                if prior_record is not None and prior_record.utility_score is not None
                else (getattr(candidate, "utility_score", None) if candidate else None)
            ),
            evidence_state=str(evidence_state or "unknown"),
            risk=risk_value,
            authority=_enum_value(getattr(task, "authority", "suggest")),
            duration_ms=float(duration_ms or 0.0),
            error_class=error_class,
            goal_ids=(
                prior_record.goal_ids
                if prior_record is not None and prior_record.goal_ids
                else self._goal_ids_for_task(task)
            ),
            utility_features=(
                dict(prior_record.utility_features)
                if prior_record is not None and prior_record.utility_features
                else (
                    dict(getattr(candidate, "utility_features", {}) or {})
                    if candidate else {}
                )
            ),
            reliability=(
                prior_record.reliability
                if prior_record is not None and prior_record.reliability is not None
                else (getattr(candidate, "reliability", None) if candidate else None)
            ),
            forecast_risk=(
                prior_record.forecast_risk
                if prior_record is not None and prior_record.forecast_risk is not None
                else (getattr(candidate, "forecast_risk", None) if candidate else None)
            ),
            plan_id=(
                prior_record.plan_id
                if prior_record is not None and prior_record.plan_id
                else (
                    self.last_plan.chosen_plan.plan_id
                    if self.last_plan and self.last_plan.chosen_plan else None
                )
            ),
            workspace_id=workspace_id,
            scope_type=scope_type,
        )
        # Each cognition engine owns exactly one scope. A workspace engine is
        # instantiated separately for each workspace, so its memory, calibration
        # and learned weights cannot leak into platform or another tenant state.
        if scope_type != self.scope_type or workspace_id != self.workspace_id:
            return record
        self.memory.record_outcome(record)
        self.weight_learner.observe(record)
        if task.status in {Status.VERIFIED, Status.INEFFECTIVE} and task.id not in self._calibrated_task_ids:
            self.scoped_calibrator.record(
                raw_confidence,
                success=verified,
                capability=capability,
                sector=sector,
                risk=risk_value,
            )
            self._calibrated_task_ids.add(task.id)
        return record

    def record_advisory_label(
        self,
        label: Any,
        *,
        capability: str = "",
        sector: str = "",
        risk: str = "",
    ) -> bool:
        """Feed one graded learning label into the advisory series.

        Advisory only: this never writes verified calibration, never marks a
        task verified and never grants execution or publish authority.
        """
        return self.advisory_calibration.record_label(
            label, capability=capability, sector=sector, risk=risk,
        )

    def record_graded_signals(
        self,
        task: Task,
        signals: Iterable[Any],
        *,
        mission_id: str,
    ) -> bool:
        """Grade deterministic checks and feed the result into the advisory series.

        Convenience join of ``learning_signals.grade_learning_signal`` and the
        advisory series. Advisory only: a graded label is never verification.
        """
        from .learning_signals import grade_learning_signal

        label = grade_learning_signal(
            mission_id=mission_id,
            task_id=str(task.id),
            signals=signals,
        )
        return self.record_task_advisory_label(task, label)

    def record_task_advisory_label(self, task: Task, label: Any) -> bool:
        """Record a graded label for ``task`` using the task's own scope."""
        workspace_id = str(getattr(task, "workspace_id", "") or "").strip() or None
        scope_type = (
            "workspace" if workspace_id
            else str(getattr(task, "scope_type", "platform") or "legacy_unclassified")
        )
        if scope_type != self.scope_type or workspace_id != self.workspace_id:
            return False
        return self.record_advisory_label(
            label,
            capability=str(getattr(task, "capability", "") or ""),
            sector=_enum_value(getattr(task, "sector", "unknown")),
            risk=_enum_value(getattr(task, "risk", "medium")),
        )

    def load_memory(self, records: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
        # Restore only records owned by this engine's immutable scope.
        # Missing scope metadata remains legacy-unclassified, never platform.
        records = [
            raw for raw in (records or [])
            if isinstance(raw, Mapping)
            and str(raw.get("scope_type") or "") == self.scope_type
            and (str(raw.get("workspace_id") or "").strip() or None) == self.workspace_id
        ]
        self.memory.clear()
        self.scoped_calibrator.reset()
        self.advisory_calibration.reset()
        self.weight_learner.reset()
        self.forecaster.reset()
        self.authority_governor.reset()
        self._calibrated_task_ids.clear()
        loaded = self.memory.load_records(
            records, scope_type=self.scope_type, workspace_id=self.workspace_id,
        )
        calibrated = self.scoped_calibrator.rebuild_from_records(records)
        learned = self.weight_learner.rebuild(records)
        self.last_attribution = self.attributor.analyze(self.memory.records)
        return {
            "memory_records": loaded,
            "calibration_samples": calibrated,
            "learned_weight_samples": learned,
        }

    def summary(self) -> Dict[str, Any]:
        if self.last_cycle is None:
            return {
                "mode": self.mode,
                "authoritative": False,
                "authority": {},
                "world_model": None,
                "calibration": self.calibrator.evaluate().to_dict(),
                "scoped_calibration": self.scoped_calibrator.summary(),
                "advisory_calibration": self.advisory_calibration.summary(),
                "goal_gap_count": 0,
                "memory_record_count": len(self.memory),
                "forecast": self.last_forecast.to_dict() if self.last_forecast else {},
                "attribution": self.last_attribution.to_dict() if self.last_attribution else {},
                "plan": self.last_plan.to_dict() if self.last_plan else {},
                "meta": self.last_meta.to_dict() if self.last_meta else {},
                "learned_weights": self.weight_learner.snapshot().to_dict(),
                "exploration": {"total_bonus": 0.0, "boosted_candidates": []},
            }
        return self.last_cycle.to_summary()


def _signal_counts(engine_signals: Any) -> Tuple[int, int]:
    if isinstance(engine_signals, Mapping):
        return (
            len(engine_signals.get("accepted") or []),
            len(engine_signals.get("rejected") or []),
        )
    if isinstance(engine_signals, (list, tuple, set)):
        return len(engine_signals), 0
    return 0, 0


__all__ = [
    "COGNITION_POLICY_VERSION",
    "COGNITION_MODES",
    "AUTHORITY_VERSION",
    "AuthorityDecision",
    "AuthorityGovernor",
    "CognitionCycle",
    "DirectorCognitionEngine",
]
