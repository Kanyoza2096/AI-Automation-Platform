"""Bind a selected ``SkillManifest`` to the live claimed-agent execution path.

``wave_integration`` selects and orders skills, but until this module existed the
live wave only used the plan for dependency grouping and metadata. The actual
adapter call went straight through ``MissionOrchestrationRuntime.execute_agent``,
so typed input/output validation, the execution journal and skill-level evidence
lineage were absent from the hot path.

This module closes that gap without creating a second executor:

* it is called from inside ``execute_agent``, after workspace authorization,
  execution authority, mission-task binding and the durable agent claim, and
  before ``AdapterRegistry.invoke``;
* it re-describes the manifest from the live registry at execution time, so a
  version disabled or downgraded after planning is never invoked;
* it validates the exact inputs the adapter will receive and the exact output
  envelope the adapter returned, using the same ``SkillIOSchema`` contract as
  ``SkillExecutor``;
* it records a per-step journal entry keyed by the durable wave attempt, so a
  repeated invocation with the same key does not call the adapter again.

Nothing here grants authority, publishes, or spawns an agent. A governed
handoff skill is refused before invocation; publishing stays on the Action
Kernel path.
"""
from __future__ import annotations

import hashlib
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ..orchestration.contracts import EngineContribution
from ..orchestration.state_machine import MissionTransitionRejected
from .contracts import (
    ADAPTER_NATIVE,
    STEP_COMPLETED,
    STEP_FAILED,
    STEP_OUTCOME_UNKNOWN,
    STEP_PARTIAL,
    STEP_UNAVAILABLE,
    TRUSTED_LEVELS,
    SkillExecutionStepResult,
    SkillManifest,
    utcnow,
)


# Adapter contribution status -> skill step status. ``unavailable`` is a real
# advisory outcome, not a verification result.
_STEP_STATUS_BY_CONTRIBUTION = {
    "completed": STEP_COMPLETED,
    "partial": STEP_PARTIAL,
    "unavailable": STEP_UNAVAILABLE,
    "failed": STEP_FAILED,
}
# Step status -> EngineContribution status, used only to rebuild a replayed
# contribution without invoking an adapter.
_CONTRIBUTION_STATUS_BY_STEP = {
    STEP_COMPLETED: "completed",
    STEP_PARTIAL: "partial",
    STEP_UNAVAILABLE: "unavailable",
    STEP_FAILED: "failed",
    STEP_OUTCOME_UNKNOWN: "failed",
}


def contribution_envelope(contribution: EngineContribution) -> dict[str, Any]:
    """The bounded output envelope a skill output schema is validated against."""
    return {
        "summary": contribution.summary,
        "findings": list(contribution.findings),
        "recommendations": list(contribution.recommendations),
        "evidence": [dict(item) for item in contribution.evidence],
        "confidence": contribution.confidence,
        "status": contribution.status,
    }


def _stable(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SkillStepIdentity:
    """The static binding of one persisted agent to one planned skill step."""

    plan_id: str
    step_id: str
    task_id: str
    skill_id: str
    skill_version: str
    engine_id: str
    capability: str

    def to_fingerprint_payload(self) -> dict[str, str]:
        return {
            "plan_id": self.plan_id,
            "step_id": self.step_id,
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "engine_id": self.engine_id,
            "capability": self.capability,
        }


@dataclass(frozen=True)
class SkillStepOutcome:
    """The executed result of one skill-bound agent step."""

    step_id: str
    skill_id: str
    skill_version: str
    engine_id: str
    capability: str
    task_id: str
    status: str
    summary: str
    evidence_refs: tuple[str, ...] = ()
    output: Mapping[str, Any] = field(default_factory=dict)
    output_valid: bool = True
    reason_codes: tuple[str, ...] = ()
    attempts: int = 1
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0

    @property
    def succeeded(self) -> bool:
        return self.status in (STEP_COMPLETED, STEP_PARTIAL)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "task_id": self.task_id,
            "status": self.status,
            "summary": self.summary,
            "evidence_refs": list(self.evidence_refs),
            "output": dict(self.output),
            "output_valid": self.output_valid,
            "reason_codes": list(self.reason_codes),
            "attempts": self.attempts,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "authority": "advisory_only",
            "publish_permitted": False,
        }

    def to_step_result(self) -> SkillExecutionStepResult:
        return SkillExecutionStepResult(
            step_id=self.step_id,
            skill_id=self.skill_id,
            skill_version=self.skill_version,
            engine_id=self.engine_id,
            capability=self.capability,
            status=self.status,
            summary=self.summary,
            evidence_refs=self.evidence_refs,
            output=self.output,
            started_at=self.started_at,
            finished_at=self.finished_at,
            duration_ms=self.duration_ms,
            attempts=self.attempts,
            reason_codes=self.reason_codes,
        )

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "SkillStepOutcome":
        raw_evidence = payload.get("evidence_refs")
        raw_reasons = payload.get("reason_codes")
        raw_output = payload.get("output")
        return cls(
            step_id=str(payload.get("step_id") or ""),
            skill_id=str(payload.get("skill_id") or ""),
            skill_version=str(payload.get("skill_version") or ""),
            engine_id=str(payload.get("engine_id") or ""),
            capability=str(payload.get("capability") or ""),
            task_id=str(payload.get("task_id") or ""),
            status=str(payload.get("status") or STEP_FAILED),
            summary=str(payload.get("summary") or "")[:5000],
            evidence_refs=tuple(
                str(item) for item in (raw_evidence if isinstance(raw_evidence, (list, tuple)) else ())
            ),
            output=dict(raw_output) if isinstance(raw_output, Mapping) else {},
            output_valid=bool(payload.get("output_valid", True)),
            reason_codes=tuple(
                str(item) for item in (raw_reasons if isinstance(raw_reasons, (list, tuple)) else ())
            ),
            attempts=int(payload.get("attempts") or 0),
            started_at=str(payload.get("started_at") or ""),
            finished_at=str(payload.get("finished_at") or ""),
            duration_ms=int(payload.get("duration_ms") or 0),
        )


