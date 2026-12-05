"""Lightweight forecasting for Director health and metric trajectories.

The forecaster is intentionally simple and deterministic: bounded histories,
linear trend estimates and explicit confidence. It gives the control plane a
short-horizon warning signal without pretending to be a full time-series or
causal model.
"""

from __future__ import annotations

import math

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Deque, Dict, Iterable, Mapping, Optional, Tuple

FORECAST_VERSION = "director-forecast-v2.0"

_STATUS_RISK = {
    "nominal": 0.0,
    "healthy": 0.0,
    "ok": 0.0,
    "ready": 0.0,
    "degraded": 0.5,
    "critical": 0.9,
    "offline": 1.0,
    "unknown": 0.7,
}


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


def _slope(values: Iterable[float]) -> float:
    points = list(values)
    if len(points) < 2:
        return 0.0
    n = len(points)
    mean_x = (n - 1) / 2.0
    mean_y = sum(points) / n
    denominator = sum((index - mean_x) ** 2 for index in range(n))
    if denominator == 0:
        return 0.0
    return sum(
        (index - mean_x) * (value - mean_y)
        for index, value in enumerate(points)
    ) / denominator


@dataclass(frozen=True)
class MetricForecast:
    sector: str
    path: str
    current: float
    predicted: float
    slope: float
    samples: int
    confidence: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sector": self.sector,
            "path": self.path,
            "current": round(float(self.current), 6),
            "predicted": round(float(self.predicted), 6),
            "slope": round(float(self.slope), 6),
            "samples": int(self.samples),
            "confidence": round(float(self.confidence), 6),
        }


@dataclass(frozen=True)
class ForecastReport:
    horizon: int
    health_samples: int
    current_health: Optional[float]
    predicted_health: Optional[float]
    trend: float
    direction: str
    health_risk: float
    confidence: float
    sector_risk: Dict[str, float] = field(default_factory=dict)
    metrics: Tuple[MetricForecast, ...] = ()
    health_last_observed_at: Optional[str] = None
    version: str = FORECAST_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "horizon": int(self.horizon),
            "health_samples": int(self.health_samples),
            "current_health": (
                round(float(self.current_health), 6)
                if self.current_health is not None else None
            ),
            "predicted_health": (
                round(float(self.predicted_health), 6)
                if self.predicted_health is not None else None
            ),
            "trend": round(float(self.trend), 6),
            "direction": self.direction,
            "health_risk": round(float(self.health_risk), 6),
            "confidence": round(float(self.confidence), 6),
            "health_last_observed_at": self.health_last_observed_at,
            "sector_risk": {
                key: round(float(value), 6)
                for key, value in sorted(self.sector_risk.items())
            },
            "metrics": [metric.to_dict() for metric in self.metrics[:12]],
        }


