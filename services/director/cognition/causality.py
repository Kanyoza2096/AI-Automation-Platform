"""Outcome attribution for Director decisions.

This is evidence-linked attribution, not a claim of formal causality. It
compares observed success rates across capabilities, evidence states and risk
classes so the engine can expose which factors are associated with outcomes
and use a capability reliability prior in utility scoring.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

ATTRIBUTION_VERSION = "director-attribution-v2.0"
_TERMINAL_OUTCOMES = {"verified", "ineffective", "failed"}


def _value(item: Any, key: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        return item.get(key, default)
    return getattr(item, key, default)


@dataclass(frozen=True)
class AttributionGroup:
    key: str
    samples: int
    successes: int
    failures: int
    success_rate: float
    lift: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "samples": int(self.samples),
            "successes": int(self.successes),
            "failures": int(self.failures),
            "success_rate": round(float(self.success_rate), 6),
            "lift": round(float(self.lift), 6),
        }


@dataclass(frozen=True)
class AttributionReport:
    sample_count: int
    baseline_success_rate: Optional[float]
    capabilities: Tuple[AttributionGroup, ...] = ()
    evidence_states: Tuple[AttributionGroup, ...] = ()
    risks: Tuple[AttributionGroup, ...] = ()
    confidence_gap: Optional[float] = None
    top_drivers: Tuple[Dict[str, Any], ...] = ()
    recommendations: Tuple[str, ...] = ()
    method: str = "outcome_lift"
    version: str = ATTRIBUTION_VERSION

    def capability_reliability(self, capability: str, default: float = 0.5) -> float:
        for group in self.capabilities:
            if group.key == capability and group.samples >= 3:
                return group.success_rate
        if self.baseline_success_rate is not None:
            return self.baseline_success_rate
        return default

    def evidence_reliability(self, evidence_state: str, default: float = 0.5) -> float:
        for group in self.evidence_states:
            if group.key == evidence_state and group.samples >= 3:
                return group.success_rate
        return default

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "method": self.method,
            "sample_count": int(self.sample_count),
            "baseline_success_rate": (
                round(float(self.baseline_success_rate), 6)
                if self.baseline_success_rate is not None else None
            ),
            "confidence_gap": (
                round(float(self.confidence_gap), 6)
                if self.confidence_gap is not None else None
            ),
            "capabilities": [group.to_dict() for group in self.capabilities[:12]],
            "evidence_states": [group.to_dict() for group in self.evidence_states[:8]],
            "risks": [group.to_dict() for group in self.risks[:8]],
            "top_drivers": [dict(item) for item in self.top_drivers[:8]],
            "recommendations": list(self.recommendations[:6]),
        }


class OutcomeAttributor:
    def analyze(self, records: Iterable[Any]) -> AttributionReport:
        terminal: List[Any] = []
        for record in records or ():
            outcome = str(_value(record, "outcome", "") or "")
            if outcome in _TERMINAL_OUTCOMES:
                terminal.append(record)
        if not terminal:
            return AttributionReport(sample_count=0, baseline_success_rate=None)

        successes = sum(1 for record in terminal if _value(record, "outcome") == "verified")
        baseline = (successes + 1.0) / (len(terminal) + 2.0)
        capabilities = self._groups(terminal, "capability", baseline)
        evidence_states = self._groups(terminal, "evidence_state", baseline)
        risks = self._groups(terminal, "risk", baseline)

        raw_success = [
            float(_value(record, "raw_confidence", 0.0) or 0.0)
            for record in terminal if _value(record, "outcome") == "verified"
        ]
        raw_failure = [
            float(_value(record, "raw_confidence", 0.0) or 0.0)
            for record in terminal if _value(record, "outcome") != "verified"
        ]
        confidence_gap = None
        if raw_success or raw_failure:
            mean_success = sum(raw_success) / len(raw_success) if raw_success else 0.0
            mean_failure = sum(raw_failure) / len(raw_failure) if raw_failure else 0.0
            confidence_gap = mean_success - mean_failure

        drivers: List[Dict[str, Any]] = []
        for dimension, groups in (
            ("capability", capabilities),
            ("evidence", evidence_states),
            ("risk", risks),
        ):
            for group in groups:
                if group.samples < 3:
                    continue
                drivers.append({
                    "dimension": dimension,
                    "key": group.key,
                    "samples": group.samples,
                    "success_rate": round(group.success_rate, 6),
                    "lift": round(group.lift, 6),
                    "weight": round(abs(group.lift) * (group.samples ** 0.5), 6),
                })
        drivers.sort(key=lambda item: (-item["weight"], item["dimension"], item["key"]))

        recommendations: List[str] = []
        for group in capabilities:
            if group.samples >= 3 and group.lift <= -0.20:
                recommendations.append(
                    f"Capability '{group.key}' underperforms by {abs(group.lift):.0%}; "
                    "require stronger evidence or reduce its utility prior."
                )
        for group in evidence_states:
            if group.samples >= 3 and group.lift <= -0.20:
                recommendations.append(
                    f"Evidence state '{group.key}' underperforms; prefer fresher evidence."
                )
        for group in risks:
            if group.samples >= 3 and group.key in {"high", "critical"} and group.lift <= -0.20:
                recommendations.append(
                    f"Risk class '{group.key}' has a negative outcome lift; increase review."
                )

        return AttributionReport(
            sample_count=len(terminal),
            baseline_success_rate=baseline,
            capabilities=capabilities,
            evidence_states=evidence_states,
            risks=risks,
            confidence_gap=confidence_gap,
            top_drivers=tuple(drivers[:8]),
            recommendations=tuple(recommendations[:6]),
        )

    @staticmethod
    def _groups(records: Iterable[Any], field_name: str, baseline: float) -> Tuple[AttributionGroup, ...]:
        counts: Dict[str, List[int]] = {}
        for record in records:
            key = str(_value(record, field_name, "unknown") or "unknown")
            bucket = counts.setdefault(key, [0, 0])
            bucket[0] += 1
            if _value(record, "outcome") == "verified":
                bucket[1] += 1
        groups = []
        for key, (samples, successes) in counts.items():
            rate = (successes + 1.0) / (samples + 2.0)
            groups.append(AttributionGroup(
                key=key,
                samples=samples,
                successes=successes,
                failures=samples - successes,
                success_rate=rate,
                lift=rate - baseline,
            ))
        groups.sort(key=lambda group: (-group.samples, group.key))
        return tuple(groups)


__all__ = [
    "ATTRIBUTION_VERSION",
    "AttributionGroup",
    "AttributionReport",
    "OutcomeAttributor",
]
