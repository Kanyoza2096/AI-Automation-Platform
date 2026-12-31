"""Truthful operational readiness projection.

This module is a read-only projection over evidence that already exists:

* service readiness comes from the canonical ``core.platform_state`` model,
  which keeps missing owner evidence ``unknown`` and stale evidence ``stale``;
* worker readiness comes from heartbeat files written by the worker processes;
* dependency probes are optional, bounded and injected by the caller.

It never starts workers, opens a database connection, calls a provider, or
grants execution authority. A fresh heartbeat proves only that a process wrote
a timestamp. It does not prove that the worker is healthy or that its
dependencies are reachable.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
import os
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from core.platform_state import PlatformStateSnapshot, Readiness, ServiceState
from core.platform_state_health import build_platform_state_from_health_reports
from services.worker_heartbeat import (
    DEFAULT_HEARTBEAT_PATH,
    HeartbeatEvidence,
    HeartbeatStatus,
    read_heartbeat,
)
from services.worker_health_evidence import (
    SCHEMA_VERSION,
    HealthEvidence,
    HealthEvidenceStatus,
    read_health_evidence,
)


class WorkerState(str, Enum):
    HEALTHY = "healthy"
    RUNNING = "running"
    DEGRADED = "degraded"
    STALE = "stale"
    NOT_RUNNING = "not_running"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class WorkerSpec:
    """Declared worker and the evidence that can prove it is running.

    ``configured`` always means this declaration exists. ``enabled`` is the
    operator's declared intent, not runtime proof. ``running`` and ``healthy``
    come only from heartbeat/health evidence.
    """

    worker_id: str
    display_name: str
    heartbeat_path: str
    expected_modes: tuple[str, ...]
    health_evidence_path: str | None = None
    freshness_threshold_seconds: float = 30.0
    enable_flag: str | None = None
    enabled_values: tuple[str, ...] = ()
    disabled_values: tuple[str, ...] = ()
    default_enabled: bool | None = False
    required: bool = False
    required_when_enabled: bool = True
    require_durable_heartbeat: bool = False
    remediation: str = ""
    # Runtime probes may run less frequently than the process heartbeat.
    # Keep their freshness budget explicit rather than weakening heartbeat freshness.
    runtime_probe_freshness_threshold_seconds: float | None = None

    def enabled_from_env(self, environ: Mapping[str, str]) -> bool | None:
        if self.enable_flag is None:
            return None
        raw = environ.get(self.enable_flag)
        if raw is None or not str(raw).strip():
            return self.default_enabled
        value = str(raw).strip().lower()
        if value in {item.lower() for item in self.enabled_values}:
            return True
        if value in {item.lower() for item in self.disabled_values}:
            return False
        if value in {"1", "true", "yes", "on", "enabled", "active"}:
            return True
        if value in {"0", "false", "no", "off", "disabled", "inactive"}:
            return False
        return None


@dataclass(frozen=True)
class WorkerReadiness:
    worker_id: str
    display_name: str
    state: WorkerState
    configured: bool
    enabled: bool | None
    running: bool | None
    healthy: bool | None
    evidence_source: str
    observed_at: datetime | None
    age_seconds: float | None
    freshness_threshold_seconds: float
    reason: str
    remediation: str
    required: bool
    heartbeat: Mapping[str, Any] = field(default_factory=dict, repr=False)
    health_evidence: Mapping[str, Any] = field(default_factory=dict, repr=False)
    health_evidence_status: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "display_name": self.display_name,
            "state": self.state.value,
            "configured": self.configured,
            "enabled": self.enabled,
            "running": self.running,
            "healthy": self.healthy,
            "evidence_source": self.evidence_source,
            "observed_at": self.observed_at.isoformat() if self.observed_at else None,
            "age_seconds": round(self.age_seconds, 3) if self.age_seconds is not None else None,
            "freshness_threshold_seconds": self.freshness_threshold_seconds,
            "reason": self.reason,
            "remediation": self.remediation,
            "required": self.required,
            "heartbeat": dict(self.heartbeat),
            "health_evidence": dict(self.health_evidence),
            "health_evidence_status": self.health_evidence_status,
        }

    def to_public_dict(self) -> dict[str, Any]:
        """Operator-facing projection without local heartbeat path or PID."""
        data = self.to_dict()
        data.pop("heartbeat", None)
        data.pop("health_evidence", None)
        return data


def default_worker_specs(environ: Mapping[str, str] | None = None) -> tuple[WorkerSpec, ...]:
    """Return the workers this platform can observe today.

    The engineering worker is explicitly disabled unless its existing flag is
    true. The Action Outbox drainer has no enable flag and is not in the default
    Procfile, so its absence is reported as unverified rather than healthy.
    """
    env = os.environ if environ is None else environ
    automation_health_path = env.get(
        "KDO_AUTOMATION_HEALTH_EVIDENCE_FILE",
        "/tmp/kdo-runtime-automation-health.json",
    )
    action_outbox_path = env.get(
        "KDO_ACTION_OUTBOX_HEARTBEAT_FILE",
        "/tmp/kdo-runtime-heartbeat-action-outbox.json",
    )
    service_path = (env.get("KDO_SERVICE_WORKERS_HEARTBEAT_FILE") or "").strip()
    if not service_path:
        legacy_path = (env.get("KDO_HEARTBEAT_FILE") or "").strip()
        if legacy_path and Path(legacy_path).resolve() != Path(action_outbox_path).resolve():
            service_path = legacy_path
        else:
            service_path = DEFAULT_HEARTBEAT_PATH
    engineering_worker_id = (
        env.get("KDO_ENGINEERING_WORKER_ID") or "engineering-worker"
    ).strip()
    engineering_path = env.get(
        "KDO_ENGINEERING_HEARTBEAT_FILE",
        "/tmp/kdo-runtime-heartbeat-engineering.json",
    )
    engineering_health_path = env.get(
        "KDO_ENGINEERING_HEALTH_EVIDENCE_FILE",
        "/tmp/kdo-engineering-health.json",
    )
    return (
        WorkerSpec(
            worker_id=engineering_worker_id,
            display_name="KDO Engineering Worker",
            require_durable_heartbeat=True,
            heartbeat_path=engineering_path,
            expected_modes=("engineering-worker",),
            health_evidence_path=engineering_health_path,
            freshness_threshold_seconds=30.0,
            runtime_probe_freshness_threshold_seconds=90.0,
            enable_flag="KDO_ENGINEERING_WORKER_ENABLED",
            default_enabled=False,
            required=False,
            required_when_enabled=True,
            remediation=(
                "Set KDO_ENGINEERING_WORKER_ENABLED=true, start the dedicated worker "
                "process, and verify a fresh mode=engineering-worker heartbeat."
            ),
        ),
        WorkerSpec(
            worker_id="action-outbox",
            display_name="Action Outbox Drainer",
            heartbeat_path=action_outbox_path,
            health_evidence_path=automation_health_path,
            # `action-outbox` is the single-loop launcher; `automation` is the
            # combined drainer + business-automation process in the Procfile.
            expected_modes=("action-outbox", "automation"),
            freshness_threshold_seconds=30.0,
            enable_flag=None,
            required=False,
            required_when_enabled=True,
            remediation=(
                "The Procfile `automation` process runs it; verify a fresh "
                "mode=automation heartbeat and healthy health evidence after a "
                "successful durable outbox poll. A heartbeat alone is not proof "
                "that action_outbox is being drained."
            ),
        ),
        WorkerSpec(
            worker_id="service-workers",
            display_name="SERVICE_MODE workers runtime",
            heartbeat_path=service_path,
            expected_modes=("workers", "full"),
            freshness_threshold_seconds=30.0,
            enable_flag="SERVICE_MODE",
            enabled_values=("workers", "full"),
            disabled_values=("web", "api", "director"),
            default_enabled=None,
            required=False,
            required_when_enabled=True,
            remediation=(
                "Run the SERVICE_MODE=workers/full process and verify a fresh "
                "mode=workers or mode=full heartbeat."
            ),
        ),
    )


def readiness_dependency_graph(
    health_reports: Mapping[str, Any] | None = None,
    *,
    dependency_statuses: Mapping[str, str] | None = None,
    canonical: Mapping[str, tuple[str, ...]] | None = None,
) -> dict[str, tuple[str, ...]]:
    """Return the canonical subgraph that this evidence can actually describe.

    Only observed services and their declared dependencies are included. An
    unrelated service that this process mode does not run is not silently
    promoted to healthy or failed; it is simply outside the asserted graph.
    """
    if canonical is None:
        from core.engine_topology import CANONICAL_ENGINE_DEPENDENCIES
        canonical = CANONICAL_ENGINE_DEPENDENCIES
    base = dict(canonical)
    seeds = {str(item) for item in (health_reports or {})}
    if dependency_statuses:
        seeds.update(str(item) for item in dependency_statuses)
        # Dependency evidence comes from HealthMonitor's own cycle, so include
        # its declared event-bus dependency in the asserted graph.
        seeds.add("health_monitor")
    selected: set[str] = set()
    stack = [item for item in seeds if item in base]
    while stack:
        service_id = stack.pop()
        if service_id in selected:
            continue
        selected.add(service_id)
        for dependency in base.get(service_id, ()):
            if dependency in base and dependency not in selected:
                stack.append(dependency)
    return {service_id: base[service_id] for service_id in sorted(selected)}


def _heartbeat_dict(evidence: HeartbeatEvidence | None) -> dict[str, Any]:
    return evidence.to_dict() if evidence is not None else {}


_HEALTH_REQUIRED_KEYS = frozenset(
    {"schema_version", "worker_id", "mode", "pid", "timestamp", "status"}
)


def _coerce_mapping_health_evidence(
    spec: WorkerSpec,
    value: Mapping[str, Any],
    *,
    now: datetime,
    pid_probe: Callable[[int], bool] | None = None,
) -> HealthEvidence:
    """Validate a mapping with the same rules as the typed health reader."""
    projection = dict(value)
    health_max_age_seconds = (
        spec.runtime_probe_freshness_threshold_seconds
        if spec.runtime_probe_freshness_threshold_seconds is not None
        else spec.freshness_threshold_seconds
    )
    if not _HEALTH_REQUIRED_KEYS.issubset(projection):
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=spec.health_evidence_path or "",
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_missing_fields",
        )
    if projection.get("schema_version") != SCHEMA_VERSION:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=spec.health_evidence_path or "",
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_schema_mismatch",
        )
    worker_id = str(projection.get("worker_id") or "").strip()
    mode = str(projection.get("mode") or "").strip()
    reported = str(projection.get("status") or "").strip().lower()
    try:
        pid = int(projection.get("pid"))
        timestamp = float(projection.get("timestamp"))
    except (TypeError, ValueError):
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=spec.health_evidence_path or "",
            worker_id=worker_id or None,
            mode=mode or None,
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_invalid_values",
        )
    if worker_id != spec.worker_id:
        return HealthEvidence(
            status=HealthEvidenceStatus.WORKER_MISMATCH,
            path=spec.health_evidence_path or "",
            worker_id=worker_id or None,
            mode=mode or None,
            reported_status=reported or None,
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_worker_mismatch",
        )
    if mode not in set(spec.expected_modes):
        return HealthEvidence(
            status=HealthEvidenceStatus.MODE_MISMATCH,
            path=spec.health_evidence_path or "",
            worker_id=worker_id,
            mode=mode,
            reported_status=reported or None,
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_mode_mismatch",
        )
    observed_at = datetime.fromtimestamp(timestamp, tz=timezone.utc)
    age = (now - observed_at).total_seconds()
    if age < -5.0:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=spec.health_evidence_path or "",
            worker_id=worker_id,
            mode=mode,
            reported_status=reported or None,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_timestamp_in_future",
        )
    if age > health_max_age_seconds:
        return HealthEvidence(
            status=HealthEvidenceStatus.STALE,
            path=spec.health_evidence_path or "",
            worker_id=worker_id,
            mode=mode,
            reported_status=reported or None,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_stale",
        )
    alive: bool | None = None
    if pid_probe is not None:
        try:
            alive = bool(pid_probe(pid))
        except Exception:
            alive = None
    if alive is False:
        return HealthEvidence(
            status=HealthEvidenceStatus.INVALID,
            path=spec.health_evidence_path or "",
            worker_id=worker_id,
            mode=mode,
            reported_status=reported or None,
            pid=pid,
            observed_at=observed_at,
            age_seconds=age,
            max_age_seconds=health_max_age_seconds,
            reason="health_evidence_pid_not_alive",
        )
    return HealthEvidence(
        status=HealthEvidenceStatus.OK,
        path=spec.health_evidence_path or "",
        worker_id=worker_id,
        mode=mode,
        reported_status=reported or None,
        pid=pid,
        observed_at=observed_at,
        age_seconds=age,
        max_age_seconds=health_max_age_seconds,
        reason="health_evidence_fresh",
    )


def evaluate_worker(
    spec: WorkerSpec,
    *,
    environ: Mapping[str, str] | None = None,
    now: datetime | None = None,
    heartbeat: HeartbeatEvidence | None = None,
    health_evidence: Mapping[str, Any] | None = None,
    pid_probe: Callable[[int], bool] | None = None,
) -> WorkerReadiness:
    """Evaluate one worker from configuration intent and runtime evidence."""
    env = os.environ if environ is None else environ
    current = now or datetime.now(timezone.utc)
    enabled = spec.enabled_from_env(env)
    evidence = heartbeat
    if evidence is None:
        evidence = read_heartbeat(
            spec.heartbeat_path,
            expected_modes=spec.expected_modes,
            max_age_seconds=spec.freshness_threshold_seconds,
            now=current,
            pid_probe=pid_probe,
        )

    base = {
        "worker_id": spec.worker_id,
        "display_name": spec.display_name,
        "configured": True,
        "enabled": enabled,
        "freshness_threshold_seconds": spec.freshness_threshold_seconds,
        "remediation": spec.remediation,
        "required": spec.required,
        "heartbeat": _heartbeat_dict(evidence),
    }

    if enabled is False:
        if evidence.status is HeartbeatStatus.OK:
            return WorkerReadiness(
                state=WorkerState.UNKNOWN,
                running=None,
                healthy=None,
                evidence_source=f"configuration:{spec.enable_flag}",
                observed_at=evidence.observed_at,
                age_seconds=evidence.age_seconds,
                reason="configuration_disabled_but_heartbeat_present",
                **base,
            )
        return WorkerReadiness(
            state=WorkerState.DISABLED,
            running=False,
            healthy=False,
            evidence_source=f"configuration:{spec.enable_flag}",
            observed_at=None,
            age_seconds=None,
            reason="explicitly_disabled",
            **base,
        )

    source = "heartbeat"
    if evidence.status is HeartbeatStatus.MISSING:
        return WorkerReadiness(
            state=WorkerState.NOT_RUNNING,
            running=False,
            healthy=False,
            evidence_source=source,
            observed_at=None,
            age_seconds=None,
            reason=(
                "enabled_but_no_heartbeat_evidence"
                if enabled is True
                else "configured_but_no_heartbeat_or_enable_evidence"
            ),
            **base,
        )
    if evidence.status is HeartbeatStatus.MODE_MISMATCH:
        return WorkerReadiness(
            state=WorkerState.UNKNOWN,
            running=None,
            healthy=None,
            evidence_source=source,
            observed_at=evidence.observed_at,
            age_seconds=evidence.age_seconds,
            reason="heartbeat_mode_mismatch",
            **base,
        )
    if evidence.status is HeartbeatStatus.INVALID:
        return WorkerReadiness(
            state=WorkerState.UNKNOWN,
            running=None,
            healthy=None,
            evidence_source=source,
            observed_at=evidence.observed_at,
            age_seconds=evidence.age_seconds,
            reason=f"heartbeat_invalid:{evidence.reason}",
            **base,
        )
    if evidence.status is HeartbeatStatus.STALE:
        return WorkerReadiness(
            state=WorkerState.STALE,
            running=None,
            healthy=None,
            evidence_source=source,
            observed_at=evidence.observed_at,
            age_seconds=evidence.age_seconds,
            reason="heartbeat_stale",
            **base,
        )
    if evidence.status is HeartbeatStatus.PID_DEAD:
        return WorkerReadiness(
            state=WorkerState.UNAVAILABLE,
            running=False,
            healthy=False,
            evidence_source=source,
            observed_at=evidence.observed_at,
            age_seconds=evidence.age_seconds,
            reason="heartbeat_pid_not_alive",
            **base,
        )

    # A fresh heartbeat is evidence of a running process, not of worker health.
    health_projection: dict[str, Any] = {}
    health_status: str | None = None
    if isinstance(health_evidence, HealthEvidence):
        health_projection = health_evidence.to_dict()
        health_status = health_evidence.status.value
        if health_evidence.status is not HealthEvidenceStatus.OK:
            # A fresh heartbeat with unusable health evidence is running but
            # unverified. It must never be promoted to healthy.
            return WorkerReadiness(
                state=WorkerState.DEGRADED,
                running=True,
                healthy=False,
                evidence_source=source,
                observed_at=evidence.observed_at,
                age_seconds=evidence.age_seconds,
                reason=f"health_evidence_unusable:{health_evidence.status.value}:{health_evidence.reason}",
                health_evidence=health_projection,
                health_evidence_status=health_status,
                **base,
            )
        reported = str(health_evidence.reported_status or "unknown").strip().lower()
    elif health_evidence is not None:
        typed_health = _coerce_mapping_health_evidence(
            spec, health_evidence, now=current, pid_probe=pid_probe
        )
        health_projection = typed_health.to_dict()
        health_status = typed_health.status.value
        if typed_health.status is not HealthEvidenceStatus.OK:
            return WorkerReadiness(
                state=WorkerState.DEGRADED,
                running=True,
                healthy=False,
                evidence_source=source,
                observed_at=evidence.observed_at,
                age_seconds=evidence.age_seconds,
                reason=f"health_evidence_unusable:{typed_health.status.value}:{typed_health.reason}",
                health_evidence=health_projection,
                health_evidence_status=health_status,
                **base,
            )
        reported = str(typed_health.reported_status or "unknown").strip().lower()
    else:
        reported = ""

    if reported in {"healthy", "ok", "nominal", "ready"}:
        state, healthy, reason = WorkerState.HEALTHY, True, "heartbeat_fresh_and_health_evidence"
    elif reported in {"degraded", "running", "starting", "stopping"}:
        # Self-reported lifecycle progress is not independent health proof.
        state, healthy, reason = WorkerState.DEGRADED, False, "heartbeat_fresh_health_degraded"
    elif reported in {"unhealthy", "unavailable", "failed", "stopped", "offline", "critical"}:
        state, healthy, reason = WorkerState.UNAVAILABLE, False, "heartbeat_fresh_health_unavailable"
    elif reported:
        state, healthy, reason = WorkerState.RUNNING, None, "heartbeat_fresh_health_unknown"
    else:
        state, healthy, reason = WorkerState.RUNNING, None, "heartbeat_fresh_health_unverified"

    return WorkerReadiness(
        state=state,
        running=True,
        healthy=healthy,
        evidence_source=source,
        observed_at=evidence.observed_at,
        age_seconds=evidence.age_seconds,
        reason=reason,
        health_evidence=health_projection,
        health_evidence_status=health_status,
        **base,
    )


def _service_dict(service: ServiceState, now: datetime) -> dict[str, Any]:
    age = None
    if service.observed_at is not None:
        age = max(0.0, (now - service.observed_at).total_seconds())
    return {
        "service_id": service.service_id,
        "owner": service.owner,
        "readiness": service.readiness.value,
        "observed_at": service.observed_at.isoformat() if service.observed_at else None,
        "age_seconds": round(age, 3) if age is not None else None,
        "source_version": service.source_version,
        "dependencies": list(service.dependencies),
        "capabilities": list(service.capabilities),
        "critical": bool(service.critical),
        "reason": service.reason,
        "evidence": [
            {
                "source": item.source,
                "observed_at": item.observed_at.isoformat(),
                "source_version": item.source_version,
                "correlation_id": item.correlation_id,
            }
            for item in service.evidence
        ],
    }


def _state_counts(services: Sequence[ServiceState]) -> dict[str, int]:
    counts = {item.value: 0 for item in Readiness}
    for service in services:
        counts[service.readiness.value] = counts.get(service.readiness.value, 0) + 1
    return counts


def _worker_counts(workers: Sequence[WorkerReadiness]) -> dict[str, int]:
    counts = {item.value: 0 for item in WorkerState}
    for worker in workers:
        counts[worker.state.value] = counts.get(worker.state.value, 0) + 1
    return counts


def build_operational_readiness(
    *,
    health_reports: Mapping[str, Any] | None = None,
    now: datetime | None = None,
    stale_after: timedelta = timedelta(minutes=5),
    worker_specs: Sequence[WorkerSpec] | None = None,
    environ: Mapping[str, str] | None = None,
    heartbeat_reader: Callable[[WorkerSpec], HeartbeatEvidence] | None = None,
    worker_health_evidence: Mapping[str, Mapping[str, Any]] | None = None,
    worker_health_reader: Callable[[WorkerSpec], HealthEvidence | Mapping[str, Any] | None] | None = None,
    pid_probe: Callable[[int], bool] | None = None,
    dependency_statuses: Mapping[str, str] | None = None,
    dependency_observed_at: datetime | None = None,
    dependencies: Mapping[str, tuple[str, ...]] | None = None,
    service_ownership: Mapping[str, tuple[str, bool]] | None = None,
    liveness: Mapping[str, Any] | None = None,
    previous_revision: int = 0,
) -> dict[str, Any]:
    """Build one read-only readiness contract from existing evidence.

    ``api_state`` covers the service dependency graph. ``platform_state`` also
    covers declared workers. They are deliberately separate: a live API process
    must not imply that background workers are ready.
    """
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    reports = dict(health_reports or {})
    if dependencies is None:
        dependencies = readiness_dependency_graph(
            reports, dependency_statuses=dependency_statuses
        )

    snapshot: PlatformStateSnapshot = build_platform_state_from_health_reports(
        reports,
        previous_revision=previous_revision,
        now=current,
        stale_after=stale_after,
        supplemental_statuses=dependency_statuses,
        supplemental_observed_at=dependency_observed_at,
        dependencies=dependencies,
        service_ownership=service_ownership,
    )
    services = list(snapshot.services)
    critical_services = [item for item in services if item.critical] or services

    if not services:
        api_state = "unknown"
    elif any(
        item.readiness in {Readiness.UNAVAILABLE, Readiness.STALE, Readiness.UNKNOWN}
        for item in critical_services
    ):
        api_state = "not_ready"
    elif any(item.readiness is Readiness.DEGRADED for item in critical_services):
        api_state = "degraded"
    else:
        api_state = "ready"
    api_ready = api_state == "ready"

    specs = tuple(worker_specs) if worker_specs is not None else default_worker_specs(environ)
    workers: list[WorkerReadiness] = []
    for spec in specs:
        evidence = heartbeat_reader(spec) if heartbeat_reader is not None else None
        if evidence is None and spec.require_durable_heartbeat:
            from services.worker_heartbeat import HeartbeatEvidence, HeartbeatStatus

            evidence = HeartbeatEvidence(
                status=HeartbeatStatus.MISSING,
                path="postgres:kdo_engineering_worker_heartbeats",
                max_age_seconds=spec.freshness_threshold_seconds,
                reason="durable_heartbeat_reader_not_configured",
            )
        health_value = (worker_health_evidence or {}).get(spec.worker_id)
        if health_value is None and worker_health_reader is not None:
            health_value = worker_health_reader(spec)
        if health_value is None and spec.health_evidence_path:
            health_value = read_health_evidence(
                spec.health_evidence_path,
                expected_worker_id=spec.worker_id,
                expected_modes=spec.expected_modes,
                max_age_seconds=spec.freshness_threshold_seconds,
                now=current,
                pid_probe=pid_probe,
            )
        workers.append(
            evaluate_worker(
                spec,
                environ=environ,
                now=current,
                heartbeat=evidence,
                health_evidence=health_value,
                pid_probe=pid_probe,
            )
        )

    # A worker that is enabled is required for platform readiness; a disabled
    # or undeclared worker is not. This is the explicit intent boundary.
    required_workers = [
        item
        for item in workers
        if item.required or item.enabled is True
    ]
    optional_workers = [item for item in workers if item not in required_workers]

    required_not_ready = any(
        item.state not in {WorkerState.HEALTHY, WorkerState.RUNNING}
        for item in required_workers
    )
    required_degraded = any(item.state is WorkerState.RUNNING for item in required_workers)
    optional_unverified = [
        item for item in optional_workers
        if item.state not in {WorkerState.HEALTHY, WorkerState.DISABLED}
    ]

    if not services:
        platform_state = "unknown"
    elif not api_ready:
        platform_state = "not_ready"
    elif required_not_ready:
        platform_state = "not_ready"
    elif required_degraded or optional_unverified:
        platform_state = "degraded"
    else:
        platform_state = "ready"
    platform_ready = platform_state == "ready"

    reasons: list[str] = []
    for item in services:
        if item.readiness is not Readiness.HEALTHY:
            reasons.append(
                f"service:{item.service_id}:{item.readiness.value}:{item.reason or 'no_reason'}"
            )
    for item in workers:
        if item.state in {WorkerState.HEALTHY, WorkerState.DISABLED}:
            continue
        reasons.append(f"worker:{item.worker_id}:{item.state.value}:{item.reason}")

    service_counts = _state_counts(services)
    worker_counts = _worker_counts(workers)
    evidence = {
        "source": "health_registry+worker_heartbeat",
        "freshness_threshold_seconds": stale_after.total_seconds(),
        "services_total": len(services),
        "services_healthy": service_counts.get("healthy", 0),
        "services_degraded": service_counts.get("degraded", 0),
        "services_unavailable": service_counts.get("unavailable", 0),
        "services_stale": service_counts.get("stale", 0),
        "services_unknown": service_counts.get("unknown", 0),
        "workers_total": len(workers),
        "workers_required": len(required_workers),
        "workers_healthy": worker_counts.get("healthy", 0),
        "workers_running": worker_counts.get("running", 0),
        "workers_not_running": worker_counts.get("not_running", 0),
        "workers_disabled": worker_counts.get("disabled", 0),
        "workers_stale": worker_counts.get("stale", 0),
        "workers_unavailable": worker_counts.get("unavailable", 0),
        "workers_unknown": worker_counts.get("unknown", 0),
        "workers_unverified_optional": [item.worker_id for item in optional_unverified],
    }

    return {
        "schema_version": "wp6.operational_readiness.v1",
        "generated_at": current.isoformat(),
        "authority": {"readOnly": True, "actionAuthorityGranted": False},
        "liveness": dict(liveness or {"api_process": "unknown"}),
        "api_state": api_state,
        "api_ready": api_ready,
        "platform_state": platform_state,
        "platform_ready": platform_ready,
        "reasons": reasons,
        "services": [_service_dict(item, current) for item in services],
        "workers": [item.to_dict() for item in workers],
        "public_workers": [item.to_public_dict() for item in workers],
        "evidence": evidence,
    }


async def bounded_dependency_probe(
    name: str,
    probe: Callable[[], Any],
    *,
    timeout_seconds: float = 2.0,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Run one dependency probe with a hard timeout.

    The result is evidence only. A timeout or exception is ``unknown``, never
    healthy. Callers should cache the result at the probe cadence rather than
    calling this on every request.
    """
    current = now or datetime.now(timezone.utc)
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(probe(), timeout=timeout_seconds)
        latency_ms = round((time.monotonic() - started) * 1000, 2)
        healthy = bool(result)
        return {
            "name": name,
            "state": "healthy" if healthy else "unavailable",
            "observed_at": current.isoformat(),
            "latency_ms": latency_ms,
            "timeout_seconds": timeout_seconds,
            "reason": "probe_ok" if healthy else "probe_reported_unavailable",
        }
    except asyncio.TimeoutError:
        return {
            "name": name,
            "state": "unknown",
            "observed_at": current.isoformat(),
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
            "timeout_seconds": timeout_seconds,
            "reason": "probe_timeout",
        }
    except Exception as exc:
        return {
            "name": name,
            "state": "unknown",
            "observed_at": current.isoformat(),
            "latency_ms": round((time.monotonic() - started) * 1000, 2),
            "timeout_seconds": timeout_seconds,
            "reason": f"probe_error:{type(exc).__name__}",
        }


__all__ = [
    "WorkerReadiness",
    "WorkerSpec",
    "WorkerState",
    "bounded_dependency_probe",
    "build_operational_readiness",
    "default_worker_specs",
    "evaluate_worker",
]
