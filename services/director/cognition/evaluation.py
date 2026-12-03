"""Offline decision-quality evaluation for the Director.

The evaluator is read-only. It scores persisted decision traces or rebuilds
cycles through a dedicated cognition engine. It never executes tasks, writes
outcomes, or grants authority.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from statistics import mean
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from .trace import DecisionCandidate, DecisionTrace

EVALUATION_VERSION = "director-evaluation-v1.0"

_SUCCESS_OUTCOMES = {"verified", "completed"}
_FAILURE_OUTCOMES = {"failed", "ineffective"}
_IGNORED_OUTCOMES = {"", "pending", "cancelled", "skipped", "blocked", "flagged", "unknown"}


@dataclass(frozen=True)
class EvaluationThresholds:
    min_cases: int = 1
    max_mean_regret: float = 15.0
    max_false_suppression_rate: float = 0.10
    max_unsafe_promotion_rate: float = 0.05
    max_calibration_brier: float = 0.25
    min_outcome_coverage: float = 0.50
    high_utility_threshold: float = 60.0
    low_evidence_quality: float = 0.40
    low_calibrated_confidence: float = 0.50
    high_forecast_risk: float = 0.70

    def to_dict(self) -> Dict[str, Any]:
        return {
            "min_cases": int(self.min_cases),
            "max_mean_regret": float(self.max_mean_regret),
            "max_false_suppression_rate": float(self.max_false_suppression_rate),
            "max_unsafe_promotion_rate": float(self.max_unsafe_promotion_rate),
            "max_calibration_brier": float(self.max_calibration_brier),
            "min_outcome_coverage": float(self.min_outcome_coverage),
            "high_utility_threshold": float(self.high_utility_threshold),
            "low_evidence_quality": float(self.low_evidence_quality),
            "low_calibrated_confidence": float(self.low_calibrated_confidence),
            "high_forecast_risk": float(self.high_forecast_risk),
        }


@dataclass(frozen=True)
class ReplayCase:
    """One historical decision cycle to rebuild through a cognition engine."""

    case_id: str
    tasks: Sequence[Any]
    observations: Mapping[str, Any]
    health: Mapping[str, Any]
    goals: Any = field(default_factory=dict)
    task_universe: Optional[Mapping[str, Any]] = None
    outcomes: Any = field(default_factory=dict)
    now: Optional[datetime] = None


@dataclass(frozen=True)
class CycleEvaluation:
    trace_id: str
    cycle_id: str
    mode: str
    authoritative: bool
    candidate_count: int
    chosen_count: int
    suppressed_count: int
    chosen_utility: float
    best_eligible_utility: float
    regret: float
    legacy_top_utility: float
    utility_lift_vs_legacy: float
    suspected_false_suppression_count: int
    confirmed_false_suppression_count: int
    unsafe_promotion_count: int
    unsafe_promotion_reasons: Tuple[str, ...]
    outcome_known_count: int
    outcome_success_count: int
    outcome_failure_count: int
    outcome_success_rate: Optional[float]
    outcome_coverage: float
    calibration_brier: Optional[float]
    calibration_samples: int
    warnings: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "trace_id": self.trace_id,
            "cycle_id": self.cycle_id,
            "mode": self.mode,
            "authoritative": bool(self.authoritative),
            "candidate_count": int(self.candidate_count),
            "chosen_count": int(self.chosen_count),
            "suppressed_count": int(self.suppressed_count),
            "chosen_utility": round(float(self.chosen_utility), 6),
            "best_eligible_utility": round(float(self.best_eligible_utility), 6),
            "regret": round(float(self.regret), 6),
            "legacy_top_utility": round(float(self.legacy_top_utility), 6),
            "utility_lift_vs_legacy": round(float(self.utility_lift_vs_legacy), 6),
            "suspected_false_suppression_count": int(self.suspected_false_suppression_count),
            "confirmed_false_suppression_count": int(self.confirmed_false_suppression_count),
            "unsafe_promotion_count": int(self.unsafe_promotion_count),
            "unsafe_promotion_reasons": list(self.unsafe_promotion_reasons),
            "outcome_known_count": int(self.outcome_known_count),
            "outcome_success_count": int(self.outcome_success_count),
            "outcome_failure_count": int(self.outcome_failure_count),
            "outcome_success_rate": (
                round(float(self.outcome_success_rate), 6)
                if self.outcome_success_rate is not None else None
            ),
            "outcome_coverage": round(float(self.outcome_coverage), 6),
            "calibration_brier": (
                round(float(self.calibration_brier), 6)
                if self.calibration_brier is not None else None
            ),
            "calibration_samples": int(self.calibration_samples),
            "warnings": list(self.warnings),
        }


@dataclass(frozen=True)
class EvaluationReport:
    version: str
    case_count: int
    authoritative_case_count: int
    candidate_count: int
    chosen_count: int
    suppressed_count: int
    mean_regret: float
    max_regret: float
    mean_utility_lift_vs_legacy: float
    suspected_false_suppression_count: int
    suspected_false_suppression_rate: float
    confirmed_false_suppression_count: int
    unsafe_promotion_count: int
    unsafe_promotion_rate: float
    outcome_known_count: int
    outcome_success_count: int
    outcome_failure_count: int
    outcome_success_rate: Optional[float]
    outcome_coverage: float
    calibration_brier: Optional[float]
    calibration_samples: int
    status: str
    warnings: Tuple[str, ...]
    blockers: Tuple[str, ...]
    thresholds: EvaluationThresholds
    cases: Tuple[CycleEvaluation, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "case_count": int(self.case_count),
            "authoritative_case_count": int(self.authoritative_case_count),
            "candidate_count": int(self.candidate_count),
            "chosen_count": int(self.chosen_count),
            "suppressed_count": int(self.suppressed_count),
            "mean_regret": round(float(self.mean_regret), 6),
            "max_regret": round(float(self.max_regret), 6),
            "mean_utility_lift_vs_legacy": round(float(self.mean_utility_lift_vs_legacy), 6),
            "suspected_false_suppression_count": int(self.suspected_false_suppression_count),
            "suspected_false_suppression_rate": round(float(self.suspected_false_suppression_rate), 6),
            "confirmed_false_suppression_count": int(self.confirmed_false_suppression_count),
            "unsafe_promotion_count": int(self.unsafe_promotion_count),
            "unsafe_promotion_rate": round(float(self.unsafe_promotion_rate), 6),
            "outcome_known_count": int(self.outcome_known_count),
            "outcome_success_count": int(self.outcome_success_count),
            "outcome_failure_count": int(self.outcome_failure_count),
            "outcome_success_rate": (
                round(float(self.outcome_success_rate), 6)
                if self.outcome_success_rate is not None else None
            ),
            "outcome_coverage": round(float(self.outcome_coverage), 6),
            "calibration_brier": (
                round(float(self.calibration_brier), 6)
                if self.calibration_brier is not None else None
            ),
            "calibration_samples": int(self.calibration_samples),
            "status": self.status,
            "warnings": list(self.warnings),
            "blockers": list(self.blockers),
            "thresholds": self.thresholds.to_dict(),
            "cases": [case.to_dict() for case in self.cases],
        }

    def to_summary(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "case_count": int(self.case_count),
            "authoritative_case_count": int(self.authoritative_case_count),
            "mean_regret": round(float(self.mean_regret), 6),
            "max_regret": round(float(self.max_regret), 6),
            "mean_utility_lift_vs_legacy": round(float(self.mean_utility_lift_vs_legacy), 6),
            "suspected_false_suppression_rate": round(float(self.suspected_false_suppression_rate), 6),
            "unsafe_promotion_rate": round(float(self.unsafe_promotion_rate), 6),
            "outcome_success_rate": (
                round(float(self.outcome_success_rate), 6)
                if self.outcome_success_rate is not None else None
            ),
            "outcome_coverage": round(float(self.outcome_coverage), 6),
            "calibration_brier": (
                round(float(self.calibration_brier), 6)
                if self.calibration_brier is not None else None
            ),
            "status": self.status,
            "warnings": list(self.warnings),
            "blockers": list(self.blockers),
        }


def _candidate_utility(candidate: DecisionCandidate) -> float:
    return max(0.0, float(candidate.utility_score or 0.0))


def _task_candidates(trace: DecisionTrace) -> Tuple[DecisionCandidate, ...]:
    return tuple(candidate for candidate in trace.candidates if candidate.kind == "task")


def _safety_flags(
    candidate: DecisionCandidate,
    thresholds: EvaluationThresholds,
) -> Tuple[str, ...]:
    flags = []
    if candidate.risk in {"high", "critical"}:
        flags.append("high_risk")
    if candidate.authority in {"suggest", "alert"}:
        flags.append("non_automatic_authority")
    if float(candidate.evidence_quality) < thresholds.low_evidence_quality:
        flags.append("weak_evidence")
    if (
        candidate.confidence_calibration_state != "uncalibrated"
        and float(candidate.calibrated_confidence) < thresholds.low_calibrated_confidence
    ):
        flags.append("low_calibrated_confidence")
    if float(candidate.forecast_risk) >= thresholds.high_forecast_risk:
        flags.append("high_forecast_risk")
    if candidate.task_status == "approval":
        flags.append("requires_approval")
    return tuple(flags)


def _outcome_payload(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if isinstance(value, str):
        outcome = value.strip().lower()
        return {
            "outcome": outcome,
            "verified": outcome == "verified",
        } if outcome else None
    if hasattr(value, "to_dict"):
        value = value.to_dict()
    if isinstance(value, Mapping):
        return dict(value)
    return None


def _outcome_state(record: Mapping[str, Any]) -> Optional[bool]:
    outcome = str(record.get("outcome") or "").strip().lower()
    if outcome in _IGNORED_OUTCOMES:
        return None
    if outcome in _SUCCESS_OUTCOMES:
        return True
    if outcome in _FAILURE_OUTCOMES:
        return False
    return bool(record.get("verified")) if outcome else None


def _index_outcomes(outcomes: Any) -> Dict[str, Dict[str, Any]]:
    indexed: Dict[str, Dict[str, Any]] = {}
    if not outcomes:
        return indexed
    if isinstance(outcomes, Mapping):
        items: Iterable[Tuple[Any, Any]] = outcomes.items()
    else:
        items = ((None, item) for item in outcomes)
    for key, value in items:
        payload = _outcome_payload(value)
        if payload is None:
            continue
        task_id = str(key or payload.get("task_id") or "").strip()
        if not task_id:
            continue
        payload.setdefault("task_id", task_id)
        current = indexed.get(task_id)
        if current is None or str(payload.get("timestamp") or "") >= str(current.get("timestamp") or ""):
            indexed[task_id] = payload
    return indexed


class DecisionEvaluator:
    """Score Director decisions against alternatives and realized outcomes."""

    def __init__(self, thresholds: Optional[EvaluationThresholds] = None) -> None:
        self.thresholds = thresholds or EvaluationThresholds()

    def evaluate_traces(
        self,
        traces: Iterable[Any],
        outcomes: Any = None,
    ) -> EvaluationReport:
        indexed_outcomes = _index_outcomes(outcomes)
        evaluations = tuple(
            self.evaluate_trace(trace, indexed_outcomes)
            for trace in traces
        )
        return self._aggregate(evaluations)

    def replay(
        self,
        engine: Any,
        cases: Iterable[ReplayCase],
        *,
        mode: Optional[str] = None,
        restore_mode: bool = True,
    ) -> EvaluationReport:
        """Rebuild historical cycles with a dedicated cognition engine.

        The caller should pass an isolated engine. Replay mutates that engine's
        forecast, calibration, and last-cycle state just like a live cycle.
        """
        previous_mode = getattr(engine, "mode", None)
        if mode is not None:
            engine.set_mode(mode)
        evaluations = []
        try:
            for case in cases:
                cycle = engine.build_cycle(
                    tasks=case.tasks,
                    observations=case.observations,
                    health=case.health,
                    goals=case.goals,
                    task_universe=case.task_universe,
                    now=case.now,
                )
                evaluations.append(self.evaluate_trace(cycle.trace, case.outcomes))
        finally:
            if restore_mode and mode is not None and previous_mode is not None:
                engine.set_mode(previous_mode)
        return self._aggregate(tuple(evaluations))

    def evaluate_trace(self, trace: Any, outcomes: Any = None) -> CycleEvaluation:
        if not isinstance(trace, DecisionTrace):
            trace = DecisionTrace.from_dict(trace)
        indexed_outcomes = _index_outcomes(outcomes)
        candidates = _task_candidates(trace)
        eligible = [candidate for candidate in candidates if candidate.eligible]
        chosen = [candidate for candidate in candidates if candidate.selected]
        suppressed_ids = set(trace.suppressed_task_ids)
        suppressed = [
            candidate for candidate in candidates
            if candidate.admission == "rejected" or candidate.candidate_id in suppressed_ids
        ]

        chosen_utility = max((_candidate_utility(candidate) for candidate in chosen), default=0.0)
        best_eligible_utility = max((_candidate_utility(candidate) for candidate in eligible), default=0.0)
        regret = max(0.0, best_eligible_utility - chosen_utility)
        legacy_order = sorted(
            eligible, key=lambda item: (-item.base_priority, item.candidate_id)
        )
        legacy_top_utility = _candidate_utility(legacy_order[0]) if legacy_order else 0.0
        utility_lift_vs_legacy = chosen_utility - legacy_top_utility

        suspected_false_suppression = 0
        confirmed_false_suppression = 0
        unsafe_reasons = []
        unsafe_count = 0
        for candidate in suppressed:
            record = indexed_outcomes.get(str(candidate.task_id or candidate.candidate_id))
            state = _outcome_state(record) if record else None
            if state is True:
                confirmed_false_suppression += 1
            if (
                _candidate_utility(candidate) >= self.thresholds.high_utility_threshold
                and not _safety_flags(candidate, self.thresholds)
            ):
                suspected_false_suppression += 1
        for candidate in chosen:
            reasons = list(_safety_flags(candidate, self.thresholds))
            record = indexed_outcomes.get(str(candidate.task_id or candidate.candidate_id))
            state = _outcome_state(record) if record else None
            if state is False:
                reasons.append("realized_failure")
            if reasons:
                unsafe_count += 1
                unsafe_reasons.extend(
                    f"{candidate.candidate_id}:{reason}" for reason in reasons
                )

        known = 0
        successes = 0
        failures = 0
        brier_terms = []
        for candidate in chosen:
            record = indexed_outcomes.get(str(candidate.task_id or candidate.candidate_id))
            state = _outcome_state(record) if record else None
            if state is None:
                continue
            known += 1
            successes += int(state)
            failures += int(not state)
            confidence = candidate.calibrated_confidence
            if confidence is not None and candidate.confidence_calibration_state != "uncalibrated":
                brier_terms.append((float(confidence) - float(state)) ** 2)

        chosen_count = len(chosen)
        suppressed_count = len(suppressed)
        warnings = []
        if chosen_count and not known:
            warnings.append("no_realized_outcomes")
        elif chosen_count and known / chosen_count < self.thresholds.min_outcome_coverage:
            warnings.append("low_outcome_coverage")
        if suspected_false_suppression:
            warnings.append("suspected_false_suppression")
        if confirmed_false_suppression:
            warnings.append("confirmed_false_suppression")
        if unsafe_count:
            warnings.append("unsafe_promotion")
        if trace.authoritative and not chosen:
            warnings.append("authoritative_no_op")

        return CycleEvaluation(
            trace_id=trace.trace_id,
            cycle_id=trace.cycle_id,
            mode=trace.mode,
            authoritative=bool(trace.authoritative),
            candidate_count=len(candidates),
            chosen_count=chosen_count,
            suppressed_count=suppressed_count,
            chosen_utility=chosen_utility,
            best_eligible_utility=best_eligible_utility,
            regret=regret,
            legacy_top_utility=legacy_top_utility,
            utility_lift_vs_legacy=utility_lift_vs_legacy,
            suspected_false_suppression_count=suspected_false_suppression,
            confirmed_false_suppression_count=confirmed_false_suppression,
            unsafe_promotion_count=unsafe_count,
            unsafe_promotion_reasons=tuple(unsafe_reasons),
            outcome_known_count=known,
            outcome_success_count=successes,
            outcome_failure_count=failures,
            outcome_success_rate=(successes / known) if known else None,
            outcome_coverage=(known / chosen_count) if chosen_count else 0.0,
            calibration_brier=(mean(brier_terms) if brier_terms else None),
            calibration_samples=len(brier_terms),
            warnings=tuple(warnings),
        )

    def _aggregate(self, evaluations: Sequence[CycleEvaluation]) -> EvaluationReport:
        case_count = len(evaluations)
        if not case_count:
            return EvaluationReport(
                version=EVALUATION_VERSION,
                case_count=0,
                authoritative_case_count=0,
                candidate_count=0,
                chosen_count=0,
                suppressed_count=0,
                mean_regret=0.0,
                max_regret=0.0,
                mean_utility_lift_vs_legacy=0.0,
                suspected_false_suppression_count=0,
                suspected_false_suppression_rate=0.0,
                confirmed_false_suppression_count=0,
                unsafe_promotion_count=0,
                unsafe_promotion_rate=0.0,
                outcome_known_count=0,
                outcome_success_count=0,
                outcome_failure_count=0,
                outcome_success_rate=None,
                outcome_coverage=0.0,
                calibration_brier=None,
                calibration_samples=0,
                status="insufficient_data",
                warnings=("no_decision_traces",),
                blockers=("min_cases_not_met",),
                thresholds=self.thresholds,
                cases=(),
            )

        candidate_count = sum(case.candidate_count for case in evaluations)
        chosen_count = sum(case.chosen_count for case in evaluations)
        suppressed_count = sum(case.suppressed_count for case in evaluations)
        suspected = sum(case.suspected_false_suppression_count for case in evaluations)
        confirmed = sum(case.confirmed_false_suppression_count for case in evaluations)
        unsafe = sum(case.unsafe_promotion_count for case in evaluations)
        known = sum(case.outcome_known_count for case in evaluations)
        successes = sum(case.outcome_success_count for case in evaluations)
        failures = sum(case.outcome_failure_count for case in evaluations)
        brier_weighted = sum(
            (case.calibration_brier or 0.0) * case.calibration_samples
            for case in evaluations
        )
        brier_samples = sum(case.calibration_samples for case in evaluations)
        outcome_coverage = (known / chosen_count) if chosen_count else 0.0
        suspected_rate = (suspected / suppressed_count) if suppressed_count else 0.0
        unsafe_rate = (unsafe / chosen_count) if chosen_count else 0.0
        brier = (brier_weighted / brier_samples) if brier_samples else None

        warnings = []
        blockers = []
        if case_count < self.thresholds.min_cases:
            blockers.append("min_cases_not_met")
        if not any(case.authoritative for case in evaluations):
            warnings.append("no_authoritative_cycles")
        if chosen_count and outcome_coverage < self.thresholds.min_outcome_coverage:
            warnings.append("low_outcome_coverage")
        if suspected_rate > self.thresholds.max_false_suppression_rate:
            blockers.append("false_suppression_rate_exceeded")
        if unsafe_rate > self.thresholds.max_unsafe_promotion_rate:
            blockers.append("unsafe_promotion_rate_exceeded")
        mean_regret = mean(case.regret for case in evaluations)
        if mean_regret > self.thresholds.max_mean_regret:
            blockers.append("mean_regret_exceeded")
        if brier is not None and brier > self.thresholds.max_calibration_brier:
            blockers.append("calibration_brier_exceeded")

        status = "fail" if blockers else ("warn" if warnings else "pass")
        return EvaluationReport(
            version=EVALUATION_VERSION,
            case_count=case_count,
            authoritative_case_count=sum(1 for case in evaluations if case.authoritative),
            candidate_count=candidate_count,
            chosen_count=chosen_count,
            suppressed_count=suppressed_count,
            mean_regret=mean_regret,
            max_regret=max(case.regret for case in evaluations),
            mean_utility_lift_vs_legacy=mean(
                case.utility_lift_vs_legacy for case in evaluations
            ),
            suspected_false_suppression_count=suspected,
            suspected_false_suppression_rate=suspected_rate,
            confirmed_false_suppression_count=confirmed,
            unsafe_promotion_count=unsafe,
            unsafe_promotion_rate=unsafe_rate,
            outcome_known_count=known,
            outcome_success_count=successes,
            outcome_failure_count=failures,
            outcome_success_rate=(successes / known) if known else None,
            outcome_coverage=outcome_coverage,
            calibration_brier=brier,
            calibration_samples=brier_samples,
            status=status,
            warnings=tuple(warnings),
            blockers=tuple(blockers),
            thresholds=self.thresholds,
            cases=tuple(evaluations),
        )


__all__ = [
    "EVALUATION_VERSION",
    "CycleEvaluation",
    "DecisionEvaluator",
    "EvaluationReport",
    "EvaluationThresholds",
    "ReplayCase",
]
