"""Runtime integration for the adaptive workforce.

The bridge reads the canonical mission snapshot and task rows, builds a
capability catalogue from the existing adapter registry and persisted workspace
policy, then delegates every spawn decision to ``MissionOrchestrationRuntime``.
It never persists mission state itself and never bypasses the runtime's
workspace authorization or mission admission checks.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..orchestration.workspace_authorization import StoreWorkspacePolicyProvider
from ..plan_contract import ReplanTrigger
from .catalogue import CapabilityCatalogue, CataloguePolicy
from .contracts import (
    CapabilityRequirement,
    CompletionAssessment,
    MissionCapabilityProfile,
    WorkforceDesign,
    WorkforceOutcome,
    WorkforceReplanDecision,
    WorkforceValidation,
)
from .diagnostics import design_diagnostics
from .inference import CapabilityInference
from .lifecycle import AdaptiveWorkforceCoordinator
from .synthesis import WorkforceLimits
from .understanding import MissionUnderstanding
from .validation import (
    WorkforceAdmissionContext,
    WorkforceAdmissionDenied,
    validate_workforce,
)


class WorkforceRuntimeError(RuntimeError):
    """The adaptive workforce could not be bound to the mission runtime."""


@dataclass(frozen=True)
class WorkforceDesignResult:
    design: WorkforceDesign
    validation: WorkforceValidation
    profile: MissionCapabilityProfile
    task_ids: tuple[str, ...]

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "design": self.design.to_operator_view(),
            "validation": self.validation.to_operator_view(),
            "understanding": self.profile.to_operator_view(),
            "mission_id": self.profile.mission_id,
            "task_ids": list(self.task_ids),
            "diagnostics": design_diagnostics(
                profile=self.profile, design=self.design, validation=self.validation
            ),
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


@dataclass(frozen=True)
class WorkforcePreview:
    design: WorkforceDesign
    validation: WorkforceValidation
    plan: Any | None
    snapshot: Any
    candidates: tuple[Any, ...] = ()
    reason: str = ""

    def to_operator_view(self) -> dict[str, Any]:
        plan = self.plan
        return {
            "design": self.design.to_operator_view(),
            "validation": self.validation.to_operator_view(),
            "preview": {
                "available": plan is not None,
                "selected_agents": [item.agent_id for item in plan.selected] if plan else [],
                "deferred_agents": [item.agent_id for item in plan.deferred] if plan else [],
                "estimated_tokens": plan.estimated_tokens if plan else 0,
                "selection_rationale": list(plan.rationale) if plan else [],
                "state_changed": False,
            },
            "reason": self.reason,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


@dataclass(frozen=True)
class WorkforceSpawnResult:
    design: WorkforceDesign
    validation: WorkforceValidation
    plan: Any
    snapshot: Any
    spawned_agent_ids: tuple[str, ...] = ()
    deferred_agent_ids: tuple[str, ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "design": self.design.to_operator_view(),
            "validation": self.validation.to_operator_view(),
            "spawn": {
                "spawned_agents": list(self.spawned_agent_ids),
                "deferred_agents": list(self.deferred_agent_ids),
                "estimated_tokens": self.plan.estimated_tokens,
                "selection_rationale": list(self.plan.rationale),
                "execution_started": False,
                "canonical_task_state_changed": False,
            },
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


@dataclass(frozen=True)
class WorkforceCompletionResult:
    design: WorkforceDesign
    assessment: CompletionAssessment
    outcomes: tuple[WorkforceOutcome, ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "design": self.design.to_operator_view(),
            "completion": self.assessment.to_operator_view(),
            "outcomes": [item.to_operator_view() for item in self.outcomes],
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


@dataclass(frozen=True)
class WorkforceReplanResult:
    design: WorkforceDesign
    decision: WorkforceReplanDecision
    outcomes: tuple[WorkforceOutcome, ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "design": self.design.to_operator_view(),
            "replan": self.decision.to_operator_view(),
            "outcomes": [item.to_operator_view() for item in self.outcomes],
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "execution_started": False,
        }


class WorkforceRuntimeService:
    """Bind adaptive workforce design to one mission runtime instance."""

    def __init__(
        self,
        runtime: Any,
        *,
        understanding: MissionUnderstanding | None = None,
        inference: CapabilityInference | None = None,
        coordinator: AdaptiveWorkforceCoordinator | None = None,
        policy_provider: Any | None = None,
        require_manifest: bool = True,
    ) -> None:
        if runtime is None or not callable(getattr(runtime, "load_snapshot", None)):
            raise WorkforceRuntimeError("mission_runtime_required")
        self.runtime = runtime
        self.understanding = understanding or MissionUnderstanding(inference=inference)
        self.coordinator = coordinator or AdaptiveWorkforceCoordinator()
        self.policy_provider = policy_provider or StoreWorkspacePolicyProvider(runtime.store)
        self.require_manifest = require_manifest

    async def design(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str] | None = None,
        objective: str = "",
        success_criteria: Sequence[str] = (),
        constraints: Sequence[str] = (),
        requested_requirements: Sequence[Any] = (),
        tasks: Sequence[Mapping[str, Any]] | None = None,
        actor_id: str,
        identity_verified: bool,
        platform_authorized: bool = False,
        limits: WorkforceLimits | None = None,
        max_replans: int = 1,
        replans_used: int = 0,
        existing_role_ids: Sequence[str] = (),
        allowed_pairs_by_task: Mapping[str, Sequence[tuple[str, str]]] | None = None,
    ) -> WorkforceDesignResult:
        snapshot = await self.runtime.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        mission_task_ids = tuple(str(item) for item in snapshot.task_ids)
        selected_tasks = tuple(
            str(item).strip()
            for item in (task_ids if task_ids is not None else mission_task_ids)
            if str(item).strip()
        )
        if not selected_tasks:
            raise WorkforceRuntimeError("mission_has_no_tasks")
        if not set(selected_tasks).issubset(set(mission_task_ids)):
            raise WorkforceRuntimeError("task_outside_mission_scope")
        task_rows = await self._task_rows(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_ids=selected_tasks,
            supplied_tasks=tasks,
        )
        policy = await self._policy(workspace_id)
        catalogue = CapabilityCatalogue.from_adapter_registry(
            self.runtime.adapters,
            policy=policy,
            scope_type="workspace" if workspace_id is not None else "platform",
            require_manifest=self.require_manifest,
        )
        profile = await self.understanding.infer_async(
            mission_id=mission_id,
            workspace_id=workspace_id,
            objective=objective or self._default_objective(snapshot),
            tasks=task_rows,
            success_criteria=success_criteria,
            constraints=constraints,
            requested_requirements=requested_requirements,
            descriptors=catalogue.descriptors,
        )
        design = self.coordinator.design(
            profile=profile,
            catalogue=catalogue,
            task_ids=selected_tasks,
            task_objectives={
                str(row.get("task_id")): str(row.get("description") or "")
                for row in task_rows
            },
            task_dependencies={
                str(row.get("task_id")): tuple(row.get("depends_on") or ())
                for row in task_rows
            },
            limits=limits,
            existing_role_ids=existing_role_ids,
            replans_used=replans_used,
            max_replans=max_replans,
        )
        budget = dict(snapshot.state_snapshot.get("budget") or {})
        agents = dict(snapshot.state_snapshot.get("agents") or {})
        active_agents = [
            item for item in agents.values()
            if str(item.get("status") or "") in {"spawned", "running", "outcome_unknown"}
        ]
        existing_tokens = sum(int(item.get("estimated_tokens", 0) or 0) for item in agents.values())
        max_tokens = budget.get("max_tokens")
        context = WorkforceAdmissionContext(
            mission_id=mission_id,
            scope_type="workspace" if workspace_id is not None else "platform",
            workspace_id=workspace_id,
            actor_id=actor_id,
            identity_verified=identity_verified,
            policy=policy,
            platform_authorized=platform_authorized,
            budget_max_tokens=int(max_tokens) if max_tokens is not None else None,
            budget_tokens_used=int(budget.get("tokens_used", 0) or 0),
            budget_exhausted=bool(budget.get("exhausted")),
            existing_agent_count=len(agents),
            active_agent_count=len(active_agents),
            existing_estimated_tokens=existing_tokens,
            mission_task_ids=mission_task_ids,
            allowed_pairs_by_task=(
                None
                if allowed_pairs_by_task is None
                else {
                    str(task_id): frozenset(
                        (str(pair[0]), str(pair[1])) for pair in pairs
                    )
                    for task_id, pairs in allowed_pairs_by_task.items()
                }
            ),
        )
        validation = validate_workforce(design, context=context, catalogue=catalogue)
        return WorkforceDesignResult(
            design=design,
            validation=validation,
            profile=profile,
            task_ids=selected_tasks,
        )

    async def preview(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str] | None = None,
        objective: str = "",
        success_criteria: Sequence[str] = (),
        constraints: Sequence[str] = (),
        requested_requirements: Sequence[Any] = (),
        tasks: Sequence[Mapping[str, Any]] | None = None,
        actor_id: str,
        identity_verified: bool,
        platform_authorized: bool = False,
        limits: WorkforceLimits | None = None,
        complexity_score: float | None = None,
        max_replans: int = 1,
        replans_used: int = 0,
        existing_role_ids: Sequence[str] = (),
    ) -> WorkforcePreview:
        result = await self.design(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_ids=task_ids,
            objective=objective,
            success_criteria=success_criteria,
            constraints=constraints,
            requested_requirements=requested_requirements,
            tasks=tasks,
            actor_id=actor_id,
            identity_verified=identity_verified,
            platform_authorized=platform_authorized,
            limits=limits,
            max_replans=max_replans,
            replans_used=replans_used,
            existing_role_ids=existing_role_ids,
        )
        snapshot = await self.runtime.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        if not result.validation.allowed:
            return WorkforcePreview(
                design=result.design,
                validation=result.validation,
                plan=None,
                snapshot=snapshot,
                reason=";".join(result.validation.reason_codes) or "workforce_not_admitted",
            )
        candidates = self.coordinator.candidates(result.design, validation=result.validation)
        plan, snapshot = await self.runtime.preview_swarm(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_ids=[item.task_id for item in result.validation.validated_roles],
            candidates=candidates,
            complexity_score=(
                complexity_score
                if complexity_score is not None
                else self._default_complexity(result.design)
            ),
            limits=self._swarm_limits(limits),
        )
        return WorkforcePreview(
            design=result.design,
            validation=result.validation,
            plan=plan,
            snapshot=snapshot,
            candidates=candidates,
        )

    async def spawn(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str] | None = None,
        objective: str = "",
        success_criteria: Sequence[str] = (),
        constraints: Sequence[str] = (),
        requested_requirements: Sequence[Any] = (),
        tasks: Sequence[Mapping[str, Any]] | None = None,
        actor_id: str,
        identity_verified: bool,
        platform_authorized: bool = False,
        limits: WorkforceLimits | None = None,
        complexity_score: float | None = None,
        idempotency_prefix: str,
        correlation_id: str,
        director_id: str = "director",
        max_replans: int = 1,
        replans_used: int = 0,
        existing_role_ids: Sequence[str] = (),
    ) -> WorkforceSpawnResult:
        result = await self.design(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_ids=task_ids,
            objective=objective,
            success_criteria=success_criteria,
            constraints=constraints,
            requested_requirements=requested_requirements,
            tasks=tasks,
            actor_id=actor_id,
            identity_verified=identity_verified,
            platform_authorized=platform_authorized,
            limits=limits,
            max_replans=max_replans,
            replans_used=replans_used,
            existing_role_ids=existing_role_ids,
        )
        if not result.validation.allowed:
            raise WorkforceAdmissionDenied(
                result.validation.reason_codes[0] if result.validation.reason_codes else "workforce_not_admitted",
                result.validation,
            )
        candidates = self.coordinator.candidates(result.design, validation=result.validation)
        plan, snapshot = await self.runtime.spawn_swarm(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_ids=[item.task_id for item in result.validation.validated_roles],
            candidates=candidates,
            complexity_score=(
                complexity_score
                if complexity_score is not None
                else self._default_complexity(result.design)
            ),
            idempotency_prefix=idempotency_prefix,
            correlation_id=correlation_id,
            limits=self._swarm_limits(limits),
            director_id=director_id,
        )
        return WorkforceSpawnResult(
            design=result.design,
            validation=result.validation,
            plan=plan,
            snapshot=snapshot,
            spawned_agent_ids=tuple(item.agent_id for item in plan.selected),
            deferred_agent_ids=tuple(item.agent_id for item in plan.deferred),
        )

    async def assess_completion(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str] | None = None,
        objective: str = "",
        success_criteria: Sequence[str] = (),
        constraints: Sequence[str] = (),
        requested_requirements: Sequence[Any] = (),
        tasks: Sequence[Mapping[str, Any]] | None = None,
        actor_id: str,
        identity_verified: bool,
        platform_authorized: bool = False,
        limits: WorkforceLimits | None = None,
        max_replans: int = 1,
        replans_used: int = 0,
        existing_role_ids: Sequence[str] = (),
    ) -> WorkforceCompletionResult:
        result = await self.design(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_ids=task_ids,
            objective=objective,
            success_criteria=success_criteria,
            constraints=constraints,
            requested_requirements=requested_requirements,
            tasks=tasks,
            actor_id=actor_id,
            identity_verified=identity_verified,
            platform_authorized=platform_authorized,
            limits=limits,
            max_replans=max_replans,
            replans_used=replans_used,
            existing_role_ids=existing_role_ids,
        )
        snapshot = await self.runtime.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        outcomes = self._outcomes(result.design, snapshot)
        assessment = self.coordinator.assess_completion(
            design=result.design, outcomes=outcomes
        )
        return WorkforceCompletionResult(
            design=result.design, assessment=assessment, outcomes=outcomes
        )

    async def replan(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str] | None = None,
        objective: str = "",
        success_criteria: Sequence[str] = (),
        constraints: Sequence[str] = (),
        requested_requirements: Sequence[Any] = (),
        new_requirements: Sequence[CapabilityRequirement] = (),
        tasks: Sequence[Mapping[str, Any]] | None = None,
        actor_id: str,
        identity_verified: bool,
        platform_authorized: bool = False,
        limits: WorkforceLimits | None = None,
        reason: str = "evidence_gap",
        severity: str = "medium",
        observed_deviation: str = "A required capability has no completed evidence.",
        evidence_refs: Sequence[str] = (),
        max_replans: int = 1,
        replans_used: int = 0,
        existing_role_ids: Sequence[str] = (),
    ) -> WorkforceReplanResult:
        result = await self.design(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_ids=task_ids,
            objective=objective,
            success_criteria=success_criteria,
            constraints=constraints,
            requested_requirements=requested_requirements,
            tasks=tasks,
            actor_id=actor_id,
            identity_verified=identity_verified,
            platform_authorized=platform_authorized,
            limits=limits,
            max_replans=max_replans,
            replans_used=replans_used,
            existing_role_ids=existing_role_ids,
        )
        snapshot = await self.runtime.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        outcomes = self._outcomes(result.design, snapshot)
        budget = dict(snapshot.state_snapshot.get("budget") or {})
        policy = await self._policy(workspace_id)
        catalogue = CapabilityCatalogue.from_adapter_registry(
            self.runtime.adapters,
            policy=policy,
            scope_type="workspace" if workspace_id is not None else "platform",
            require_manifest=self.require_manifest,
        )
        trigger = ReplanTrigger(
            reason=reason,
            severity=severity,
            evidence_refs=tuple(evidence_refs) or tuple(
                ref for item in outcomes for ref in item.evidence_refs
            ) or ("mission:replan_requested",),
            observed_deviation=observed_deviation,
        )
        decision = self.coordinator.replan(
            design=result.design,
            outcomes=outcomes,
            catalogue=catalogue,
            trigger=trigger,
            new_requirements=new_requirements,
            task_ids=result.task_ids,
            task_objectives={
                str(row.get("task_id")): str(row.get("description") or "")
                for row in await self._task_rows(
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    task_ids=result.task_ids,
                    supplied_tasks=tasks,
                )
            },
            limits=limits,
            budget_exhausted=bool(budget.get("exhausted")),
        )
        return WorkforceReplanResult(
            design=result.design, decision=decision, outcomes=outcomes
        )

    async def _task_rows(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str],
        supplied_tasks: Sequence[Mapping[str, Any]] | None,
    ) -> tuple[Mapping[str, Any], ...]:
        if supplied_tasks is not None:
            by_id = {
                str(item.get("task_id") or item.get("id") or ""): item
                for item in supplied_tasks
                if isinstance(item, Mapping)
            }
            missing = [task_id for task_id in task_ids if task_id not in by_id]
            if missing:
                raise WorkforceRuntimeError("supplied_task_missing")
            return tuple(by_id[task_id] for task_id in task_ids)
        if workspace_id is None:
            raise WorkforceRuntimeError("platform_task_source_required")
        rows: list[Mapping[str, Any]] = []
        for task_id in task_ids:
            row = await self.runtime.store.get_workspace_task(
                task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
            )
            if not row:
                raise WorkforceRuntimeError("mission_task_not_found")
            payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
            rows.append(
                {
                    "task_id": str(row.get("id") or task_id),
                    "description": str(payload.get("description") or payload.get("title") or ""),
                    "capability": str(payload.get("capability") or ""),
                    "depends_on": tuple(payload.get("depends_on") or ()),
                    "success_criteria": tuple(payload.get("success_criteria") or ()),
                    "risk_class": str(payload.get("risk_class") or "LOW"),
                    "side_effect_class": str(payload.get("side_effect_class") or "advisory_only"),
                }
            )
        return tuple(rows)

    async def _policy(self, workspace_id: str | None) -> CataloguePolicy | None:
        if workspace_id is None:
            return None
        try:
            record = await self.policy_provider.get_workspace_admission_policy_record(workspace_id)
        except Exception:  # noqa: BLE001 - policy unavailability must deny, not crash design
            record = None
        policy = CataloguePolicy.from_record(workspace_id, record)
        if policy is None:
            # A missing policy is a disabled policy, never an implicit grant.
            return CataloguePolicy(
                workspace_id=str(workspace_id).strip(),
                enabled=False,
                allowed_pairs=frozenset(),
            )
        return policy

    @staticmethod
    def _outcomes(design: WorkforceDesign, snapshot: Any) -> tuple[WorkforceOutcome, ...]:
        agents = dict((getattr(snapshot, "state_snapshot", {}) or {}).get("agents") or {})
        outcomes: list[WorkforceOutcome] = []
        for role in design.all_roles:
            record = agents.get(role.role_id)
            if not isinstance(record, Mapping):
                continue
            if str(record.get("capability") or "") != role.primary_capability:
                continue
            outcomes.append(WorkforceOutcome.from_agent_record(role.role_id, record))
        return tuple(outcomes)

    @staticmethod
    def _default_objective(snapshot: Any) -> str:
        state = getattr(snapshot, "state_snapshot", {}) or {}
        for key in ("objective", "mission_objective", "title"):
            value = str(state.get(key) or "").strip()
            if value:
                return value
        return f"Mission {getattr(snapshot, 'mission_id', 'mission')}"

    @staticmethod
    def _default_complexity(design: WorkforceDesign) -> float:
        required = len(design.profile.required_capabilities)
        return max(0.2, min(0.9, 0.2 + 0.1 * required))

    @staticmethod
    def _swarm_limits(limits: WorkforceLimits | None) -> Any:
        if limits is None:
            return None
        from ..orchestration.swarm_planning import SwarmLimits

        return SwarmLimits(
            max_agents=limits.max_roles,
            max_parallel_agents=limits.max_parallel_roles,
            max_agents_per_task=limits.max_roles_per_task,
            max_total_estimated_tokens=limits.max_total_estimated_tokens,
        )


__all__ = [
    "WorkforceCompletionResult",
    "WorkforceDesignResult",
    "WorkforcePreview",
    "WorkforceReplanResult",
    "WorkforceRuntimeError",
    "WorkforceRuntimeService",
    "WorkforceSpawnResult",
]
