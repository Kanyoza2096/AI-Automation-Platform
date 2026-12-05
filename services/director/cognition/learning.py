"""Online utility-weight learning from verified Director outcomes.

The learner is deliberately bounded and interpretable. It compares feature
values on successful versus unsuccessful outcomes and nudges each utility
weight by a capped multiplier. It never changes authority, thresholds or
execution behavior; it only changes the ranking inputs the engine exposes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, Mapping, Tuple

from .utility import UtilityWeights

UTILITY_LEARNING_VERSION = "director-utility-learning-v2.0"

POSITIVE_FEATURES: Tuple[str, ...] = (
    "impact",
    "mission",
    "confidence",
    "evidence",
    "reversibility",
    "memory",
    "goal_alignment",
    "reliability",
)
PENALTY_FEATURES: Tuple[str, ...] = (
    "risk",
    "blast_radius",
    "uncertainty",
    "cost",
    "forecast_risk",
)
FEATURES: Tuple[str, ...] = POSITIVE_FEATURES + PENALTY_FEATURES

_SUCCESS_OUTCOMES = {"verified"}
_FAILURE_OUTCOMES = {"ineffective", "failed"}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


@dataclass
class _FeatureStats:
    success_sum: float = 0.0
    failure_sum: float = 0.0
    successes: int = 0
    failures: int = 0

    @property
    def total(self) -> int:
        return self.successes + self.failures

    @property
    def success_mean(self) -> float:
        return self.success_sum / self.successes if self.successes else 0.0

    @property
    def failure_mean(self) -> float:
        return self.failure_sum / self.failures if self.failures else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "successes": self.successes,
            "failures": self.failures,
            "success_mean": round(self.success_mean, 6),
            "failure_mean": round(self.failure_mean, 6),
        }


@dataclass(frozen=True)
class LearnedWeights:
    version: str
    sample_count: int
    updated: bool
    multipliers: Dict[str, float]
    weights: Dict[str, float]
    feature_samples: Dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "sample_count": int(self.sample_count),
            "updated": bool(self.updated),
            "multipliers": {
                key: round(float(value), 6) for key, value in sorted(self.multipliers.items())
            },
            "weights": {
                key: round(float(value), 6) for key, value in sorted(self.weights.items())
            },
            "feature_samples": dict(sorted(self.feature_samples.items())),
        }


class UtilityWeightLearner:
    """Bounded online learner for utility feature weights."""

    def __init__(
        self,
        base_weights: UtilityWeights | None = None,
        *,
        learning_rate: float = 0.35,
        min_feature_samples: int = 10,
        min_total_samples: int = 8,
    ) -> None:
        self.base_weights = base_weights or UtilityWeights()
        self.learning_rate = max(0.0, min(1.0, float(learning_rate)))
        self.min_feature_samples = max(3, int(min_feature_samples))
        self.min_total_samples = max(3, int(min_total_samples))
        self._stats: Dict[str, _FeatureStats] = {key: _FeatureStats() for key in FEATURES}
        self._sample_count = 0

    def reset(self) -> None:
        self._stats = {key: _FeatureStats() for key in FEATURES}
        self._sample_count = 0

    def observe(self, record: Any) -> bool:
        outcome = str(getattr(record, "outcome", "") or "")
        if outcome in _SUCCESS_OUTCOMES:
            success = True
        elif outcome in _FAILURE_OUTCOMES:
            success = False
        else:
            return False
        features = getattr(record, "utility_features", None)
        if not isinstance(features, Mapping):
            return False
        observed = False
        for key in FEATURES:
            value = features.get(key)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            stats = self._stats[key]
            if success:
                stats.success_sum += float(value)
                stats.successes += 1
            else:
                stats.failure_sum += float(value)
                stats.failures += 1
            observed = True
        if observed:
            self._sample_count += 1
        return observed

    def rebuild(self, records: Iterable[Mapping[str, Any]]) -> int:
        self.reset()
        loaded = 0
        for raw in records or ():
            try:
                outcome = str(raw.get("outcome") or "")
                if outcome not in _SUCCESS_OUTCOMES | _FAILURE_OUTCOMES:
                    continue
                features = raw.get("utility_features")
                if not isinstance(features, Mapping):
                    continue
                from .memory import OutcomeRecord
                record = OutcomeRecord.from_dict(raw)
                if self.observe(record):
                    loaded += 1
            except Exception:
                continue
        return loaded

    def _multipliers(self) -> Dict[str, float]:
        multipliers: Dict[str, float] = {}
        for key, stats in self._stats.items():
            if self._sample_count < self.min_total_samples or stats.total < self.min_feature_samples:
                multipliers[key] = 1.0
                continue
            if stats.successes == 0 or stats.failures == 0:
                multipliers[key] = 1.0
                continue
            if key in PENALTY_FEATURES:
                lift = stats.failure_mean - stats.success_mean
            else:
                lift = stats.success_mean - stats.failure_mean
            multipliers[key] = round(
                _clamp(1.0 + self.learning_rate * lift, 0.6, 1.4), 6,
            )
        return multipliers

    def weights(self) -> UtilityWeights:
        base = self.base_weights
        multipliers = self._multipliers()
        positive = {
            key: getattr(base, key) * multipliers.get(key, 1.0)
            for key in POSITIVE_FEATURES
        }
        total = sum(positive.values()) or 1.0
        target_total = base.positive_total or 1.0
        positive = {
            key: value * target_total / total for key, value in positive.items()
        }
        penalties = {
            key: _clamp(
                getattr(base, "forecast" if key == "forecast_risk" else key)
                * multipliers.get(key, 1.0),
                0.01,
                0.40,
            )
            for key in PENALTY_FEATURES
        }
        return UtilityWeights(
            impact=positive["impact"],
            mission=positive["mission"],
            confidence=positive["confidence"],
            evidence=positive["evidence"],
            reversibility=positive["reversibility"],
            memory=positive["memory"],
            goal_alignment=positive["goal_alignment"],
            reliability=positive["reliability"],
            risk=penalties["risk"],
            blast_radius=penalties["blast_radius"],
            uncertainty=penalties["uncertainty"],
            cost=penalties["cost"],
            forecast=penalties["forecast_risk"],
            admission_threshold=base.admission_threshold,
        )

    def snapshot(self) -> LearnedWeights:
        multipliers = self._multipliers()
        return LearnedWeights(
            version=UTILITY_LEARNING_VERSION,
            sample_count=self._sample_count,
            updated=any(abs(value - 1.0) > 1e-9 for value in multipliers.values()),
            multipliers=multipliers,
            weights=self.weights().to_dict(),
            feature_samples={key: stats.total for key, stats in self._stats.items()},
        )


__all__ = [
    "UTILITY_LEARNING_VERSION",
    "FEATURES",
    "POSITIVE_FEATURES",
    "PENALTY_FEATURES",
    "LearnedWeights",
    "UtilityWeightLearner",
]
