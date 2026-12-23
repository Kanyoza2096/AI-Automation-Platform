"""Service facade for the Director Dynamic Skill Ecosystem.

The facade is the only object the API and integration tests need. It wires the
registry, planner, executor and outcome ledger together. It does not own mission
admission, execution authority or publishing authority; every native invocation
still passes through the existing ``AdapterRegistry`` guard.
"""
from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .composition import SkillPlanner, SkillPlanRequest
from .contracts import (
    SkillConstraints,
    SkillExecutionRecord,
    SkillManifest,
    SkillPlan,
    SkillRequirement,
    TRUST_TENANT,
)
from .execution import (
    SkillExecutionError,
    SkillExecutionJournal,
    SkillExecutor,
)
from .library import IN_PROCESS_SKILLS, build_default_skill_registry, in_process_engine_ids
from .outcomes import SkillOutcomeLedger, SkillOutcomeSignal
from .persistence import (
    MonitoredSkillStore,
    SkillPersistenceState,
    probe_store,
)
from .registry import SkillRegistry, SkillResolution
from .validation import SkillValidationResult, validate_skill_manifest

logger = logging.getLogger("kdo.director.skills")


class SkillServiceError(RuntimeError):
    def __init__(self, reason: str, *, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


class SkillServiceValidationError(SkillServiceError):
    """A requested VALIDATED transition was refused by deterministic validation."""

    def __init__(self, result: SkillValidationResult) -> None:
        super().__init__(
            "skill_validation_blocked",
            detail=",".join(result.blocked_reasons),
        )
        self.result = result


def _env_enabled(name: str) -> bool:
    return str(os.getenv(name, "")).strip().lower() in {"1", "true", "yes", "on"}


class SkillService:
    def __init__(
        self,
        *,
        adapter_registry: Any | None = None,
        store: Any | None = None,
        registry: SkillRegistry | None = None,
        planner: SkillPlanner | None = None,
        executor: SkillExecutor | None = None,
        ledger: SkillOutcomeLedger | None = None,
        in_process: Mapping[str, Callable[[Mapping[str, Any]], Mapping[str, Any]]] | None = None,
        runtime_version: str = "1.0.0",
        allow_third_party_execution: bool = False,
    ) -> None:
        self.persistence = SkillPersistenceState(attached=store is not None)
        # Wrap before constructing anything that writes: the registry mirror,
        # outcome ledger and executor all persist through this store, so a
        # failure anywhere is observable instead of a swallowed warning.
        self.store = MonitoredSkillStore(store, self.persistence) if store is not None else None
        self.runtime_version = runtime_version
        self.allow_third_party_execution = allow_third_party_execution
        self.registry = registry or build_default_skill_registry(
            store=self.store,
            runtime_version=runtime_version,
            allow_third_party_execution=allow_third_party_execution,
        )
        self.planner = planner or SkillPlanner(self.registry, runtime_version=runtime_version)
        self.in_process = dict(in_process or IN_PROCESS_SKILLS)
        self.ledger = ledger or SkillOutcomeLedger(store=self.store)
        self.adapter_registry = adapter_registry
        self.executor = executor
        if self.executor is None and adapter_registry is not None:
            self.executor = SkillExecutor(
                self.registry,
                adapter_registry,
                in_process=self.in_process,
                journal=SkillExecutionJournal(),
                store=self.store,
            )
        self._plans: dict[tuple[str, str], SkillPlan] = {}
        self._executions: dict[tuple[str, str], list[SkillExecutionRecord]] = {}

    @property
    def durable(self) -> bool:
        """True only when a durable store is attached, not when it is healthy."""
        return self.store is not None

    @property
    def durable_verified(self) -> bool:
        """True only after a durable write was acknowledged most recently."""
        return self.persistence.verified

    def persistence_health(self, *, probe_workspace_id: str | None = None) -> dict[str, Any]:
        """Truthful attachment + verified-write status, never a durability claim.

        ``probe_workspace_id`` additionally performs a bounded read to prove the
        RPC surface is reachable. A probe is reachability evidence only; it never
        writes and never marks the store verified.
        """
        view = self.persistence.to_operator_view()
        if probe_workspace_id and self.store is not None:
            workspace = self._workspace(probe_workspace_id)
            view["probe"] = probe_store(self.store, self.persistence, workspace)
            view["reason_codes"] = list(self.persistence.reason_codes())
        return view

    # ------------------------------------------------------------------ catalog
    def catalog(
        self,
        workspace_id: str,
        *,
        lifecycle: str | None = None,
        capability: str | None = None,
    ) -> tuple[SkillManifest, ...]:
        workspace = self._workspace(workspace_id)
        return self.registry.visible(workspace, lifecycle=lifecycle, capability=capability)

    def describe(self, workspace_id: str, skill_id: str, *, version: str | None = None) -> SkillManifest | None:
        return self.registry.describe(skill_id, self._workspace(workspace_id), version=version)

    def catalogue_fingerprint(self, workspace_id: str) -> str:
        return self.registry.catalogue_fingerprint(self._workspace(workspace_id))

    def audit(self, workspace_id: str, *, limit: int = 100):
        return self.registry.audit_events(self._workspace(workspace_id), limit=limit)

    def resolve(self, requirement: SkillRequirement, workspace_id: str, *, constraints: SkillConstraints | None = None) -> SkillResolution:
        return self.registry.resolve(
            requirement,
            self._workspace(workspace_id),
            constraints=constraints,
            available_engines=self.available_engines(),
            runtime_version=self.runtime_version,
        )

    def available_engines(self) -> frozenset[str]:
        """Engines this service can prove are registered. Never returns None."""
        engines: set[str] = set(in_process_engine_ids())
        if self.adapter_registry is not None and callable(getattr(self.adapter_registry, "describe", None)):
            try:
                engines.update(str(item.get("engine_id")) for item in self.adapter_registry.describe())
            except Exception:
                # An unreadable catalogue cannot prove a native binding exists.
                # Return the in-process engines only so the planner reports a gap
                # instead of assuming every engine is available.
                return frozenset(engines)
        if self.adapter_registry is None:
            # Without an adapter registry the planner cannot prove a native
            # binding is available. Keep the in-process engines only.
            return frozenset(engines)
        return frozenset(engines)

    # --------------------------------------------------------------- lifecycle
    def register_tenant_skill(
        self,
        manifest: SkillManifest,
        *,
        workspace_id: str,
        actor_id: str,
    ) -> SkillManifest:
        workspace = self._workspace(workspace_id)
        if manifest.trust_level == TRUST_TENANT and not str(actor_id or "").strip():
            raise SkillServiceError("skill_registration_actor_required")
        return self.registry.register(
            manifest,
            actor_id=actor_id,
            workspace_id=workspace,
            builtin=False,
        )

    def register_draft_skill(
        self,
        manifest: SkillManifest,
        *,
        workspace_id: str,
        actor_id: str,
    ) -> SkillManifest:
        """Register a tenant skill that must start in ``DRAFT``.

        Draft registration is not activation: it records an immutable version so
        an operator can inspect and validate it. Only an explicit,
        validation-backed transition can move it to ``VALIDATED``.
        """
        if not isinstance(manifest, SkillManifest):
            raise SkillServiceError("skill_manifest_type_invalid")
        if manifest.lifecycle != "DRAFT":
            raise SkillServiceError("skill_registration_must_start_draft")
        return self.register_tenant_skill(manifest, workspace_id=workspace_id, actor_id=actor_id)

    def validate_manifest(self, manifest: SkillManifest) -> SkillValidationResult:
        return validate_skill_manifest(
            manifest,
            adapter_registry=self.adapter_registry,
            in_process=self.in_process,
            runtime_version=self.runtime_version,
            allow_third_party_execution=self.allow_third_party_execution,
        )

    def validate_skill(
        self,
        workspace_id: str,
        skill_id: str,
        *,
        version: str | None = None,
    ) -> SkillValidationResult | None:
        manifest = self.registry.describe(skill_id, self._workspace(workspace_id), version=version)
        if manifest is None:
            return None
        return self.validate_manifest(manifest)

    def transition_skill(
        self,
        skill_id: str,
        version: str,
        target: str,
        *,
        workspace_id: str,
        actor_id: str,
        reason: str,
    ) -> SkillManifest:
        return self.registry.transition(
            skill_id,
            version,
            target,
            actor_id=actor_id,
            reason=reason,
            workspace_id=self._workspace(workspace_id),
        )

    def transition_tenant_skill(
        self,
        skill_id: str,
        version: str,
        target: str,
        *,
        workspace_id: str,
        actor_id: str,
        reason: str,
    ) -> SkillManifest:
        """Transition a tenant skill, gating ``VALIDATED`` on real validation.

        The transition still runs through the registry's audited transition graph;
        this only refuses a ``VALIDATED`` target whose live binding cannot be
        proven. ``DRAFT -> ACTIVE`` remains rejected by the registry graph, so a
        skill can never bypass validation on the way to activation.
        """
        workspace = self._workspace(workspace_id)
        if str(target or "").strip() == "VALIDATED":
            manifest = self.registry.describe(skill_id, workspace, version=version)
            if manifest is None:
                raise SkillServiceError("skill_version_not_found")
            result = self.validate_manifest(manifest)
            if not result.valid:
                raise SkillServiceValidationError(result)
        return self.transition_skill(
            skill_id,
            version,
            target,
            workspace_id=workspace_id,
            actor_id=actor_id,
            reason=reason,
        )

    # ------------------------------------------------------------------- plans
    def plan(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        requirements: Sequence[SkillRequirement],
        constraints: SkillConstraints | None = None,
        budget_seconds: float = 120.0,
        objective: str = "",
        task_dependencies: Mapping[str, Sequence[str]] | None = None,
        adapter_registry: Any | None = None,
        expand_skill_dependencies: bool = True,
    ) -> SkillPlan:
        workspace = self._workspace(workspace_id)
        self.attach_adapter_registry(adapter_registry)
        request = SkillPlanRequest(
            mission_id=mission_id,
            workspace_id=workspace,
            requirements=tuple(requirements),
            constraints=constraints or SkillConstraints(),
            budget_seconds=budget_seconds,
            objective=objective,
            task_dependencies=task_dependencies or {},
            available_engines=self.available_engines(),
            expand_skill_dependencies=expand_skill_dependencies,
        )
        plan = self.planner.plan(request)
        self._plans[(workspace, plan.plan_id)] = plan
        self._persist_plan(plan)
        return plan

    def plan_from_workforce_design(
        self,
        design: Any,
        *,
        workspace_id: str,
        mission_id: str,
        task_inputs: Mapping[str, Mapping[str, Any]] | None = None,
        constraints: SkillConstraints | None = None,
        budget_seconds: float = 120.0,
        adapter_registry: Any | None = None,
        expand_skill_dependencies: bool = True,
    ) -> SkillPlan:
        """Consume the existing workforce design without duplicating inference."""
        roles = getattr(design, "roles", ()) or ()
        requirements: list[SkillRequirement] = []
        inputs_by_task = dict(task_inputs or {})
        for role in roles:
            capability = str(getattr(role, "primary_capability", "") or "").strip()
            if not capability:
                continue
            task_id = str(getattr(role, "task_id", "") or "").strip()
            requirements.append(
                SkillRequirement(
                    capability=capability,
                    necessity="required",
                    task_id=task_id,
                    objective=str(getattr(role, "objective", "") or ""),
                    inputs=dict(inputs_by_task.get(task_id, {})),
                    evidence_refs=tuple(str(item) for item in (getattr(role, "evidence_refs", ()) or ())),
                    origin="workforce_design",
                )
            )
        if not requirements:
            raise SkillServiceError("workforce_design_has_no_capabilities")
        return self.plan(
            mission_id=mission_id,
            workspace_id=workspace_id,
            requirements=requirements,
            constraints=constraints,
            budget_seconds=budget_seconds,
            adapter_registry=adapter_registry,
            expand_skill_dependencies=expand_skill_dependencies,
        )

    def attach_adapter_registry(self, adapter_registry: Any | None) -> None:
        if adapter_registry is None:
            return
        self.adapter_registry = adapter_registry
        if self.executor is None:
            self.executor = SkillExecutor(
                self.registry,
                adapter_registry,
                in_process=self.in_process,
                journal=SkillExecutionJournal(),
                store=self.store,
            )

    def get_plan(self, workspace_id: str, plan_id: str) -> SkillPlan | Mapping[str, Any] | None:
        workspace = self._workspace(workspace_id)
        plan = self._plans.get((workspace, plan_id))
        if plan is not None:
            return plan
        if self.store is not None:
            read = getattr(self.store, "get_plan", None)
            if callable(read):
                try:
                    payload = read(plan_id, workspace)
                except Exception:
                    logger.warning("director_skill_plan_read_failed", exc_info=True)
                    return None
                return payload if isinstance(payload, Mapping) else None
        return None

    def plan_view(self, workspace_id: str, plan_id: str) -> dict[str, Any] | None:
        plan = self.get_plan(workspace_id, plan_id)
        if plan is None:
            return None
        if isinstance(plan, SkillPlan):
            return plan.to_operator_view()
        return dict(plan)

    # --------------------------------------------------------------- execution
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
        if self.executor is None:
            raise SkillExecutionError("skill_executor_adapter_registry_required")
        # Migration 242 makes execution/outcome lineage reference a real plan.
        # Persisting is idempotent, so an explicitly constructed plan is safe.
        self._persist_plan(plan)
        record = await self.executor.execute(
            plan,
            actor_id=actor_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            objective=objective,
            timeout_seconds=timeout_seconds,
            cancellation_event=cancellation_event,
        )
        self._executions.setdefault((plan.workspace_id, plan.plan_id), []).append(record)
        self.ledger.record(record, actor_id=actor_id)
        return record

    def executions(self, workspace_id: str, plan_id: str) -> tuple[SkillExecutionRecord, ...]:
        workspace = self._workspace(workspace_id)
        return tuple(self._executions.get((workspace, plan_id), ()))

    def record_runtime_execution(
        self, record: SkillExecutionRecord, *, actor_id: str = "director-runtime"
    ) -> bool:
        """Adopt an execution the runtime already performed.

        The live worker wave executes skill steps through the existing agent
        path; this records the resulting lineage/outcomes for inspection and
        advisory OODA signals. It never re-invokes an adapter, and it is
        idempotent on ``execution_id`` so a repaired/replayed wave cannot
        duplicate outcomes.

        When a durable store is attached the execution row is written before
        the outcome rows, because migration 242 now requires every outcome to
        reference an existing workspace-scoped execution. Returns ``False`` only
        when a durable store exists and that execution write failed; outcomes
        are then kept in memory instead of being written without their parent.
        """
        if not isinstance(record, SkillExecutionRecord):
            raise SkillExecutionError("skill_execution_record_invalid")
        bucket = self._executions.setdefault((record.workspace_id, record.plan_id), [])
        if any(item.execution_id == record.execution_id for item in bucket):
            return True
        bucket.append(record)
        persisted = True
        if self.store is not None:
            persist_execution = getattr(self.store, "record_execution", None)
            if callable(persist_execution):
                try:
                    persist_execution(record.to_operator_view(), actor_id=actor_id)
                except Exception:
                    persisted = False
                    logger.warning("director_skill_execution_persistence_failed", exc_info=True)
        self.ledger.record(record, actor_id=actor_id, persist=persisted)
        return persisted

    def _execution_views(self, workspace_id: str, plan_id: str) -> list[dict[str, Any]]:
        workspace = self._workspace(workspace_id)
        records = self._executions.get((workspace, plan_id), [])
        if records:
            return [record.to_operator_view() for record in reversed(records)]
        if self.store is not None:
            read = getattr(self.store, "list_executions", None)
            if callable(read):
                try:
                    rows = read(workspace, plan_id, limit=200)
                    return [dict(row) for row in rows if isinstance(row, Mapping)]
                except Exception:
                    logger.warning("director_skill_execution_read_failed", exc_info=True)
        return []

    def status(self, workspace_id: str, plan_id: str) -> dict[str, Any]:
        workspace = self._workspace(workspace_id)
        view = self.plan_view(workspace, plan_id) or {}
        executions = self._execution_views(workspace, plan_id)
        latest = executions[0] if executions else None
        return {
            "plan_id": plan_id,
            "mission_id": view.get("mission_id", ""),
            "workspace_id": workspace,
            "plan_status": view.get("status", "UNKNOWN"),
            "execution_count": len(executions),
            "latest_execution": latest,
            "durable": self.durable,
            "durable_verified": self.durable_verified,
            "persistence": self.persistence.to_operator_view(),
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }

    def evidence(self, workspace_id: str, plan_id: str) -> dict[str, Any]:
        workspace = self._workspace(workspace_id)
        executions = self._execution_views(workspace, plan_id)
        steps: list[dict[str, Any]] = []
        for execution in executions:
            for result in execution.get("step_results") or ():
                if not isinstance(result, Mapping):
                    continue
                steps.append(
                    {
                        "execution_id": execution.get("execution_id", ""),
                        "step_id": result.get("step_id", ""),
                        "skill_id": result.get("skill_id", ""),
                        "skill_version": result.get("skill_version", ""),
                        "capability": result.get("capability", ""),
                        "status": result.get("status", ""),
                        "evidence_refs": list(result.get("evidence_refs") or ()),
                        "recorded_at": result.get("finished_at", ""),
                    }
                )
        outcomes = self.ledger.outcomes(workspace, limit=200)
        return {
            "plan_id": plan_id,
            "workspace_id": workspace,
            "steps": steps,
            "outcome_count": len(outcomes),
            "durable": self.durable,
            "durable_verified": self.durable_verified,
            "persistence": self.persistence.to_operator_view(),
            "authority": "advisory_only",
            "publish_permitted": False,
        }

    def gaps(self, workspace_id: str, plan_id: str) -> tuple[dict[str, Any], ...]:
        view = self.plan_view(workspace_id, plan_id)
        if view is None:
            return ()
        return tuple(item for item in view.get("gaps") or () if isinstance(item, Mapping))

    def outcomes(self, workspace_id: str, *, limit: int = 100):
        return self.ledger.outcomes(self._workspace(workspace_id), limit=limit)

    def signals(self, workspace_id: str, *, limit: int = 100) -> tuple[SkillOutcomeSignal, ...]:
        return self.ledger.bounded_signals(self._workspace(workspace_id), limit=limit)

    def selection_hint(self, workspace_id: str, capability: str) -> dict[str, Any]:
        return self.ledger.selection_hint(self._workspace(workspace_id), capability)

    # ---------------------------------------------------------------- helpers
    def _workspace(self, workspace_id: str) -> str:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise SkillServiceError("skill_workspace_required")
        return workspace

    def _persist_plan(self, plan: SkillPlan) -> None:
        if self.store is None:
            return
        persist = getattr(self.store, "record_plan", None)
        if callable(persist):
            try:
                persist(plan.to_operator_view(), actor_id="director:skill-planner")
            except Exception:
                logger.warning("director_skill_plan_persistence_failed", exc_info=True)


def build_skill_service(
    *,
    director_store: Any | None = None,
    adapter_registry: Any | None = None,
    runtime_version: str = "1.0.0",
) -> SkillService:
    """Build the service with an opt-in durable store.

    Durable persistence requires both the canonical durable Director store and
    ``KDO_DIRECTOR_SKILL_DURABLE_ENABLED``. Without both, the service is
    explicitly in-memory and reports ``durable: false``.
    """
    store = None
    if _env_enabled("KDO_DIRECTOR_SKILL_DURABLE_ENABLED") and director_store is not None:
        from .persistence import build_skill_store

        try:
            store = build_skill_store(director_store)
        except Exception:
            logger.warning("director_skill_store_unavailable", exc_info=True)
            store = None
    return SkillService(adapter_registry=adapter_registry, store=store, runtime_version=runtime_version)


__all__ = ["SkillService", "SkillServiceError", "SkillServiceValidationError", "build_skill_service"]
