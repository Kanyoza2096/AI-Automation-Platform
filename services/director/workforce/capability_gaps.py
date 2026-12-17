"""Fleet-level capability gap aggregation.

``CapabilityGap`` already reports, per mission, which capability was missing.
That is enough to block one mission and useless as a roadmap: the operator still
has to read every mission to discover that fourteen of them needed the same
engine.

This module aggregates persisted gaps into a deterministic, workspace-scoped
report. It never infers a capability from free text: a gap without an explicit
``capability`` is counted as ignored, because guessing what a mission "really"
needed is exactly the kind of inference that turns a roadmap into fiction.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

GAP_REPORT_SCHEMA = "kdo.workforce.capability-gap-report.v1"


def _value(record: Any, name: str, default: Any = None) -> Any:
    if isinstance(record, Mapping):
        return record.get(name, default)
    return getattr(record, name, default)


def _text(value: Any) -> str:
    if value is None:
        return ""
    raw = getattr(value, "value", value)
    return str(raw).strip()


def _texts(value: Any) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, (str, bytes)):
        return (_text(value),)
    return tuple(item for item in (_text(entry) for entry in value) if item)


def _aware(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    return None


@dataclass(frozen=True)
class CapabilityGapCluster:
    capability: str
    kind: str
    mission_ids: tuple[str, ...]
    blocking_missions: int
    total_missions: int
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    task_ids: tuple[str, ...] = ()
    reason_codes: tuple[str, ...] = ()
    recommended_action: str = "monitor"
    confidence: float = 0.0

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "kind": self.kind,
            "mission_count": self.total_missions,
            "blocking_missions": self.blocking_missions,
            "mission_ids": list(self.mission_ids),
            "task_ids": list(self.task_ids),
            "first_seen": self.first_seen.isoformat() if self.first_seen else None,
            "last_seen": self.last_seen.isoformat() if self.last_seen else None,
            "reason_codes": list(self.reason_codes),
            "recommended_action": self.recommended_action,
            "confidence": round(float(self.confidence), 4),
        }


@dataclass(frozen=True)
class CapabilityGapReport:
    workspace_id: str
    generated_at: datetime
    clusters: tuple[CapabilityGapCluster, ...] = ()
    total_gaps: int = 0
    ignored_gaps: int = 0
    schema_version: str = GAP_REPORT_SCHEMA

    @property
    def blocking_clusters(self) -> tuple[CapabilityGapCluster, ...]:
        return tuple(cluster for cluster in self.clusters if cluster.blocking_missions > 0)

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "generated_at": self.generated_at.isoformat(),
            "total_gaps": self.total_gaps,
            "ignored_gaps": self.ignored_gaps,
            "blocking_clusters": len(self.blocking_clusters),
            "clusters": [cluster.to_operator_view() for cluster in self.clusters],
            "authority": "advisory_only",
        }


def _recommended_action(blocking: int, total: int) -> str:
    if blocking:
        return "declare_capability_manifest"
    if total >= 3:
        return "evaluate_capability"
    return "monitor"


def aggregate_capability_gaps(
    gaps: Iterable[Any],
    *,
    workspace_id: str,
    now: datetime | None = None,
    observed_at: Mapping[str, datetime] | None = None,
) -> CapabilityGapReport:
    """Aggregate per-mission gaps into one deterministic report.

    ``observed_at`` optionally maps a mission id to when the gap was observed;
    gaps without a timestamp are still counted but contribute no time bounds.
    """

    workspace = _text(workspace_id)
    if not workspace:
        raise ValueError("gap_report_workspace_id_required")

    generated_at = now or datetime.now(UTC)
    if generated_at.tzinfo is None:
        generated_at = generated_at.replace(tzinfo=UTC)

    timestamps = {str(key): _aware(value) for key, value in (observed_at or {}).items()}

    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    total = 0
    ignored = 0

    for gap in gaps or ():
        total += 1
        capability = _text(_value(gap, "capability")).lower()
        if not capability:
            ignored += 1
            continue
        kind = _text(_value(gap, "kind")) or "unknown"
        mission_id = _text(_value(gap, "mission_id"))
        if not mission_id:
            ignored += 1
            continue
        task_ids = _texts(_value(gap, "task_ids"))

        key = (capability, kind)
        bucket = buckets.setdefault(
            key,
            {
                "missions": set(),
                "blocking": set(),
                "reasons": set(),
                "tasks": set(),
                "first": None,
                "last": None,
                "confidence": 0.0,
            },
        )
        blocking = bool(_value(gap, "blocking"))
        bucket["missions"].add(mission_id)
        bucket["tasks"].update(task_ids)
        if blocking:
            bucket["blocking"].add(mission_id)
        stamp = timestamps.get(mission_id)
        if stamp is not None:
            if bucket["first"] is None or stamp < bucket["first"]:
                bucket["first"] = stamp
            if bucket["last"] is None or stamp > bucket["last"]:
                bucket["last"] = stamp
        bucket["reasons"].update(_texts(_value(gap, "reason_codes")))
        try:
            confidence = float(_value(gap, "confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        bucket["confidence"] = max(bucket["confidence"], confidence)

    clusters: list[CapabilityGapCluster] = []
    for (capability, kind), bucket in buckets.items():
        missions = tuple(sorted(bucket["missions"]))
        blocking = len(bucket["blocking"])
        clusters.append(
            CapabilityGapCluster(
                capability=capability,
                kind=kind,
                mission_ids=missions,
                blocking_missions=blocking,
                total_missions=len(missions),
                first_seen=bucket["first"],
                last_seen=bucket["last"],
                task_ids=tuple(sorted(bucket["tasks"])),
                reason_codes=tuple(sorted(bucket["reasons"])),
                recommended_action=_recommended_action(blocking, len(missions)),
                confidence=bucket["confidence"],
            )
        )

    clusters.sort(key=lambda c: (-c.blocking_missions, -c.total_missions, c.capability, c.kind))

    return CapabilityGapReport(
        workspace_id=workspace,
        generated_at=generated_at,
        clusters=tuple(clusters),
        total_gaps=total,
        ignored_gaps=ignored,
    )