class ForecastModel:
    def __init__(
        self,
        *,
        max_health_points: int = 240,
        max_metric_keys: int = 200,
        max_metric_points: int = 120,
    ) -> None:
        self.max_health_points = max(2, int(max_health_points))
        self.max_metric_keys = max(1, int(max_metric_keys))
        self.max_metric_points = max(2, int(max_metric_points))
        self.health_history: Deque[Tuple[datetime, float, Dict[str, str]]] = deque(
            maxlen=self.max_health_points,
        )
        self.metric_history: Dict[Tuple[str, str], Deque[Tuple[datetime, float]]] = {}

    def reset(self) -> None:
        self.health_history.clear()
        self.metric_history.clear()

    def restore_health_history(
        self,
        samples: Iterable[Mapping[str, Any]],
    ) -> int:
        """Restore bounded health history from persisted Director trace evidence.

        A trace records the timestamp and health value for the observation used
        by its forecast. Repeated traces may reference the same observation
        (for example, an advisory manual assessment), so timestamps are
        normalized and deduplicated before restoring the chronological deque.
        No new observation timestamps or health values are synthesized.
        """
        restored: Dict[datetime, Tuple[float, Dict[str, str]]] = {}
        for sample in samples or ():
            if not isinstance(sample, Mapping):
                continue
            raw_stamp = sample.get("observed_at")
            raw_score = sample.get("health_score")
            if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                continue
            try:
                stamp = datetime.fromisoformat(
                    str(raw_stamp).replace("Z", "+00:00")
                )
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                stamp = stamp.astimezone(timezone.utc)
                score = float(raw_score)
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(score) or not 0.0 <= score <= 100.0:
                continue

            raw_sectors = sample.get("sectors")
            sectors: Dict[str, str] = {}
            if isinstance(raw_sectors, Mapping):
                for sector, belief in raw_sectors.items():
                    status = (
                        belief.get("status")
                        if isinstance(belief, Mapping)
                        else getattr(belief, "status", belief)
                    )
                    if hasattr(status, "value"):
                        status = status.value
                    status_text = str(status or "unknown").strip().lower()
                    sectors[str(sector)] = status_text or "unknown"

            # Input order is oldest-to-newest at the call site. On duplicate
            # timestamps, the newest persisted trace wins deterministically.
            restored[stamp] = (score, sectors)

        self.health_history.clear()
        for stamp, (score, sectors) in sorted(restored.items(), key=lambda item: item[0]):
            self.health_history.append((stamp, score, sectors))
        return len(self.health_history)

    def observe(
        self,
        world_model: Any,
        health: Mapping[str, Any],
        now: Optional[datetime] = None,
    ) -> None:
        stamp = now or datetime.now(timezone.utc)
        score = health.get("score") if isinstance(health, Mapping) else None
        sectors = {}
        for sector, belief in (getattr(world_model, "sectors", {}) or {}).items():
            sectors[str(sector)] = str(getattr(belief, "status", "unknown"))
        if isinstance(score, (int, float)) and not isinstance(score, bool):
            self.health_history.append((stamp, float(score), sectors))

        for sample in getattr(world_model, "metric_samples", ()) or ():
            value = getattr(sample, "value", None)
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                continue
            key = (str(getattr(sample, "sector", "unknown")), str(getattr(sample, "path", "")))
            history = self.metric_history.get(key)
            if history is None:
                if len(self.metric_history) >= self.max_metric_keys:
                    self.metric_history.pop(next(iter(self.metric_history)))
                history = deque(maxlen=self.max_metric_points)
                self.metric_history[key] = history
            history.append((stamp, float(value)))

    def forecast(self, horizon: int = 3) -> ForecastReport:
        horizon = max(1, int(horizon))
        scores = [point[1] for point in self.health_history]
        current = scores[-1] if scores else None
        trend = _slope(scores[-20:]) if len(scores) >= 2 else 0.0
        predicted = None
        if current is not None:
            predicted = _clamp(current + trend * horizon, 0.0, 100.0)
        if trend > 0.75:
            direction = "improving"
        elif trend < -0.75:
            direction = "declining"
        else:
            direction = "stable"
        health_risk = 0.0
        if predicted is not None:
            health_risk = _clamp((90.0 - predicted) / 60.0)
        confidence = 0.0
        if scores:
            confidence = min(1.0, len(scores) / 8.0)
            confidence *= 1.0 if current is not None else 0.0
        sector_risk: Dict[str, float] = {}
        if self.health_history:
            for sector, status in self.health_history[-1][2].items():
                sector_risk[sector] = _STATUS_RISK.get(str(status).lower(), 0.6)
        metrics = tuple(
            metric for metric in (
                self._metric_forecast(sector, path, horizon)
                for sector, path in sorted(self.metric_history)
            ) if metric is not None
        )
        return ForecastReport(
            horizon=horizon,
            health_samples=len(scores),
            current_health=current,
            predicted_health=predicted,
            trend=trend,
            direction=direction,
            health_risk=health_risk,
            confidence=confidence,
            sector_risk=sector_risk,
            metrics=metrics,
            health_last_observed_at=(
                self.health_history[-1][0].isoformat()
                if self.health_history else None
            ),
        )

    def forecast_metric(
        self,
        sector: str,
        path: str,
        horizon: int = 3,
    ) -> Optional[MetricForecast]:
        return self._metric_forecast(sector, path, max(1, int(horizon)))

    def _metric_forecast(
        self,
        sector: str,
        path: str,
        horizon: int,
    ) -> Optional[MetricForecast]:
        history = self.metric_history.get((str(sector), str(path)))
        if not history:
            return None
        values = [value for _, value in history]
        current = values[-1]
        slope = _slope(values[-20:]) if len(values) >= 2 else 0.0
        predicted = current + slope * horizon
        confidence = min(1.0, len(values) / 6.0)
        return MetricForecast(
            sector=str(sector),
            path=str(path),
            current=current,
            predicted=predicted,
            slope=slope,
            samples=len(values),
            confidence=confidence,
        )

    def sector_risk(self, sector: str) -> float:
        report = self.forecast(horizon=1)
        return report.sector_risk.get(str(sector), 0.0)


__all__ = [
    "FORECAST_VERSION",
    "MetricForecast",
    "ForecastReport",
    "ForecastModel",
]
