"""Graded (unverified) calibration series.

Canonical calibration only ingests ``VERIFIED``/``INEFFECTIVE`` outcomes, which
are structurally rare because verified evidence is constrained. Confidence
therefore stays raw. This series ingests graded learning labels
(``usable``/``strong``) as a *quality proxy* so the Director can calibrate from
work it actually finished.

It is deliberately a separate series with its own calibrator:

* it never writes to the verified calibrator, so verified calibration keeps
  its meaning;
* it is never verification and never grants authority;
* :meth:`summary` labels it ``advisory_only`` and ``counts_as_verification:
  False`` so a reader cannot mistake it for evidence.

The success label is a proxy: "the artifact passed the cheap completeness
checks", not "the claim is true". It may inform ranking and selection; it must
never be read as a PASS.
"""

from __future__ import annotations

import threading
from typing import Any, Mapping

from .calibration import ScopedConfidenceCalibrator

GRADED_SERIES = "graded"


def _confidence(value: Any) -> float | None:
    if value is None:
        return None
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return None
    if conf < 0.0 or conf > 1.0:
        return None
    return conf


class GradedCalibration:
    """Idempotent, advisory calibration over graded learning labels."""

    def __init__(self, *, min_scope_samples: int = 12) -> None:
        self.scoped = ScopedConfidenceCalibrator(min_scope_samples=min_scope_samples)
        # record_grade runs on a worker thread while summary() is read on the loop.
        self._lock = threading.Lock()
        self._seen: set[str] = set()
        self._ingested = 0
        self._skipped = 0

    def record_grade(
        self,
        payload: Mapping[str, Any] | None,
        *,
        raw_confidence: Any = None,
        sector: str = "",
        risk: str = "",
    ) -> bool:
        """Record one graded sample. Never raises; returns whether it counted."""
        with self._lock:
            return self._record_locked(
                payload, raw_confidence=raw_confidence, sector=sector, risk=risk
            )

    def _record_locked(
        self, payload, *, raw_confidence, sector, risk
    ) -> bool:
        if not isinstance(payload, Mapping):
            self._skipped += 1
            return False
        grade_id = str(payload.get("grade_id") or "").strip()
        if not grade_id or grade_id in self._seen:
            self._skipped += 1
            return False
        self._seen.add(grade_id)

        confidence = _confidence(
            raw_confidence if raw_confidence is not None else payload.get("raw_confidence")
        )
        usable = bool(payload.get("usable_for_calibration"))
        if not usable or confidence is None:
            self._skipped += 1
            return False

        self.scoped.record(
            confidence,
            success=True,
            capability=str(payload.get("capability") or ""),
            sector=str(sector or ""),
            risk=str(risk or ""),
        )
        self._ingested += 1
        return True

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return self._summary_locked()

    def _summary_locked(self) -> dict[str, Any]:
        return {
            "series": GRADED_SERIES,
            "authority": "advisory_only",
            "counts_as_verification": False,
            "label_basis": "artifact_completeness_proxy",
            "ingested": self._ingested,
            "skipped": self._skipped,
            "calibration": self.scoped.summary(),
        }
