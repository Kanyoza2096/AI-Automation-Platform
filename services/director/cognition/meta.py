"""Meta-cognition and bounded exploration for the Director.

Meta-cognition evaluates the chosen plan against alternatives and exposes a
risk-adjusted decision confidence. Exploration gives low-risk, under-sampled
capabilities a small utility bonus so the system can learn without turning
high-risk actions into experiments.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Sequence

from .planning import PlanCandidate, PlanReport

META_VERSION = "director-meta-v2.0"


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


@dataclass(frozen=True)
class ExplorationDecision:
    bonus: float
    sample_count: int
    reason: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "bonus": round(float(self.bonus), 6),
            "sample_count": int(self.sample_count),
            "reason": self.reason,
        }


class ExplorationPolicy:
    def __init__(self, *, min_samples: int = 3, max_bonus: float = 3.0) -> None:
        self.min_samples = max(1, int(min_samples))
        self.max_bonus = max(0.0, float(max_bonus))

    def bonus(self, capability: str, risk: str, memory_match: Any) -> ExplorationDecision:
        risk_key = str(risk or "medium").lower()
        samples = int(getattr(memory_match, "sample_count", 0) or 0)
        if risk_key in {"high", "critical"}:
            return ExplorationDecision(0.0, samples, "high_risk_no_exploration")
        if samples >= self.min_samples:
            return ExplorationDecision(0.0, samples, "enough_samples")
        base = min(self.max_bonus, (self.min_samples - samples) * 0.75)
        if risk_key == "medium":
            base *= 0.5
        return ExplorationDecision(
            round(base, 6),
            samples,
            f"under_sampled:{capability or 'unknown'}",
        )


@dataclass(frozen=True)
class DecisionQualityReport:
    expected_utility: float
    risk_adjusted_utility: float
    best_alternative_utility: float
    regret: float
    coverage: int
    decision_confidence: float
    calibration_readiness: str
    forecast_risk: float
    exploration_bonus: float
    rationale: str
    version: str = META_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "expected_utility": round(float(self.expected_utility), 6),
            "risk_adjusted_utility": round(float(self.risk_adjusted_utility), 6),
            "best_alternative_utility": round(float(self.best_alternative_utility), 6),
            "regret": round(float(self.regret), 6),
            "coverage": int(self.coverage),
            "decision_confidence": round(float(self.decision_confidence), 6),
            "calibration_readiness": self.calibration_readiness,
            "forecast_risk": round(float(self.forecast_risk), 6),
            "exploration_bonus": round(float(self.exploration_bonus), 6),
            "rationale": self.rationale,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "DecisionQualityReport":
        return cls(
            expected_utility=float(raw.get("expected_utility") or 0.0),
            risk_adjusted_utility=float(raw.get("risk_adjusted_utility") or 0.0),
            best_alternative_utility=float(raw.get("best_alternative_utility") or 0.0),
            regret=float(raw.get("regret") or 0.0),
            coverage=int(raw.get("coverage") or 0),
            decision_confidence=float(raw.get("decision_confidence") or 0.0),
            calibration_readiness=str(raw.get("calibration_readiness") or "insufficient_data"),
            forecast_risk=float(raw.get("forecast_risk") or 0.0),
            exploration_bonus=float(raw.get("exploration_bonus") or 0.0),
            rationale=str(raw.get("rationale") or ""),
            version=str(raw.get("version") or META_VERSION),
        )


class MetaCognition:
    def evaluate(
        self,
        plan_report: PlanReport,
        *,
        calibration_readiness: str,
        forecast_risk: float = 0.0,
        exploration_bonus: float = 0.0,
    ) -> DecisionQualityReport:
        chosen = plan_report.chosen_plan
        expected = float(chosen.expected_utility) if chosen else 0.0
        risk_adjusted = float(chosen.risk_adjusted_utility) if chosen else 0.0
        alternatives: Sequence[PlanCandidate] = [
            plan for plan in plan_report.plans
            if plan.feasible and (chosen is None or plan.plan_id != chosen.plan_id)
        ]
        best_alternative = max(
            (float(plan.risk_adjusted_utility) for plan in alternatives),
            default=0.0,
        )
        regret = max(0.0, best_alternative - risk_adjusted)
        readiness_factor = {
            "ready": 1.0,
            "shadow": 0.65,
            "insufficient_data": 0.4,
        }.get(str(calibration_readiness), 0.5)
        plan_confidence = float(chosen.confidence) if chosen else 0.0
        decision_confidence = _clamp(
            plan_confidence * readiness_factor * (1.0 - _clamp(forecast_risk) * 0.30),
        )
        coverage = len(chosen.task_ids) if chosen else 0
        return DecisionQualityReport(
            expected_utility=expected,
            risk_adjusted_utility=risk_adjusted,
            best_alternative_utility=best_alternative,
            regret=regret,
            coverage=coverage,
            decision_confidence=decision_confidence,
            calibration_readiness=str(calibration_readiness),
            forecast_risk=_clamp(forecast_risk),
            exploration_bonus=float(exploration_bonus),
            rationale=(
                f"chosen={expected:.1f}, risk_adjusted={risk_adjusted:.1f}, "
                f"best_alternative={best_alternative:.1f}, regret={regret:.1f}, "
                f"confidence={decision_confidence:.2f}"
            ),
        )


__all__ = [
    "META_VERSION",
    "ExplorationDecision",
    "ExplorationPolicy",
    "DecisionQualityReport",
    "MetaCognition",
]
