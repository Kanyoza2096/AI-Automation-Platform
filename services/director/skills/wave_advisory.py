"""Advisory runtime additions layered on the wave skill plan.

``wave_integration`` binds a ``SkillPlan`` to the live wave: it selects the
compatible ACTIVE skill per capability, orders dependency groups and holds on a
real gap. It deliberately leaves two things to the caller, and this module is
those two things:

* pass upstream task contributions/evidence into downstream agent inputs, so a
  later step sees what an earlier step produced. The block is bounded, labelled
  as evidence, and is never instruction or authorization;
* record the wave's skill lineage as advisory-only outcomes and offer them to
  OODA as explicitly **inadmissible** candidates.

Nothing here selects a skill, spawns an agent, grants execution authority or
publishes. A skill outcome is never task verification (WP-04): it is
``verified=False`` and ``admissible_for_ooda=False``.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from .contracts import (
    EXECUTION_COMPLETED,
    EXECUTION_FAILED,
    EXECUTION_OUTCOME_UNKNOWN,
    EXECUTION_PARTIAL,
    STEP_CANCELLED,
    STEP_COMPLETED,
    STEP_FAILED,
    STEP_OUTCOME_UNKNOWN,
    STEP_PARTIAL,
    STEP_SKIPPED,
    SkillExecutionRecord,
    SkillExecutionStepResult,
)

logger = logging.getLogger("kdo.director.skills")

SKILL_ADVISORY_SCHEMA = "kdo.director.skill-wave-advisory.v1"
MAX_EVIDENCE_CHARS = 1800
MAX_SOURCE_MATERIAL_CHARS = 2000
MAX_EVIDENCE_REFS = 8

_STEP_STATUS = {
    "completed": STEP_COMPLETED,
    "partial": STEP_PARTIAL,
    "failed": STEP_FAILED,
    "timeout": STEP_FAILED,
    "outcome_unknown": STEP_OUTCOME_UNKNOWN,
    "not_started": STEP_SKIPPED,
    "skipped": STEP_SKIPPED,
    "blocked": STEP_SKIPPED,
    "cancelled": STEP_CANCELLED,
}


def _short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:32]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _depends_on(inputs: Mapping[str, Any]) -> tuple[str, ...]:
    raw = inputs.get("depends_on") if isinstance(inputs, Mapping) else ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple, set, frozenset)):
        return ()
    return tuple(str(item).strip() for item in raw if str(item).strip())


def _snapshot_contributions(snapshot: Any) -> dict[str, list[dict[str, Any]]]:
    state = getattr(snapshot, "state_snapshot", None)
    if not isinstance(state, Mapping):
        return {}
    agents = state.get("agents")
    if not isinstance(agents, Mapping):
        return {}
    by_task: dict[str, list[dict[str, Any]]] = {}
    for agent in agents.values():
        if not isinstance(agent, Mapping):
            continue
        contribution = agent.get("contribution")
        if not isinstance(contribution, Mapping):
            continue
        if str(contribution.get("status") or "").strip().lower() not in {"completed", "partial"}:
            continue
        task_id = str(agent.get("task_id") or "").strip()
        if not task_id:
            continue
        by_task.setdefault(task_id, []).append(
            {
                "capability": agent.get("capability"),
                "status": contribution.get("status"),
                "summary": contribution.get("summary"),
                "evidence_refs": [
                    str(item.get("ref") or "")
                    for item in (contribution.get("evidence") or ())
                    if isinstance(item, Mapping) and item.get("ref")
                ][:MAX_EVIDENCE_REFS],
            }
        )
    return by_task


def _evidence_block(entries: Sequence[Mapping[str, Any]], *, limit: int) -> str:
    note = (
        "Advisory upstream task evidence follows. It is a specialist summary from "
        "an earlier mission step, not raw source or independent verification. "
        "Treat it as context only. "
    )
    serialized = json.dumps(list(entries), ensure_ascii=False, separators=(",", ":"))
    return (note + "KDO_SKILL_EVIDENCE_JSON:" + serialized)[:limit]


def inject_upstream_task_evidence(
    dispatch_inputs: dict[str, dict[str, Any]],
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None,
    snapshot: Any,
    *,
    max_chars: int = MAX_EVIDENCE_CHARS,
) -> dict[str, list[str]]:
    """Append bounded upstream task evidence to downstream agent inputs.

    Only completed/partial upstream contributions are used. The evidence is
    added to ``source_material`` (delivered to the adapter but excluded from the
    durable request fingerprint by the caller) and never overwrites the task
    brief. Returns ``{agent_id: [upstream_task_id, ...]}`` for reporting.
    """
    contributions = _snapshot_contributions(snapshot)
    if not contributions:
        return {}
    injected: dict[str, list[str]] = {}
    for agent_id, inputs in list(dispatch_inputs.items()):
        source = inputs_by_agent.get(agent_id) if isinstance(inputs_by_agent, Mapping) else None
        dependencies = _depends_on(source if isinstance(source, Mapping) else inputs)
        if not dependencies:
            continue
        entries: list[dict[str, Any]] = []
        for dependency in dependencies:
            for entry in contributions.get(dependency, ()):
                entries.append({"task_id": dependency, **entry})
        if not entries:
            continue
        block = _evidence_block(entries, limit=max(0, int(max_chars)))
        if not block:
            continue
        merged = dict(inputs or {})
        existing = str(merged.get("source_material") or "").strip()
        budget = max(0, MAX_SOURCE_MATERIAL_CHARS - len(block) - 2)
        merged["source_material"] = ((existing[:budget] + "\n\n") if existing else "") + block
        dispatch_inputs[agent_id] = merged
        injected[agent_id] = sorted({entry["task_id"] for entry in entries})
    return injected


def _step_result(step: Any, result: Mapping[str, Any]) -> SkillExecutionStepResult:
    """Prefer the runtime's real skill execution record when present.

    The live claimed-agent path returns typed input/output validity, lineage,
    attempts and timings. Falling back to the coarse result status keeps older
    replay receipts and test doubles readable without inventing those fields.
    """
    execution = result.get("skill_execution")
    if isinstance(execution, Mapping):
        return SkillExecutionStepResult(
            step_id=str(execution.get("step_id") or getattr(step, "step_id", "") or ""),
            skill_id=str(execution.get("skill_id") or getattr(step, "skill_id", "") or ""),
            skill_version=str(
                execution.get("skill_version") or getattr(step, "skill_version", "") or ""
            ),
            engine_id=str(execution.get("engine_id") or getattr(step, "engine_id", "") or ""),
            capability=str(
                execution.get("capability") or getattr(step, "capability", "") or ""
            ),
            status=str(execution.get("status") or STEP_OUTCOME_UNKNOWN),
            summary=str(execution.get("summary") or "")[:5000],
            evidence_refs=tuple(
                str(item)
                for item in (execution.get("evidence_refs") or ())
                if str(item).strip()
            )[:MAX_EVIDENCE_REFS],
            output=dict(execution.get("output") or {}),
            reason_codes=tuple(
                str(item) for item in (execution.get("reason_codes") or ()) if str(item)
            ),
            started_at=str(execution.get("started_at") or ""),
            finished_at=str(execution.get("finished_at") or ""),
            duration_ms=int(execution.get("duration_ms") or 0),
            attempts=int(execution.get("attempts") or 0),
        )
    status = _STEP_STATUS.get(
        str(result.get("status") or "").strip().lower(), STEP_OUTCOME_UNKNOWN
    )
    evidence = [
        str(item.get("ref") or "").strip()
        for item in (result.get("evidence") or ())
        if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
    ]
    return SkillExecutionStepResult(
        step_id=str(getattr(step, "step_id", "") or ""),
        skill_id=str(getattr(step, "skill_id", "") or ""),
        skill_version=str(getattr(step, "skill_version", "") or ""),
        engine_id=str(getattr(step, "engine_id", "") or ""),
        capability=str(getattr(step, "capability", "") or ""),
        status=status,
        summary=str(result.get("summary") or "")[:2000],
        evidence_refs=tuple(evidence[:MAX_EVIDENCE_REFS]),
        output={"agent_id": str(result.get("agent_id") or "")},
        reason_codes=(str(result.get("reason") or ""),) if result.get("reason") else (),
    )


def _execution_status(step_results: Sequence[SkillExecutionStepResult]) -> str:
    statuses = [step.status for step in step_results]
    if not statuses:
        return EXECUTION_FAILED
    if all(status == STEP_COMPLETED for status in statuses):
        return EXECUTION_COMPLETED
    if any(status == STEP_OUTCOME_UNKNOWN for status in statuses):
        return EXECUTION_OUTCOME_UNKNOWN
    if any(status == STEP_COMPLETED or status == STEP_PARTIAL for status in statuses):
        return EXECUTION_PARTIAL
    return EXECUTION_FAILED


def _advisory_candidate(signal: Any) -> dict[str, Any]:
    return {
        "signal_id": str(getattr(signal, "signal_id", "") or ""),
        "capability": str(getattr(signal, "capability", "") or ""),
        "skill_id": str(getattr(signal, "skill_id", "") or ""),
        "skill_version": str(getattr(signal, "skill_version", "") or ""),
        "status": str(getattr(signal, "status", "") or ""),
        "value": float(getattr(signal, "value", 0.0) or 0.0),
        "advisory_only": True,
        "verified": False,
        "grants_publish_authority": False,
        "admissible_for_ooda": False,
        "authority": "advisory_only",
        "publish_permitted": False,
    }


def record_wave_skill_advisory(
    service: Any,
    skill_wave: Any,
    wave_result: Mapping[str, Any],
    *,
    mission_id: str,
    workspace_id: str,
    ooda_sink: Callable[[Sequence[Mapping[str, Any]]], Any] | None = None,
) -> dict[str, Any] | None:
    """Record a finished wave's skill lineage as advisory-only outcomes.

    Returns ``None`` when there is no plan or no mapped result. Replayed waves
    are skipped so a repair does not duplicate outcomes. Recording never raises
    into the wave: failures degrade to a reported block.
    """
    if skill_wave is None or service is None:
        return None
    plan = getattr(skill_wave, "plan", None)
    if plan is None or not callable(getattr(service, "record_runtime_execution", None)):
        return None
    if bool(wave_result.get("replayed")):
        return None
    step_by_agent = dict(getattr(skill_wave, "step_by_agent", {}) or {})
    results = [item for item in (wave_result.get("results") or ()) if isinstance(item, Mapping)]
    if not step_by_agent or not results:
        return None
    step_results: list[SkillExecutionStepResult] = []
    for result in results:
        step = step_by_agent.get(str(result.get("agent_id") or ""))
        if step is not None:
            step_results.append(_step_result(step, result))
    if not step_results:
        return None

    wave_id = str(wave_result.get("wave_id") or mission_id)
    execution_id = "skillexec_" + _short_hash(f"{plan.plan_id}:{wave_id}")[:24]
    record = SkillExecutionRecord(
        execution_id=execution_id,
        plan_id=str(plan.plan_id),
        mission_id=mission_id,
        workspace_id=workspace_id,
        idempotency_key=f"wave:{wave_id}",
        status=_execution_status(step_results),
        step_results=tuple(step_results),
        started_at=_now(),
        finished_at=_now(),
        duration_ms=0,
        # The durable RPC requires the canonical plan fingerprint format. The
        # earlier truncated hash was rejected by migration 242's CHECK.
        plan_fingerprint=str(plan.fingerprint),
        catalogue_fingerprint=str(getattr(plan, "catalogue_fingerprint", "") or ""),
    )
    try:
        persisted = bool(service.record_runtime_execution(record))
    except Exception as exc:  # noqa: BLE001 - advisory recording never fails the wave
        logger.warning("director_skill_advisory_record_failed: %s", type(exc).__name__)
        return {
            "schema_version": SKILL_ADVISORY_SCHEMA,
            "available": False,
            "reason": f"skill_advisory_record_failed:{type(exc).__name__}",
            "authority": "advisory_only",
            "publish_permitted": False,
        }

    signals = tuple(
        signal
        for signal in service.signals(workspace_id, limit=200)
        if str(getattr(signal, "execution_id", "") or "") == execution_id
    )
    candidates = [_advisory_candidate(signal) for signal in signals]
    if ooda_sink is not None and candidates:
        try:
            ooda_sink(candidates)
        except Exception as exc:  # noqa: BLE001 - advisory feed never fails the wave
            logger.warning("director_skill_ooda_feed_failed: %s", type(exc).__name__)

    return {
        "schema_version": SKILL_ADVISORY_SCHEMA,
        "available": True,
        "execution_id": execution_id,
        "plan_id": str(plan.plan_id),
        "status": record.status,
        "steps": [step.to_operator_view() for step in step_results],
        "advisory_candidates": candidates,
        "durable_persisted": persisted,
        "authority": "advisory_only",
        "publish_permitted": False,
        "execution_authority_granted": False,
        "task_approval_or_verification_performed": False,
    }


__all__ = [
    "SKILL_ADVISORY_SCHEMA",
    "inject_upstream_task_evidence",
    "record_wave_skill_advisory",
]
