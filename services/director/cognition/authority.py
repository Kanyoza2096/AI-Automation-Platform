"""Bounded adaptive authority for the Director cognition control plane.

The governor converts calibration and recent decision-quality evidence into an
explicit authority decision. It never executes capabilities. Operator modes
remain the ceiling: ``enforce`` is unconditional, while ``adaptive`` can only
promote when calibration is ready and prior decision quality is acceptable.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional

from .calibration import CalibrationReport
from .forecast import ForecastReport
from .meta import DecisionQualityReport

AUTHORITY_VERSION = "director-authority-v1.0"
AUTHORITY_MODES = {"off", "shadow", "enforce", "adaptive"}


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(low, min(high, value))


@dataclass(frozen=True)
class AuthorityDecision:
    configured_mode: str
    effective_mode: str
    authoritative: bool
    calibration_readiness: str
    calibration_samples: int
    expected_calibration_error: Optional[float]
    prior_decision_confidence: Optional[float]
    forecast_risk: Optional[float]
    forecast_ready: bool
    forecast_samples: int
    forecast_confidence: Optional[float]
    promotion_streak: int
    required_promotion_cycles: int
    demotion_reason: Optional[str]
    operator_override: bool
    rationale: str
    version: str = AUTHORITY_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "configured_mode": self.configured_mode,
            "effective_mode": self.effective_mode,
            "authoritative": bool(self.authoritative),
            "calibration_readiness": self.calibration_readiness,
            "calibration_samples": int(self.calibration_samples),
            "expected_calibration_error": (
                round(float(self.expected_calibration_error), 6)
                if self.expected_calibration_error is not None else None
            ),
            "prior_decision_confidence": (
                round(float(self.prior_decision_confidence), 6)
                if self.prior_decision_confidence is not None else None
            ),
            "forecast_risk": (
                round(float(self.forecast_risk), 6)
                if self.forecast_risk is not None else None
            ),
            "forecast_ready": bool(self.forecast_ready),
            "forecast_samples": int(self.forecast_samples),
            "forecast_confidence": (
                round(float(self.forecast_confidence), 6)
                if self.forecast_confidence is not None else None
            ),
            "promotion_streak": int(self.promotion_streak),
            "required_promotion_cycles": int(self.required_promotion_cycles),
            "demotion_reason": self.demotion_reason,
            "operator_override": bool(self.operator_override),
            "rationale": self.rationale,
        }


class AuthorityGovernor:
    """Promote or demote utility authority from bounded, inspectable evidence."""

    def __init__(
        self,
        *,
        required_promotion_cycles: Optional[int] = None,
        min_decision_confidence: Optional[float] = None,
        max_forecast_risk: Optional[float] = None,
    ) -> None:
        self.required_promotion_cycles = (
            max(1, int(required_promotion_cycles))
            if required_promotion_cycles is not None
            else _env_int("KDO_DIRECTOR_ADAPTIVE_PROMOTION_CYCLES", 3, 1, 20)
        )
        self.min_decision_confidence = (
            max(0.0, min(1.0, float(min_decision_confidence)))
            if min_decision_confidence is not None
            else _env_float("KDO_DIRECTOR_ADAPTIVE_MIN_DECISION_CONFIDENCE", 0.35, 0.0, 1.0)
        )
        self.max_forecast_risk = (
            max(0.0, min(1.0, float(max_forecast_risk)))
            if max_forecast_risk is not None
            else _env_float("KDO_DIRECTOR_ADAPTIVE_MAX_FORECAST_RISK", 0.80, 0.0, 1.0)
        )
        self._ready_streak = 0

    def reset(self) -> None:
        self._ready_streak = 0

    def restore(self, state: Mapping[str, Any]) -> int:
        """Restore the bounded promotion streak from durable evidence."""
        try:
            streak = int(state.get("promotion_streak") or 0)
        except (TypeError, ValueError, AttributeError):
            streak = 0
        self._ready_streak = max(0, min(self.required_promotion_cycles, streak))
        return self._ready_streak

    def describe(self) -> Dict[str, Any]:
        return {
            "required_promotion_cycles": self.required_promotion_cycles,
            "promotion_streak": self._ready_streak,
            "min_decision_confidence": self.min_decision_confidence,
            "max_forecast_risk": self.max_forecast_risk,
            "demotion_target": "shadow",
        }

    @staticmethod
    def _normalize_mode(mode: str) -> str:
        normalized = str(mode or "shadow").strip().lower()
        return normalized if normalized in AUTHORITY_MODES else "shadow"

    def decide(
        self,
        configured_mode: str,
        calibration: CalibrationReport,
        *,
        prior_meta: Optional[DecisionQualityReport] = None,
        forecast: Optional[ForecastReport] = None,
        advance_hysteresis: bool = True,
    ) -> AuthorityDecision:
        mode = self._normalize_mode(configured_mode)
        readiness = str(calibration.readiness)
        samples = int(calibration.sample_count)
        ece = calibration.expected_calibration_error
        prior_confidence = (
            float(prior_meta.decision_confidence) if prior_meta is not None else None
        )
        forecast_samples = max(0, int(getattr(forecast, "health_samples", 0) or 0)) if forecast is not None else 0
        raw_forecast_confidence = getattr(forecast, "confidence", None) if forecast is not None else None
        try:
            forecast_confidence = (
                float(raw_forecast_confidence)
                if raw_forecast_confidence is not None else None
            )
        except (TypeError, ValueError):
            forecast_confidence = None
        raw_forecast_risk = getattr(forecast, "health_risk", None) if forecast is not None else None
        try:
            forecast_risk = float(raw_forecast_risk) if raw_forecast_risk is not None else None
        except (TypeError, ValueError):
            forecast_risk = None
        min_forecast_samples = _env_int(
            "KDO_DIRECTOR_ADAPTIVE_MIN_FORECAST_SAMPLES", 2, 2, 100
        )
        min_forecast_confidence = _env_float(
            "KDO_DIRECTOR_ADAPTIVE_MIN_FORECAST_CONFIDENCE", 0.25, 0.0, 1.0
        )
        raw_forecast_observed_at = (
            getattr(forecast, "health_last_observed_at", None)
            if forecast is not None else None
        )
        forecast_fresh = False
        try:
            parsed_forecast_time = datetime.fromisoformat(
                str(raw_forecast_observed_at).replace("Z", "+00:00")
            )
            if parsed_forecast_time.tzinfo is None:
                parsed_forecast_time = parsed_forecast_time.replace(tzinfo=timezone.utc)
            forecast_age_seconds = (
                datetime.now(timezone.utc) - parsed_forecast_time.astimezone(timezone.utc)
            ).total_seconds()
            max_forecast_age = _env_int(
                "KDO_DIRECTOR_ADAPTIVE_MAX_FORECAST_AGE_SECONDS", 300, 30, 86400
            )
            forecast_fresh = -30.0 <= forecast_age_seconds <= max_forecast_age
        except (TypeError, ValueError, OverflowError):
            forecast_fresh = False
        forecast_ready = bool(
            forecast is not None
            and forecast_samples >= min_forecast_samples
            and forecast_confidence is not None
            and forecast_confidence > 0.0
            and min_forecast_confidence <= forecast_confidence <= 1.0
            and forecast_fresh
            and forecast_risk is not None
            and 0.0 <= forecast_risk <= 1.0
            and getattr(forecast, "current_health", None) is not None
            and getattr(forecast, "predicted_health", None) is not None
        )
        if not forecast_ready:
            # A missing/empty forecast is unknown evidence, never zero risk.
            forecast_risk = None

        def decision(
            *,
            effective_mode: str,
            authoritative: bool,
            reason: Optional[str],
            rationale: str,
            operator_override: bool = False,
            promotion_streak: Optional[int] = None,
        ) -> AuthorityDecision:
            return AuthorityDecision(
                configured_mode=mode,
                effective_mode=effective_mode,
                authoritative=authoritative,
                calibration_readiness=readiness,
                calibration_samples=samples,
                expected_calibration_error=ece,
                prior_decision_confidence=prior_confidence,
                forecast_risk=forecast_risk,
                forecast_ready=forecast_ready,
                forecast_samples=forecast_samples,
                forecast_confidence=forecast_confidence,
                promotion_streak=(
                    self._ready_streak if promotion_streak is None else promotion_streak
                ),
                required_promotion_cycles=self.required_promotion_cycles,
                demotion_reason=reason,
                operator_override=operator_override,
                rationale=rationale,
            )

        if mode == "off":
            if advance_hysteresis:
                self._ready_streak = 0
            return decision(
                effective_mode="observe",
                authoritative=False,
                reason="control_plane_off",
                rationale="Cognition is observing only; utility ranking is not applied.",
            )
        if mode == "shadow":
            if advance_hysteresis:
                self._ready_streak = 0
            return decision(
                effective_mode="advise",
                authoritative=False,
                reason="operator_shadow",
                rationale="Operator selected shadow mode; utility ranking remains advisory.",
            )
        if mode == "enforce":
            if advance_hysteresis:
                self._ready_streak = 0
            return decision(
                effective_mode="enforce",
                authoritative=True,
                reason=None,
                rationale="Operator explicitly enforced utility authority.",
                operator_override=True,
            )

        if readiness != "ready":
            if advance_hysteresis:
                self._ready_streak = 0
            return decision(
                effective_mode="advise",
                authoritative=False,
                reason=f"calibration_{readiness}",
                rationale=(
                    f"Calibration is {readiness} with {samples} verified samples; "
                    "adaptive authority remains advisory."
                ),
            )
        if not forecast_ready:
            if advance_hysteresis:
                self._ready_streak = 0
            return decision(
                effective_mode="advise",
                authoritative=False,
                reason="forecast_not_ready",
                rationale=(
                    f"Forecast evidence is not ready ({forecast_samples} health samples, "
                    f"confidence {forecast_confidence}); adaptive authority remains advisory."
                ),
            )
        if (
            prior_confidence is not None
            and prior_confidence < self.min_decision_confidence
        ):
            if advance_hysteresis:
                self._ready_streak = 0
            return decision(
                effective_mode="advise",
                authoritative=False,
                reason="prior_decision_confidence_below_floor",
                rationale=(
                    f"Prior decision confidence {prior_confidence:.3f} is below the "
                    f"adaptive floor {self.min_decision_confidence:.3f}; demoting to advisory."
                ),
            )
        if forecast_risk > self.max_forecast_risk:
            if advance_hysteresis:
                self._ready_streak = 0
            return decision(
                effective_mode="advise",
                authoritative=False,
                reason="forecast_risk_above_ceiling",
                rationale=(
                    f"Forecast health risk {forecast_risk:.3f} exceeds the adaptive "
                    f"ceiling {self.max_forecast_risk:.3f}; demoting to advisory."
                ),
            )

        if not advance_hysteresis:
            return decision(
                effective_mode="advise",
                authoritative=False,
                reason="assessment_only_does_not_advance_hysteresis",
                rationale=(
                    "This diagnostic assessment reports adaptive readiness without "
                    "advancing or resetting the promotion streak; only governed runtime "
                    "cycles count toward promotion."
                ),
                promotion_streak=self._ready_streak,
            )

        self._ready_streak += 1
        if self._ready_streak < self.required_promotion_cycles:
            return decision(
                effective_mode="advise",
                authoritative=False,
                reason="promotion_hysteresis",
                rationale=(
                    f"Calibration is ready, but promotion requires "
                    f"{self.required_promotion_cycles} consecutive ready cycles "
                    f"({self._ready_streak} observed)."
                ),
            )
        return decision(
            effective_mode="enforce",
            authoritative=True,
            reason=None,
            rationale=(
                f"Adaptive authority promoted after {self._ready_streak} ready "
                f"cycle(s) with {samples} verified calibration samples."
            ),
        )


__all__ = [
    "AUTHORITY_VERSION",
    "AUTHORITY_MODES",
    "AuthorityDecision",
    "AuthorityGovernor",
]
