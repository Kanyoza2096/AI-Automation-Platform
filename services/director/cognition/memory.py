"""Bounded decision memory for the Director.

Memory stores planned decisions and their eventual outcomes. Retrieval is
capability/sector/target/goal aware and returns an explicit success estimate
with sample counts so utility can distinguish "unknown" from "unreliable".
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

MEMORY_VERSION = "director-memory-v2.0"

_SUCCESS_WEIGHT = {
    "verified": 1.0,
    "completed": 0.5,
}
_FAILURE_WEIGHT = {
    "failed": 0.0,
    "ineffective": 0.0,
}
_IGNORED_OUTCOMES = {"pending", "cancelled", "skipped", "blocked", "flagged"}


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            pass
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class OutcomeRecord:
    record_id: str
    timestamp: datetime
    task_id: str
    trace_id: Optional[str]
    cycle_id: Optional[str]
    capability: str
    sector: str
    target: Optional[str]
    description: str
    outcome: str
    verified: bool
    raw_confidence: float
    calibrated_confidence: Optional[float]
    utility_score: Optional[float]
    evidence_state: str
    risk: str
    authority: str
    duration_ms: float
    error_class: Optional[str]
    goal_ids: Tuple[str, ...] = ()
    utility_features: Dict[str, float] = field(default_factory=dict)
    reliability: Optional[float] = None
    forecast_risk: Optional[float] = None
    plan_id: Optional[str] = None
    workspace_id: Optional[str] = None
    scope_type: str = "platform"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "record_id": self.record_id,
            "timestamp": self.timestamp.isoformat(),
            "task_id": self.task_id,
            "trace_id": self.trace_id,
            "cycle_id": self.cycle_id,
            "capability": self.capability,
            "sector": self.sector,
            "target": self.target,
            "description": self.description,
            "outcome": self.outcome,
            "verified": bool(self.verified),
            "raw_confidence": round(float(self.raw_confidence), 6),
            "calibrated_confidence": (
                round(float(self.calibrated_confidence), 6)
                if self.calibrated_confidence is not None else None
            ),
            "utility_score": (
                round(float(self.utility_score), 6)
                if self.utility_score is not None else None
            ),
            "evidence_state": self.evidence_state,
            "risk": self.risk,
            "authority": self.authority,
            "duration_ms": round(float(self.duration_ms), 3),
            "error_class": self.error_class,
            "goal_ids": list(self.goal_ids),
            "utility_features": {
                key: round(float(value), 6)
                for key, value in sorted(self.utility_features.items())
            },
            "reliability": (
                round(float(self.reliability), 6)
                if self.reliability is not None else None
            ),
            "forecast_risk": (
                round(float(self.forecast_risk), 6)
                if self.forecast_risk is not None else None
            ),
            "plan_id": self.plan_id,
            "workspace_id": self.workspace_id,
            "scope_type": self.scope_type,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "OutcomeRecord":
        return cls(
            record_id=str(raw.get("record_id") or raw.get("id") or "record_unknown"),
            timestamp=_parse_timestamp(raw.get("timestamp")),
            task_id=str(raw.get("task_id") or ""),
            trace_id=raw.get("trace_id"),
            cycle_id=raw.get("cycle_id"),
            capability=str(raw.get("capability") or ""),
            sector=str(raw.get("sector") or "unknown"),
            target=raw.get("target"),
            description=str(raw.get("description") or ""),
            outcome=str(raw.get("outcome") or "unknown"),
            verified=bool(raw.get("verified")),
            raw_confidence=float(raw.get("raw_confidence") or 0.0),
            calibrated_confidence=(
                float(raw["calibrated_confidence"])
                if raw.get("calibrated_confidence") is not None else None
            ),
            utility_score=(
                float(raw["utility_score"])
                if raw.get("utility_score") is not None else None
            ),
            evidence_state=str(raw.get("evidence_state") or "unknown"),
            risk=str(raw.get("risk") or "medium"),
            authority=str(raw.get("authority") or "suggest"),
            duration_ms=float(raw.get("duration_ms") or 0.0),
            error_class=raw.get("error_class"),
            goal_ids=tuple(str(item) for item in (raw.get("goal_ids") or [])),
            utility_features={
                str(key): float(value)
                for key, value in (raw.get("utility_features") or {}).items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            },
            reliability=(
                float(raw["reliability"])
                if raw.get("reliability") is not None else None
            ),
            forecast_risk=(
                float(raw["forecast_risk"])
                if raw.get("forecast_risk") is not None else None
            ),
            plan_id=raw.get("plan_id"),
            workspace_id=(str(raw.get("workspace_id")).strip() if raw.get("workspace_id") else None),
            # A recorded workspace owner is sufficient to classify a tenant row;
            # absent ownership metadata remains legacy-unclassified.
            scope_type=str(
                raw.get("scope_type")
                or ("workspace" if raw.get("workspace_id") else "legacy_unclassified")
            ),
        )


@dataclass(frozen=True)
class MemoryMatch:
    sample_count: int
    verified_count: int
    success_count: int
    failure_count: int
    unknown_count: int
    success_rate: Optional[float]
    avg_utility: Optional[float]
    last_outcome: Optional[str]
    similarity: float
    records: Tuple[OutcomeRecord, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sample_count": int(self.sample_count),
            "verified_count": int(self.verified_count),
            "success_count": int(self.success_count),
            "failure_count": int(self.failure_count),
            "unknown_count": int(self.unknown_count),
            "known_outcome_count": int(self.success_count + self.failure_count),
            "success_rate": (
                round(float(self.success_rate), 6)
                if self.success_rate is not None else None
            ),
            "avg_utility": (
                round(float(self.avg_utility), 6)
                if self.avg_utility is not None else None
            ),
            "last_outcome": self.last_outcome,
            "similarity": round(float(self.similarity), 6),
            "records": [record.to_dict() for record in self.records],
        }


class DecisionMemory:
    MAX_RECORDS = 2000

    def __init__(self, max_records: int = MAX_RECORDS) -> None:
        self.max_records = max(1, int(max_records))
        self._records: Dict[str, OutcomeRecord] = {}
        self._order: deque = deque()

    def __len__(self) -> int:
        return len(self._records)

    def clear(self) -> None:
        self._records.clear()
        self._order.clear()

    @property
    def records(self) -> Tuple[OutcomeRecord, ...]:
        return tuple(self._records[key] for key in self._order if key in self._records)

    def _put(self, record: OutcomeRecord) -> None:
        if record.record_id not in self._records:
            self._order.append(record.record_id)
            while len(self._order) > self.max_records:
                oldest = self._order.popleft()
                self._records.pop(oldest, None)
        self._records[record.record_id] = record

    def record_trace(
        self,
        trace: Any,
        *,
        scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> Tuple[OutcomeRecord, ...]:
        """Record selected candidates only inside this engine's ownership scope."""
        if scope_type not in {"platform", "workspace"}:
            raise ValueError("invalid Director memory write scope")
        normalized_workspace = str(workspace_id or "").strip() or None
        if scope_type == "workspace" and normalized_workspace is None:
            raise ValueError("workspace_id is required for workspace memory writes")
        if normalized_workspace and normalized_workspace.lower() in {
            "platform", "unbound", "legacy_unclassified",
        }:
            raise ValueError("workspace memory requires a concrete workspace_id")
        if scope_type == "platform" and normalized_workspace is not None:
            raise ValueError("platform memory cannot carry workspace_id")

        created: List[OutcomeRecord] = []
        for candidate in getattr(trace, "candidates", ()) or ():
            if not getattr(candidate, "selected", False) or getattr(candidate, "kind", "") != "task":
                continue
            candidate_scope = str(
                getattr(candidate, "scope_type", "legacy_unclassified") or "legacy_unclassified"
            )
            candidate_workspace = (
                str(getattr(candidate, "workspace_id", "") or "").strip() or None
            )
            if candidate_scope != scope_type or candidate_workspace != normalized_workspace:
                continue
            task_id = getattr(candidate, "task_id", None)
            if not task_id:
                continue
            record_id = (
                f"task:{normalized_workspace}:{task_id}"
                if normalized_workspace else f"task:{task_id}"
            )
            if record_id in self._records:
                continue
            record = OutcomeRecord(
                record_id=record_id,
                timestamp=datetime.now(timezone.utc),
                task_id=str(task_id),
                trace_id=getattr(trace, "trace_id", None),
                cycle_id=getattr(trace, "cycle_id", None),
                capability=str(getattr(candidate, "capability", "") or ""),
                sector=str(getattr(candidate, "sector", "") or "unknown"),
                target=getattr(candidate, "target", None),
                description=str(getattr(candidate, "description", "") or ""),
                outcome="pending",
                verified=False,
                raw_confidence=float(getattr(candidate, "confidence", 0.0) or 0.0),
                calibrated_confidence=(
                    float(getattr(candidate, "calibrated_confidence", 0.0))
                    if getattr(candidate, "calibrated_confidence", None) is not None else None
                ),
                utility_score=(
                    float(getattr(candidate, "utility_score", 0.0))
                    if getattr(candidate, "utility_score", None) is not None else None
                ),
                evidence_state=str(getattr(candidate, "evidence_basis", "") or "unknown"),
                risk=str(getattr(candidate, "risk", "") or "medium"),
                authority=str(getattr(candidate, "authority", "") or "suggest"),
                duration_ms=0.0,
                error_class=None,
                goal_ids=tuple(str(item) for item in (getattr(candidate, "goal_ids", ()) or ())),
                workspace_id=normalized_workspace,
                scope_type=scope_type,
            )
            self._put(record)
            created.append(record)
        return tuple(created)

    def get_record(self, record_id: str) -> Optional[OutcomeRecord]:
        """Return an exact stored record, including a pending decision record."""
        return self._records.get(str(record_id or ""))

    def record_outcome(self, record: OutcomeRecord) -> OutcomeRecord:
        self._put(record)
        return record

    def load_records(
        self,
        records: Iterable[Mapping[str, Any]],
        *,
        scope_type: str = "platform",
        workspace_id: Optional[str] = None,
    ) -> int:
        if scope_type not in {"platform", "workspace", "legacy_unclassified"}:
            raise ValueError("invalid Director memory scope")
        if scope_type == "workspace" and not (workspace_id and workspace_id.strip()):
            raise ValueError("workspace_id is required for workspace memory reads")
        loaded = 0
        for raw in records or ():
            try:
                record = OutcomeRecord.from_dict(raw)
                if record.scope_type != scope_type:
                    continue
                if scope_type == "workspace" and record.workspace_id != workspace_id.strip():
                    continue
                if scope_type != "workspace" and record.workspace_id is not None:
                    continue
                if not record.record_id or not record.capability:
                    continue
                self._put(record)
                loaded += 1
            except Exception:
                continue
        return loaded

    def retrieve(
        self,
        *,
        capability: str,
        sector: str,
        target: Optional[str] = None,
        goal_ids: Sequence[str] = (),
        limit: int = 5,
    ) -> MemoryMatch:
        goal_set = {str(item) for item in goal_ids}
        scored: List[Tuple[float, OutcomeRecord]] = []
        for record in self._records.values():
            if record.outcome in _IGNORED_OUTCOMES:
                continue
            similarity = self._similarity(
                record, capability=capability, sector=sector,
                target=target, goal_ids=goal_set,
            )
            if similarity > 0:
                scored.append((similarity, record))

        if not scored:
            return MemoryMatch(
                sample_count=0, verified_count=0, success_count=0,
                failure_count=0, unknown_count=0, success_rate=None, avg_utility=None,
                last_outcome=None, similarity=0.0,
            )

        scored.sort(key=lambda item: (item[0], item[1].timestamp), reverse=True)
        weighted_success = 0.0
        total_weight = 0.0
        verified = successes = failures = unknowns = 0
        utilities: List[float] = []
        for _, record in scored:
            if record.verified:
                verified += 1
            if record.outcome in _SUCCESS_WEIGHT:
                successes += 1
                weighted_success += _SUCCESS_WEIGHT[record.outcome]
                total_weight += 1.0
            elif record.outcome in _FAILURE_WEIGHT:
                failures += 1
                weighted_success += _FAILURE_WEIGHT[record.outcome]
                total_weight += 1.0
            elif record.outcome == "unknown":
                unknowns += 1
            if record.utility_score is not None:
                utilities.append(float(record.utility_score))

        best_similarity = scored[0][0]
        return MemoryMatch(
            sample_count=len(scored),
            verified_count=verified,
            success_count=successes,
            failure_count=failures,
            unknown_count=unknowns,
            success_rate=(weighted_success / total_weight) if total_weight else None,
            avg_utility=(sum(utilities) / len(utilities)) if utilities else None,
            last_outcome=scored[0][1].outcome,
            similarity=best_similarity,
            records=tuple(record for _, record in scored[:max(1, int(limit))]),
        )

    @staticmethod
    def _similarity(
        record: OutcomeRecord,
        *,
        capability: str,
        sector: str,
        target: Optional[str],
        goal_ids: set,
    ) -> float:
        similarity = 0.0
        if record.capability == capability:
            similarity += 0.55
        if record.sector == sector:
            similarity += 0.20
        if target and record.target == target:
            similarity += 0.15
        if goal_ids:
            overlap = len(goal_ids & set(record.goal_ids))
            similarity += 0.10 * (overlap / len(goal_ids))
        if record.capability != capability and record.sector != sector:
            return 0.0
        return min(1.0, similarity)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": MEMORY_VERSION,
            "record_count": len(self._records),
            "records": [record.to_dict() for record in self.records],
        }


__all__ = [
    "MEMORY_VERSION",
    "OutcomeRecord",
    "MemoryMatch",
    "DecisionMemory",
]
