"""Advisory (graded) calibration series.

Verified calibration (``calibration.py``) ingests only ``VERIFIED`` /
``INEFFECTIVE`` outcomes. Those are structurally rare, so verified confidence
stays raw and the candidate ranking is effectively uncalibrated. This module
supplies a *separate* advisory series fed by graded learning labels
(``learning_signals``) so the ranking can consult a calibrated confidence
derived from work the Director actually finished.

Advisory series rules (non-negotiable):

* it owns its own ``ScopedConfidenceCalibrator`` and never writes to the
  verified calibrator, so verified calibration keeps its meaning;
* a graded label is a quality proxy, not verification. ``verification_status``
  is always ``"not_verified"`` and ``grants_publish_authority`` is always
  ``False``;
* it may annotate and re-order candidates, but it never changes eligibility,
  admission, execution authority or publish authority;
* it is idempotent per ``(mission_id, task_id)`` so a replay cannot
  double-count the same outcome.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Mapping

from .calibration import CalibrationResult, ScopedConfidenceCalibrator

ADVISORY_CALIBRATION_VERSION = "director-advisory-calibration-v1.0"
ADVISORY_SERIES = "advisory_graded"
VERIFICATION_NOT_PERFORMED = "not_verified"

# A scope needs this many graded labels before the advisory value may move a
# ranking. Below the threshold the series reports ``applied=False`` and the
# candidate falls back to its raw confidence.
DEFAULT_MIN_SCOPE_SAMPLES = 8


@dataclass(frozen=True)
class AdvisoryCalibration:
    """One advisory calibration result. Never authority, never verification."""

    raw: float
    value: float
    state: str
    applied: bool
    bucket_samples: int
    bucket_success_rate: float | None

    @property
    def verification_status(self) -> str:
        return VERIFICATION_NOT_PERFORMED

    @property
    def grants_publish_authority(self) -> bool:
        return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw": round(float(self.raw), 6),
            "value": round(float(self.value), 6),
            "state": self.state,
            "applied": bool(self.applied),
            "bucket_samples": int(self.bucket_samples),
            "bucket_success_rate": (
                round(float(self.bucket_success_rate), 6)
                if self.bucket_success_rate is not None else None
            ),
            "verification_status": self.verification_status,
            "grants_publish_authority": self.grants_publish_authority,
        }


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _label_fields(label: Any) -> tuple[str, float, bool, int] | None:
    """Return ``(key, score, success, executed_signals)`` or ``None``.

    Accepts a ``learning_signals.LearningLabel`` or an equivalent mapping. A
    label that was not actually executed is not evidence and is rejected.
    """

    if isinstance(label, Mapping):
        mission_id = str(label.get("mission_id") or "").strip()
        task_id = str(label.get("task_id") or "").strip()
        score = label.get("score")
        success = label.get("success")
        executed = label.get("executed_signals", 0)
    else:
        mission_id = str(getattr(label, "mission_id", "") or "").strip()
        task_id = str(getattr(label, "task_id", "") or "").strip()
        score = getattr(label, "score", None)
        success = getattr(label, "success", None)
        executed = getattr(label, "executed_signals", 0)
    if not mission_id or not task_id:
        return None
    try:
        score_value = _clamp(float(score))
        executed_count = int(executed)
    except (TypeError, ValueError):
        return None
    if executed_count < 1 or not isinstance(success, bool):
        return None
    return f"{mission_id}|{task_id}", score_value, success, executed_count


class AdvisoryCalibrationSeries:
    """Advisory calibration over graded learning labels.

    ``record_label`` runs on a worker thread while ``summary``/``calibrate`` are
    read on the event loop, so state changes are guarded by a lock.
    """

    def __init__(self, *, min_scope_samples: int = DEFAULT_MIN_SCOPE_SAMPLES) -> None:
        self.min_scope_samples = max(3, int(min_scope_samples))
        self.scoped = ScopedConfidenceCalibrator(min_scope_samples=self.min_scope_samples)
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._ingested = 0
        self._skipped = 0

    @property
    def sample_count(self) -> int:
        return len(self.scoped.global_calibrator.samples)

    def record_label(
        self,
        label: Any,
        *,
        capability: str = "",
        sector: str = "",
        risk: str = "",
    ) -> bool:
        """Record one graded label. Never raises; returns whether it counted."""

        fields = _label_fields(label)
        with self._lock:
            if fields is None:
                self._skipped += 1
                return False
            key, score, success, _executed = fields
            if key in self._seen:
                self._skipped += 1
                return False
            self._seen.add(key)
            self.scoped.record(
                score,
                success=success,
                capability=str(capability or ""),
                sector=str(sector or ""),
                risk=str(risk or ""),
            )
            self._ingested += 1
            return True

    def calibrate(
        self,
        raw_confidence: float,
        *,
        capability: str = "",
        sector: str = "",
        risk: str = "",
    ) -> AdvisoryCalibration:
        with self._lock:
            result: CalibrationResult = self.scoped.calibrate(
                raw_confidence,
                capability=str(capability or ""),
                sector=str(sector or ""),
                risk=str(risk or ""),
            )
        # A scoped result is only produced once that scope cleared the sample
        # threshold. The global fallback is authoritative only when its own
        # bucket is calibrated.
        applied = result.state.startswith("scoped_") or result.state == "global:calibrated"
        return AdvisoryCalibration(
            raw=_clamp(raw_confidence),
            value=_clamp(result.value),
            state=result.state,
            applied=applied,
            bucket_samples=result.bucket_samples,
            bucket_success_rate=result.bucket_success_rate,
        )

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": ADVISORY_CALIBRATION_VERSION,
                "series": ADVISORY_SERIES,
                "authority": "advisory_only",
                "counts_as_verification": False,
                "verification_status": VERIFICATION_NOT_PERFORMED,
                "grants_publish_authority": False,
                "min_scope_samples": self.min_scope_samples,
                "ingested": self._ingested,
                "skipped": self._skipped,
                "sample_count": len(self.scoped.global_calibrator.samples),
                "calibration": self.scoped.summary(),
            }

    def reset(self) -> None:
        with self._lock:
            self.scoped.reset()
            self._seen.clear()
            self._ingested = 0
            self._skipped = 0


__all__ = [
    "ADVISORY_CALIBRATION_VERSION",
    "ADVISORY_SERIES",
    "AdvisoryCalibration",
    "AdvisoryCalibrationSeries",
    "DEFAULT_MIN_SCOPE_SAMPLES",
]
