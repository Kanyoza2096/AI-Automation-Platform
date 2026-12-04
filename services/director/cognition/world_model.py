"""Belief state / world model for the Director.

The world model turns raw observations into explicit beliefs about platform
entities, sectors, evidence freshness, conflicts and dependency blast radius.
It is deliberately read-only: it never mutates observations or grants action.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..models import Health, Observation

FRESH_WINDOW_SECONDS = 300
_HEALTHY_STATUSES = {"healthy", "nominal", "ok", "ready"}
_NON_NOMINAL_STATUSES = {"degraded", "critical", "offline"}
_GOVERNED_SOURCE_PREFIXES = (
    "proposal:",
    "strategic_plan:",
    "collaboration_run:",
    "operator:",
    "goal_gap:",
)
_STATUS_SEVERITY = {
    Health.NOMINAL.value: 0,
    Health.DEGRADED.value: 1,
    Health.CRITICAL.value: 2,
    Health.OFFLINE.value: 3,
    Health.UNKNOWN.value: 4,
}

# These optional integrations remain visible in diagnostics but are not part of
# KDO's active operational evidence profile unless explicitly re-enabled by
# passing a different non_blocking_sources collection to build_world_model().
DEFAULT_NON_BLOCKING_OBSERVER_SOURCES = frozenset({
    "website_integration_events",
    "card_renderer",
    "plugin_registry",
})


def enum_value(value: Any) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def canonical_entity_id(name: str, topology: Any = None) -> str:
    normalized = str(name or "").strip().lower().replace("-", "_").replace(" ", "_")
    nodes = getattr(topology, "nodes", {}) or {}
    if normalized in nodes:
        return normalized
    return normalized or "unknown"


def _age_seconds(observation: Observation, current: datetime) -> Optional[float]:
    stamp = getattr(observation, "timestamp", None)
    if not isinstance(stamp, datetime):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return (current - stamp.astimezone(timezone.utc)).total_seconds()


def _freshness(age: Optional[float]) -> str:
    if age is None or age < -30:
        return "invalid"
    if age > FRESH_WINDOW_SECONDS:
        return "stale"
    return "fresh"


def _status_confidence(status: str, freshness: str) -> float:
    if freshness == "invalid":
        return 0.1
    if freshness == "stale":
        return 0.2
    if status == Health.UNKNOWN.value:
        return 0.3
    if status in _HEALTHY_STATUSES:
        return 0.95
    if status == Health.DEGRADED.value:
        return 0.8
    if status in (Health.CRITICAL.value, Health.OFFLINE.value):
        return 0.85
    return 0.5


@dataclass(frozen=True)
class EntityBelief:
    entity_id: str
    source: str
    sector: str
    status: str
    freshness: str
    confidence: float
    issue_count: int
    issue_types: Tuple[str, ...]
    criticality: int
    blast_radius: int
    observed_at: Optional[str]
    readiness_scope: str = "required"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "entity_id": self.entity_id,
            "source": self.source,
            "sector": self.sector,
            "status": self.status,
            "freshness": self.freshness,
            "confidence": round(float(self.confidence), 6),
            "issue_count": int(self.issue_count),
            "issue_types": list(self.issue_types),
            "criticality": int(self.criticality),
            "blast_radius": int(self.blast_radius),
            "observed_at": self.observed_at,
            "readiness_scope": self.readiness_scope,
        }


@dataclass(frozen=True)
class SectorBelief:
    sector: str
    status: str
    confidence: float
    fresh_observers: int
    stale_observers: int
    unknown_observers: int
    issue_count: int
    conflict: bool
    observer_ids: Tuple[str, ...]
    non_blocking_observer_ids: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sector": self.sector,
            "status": self.status,
            "confidence": round(float(self.confidence), 6),
            "fresh_observers": int(self.fresh_observers),
            "stale_observers": int(self.stale_observers),
            "unknown_observers": int(self.unknown_observers),
            "issue_count": int(self.issue_count),
            "conflict": bool(self.conflict),
            "observer_ids": list(self.observer_ids),
            "non_blocking_observer_ids": list(self.non_blocking_observer_ids),
        }


@dataclass(frozen=True)
class MetricSample:
    sector: str
    source: str
    path: str
    value: Any
    freshness: str
    confidence: float
    observed_at: Optional[str]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "sector": self.sector,
            "source": self.source,
            "path": self.path,
            "value": self.value,
            "freshness": self.freshness,
            "confidence": round(float(self.confidence), 6),
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class MetricResolution:
    sector: str
    path: str
    value: Optional[float]
    conflict: bool
    confidence: float
    source: Optional[str]
    observed_at: Optional[str]
    samples: Tuple[MetricSample, ...] = ()


@dataclass(frozen=True)
class WorldModel:
    generated_at: datetime
    global_status: str
    health_score: Optional[float]
    confidence: float
    uncertainty: float
    entities: Dict[str, EntityBelief] = field(default_factory=dict)
    sectors: Dict[str, SectorBelief] = field(default_factory=dict)
    conflicts: Tuple[str, ...] = ()
    stale_entities: Tuple[str, ...] = ()
    unknown_entities: Tuple[str, ...] = ()
    metric_samples: Tuple[MetricSample, ...] = ()
    non_blocking_entities: Tuple[str, ...] = ()
    non_blocking_unknown_entities: Tuple[str, ...] = ()
    non_blocking_stale_entities: Tuple[str, ...] = ()
    diagnostic_metric_samples: Tuple[MetricSample, ...] = ()

    def entity(self, entity_id: str) -> Optional[EntityBelief]:
        return self.entities.get(canonical_entity_id(entity_id))

    def blast_radius_for(self, target: Optional[str], topology: Any = None) -> int:
        if not target or topology is None:
            return 1
        canonical = canonical_entity_id(target, topology)
        nodes = getattr(topology, "nodes", {}) or {}
        if canonical not in nodes:
            return 1
        try:
            downstream = topology.get_downstream(canonical)
        except Exception:
            return 1
        return 1 + len(downstream or ())

    def evidence_quality_for_sources(
        self,
        sources: Sequence[str],
    ) -> Tuple[float, str]:
        if not sources:
            if (
                isinstance(self.health_score, (int, float))
                and not isinstance(self.health_score, bool)
                and self.health_score < 90
            ):
                return 0.6, "aggregate_health_signal"
            return 0.35, "no_direct_source"

        best = (0.3, "unresolved_source")
        for source in sources:
            candidate = self._source_quality(str(source))
            if candidate[0] > best[0]:
                best = candidate
        return best

    def _source_quality(self, source: str) -> Tuple[float, str]:
        if source.startswith(_GOVERNED_SOURCE_PREFIXES):
            return 0.8, "governed_source"
        name = source.split(":", 1)[1] if source.startswith("engine_signal:") else source
        entity = self.entities.get(canonical_entity_id(name))
        if entity is None:
            return 0.3, "unresolved_source"
        if entity.readiness_scope != "required":
            return 0.3, "non_blocking_source"
        if entity.freshness == "invalid":
            return 0.15, "invalid_observer_timestamp"
        if entity.freshness == "stale":
            return 0.2, "stale_observer"
        if entity.status in _HEALTHY_STATUSES:
            return 1.0, "fresh_healthy_observer"
        if entity.status in _NON_NOMINAL_STATUSES:
            return 0.7, "fresh_non_nominal_observer"
        return 0.4, "fresh_unknown_observer"

    def find_metrics(
        self,
        sector: str,
        path: str,
        source: Optional[str] = None,
    ) -> Tuple[MetricSample, ...]:
        sector_key = str(sector or "").strip().lower()
        source_key = canonical_entity_id(source) if source else None
        return tuple(
            sample for sample in self.metric_samples
            if sample.sector == sector_key
            and sample.path == path
            and (source_key is None or canonical_entity_id(sample.source) == source_key)
        )

    def resolve_metric(
        self,
        sector: str,
        path: str,
        source: Optional[str] = None,
    ) -> MetricResolution:
        samples = self.find_metrics(sector, path, source=source)
        numeric = [
            sample for sample in samples
            if isinstance(sample.value, (int, float))
            and not isinstance(sample.value, bool)
        ]
        if not numeric:
            return MetricResolution(
                sector=str(sector or "").lower(), path=path, value=None,
                conflict=False, confidence=0.0, source=None, observed_at=None,
                samples=samples,
            )
        values = {float(sample.value) for sample in numeric}
        if len(values) > 1:
            return MetricResolution(
                sector=str(sector or "").lower(), path=path, value=None,
                conflict=True, confidence=0.0, source=None, observed_at=None,
                samples=samples,
            )
        best = max(numeric, key=lambda sample: (sample.confidence, sample.freshness == "fresh"))
        return MetricResolution(
            sector=str(sector or "").lower(),
            path=path,
            value=float(best.value),
            conflict=False,
            confidence=float(best.confidence),
            source=best.source,
            observed_at=best.observed_at,
            samples=samples,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "generated_at": self.generated_at.isoformat(),
            "global_status": self.global_status,
            "health_score": self.health_score,
            "confidence": round(float(self.confidence), 6),
            "uncertainty": round(float(self.uncertainty), 6),
            "entity_count": len(self.entities),
            "operational_entity_count": len(self.entities) - len(self.non_blocking_entities),
            "non_blocking_entity_count": len(self.non_blocking_entities),
            "sector_count": len(self.sectors),
            "metric_sample_count": len(self.metric_samples),
            "diagnostic_metric_sample_count": len(self.diagnostic_metric_samples),
            "conflicts": list(self.conflicts),
            "stale_entities": list(self.stale_entities),
            "unknown_entities": list(self.unknown_entities),
            "non_blocking_entities": list(self.non_blocking_entities),
            "non_blocking_unknown_entities": list(self.non_blocking_unknown_entities),
            "non_blocking_stale_entities": list(self.non_blocking_stale_entities),
            "entities": [
                self.entities[key].to_dict() for key in sorted(self.entities)
            ],
            "sectors": {
                key: self.sectors[key].to_dict() for key in sorted(self.sectors)
            },
        }


def _flatten_metrics(prefix: str, value: Any, depth: int = 0) -> Iterable[Tuple[str, Any]]:
    if depth > 5:
        return
    if isinstance(value, Mapping):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            yield from _flatten_metrics(path, child, depth + 1)
        return
    if isinstance(value, (str, int, float, bool)) or value is None:
        if prefix:
            yield prefix, value


def build_world_model(
    observations: Mapping[str, Observation],
    health: Mapping[str, Any],
    topology: Any = None,
    now: Optional[datetime] = None,
    non_blocking_sources: Optional[Iterable[str]] = None,
) -> WorldModel:
    current = now or datetime.now(timezone.utc)
    entities: Dict[str, EntityBelief] = {}
    metric_samples: List[MetricSample] = []
    diagnostic_metric_samples: List[MetricSample] = []
    configured_non_blocking = (
        DEFAULT_NON_BLOCKING_OBSERVER_SOURCES
        if non_blocking_sources is None
        else frozenset(canonical_entity_id(name, topology) for name in non_blocking_sources)
    )

    for observer_name, observation in sorted((observations or {}).items()):
        source = str(getattr(observation, "source", observer_name) or observer_name)
        entity_id = canonical_entity_id(observer_name, topology)
        if entity_id not in (getattr(topology, "nodes", {}) or {}):
            entity_id = canonical_entity_id(source, topology)
        sector = enum_value(getattr(observation, "sector", "unknown")) or "unknown"
        status = enum_value(getattr(observation, "status", Health.UNKNOWN)) or Health.UNKNOWN.value
        if status not in {item.value for item in Health}:
            status = Health.UNKNOWN.value
        age = _age_seconds(observation, current)
        freshness = _freshness(age)
        confidence = _status_confidence(status, freshness)
        issues = list(getattr(observation, "issues", None) or [])
        issue_types = tuple(sorted({
            str(issue.get("type", "unspecified"))
            for issue in issues if isinstance(issue, dict)
        }))
        nodes = getattr(topology, "nodes", {}) or {}
        criticality = int(getattr(nodes.get(entity_id), "criticality", 1) or 1)
        try:
            blast_radius = 1 + len(topology.get_downstream(entity_id)) if entity_id in nodes else 1
        except Exception:
            blast_radius = 1
        stamp = getattr(observation, "timestamp", None)
        observed_at = stamp.isoformat() if isinstance(stamp, datetime) else None

        source_id = canonical_entity_id(source, topology)
        readiness_scope = (
            "non_blocking"
            if entity_id in configured_non_blocking or source_id in configured_non_blocking
            else "required"
        )
        candidate = EntityBelief(
            entity_id=entity_id,
            source=source,
            sector=sector,
            status=status,
            freshness=freshness,
            confidence=confidence,
            issue_count=len(issues),
            issue_types=issue_types,
            criticality=criticality,
            blast_radius=blast_radius,
            observed_at=observed_at,
            readiness_scope=readiness_scope,
        )
        existing = entities.get(entity_id)
        if existing is None or _prefer_entity(candidate, existing):
            entities[entity_id] = candidate

        target_metric_samples = (
            diagnostic_metric_samples
            if readiness_scope != "required"
            else metric_samples
        )
        for path, value in _flatten_metrics("", getattr(observation, "metrics", None) or {}):
            target_metric_samples.append(MetricSample(
                sector=sector,
                source=source,
                path=path,
                value=value,
                freshness=freshness,
                confidence=confidence,
                observed_at=observed_at,
            ))

    sectors: Dict[str, SectorBelief] = {}
    by_sector: Dict[str, List[EntityBelief]] = defaultdict(list)
    non_blocking_by_sector: Dict[str, List[EntityBelief]] = defaultdict(list)
    for entity in entities.values():
        if entity.readiness_scope == "required":
            by_sector[entity.sector].append(entity)
        else:
            non_blocking_by_sector[entity.sector].append(entity)

    for sector, items in sorted(by_sector.items()):
        fresh = [item for item in items if item.freshness == "fresh"]
        known = [item for item in fresh if item.status != Health.UNKNOWN.value]
        statuses = {item.status for item in known}
        conflict = len(statuses) > 1
        worst = max(
            (item.status for item in known),
            key=lambda status: _STATUS_SEVERITY.get(status, 4),
            default=Health.UNKNOWN.value,
        )
        confidence = (
            sum(item.confidence for item in items) / len(items) if items else 0.0
        )
        if conflict:
            confidence = max(0.0, confidence - 0.2)
        sectors[sector] = SectorBelief(
            sector=sector,
            status=worst,
            confidence=confidence,
            fresh_observers=len(fresh),
            stale_observers=sum(1 for item in items if item.freshness == "stale"),
            unknown_observers=sum(1 for item in items if item.status == Health.UNKNOWN.value),
            issue_count=sum(item.issue_count for item in items),
            conflict=conflict,
            observer_ids=tuple(sorted(
                item.entity_id
                for item in items + non_blocking_by_sector.get(sector, [])
            )),
            non_blocking_observer_ids=tuple(sorted(
                item.entity_id for item in non_blocking_by_sector.get(sector, [])
            )),
        )

    conflicts = tuple(sorted(sector for sector, belief in sectors.items() if belief.conflict))
    stale_entities = tuple(sorted(
        entity_id for entity_id, entity in entities.items()
        if entity.readiness_scope == "required" and entity.freshness == "stale"
    ))
    unknown_entities = tuple(sorted(
        entity_id for entity_id, entity in entities.items()
        if entity.readiness_scope == "required" and entity.status == Health.UNKNOWN.value
    ))
    non_blocking_entities = tuple(sorted(
        entity_id for entity_id, entity in entities.items()
        if entity.readiness_scope != "required"
    ))
    non_blocking_stale_entities = tuple(sorted(
        entity_id for entity_id in non_blocking_entities
        if entities[entity_id].freshness == "stale"
    ))
    non_blocking_unknown_entities = tuple(sorted(
        entity_id for entity_id in non_blocking_entities
        if entities[entity_id].status == Health.UNKNOWN.value
    ))

    health_score = health.get("score") if isinstance(health, Mapping) else None
    health_status = enum_value(health.get("status")) if isinstance(health, Mapping) else ""
    if health_status in {item.value for item in Health} and health_status != Health.UNKNOWN.value:
        global_status = health_status
    elif sectors:
        global_status = max(
            (belief.status for belief in sectors.values()),
            key=lambda status: _STATUS_SEVERITY.get(status, 4),
        )
    else:
        global_status = Health.UNKNOWN.value

    readiness_entities = [
        entity for entity in entities.values()
        if entity.readiness_scope == "required"
    ]
    confidence = (
        sum(entity.confidence for entity in readiness_entities) / len(readiness_entities)
        if readiness_entities else 0.0
    )
    confidence = max(0.0, confidence - 0.05 * len(conflicts))
    return WorldModel(
        generated_at=current,
        global_status=global_status,
        health_score=health_score if isinstance(health_score, (int, float)) else None,
        confidence=confidence,
        uncertainty=1.0 - confidence,
        entities=entities,
        sectors=sectors,
        conflicts=conflicts,
        stale_entities=stale_entities,
        unknown_entities=unknown_entities,
        metric_samples=tuple(metric_samples),
        non_blocking_entities=non_blocking_entities,
        non_blocking_unknown_entities=non_blocking_unknown_entities,
        non_blocking_stale_entities=non_blocking_stale_entities,
        diagnostic_metric_samples=tuple(diagnostic_metric_samples),
    )


def _prefer_entity(candidate: EntityBelief, existing: EntityBelief) -> bool:
    # If aliases collapse to one entity ID, required operational evidence must
    # take precedence over a non-blocking diagnostic alias.
    if candidate.readiness_scope != existing.readiness_scope:
        return candidate.readiness_scope == "required"
    freshness_rank = {"fresh": 3, "stale": 2, "invalid": 1}
    if freshness_rank.get(candidate.freshness, 0) != freshness_rank.get(existing.freshness, 0):
        return freshness_rank.get(candidate.freshness, 0) > freshness_rank.get(existing.freshness, 0)
    return _STATUS_SEVERITY.get(candidate.status, 4) >= _STATUS_SEVERITY.get(existing.status, 4)


__all__ = [
    "FRESH_WINDOW_SECONDS",
    "EntityBelief",
    "SectorBelief",
    "MetricSample",
    "MetricResolution",
    "WorldModel",
    "build_world_model",
    "canonical_entity_id",
    "enum_value",
]
