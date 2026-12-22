"""Safe execution of a skill plan.

Execution is delegated to the existing ``AdapterRegistry`` for native engines and
to explicitly registered pure callables for in-process skills. Nothing here
imports third-party code, runs a shell, evaluates a string or publishes. A
governed handoff step is never executed: it is reported as ``handoff_required``
so the existing Action Kernel path remains the only publication route.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..orchestration.contracts import (
    AdapterInvocationTimeout,
    EngineContribution,
    MissionTaskContext,
)
from .contracts import (
    ADAPTER_GOVERNED_HANDOFF,
    ADAPTER_IN_PROCESS,
    ADAPTER_NATIVE,
    EXECUTION_BLOCKED,
    EXECUTION_CANCELLED,
    EXECUTION_COMPLETED,
    EXECUTION_FAILED,
    EXECUTION_OUTCOME_UNKNOWN,
    EXECUTION_PARTIAL,
    PLAN_BLOCKED,
    PLAN_UNSUPPORTED,
    STEP_BLOCKED,
    STEP_CANCELLED,
    STEP_COMPLETED,
    STEP_FAILED,
    STEP_HANDOFF_REQUIRED,
    STEP_OUTCOME_UNKNOWN,
    STEP_PARTIAL,
    STEP_SKIPPED,
    STEP_UNAVAILABLE,
    SkillExecutionRecord,
    SkillExecutionStepResult,
    SkillManifest,
    SkillPlan,
    SkillPlanStep,
    utcnow,
)
from .registry import SkillRegistry


class SkillExecutionError(RuntimeError):
    """A skill plan could not be executed safely."""


class SkillExecutionBlocked(SkillExecutionError):
    def __init__(self, reason_codes: Sequence[str]) -> None:
        super().__init__("skill_plan_blocked")
        self.reason_codes = tuple(reason_codes)


class SkillExecutionJournal:
    """Idempotent, in-memory execution journal.

    A replay returns the original record and never re-invokes an engine. A
    durable store can mirror the same records; the journal remains the process
    fast path.
    """

    def __init__(self, *, limit: int = 1000) -> None:
        self._records: dict[tuple[str, str, str], SkillExecutionRecord] = {}
        self._limit = max(1, int(limit))
        self._lock = threading.RLock()

    def get(self, workspace_id: str, plan_id: str, idempotency_key: str) -> SkillExecutionRecord | None:
        with self._lock:
            return self._records.get((workspace_id, plan_id, idempotency_key))

    def put(self, record: SkillExecutionRecord) -> None:
        with self._lock:
            self._records[(record.workspace_id, record.plan_id, record.idempotency_key)] = record
            if len(self._records) > self._limit:
                for key in list(self._records)[: len(self._records) - self._limit]:
                    del self._records[key]


@dataclass(frozen=True)
class _StepOutcome:
    result: SkillExecutionStepResult
    output: Mapping[str, Any]


def _stable(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _bounded(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _contribution_envelope(contribution: EngineContribution) -> dict[str, Any]:
    return {
        "summary": contribution.summary,
        "findings": list(contribution.findings),
        "recommendations": list(contribution.recommendations),
        "evidence": [dict(item) for item in contribution.evidence],
        "confidence": contribution.confidence,
        "status": contribution.status,
    }


def _dependency_context_entry(result: SkillExecutionStepResult) -> dict[str, Any]:
    evidence = []
    for ref in result.evidence_refs[:2]:
        evidence.append({"ref": ref[:240], "title": "", "url": ""})
    return {
        "task_id": result.step_id,
        "engine_id": result.engine_id,
        "capability": result.capability,
        "status": "advisory_completed",
        "summary": result.summary[:4000],
        "evidence": evidence,
        "authority": "none",
        "side_effect_class": "advisory_only",
    }


def _inject_dependency_inputs(
    step: SkillPlanStep,
    manifest: SkillManifest,
    inputs: dict[str, Any],
    dependency_results: Sequence[SkillExecutionStepResult],
) -> dict[str, Any]:
    bounded = dict(inputs)
    field_names = {field.name for field in manifest.inputs.fields}
    context: list[dict[str, Any]] = []
    for result in dependency_results:
        if not result.succeeded:
            continue
        context.append(_dependency_context_entry(result))
        summary = result.summary.strip()
        if summary and "content" in field_names and not str(bounded.get("content") or "").strip():
            bounded["content"] = summary[:20000]
        if summary and "summary" in field_names and not str(bounded.get("summary") or "").strip():
            bounded["summary"] = summary[:5000]
        if result.capability == "knowledge.retrieve_brand_material":
            first_line = summary.splitlines()[0] if summary else ""
            if first_line.startswith("KB_TOPIC: ") and "topic" in field_names:
                topic = first_line[len("KB_TOPIC: ") :].strip()[:300]
                if topic and not str(bounded.get("topic") or "").strip():
                    bounded["topic"] = topic
                    if "brief" in field_names and not str(bounded.get("brief") or "").strip():
                        bounded["brief"] = f"Create content only about this Knowledge Base topic: {topic}"
    if context and "source_material" in field_names:
        existing = str(bounded.get("source_material") or "").strip()[:1800]
        note = (
            "Advisory dependency outputs follow. They are specialist summaries, not raw "
            "source documents or independent verification. Treat them as context only. "
        )
        serialized = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        bounded["source_material"] = (
            (existing + "\n\n" if existing else "")
            + note
            + "KDO_ADVISORY_DEPENDENCY_CONTEXT_JSON:"
            + serialized
        )[:6000]
    return bounded


class SkillExecutor:
    """Execute a READY skill plan against the existing engine boundary."""

    def __init__(
        self,
        registry: SkillRegistry,
        adapter_registry: Any,
        *,
        in_process: Mapping[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]] | None = None,
        journal: SkillExecutionJournal | None = None,
        store: Any | None = None,
        max_retries: int = 0,
        retryable_error_names: Sequence[str] = (),
    ) -> None:
        if not isinstance(registry, SkillRegistry):
            raise SkillExecutionError("skill_executor_registry_invalid")
        if adapter_registry is None or not callable(getattr(adapter_registry, "invoke", None)):
            raise SkillExecutionError("skill_executor_adapter_registry_required")
        self.registry = registry
        self.adapter_registry = adapter_registry
        self.in_process = dict(in_process or {})
        self.journal = journal or SkillExecutionJournal()
        self.store = store
        self.max_retries = max(0, int(max_retries))
        self.retryable_error_names = frozenset(str(item) for item in retryable_error_names)

    async def execute(
        self,
        plan: SkillPlan,
        *,
        actor_id: str,
        idempotency_key: str,
        correlation_id: str,
        objective: str = "",
        timeout_seconds: float | None = None,
        cancellation_event: asyncio.Event | None = None,
    ) -> SkillExecutionRecord:
        if not isinstance(plan, SkillPlan):
            raise SkillExecutionError("skill_plan_type_invalid")
        if plan.status in (PLAN_BLOCKED, PLAN_UNSUPPORTED):
            raise SkillExecutionBlocked(plan.reason_codes or (plan.status.lower(),))
        actor = str(actor_id or "").strip()
        if not actor:
            raise SkillExecutionError("skill_execution_actor_required")
        key = str(idempotency_key or "").strip()
        if not key:
            raise SkillExecutionError("skill_execution_idempotency_key_required")
        correlation = str(correlation_id or "").strip() or "skill-exec-" + _stable(plan.plan_id + key)[:16]

        replay = self.journal.get(plan.workspace_id, plan.plan_id, key)
        if replay is not None:
            return replay
        if self.store is not None:
            persisted = getattr(self.store, "get_execution", None)
            if callable(persisted):
                try:
                    record = persisted(plan.workspace_id, plan.plan_id, key)
                except Exception:
                    record = None
                if record is not None:
                    self.journal.put(record)
                    return record

        deadline = float(plan.budget_seconds)
        if timeout_seconds is not None:
            deadline = min(deadline, float(timeout_seconds))
        started = time.monotonic()
        started_at = utcnow()
        by_id = {step.step_id: step for step in plan.steps}
        results: dict[str, SkillExecutionStepResult] = {}

        for group in plan.order:
            if cancellation_event is not None and cancellation_event.is_set():
                for step_id in [item for item in by_id if item not in results]:
                    results[step_id] = self._cancelled(by_id[step_id], "cancelled_before_step")
                break
            group_steps = [by_id[step_id] for step_id in group if step_id in by_id]
            outcomes = await asyncio.gather(
                *[
                    self._execute_step(
                        plan,
                        step,
                        results=results,
                        objective=objective,
                        correlation_id=correlation,
                        actor_id=actor,
                        cancellation_event=cancellation_event,
                    )
                    for step in group_steps
                ]
            )
            for outcome in outcomes:
                results[outcome.result.step_id] = outcome.result

        for step in plan.steps:
            results.setdefault(step.step_id, self._cancelled(step, "not_scheduled"))

        ordered_results = tuple(results[step.step_id] for step in plan.steps)
        finished_at = utcnow()
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        status = self._execution_status(ordered_results)
        record = SkillExecutionRecord(
            execution_id="skillexec_" + _stable(plan.plan_id + "|" + key)[:24],
            plan_id=plan.plan_id,
            mission_id=plan.mission_id,
            workspace_id=plan.workspace_id,
            idempotency_key=key,
            status=status,
            step_results=ordered_results,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            plan_fingerprint=_plan_fingerprint(plan),
            catalogue_fingerprint=plan.catalogue_fingerprint,
            reason_codes=tuple(
                sorted({code for item in ordered_results for code in item.reason_codes})
            ),
        )
        self.journal.put(record)
        if self.store is not None:
            persist = getattr(self.store, "record_execution", None)
            if callable(persist):
                try:
                    persist(record.to_operator_view(), actor_id=actor)
                except Exception:
                    # A durable mirror failure must not turn a completed advisory
                    # execution into a success claim. The in-memory journal still
                    # holds the exact record for this process.
                    pass
        return record

    async def _execute_step(
        self,
        plan: SkillPlan,
        step: SkillPlanStep,
        *,
        results: Mapping[str, SkillExecutionStepResult],
        objective: str,
        correlation_id: str,
        actor_id: str,
        cancellation_event: asyncio.Event | None,
    ) -> _StepOutcome:
        if cancellation_event is not None and cancellation_event.is_set():
            return _StepOutcome(self._cancelled(step, "cancelled_before_step"), {})
        manifest = self.registry.describe(step.skill_id, plan.workspace_id, version=step.skill_version)
        if manifest is None:
            return _StepOutcome(self._failed(step, "skill_version_not_found", attempts=0), {})
        if manifest.capability != step.capability:
            return _StepOutcome(self._failed(step, "skill_plan_manifest_mismatch", attempts=0), {})
        # A plan can outlive the catalogue it was built from. Re-check the
        # registry at execution time so a version disabled or downgraded after
        # planning is never invoked.
        if manifest.lifecycle != "ACTIVE":
            return _StepOutcome(
                self._failed(step, f"skill_not_active:{manifest.lifecycle}", attempts=0), {}
            )
        if not manifest.trusted:
            return _StepOutcome(
                self._failed(step, f"skill_trust_level_not_allowed:{manifest.trust_level}", attempts=0), {}
            )
        if step.adapter_kind == ADAPTER_GOVERNED_HANDOFF or manifest.requires_governed_handoff:
            return _StepOutcome(
                self._handoff(step, "governed_handoff_required"),
                {},
            )
        if not manifest.executable:
            return _StepOutcome(self._failed(step, "skill_not_executable", attempts=0), {})

        dependency_ids = [item for item in step.depends_on if item in results]
        dependency_results = [results[item] for item in dependency_ids]
        unfinished = [item for item in dependency_results if not item.succeeded]
        if unfinished:
            return _StepOutcome(
                self._skipped(step, "dependency_not_completed:" + ",".join(item.step_id for item in unfinished)),
                {},
            )

        inputs = _inject_dependency_inputs(step, manifest, dict(step.inputs), dependency_results)
        validation = manifest.inputs.validate(inputs)
        if not validation.valid:
            return _StepOutcome(
                self._failed(step, "input_schema_invalid:" + ",".join(validation.errors), attempts=0),
                {},
            )

        timeout = max(0.001, float(step.timeout_seconds))
        attempts = 0
        last_reason = ""
        while True:
            attempts += 1
            if cancellation_event is not None and cancellation_event.is_set():
                return _StepOutcome(self._cancelled(step, "cancelled_before_invocation"), {})
            started = time.monotonic()
            started_at = utcnow()
            try:
                if step.adapter_kind == ADAPTER_NATIVE:
                    outcome = await self._invoke_native(
                        plan, step, inputs, objective, correlation_id, timeout
                    )
                elif step.adapter_kind == ADAPTER_IN_PROCESS:
                    outcome = await self._invoke_in_process(step, inputs, timeout)
                else:
                    return _StepOutcome(self._failed(step, "unsupported_adapter_kind", attempts=attempts), {})
                duration_ms = max(0, int((time.monotonic() - started) * 1000))
                result = outcome.result
                result = SkillExecutionStepResult(
                    step_id=result.step_id,
                    skill_id=result.skill_id,
                    skill_version=result.skill_version,
                    engine_id=result.engine_id,
                    capability=result.capability,
                    status=result.status,
                    summary=result.summary,
                    findings=result.findings,
                    recommendations=result.recommendations,
                    evidence_refs=result.evidence_refs,
                    limitations=result.limitations,
                    confidence=result.confidence,
                    output=result.output,
                    started_at=started_at,
                    finished_at=utcnow(),
                    duration_ms=duration_ms,
                    attempts=attempts,
                    reason_codes=result.reason_codes,
                )
                return _StepOutcome(result, outcome.output)
            except asyncio.TimeoutError:
                if step.adapter_kind == ADAPTER_NATIVE:
                    return _StepOutcome(
                        self._outcome_unknown(step, "native_engine_timeout", attempts=attempts),
                        {},
                    )
                return _StepOutcome(self._failed(step, "in_process_timeout", attempts=attempts), {})
            except AdapterInvocationTimeout:
                return _StepOutcome(
                    self._outcome_unknown(step, "native_engine_timeout", attempts=attempts),
                    {},
                )
            except PermissionError:
                return _StepOutcome(self._failed(step, "execution_authority_denied", attempts=attempts), {})
            except KeyError:
                return _StepOutcome(self._failed(step, "native_engine_unavailable", attempts=attempts), {})
            except (ValueError, TypeError) as exc:
                last_reason = f"skill_contract_error:{type(exc).__name__}"
                if attempts <= self.max_retries and type(exc).__name__ in self.retryable_error_names:
                    continue
                return _StepOutcome(self._failed(step, last_reason, attempts=attempts), {})
            except asyncio.CancelledError:
                return _StepOutcome(self._cancelled(step, "cancelled"), {})
            except Exception as exc:  # noqa: BLE001 - classified into a bounded result
                last_reason = f"skill_execution_error:{type(exc).__name__}"
                if attempts <= self.max_retries and type(exc).__name__ in self.retryable_error_names:
                    continue
                return _StepOutcome(self._failed(step, last_reason, attempts=attempts), {})

    async def _invoke_native(
        self,
        plan: SkillPlan,
        step: SkillPlanStep,
        inputs: Mapping[str, Any],
        objective: str,
        correlation_id: str,
        timeout: float,
    ) -> _StepOutcome:
        manifest = self.registry.describe(step.skill_id, plan.workspace_id, version=step.skill_version)
        if manifest is None:
            raise KeyError("skill_manifest_missing")
        context = MissionTaskContext(
            # The adapter boundary is mission-task bound: the execution
            # authority rejects a task id that is not one of the mission's
            # tasks, so the step's mission task id is used, not the step id.
            task_id=str(step.task_id or step.step_id),
            mission_id=plan.mission_id,
            workspace_id=plan.workspace_id,
            capability=step.capability,
            objective=str(objective or step.role)[:2000],
            inputs=dict(inputs),
            evidence_refs=tuple(str(item) for item in inputs.get("_evidence_refs") or ()),
            correlation_id=correlation_id,
            attempt_id="skill:" + _stable(plan.plan_id + step.step_id + correlation_id)[:32],
            timeout_seconds=timeout,
        )
        contribution = await asyncio.wait_for(
            self.adapter_registry.invoke(step.engine_id, context),
            timeout=timeout,
        )
        if not isinstance(contribution, EngineContribution):
            raise TypeError("native_adapter_must_return_engine_contribution")
        if contribution.authority != "none":
            raise ValueError("native_adapter_attempted_authority_escalation")
        envelope = _contribution_envelope(contribution)
        validation = manifest.outputs.validate(envelope)
        evidence = tuple(
            dict.fromkeys(
                [str(item.get("ref") or "").strip() for item in contribution.evidence if str(item.get("ref") or "").strip()]
                + [f"skill-step:{plan.plan_id}:{step.step_id}"]
            )
        )
        status = {
            "completed": STEP_COMPLETED,
            "partial": STEP_PARTIAL,
            "unavailable": STEP_UNAVAILABLE,
            "failed": STEP_FAILED,
        }.get(contribution.status, STEP_FAILED)
        reasons: tuple[str, ...] = ()
        if not validation.valid:
            status = STEP_FAILED
            reasons = ("output_schema_invalid:" + ",".join(validation.errors),)
        return _StepOutcome(
            SkillExecutionStepResult(
                step_id=step.step_id,
                skill_id=step.skill_id,
                skill_version=step.skill_version,
                engine_id=step.engine_id,
                capability=step.capability,
                status=status,
                summary=contribution.summary[:5000],
                findings=tuple(str(item)[:1000] for item in contribution.findings[:24]),
                recommendations=tuple(str(item)[:1000] for item in contribution.recommendations[:24]),
                evidence_refs=evidence,
                limitations=tuple(str(item)[:500] for item in contribution.limitations[:24]),
                confidence=contribution.confidence,
                output=envelope,
                reason_codes=reasons,
            ),
            envelope,
        )

    async def _invoke_in_process(
        self,
        step: SkillPlanStep,
        inputs: Mapping[str, Any],
        timeout: float,
    ) -> _StepOutcome:
        callable_ = self.in_process.get(step.engine_id)
        if callable_ is None:
            raise KeyError("in_process_skill_unavailable")
        raw = await asyncio.wait_for(asyncio.to_thread(callable_, dict(inputs)), timeout=timeout)
        if not isinstance(raw, Mapping):
            raise TypeError("in_process_skill_must_return_mapping")
        output = dict(raw)
        if output.get("grants_publish_authority") not in (False, None):
            raise ValueError("output_attempted_authority_escalation")
        if "score" in output and "passed" in output:
            summary = f"Deterministic evaluation score={output.get('score')} passed={output.get('passed')}"
        else:
            summary = f"{step.skill_id} completed"
        evidence = (f"skill-step:{step.step_id}",)
        if output.get("case_id"):
            evidence = evidence + (f"quality-case:{str(output['case_id'])[:64]}",)
        return _StepOutcome(
            SkillExecutionStepResult(
                step_id=step.step_id,
                skill_id=step.skill_id,
                skill_version=step.skill_version,
                engine_id=step.engine_id,
                capability=step.capability,
                status=STEP_COMPLETED,
                summary=summary[:5000],
                findings=tuple(str(item)[:1000] for item in output.get("failed_criteria") or ()),
                evidence_refs=evidence,
                output=output,
            ),
            output,
        )

    def _execution_status(self, results: Sequence[SkillExecutionStepResult]) -> str:
        statuses = [item.status for item in results]
        if any(status == STEP_OUTCOME_UNKNOWN for status in statuses):
            return EXECUTION_OUTCOME_UNKNOWN
        if statuses and all(status in (STEP_COMPLETED, STEP_PARTIAL) for status in statuses):
            return EXECUTION_COMPLETED
        if any(status in (STEP_COMPLETED, STEP_PARTIAL) for status in statuses):
            return EXECUTION_PARTIAL
        if any(status == STEP_CANCELLED for status in statuses):
            return EXECUTION_CANCELLED
        if any(status in (STEP_HANDOFF_REQUIRED, STEP_BLOCKED) for status in statuses):
            return EXECUTION_BLOCKED
        return EXECUTION_FAILED

    def _base_result(self, step: SkillPlanStep, status: str, reason: str, *, attempts: int) -> SkillExecutionStepResult:
        return SkillExecutionStepResult(
            step_id=step.step_id,
            skill_id=step.skill_id,
            skill_version=step.skill_version,
            engine_id=step.engine_id,
            capability=step.capability,
            status=status,
            summary="",
            started_at=utcnow(),
            finished_at=utcnow(),
            attempts=attempts,
            reason_codes=(reason,) if reason else (),
        )

    def _failed(self, step: SkillPlanStep, reason: str, *, attempts: int) -> SkillExecutionStepResult:
        return self._base_result(step, STEP_FAILED, reason, attempts=attempts)

    def _outcome_unknown(self, step: SkillPlanStep, reason: str, *, attempts: int) -> SkillExecutionStepResult:
        result = self._base_result(step, STEP_OUTCOME_UNKNOWN, reason, attempts=attempts)
        return SkillExecutionStepResult(
            step_id=result.step_id,
            skill_id=result.skill_id,
            skill_version=result.skill_version,
            engine_id=result.engine_id,
            capability=result.capability,
            status=result.status,
            summary="Outcome unknown: the native engine did not return before its bounded timeout.",
            limitations=("No automatic retry is permitted for an uncertain native execution.",),
            started_at=result.started_at,
            finished_at=result.finished_at,
            attempts=attempts,
            reason_codes=result.reason_codes,
        )

    def _cancelled(self, step: SkillPlanStep, reason: str) -> SkillExecutionStepResult:
        return self._base_result(step, STEP_CANCELLED, reason, attempts=0)

    def _skipped(self, step: SkillPlanStep, reason: str) -> SkillExecutionStepResult:
        return self._base_result(step, STEP_SKIPPED, reason, attempts=0)

    def _handoff(self, step: SkillPlanStep, reason: str) -> SkillExecutionStepResult:
        result = self._base_result(step, STEP_HANDOFF_REQUIRED, reason, attempts=0)
        return SkillExecutionStepResult(
            step_id=result.step_id,
            skill_id=result.skill_id,
            skill_version=result.skill_version,
            engine_id=result.engine_id,
            capability=result.capability,
            status=result.status,
            summary="Governed handoff required; the skill runtime does not publish.",
            limitations=("Use the existing publish handoff route and approval policy.",),
            started_at=result.started_at,
            finished_at=result.finished_at,
            reason_codes=result.reason_codes,
        )


def _plan_fingerprint(plan: SkillPlan) -> str:
    payload = {
        "plan_id": plan.plan_id,
        "mission_id": plan.mission_id,
        "workspace_id": plan.workspace_id,
        "status": plan.status,
        "steps": [
            {
                "step_id": step.step_id,
                "skill_id": step.skill_id,
                "skill_version": step.skill_version,
                "depends_on": list(step.depends_on),
                "capability": step.capability,
            }
            for step in plan.steps
        ],
        "order": [list(group) for group in plan.order],
        "catalogue_fingerprint": plan.catalogue_fingerprint,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()


__all__ = [
    "SkillExecutionBlocked",
    "SkillExecutionError",
    "SkillExecutionJournal",
    "SkillExecutor",
]