@dataclass(frozen=True)
class PreparedSkillStep:
    identity: SkillStepIdentity
    manifest: SkillManifest
    inputs: Mapping[str, Any]
    evidence_refs: tuple[str, ...]
    replayed: SkillStepOutcome | None = None


class WaveSkillExecutionGuard:
    """Execution-time enforcement of a ``WaveSkillPlan`` for the live runtime.

    The guard is intentionally stateless with respect to authority. It only
    knows how to validate and journal one agent step of a plan it was built for.
    """

    def __init__(self, service: Any, wave_plan: Any) -> None:
        self.service = service
        self.wave_plan = wave_plan
        self._step_by_agent: Mapping[str, Any] = dict(
            getattr(wave_plan, "step_by_agent", {}) or {}
        )
        plan = getattr(wave_plan, "plan", None)
        self._plan = plan
        # Per-step journal keyed by (workspace, plan, durable attempt key).
        self._journal: dict[tuple[str, str, str], SkillStepOutcome] = {}
        self._outcomes: dict[str, SkillStepOutcome] = {}

    # ------------------------------------------------------------------ static
    def identity_for(
        self,
        agent_id: str,
        *,
        task_id: str,
        engine_id: str,
        capability: str,
    ) -> SkillStepIdentity:
        """Return the planned identity for an agent, or fail closed.

        This is a pure check against the plan and the persisted agent binding:
        it never reads the registry, so it is safe to call before the durable
        idempotency fingerprint and on a replay.
        """
        step = self._step_by_agent.get(str(agent_id))
        if step is None:
            raise MissionTransitionRejected("skill_execution_step_missing")
        if str(getattr(step, "task_id", "") or "") != str(task_id or ""):
            raise MissionTransitionRejected("skill_execution_task_mismatch")
        if str(getattr(step, "engine_id", "") or "") != str(engine_id or ""):
            raise MissionTransitionRejected("skill_execution_engine_mismatch")
        if str(getattr(step, "capability", "") or "") != str(capability or ""):
            raise MissionTransitionRejected("skill_execution_capability_mismatch")
        if getattr(step, "adapter_kind", "") != ADAPTER_NATIVE:
            raise MissionTransitionRejected("skill_execution_adapter_kind_not_native")
        return SkillStepIdentity(
            plan_id=str(getattr(self._plan, "plan_id", "") or ""),
            step_id=str(getattr(step, "step_id", "") or ""),
            task_id=str(task_id or ""),
            skill_id=str(getattr(step, "skill_id", "") or ""),
            skill_version=str(getattr(step, "skill_version", "") or ""),
            engine_id=str(engine_id or ""),
            capability=str(capability or ""),
        )

    # --------------------------------------------------------------- execution
    def prepare(
        self,
        identity: SkillStepIdentity,
        *,
        workspace_id: str,
        inputs: Mapping[str, Any],
        idempotency_key: str,
    ) -> PreparedSkillStep:
        """Re-check the live manifest and validate the exact adapter inputs."""
        if self.service is None or not callable(getattr(self.service, "describe", None)):
            raise MissionTransitionRejected("skill_execution_service_unavailable")
        manifest = self.service.describe(
            workspace_id, identity.skill_id, version=identity.skill_version
        )
        if manifest is None:
            raise MissionTransitionRejected("skill_execution_manifest_missing")
        if manifest.skill_id != identity.skill_id or manifest.version != identity.skill_version:
            raise MissionTransitionRejected("skill_execution_manifest_mismatch")
        if manifest.lifecycle != "ACTIVE":
            raise MissionTransitionRejected(f"skill_not_active:{manifest.lifecycle}")
        if manifest.trust_level not in TRUSTED_LEVELS:
            raise MissionTransitionRejected(
                f"skill_trust_level_not_allowed:{manifest.trust_level}"
            )
        if manifest.binding.adapter_kind != ADAPTER_NATIVE:
            raise MissionTransitionRejected(
                f"skill_adapter_kind_not_wave_executable:{manifest.binding.adapter_kind}"
            )
        if manifest.requires_governed_handoff:
            raise MissionTransitionRejected("skill_governed_handoff_required")
        if not manifest.executable:
            raise MissionTransitionRejected("skill_not_executable")
        if (
            manifest.binding.engine_id != identity.engine_id
            or manifest.capability != identity.capability
        ):
            raise MissionTransitionRejected("skill_execution_manifest_binding_mismatch")

        bounded_inputs = dict(inputs or {})
        validation = manifest.inputs.validate(bounded_inputs)
        if not validation.valid:
            raise MissionTransitionRejected(
                "skill_input_schema_invalid:" + ",".join(validation.errors)
            )

        plan_id = identity.plan_id or str(getattr(self._plan, "plan_id", "") or "")
        journal_key = (str(workspace_id), plan_id, str(idempotency_key))
        evidence_refs = (
            f"skill-step:{plan_id}:{identity.step_id}",
            f"skill-manifest:{manifest.fingerprint}",
        )
        return PreparedSkillStep(
            identity=identity,
            manifest=manifest,
            inputs=bounded_inputs,
            evidence_refs=evidence_refs,
            replayed=self._journal.get(journal_key),
        )

    def finalize(
        self,
        prepared: PreparedSkillStep,
        contribution: EngineContribution,
        *,
        workspace_id: str,
        idempotency_key: str,
        started_at: str | None = None,
        duration_ms: int = 0,
        attempts: int = 1,
    ) -> SkillStepOutcome:
        """Validate the adapter output and journal the step outcome."""
        manifest = prepared.manifest
        envelope = contribution_envelope(contribution)
        validation = manifest.outputs.validate(envelope)
        status = _STEP_STATUS_BY_CONTRIBUTION.get(contribution.status, STEP_FAILED)
        reasons: tuple[str, ...] = ()
        if not validation.valid:
            status = STEP_FAILED
            reasons = ("output_schema_invalid:" + ",".join(validation.errors),)

        evidence_refs = tuple(
            dict.fromkeys(
                [
                    str(item.get("ref") or "").strip()
                    for item in contribution.evidence
                    if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
                ]
                + list(prepared.evidence_refs)
            )
        )
        outcome = SkillStepOutcome(
            step_id=prepared.identity.step_id,
            skill_id=manifest.skill_id,
            skill_version=manifest.version,
            engine_id=prepared.identity.engine_id,
            capability=prepared.identity.capability,
            task_id=prepared.identity.task_id,
            status=status,
            summary=str(contribution.summary or "")[:5000],
            evidence_refs=evidence_refs,
            output=envelope,
            output_valid=validation.valid,
            reason_codes=reasons,
            attempts=max(1, int(attempts)),
            started_at=started_at or utcnow(),
            finished_at=utcnow(),
            duration_ms=max(0, int(duration_ms)),
        )
        plan_id = prepared.identity.plan_id or str(getattr(self._plan, "plan_id", "") or "")
        self._journal[(str(workspace_id), plan_id, str(idempotency_key))] = outcome
        self._outcomes[outcome.step_id] = outcome
        return outcome

    # ------------------------------------------------------------------- reads
    def outcomes(self) -> tuple[SkillStepOutcome, ...]:
        ordered = [
            self._outcomes[step.step_id]
            for step in getattr(self._plan, "steps", ()) or ()
            if step.step_id in self._outcomes
        ]
        return tuple(ordered)

    def journal_outcome(
        self, workspace_id: str, idempotency_key: str
    ) -> SkillStepOutcome | None:
        plan_id = str(getattr(self._plan, "plan_id", "") or "")
        return self._journal.get((str(workspace_id), plan_id, str(idempotency_key)))

    def replayed_contribution(
        self,
        outcome: SkillStepOutcome,
        *,
        mission_id: str,
        workspace_id: str | None,
        correlation_id: str,
    ) -> EngineContribution:
        """Rebuild the recorded contribution without invoking the adapter."""
        evidence = tuple(
            {"ref": ref[:500], "title": "", "url": ""} for ref in outcome.evidence_refs
        )
        return EngineContribution(
            engine_id=outcome.engine_id,
            capability=outcome.capability,
            task_id=outcome.task_id,
            mission_id=mission_id,
            workspace_id=workspace_id,
            status=_CONTRIBUTION_STATUS_BY_STEP.get(outcome.status, "failed"),
            summary=outcome.summary[:4000],
            evidence=evidence,
            confidence=None,
            source_metadata={
                "replayed": True,
                "skill_execution": outcome.to_dict(),
            },
            correlation_id=correlation_id,
        )

    def outcome_view(self, outcome: SkillStepOutcome) -> dict[str, Any]:
        return outcome.to_dict()


__all__ = [
    "PreparedSkillStep",
    "SkillStepIdentity",
    "SkillStepOutcome",
    "WaveSkillExecutionGuard",
    "contribution_envelope",
]
