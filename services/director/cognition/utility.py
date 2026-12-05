"""Explicit utility model for Director decisions.

Utility is a deterministic, inspectable score. It combines expected value
(impact, mission priority, calibrated confidence, evidence, memory, goal
alignment) with explicit penalties (risk, blast radius, uncertainty, cost).
The model never grants authority; the caller decides whether the score is
advisory or authoritative.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

UTILITY_MODEL_VERSION = "director-utility-v2.0"

_RISK_SEVERITY = {
    "low": 0.0,
    "medium": 0.33,
    "high": 0.66,
    "critical": 1.0,
}
_REVERSIBILITY = {
    "low": 1.0,
    "medium": 0.75,
    "high": 0.4,
    "critical": 0.1,
}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def reversibility_for_risk(risk: str) -> float:
    return _REVERSIBILITY.get(str(risk or "").lower(), 0.5)


@dataclass(frozen=True)
class UtilityWeights:
    impact: float = 0.26
    mission: float = 0.13
    confidence: float = 0.18
    evidence: float = 0.12
    reversibility: float = 0.10
    memory: float = 0.09
    goal_alignment: float = 0.07
    reliability: float = 0.05
    risk: float = 0.20
    blast_radius: float = 0.12
    uncertainty: float = 0.10
    cost: float = 0.05
    forecast: float = 0.06
    admission_threshold: float = 35.0

    @property
    def positive_total(self) -> float:
        return sum((
            self.impact, self.mission, self.confidence, self.evidence,
            self.reversibility, self.memory, self.goal_alignment, self.reliability,
        ))

    def to_dict(self) -> Dict[str, float]:
        return {
            "impact": self.impact,
            "mission": self.mission,
            "confidence": self.confidence,
            "evidence": self.evidence,
            "reversibility": self.reversibility,
            "memory": self.memory,
            "goal_alignment": self.goal_alignment,
            "reliability": self.reliability,
            "risk": self.risk,
            "blast_radius": self.blast_radius,
            "uncertainty": self.uncertainty,
            "cost": self.cost,
            "forecast": self.forecast,
            "admission_threshold": self.admission_threshold,
        }


@dataclass(frozen=True)
class UtilityInput:
    impact_score: float
    mission_priority: float
    calibrated_confidence: float
    evidence_quality: float
    reversibility: float
    memory_success_rate: Optional[float]
    memory_sample_count: int
    goal_alignment: float
    risk: str
    blast_radius: int
    world_confidence: float
    cost: float = 0.0
    reliability: float = 0.5
    forecast_risk: float = 0.0
    exploration_bonus: float = 0.0


@dataclass(frozen=True)
class UtilityBreakdown:
    score: float
    expected_value: float
    penalties: float
    components: Dict[str, float] = field(default_factory=dict)
    rationale: str = ""
    admission: str = "shadow"
    admission_reason: Optional[str] = None
    version: str = UTILITY_MODEL_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "score": round(float(self.score), 6),
            "expected_value": round(float(self.expected_value), 6),
            "penalties": round(float(self.penalties), 6),
            "components": {
                key: round(float(value), 6) for key, value in sorted(self.components.items())
            },
            "rationale": self.rationale,
            "admission": self.admission,
            "admission_reason": self.admission_reason,
        }


class UtilityModel:
    def __init__(self, weights: Optional[UtilityWeights] = None) -> None:
        self.weights = weights or UtilityWeights()

    def score(
        self,
        value: UtilityInput,
        *,
        authoritative: bool = False,
    ) -> UtilityBreakdown:
        w = self.weights
        impact = _clamp(float(value.impact_score) / 100.0)
        mission = _clamp(float(value.mission_priority) / 100.0)
        confidence = _clamp(float(value.calibrated_confidence))
        evidence = _clamp(float(value.evidence_quality))
        reversibility = _clamp(float(value.reversibility))
        memory = self._memory_component(value.memory_success_rate, value.memory_sample_count)
        goal = _clamp(float(value.goal_alignment))
        risk = _RISK_SEVERITY.get(str(value.risk or "").lower(), 0.5)
        blast = _clamp(max(0, int(value.blast_radius) - 1) / 10.0)
        uncertainty = _clamp(1.0 - evidence)
        cost = _clamp(float(value.cost) / 100.0)
        reliability = _clamp(float(value.reliability))
        forecast_risk = _clamp(float(value.forecast_risk))
        world_uncertainty = _clamp(1.0 - float(value.world_confidence))
        exploration_bonus = max(0.0, min(3.0, float(value.exploration_bonus)))

        components = {
            "impact": w.impact * impact,
            "mission": w.mission * mission,
            "confidence": w.confidence * confidence,
            "evidence": w.evidence * evidence,
            "reversibility": w.reversibility * reversibility,
            "memory": w.memory * memory,
            "goal_alignment": w.goal_alignment * goal,
            "reliability": w.reliability * reliability,
        }
        expected_value = sum(components.values())
        penalties = (
            w.risk * risk
            + w.blast_radius * blast
            + w.uncertainty * max(uncertainty, world_uncertainty)
            + w.cost * cost
            + w.forecast * forecast_risk
        )
        score = max(0.0, min(100.0, (expected_value - penalties) * 100.0 + exploration_bonus))

        admission = "shadow"
        admission_reason = None
        if authoritative:
            if score < w.admission_threshold:
                admission = "rejected"
                admission_reason = "utility_below_threshold"
            elif evidence < 0.35 and risk >= 0.66:
                admission = "rejected"
                admission_reason = "weak_evidence_for_high_risk_action"
            else:
                admission = "admitted"

        return UtilityBreakdown(
            score=score,
            expected_value=expected_value,
            penalties=penalties,
            components=components,
            rationale=(
                f"utility={score:.1f}; expected={expected_value:.3f}; "
                f"penalties={penalties:.3f}; admission={admission}"
            ),
            admission=admission,
            admission_reason=admission_reason,
        )

    @staticmethod
    def _memory_component(success_rate: Optional[float], sample_count: int) -> float:
        if success_rate is None or sample_count <= 0:
            return 0.5
        confidence_in_memory = min(1.0, float(sample_count) / 10.0)
        return _clamp(0.5 + (float(success_rate) - 0.5) * confidence_in_memory)


__all__ = [
    "UTILITY_MODEL_VERSION",
    "UtilityWeights",
    "UtilityInput",
    "UtilityBreakdown",
    "UtilityModel",
    "reversibility_for_risk",
]
