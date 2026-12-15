"""Durable Director intake and bounded specialist investigation for platform incidents.

This module creates platform-scoped investigation missions from validated
engine_alert events. Specialists are trusted read-only adapters. It does not
grant or invoke generic remediation, shell, deployment, database, or publishing
authority. Existing specifically governed recovery paths remain separate.
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping

from services.director.orchestration.contracts import AdapterRegistry
from services.director.orchestration.runtime import MissionOrchestrationRuntime
from services.director.orchestration.store import MissionRuntimeStore
from services.director.orchestration.swarm_planning import SwarmCandidate

_NAMESPACE = uuid.UUID("7f6f8f4b-5a3c-4f2c-a9d1-4e7f1a42c8b0")
_ENGINE_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,79}$")
_ALLOWED_JOB_CATEGORIES = {
    "caption_quality", "voice_compliance", "evidence_grounding",
    "semantic_validation", "gateway_caller_policy",
    "provider_availability", "unclassified", "stale_backlog",
}


def normalize_engine_alert(
    *,
    payload: Mapping[str, Any],
    event_id: Any,
    source: Any,
    created_at: Any = None,
    allow_sustained_warning: bool = False,
) -> dict[str, Any]:
    """Validate and canonicalize an event; workspace fields are never trusted."""
    if not isinstance(payload, Mapping):
        raise ValueError("engine_alert_payload_must_be_object")
    if not isinstance(event_id, (str, int)) or not str(event_id).strip():
        raise ValueError("engine_alert_event_id_required")
    event_id = str(event_id).strip()[:128]
    status = payload.get("status")
    if status != "critical" and not (status == "warning" and allow_sustained_warning):
        raise ValueError("engine_alert_must_be_critical_or_qualified_sustained_warning")

    raw_engine = payload.get("engine")
    if not isinstance(raw_engine, str):
        raise ValueError("engine_alert_engine_required")
    engine = raw_engine.strip().lower()
    if not _ENGINE_RE.fullmatch(engine):
        raise ValueError("engine_alert_engine_invalid")

    raw_message = payload.get("message")
    if not isinstance(raw_message, str):
        raise ValueError("engine_alert_message_required")
    message = " ".join(raw_message.split())
    if not message or len(message) > 500 or any(ord(char) < 32 for char in message):
        raise ValueError("engine_alert_message_invalid")

    source_value = str(source or "unknown").strip().lower()
    if not source_value or len(source_value) > 80 or not re.fullmatch(r"[a-z0-9_.:-]+", source_value):
        source_value = "unknown"

    supplied_incident = payload.get("incident_id")
    if supplied_incident is not None:
        if not isinstance(supplied_incident, (str, int)):
            raise ValueError("engine_alert_incident_id_invalid")
        supplied_incident = str(supplied_incident).strip()
        if not supplied_incident or len(supplied_incident) > 128:
            raise ValueError("engine_alert_incident_id_invalid")
        identity_material = f"explicit|{engine}|{source_value}|{supplied_incident}"
    else:
        # A ten-minute bucket coalesces duplicate alert rows while allowing a
        # later recurrence of the same message to create a fresh investigation.
        bucket = None
        if isinstance(created_at, str):
            try:
                parsed = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                bucket = int(parsed.timestamp()) // 600
            except (TypeError, ValueError, OverflowError):
                bucket = None
        identity_material = (
            f"alert|{engine}|{source_value}|{message}|{bucket}"
            if bucket is not None
            else f"event|{event_id}"
        )

    digest = hashlib.sha256(identity_material.encode("utf-8")).hexdigest()
    incident_id = str(uuid.uuid5(_NAMESPACE, f"incident:{digest}"))
    mission_id = str(uuid.uuid5(_NAMESPACE, f"mission:{digest}"))
    correlation_id = f"incident-{digest[:32]}"
    return {
        "incident_id": incident_id,
        "mission_id": mission_id,
        "correlation_id": correlation_id,
        "idempotency_key": f"platform-incident:{digest[:48]}",
        "request_fingerprint": hashlib.sha256(
            json.dumps({
                "contract": "kdo.platform-incident-investigation.v1",
                "incident_id": incident_id,
                "engine": engine,
                "source": source_value,
                "message": message,
            }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
        "engine": engine,
        "source": source_value,
        "message": message,
        "event_id": event_id,
        # Payload workspace_id/tenant_id are intentionally not copied.
    }


def _job_diagnostic_inputs(payload: Mapping[str, Any], engine: str) -> dict[str, Any] | None:
    category = payload.get("failure_category")
    if engine not in {"job_service", "job_stats_service", "automation_jobs", "automation_job_service"}:
        return None
    if not isinstance(category, str) or category not in _ALLOWED_JOB_CATEGORIES:
        return None
    raw_ids = payload.get("job_ids", [])
    if not isinstance(raw_ids, list) or len(raw_ids) > 20:
        return None
    ids = []
    for value in raw_ids:
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            item = str(value).strip()
            if item and len(item) <= 128:
                ids.append(item)
    if not ids:
        return None
    return {"failure_category": category, "job_ids": list(dict.fromkeys(ids))[:20]}


async def dispatch_engine_alert_investigation(
    *,
    payload: Mapping[str, Any],
    event_id: Any,
    source: Any,
    created_at: Any = None,
    allow_sustained_warning: bool = False,
) -> dict[str, Any]:
    """Durably admit one incident and execute its bounded read-only specialists.

    Event replay reuses the same mission/task/agent IDs. If durable admission or
    dispatch is unavailable, an exception propagates so EventConsumer releases
    its event claim and retries instead of acknowledging a lost investigation.
    """
    incident = normalize_engine_alert(
        payload=payload, event_id=event_id, source=source, created_at=created_at,
        allow_sustained_warning=allow_sustained_warning,
    )
    from services.director import get_director

    director = await get_director()
    if director is None or getattr(director, "store", None) is None:
        raise RuntimeError("director_runtime_unavailable")
    director_store = director.store
    runtime_store = MissionRuntimeStore(director_store)
    supabase_client = getattr(director_store, "supabase", None)
    if supabase_client is None:
        raise RuntimeError("director_platform_supabase_unavailable")

    # Select only built-in, explicitly registered specialists. The generic
    # platform health investigator is always available; the job diagnostician
    # is added only for a recognized automation-job incident with bounded IDs.
    from services.director.orchestration.meta_engine_adapter import MetaEngineMissionAdapter

    registry = AdapterRegistry()
    registry.register(MetaEngineMissionAdapter())
    specialist_specs = [{
        "engine_id": "meta_engine",
        "capability": "platform.health.snapshot",
        "role": "platform-health-investigator",
        "title": "Inspect current platform health and correlate the affected engine",
        "inputs": {
            "incident_id": incident["incident_id"],
            "engine": incident["engine"],
            "source": incident["source"],
            "message": incident["message"],
        },
        "estimated_tokens": 700,
    }]

    job_inputs = _job_diagnostic_inputs(payload, incident["engine"])
    if job_inputs:
        from services.director.orchestration.automation_job_diagnostics_adapter import (
            AutomationJobDiagnosticsMissionAdapter,
        )
        from services.job_stats_service import JobStatsService

        registry.register(AutomationJobDiagnosticsMissionAdapter(
            job_stats_service=JobStatsService(supabase_client=supabase_client)
        ))
        specialist_specs.append({
            "engine_id": "automation_job_diagnostics",
            "capability": "automation.jobs.diagnose",
            "role": "automation-job-failure-investigator",
            "title": "Inspect canonical automation-job failures and recovery constraints",
            "inputs": job_inputs,
            "estimated_tokens": 500,
        })

    tasks = []
    candidates = []
    task_inputs: dict[str, dict[str, Any]] = {}
    for spec in specialist_specs:
        task_id = str(uuid.uuid5(_NAMESPACE, f"{incident['mission_id']}:{spec['capability']}"))
        task_payload = {
            "id": task_id,
            "mission_id": incident["mission_id"],
            "scope_type": "platform",
            "workspace_id": None,
            "status": "approval_required",
            "title": spec["title"][:180],
            "description": (
                "Investigate this platform incident using registered read-only evidence sources. "
                "Return findings, evidence, likely causes, confidence, and the safest next step. "
                "Do not execute remediation, restart services, mutate configuration or databases, "
                "retry jobs, deploy, publish, or invoke external actions."
            ),
            "task_type": "platform_incident_investigation",
            "incident_id": incident["incident_id"],
            "engine": incident["engine"],
            "source": incident["source"],
            "automatic_remediation_allowed": False,
            "payload": {
                "capability": spec["capability"],
                "incident_id": incident["incident_id"],
            },
        }
        tasks.append({
            "id": task_id,
            "workspace_id": None,
            "scope_type": "platform",
            "status": "approval_required",
            "payload": task_payload,
        })
        identity = hashlib.sha256(
            f"{incident['mission_id']}|{task_id}|{spec['engine_id']}".encode("utf-8")
        ).hexdigest()
        agent_id = f"incident-{identity[:20]}"
        task_inputs[task_id] = spec["inputs"]
        candidates.append(SwarmCandidate(
            agent_id=agent_id,
            task_id=task_id,
            engine_id=spec["engine_id"],
            capability=spec["capability"],
            role=spec["role"],
            priority=100 - len(candidates),
            estimated_tokens=spec["estimated_tokens"],
        ))

    canonical = json.dumps({
        "contract": "kdo.platform-incident-investigation.v1",
        "incident_id": incident["incident_id"],
        "engine": incident["engine"],
        "source": incident["source"],
        "message": incident["message"],
        "automatic_remediation_allowed": False,
    }, sort_keys=True, separators=(",", ":"))
    # The mission identity is derived from the incident fingerprint; the
    # request fingerprint includes the trusted specialist roster.
    request_fingerprint = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    admitted = await runtime_store.admit_platform_incident_mission(
        idempotency_key=incident["idempotency_key"],
        mission_id=incident["mission_id"],
        request_fingerprint=request_fingerprint,
        correlation_id=incident["correlation_id"],
        incident={
            "incident_id": incident["incident_id"],
            "engine": incident["engine"],
            "source": incident["source"],
            "message": incident["message"],
        },
        tasks=tasks,
    )
    if not isinstance(admitted, dict) or admitted.get("error"):
        raise RuntimeError("director_incident_durable_admission_failed")

    admitted_task_ids = admitted.get("task_ids")
    if (
        not isinstance(admitted_task_ids, list)
        or not admitted_task_ids
        or any(not isinstance(value, str) or not value for value in admitted_task_ids)
    ):
        raise RuntimeError("director_incident_admission_receipt_invalid")
    admitted_set = set(admitted_task_ids)
    admitted_specs = [
        (spec, task_id)
        for spec, task_id in zip(specialist_specs, task_inputs)
        if task_id in admitted_set
    ]
    if not admitted_specs:
        raise RuntimeError("director_incident_admitted_tasks_unmatched")

    runtime = MissionOrchestrationRuntime(store=runtime_store, adapters=registry)
    current = await runtime.load_snapshot(
        mission_id=incident["mission_id"], workspace_id=None
    )
    if current.status in {"completed", "partial", "failed", "cancelled"}:
        return {
            "accepted": True,
            "mission_id": incident["mission_id"],
            "incident": incident,
            "specialists_dispatched": len(current.state_snapshot.get("agents") or {}),
            "replayed": True,
            "status": current.status,
        }

    existing_agents = dict(current.state_snapshot.get("agents") or {})
    selected_specs = []
    for spec, task_id in admitted_specs:
        identity = hashlib.sha256(
            f"{incident['mission_id']}|{task_id}|{spec['engine_id']}".encode("utf-8")
        ).hexdigest()
        agent_id = f"incident-{identity[:20]}"
        if agent_id not in existing_agents:
            selected_specs.append((spec, task_id, agent_id))

    prefix = hashlib.sha256(incident["correlation_id"].encode("utf-8")).hexdigest()[:12]

    async def execute_spawned(snapshot: Any) -> int:
        agents = dict(snapshot.state_snapshot.get("agents") or {})
        executed = 0
        for agent_id, agent in agents.items():
            task_id = str((agent or {}).get("task_id") or "")
            if (
                (agent or {}).get("status") != "spawned"
                or task_id not in task_inputs
                or task_id not in admitted_set
            ):
                continue
            spec = next((item for item in specialist_specs if item["engine_id"] == (agent or {}).get("engine_id")), None)
            if spec is None:
                continue
            await runtime.execute_agent(
                mission_id=incident["mission_id"],
                workspace_id=None,
                agent_id=agent_id,
                objective=(
                    f"Investigate critical incident in {incident['engine']}: "
                    f"{incident['message']}. Use only your registered read-only evidence source. "
                    "Identify likely causes, cite evidence, state uncertainty, and recommend the "
                    "safest next step. Do not execute any remediation or external action."
                ),
                inputs=task_inputs[task_id],
                idempotency_prefix=f"incident-{prefix}-{agent_id[-8:]}",
                correlation_id=incident["correlation_id"],
                timeout_seconds=25,
            )
            executed += 1
        return executed

    # Retry any already-persisted spawned agents first, then add only missing
    # specialists. Stable task/agent IDs make event redelivery idempotent.
    executed_count = await execute_spawned(current)
    if selected_specs:
        wave_candidates = []
        for spec, task_id, agent_id in selected_specs:
            wave_candidates.append(SwarmCandidate(
                agent_id=agent_id,
                task_id=task_id,
                engine_id=spec["engine_id"],
                capability=spec["capability"],
                role=spec["role"],
                priority=100 - len(wave_candidates),
                estimated_tokens=spec["estimated_tokens"],
            ))
        await runtime.spawn_swarm(
            mission_id=incident["mission_id"],
            workspace_id=None,
            task_ids=[item[1] for item in selected_specs],
            candidates=wave_candidates,
            complexity_score=min(1.0, max(0.125, len(wave_candidates) / 8)),
            idempotency_prefix=f"inc-{prefix}",
            correlation_id=incident["correlation_id"],
        )
        snapshot = await runtime.load_snapshot(
            mission_id=incident["mission_id"], workspace_id=None
        )
        executed_count += await execute_spawned(snapshot)

    snapshot = await runtime.load_snapshot(
        mission_id=incident["mission_id"], workspace_id=None
    )
    agents = dict(snapshot.state_snapshot.get("agents") or {})
    active = [
        item for item in agents.values()
        if (item or {}).get("status") in {"spawned", "running"}
    ]
    if active:
        raise RuntimeError("director_incident_specialists_pending")
    recovery_result: dict[str, Any] = {
        "status": "not_applicable",
        "reason": "no_exact_allowlisted_executor_for_incident_class",
    }
    # One existing exact-class executor is already independently guarded:
    # provider availability recovery. Invoke it only after the corresponding
    # read-only specialist completed; its live provider probe and transactional
    # RPC recheck remain mandatory and this code grants no additional authority.
    provider_task_ids = {
        task_id for spec, task_id in admitted_specs
        if spec["engine_id"] == "automation_job_diagnostics"
        and spec["inputs"].get("failure_category") == "provider_availability"
    }
    provider_diagnosis_complete = bool(provider_task_ids) and any(
        (agent or {}).get("task_id") in provider_task_ids
        and (agent or {}).get("status") == "completed"
        and (agent or {}).get("engine_id") == "automation_job_diagnostics"
        and ((agent or {}).get("contribution") or {}).get("status") == "completed"
        and bool(((agent or {}).get("contribution") or {}).get("evidence"))
        for agent in agents.values()
    )
    if provider_diagnosis_complete:
        provider_job_ids = list(dict.fromkeys(
            job_id
            for task_id in provider_task_ids
            for job_id in task_inputs.get(task_id, {}).get("job_ids", [])
        ))[:8]
        if provider_job_ids:
            from services.governed_provider_recovery import (
                recover_provider_availability_jobs,
            )
            from services.job_service import JobService

            recovery_result = await recover_provider_availability_jobs(
                job_ids=provider_job_ids,
                recovery_key_prefix=incident["correlation_id"],
                job_service=JobService(supabase_client=supabase_client),
                max_jobs=8,
            )

    if agents and all(
        (item or {}).get("status") in {"completed", "failed", "terminated"}
        for item in agents.values()
    ):
        if recovery_result.get("status") == "completed":
            queued_count = len(recovery_result.get("queued") or [])
            decision = (
                f"Director completed read-only investigation and invoked the existing "
                f"guarded provider-availability executor. It staged {queued_count} bounded "
                "retry request(s) after a successful live provider probe and transactional "
                "eligibility recheck. This is a queued recovery, not proof of service recovery; "
                "subsequent job execution and health evidence must verify the outcome."
            )
        elif recovery_result.get("status") == "deferred":
            decision = (
                "Director completed investigation but the existing provider-recovery guard "
                "deferred action because its live health precondition was not satisfied. "
                "No job state was changed."
            )
        else:
            decision = (
                f"Director completed read-only investigation of {incident['engine']}. "
                "No tested, allowlisted executor matches this incident class, so no repair "
                "was attempted. Next safe checks: inspect the engine's recent logs, verify "
                "its direct dependencies, and compare recent deployment/configuration changes "
                "against the current Meta Engine health snapshot. Do not restart it blindly."
            )
        await runtime.finalize_advisory_mission(
            mission_id=incident["mission_id"],
            workspace_id=None,
            idempotency_key=f"incident-investigation-complete:{incident['mission_id']}",
            correlation_id=incident["correlation_id"],
            reason=decision,
        )
        snapshot = await runtime.load_snapshot(
            mission_id=incident["mission_id"], workspace_id=None
        )

    return {
        "accepted": True,
        "mission_id": incident["mission_id"],
        "incident": incident,
        "specialists_dispatched": len(agents),
        "specialists_executed_this_delivery": executed_count,
        "replayed": bool(admitted.get("replayed")),
        "status": snapshot.status,
        "recovery_execution": recovery_result,
    }


__all__ = ["normalize_engine_alert", "dispatch_engine_alert_investigation"]
