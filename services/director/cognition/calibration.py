"""Confidence calibration and evaluation for Director decisions.

Only independently verified outcomes (VERIFIED / INEFFECTIVE) feed this
calibrator. Until enough samples exist the calibrated value stays close to the
raw estimate and the control plane remains in shadow mode.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, Iterable, List, Mapping, Optional, Tuple

CALIBRATION_VERSION = "director-calibration-v2.0"
SCOPED_CALIBRATION_VERSION = "director-calibration-scoped-v2.0"
_MIN_BUCKET_SAMPLES = 5
_READY_SAMPLES = 50
_MIN_SAMPLES = 20
_MAX_ECE = 0.12


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, float(value)))


@dataclass
class CalibrationBucket:
    lower: float
    upper: float
    total: int = 0
    successes: int = 0
    sum_raw: float = 0.0

    @property
    def success_rate(self) -> float:
        return (self.successes + 1.0) / (self.total + 2.0)

    @property
    def mean_raw(self) -> float:
        return self.sum_raw / self.total if self.total else 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "lower": round(self.lower, 3),
            "upper": round(self.upper, 3),
            "total": self.total,
            "successes": self.successes,
            "success_rate": round(self.success_rate, 6),
            "mean_raw": round(self.mean_raw, 6),
        }


@dataclass(frozen=True)
class CalibrationResult:
    raw: float
    value: float
    state: str
    bucket_samples: int
    bucket_success_rate: Optional[float]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "raw": round(float(self.raw), 6),
            "value": round(float(self.value), 6),
            "state": self.state,
            "bucket_samples": int(self.bucket_samples),
            "bucket_success_rate": (
                round(float(self.bucket_success_rate), 6)
                if self.bucket_success_rate is not None else None
            ),
        }


@dataclass(frozen=True)
class CalibrationReport:
    sample_count: int
    brier_score: Optional[float]
    expected_calibration_error: Optional[float]
    readiness: str
    buckets: Tuple[Dict[str, Any], ...] = ()
    version: str = CALIBRATION_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "sample_count": int(self.sample_count),
            "brier_score": (
                round(float(self.brier_score), 6)
                if self.brier_score is not None else None
            ),
            "expected_calibration_error": (
                round(float(self.expected_calibration_error), 6)
                if self.expected_calibration_error is not None else None
            ),
            "readiness": self.readiness,
            "buckets": list(self.buckets),
        }


class ConfidenceCalibrator:
    def __init__(self, max_samples: int = 5000) -> None:
        self.buckets: List[CalibrationBucket] = [
            CalibrationBucket(index / 10.0, (index + 1) / 10.0) for index in range(10)
        ]
        self.samples: Deque[Tuple[float, bool]] = deque(maxlen=max(1, int(max_samples)))

    def reset(self) -> None:
        self.buckets = [
            CalibrationBucket(index / 10.0, (index + 1) / 10.0) for index in range(10)
        ]
        self.samples.clear()

    def _bucket(self, raw: float) -> CalibrationBucket:
        index = min(9, max(0, int(_clamp(raw) * 10)))
        return self.buckets[index]

    def record(self, raw_confidence: float, success: bool) -> None:
        raw = _clamp(raw_confidence)
        bucket = self._bucket(raw)
        bucket.total += 1
        bucket.successes += 1 if success else 0
        bucket.sum_raw += raw
        self.samples.append((raw, bool(success)))

    def calibrate(self, raw_confidence: float) -> CalibrationResult:
        raw = _clamp(raw_confidence)
        bucket = self._bucket(raw)
        if bucket.total >= _MIN_BUCKET_SAMPLES:
            value = 0.7 * bucket.success_rate + 0.3 * raw
            state = "calibrated"
        elif bucket.total > 0:
            value = 0.85 * raw + 0.15 * bucket.success_rate
            state = "insufficient"
        else:
            value = raw
            state = "uncalibrated"
        return CalibrationResult(
            raw=raw,
            value=_clamp(value),
            state=state,
            bucket_samples=bucket.total,
            bucket_success_rate=bucket.success_rate if bucket.total else None,
        )

    def evaluate(self) -> CalibrationReport:
        total = len(self.samples)
        if total == 0:
            return CalibrationReport(
                sample_count=0,
                brier_score=None,
                expected_calibration_error=None,
                readiness="insufficient_data",
                buckets=tuple(bucket.to_dict() for bucket in self.buckets),
            )

        brier = sum(
            (self.calibrate(raw).value - (1.0 if success else 0.0)) ** 2
            for raw, success in self.samples
        ) / total
        ece = 0.0
        for bucket in self.buckets:
            if bucket.total:
                ece += (bucket.total / total) * abs(bucket.mean_raw - bucket.success_rate)

        if total < _MIN_SAMPLES:
            readiness = "insufficient_data"
        elif total < _READY_SAMPLES or ece > _MAX_ECE:
            readiness = "shadow"
        else:
            readiness = "ready"

        return CalibrationReport(
            sample_count=total,
            brier_score=brier,
            expected_calibration_error=ece,
            readiness=readiness,
            buckets=tuple(bucket.to_dict() for bucket in self.buckets),
        )

    def rebuild_from_records(self, records: Iterable[Mapping[str, Any]]) -> int:
        """Rebuild calibration from durable memory records.

        Only verified and ineffective outcomes are calibration evidence.
        """
        loaded = 0
        for raw in records or ():
            try:
                outcome = str(raw.get("outcome") or "")
                if outcome not in {"verified", "ineffective"}:
                    continue
                confidence = raw.get("raw_confidence")
                if confidence is None:
                    continue
                self.record(float(confidence), success=outcome == "verified")
                loaded += 1
            except Exception:
                continue
        return loaded

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": CALIBRATION_VERSION,
            "buckets": [bucket.to_dict() for bucket in self.buckets],
            "samples": [
                {"raw": round(float(raw), 6), "success": bool(success)}
                for raw, success in self.samples
            ],
        }

    def load_dict(self, payload: Mapping[str, Any]) -> int:
        self.buckets = [
            CalibrationBucket(index / 10.0, (index + 1) / 10.0) for index in range(10)
        ]
        self.samples.clear()
        loaded = 0
        for sample in payload.get("samples", []) if isinstance(payload, Mapping) else []:
            try:
                self.record(float(sample["raw"]), bool(sample["success"]))
                loaded += 1
            except Exception:
                continue
        return loaded


class ScopedConfidenceCalibrator:
    """Hierarchical calibration by capability, sector and risk.

    The global calibrator remains the fallback. A scoped calibrator is only
    used once it has enough verified samples, so sparse capabilities inherit
    the broader evidence instead of overfitting a handful of outcomes.
    """

    def __init__(
        self,
        global_calibrator: Optional[ConfidenceCalibrator] = None,
        *,
        min_scope_samples: int = 12,
        max_scopes: int = 256,
    ) -> None:
        self.global_calibrator = global_calibrator or ConfidenceCalibrator()
        self.min_scope_samples = max(3, int(min_scope_samples))
        self.max_scopes = max(1, int(max_scopes))
        self.scopes: Dict[str, ConfidenceCalibrator] = {}

    @staticmethod
    def _full_scope(capability: str, sector: str, risk: str) -> str:
        return f"capability:{capability or 'unknown'}|sector:{sector or 'unknown'}|risk:{risk or 'unknown'}"

    @staticmethod
    def _capability_scope(capability: str) -> str:
        return f"capability:{capability or 'unknown'}"

    @staticmethod
    def _sector_scope(sector: str) -> str:
        return f"sector:{sector or 'unknown'}"

    def _scope_keys(self, capability: str, sector: str, risk: str) -> Tuple[Tuple[str, str], ...]:
        return (
            ("capability_sector_risk", self._full_scope(capability, sector, risk)),
            ("capability", self._capability_scope(capability)),
            ("sector", self._sector_scope(sector)),
        )

    def _scope(self, key: str) -> ConfidenceCalibrator:
        calibrator = self.scopes.get(key)
        if calibrator is None:
            calibrator = ConfidenceCalibrator()
            self.scopes[key] = calibrator
            while len(self.scopes) > self.max_scopes:
                self.scopes.pop(next(iter(self.scopes)))
        return calibrator

    def record(
        self,
        raw_confidence: float,
        success: bool,
        *,
        capability: str = "",
        sector: str = "",
        risk: str = "",
    ) -> None:
        self.global_calibrator.record(raw_confidence, success)
        for _, key in self._scope_keys(capability, sector, risk):
            self._scope(key).record(raw_confidence, success)

    def calibrate(
        self,
        raw_confidence: float,
        *,
        capability: str = "",
        sector: str = "",
        risk: str = "",
    ) -> CalibrationResult:
        raw = _clamp(raw_confidence)
        for level, key in self._scope_keys(capability, sector, risk):
            calibrator = self.scopes.get(key)
            if calibrator is None or len(calibrator.samples) < self.min_scope_samples:
                continue
            result = calibrator.calibrate(raw)
            return CalibrationResult(
                raw=raw,
                value=result.value,
                state=f"scoped_{level}:{result.state}",
                bucket_samples=result.bucket_samples,
                bucket_success_rate=result.bucket_success_rate,
            )
        result = self.global_calibrator.calibrate(raw)
        return CalibrationResult(
            raw=raw,
            value=result.value,
            state=f"global:{result.state}",
            bucket_samples=result.bucket_samples,
            bucket_success_rate=result.bucket_success_rate,
        )

    def evaluate(self) -> CalibrationReport:
        return self.global_calibrator.evaluate()

    def evaluate_scope(self, scope_key: str) -> CalibrationReport:
        calibrator = self.scopes.get(scope_key)
        if calibrator is None:
            return ConfidenceCalibrator().evaluate()
        return calibrator.evaluate()

    def summary(self, limit: int = 12) -> Dict[str, Any]:
        scoped = []
        for key, calibrator in self.scopes.items():
            report = calibrator.evaluate()
            scoped.append({
                "scope": key,
                "sample_count": report.sample_count,
                "readiness": report.readiness,
                "expected_calibration_error": report.expected_calibration_error,
                "brier_score": report.brier_score,
            })
        scoped.sort(key=lambda item: (-item["sample_count"], item["scope"]))
        return {
            "version": SCOPED_CALIBRATION_VERSION,
            "min_scope_samples": self.min_scope_samples,
            "scope_count": len(self.scopes),
            "global": self.global_calibrator.evaluate().to_dict(),
            "scopes": scoped[:max(1, int(limit))],
        }

    def reset(self) -> None:
        self.global_calibrator.reset()
        self.scopes.clear()

    def rebuild_from_records(self, records: Iterable[Mapping[str, Any]]) -> int:
        self.reset()
        loaded = 0
        for raw in records or ():
            try:
                outcome = str(raw.get("outcome") or "")
                if outcome not in {"verified", "ineffective"}:
                    continue
                confidence = raw.get("raw_confidence")
                if confidence is None:
                    continue
                self.record(
                    float(confidence),
                    success=outcome == "verified",
                    capability=str(raw.get("capability") or ""),
                    sector=str(raw.get("sector") or ""),
                    risk=str(raw.get("risk") or ""),
                )
                loaded += 1
            except Exception:
                continue
        return loaded


__all__ = [
    "CALIBRATION_VERSION",
    "SCOPED_CALIBRATION_VERSION",
    "ScopedConfidenceCalibrator",
    "CalibrationBucket",
    "CalibrationResult",
    "CalibrationReport",
    "ConfidenceCalibrator",
]
