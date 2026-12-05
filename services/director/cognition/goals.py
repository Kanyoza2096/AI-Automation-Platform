"""Measurable goal-gap detection for the Director.

Descriptive goals remain descriptive. A goal can only produce a candidate when
it declares a metric source/path, a numeric target, a direction and a
capability. The gap must be backed by a fresh, non-conflicting observation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Mapping, Optional, Tuple

from .world_model import WorldModel


@dataclass(frozen=True)
class GoalGap:
    goal_id: str
    goal_name: str
    sector: str
    metric_path: str
    metric_source: Optional[str]
    current_value: float
    target_value: float
    direction: str
    gap: float
    severity: float
    confidence: float
    evidence_source: Optional[str]
    observed_at: Optional[str]
    capability: str
    params: Dict[str, Any] = field(default_factory=dict)
    forecasted: bool = False
    forecast_horizon: int = 0
    forecast_value: Optional[float] = None
    forecast_confidence: float = 0.0
    priority: int = 50

    def to_dict(self) -> Dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "goal_name": self.goal_name,
            "sector": self.sector,
            "metric_path": self.metric_path,
            "metric_source": self.metric_source,
            "current_value": round(float(self.current_value), 6),
            "target_value": round(float(self.target_value), 6),
            "direction": self.direction,
            "gap": round(float(self.gap), 6),
            "severity": round(float(self.severity), 6),
            "confidence": round(float(self.confidence), 6),
            "evidence_source": self.evidence_source,
            "observed_at": self.observed_at,
            "capability": self.capability,
            "params": dict(self.params),
            "priority": int(self.priority),
        }


class GoalGapDetector:
    def detect(
        self,
        goals: Mapping[str, Any] | Iterable[Any],
        world_model: WorldModel,
        *,
        forecast_model: Any = None,
        forecast_horizon: int = 3,
    ) -> Tuple[GoalGap, ...]:
        items = goals.values() if isinstance(goals, Mapping) else goals
        gaps = []
        for goal in items or ():
            if not getattr(goal, "enabled", False):
                continue
            metric_path = getattr(goal, "metric_path", None)
            target_value = getattr(goal, "target_value", None)
            capability = getattr(goal, "capability", None)
            if not metric_path or target_value is None or not capability:
                continue
            try:
                target = float(target_value)
            except (TypeError, ValueError):
                continue
            sector = str(getattr(getattr(goal, "sector", None), "value", getattr(goal, "sector", "unknown")))
            resolution = world_model.resolve_metric(
                sector,
                str(metric_path),
                source=getattr(goal, "metric_source", None),
            )
            if resolution.value is None or resolution.conflict:
                continue
            if resolution.confidence < 0.5:
                continue
            if not any(sample.freshness == "fresh" for sample in resolution.samples):
                continue
            current = float(resolution.value)
            direction = str(getattr(goal, "direction", "min") or "min").lower()
            current_gap = None
            if direction == "max":
                if current > target:
                    current_gap = current - target
            else:
                if current < target:
                    current_gap = target - current
            if current_gap is not None:
                denominator = abs(target) if target != 0 else max(abs(current), 1.0)
                severity = min(1.0, abs(current_gap) / denominator)
                confidence = max(0.0, min(1.0, resolution.confidence * (0.6 + 0.4 * severity)))
                gaps.append(GoalGap(
                    goal_id=str(getattr(goal, "id", "")),
                    goal_name=str(getattr(goal, "name", "")),
                    sector=sector,
                    metric_path=str(metric_path),
                    metric_source=getattr(goal, "metric_source", None),
                    current_value=current,
                    target_value=target,
                    direction=direction,
                    gap=current_gap,
                    severity=severity,
                    confidence=confidence,
                    evidence_source=resolution.source,
                    observed_at=resolution.observed_at,
                    capability=str(capability),
                    params=dict(getattr(goal, "params", None) or {}),
                    priority=int(getattr(goal, "priority", 50) or 50),
                ))
                continue
            if forecast_model is None:
                continue
            forecast = forecast_model.forecast_metric(
                sector, str(metric_path), forecast_horizon,
            )
            if forecast is None or forecast.confidence < 0.5:
                continue
            predicted = float(forecast.predicted)
            forecast_gap = None
            if direction == "max":
                if predicted > target:
                    forecast_gap = predicted - target
            else:
                if predicted < target:
                    forecast_gap = target - predicted
            if forecast_gap is None:
                continue
            denominator = abs(target) if target != 0 else max(abs(predicted), 1.0)
            severity = min(1.0, abs(forecast_gap) / denominator)
            confidence = max(0.0, min(
                1.0,
                resolution.confidence * forecast.confidence * (0.5 + 0.3 * severity),
            ))
            gaps.append(GoalGap(
                goal_id=str(getattr(goal, "id", "")),
                goal_name=str(getattr(goal, "name", "")),
                sector=sector,
                metric_path=str(metric_path),
                metric_source=getattr(goal, "metric_source", None),
                current_value=current,
                target_value=target,
                direction=direction,
                gap=forecast_gap,
                severity=severity,
                confidence=confidence,
                evidence_source=resolution.source,
                observed_at=resolution.observed_at,
                capability=str(capability),
                params=dict(getattr(goal, "params", None) or {}),
                priority=int(getattr(goal, "priority", 50) or 50),
                forecasted=True,
                forecast_horizon=int(forecast_horizon),
                forecast_value=predicted,
                forecast_confidence=float(forecast.confidence),
            ))
        gaps.sort(key=lambda gap: (-gap.severity, -gap.priority, gap.goal_id))
        return tuple(gaps)


__all__ = [
    "GoalGap",
    "GoalGapDetector",
]
