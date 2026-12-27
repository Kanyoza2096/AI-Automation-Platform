"""Durable Director orchestration runtime over native engine adapters.

This layer coordinates only advisory/read-only native work. It never invokes
KCPG commands, Action Kernel execution, publishing, or other external actions.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import time
from typing import Any, Callable, Mapping, Sequence

from .contracts import (
    AdapterRegistry,
    EngineAttemptReconciliation,
    EngineContribution,
    ExecutionAttemptReference,
    MissionTaskContext,
)
from ..execution_authority import MissionExecutionAuthority
from ..evidence_verification import (
    EvidenceContractError,
    EvidenceRegistry,
    VERIFICATION_PROVENANCE_INDEPENDENT,
    VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY,
    VerificationAuthority,
    VerificationContractError,
    VerificationRecord,
    verification_allows_completion,
)
from ..resource_controller import ResourceController, ResourceControllerError
from .mission_health import (
    HEALTHY,
    MissionHealthAssessment,
    assess_mission_health as project_mission_health,
)
from .publication_receipts import (
    BLOCKED_RECONCILIATION_OUTCOMES,
    PUBLICATION_RECEIPT_EVENT,
    PUBLICATION_RECONCILIATION_SCHEMA,
    plan_terminal_publication_receipts,
    receipt_idempotency_key,
)
from .context_assembly import (
    ROUTE_BLOCKER_AGENT_UNAVAILABLE,
    MissionContext,
    MissionContextRequest,
    ReviewerVeto,
    assemble_mission_context,
)
from .deadlines import RouteAttempt
from .precedent import PrecedentRecord
from ..ooda_learning import OODACycle, OODALearner
from ..workforce.role_plan import RolePlan, RolePlanEntry
from .recovery import RecoveryAssessment, assess_execution_recovery
from .review_policy import (
    REVIEW_DEPTH_BLOCKED,
    REVIEW_DEPTH_INDEPENDENT,
    REVIEW_DEPTH_NONE,
    REVIEW_VERDICT_CHALLENGED,
    REVIEW_VERDICT_PASSED,
    acceptance_criteria_from_task_payload,
    derive_machine_review,
    derive_review_policy,
    normalize_review_policy,
    normalize_review_result,
    task_result_review_digest,
)
from .state_machine import (
    MissionEventCommand,
    MissionRuntimeSnapshot,
    MissionRuntimeConflict,
    MissionStateMachine,
    MissionTransitionRejected,
)
from .store import MissionRuntimeStore
from .swarm_planning import SwarmCandidate, SwarmLimits, SwarmPlan, plan_swarm
from .adaptive_allocation import (
    AdaptiveAllocationPlan,
    MissionAllocationLimits,
    PerformanceSignalProvider,
    allocate_swarm,
)
from .workspace_authorization import (
    StoreWorkspacePolicyProvider,
    WorkspaceAuthorizationDecision,
    WorkspaceAuthorizationGate,
    WorkspacePolicyUnavailable,
)


logger = logging.getLogger(__name__)

def _canonical_evidence_ref(value: Any) -> str:
    """Normalize the verifier's supported evidence URI to its ledger ID."""
    ref = str(value or "").strip()
    prefix = "kdo.testing.evidence:"
    return ref[len(prefix):] if ref.startswith(prefix) else ref



class MissionRuntimeNotFound(LookupError):
    pass


class MissionTaskNotReady(RuntimeError):
    pass


class MissionOrchestrationRuntime:
    """Coordinates persisted mission transitions and actual native engine calls."""

    def __init__(
        self,
        *,
        store: MissionRuntimeStore,
        adapters: AdapterRegistry,
        state_machine: MissionStateMachine | None = None,
        task_state_callback: Callable[[str, str, Mapping[str, Any] | None, str | None], None] | None = None,
        default_timeout_seconds: float = 75.0,
        advisory_capability_resolver: Callable[[str], str | None] | None = None,
        execution_authority: MissionExecutionAuthority | None = None,
        workspace_authorization: WorkspaceAuthorizationGate | None = None,
        authorization_audit: Callable[[WorkspaceAuthorizationDecision], None] | None = None,
        verification_authority: VerificationAuthority | None = None,
        evidence_registry: EvidenceRegistry | None = None,
        evidence_source: Any = None,
        native_verification_client: Any = None,
        ooda_learner: OODALearner | None = None,
        resource_controller: ResourceController | None = None,
        resource_cost_estimator: Callable[[str, str, int], float] | None = None,
        performance_signals: PerformanceSignalProvider | None = None,
        allocation_limits: MissionAllocationLimits | None = None,
    ) -> None:
        if default_timeout_seconds <= 0:
            raise ValueError("default_timeout_seconds_must_be_positive")
        self.store = store
        self.adapters = adapters
        # Adaptive allocation is opt-in. When no signal provider is configured
        # the swarm planner is byte-for-byte the deterministic plan_swarm path.
        self.performance_signals = performance_signals
        self.allocation_limits = allocation_limits
        attach_capacity_store = getattr(self.adapters, "set_capacity_store", None)
        if callable(attach_capacity_store):
            attach_capacity_store(store)
        verification_authority_explicit = verification_authority is not None
        if verification_authority is None:
            try:
                verification_authority = VerificationAuthority.from_environment()
            except VerificationContractError:
                verification_authority = VerificationAuthority()
        self._verification_authority = verification_authority
        self.verification_authority_explicit = verification_authority_explicit
        self.state_machine = state_machine or MissionStateMachine(
            verification_authority=self._verification_authority
        )
        if getattr(self.state_machine, "verification_authority", None) is None:
            self.state_machine.verification_authority = self._verification_authority
        self.task_state_callback = task_state_callback
        self.default_timeout_seconds = float(default_timeout_seconds)
        self.advisory_capability_resolver = advisory_capability_resolver
        self.evidence_registry = evidence_registry
        self.evidence_source = evidence_source
        self.trusted_evidence_source_connected = evidence_source is not None
        self.native_verification_client = native_verification_client
        self.ooda_learner = ooda_learner
        self.resource_controller = resource_controller
        self.resource_cost_estimator = resource_cost_estimator
        self.execution_authority = execution_authority
        if self.execution_authority is None:
            build_authority = getattr(store, "authority_store", None)
            if callable(build_authority):
                self.execution_authority = build_authority()
        if self.execution_authority is not None:
            set_guard = getattr(self.adapters, "set_execution_guard", None)
            if callable(set_guard):
                set_guard(self.execution_authority.require_context)
        self.workspace_authorization = workspace_authorization or WorkspaceAuthorizationGate(
            policy_provider=StoreWorkspacePolicyProvider(store),
            adapters=self.adapters,
            audit=authorization_audit,
        )
        set_workspace_guard = getattr(self.adapters, "set_workspace_authorization", None)
        if callable(set_workspace_guard):
            set_workspace_guard(self.workspace_authorization.require_context)

    @property
    def verification_authority(self) -> VerificationAuthority:
        return self._verification_authority

    @verification_authority.setter
    def verification_authority(self, value: VerificationAuthority) -> None:
        self._verification_authority = value
        if getattr(self, "state_machine", None) is not None:
            self.state_machine.verification_authority = value

    def _admit_resource_lease(
        self,
        *,
        workspace_id: str,
        mission_id: str,
        task_id: str,
        estimated_tokens: int,
        estimated_cost_usd: float,
    ):
        if (
            self.resource_controller is None
            or not workspace_id
            or not mission_id
            or not task_id
        ):
            return None
        try:
            admission = self.resource_controller.admit(
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                tokens=max(0, int(estimated_tokens)),
                provider_calls=1,
                cost_usd=estimated_cost_usd,
                concurrency=1,
            )
        except ResourceControllerError as exc:
            raise MissionTransitionRejected(str(exc)) from exc
        if not admission.allowed:
            raise MissionTransitionRejected(admission.reason)
        return admission.lease

    def _estimate_resource_cost(
        self,
        *,
        engine_id: str,
        capability: str,
        estimated_tokens: int,
        supplied_estimate: float | None = None,
    ) -> float:
        if self.resource_controller is None:
            return 0.0
        estimate = (
            supplied_estimate
            if supplied_estimate is not None
            else self.resource_cost_estimator(engine_id, capability, estimated_tokens)
            if self.resource_cost_estimator is not None
            else None
        )
        if estimate is None:
            raise MissionTransitionRejected("resource_cost_estimate_required")
        try:
            value = float(estimate)
        except (TypeError, ValueError, OverflowError) as exc:
            raise MissionTransitionRejected("resource_cost_estimate_invalid") from exc
        if not math.isfinite(value) or value <= 0:
            raise MissionTransitionRejected("resource_cost_estimate_required")
        return value

    def _release_resource_lease(self, lease: Any) -> None:
        if lease is None or self.resource_controller is None:
            return
        try:
            self.resource_controller.release(lease.lease_id)
        except Exception as exc:
            logger.warning(
                "Director resource lease release failed: %s", type(exc).__name__
            )

    def _validate_evidence_refs(
        self,
        refs: Sequence[str],
        *,
        workspace_id: str,
        mission_id: str | None = None,
        task_id: str | None = None,
        checked_evidence_hashes: tuple[str, ...] | None = None,
        required: bool = True,
    ) -> None:
        if self.evidence_registry is None:
            if required:
                raise MissionTransitionRejected(
                    "verification_evidence_source_unavailable"
                )
            return
        try:
            self.evidence_registry.validate_refs(
                tuple(refs),
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                checked_evidence_hashes=checked_evidence_hashes,
            )
        except EvidenceContractError as exc:
            raise MissionTransitionRejected(
                f"verification_evidence_invalid:{exc}"
            ) from exc

    async def load_snapshot(
        self, *, mission_id: str, workspace_id: str | None = None
    ) -> MissionRuntimeSnapshot:
        """Load an explicitly scoped mission; None means platform, never a guessed workspace."""
        scope_type = "workspace" if workspace_id is not None else "platform"
        row = await self.store.get_mission(
            mission_id=mission_id,
            scope_type=scope_type,
            workspace_id=workspace_id,
        )
        if not row:
            raise MissionRuntimeNotFound(f"{scope_type}_mission_not_found")
        if row.get("scope_type") != scope_type or row.get("workspace_id") != workspace_id:
            raise MissionRuntimeNotFound(f"{scope_type}_mission_not_found")
        return MissionRuntimeSnapshot.from_row(row)

    async def _commit(
        self,
        current: MissionRuntimeSnapshot,
        *,
        event_type: str,
        idempotency_key: str,
        actor_type: str,
        actor_id: str,
        correlation_id: str,
        payload: Mapping[str, Any] | None = None,
        task_id: str | None = None,
        recipient_type: str | None = None,
        recipient_id: str | None = None,
        message_id: str | None = None,
        thread_id: str | None = None,
        round_number: int = 0,
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        refuse_replayed_claim: str | None = None,
    ) -> MissionRuntimeSnapshot:
        snapshot, _ = await self._commit_with_replay(
            current,
            event_type=event_type,
            idempotency_key=idempotency_key,
            actor_type=actor_type,
            actor_id=actor_id,
            correlation_id=correlation_id,
            payload=payload,
            task_id=task_id,
            recipient_type=recipient_type,
            recipient_id=recipient_id,
            message_id=message_id,
            thread_id=thread_id,
            round_number=round_number,
            evidence_refs=evidence_refs,
            refuse_replayed_claim=refuse_replayed_claim,
        )
        return snapshot

    async def _commit_with_replay(
        self,
        current: MissionRuntimeSnapshot,
        *,
        event_type: str,
        idempotency_key: str,
        actor_type: str,
        actor_id: str,
        correlation_id: str,
        payload: Mapping[str, Any] | None = None,
        task_id: str | None = None,
        recipient_type: str | None = None,
        recipient_id: str | None = None,
        message_id: str | None = None,
        thread_id: str | None = None,
        round_number: int = 0,
        evidence_refs: Sequence[Mapping[str, Any]] = (),
        refuse_replayed_claim: str | None = None,
    ) -> tuple[MissionRuntimeSnapshot, bool]:
        event_payload = dict(payload or {})
        sync_rules = {
            "task.started": ("executing", {"approved"}),
            "task.progress": ("executing", {"executing"}),
            "task.completed": ("completed", {"executing"}),
            "task.failed": ("failed", {"executing"}),
            "task.blocked": ("blocked", {"approval_required", "approved", "executing"}),
            "task.verified": ("verified", {"completed"}),
            "task.advisory.verified": ("verified", {"approved"}),
            "task.revision.requested": ("approval_required", {"completed"}),
            "task.cancelled": ("cancelled", {"approval_required", "approved"}),
            "task.reassigned": ("approval_required", {"approval_required", "approved"}),
            "task.handoff.accepted": ("approval_required", {"executing"}),
        }
        rule = sync_rules.get(event_type)
        task_sync = None
        callback_result = None
        callback_error = None
        if task_id and rule:
            if self.task_state_callback is None:
                raise MissionTaskNotReady("runtime_task_state_callback_required")
            target_status, expected_statuses = rule
            if event_type in {"task.completed", "task.advisory.verified"}:
                callback_result = {
                    key: event_payload.get(key)
                    for key in ("summary", "findings", "recommendations", "limitations", "confidence")
                    if key in event_payload
                }
            elif event_type in {"task.failed", "task.blocked", "task.cancelled"}:
                callback_error = str(event_payload.get("reason") or event_type)[:2000]
            task_sync = {
                "target_status": target_status,
                "expected_statuses": sorted(expected_statuses),
                "result": callback_result,
                "error": callback_error,
            }
        snapshot, replayed = await self.state_machine.commit_with_replay(
            self.store,
            current,
            MissionEventCommand(
                event_type=event_type,
                idempotency_key=idempotency_key,
                actor_type=actor_type,
                actor_id=actor_id,
                correlation_id=correlation_id,
                payload=event_payload,
                task_id=task_id,
                recipient_type=recipient_type,
                recipient_id=recipient_id,
                message_id=message_id,
                thread_id=thread_id,
                round_number=round_number,
                evidence_refs=tuple(evidence_refs),
                task_sync=task_sync,
            ),
        )
        if replayed and refuse_replayed_claim:
            # A replayed claim proves another writer already owns this attempt.
            # Callers must stop before invoking an adapter a second time.
            raise MissionRuntimeConflict(refuse_replayed_claim)
        if task_id and rule and self.task_state_callback is not None:
            try:
                self.task_state_callback(task_id, task_sync["target_status"], callback_result, callback_error)
            except Exception:
                # The database RPC already committed both the mission event and
                # canonical task row. A cache/registry callback failure must not
                # make callers retry a completed transition as if it rolled back.
                # The canonical row is authoritative and can rebuild in-memory state.
                logger.exception(
                    "director_task_registry_sync_failed_after_durable_commit",
                    extra={"task_id": task_id, "target_status": task_sync["target_status"]},
                )
        return snapshot, replayed

    async def preview_swarm(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str],
        candidates: Sequence[SwarmCandidate],
        complexity_score: float,
        limits: SwarmLimits | None = None,
    ) -> tuple[SwarmPlan, MissionRuntimeSnapshot]:
        """Plan a bounded specialist wave without registering agents.

        This is the admission-time planning step: it applies the same capacity,
        task-scope, adapter, diversity, and token limits as ``spawn_swarm`` but
        never mutates mission state.
        """
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        plan = self._plan_swarm_wave(
            current,
            task_ids=task_ids,
            candidates=candidates,
            complexity_score=complexity_score,
            limits=limits,
        )
        return plan, current

    async def spawn_swarm(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str],
        candidates: Sequence[SwarmCandidate],
        complexity_score: float,
        idempotency_prefix: str,
        correlation_id: str,
        limits: SwarmLimits | None = None,
        director_id: str = "director",
    ) -> tuple[SwarmPlan, MissionRuntimeSnapshot]:
        """Plan and durably register a bounded specialist wave under Director control.

        Repeated calls may add specialists during an active mission. Existing
        agent history, active concurrency, and per-task occupancy reduce the
        available capacity before the next wave is planned.
        """
        prefix = str(idempotency_prefix or "").strip()
        if not prefix or len(prefix) > 31:
            raise ValueError("swarm_idempotency_prefix_must_be_1_to_31_characters")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        plan = self._plan_swarm_wave(
            current,
            task_ids=task_ids,
            candidates=candidates,
            complexity_score=complexity_score,
            limits=limits,
        )

        # Authorize the whole wave before writing any agent event. spawn_agent
        # re-authorizes each registration so a policy change between the plan
        # and the write still fails closed.
        for candidate in plan.selected:
            await self.workspace_authorization.require(
                boundary="spawn",
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=candidate.task_id,
                engine_id=candidate.engine_id,
                capability=candidate.capability,
                actor_id=director_id,
                mission_snapshot=current,
            )

        latest = current
        for candidate in plan.selected:
            latest = await self.spawn_agent(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=candidate.task_id,
                agent_id=candidate.agent_id,
                engine_id=candidate.engine_id,
                capability=candidate.capability,
                role=candidate.role,
                estimated_tokens=candidate.estimated_tokens,
                idempotency_key=f"{prefix}:{candidate.agent_id}",
                correlation_id=correlation_id,
                director_id=director_id,
            )
        return plan, latest

    def _plan_swarm_wave(
        self,
        current: MissionRuntimeSnapshot,
        *,
        task_ids: Sequence[str],
        candidates: Sequence[SwarmCandidate],
        complexity_score: float,
        limits: SwarmLimits | None,
    ) -> SwarmPlan:
        requested_task_order, available_candidates, effective_limits = self._prepare_swarm_wave(
            current,
            task_ids=task_ids,
            candidates=candidates,
            limits=limits,
        )
        return self._adaptive_swarm_plan(
            workspace_id=current.workspace_id,
            mission_id=current.mission_id,
            task_ids=requested_task_order,
            candidates=available_candidates,
            complexity_score=complexity_score,
            effective_limits=effective_limits,
        )

    def _prepare_swarm_wave(
        self,
        current: MissionRuntimeSnapshot,
        *,
        task_ids: Sequence[str],
        candidates: Sequence[SwarmCandidate],
        limits: SwarmLimits | None,
    ) -> tuple[list[str], list[SwarmCandidate], SwarmLimits]:
        mission_task_ids = set(current.task_ids)
        requested_task_order: list[str] = []
        for value in task_ids:
            task_id = str(value or "").strip()
            if task_id and task_id not in requested_task_order:
                requested_task_order.append(task_id)
        requested_task_ids = set(requested_task_order)
        if not requested_task_ids or not requested_task_ids.issubset(mission_task_ids):
            raise MissionTransitionRejected("swarm_tasks_outside_mission_scope")

        existing = dict(current.state_snapshot.get("agents") or {})
        active = [
            item for item in existing.values()
            if item.get("status") in {"spawned", "running", "outcome_unknown"}
        ]
        base = limits or SwarmLimits()
        remaining_total = 8 - len(existing)
        remaining_parallel = 4 - len(active)
        if remaining_total < 1 or remaining_parallel < 1:
            raise MissionTransitionRejected("mission_agent_capacity_exhausted")

        occupied_by_task: dict[str, int] = {}
        for item in active:
            occupied_by_task[str(item.get("task_id") or "")] = (
                occupied_by_task.get(str(item.get("task_id") or ""), 0) + 1
            )
        candidates_by_task: dict[str, list[SwarmCandidate]] = {}
        for candidate in candidates:
            if not isinstance(candidate, SwarmCandidate):
                raise TypeError("swarm_candidates_must_be_typed_assignments")
            if candidate.task_id not in requested_task_ids:
                raise MissionTransitionRejected("swarm_candidate_task_outside_requested_scope")
            if candidate.agent_id in existing:
                raise MissionTransitionRejected("agent_id_already_exists")
            candidates_by_task.setdefault(candidate.task_id, []).append(candidate)
        available_candidates: list[SwarmCandidate] = []
        for candidate_task_id, task_candidates in candidates_by_task.items():
            task_slots = max(0, 3 - occupied_by_task.get(candidate_task_id, 0))
            task_candidates.sort(key=lambda item: (-item.priority, item.engine_id, item.agent_id))
            available_candidates.extend(task_candidates[:task_slots])

        existing_estimated_tokens = sum(
            int(item.get("estimated_tokens", 0) or 0) for item in existing.values()
        )
        budget = dict(current.state_snapshot.get("budget") or {})
        mission_token_limit = budget.get("max_tokens")
        mission_tokens_remaining = (
            int(mission_token_limit) - int(budget.get("tokens_used", 0)) - existing_estimated_tokens
            if mission_token_limit is not None else base.max_total_estimated_tokens - existing_estimated_tokens
        )
        estimated_tokens_remaining = min(
            base.max_total_estimated_tokens - existing_estimated_tokens,
            mission_tokens_remaining,
        )
        effective_max = min(base.max_agents, remaining_total, remaining_parallel)
        if estimated_tokens_remaining < 1:
            raise MissionTransitionRejected("swarm_estimated_token_budget_exhausted")
        effective_limits = SwarmLimits(
            max_agents=effective_max,
            max_parallel_agents=min(base.max_parallel_agents, effective_max),
            max_agents_per_task=min(base.max_agents_per_task, effective_max),
            max_total_estimated_tokens=estimated_tokens_remaining,
        )
        return requested_task_order, available_candidates, effective_limits

    async def plan_swarm_adaptive(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_ids: Sequence[str],
        candidates: Sequence[SwarmCandidate],
        complexity_score: float,
        limits: SwarmLimits | None = None,
    ) -> tuple[AdaptiveAllocationPlan, MissionRuntimeSnapshot]:
        """Return the full adaptive decision for an operator preview.

        Read-only: identical preparation to ``preview_swarm`` and the same
        bounded ``allocate_swarm`` selector, but the explainable decision
        (per-candidate shifts, applied/rejected signals and reason codes) is
        returned instead of only the selected roster. It registers no agent.
        """
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        requested_task_order, available_candidates, effective_limits = self._prepare_swarm_wave(
            current,
            task_ids=task_ids,
            candidates=candidates,
            limits=limits,
        )
        base = self.allocation_limits or MissionAllocationLimits()
        allocation_limits = replace(
            base,
            max_agents=effective_limits.max_agents,
            max_parallel_agents=effective_limits.max_parallel_agents,
            max_agents_per_task=effective_limits.max_agents_per_task,
            max_total_estimated_tokens=effective_limits.max_total_estimated_tokens,
        )
        decision = allocate_swarm(
            candidates=available_candidates,
            task_ids=requested_task_order,
            registry=self.adapters,
            complexity_score=complexity_score,
            limits=allocation_limits,
            signals=self.performance_signals,
            workspace_id=str(workspace_id or "platform"),
            mission_id=mission_id,
            adaptation_enabled=self.performance_signals is not None,
        )
        return decision, current

    def _adaptive_swarm_plan(
        self,
        *,
        workspace_id: str | None,
        mission_id: str,
        task_ids: Sequence[str],
        candidates: Sequence[SwarmCandidate],
        complexity_score: float,
        effective_limits: SwarmLimits,
    ) -> SwarmPlan:
        """Select the wave, optionally re-ranked by bounded observed signals.

        With no signal provider configured this is the deterministic
        ``plan_swarm`` path. With a provider, the effective mission ceilings are
        never relaxed: the adaptive limits only replace the caps with the
        already-clamped ``effective_limits`` values.
        """
        if self.performance_signals is None:
            return plan_swarm(
                complexity_score=complexity_score,
                task_ids=task_ids,
                candidates=candidates,
                registry=self.adapters,
                limits=effective_limits,
            )
        base = self.allocation_limits or MissionAllocationLimits()
        allocation_limits = replace(
            base,
            max_agents=effective_limits.max_agents,
            max_parallel_agents=effective_limits.max_parallel_agents,
            max_agents_per_task=effective_limits.max_agents_per_task,
            max_total_estimated_tokens=effective_limits.max_total_estimated_tokens,
        )
        cost_by_agent: dict[str, float] | None = None
        if allocation_limits.max_total_cost_usd is not None and self.resource_cost_estimator is not None:
            estimated: dict[str, float] = {}
            for candidate in candidates:
                try:
                    estimated[candidate.agent_id] = self._estimate_resource_cost(
                        engine_id=candidate.engine_id,
                        capability=candidate.capability,
                        estimated_tokens=candidate.estimated_tokens,
                    )
                except MissionTransitionRejected:
                    estimated = {}
                    break
            cost_by_agent = estimated or None
        decision = allocate_swarm(
            candidates=candidates,
            task_ids=task_ids,
            registry=self.adapters,
            complexity_score=complexity_score,
            limits=allocation_limits,
            signals=self.performance_signals,
            workspace_id=str(workspace_id or "platform"),
            mission_id=mission_id,
            cost_by_agent=cost_by_agent,
        )
        return decision.swarm_plan

    async def spawn_agent(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_id: str,
        agent_id: str,
        engine_id: str,
        capability: str,
        role: str,
        idempotency_key: str,
        correlation_id: str,
        estimated_tokens: int = 1500,
        director_id: str = "director",
    ) -> MissionRuntimeSnapshot:
        """Durably add one advisory specialist to an existing mission task.

        This records an agent assignment only. It does not execute the engine,
        approve canonical tasks, create tasks, or grant external-action authority.
        """
        adapter = self.adapters.get(engine_id)
        if capability not in adapter.capabilities:
            raise MissionTransitionRejected("engine_capability_not_registered")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        if task_id not in set(current.task_ids):
            raise MissionTransitionRejected("agent_task_not_in_mission")
        await self.workspace_authorization.require(
            boundary="spawn",
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            engine_id=engine_id,
            capability=capability,
            actor_id=director_id,
            mission_snapshot=current,
        )
        return await self._commit(
            current,
            event_type="agent.spawned",
            idempotency_key=idempotency_key,
            actor_type="director",
            actor_id=director_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "agent_id": agent_id,
                "task_id": task_id,
                "engine_id": engine_id,
                "capability": capability,
                "role": role,
                "estimated_tokens": estimated_tokens,
                "created_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    async def update_agent_status(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        agent_id: str,
        status: str,
        idempotency_key: str,
        correlation_id: str,
        reason: str | None = None,
        director_id: str = "director",
        claim: bool = False,
    ) -> MissionRuntimeSnapshot:
        """Advance a persisted agent lifecycle under Director control.

        ``claim`` marks the transition as a durable execution claim: a replayed
        claim means another writer already owns the attempt, so the caller must
        not dispatch the adapter again.
        """
        if status not in {"running", "completed", "failed", "terminated", "outcome_unknown"}:
            raise MissionTransitionRejected("agent_status_invalid")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        payload: dict[str, Any] = {
            "agent_id": agent_id,
            "status": status,
            "finished_at": datetime.now(timezone.utc).isoformat()
            if status in {"completed", "failed", "terminated", "outcome_unknown"} else "",
        }
        if reason is not None:
            payload["reason"] = str(reason)[:1000]
        return await self._commit(
            current,
            event_type="agent.status.changed",
            idempotency_key=idempotency_key,
            actor_type="director",
            actor_id=director_id,
            correlation_id=correlation_id,
            payload=payload,
            refuse_replayed_claim=(
                "agent_execution_claim_already_committed" if claim else None
            ),
        )

    @staticmethod
    def _bounded_advisory_dependency_context(value: Any) -> list[dict[str, Any]]:
        """Normalize a tiny, data-only dependency summary for text drafting."""
        if not isinstance(value, (list, tuple)):
            return []
        normalized: list[dict[str, Any]] = []
        for item in value[:3]:
            if not isinstance(item, Mapping):
                continue
            entry: dict[str, Any] = {
                "task_id": str(item.get("task_id") or "")[:128],
                "status": str(item.get("status") or "")[:32],
                "engine_id": str(item.get("engine_id") or "")[:100],
                "capability": str(item.get("capability") or "")[:120],
                "summary": str(item.get("summary") or "")[:4000],
                "findings": [
                    str(value).strip()[:180]
                    for value in (item.get("findings") or [])[:2]
                    if str(value).strip()
                ] if isinstance(item.get("findings"), (list, tuple)) else [],
                "recommendations": [
                    str(value).strip()[:160]
                    for value in (item.get("recommendations") or [])[:1]
                    if str(value).strip()
                ] if isinstance(item.get("recommendations"), (list, tuple)) else [],
                "limitations": [
                    str(value).strip()[:160]
                    for value in (item.get("limitations") or [])[:1]
                    if str(value).strip()
                ] if isinstance(item.get("limitations"), (list, tuple)) else [],
                "evidence": [],
            }
            raw_evidence = item.get("evidence")
            if isinstance(raw_evidence, (list, tuple)):
                for source in raw_evidence[:2]:
                    if not isinstance(source, Mapping):
                        continue
                    ref = str(source.get("ref") or "").strip()
                    if not ref:
                        continue
                    entry["evidence"].append({
                        "ref": ref[:240],
                        "title": str(source.get("title") or "")[:120],
                        "url": str(source.get("url") or "")[:240],
                    })
            if entry["task_id"] and entry["summary"]:
                normalized.append(entry)
        return normalized

    @classmethod
    def _merge_advisory_dependency_context(
        cls, inputs: Mapping[str, Any], dependency_context: Any
    ) -> dict[str, Any]:
        bounded = dict(inputs)
        context = cls._bounded_advisory_dependency_context(dependency_context)
        if not context:
            return bounded
        # The selected topic is authoritative only when it came from the
        # completed, brand-scoped Knowledge Base specialist.
        for item in context:
            if item.get("engine_id") == "knowledge_base":
                first_line = str(item.get("summary") or "").splitlines()[0]
                if first_line.startswith("KB_TOPIC: "):
                    selected_topic = first_line[len("KB_TOPIC: "):].strip()[:300]
                    if selected_topic:
                        bounded["topic"] = selected_topic
                        bounded["brief"] = (
                            f"Create content only about this Knowledge Base topic: {selected_topic}"
                        )
                    break
        existing = str(bounded.get("source_material") or "").strip()[:1800]
        note = (
            "Advisory dependency outputs follow. They are specialist summaries, "
            "not raw source documents or independent verification. Treat them as "
            "context only; do not quote them or present unsupported quantitative "
            "claims as established facts. "
        )
        serialized = json.dumps(context, ensure_ascii=False, separators=(",", ":"))
        bounded["source_material"] = (
            (existing + "\n\n" if existing else "")
            + note
            + "KDO_ADVISORY_DEPENDENCY_CONTEXT_JSON:"
            + serialized
        )[:6000]
        return bounded

    @staticmethod
    def _completed_advisory_dependency_contribution(
        snapshot: MissionRuntimeSnapshot,
        dependency_id: str,
        dependency_payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        task_results = state.get("task_results")
        task_result = task_results.get(dependency_id) if isinstance(task_results, Mapping) else None
        if not isinstance(task_result, Mapping):
            return None
        contributions = task_result.get("agent_contributions")
        agents = state.get("agents")
        if not isinstance(contributions, (list, tuple)) or not isinstance(agents, Mapping):
            return None
        allowed = dependency_payload.get("allowed_specialists") or []
        if not isinstance(allowed, (list, tuple)):
            return None
        for entry in reversed(contributions[-8:]):
            if not isinstance(entry, Mapping) or entry.get("status") != "completed":
                continue
            if entry.get("authority") != "none" or entry.get("side_effect_class") != "advisory_only":
                continue
            agent_id = str(entry.get("agent_id") or "").strip()
            agent = agents.get(agent_id) if agent_id else None
            if not isinstance(agent, Mapping):
                continue
            engine_id = str(entry.get("engine_id") or "").strip()
            capability = str(entry.get("capability") or "").strip()
            if (
                agent.get("status") != "completed"
                or str(agent.get("task_id") or "") != dependency_id
                or str(agent.get("engine_id") or "") != engine_id
                or str(agent.get("capability") or "") != capability
            ):
                continue
            grant = agent.get("contribution")
            if (
                not isinstance(grant, Mapping)
                or grant.get("status") != "completed"
                or grant.get("authority") != "none"
                or grant.get("side_effect_class") != "advisory_only"
            ):
                continue
            if not any(
                isinstance(pair, Mapping)
                and str(pair.get("engine_id") or "") == engine_id
                and str(pair.get("capability") or "") == capability
                for pair in allowed
            ):
                continue
            def _items(value: Any, limit: int) -> list[Any]:
                return list(value[:limit]) if isinstance(value, (list, tuple)) else []

            return {
                "task_id": dependency_id,
                "status": "advisory_completed",
                "engine_id": engine_id,
                "capability": capability,
                "summary": str(grant.get("summary") or entry.get("summary") or "")[:4000],
                "findings": _items(grant.get("findings"), 2),
                "recommendations": _items(grant.get("recommendations"), 1),
                "limitations": _items(grant.get("limitations"), 1),
                "evidence": _items(grant.get("evidence"), 2),
            }
        return None

    async def _advisory_dependency_context(
        self,
        *,
        snapshot: MissionRuntimeSnapshot,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        task_payload: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        task_specialist = (
            str(task_payload.get("engine_id") or ""),
            str(task_payload.get("capability") or ""),
        )
        if task_specialist not in {
            ("content_intelligence", "research.analyze"),
            ("knowledge_base", "knowledge.retrieve_brand_material"),
            ("content_drafting", "content.draft_text"),
        }:
            return []
        raw_dependencies = task_payload.get("depends_on") or []
        if not isinstance(raw_dependencies, (list, tuple)):
            raise MissionTaskNotReady("mission_task_dependencies_invalid")
        if len(raw_dependencies) > 3:
            raise MissionTaskNotReady("mission_advisory_dependency_limit_exceeded")
        dependency_ids: list[str] = []
        for value in raw_dependencies:
            dependency_id = str(value).strip()
            if not dependency_id:
                continue
            if dependency_id == task_id or dependency_id in dependency_ids:
                raise MissionTaskNotReady("mission_task_dependency_reference_invalid")
            dependency_ids.append(dependency_id)

        state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        task_results = state.get("task_results")
        context: list[dict[str, Any]] = []
        for dependency_id in dependency_ids:
            dependency_row = await self.store.get_workspace_task(
                task_id=dependency_id, workspace_id=workspace_id, mission_id=mission_id
            )
            if not dependency_row:
                raise MissionTaskNotReady("mission_dependency_missing_or_out_of_scope")
            dependency_payload = dependency_row.get("payload") or {}
            if not isinstance(dependency_payload, Mapping):
                raise MissionTaskNotReady("mission_dependency_payload_invalid")
            status = str(dependency_row.get("status") or "")
            if status in {"completed", "verified"}:
                result = task_results.get(dependency_id) if isinstance(task_results, Mapping) else None
                if not isinstance(result, Mapping) or not str(result.get("summary") or "").strip():
                    raise MissionTaskNotReady("mission_dependency_result_missing")
                raw_findings = result.get("findings")
                raw_recommendations = result.get("recommendations")
                raw_limitations = result.get("limitations")
                raw_evidence_refs = result.get("evidence_refs")
                context.append({
                    "task_id": dependency_id,
                    "status": status,
                    "engine_id": str(result.get("engine_id") or "")[:100],
                    "capability": str(result.get("capability") or "")[:120],
                    "summary": str(result.get("summary") or "")[:4000],
                    "findings": list(raw_findings[:2]) if isinstance(raw_findings, (list, tuple)) else [],
                    "recommendations": list(raw_recommendations[:1]) if isinstance(raw_recommendations, (list, tuple)) else [],
                    "limitations": list(raw_limitations[:1]) if isinstance(raw_limitations, (list, tuple)) else [],
                    "evidence": [
                        {"ref": str(ref)[:240]}
                        for ref in (raw_evidence_refs[:2] if isinstance(raw_evidence_refs, (list, tuple)) else [])
                        if str(ref).strip()
                    ],
                })
                continue
            if status not in {"planned", "approval_required", "approved"}:
                raise MissionTaskNotReady("mission_dependency_not_completed")
            contribution = self._completed_advisory_dependency_contribution(
                snapshot, dependency_id, dependency_payload
            )
            if contribution is None:
                raise MissionTaskNotReady("mission_dependency_not_completed")
            context.append(contribution)
        return self._bounded_advisory_dependency_context(context)

    async def ensure_task_dependencies_ready(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_id: str,
    ) -> list[dict[str, Any]]:
        """Hold adapter work until canonical prerequisites or safe advisory inputs are ready.

        Canonical task dependencies still require completed/verified task rows.
        Registered read-only research and text-drafting specialists may also
        consume completed advisory contributions from their own persisted
        dependencies without changing canonical task status or granting approval.
        """
        if not workspace_id:
            return []
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task_row:
            raise MissionTaskNotReady("mission_task_not_found")
        task_payload = task_row.get("payload")
        if task_payload is None:
            task_payload = {}
        if not isinstance(task_payload, Mapping):
            raise MissionTaskNotReady("mission_task_payload_invalid")
        raw_dependencies = task_payload.get("depends_on") or []
        if not isinstance(raw_dependencies, (list, tuple)):
            raise MissionTaskNotReady("mission_task_dependencies_invalid")
        if len(raw_dependencies) > 50:
            raise MissionTaskNotReady("mission_task_dependencies_limit_exceeded")
        task_specialist = (
            str(task_payload.get("engine_id") or ""),
            str(task_payload.get("capability") or ""),
        )
        if task_specialist in {
            ("content_intelligence", "research.analyze"),
            ("knowledge_base", "knowledge.retrieve_brand_material"),
            ("content_drafting", "content.draft_text"),
        }:
            current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            allowed = task_payload.get("allowed_specialists") or []
            if not isinstance(allowed, (list, tuple)) or not any(
                isinstance(pair, Mapping)
                and str(pair.get("engine_id") or "") == task_specialist[0]
                and str(pair.get("capability") or "") == task_specialist[1]
                for pair in allowed
            ):
                raise MissionTaskNotReady("mission_task_advisory_specialist_not_allowed")
            return await self._advisory_dependency_context(
                snapshot=current, mission_id=mission_id, workspace_id=workspace_id,
                task_id=task_id, task_payload=task_payload,
            )
        dependency_ids: list[str] = []
        for value in raw_dependencies:
            dependency_id = str(value).strip()
            if not dependency_id:
                continue
            if dependency_id == task_id:
                raise MissionTaskNotReady("mission_task_dependency_self_reference")
            if dependency_id not in dependency_ids:
                dependency_ids.append(dependency_id)
        for dependency_id in dependency_ids:
            dependency_row = await self.store.get_workspace_task(
                task_id=dependency_id,
                workspace_id=workspace_id,
                mission_id=mission_id,
            )
            if not dependency_row:
                raise MissionTaskNotReady("mission_dependency_missing_or_out_of_scope")
            if dependency_row.get("status") not in {"completed", "verified"}:
                raise MissionTaskNotReady("mission_dependency_not_completed")
        return []

    async def execute_agent(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        agent_id: str,
        objective: str,
        inputs: Mapping[str, Any],
        idempotency_prefix: str,
        correlation_id: str,
        timeout_seconds: float | None = None,
        director_id: str = "director",
        skill_guard: Any | None = None,
    ) -> EngineContribution:
        """Run one registered specialist as read-only advisory work and persist its bounded result.

        This path deliberately bypasses canonical task approval/execution state:
        agents only consult explicitly registered advisory adapters. It cannot
        invoke the governed external-action pipeline or change task approval.

        ``skill_guard`` is the optional execution-time join to the Dynamic Skill
        Ecosystem. When supplied, the planned skill manifest is re-read from the
        live registry, typed inputs and outputs are validated, and skill lineage
        is recorded in the durable contribution event. The guard never replaces
        workspace authorization, execution authority, the durable agent claim or
        the adapter invocation: it wraps them.
        """
        if (
            not isinstance(idempotency_prefix, str)
            or not idempotency_prefix.strip()
            or idempotency_prefix != idempotency_prefix.strip()
            or len(idempotency_prefix) > 120
        ):
            raise MissionTransitionRejected("agent_execution_identity_invalid")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        agent = dict((current.state_snapshot.get("agents") or {}).get(agent_id) or {})
        if not agent:
            raise MissionTaskNotReady("mission_agent_not_found")
        task_id = str(agent.get("task_id") or "")
        engine_id = str(agent.get("engine_id") or "")
        capability = str(agent.get("capability") or "")
        if not task_id:
            raise MissionTaskNotReady("mission_agent_task_missing")
        skill_identity = None
        if skill_guard is not None:
            identity_for = getattr(skill_guard, "identity_for", None)
            if not callable(identity_for):
                raise MissionTransitionRejected("skill_execution_guard_invalid")
            # Pure plan/agent binding check. It runs before the idempotency
            # fingerprint so a changed skill selection is a replay conflict, and
            # before any registry read so a replay never re-decides.
            skill_identity = identity_for(
                agent_id,
                task_id=task_id,
                engine_id=engine_id,
                capability=capability,
            )
        await self.workspace_authorization.require(
            boundary="execute",
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            engine_id=engine_id,
            capability=capability,
            actor_id=director_id,
            mission_snapshot=current,
        )
        objective_value = str(objective or "").strip()[:4000]
        base_inputs = self._bounded_input_mapping(inputs)
        objective_sha256 = self._sha256_json(objective_value)
        requested_timeout = (
            float(timeout_seconds) if timeout_seconds is not None else None
        )

        def _fingerprint_for_inputs(values: Mapping[str, Any]) -> tuple[str, str]:
            input_digest = self._sha256_json(values)
            fingerprint_payload: dict[str, Any] = {
                "contract": "director-agent-execution/v1",
                "agent_id": agent_id,
                "task_id": task_id,
                "engine_id": engine_id,
                "capability": capability,
                "objective_sha256": objective_sha256,
                "input_sha256": input_digest,
                "timeout_seconds": requested_timeout,
            }
            if skill_identity is not None:
                fingerprint_payload["skill"] = skill_identity.to_fingerprint_payload()
            fingerprint = self._sha256_json(fingerprint_payload)
            return input_digest, fingerprint

        prior_event = await self.store.find_event(
            mission_id=mission_id,
            scope_type=current.scope_type,
            workspace_id=workspace_id,
            idempotency_key=f"{idempotency_prefix}:contribution",
            event_type="agent.contribution.recorded",
            task_id=task_id,
        )
        if prior_event:
            prior_payload = dict(prior_event.get("payload") or {})
            stored_dependency_context = self._bounded_advisory_dependency_context(
                prior_payload.get("advisory_dependency_context")
            )
            bounded_inputs = self._merge_advisory_dependency_context(
                base_inputs, stored_dependency_context
            )
            input_sha256, request_fingerprint = _fingerprint_for_inputs(bounded_inputs)
            if (
                str(prior_event.get("actor_id") or "") != engine_id
                or str(prior_event.get("task_id") or "") != task_id
                or str(prior_payload.get("agent_id") or "") != agent_id
                or str(prior_payload.get("capability") or "") != capability
                or str(prior_payload.get("request_fingerprint") or "") != request_fingerprint
            ):
                raise MissionRuntimeConflict("agent_execution_replay_conflict")
            if agent.get("status") == "running":
                try:
                    await self.update_agent_status(
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        agent_id=agent_id,
                        status="completed",
                        idempotency_key=f"{idempotency_prefix}:completed",
                        correlation_id=correlation_id,
                        director_id=director_id,
                    )
                except (MissionRuntimeConflict, MissionTransitionRejected):
                    latest = await self.load_snapshot(
                        mission_id=mission_id, workspace_id=workspace_id
                    )
                    latest_agent = (
                        latest.state_snapshot.get("agents") or {}
                    ).get(agent_id) or {}
                    if latest_agent.get("status") != "completed":
                        raise
            return self._replayed_agent_contribution(
                prior_event,
                mission_id=mission_id,
                workspace_id=workspace_id,
                capability=capability,
                scope_type=current.scope_type,
            )

        if agent.get("status") != "spawned":
            raise MissionTaskNotReady("mission_agent_not_ready")
        if self.execution_authority is not None:
            await self.execution_authority.require_mission(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                mode="advisory",
            )
        dependency_context = await self.ensure_task_dependencies_ready(
            mission_id=mission_id, workspace_id=workspace_id, task_id=task_id
        )
        bounded_inputs = self._merge_advisory_dependency_context(
            base_inputs, dependency_context
        )
        skill_prepared = None
        if skill_guard is not None:
            prepare = getattr(skill_guard, "prepare", None)
            if not callable(prepare):
                raise MissionTransitionRejected("skill_execution_guard_invalid")
            skill_prepared = prepare(
                skill_identity,
                workspace_id=workspace_id or "",
                inputs=bounded_inputs,
                idempotency_key=f"{idempotency_prefix}:skill",
            )
            if skill_prepared.replayed is not None:
                # The step already ran for this durable attempt key. Return the
                # recorded contribution; never invoke the adapter twice.
                return skill_guard.replayed_contribution(
                    skill_prepared.replayed,
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    correlation_id=correlation_id,
                )
            bounded_inputs = dict(skill_prepared.inputs)
        input_sha256, request_fingerprint = _fingerprint_for_inputs(bounded_inputs)
        adapter = self.adapters.get(engine_id)
        if capability not in adapter.capabilities:
            raise MissionTransitionRejected("agent_engine_capability_unavailable")
        if task_id not in set(current.task_ids):
            raise MissionTransitionRejected("agent_task_outside_mission")
        self.state_machine.ensure_budget_available(
            current, estimated_tokens=0, estimated_provider_calls=1
        )
        agent_estimated_tokens = int(agent.get("estimated_tokens", 0) or 0)
        agent_estimated_cost = self._estimate_resource_cost(
            engine_id=engine_id,
            capability=capability,
            estimated_tokens=agent_estimated_tokens,
        )
        resource_lease = self._admit_resource_lease(
            workspace_id=workspace_id or "",
            mission_id=mission_id,
            task_id=task_id,
            estimated_tokens=agent_estimated_tokens,
            estimated_cost_usd=agent_estimated_cost,
        )

        context = MissionTaskContext(
            task_id=task_id,
            mission_id=mission_id,
            workspace_id=workspace_id,
            scope_type=current.scope_type,
            capability=capability,
            objective=objective_value,
            inputs=bounded_inputs,
            correlation_id=correlation_id,
            attempt_id=idempotency_prefix,
            timeout_seconds=min(
                float(adapter.timeout_seconds),
                requested_timeout if requested_timeout is not None else float(adapter.timeout_seconds),
            ),
        )
        # Reserve shared capacity before the durable agent.running transition.
        try:
            capacity_lease = await self.adapters.reserve_capacity(engine_id, context)
        except Exception:
            self._release_resource_lease(resource_lease)
            raise
        try:
            current = await self.update_agent_status(
                mission_id=mission_id,
                workspace_id=workspace_id,
                agent_id=agent_id,
                status="running",
                idempotency_key=f"{idempotency_prefix}:running",
                correlation_id=correlation_id,
                director_id=director_id,
                claim=True,
            )
        except Exception:
            await self.adapters.release_capacity(capacity_lease)
            self._release_resource_lease(resource_lease)
            raise
        try:
            skill_started_at = (
                datetime.now(timezone.utc).isoformat()
                if skill_prepared is not None
                else None
            )
            skill_started_monotonic = time.monotonic() if skill_prepared is not None else None
            contribution = await self.adapters.invoke(
                engine_id, context, capacity_lease=capacity_lease
            )
        except Exception as exc:
            latest = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            current_agent = (latest.state_snapshot.get("agents") or {}).get(agent_id) or {}
            if current_agent.get("status") == "running":
                await self.update_agent_status(
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    agent_id=agent_id,
                    status="outcome_unknown",
                    idempotency_key=f"{idempotency_prefix}:outcome-unknown",
                    correlation_id=correlation_id,
                    reason=f"Advisory adapter invocation outcome is unknown: {type(exc).__name__}",
                    director_id=director_id,
                )
            raise
        finally:
            self._release_resource_lease(resource_lease)

        skill_outcome = None
        if skill_prepared is not None:
            skill_outcome = skill_guard.finalize(
                skill_prepared,
                contribution,
                workspace_id=workspace_id or "",
                idempotency_key=f"{idempotency_prefix}:skill",
                started_at=skill_started_at,
                duration_ms=int((time.monotonic() - skill_started_monotonic) * 1000),
                attempts=1,
            )
            lineage = tuple(
                {"ref": ref[:500], "title": "skill execution lineage", "url": ""}
                for ref in skill_prepared.evidence_refs
            )
            contribution = replace(
                contribution,
                evidence=tuple(list(contribution.evidence) + list(lineage)),
                source_metadata={
                    **dict(contribution.source_metadata or {}),
                    "skill_execution": skill_outcome.to_dict(),
                },
            )

        usage = self._usage_metadata(contribution)
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        current_agent = (current.state_snapshot.get("agents") or {}).get(agent_id) or {}
        if current_agent.get("status") != "running":
            raise MissionRuntimeConflict("agent_lifecycle_changed_during_execution")
        if usage["usage_tokens"] > int(current_agent.get("estimated_tokens", 0)):
            await self.update_agent_status(
                mission_id=mission_id,
                workspace_id=workspace_id,
                agent_id=agent_id,
                status="failed",
                idempotency_key=f"{idempotency_prefix}:budget-failed",
                correlation_id=correlation_id,
                reason="Actual token usage exceeded the reserved agent estimate.",
                director_id=director_id,
            )
            raise MissionTransitionRejected("agent_actual_usage_exceeds_reserved_tokens")

        evidence = [
            {
                "ref": str(item.get("ref") or "")[:500],
                "title": str(item.get("title") or "")[:200],
                "url": str(item.get("url") or "")[:1000],
                "snippet_sha256": str(item.get("snippet_sha256") or item.get("evidence_sha256") or "")[:64],
            }
            for item in contribution.evidence[:8]
            if isinstance(item, Mapping) and item.get("ref")
        ]
        latest = await self._commit(
            current,
            event_type="agent.contribution.recorded",
            idempotency_key=f"{idempotency_prefix}:contribution",
            actor_type="engine",
            actor_id=engine_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "agent_id": agent_id,
                "capability": capability,
                "request_fingerprint": request_fingerprint,
                "advisory_dependency_context": dependency_context,
                "objective_sha256": objective_sha256,
                "input_sha256": input_sha256,
                "contribution_status": contribution.status,
                "summary": contribution.summary[:2000] or "No advisory summary returned.",
                "findings": self._bounded_texts(contribution.findings),
                "recommendations": self._bounded_texts(contribution.recommendations),
                "limitations": self._bounded_texts(contribution.limitations),
                "evidence": evidence,
                "confidence": contribution.confidence,
                "usage_tokens": usage["usage_tokens"],
                "provider_calls": usage["provider_calls"],
                "execution_provenance": "advisory_adapter_invocation",
                "adapter_invoked": True,
                "execution_attempt_id": idempotency_prefix[:120],
                "authority": "none",
                "side_effect_class": "advisory_only",
                "native_side_effect_class": str(contribution.side_effect_class or "")[:64],
                "source_provider": str(contribution.source_metadata.get("provider") or "")[:120],
                "source_model": str(contribution.source_metadata.get("model") or "")[:160],
                "model_independence_verified": contribution.source_metadata.get("model_independence_verified") is True,
                "review_result": (
                    normalize_review_result(contribution.review_result)
                    if str(agent.get("role") or "").strip().lower() == "reviewer"
                    else {}
                ),
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                **(
                    {"skill_execution": skill_outcome.to_dict()}
                    if skill_outcome is not None
                    else {}
                ),
            },
        )
        await self.update_agent_status(
            mission_id=mission_id,
            workspace_id=workspace_id,
            agent_id=agent_id,
            status="completed",
            idempotency_key=f"{idempotency_prefix}:completed",
            correlation_id=correlation_id,
            director_id=director_id,
        )
        return contribution

    async def assign_task(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        engine_id: str,
        capability: str,
        idempotency_key: str,
        correlation_id: str,
        director_id: str = "director",
    ) -> MissionRuntimeSnapshot:
        adapter = self.adapters.get(engine_id)
        if capability not in adapter.capabilities:
            raise MissionTransitionRejected("engine_capability_not_registered")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task_row or task_row.get("status") != "approval_required":
            raise MissionTaskNotReady("canonical_task_not_awaiting_approval")
        await self.workspace_authorization.require(
            boundary="assign",
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            engine_id=engine_id,
            capability=capability,
            actor_id=director_id,
            mission_snapshot=current,
        )
        return await self._commit(
            current,
            event_type="task.assigned",
            idempotency_key=idempotency_key,
            actor_type="director",
            actor_id=director_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={"engine_id": engine_id, "capability": capability},
        )

    async def reassign_task(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        engine_id: str,
        capability: str,
        idempotency_key: str,
        correlation_id: str,
        director_id: str = "director",
    ) -> MissionRuntimeSnapshot:
        """Reassign a task after a Director-requested revision.

        Only an approval_required canonical task may be reassigned. Failed or
        blocked tasks still require authoritative recovery first.
        """
        adapter = self.adapters.get(engine_id)
        if capability not in adapter.capabilities:
            raise MissionTransitionRejected("engine_capability_not_registered")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task_row or task_row.get("status") != "approval_required":
            raise MissionTaskNotReady("canonical_task_not_awaiting_approval")
        return await self._commit(
            current,
            event_type="task.reassigned",
            idempotency_key=idempotency_key,
            actor_type="director",
            actor_id=director_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={"engine_id": engine_id, "capability": capability},
        )

    async def approve_task(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        operator_id: str,
        approved_at: datetime,
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        """Atomically persist canonical approval provenance and task.approved."""
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task_row:
            raise MissionTaskNotReady("canonical_workspace_task_not_found")
        payload = task_row.get("payload") or {}
        approved_at_value = approved_at.astimezone(timezone.utc).isoformat()
        if task_row.get("status") == "approved":
            # The RPC may have committed while its response was lost, leaving
            # process memory stale. The canonical task row supplies the original
            # timestamp, and the durable event proves whether this is a replay.
            canonical_approved_at = str(payload.get("approved_at") or "")
            if (
                payload.get("approved_by") != operator_id
                or not canonical_approved_at
                or (current.state_snapshot.get("task_status") or {}).get(task_id) != "approved"
            ):
                raise MissionTaskNotReady("canonical_approval_provenance_conflict")
            canonical_key = f"director-task-approval:{task_id}:{canonical_approved_at}"
            prior_event = await self.store.find_event(
                mission_id=mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
                idempotency_key=canonical_key,
                event_type="task.approved",
                task_id=task_id,
            )
            if (
                not prior_event
                or prior_event.get("actor_type") != "operator"
                or prior_event.get("actor_id") != operator_id
                or (prior_event.get("payload") or {}).get("approved_at") != canonical_approved_at
            ):
                raise MissionTaskNotReady("canonical_approval_journal_provenance_conflict")
            return current
        if task_row.get("status") != "approval_required":
            raise MissionTaskNotReady("canonical_task_not_awaiting_approval")
        if (current.state_snapshot.get("task_status") or {}).get(task_id) != "approval_required":
            raise MissionTaskNotReady("canonical_approval_journal_state_mismatch")

        command = MissionEventCommand(
            event_type="task.approved",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=operator_id,
            correlation_id=correlation_id,
            payload={"approved_at": approved_at_value},
            task_id=task_id,
        )
        transition = self.state_machine.prepare(current, command)
        result = await self.store.approve_workspace_task_atomic(
            event=transition.event,
            task_id=task_id,
            approved_by=operator_id,
            approved_at=approved_at_value,
        )
        if not result:
            raise MissionTaskNotReady("atomic_task_approval_not_acknowledged")
        if result.get("error"):
            raise MissionTaskNotReady(str(result["error"]))
        if result.get("replayed"):
            return await self.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
        if int(result.get("version", -1)) != transition.next_snapshot.version:
            raise MissionTaskNotReady("atomic_task_approval_version_acknowledgement_mismatch")
        if self.task_state_callback is not None:
            try:
                self.task_state_callback(task_id, "approved", None, None)
            except Exception:
                logger.exception(
                    "director_task_registry_sync_failed_after_atomic_approval",
                    extra={"task_id": task_id},
                )
        return transition.next_snapshot

    async def cancel_task(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        operator_id: str,
        reason: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task_row:
            raise MissionTaskNotReady("canonical_workspace_task_not_found")
        if task_row.get("status") == "cancelled":
            if (current.state_snapshot.get("task_status") or {}).get(task_id) == "cancelled":
                return current
            raise MissionTaskNotReady("cancelled_task_requires_mission_journal_reconciliation")
        if task_row.get("status") not in {"approval_required", "approved"}:
            raise MissionTaskNotReady("task_not_cancellable_from_canonical_status")
        return await self._commit(
            current,
            event_type="task.cancelled",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=operator_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={"reason": str(reason or "Task cancelled by operator")[:1000]},
        )

    @staticmethod
    def _evidence_refs(contribution: EngineContribution) -> list[dict[str, str]]:
        refs: list[dict[str, str]] = []
        seen: set[str] = set()
        for item in contribution.evidence:
            ref = str(item.get("ref") or "").strip()
            if ref and ref not in seen:
                evidence = {"ref": ref[:300]}
                for field, limit in (
                    ("title", 200),
                    ("url", 1000),
                    ("source", 120),
                    ("snippet", 2000),
                    ("content", 2000),
                    ("content_sha256", 64),
                    ("sha256", 64),
                ):
                    value = item.get(field)
                    if isinstance(value, str) and value.strip():
                        evidence[field] = value.strip()[:limit]
                persisted_body = str(evidence.get("snippet") or evidence.get("content") or "").strip()
                if persisted_body:
                    evidence["snippet_sha256"] = hashlib.sha256(
                        persisted_body.encode("utf-8")
                    ).hexdigest()
                refs.append(evidence)
                seen.add(ref)
            if len(refs) >= 50:
                break
        return refs

    @staticmethod
    def _bounded_texts(values: Sequence[Any], *, limit: int = 12, width: int = 600) -> list[str]:
        return [
            str(value).strip()[:width]
            for value in list(values or ())[:limit]
            if str(value).strip()
        ]

    @staticmethod
    def _bounded_input_mapping(values: Mapping[str, Any] | None) -> dict[str, Any]:
        if values is None:
            return {}
        if not isinstance(values, Mapping):
            raise TypeError("recipient_inputs_must_be_mapping")
        bounded: dict[str, Any] = {}
        for key, value in list(values.items())[:20]:
            name = str(key).strip()[:80]
            if not name:
                continue
            if isinstance(value, str):
                bounded[name] = value[:2000]
            elif isinstance(value, bool) or value is None or isinstance(value, (int, float)):
                bounded[name] = value
            elif isinstance(value, (list, tuple)):
                bounded[name] = [
                    MissionOrchestrationRuntime._bounded_input_item(item)
                    for item in list(value)[:10]
                ]
                bounded[name] = [item for item in bounded[name] if item is not None]
        return bounded

    @staticmethod
    def _bounded_input_item(item: Any) -> Any:
        """Bound one list item, preserving small structured mappings.

        Review dispatch carries materialized evidence as a list of mappings.
        Dropping those items would silently starve the reviewer, so nested
        mappings are bounded field-by-field instead of discarded.
        """
        if isinstance(item, str):
            return item[:500]
        if isinstance(item, bool) or item is None or isinstance(item, (int, float)):
            return item
        if isinstance(item, Mapping):
            bounded_item: dict[str, Any] = {}
            for key, value in list(item.items())[:12]:
                name = str(key).strip()[:80]
                if not name:
                    continue
                if isinstance(value, str):
                    bounded_item[name] = value[:2000]
                elif isinstance(value, bool) or value is None or isinstance(value, (int, float)):
                    bounded_item[name] = value
            return bounded_item or None
        return None

    @staticmethod
    def _sha256_json(value: Any) -> str:
        return hashlib.sha256(
            json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _usage_int(value: Any) -> int:
        if isinstance(value, bool):
            return 0
        try:
            number = int(value or 0)
        except (TypeError, ValueError):
            return 0
        return max(0, number)

    async def reconcile_task_attempt(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
    ) -> EngineAttemptReconciliation:
        """Read-only authoritative adapter lookup for one persisted execution attempt."""
        snapshot = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task:
            raise MissionRuntimeNotFound("workspace_mission_task_not_found")
        if task.get("status") not in {"executing", "failed", "blocked"}:
            raise MissionTaskNotReady("task_has_no_unresolved_execution_attempt")

        event_limit = min(500, int(getattr(self.store, "MAX_EVENT_READ_LIMIT", 500)))
        events = await self.store.list_events(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            limit=event_limit,
        )
        if len(events) >= event_limit:
            raise MissionRuntimeConflict("mission_event_history_may_be_truncated")
        starts = [
            event for event in events
            if event.get("task_id") == task_id
            and event.get("event_type") == "task.started"
            and event.get("scope_type") == "workspace"
            and event.get("workspace_id") == workspace_id
            and event.get("mission_id") == mission_id
        ]
        if len(starts) != 1:
            raise MissionRuntimeConflict("execution_attempt_start_event_missing_or_duplicated")
        start = starts[0]
        start_key = str(start.get("idempotency_key") or "")
        payload = start.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        attempt_id = start_key[:-len(":started")] if start_key.endswith(":started") else ""
        assignments = snapshot.state_snapshot.get("task_assignments") or {}
        assignment = assignments.get(task_id) if isinstance(assignments, Mapping) else None
        engine_id = str((assignment or {}).get("engine_id") or "")
        capability = str((assignment or {}).get("capability") or "")
        if (
            not attempt_id
            or len(attempt_id) > 150
            or payload.get("attempt_id") != attempt_id
            or payload.get("engine_id") != engine_id
            or payload.get("capability") != capability
            or not engine_id
            or not capability
            or start.get("actor_type") not in {"operator", "director"}
            or not str(start.get("actor_id") or "").strip()
            or not str(start.get("correlation_id") or "").strip()
        ):
            raise MissionRuntimeConflict("execution_attempt_identity_or_assignment_mismatch")

        reference = ExecutionAttemptReference(
            attempt_id=attempt_id,
            engine_id=engine_id,
            capability=capability,
            task_id=task_id,
            mission_id=mission_id,
            workspace_id=workspace_id,
            correlation_id=str(start["correlation_id"]),
        )
        return await self.adapters.reconcile_attempt(reference)

    async def reconcile_and_record_task_attempt(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        correlation_id: str,
    ) -> EngineAttemptReconciliation:
        """Query one attempt and append the observed result without changing task authority."""
        reconciliation = await self.reconcile_task_attempt(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
        )
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task:
            raise MissionRuntimeNotFound("workspace_mission_task_not_found")
        if task.get("status") not in {"executing", "failed", "blocked"}:
            raise MissionTaskNotReady("canonical_task_not_in_recovery_review_state")
        assignments = current.state_snapshot.get("task_assignments") or {}
        assignment = assignments.get(task_id) if isinstance(assignments, Mapping) else None
        capability = str((assignment or {}).get("capability") or "")
        if not capability:
            raise MissionRuntimeConflict("execution_attempt_capability_missing")
        result = reconciliation.result if isinstance(reconciliation.result, Mapping) else {}
        payload = {
            "attempt_id": reconciliation.attempt_id,
            "engine_id": reconciliation.engine_id,
            "capability": capability,
            "status": reconciliation.status,
            "authoritative": reconciliation.authoritative,
            "evidence_ref": reconciliation.evidence_ref,
            "summary": str(result.get("summary") or "")[:5000],
            "completed_at": str(result.get("completed_at") or "")[:64],
        }
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:20]
        await self._commit(
            current,
            event_type="task.reconciliation.observed",
            idempotency_key=f"{reconciliation.attempt_id}:reconciliation:{fingerprint}",
            actor_type="system",
            actor_id="director_recovery_reconciler",
            correlation_id=correlation_id,
            task_id=task_id,
            payload=payload,
        )
        return reconciliation

    async def reconcile_worker_wave(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        wave_id: str,
        operator_id: str,
        reason: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> dict[str, Any]:
        """Audit and reconcile one expired worker wave without retrying adapter work."""
        for name, value, limit in (
            ("wave_id", wave_id, 128),
            ("operator_id", operator_id, 128),
            ("reason", reason, 1000),
            ("idempotency_key", idempotency_key, 128),
            ("correlation_id", correlation_id, 128),
        ):
            normalized = str(value or "").strip()
            if not normalized:
                raise ValueError(f"worker_wave_{name}_required")
            if len(normalized) > limit:
                raise ValueError(f"worker_wave_{name}_too_long")
        if not workspace_id or not mission_id:
            raise ValueError("worker_wave_workspace_mission_scope_required")

        current = await self.load_snapshot(
            mission_id=mission_id,
            workspace_id=workspace_id,
        )
        request_identity = {
            "contract": "director-worker-wave-reconciliation/v1",
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "wave_id": wave_id,
            "operator_id": operator_id,
            "reason": reason.strip()[:1000],
            "idempotency_key": idempotency_key,
            "correlation_id": correlation_id,
        }
        request_fingerprint = hashlib.sha256(
            json.dumps(
                request_identity,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        durable_key = f"worker-wave-reconciliation:{idempotency_key}"
        result = await self.store.reconcile_worker_wave_audited(
            workspace_id=workspace_id,
            mission_id=mission_id,
            wave_id=wave_id,
            expected_version=current.version,
            idempotency_key=durable_key,
            request_fingerprint=request_fingerprint,
            actor_id=operator_id,
            correlation_id=correlation_id,
            reason=reason.strip()[:1000],
        )
        if result.get("error"):
            raise MissionRuntimeConflict(str(result["error"]))
        return result

    async def reconcile_stale_worker_waves(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        operator_id: str,
        reason: str,
        idempotency_key: str,
        correlation_id: str,
        max_waves: int = 5,
    ) -> dict[str, Any]:
        """Attempt audited reconciliation for expired waves; never retry adapters."""
        if isinstance(max_waves, bool) or not isinstance(max_waves, int) or not 1 <= max_waves <= 25:
            raise ValueError("worker_wave_batch_limit_invalid")
        if not all(str(value or "").strip() for value in (
            mission_id, workspace_id, operator_id, reason, idempotency_key, correlation_id,
        )):
            raise ValueError("worker_wave_batch_identity_required")
        stale = await self.store.assess_stale_worker_waves(
            workspace_id=workspace_id,
            mission_id=mission_id,
            limit=max_waves,
        )
        results: list[dict[str, Any]] = []
        for assessment in stale[:max_waves]:
            wave_id = str((assessment or {}).get("wave_id") or "").strip()
            if not wave_id:
                results.append({
                    "wave_id": "",
                    "recovery": "not_reconciled",
                    "error": "wave_identity_missing",
                    "operator_review_required": True,
                })
                continue
            derived_key = (
                f"{str(idempotency_key)[:80]}:"
                f"{hashlib.sha256(wave_id.encode('utf-8')).hexdigest()[:32]}"
            )
            try:
                outcome = await self.reconcile_worker_wave(
                    mission_id=mission_id,
                    workspace_id=workspace_id,
                    wave_id=wave_id,
                    operator_id=operator_id,
                    reason=reason,
                    idempotency_key=derived_key,
                    correlation_id=correlation_id,
                )
            except Exception as exc:
                results.append({
                    "wave_id": wave_id,
                    "recovery": "not_reconciled",
                    "error": type(exc).__name__,
                    "operator_review_required": True,
                })
                continue
            recovery = str(outcome.get("recovery") or "outcome_unknown")
            results.append({
                "wave_id": wave_id,
                "status": outcome.get("status"),
                "recovery": recovery,
                "event_id": outcome.get("event_id"),
                "mission_version": outcome.get("mission_version"),
                "replayed": bool(outcome.get("replayed", False)),
                "operator_review_required": recovery == "outcome_unknown",
            })
        held = sum(1 for item in results if item.get("recovery") == "outcome_unknown")
        skipped = sum(1 for item in results if item.get("recovery") == "lease_not_expired")
        closed = sum(
            1 for item in results
            if item.get("recovery") in {"not_dispatched_closed", "terminal_closed"}
        )
        failed = len(results) - held - skipped - closed
        return {
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "scanned": len(stale),
            "attempted": len(results),
            "closed": closed,
            "held": held,
            "skipped": skipped,
            "failed": failed,
            "waves": results,
            "automatic_retry_permitted": False,
            "execution_authority_changed": False,
            "external_action_authority_granted": False,
        }

    async def review_task_recovery(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        operator_id: str,
        decision: str,
        reason: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        """Append an operator's hold/reconciliation decision without changing task authority."""
        if decision not in {"hold", "request_reconciliation"}:
            raise MissionTransitionRejected("task_recovery_decision_not_permitted")
        if not str(reason or "").strip():
            raise ValueError("task_recovery_review_reason_required")
        assessment = await self.assess_task_recovery(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            stale_after_seconds=300,
        )
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task:
            raise MissionRuntimeNotFound("workspace_mission_task_not_found")
        if task.get("status") not in {"executing", "failed", "blocked"}:
            raise MissionTaskNotReady("canonical_task_not_in_recovery_review_state")
        return await self._commit(
            current,
            event_type="task.recovery.reviewed",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=operator_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "decision": decision,
                "reason": str(reason).strip()[:1000],
                "assessment_classification": assessment.classification,
                "assessment_reason": assessment.reason[:300],
            },
        )

    async def assess_task_recovery(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        stale_after_seconds: float,
        now: datetime | None = None,
    ) -> RecoveryAssessment:
        """Read-only recovery assessment; this method never changes task state or dispatches work."""
        if (
            isinstance(stale_after_seconds, bool)
            or not isinstance(stale_after_seconds, (int, float))
            or not math.isfinite(float(stale_after_seconds))
            or stale_after_seconds <= 0
        ):
            raise ValueError("recovery_stale_after_seconds_must_be_positive_finite_number")
        snapshot = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task:
            raise MissionRuntimeNotFound("workspace_mission_task_not_found")
        event_limit = min(500, int(getattr(self.store, "MAX_EVENT_READ_LIMIT", 500)))
        events = await self.store.list_events(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            limit=event_limit,
        )
        if len(events) >= event_limit:
            return RecoveryAssessment(
                "outcome_unknown", mission_id, workspace_id, task_id, None, None,
                "mission_event_history_read_limit_reached; full_attempt_history_required",
            )
        return assess_execution_recovery(
            task=task,
            events=events,
            mission_id=mission_id,
            workspace_id=workspace_id,
            assigned_engine_id=str(((snapshot.state_snapshot.get("task_assignments") or {}).get(task_id) or {}).get("engine_id") or "") or None,
            assigned_capability=str(((snapshot.state_snapshot.get("task_assignments") or {}).get(task_id) or {}).get("capability") or "") or None,
            now=now or datetime.now(timezone.utc),
            stale_after=timedelta(seconds=float(stale_after_seconds)),
        )

    async def _replayed_task_execution(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        engine_id: str,
        idempotency_prefix: str,
    ) -> EngineContribution | None:
        """Return the persisted result of an identical completed attempt.

        A retried HTTP execution request must observe the original contribution
        instead of a misleading approval error or a second adapter invocation.
        Unresolved attempts still fall through to the existing fail-closed path.
        """
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        started = await self.store.find_event(
            mission_id=mission_id,
            scope_type=current.scope_type,
            workspace_id=workspace_id,
            idempotency_key=f"{idempotency_prefix}:started",
            event_type="task.started",
            task_id=task_id,
        )
        if not started:
            return None
        start_payload = started.get("payload")
        start_payload = start_payload if isinstance(start_payload, Mapping) else {}
        if (
            str(start_payload.get("attempt_id") or "") != idempotency_prefix
            or str(start_payload.get("engine_id") or "") != engine_id
            or str(started.get("task_id") or "") != task_id
        ):
            raise MissionRuntimeConflict("execution_attempt_identity_already_used")
        completed = await self.store.find_event(
            mission_id=mission_id,
            scope_type=current.scope_type,
            workspace_id=workspace_id,
            idempotency_key=f"{idempotency_prefix}:completed",
            event_type="task.completed",
            task_id=task_id,
        )
        if not completed:
            return None
        if str(completed.get("actor_id") or "") != engine_id:
            raise MissionRuntimeConflict("execution_attempt_identity_already_used")
        contribution = self._replayed_agent_contribution(
            completed,
            mission_id=mission_id,
            workspace_id=workspace_id,
            capability=str(start_payload.get("capability") or ""),
            scope_type=current.scope_type,
        )
        evidence_event = await self.store.find_event(
            mission_id=mission_id,
            scope_type=current.scope_type,
            workspace_id=workspace_id,
            idempotency_key=f"{idempotency_prefix}:evidence",
            event_type="engine.evidence.submitted",
            task_id=task_id,
        )
        refs = tuple(
            dict(item)
            for item in ((evidence_event or {}).get("evidence_refs") or [])
            if isinstance(item, Mapping) and item.get("ref")
        )
        return replace(contribution, evidence=refs) if refs else contribution

    async def _validate_workspace_plan_binding(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        engine_id: str,
        capability: str,
        task_payload: Mapping[str, Any],
    ) -> None:
        """Bind a workspace-native admitted task to its immutable persisted plan.

        Legacy strategic-plan missions retain their separate admission contract.
        A workspace-native admission receipt, however, may never execute without
        its exact persisted plan and matching canonical task identity.
        """
        mission_row = await self.store.get_mission(
            mission_id=mission_id, scope_type="workspace", workspace_id=workspace_id
        )
        if not mission_row:
            raise MissionRuntimeNotFound("workspace_mission_not_found")
        plan_id = mission_row.get("workspace_plan_id")
        admission_key = mission_row.get("workspace_admission_idempotency_key")
        if not plan_id:
            if admission_key:
                raise MissionTaskNotReady("workspace_mission_plan_reference_missing")
            return
        reader = getattr(self.store, "get_workspace_mission_plan", None)
        if not callable(reader):
            raise MissionTaskNotReady("workspace_mission_plan_store_unavailable")
        plan_row = await reader(workspace_id=workspace_id, plan_id=str(plan_id))
        if not isinstance(plan_row, Mapping):
            raise MissionTaskNotReady("workspace_mission_plan_not_found")
        plan = plan_row.get("plan_payload")
        if not isinstance(plan, Mapping):
            raise MissionTaskNotReady("workspace_mission_plan_payload_invalid")
        if (
            plan_row.get("workspace_id") != workspace_id
            or plan_row.get("plan_id") != plan_id
            or plan.get("workspace_id") != workspace_id
            or plan.get("mission_id") != mission_id
            or plan.get("plan_fingerprint") != plan_row.get("plan_fingerprint")
            or plan.get("execution_started") is not False
            or plan.get("agents_spawned") is not False
            or plan.get("external_actions_authorized") is not False
        ):
            raise MissionTaskNotReady("workspace_mission_plan_identity_or_authority_invalid")
        tasks = plan.get("tasks")
        canonical_ids = plan.get("canonical_task_ids")
        if not isinstance(tasks, list) or not isinstance(canonical_ids, list):
            raise MissionTaskNotReady("workspace_mission_plan_task_contract_invalid")
        expected_ids: set[str] = set()
        matching_task = False
        for item in tasks:
            if not isinstance(item, Mapping):
                raise MissionTaskNotReady("workspace_mission_plan_task_contract_invalid")
            original_id = str(item.get("task_id") or "").strip()
            if not original_id:
                raise MissionTaskNotReady("workspace_mission_plan_task_identity_invalid")
            canonical_id = "task_" + hashlib.md5(
                f"{workspace_id}|{mission_id}|{original_id}".encode("utf-8")
            ).hexdigest()
            expected_ids.add(canonical_id)
            if canonical_id == task_id:
                matching_task = (
                    str(item.get("engine_id") or "") == engine_id
                    and str(item.get("capability") or "") == capability
                    and str(task_payload.get("engine_id") or "") == engine_id
                    and str(task_payload.get("capability") or "") == capability
                )
        if (
            set(str(value) for value in canonical_ids) != expected_ids
            or task_id not in expected_ids
            or not matching_task
        ):
            raise MissionTaskNotReady("workspace_mission_task_plan_binding_mismatch")

    async def execute_approved_task(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        engine_id: str,
        objective: str,
        inputs: Mapping[str, Any],
        idempotency_prefix: str,
        correlation_id: str,
        estimated_tokens: int = 1800,
        estimated_cost_usd: float | None = None,
        timeout_seconds: float | None = None,
        operator_id: str = "director",
    ) -> EngineContribution:
        if (
            not isinstance(idempotency_prefix, str)
            or not idempotency_prefix.strip()
            or idempotency_prefix != idempotency_prefix.strip()
            or len(idempotency_prefix) > 150
        ):
            raise MissionTransitionRejected("execution_attempt_identity_invalid")
        replayed = await self._replayed_task_execution(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            engine_id=engine_id,
            idempotency_prefix=idempotency_prefix,
        )
        if replayed is not None:
            return replayed
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if (
            not task_row
            or task_row.get("status") != "approved"
            or not task_row.get("payload", {}).get("approved_by")
        ):
            raise MissionTaskNotReady("canonical_director_approval_not_persisted")
        if self.execution_authority is not None:
            await self.execution_authority.require_mission(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                mode="advisory",
            )
        task_payload = task_row.get("payload") if isinstance(task_row.get("payload"), Mapping) else {}
        await self._validate_workspace_plan_binding(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            engine_id=engine_id,
            capability=str(task_payload.get("capability") or ""),
            task_payload=task_payload,
        )
        await self.ensure_task_dependencies_ready(
            mission_id=mission_id, workspace_id=workspace_id, task_id=task_id
        )
        state = dict(current.state_snapshot or {})
        assignments = dict(state.get("task_assignments") or {})
        assignment = assignments.get(task_id)
        if not assignment or assignment.get("engine_id") != engine_id:
            raise MissionTaskNotReady("task_assignment_mismatch")
        if (state.get("task_status") or {}).get(task_id) != "approved":
            raise MissionTaskNotReady("task_requires_operator_approval")

        adapter = self.adapters.get(engine_id)
        capability = str(assignment.get("capability") or "")
        if capability not in adapter.capabilities:
            raise MissionTransitionRejected("assigned_engine_capability_unavailable")
        await self.workspace_authorization.require(
            boundary="execute",
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            engine_id=engine_id,
            capability=capability,
            actor_id=operator_id,
            mission_snapshot=current,
        )
        self.state_machine.ensure_budget_available(
            current,
            estimated_tokens=estimated_tokens,
            estimated_provider_calls=1,
        )
        task_estimated_cost = self._estimate_resource_cost(
            engine_id=engine_id,
            capability=capability,
            estimated_tokens=estimated_tokens,
            supplied_estimate=estimated_cost_usd,
        )
        resource_lease = self._admit_resource_lease(
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            estimated_tokens=estimated_tokens,
            estimated_cost_usd=task_estimated_cost,
        )

        # Refuse a previously used attempt identity before task state can be reconsidered.
        # This read is not the concurrency lock; the atomic event append + task sync below
        # remains the claim boundary.
        prior_start = await self.store.find_event(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            idempotency_key=f"{idempotency_prefix}:started",
            event_type="task.started",
            task_id=task_id,
        )
        if prior_start:
            raise MissionRuntimeConflict("execution_attempt_identity_already_used")

        dependency_task_ids = {
            str(value) for value in (task_row.get("payload", {}).get("depends_on") or [])
            if str(value).strip()
        }
        evidence_task_ids = dependency_task_ids | {task_id}
        task_evidence_refs = tuple(
            str(item.get("ref"))
            for item in (state.get("evidence_refs") or [])
            if isinstance(item, Mapping)
            and item.get("ref")
            and item.get("task_id") in evidence_task_ids
        )
        effective_timeout = (
            self.default_timeout_seconds
            if timeout_seconds is None
            else float(timeout_seconds)
        )
        context = MissionTaskContext(
            task_id=task_id,
            mission_id=mission_id,
            workspace_id=workspace_id,
            capability=capability,
            objective=str(objective)[:4000],
            inputs=self._bounded_input_mapping(inputs),
            evidence_refs=task_evidence_refs,
            correlation_id=correlation_id,
            attempt_id=idempotency_prefix,
            timeout_seconds=effective_timeout,
        )
        # Reserve engine-wide capacity before the atomic task.started claim.
        try:
            capacity_lease = await self.adapters.reserve_capacity(engine_id, context)
        except Exception:
            self._release_resource_lease(resource_lease)
            raise
        try:
            current = await self._commit(
                current,
                event_type="task.started",
                idempotency_key=f"{idempotency_prefix}:started",
                actor_type="operator" if operator_id != "director" else "director",
                actor_id=operator_id,
                correlation_id=correlation_id,
                task_id=task_id,
                payload={
                    "attempt_id": idempotency_prefix,
                    "engine_id": engine_id,
                    "capability": capability,
                    "requested_by": operator_id,
                },
            )
        except Exception:
            await self.adapters.release_capacity(capacity_lease)
            self._release_resource_lease(resource_lease)
            raise

        try:
            contribution = await asyncio.wait_for(
                self.adapters.invoke(
                    engine_id, context, capacity_lease=capacity_lease
                ),
                timeout=context.timeout_seconds,
            )
        except Exception:
            # An adapter exception/timeout does not prove that no external
            # side effect occurred. Preserve the durable executing claim so
            # recovery assessment classifies the attempt as outcome_unknown.
            # Never turn transport/process failure into a retryable task.failed.
            raise
        finally:
            self._release_resource_lease(resource_lease)

        if contribution.status != "completed":
            latest = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            event_type = "task.failed" if contribution.status == "failed" else "task.blocked"
            await self._commit(
                latest,
                event_type=event_type,
                idempotency_key=f"{idempotency_prefix}:{contribution.status}",
                actor_type="system" if event_type == "task.failed" else "engine",
                actor_id="director_orchestrator" if event_type == "task.failed" else engine_id,
                correlation_id=correlation_id,
                task_id=task_id,
                payload={
                    "reason": contribution.summary[:1000] or contribution.status,
                    **self._usage_metadata(contribution),
                },
            )
            return contribution

        refs = self._evidence_refs(contribution)
        if refs:
            current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            current = await self._commit(
                current,
                event_type="engine.evidence.submitted",
                idempotency_key=f"{idempotency_prefix}:evidence",
                actor_type="engine",
                actor_id=engine_id,
                correlation_id=correlation_id,
                task_id=task_id,
                evidence_refs=refs,
                payload={"evidence_count": len(refs)},
            )

        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        await self._commit(
            current,
            event_type="task.completed",
            idempotency_key=f"{idempotency_prefix}:completed",
            actor_type="engine",
            actor_id=engine_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "summary": contribution.summary,
                "findings": self._bounded_texts(contribution.findings),
                "recommendations": self._bounded_texts(contribution.recommendations),
                "limitations": self._bounded_texts(contribution.limitations),
                "confidence": contribution.confidence,
                "completed_at": contribution.finished_at.isoformat(),
                "execution_attempt_id": idempotency_prefix[:150],
                "source_provider": str(contribution.source_metadata.get("provider") or "")[:120],
                "source_model": str(contribution.source_metadata.get("model") or "")[:160],
                **self._usage_metadata(contribution),
            },
        )
        return contribution

    async def execute_approved_task_with_review(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        engine_id: str,
        objective: str,
        inputs: Mapping[str, Any],
        idempotency_prefix: str,
        correlation_id: str,
        estimated_tokens: int = 1800,
        timeout_seconds: float | None = None,
        operator_id: str = "director",
    ) -> tuple[MissionRuntimeSnapshot, EngineContribution, str | None]:
        """Execute an approved task, then let the Director dispatch required review.

        Review failure never rewrites a successfully persisted task completion.
        It is returned to the caller so acceptance stays blocked and visible.
        """
        contribution = await self.execute_approved_task(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            engine_id=engine_id,
            objective=objective,
            inputs=inputs,
            idempotency_prefix=idempotency_prefix,
            correlation_id=correlation_id,
            estimated_tokens=estimated_tokens,
            timeout_seconds=timeout_seconds,
            operator_id=operator_id,
        )
        snapshot = await self.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        review_error: str | None = None
        review_key = "auto-review:" + hashlib.sha256(
            f"{mission_id}|{task_id}|{idempotency_prefix}".encode("utf-8")
        ).hexdigest()[:48]
        try:
            snapshot = await self.request_task_review(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                idempotency_key=review_key,
                correlation_id=correlation_id,
                director_id=operator_id or "director",
            )
        except (MissionTransitionRejected, PermissionError, WorkspacePolicyUnavailable) as exc:
            # Execution and its evidence are already durably completed. A review
            # permission denial or unavailable workspace policy must not turn
            # that completed result into an apparent execution failure, but it
            # must leave acceptance held and make the review blocker visible.
            review_error = str(getattr(exc, "reason", "") or exc)[:200]
            snapshot = await self.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
        return snapshot, contribution, review_error

    @staticmethod
    def _usage_metadata(contribution: EngineContribution) -> dict[str, int]:
        providers = contribution.source_metadata.get("providers")
        provider_calls = len(providers) if isinstance(providers, list) else 1
        return {
            "usage_tokens": MissionOrchestrationRuntime._usage_int(
                contribution.source_metadata.get("usage_tokens")
            ),
            "provider_calls": max(1, min(provider_calls, 12)),
        }

    @staticmethod
    def _dispatch_message_id(answer_message_id: str) -> str:
        suffix = ":dispatching"
        if len(answer_message_id) + len(suffix) <= 128:
            return f"{answer_message_id}{suffix}"
        digest = hashlib.sha256(answer_message_id.encode("utf-8")).hexdigest()[:12]
        return f"{answer_message_id[:100]}{suffix}:{digest}"

    @staticmethod
    def _reconciliation_message_id(question_message_id: str) -> str:
        suffix = ":reconciled"
        if len(question_message_id) + len(suffix) <= 128:
            return f"{question_message_id}{suffix}"
        digest = hashlib.sha256(question_message_id.encode("utf-8")).hexdigest()[:12]
        return f"{question_message_id[:100]}{suffix}:{digest}"

    @staticmethod
    def _replayed_agent_contribution(
        event: Mapping[str, Any],
        *,
        mission_id: str,
        workspace_id: str | None,
        capability: str,
        scope_type: str,
    ) -> EngineContribution:
        payload = dict(event.get("payload") or {})

        def texts(key: str, count: int, width: int) -> tuple[str, ...]:
            values = payload.get(key)
            if not isinstance(values, (list, tuple)):
                return ()
            return tuple(
                str(value).strip()[:width]
                for value in list(values)[:count]
                if str(value).strip()
            )

        evidence = []
        for ref in payload.get("evidence") or []:
            if isinstance(ref, Mapping) and ref.get("ref"):
                evidence.append({
                    "ref": str(ref.get("ref"))[:500],
                    "title": str(ref.get("title") or "")[:200],
                    "url": str(ref.get("url") or "")[:1000],
                })
        status = str(payload.get("contribution_status") or payload.get("status") or "completed")
        if status not in {"completed", "partial", "unavailable", "failed"}:
            status = "completed"
        confidence = payload.get("confidence")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0.0 <= float(confidence) <= 1.0
        ):
            confidence = None
        return EngineContribution(
            engine_id=str(event.get("actor_id") or ""),
            capability=str(payload.get("capability") or capability or ""),
            task_id=str(event.get("task_id") or ""),
            mission_id=mission_id,
            workspace_id=workspace_id,
            status=status,
            summary=str(payload.get("summary") or "")[:4000],
            findings=texts("findings", 8, 500),
            recommendations=texts("recommendations", 6, 500),
            evidence=tuple(evidence),
            limitations=texts("limitations", 6, 300),
            confidence=float(confidence) if confidence is not None else None,
            source_metadata={
                "replayed": True,
                "usage_tokens": MissionOrchestrationRuntime._usage_int(payload.get("usage_tokens")),
                "provider_calls": max(
                    1,
                    min(
                        MissionOrchestrationRuntime._usage_int(payload.get("provider_calls")) or 1,
                        12,
                    ),
                ),
                **(
                    {"skill_execution": dict(payload["skill_execution"])}
                    if isinstance(payload.get("skill_execution"), Mapping)
                    else {}
                ),
            },
            review_result=normalize_review_result(payload.get("review_result")),
            correlation_id=str(event.get("correlation_id") or ""),
            scope_type=scope_type,
        )

    @staticmethod
    def _replayed_answer_contribution(
        event: Mapping[str, Any],
        *,
        mission_id: str,
        workspace_id: str,
        capability: str,
    ) -> EngineContribution:
        payload = dict(event.get("payload") or {})

        def texts(value: Any) -> tuple[str, ...]:
            if not isinstance(value, (list, tuple)):
                return ()
            return tuple(str(item)[:600] for item in value if str(item).strip())

        evidence = []
        for ref in payload.get("evidence_refs") or []:
            if isinstance(ref, Mapping):
                if ref:
                    evidence.append(dict(ref))
            elif str(ref).strip():
                evidence.append({"ref": str(ref)[:200]})
        status = str(payload.get("status") or "completed")
        if status not in {"completed", "partial", "unavailable", "failed"}:
            status = "completed"
        confidence = payload.get("confidence")
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0.0 <= float(confidence) <= 1.0
        ):
            confidence = None
        return EngineContribution(
            engine_id=str(event.get("actor_id") or ""),
            capability=str(payload.get("capability") or capability or ""),
            task_id=str(event.get("task_id") or ""),
            mission_id=mission_id,
            workspace_id=workspace_id,
            status=status,
            summary=str(payload.get("answer") or payload.get("summary") or "")[:4000],
            findings=texts(payload.get("findings")),
            recommendations=texts(payload.get("recommendations")),
            evidence=tuple(evidence),
            limitations=texts(payload.get("limitations")),
            confidence=float(confidence) if confidence is not None else None,
            source_metadata={
                "replayed": True,
                "usage_tokens": MissionOrchestrationRuntime._usage_int(payload.get("usage_tokens")),
                "provider_calls": max(
                    1,
                    min(
                        MissionOrchestrationRuntime._usage_int(payload.get("provider_calls")) or 1,
                        12,
                    ),
                ),
            },
            correlation_id=str(event.get("correlation_id") or ""),
        )

    async def verify_task(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        verification_ref: str,
        actor_id: str,
        idempotency_key: str,
        correlation_id: str,
        auto_complete: bool = False,
        acceptance_evidence: Sequence[Mapping[str, Any]] | None = None,
        verification: Mapping[str, Any] | VerificationRecord | None = None,
    ) -> MissionRuntimeSnapshot:
        actor_id = str(actor_id or "").strip()
        if not actor_id:
            raise MissionTransitionRejected("task_verification_operator_identity_required")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        state = dict(current.state_snapshot or {})
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        task_payload = (
            task_row.get("payload") if isinstance(task_row, Mapping) else None
        )
        task_payload = task_payload if isinstance(task_payload, Mapping) else {}
        criteria = acceptance_criteria_from_task_payload(task_payload)
        latest_review = self.state_machine._latest_review_record(state, task_id)
        if latest_review and isinstance(latest_review.get("policy"), Mapping):
            policy = normalize_review_policy(latest_review["policy"])
        else:
            task_result = (state.get("task_results") or {}).get(task_id)
            task_result = task_result if isinstance(task_result, Mapping) else {}
            confidence = task_result.get("confidence")
            uncertainty = (
                max(0.0, min(1.0, 1.0 - float(confidence)))
                if isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
                else 0.25
            )
            payload_complexity = task_payload.get("complexity_score")
            depends_on = task_payload.get("depends_on")
            policy = derive_review_policy(
                complexity_score=(
                    float(payload_complexity)
                    if isinstance(payload_complexity, (int, float))
                    and not isinstance(payload_complexity, bool)
                    else None
                ),
                risk_level=str(task_payload.get("risk") or "low"),
                uncertainty=uncertainty,
                task_count=max(1, len(current.task_ids)),
                dependency_count=len(depends_on) if isinstance(depends_on, (list, tuple)) else 0,
                budget_exhausted=False,
                explicit_required=task_payload.get("requires_independent_review") is True,
            )
        if policy.require_independent_reviewer:
            if latest_review is None:
                raise MissionTransitionRejected("task_independent_review_required")
            review_error = self.state_machine._review_verification_error(
                state,
                task_id,
                (state.get("task_assignments") or {}).get(task_id) or {},
            )
            if review_error:
                raise MissionTransitionRejected(review_error)
        acceptance_required = bool(criteria)
        acceptance_payload: dict[str, Any] | None = None
        if criteria:
            supplied: dict[str, Mapping[str, Any]] = {}
            for item in acceptance_evidence or ():
                if isinstance(item, Mapping):
                    criterion = str(item.get("criterion") or "").strip()
                    if criterion:
                        supplied[criterion] = item
            criteria_payload: list[dict[str, Any]] = []
            for criterion in criteria:
                record = supplied.get(criterion)
                if record is None or record.get("met") is not True:
                    raise MissionTransitionRejected("task_acceptance_evidence_required")
                refs = [
                    str(ref).strip()[:200]
                    for ref in (record.get("evidence_refs") or [])
                    if str(ref).strip()
                ][:5]
                if not refs:
                    raise MissionTransitionRejected("task_acceptance_evidence_required")
                criteria_payload.append({
                    "criterion": criterion[:500],
                    "met": True,
                    "evidence_refs": refs,
                })
            acceptance_payload = {
                "criteria": criteria_payload,
                "source": "canonical_task_success_criteria",
            }
        task_results = dict(state.get("task_results") or {})
        task_result = task_results.get(task_id)
        task_result = dict(task_result) if isinstance(task_result, Mapping) else {}
        refs = [
            {"ref": str(item.get("ref"))}
            for item in (state.get("evidence_refs") or [])
            if isinstance(item, Mapping) and item.get("ref") and item.get("task_id") == task_id
        ]
        evidence_refs = tuple(
            dict.fromkeys(
                [
                    *(_canonical_evidence_ref(item["ref"]) for item in refs),
                    *(
                        _canonical_evidence_ref(ref)
                        for ref in (task_result.get("evidence_refs") or ())
                        if _canonical_evidence_ref(ref)
                    ),
                ]
            )
        )
        producer_id = str(
            task_result.get("engine_id")
            or task_result.get("agent_id")
            or ""
        ).strip()
        if producer_id and actor_id == producer_id:
            raise MissionTransitionRejected(
                "verification_producer_cannot_verify_own_output"
            )
        native_record_requested = False
        if verification is None:
            if not evidence_refs:
                raise MissionTransitionRejected("verification_evidence_insufficient")
            if self.native_verification_client is None:
                raise MissionTransitionRejected("verification_requires_independent_verifier")
            # Derive a stable verifier idempotency key from the exact task and
            # Director command. Replays reuse the same persisted signed record.
            verification_id = "kdo-verification-" + hashlib.sha256(
                "|".join((workspace_id, mission_id, task_id, idempotency_key)).encode("utf-8")
            ).hexdigest()
            try:
                verification = await self.native_verification_client.request_verification(
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                    task_id=task_id,
                    verification_id=verification_id,
                )
                native_record_requested = True
            except Exception as exc:
                logger.warning(
                    "Director independent task verification unavailable outcome=%s",
                    type(exc).__name__,
                )
                raise MissionTransitionRejected(
                    "independent_verification_unavailable"
                ) from exc
        try:
            record = (
                verification
                if isinstance(verification, VerificationRecord)
                else VerificationRecord.from_mapping(verification)
            )
        except VerificationContractError as exc:
            raise MissionTransitionRejected(
                f"verification_record_invalid:{exc}"
            ) from exc
        if (
            record.workspace_id != workspace_id
            or record.mission_id != mission_id
            or record.task_id != task_id
        ):
            raise MissionTransitionRejected("verification_record_identity_mismatch")
        if not verification_allows_completion(record):
            raise MissionTransitionRejected("verification_result_blocks_completion")
        if native_record_requested:
            if self.evidence_registry is None or self.evidence_source is None:
                raise MissionTransitionRejected("verification_evidence_source_unavailable")
            try:
                evidence_records = await self.evidence_source.load_task_evidence(
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                    task_id=task_id,
                )
                for evidence_record in evidence_records:
                    self.evidence_registry.add_evidence(evidence_record)
            except Exception as exc:
                logger.warning(
                    "Director trusted evidence ingestion unavailable outcome=%s",
                    type(exc).__name__,
                )
                raise MissionTransitionRejected(
                    "verification_evidence_source_unavailable"
                ) from exc
            if self.verification_authority is None:
                raise MissionTransitionRejected("verification_authority_unavailable")
            try:
                self.verification_authority.issue_signed(record)
                if self.evidence_registry is not None:
                    self.evidence_registry.add_verification(record)
            except (VerificationContractError, EvidenceContractError) as exc:
                raise MissionTransitionRejected(
                    "verification_record_not_accepted_by_director_authority"
                ) from exc
        if self.verification_authority is None:
            raise MissionTransitionRejected("verification_authority_unavailable")
        if not self.verification_authority.is_issued(record):
            raise MissionTransitionRejected("verification_not_independently_issued")
        if not producer_id:
            raise MissionTransitionRejected("verification_producer_identity_unavailable")
        if record.producer_id != producer_id:
            raise MissionTransitionRejected("verification_producer_mismatch")
        if actor_id == producer_id:
            raise MissionTransitionRejected(
                "verification_producer_cannot_verify_own_output"
            )
        record_refs = tuple(dict.fromkeys(record.evidence_refs))
        acceptance_refs = {
            str(ref).strip()
            for item in (acceptance_payload or {}).get("criteria", [])
            if isinstance(item, Mapping)
            for ref in (item.get("evidence_refs") or [])
            if str(ref).strip()
        }
        if acceptance_required and not acceptance_refs.issubset(set(record_refs)):
            raise MissionTransitionRejected("task_acceptance_evidence_not_independently_verified")
        if any(ref not in set(evidence_refs) for ref in record_refs):
            raise MissionTransitionRejected(
                "verification_evidence_ref_not_task_scoped"
            )
        self._validate_evidence_refs(
            record_refs,
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            checked_evidence_hashes=record.checked_evidence_hashes,
        )
        commit_refs = [{"ref": ref} for ref in record_refs]
        snapshot = await self._commit(
            current,
            event_type="task.verified",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=actor_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "verification_ref": verification_ref,
                "verification_provenance": VERIFICATION_PROVENANCE_INDEPENDENT,
                "verification_attested_by": actor_id,
                "acceptance_required": acceptance_required,
                "acceptance": acceptance_payload,
                "verification_verifier_id": record.verifier_id,
                "verification_producer_id": record.producer_id,
                "verification_record": record.to_dict(),
                "verification_result": record.result,
                "verification_independent": record.independent,
            },
            evidence_refs=commit_refs,
        )
        await self._ingest_verified_cycle(
            snapshot=snapshot,
            task_id=task_id,
            record=record,
            correlation_id=correlation_id,
        )
        if auto_complete:
            return await self._derive_completion_after_verification(
                mission_id=mission_id,
                workspace_id=workspace_id,
                verified_snapshot=snapshot,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
            )
        return snapshot

    async def promote_advisory_task(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        task_id: str,
        agent_id: str | None,
        verification_ref: str,
        actor_id: str,
        idempotency_key: str,
        correlation_id: str,
        auto_complete: bool = False,
        verification: Mapping[str, Any] | VerificationRecord | None = None,
    ) -> MissionRuntimeSnapshot:
        """Verify a read-only task from a trusted independent advisory review.

        This never invokes an adapter or grants execution authority. It fails
        closed unless a capability governance resolver confirms the task's
        capability is ``read_only``.
        """
        actor_id = str(actor_id or "").strip()
        if not actor_id:
            raise MissionTransitionRejected("advisory_verification_operator_identity_required")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        state = dict(current.state_snapshot or {})
        task_status = dict(state.get("task_status") or {})
        task_results = dict(state.get("task_results") or {})
        task_result = task_results.get(task_id)
        if not isinstance(task_result, Mapping):
            task_result = {}
        if task_status.get(task_id) == "verified":
            if (
                task_result.get("verification_provenance")
                == VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY
            ):
                return current
            raise MissionTransitionRejected("task_already_verified_by_canonical_evidence")
        if task_status.get(task_id) != "approved":
            raise MissionTransitionRejected("advisory_verification_requires_approved_task")
        contributions = [
            dict(item)
            for item in (task_result.get("agent_contributions") or [])
            if isinstance(item, Mapping)
        ]
        if agent_id:
            contributions = [item for item in contributions if item.get("agent_id") == agent_id]
        completed = [
            item for item in contributions
            if item.get("status") == "completed"
            and str(item.get("summary") or "").strip()
            and item.get("evidence_refs")
        ]
        if not completed:
            raise MissionTransitionRejected("advisory_contribution_not_promotable")
        contribution = completed[-1]
        resolver = self.advisory_capability_resolver
        if not callable(resolver):
            raise MissionTransitionRejected("advisory_capability_resolver_unavailable")
        capability = str(contribution.get("capability") or "").strip()
        if not capability:
            raise MissionTransitionRejected("advisory_contribution_capability_missing")
        mode = str(resolver(capability) or "").strip().lower()
        if mode != "read_only":
            raise MissionTransitionRejected("advisory_promotion_requires_read_only_capability")
        evidence_refs = [
            {"ref": str(ref)[:200]}
            for ref in (contribution.get("evidence_refs") or [])
            if str(ref).strip()
        ][:12]
        if not evidence_refs:
            raise MissionTransitionRejected("advisory_contribution_evidence_required")
        evidence_values = tuple(item["ref"] for item in evidence_refs)
        producer_id = str(
            contribution.get("engine_id") or contribution.get("agent_id") or ""
        ).strip()
        if verification is None:
            raise MissionTransitionRejected(
                "advisory_verification_requires_independent_verifier"
            )
        try:
            verification_record = (
                verification
                if isinstance(verification, VerificationRecord)
                else VerificationRecord.from_mapping(verification)
            )
        except VerificationContractError as exc:
            raise MissionTransitionRejected(
                f"advisory_verification_record_invalid:{exc}"
            ) from exc
        if (
            verification_record.workspace_id != workspace_id
            or verification_record.mission_id != mission_id
            or verification_record.task_id != task_id
        ):
            raise MissionTransitionRejected("advisory_verification_identity_mismatch")
        if not verification_allows_completion(verification_record):
            raise MissionTransitionRejected(
                "advisory_verification_requires_independent_verifier"
            )
        if self.verification_authority is None:
            raise MissionTransitionRejected(
                "advisory_verification_authority_unavailable"
            )
        if not self.verification_authority.is_issued(verification_record):
            raise MissionTransitionRejected(
                "advisory_verification_not_independently_issued"
            )
        if not producer_id:
            raise MissionTransitionRejected(
                "advisory_verification_producer_identity_unavailable"
            )
        if verification_record.producer_id != producer_id:
            raise MissionTransitionRejected("advisory_verification_producer_mismatch")
        if actor_id == producer_id:
            raise MissionTransitionRejected(
                "advisory_verification_producer_cannot_verify_own_output"
            )
        record_refs = tuple(dict.fromkeys(verification_record.evidence_refs))
        if any(ref not in set(evidence_values) for ref in record_refs):
            raise MissionTransitionRejected(
                "advisory_verification_evidence_ref_not_task_scoped"
            )
        evidence_refs = [{"ref": ref} for ref in record_refs]
        self._validate_evidence_refs(
            record_refs,
            workspace_id=workspace_id,
            mission_id=mission_id,
            task_id=task_id,
            checked_evidence_hashes=verification_record.checked_evidence_hashes,
        )
        snapshot = await self._commit(
            current,
            event_type="task.advisory.verified",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=actor_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "verification_ref": verification_ref,
                "verification_provenance": VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY,
                "verification_attested_by": actor_id,
                "verification_verifier_id": verification_record.verifier_id,
                "verification_producer_id": verification_record.producer_id,
                "verification_record": verification_record.to_dict(),
                "verification_result": verification_record.result,
                "verification_independent": verification_record.independent,
                "agent_id": str(contribution.get("agent_id") or ""),
                "engine_id": str(contribution.get("engine_id") or ""),
                "capability": capability,
                "summary": str(contribution.get("summary") or ""),
                "evidence_refs": [item["ref"] for item in evidence_refs],
                "advisory": True,
                "authority": "none",
                "verified_at": datetime.now(timezone.utc).isoformat(),
            },
            evidence_refs=evidence_refs,
        )
        await self._ingest_verified_cycle(
            snapshot=snapshot,
            task_id=task_id,
            record=verification_record,
            correlation_id=correlation_id,
            capability=capability,
        )
        if auto_complete and workspace_id is not None:
            return await self._derive_completion_after_verification(
                mission_id=mission_id,
                workspace_id=workspace_id,
                verified_snapshot=snapshot,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
            )
        return snapshot

    @staticmethod
    def _mission_budget_exhausted(state: Mapping[str, Any], estimated_tokens: int) -> bool:
        budget = state.get("budget")
        budget = budget if isinstance(budget, Mapping) else {}
        if budget.get("exhausted"):
            return True
        max_tokens = budget.get("max_tokens")
        if max_tokens is None:
            return False
        try:
            remaining = int(max_tokens) - int(budget.get("tokens_used", 0))
        except (TypeError, ValueError):
            return True
        return remaining < max(0, int(estimated_tokens))

    @staticmethod
    def _contribution_has_adapter_execution(contribution: Any) -> bool:
        return (
            isinstance(contribution, Mapping)
            and contribution.get("execution_provenance")
            == "advisory_adapter_invocation"
            and contribution.get("adapter_invoked") is True
            and bool(str(contribution.get("execution_attempt_id") or "").strip())
        )

    @staticmethod
    def _review_execution_prefix(
        *, mission_id: str, task_id: str, agent_id: str, review_round: int, idempotency_key: str
    ) -> str:
        digest = hashlib.sha256(
            f"{mission_id}|{task_id}|{agent_id}|{review_round}|{idempotency_key}".encode("utf-8")
        ).hexdigest()
        return f"review-exec:{digest[:48]}"

    @staticmethod
    def _review_objective(
        task_payload: Mapping[str, Any],
        task_result: Mapping[str, Any],
        review_round: int,
        criteria: Sequence[str],
    ) -> str:
        description = str(
            task_payload.get("description") or task_payload.get("title") or ""
        ).strip()
        return (
            f"Independent review round {review_round} for task "
            f"{str(task_payload.get('id') or '')[:128]}.\n"
            "You are a reviewer, not the author. Do not modify, approve, publish, or "
            "execute anything. Evaluate the persisted completed output against the "
            "supplied acceptance criteria and evidence. Return a structured "
            "review_result with verdict 'passed' or 'challenged', bounded reason_codes, "
            "findings, evidence_refs, criterion-level results, and exact echoes of "
            "review_round and reviewed_result_digest. Use 'challenged' whenever a "
            "criterion is unsupported or contradicted. Do not infer 'passed' from "
            "confidence or empty findings.\n"
            f"Task: {description[:2000]}\n"
            f"Acceptance criteria: {json.dumps(list(criteria)[:10], ensure_ascii=False)}"
        )[:4000]

    async def _materialize_task_review_evidence(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        task_result: Mapping[str, Any],
        expected_engine_id: str,
    ) -> list[dict[str, str]]:
        """Resolve the exact completed execution's persisted evidence payload."""
        attempt_id = str(task_result.get("execution_attempt_id") or "").strip()
        engine_id = str(task_result.get("engine_id") or "").strip()
        if not attempt_id or len(attempt_id) > 150:
            raise MissionTransitionRejected("review_source_execution_attempt_missing")
        if not engine_id or engine_id != str(expected_engine_id or "").strip():
            raise MissionTransitionRejected("review_source_executor_identity_mismatch")
        expected_refs = {
            str(value).strip()
            for value in (task_result.get("evidence_refs") or [])
            if str(value).strip()
        }
        if not expected_refs:
            raise MissionTransitionRejected("review_evidence_not_persisted")
        try:
            event = await self.store.find_event(
                mission_id=mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
                idempotency_key=f"{attempt_id}:evidence",
                event_type="engine.evidence.submitted",
                task_id=task_id,
            )
        except Exception as exc:
            raise MissionTransitionRejected("review_evidence_storage_unavailable") from exc
        if not isinstance(event, Mapping):
            raise MissionTransitionRejected("review_evidence_event_missing")
        if (
            event.get("scope_type") != "workspace"
            or event.get("workspace_id") != workspace_id
            or event.get("mission_id") != mission_id
            or event.get("task_id") != task_id
            or event.get("event_type") != "engine.evidence.submitted"
            or event.get("idempotency_key") != f"{attempt_id}:evidence"
            or str(event.get("actor_id") or "").strip() != engine_id
        ):
            raise MissionTransitionRejected("review_evidence_scope_mismatch")
        rows = event.get("evidence_refs")
        if not isinstance(rows, (list, tuple)):
            raise MissionTransitionRejected("review_evidence_payload_invalid")
        by_ref: dict[str, Mapping[str, Any]] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise MissionTransitionRejected("review_evidence_payload_invalid")
            ref = str(row.get("ref") or "").strip()
            if ref:
                if ref in by_ref:
                    raise MissionTransitionRejected("review_evidence_duplicate_reference")
                by_ref[ref] = row
        # task_result.evidence_refs is a bounded, accumulated projection. The
        # exact attempt's persisted evidence event is the canonical source, so
        # materialize from the event itself. Reference-only rows are omitted
        # rather than treated as reviewable content; if nothing materializes,
        # review fails closed.
        materialized: list[dict[str, str]] = []
        for ref, row in by_ref.items():
            body = str(row.get("snippet") or row.get("content") or "").strip()
            if not body:
                continue
            body = body[:2000]
            digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
            declared = str(row.get("snippet_sha256") or "").strip().lower()
            if declared and declared not in {digest, f"sha256:{digest}"}:
                raise MissionTransitionRejected("review_evidence_content_hash_mismatch")
            materialized.append({
                "ref": ref[:500],
                "title": str(row.get("title") or "")[:200],
                "source": str(row.get("source") or "")[:120],
                "url": str(row.get("url") or "")[:1000],
                "snippet": body,
                "evidence_sha256": digest,
            })
            if len(materialized) >= 8:
                break
        if not materialized:
            raise MissionTransitionRejected("review_evidence_content_missing")
        return materialized

    @staticmethod
    def _review_inputs(
        task_payload: Mapping[str, Any],
        task_result: Mapping[str, Any],
        *,
        task_id: str,
        capability: str,
        review_round: int,
        policy: Any,
        prior_review: Mapping[str, Any] | None = None,
        revision_context: Mapping[str, Any] | None = None,
        review_evidence: Sequence[Mapping[str, Any]] = (),
    ) -> dict[str, Any]:
        criteria = acceptance_criteria_from_task_payload(task_payload)
        evidence_refs = [
            str(ref).strip()[:500]
            for ref in (task_result.get("evidence_refs") or [])
            if str(ref).strip()
        ][:8]
        completed_findings = [
            str(value).strip()[:500]
            for value in (task_result.get("findings") or [])
            if str(value).strip()
        ][:8]
        raw_preview = task_payload.get("inputs_preview") or {}
        source_parts: list[str] = []
        if isinstance(raw_preview, Mapping):
            for key, limit in (
                ("brief", 3000),
                ("source_material", 6000),
                ("topic", 300),
                ("audience", 800),
                ("voice", 500),
            ):
                value = raw_preview.get(key)
                if isinstance(value, str) and value.strip():
                    source_parts.append(f"{key}: {value.strip()[:limit]}")
        prior_payload = {
            "round": prior_review.get("round") if isinstance(prior_review, Mapping) else None,
            "status": str((prior_review or {}).get("status") or "")[:32],
            "reason_codes": list((prior_review or {}).get("reason_codes") or [])[:8],
            "findings": list((prior_review or {}).get("findings") or [])[:5],
            "evidence_refs": list((prior_review or {}).get("evidence_refs") or [])[:5],
        }
        revision_payload = {
            "revision_round": (revision_context or {}).get("revision_round"),
            "source_review_round": (revision_context or {}).get("source_review_round"),
            "findings": list((revision_context or {}).get("findings") or [])[:5],
            "evidence_refs": list((revision_context or {}).get("evidence_refs") or [])[:5],
        }
        return {
            "contract": "director-task-review/v1",
            "task_id": task_id[:128],
            "capability": capability[:120],
            "review_round": review_round,
            "reviewed_result_digest": task_result_review_digest(task_result),
            "success_criteria": list(criteria)[:10],
            "completed_summary": str(task_result.get("summary") or "")[:2000],
            "completed_findings": completed_findings,
            "completed_evidence_refs": evidence_refs,
            "review_evidence": [
                {
                    "ref": str(item.get("ref") or "")[:500],
                    "title": str(item.get("title") or "")[:200],
                    "source": str(item.get("source") or "")[:120],
                    "url": str(item.get("url") or "")[:1000],
                    "snippet": str(item.get("snippet") or "")[:2000],
                    "evidence_sha256": str(item.get("evidence_sha256") or "")[:64],
                }
                for item in list(review_evidence)[:8]
                if isinstance(item, Mapping)
            ],
            "producer_provider": str(task_result.get("source_provider") or "")[:120],
            "producer_model": str(task_result.get("source_model") or "")[:160],
            "source_material": "\n\n".join(source_parts)[:6000],
            "review_policy": json.dumps(
                policy.to_dict() if hasattr(policy, "to_dict") else {},
                ensure_ascii=False,
                separators=(",", ":"),
            )[:2000],
            "prior_review": json.dumps(
                prior_payload, ensure_ascii=False, separators=(",", ":")
            )[:2000],
            "revision_context": json.dumps(
                revision_payload, ensure_ascii=False, separators=(",", ":")
            )[:2000],
            "instruction": (
                "Independently verify the persisted output. Challenge unsupported or "
                "contradicted claims with persisted evidence refs; never approve, "
                "publish, or execute externally."
            ),
        }

    def _compose_reviewer(
        self,
        *,
        mission_id: str,
        task_id: str,
        task_payload: Mapping[str, Any],
        assignment: Mapping[str, Any],
        review_round: int,
        estimated_tokens: int,
    ) -> dict[str, Any]:
        """Select a registered, explicitly review-capable workspace adapter.

        The task-level allowed_specialists list binds the task executor. Review
        is a separate governed boundary: only adapters that explicitly declare
        review_capabilities are candidates, and the persisted workspace policy
        is checked independently by spawn_agent and the registry's final invoke
        guard. This avoids silently widening the task executor's specialist
        roster and never bypasses workspace authorization.
        """
        executor_engine = str(assignment.get("engine_id") or "").strip()
        if not executor_engine:
            raise MissionTransitionRejected("task_review_requires_canonical_assignment")
        eligible: list[tuple[str, str]] = []
        for adapter in self.adapters.describe():
            if not isinstance(adapter, Mapping):
                continue
            engine_id = str(adapter.get("engine_id") or "").strip()
            if (
                not engine_id
                or engine_id == executor_engine
                or adapter.get("scope_type") != "workspace"
                or adapter.get("authority") != "none"
            ):
                continue
            registered_capabilities = {
                str(value).strip()
                for value in (adapter.get("capabilities") or [])
                if str(value).strip()
            }
            declared_review = {
                str(value).strip()
                for value in (adapter.get("review_capabilities") or [])
                if str(value).strip()
            }
            for capability in declared_review & registered_capabilities:
                if self.adapters.is_review_capable(engine_id, capability):
                    eligible.append((engine_id, capability))
        if not eligible:
            raise MissionTransitionRejected("review_blocked_no_authorized_reviewer")
        # Stable selection among genuine review adapters only. The separate
        # persisted workspace policy remains the permission source at spawn
        # and invoke; registry metadata alone never authorizes a reviewer.
        engine_id, capability = min(set(eligible))
        identity = f"{mission_id}|{task_id}|{engine_id}|{capability}|{review_round}"
        agent_id = "review-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]
        return {
            "agent_id": agent_id,
            "engine_id": engine_id,
            "capability": capability,
            "role": "reviewer",
            "estimated_tokens": max(100, min(3000, int(estimated_tokens))),
        }

    async def request_task_review(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        idempotency_key: str,
        correlation_id: str,
        explicit_required: bool = False,
        reviewer_estimated_tokens: int = 1500,
        director_id: str = "director",
    ) -> MissionRuntimeSnapshot:
        """Derive review depth and durably request an independent review.

        The task must have completed execution. When the derived policy needs no
        independent review this is a no-op: the existing operator-attested
        verification path remains the acceptance gate. When review is required
        but cannot be funded or composed, this fails closed.
        """
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        state = dict(current.state_snapshot or {})
        task_status = dict(state.get("task_status") or {})
        latest_review = self.state_machine._latest_review_record(state, task_id)
        if (
            latest_review is not None
            and latest_review.get("status") in {REVIEW_VERDICT_PASSED, REVIEW_VERDICT_CHALLENGED}
            and task_status.get(task_id) == "review_required"
        ):
            return current
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task_row:
            raise MissionTaskNotReady("canonical_workspace_task_not_found")
        task_payload = task_row.get("payload")
        task_payload = task_payload if isinstance(task_payload, Mapping) else {}
        task_results = state.get("task_results")
        task_result = (
            task_results.get(task_id) if isinstance(task_results, Mapping) else None
        )
        task_result = task_result if isinstance(task_result, Mapping) else {}
        confidence = task_result.get("confidence")
        uncertainty = (
            max(0.0, min(1.0, 1.0 - float(confidence)))
            if isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
            else 0.25
        )
        # Review depth is derived exclusively from the canonical persisted task.
        # Request/caller values must never be able to lower server-side scrutiny.
        payload_complexity = task_payload.get("complexity_score")
        if payload_complexity is not None and (
            not isinstance(payload_complexity, (int, float))
            or isinstance(payload_complexity, bool)
            or not math.isfinite(float(payload_complexity))
            or not 0.0 <= float(payload_complexity) <= 1.0
        ):
            raise ValueError("review_complexity_score_invalid")
        effective_complexity = (
            float(payload_complexity) if payload_complexity is not None else None
        )
        canonical_risk = str(task_payload.get("risk") or "low").strip().lower()
        depends_on = task_payload.get("depends_on")
        dependency_count = len(depends_on) if isinstance(depends_on, (list, tuple)) else 0
        # The request may raise its estimate, but cannot understate the minimum
        # budget reserved for an independent reviewer.
        estimated_tokens = max(1500, min(3000, int(reviewer_estimated_tokens)))
        policy = derive_review_policy(
            complexity_score=effective_complexity,
            risk_level=canonical_risk,
            uncertainty=uncertainty,
            task_count=max(1, len(current.task_ids)),
            dependency_count=dependency_count,
            budget_exhausted=self._mission_budget_exhausted(state, estimated_tokens),
            explicit_required=(
                explicit_required or task_payload.get("requires_independent_review") is True
            ),
        )
        if policy.depth == REVIEW_DEPTH_NONE:
            return current
        if policy.depth == REVIEW_DEPTH_BLOCKED:
            raise MissionTransitionRejected("review_budget_insufficient")
        if policy.depth != REVIEW_DEPTH_INDEPENDENT:
            raise MissionTransitionRejected("review_policy_invalid")
        rounds = state.get("task_revision_rounds")
        revision_round = (
            self.state_machine._safe_int(rounds.get(task_id, 0))
            if isinstance(rounds, Mapping)
            else 0
        )
        review_round = revision_round + 1
        revisions = state.get("task_revisions")
        revision_records = (
            revisions.get(task_id) if isinstance(revisions, Mapping) else None
        )
        revision_context = (
            revision_records[-1]
            if isinstance(revision_records, (list, tuple)) and revision_records
            else None
        )
        criteria = acceptance_criteria_from_task_payload(task_payload)

        if latest_review is not None and latest_review.get("status") == "pending":
            reviewer_ids = list(latest_review.get("reviewer_agent_ids") or [])
            if len(reviewer_ids) != 1:
                raise MissionTransitionRejected("task_review_reviewer_agents_invalid")
            reviewer_agent_id = str(reviewer_ids[0])
            reviewer = (state.get("agents") or {}).get(reviewer_agent_id)
            if not isinstance(reviewer, Mapping):
                raise MissionTransitionRejected("task_review_reviewer_not_persisted")
            contribution = reviewer.get("contribution")
            if not self._contribution_has_adapter_execution(contribution):
                raise MissionTransitionRejected("reviewer_execution_provenance_missing")
            derived, error = self._derive_review_from_contribution(
                contribution,
                task_payload=task_payload,
                task_result=task_result,
                review_round=int(latest_review.get("round") or review_round),
                policy=policy,
            )
            if error:
                raise MissionTransitionRejected(error)
            return await self._apply_derived_review(
                current,
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                review_round=int(latest_review.get("round") or review_round),
                reviewer_agent_id=reviewer_agent_id,
                reviewer_engine=str(reviewer.get("engine_id") or ""),
                derived=derived,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                director_id=director_id,
            )

        if task_status.get(task_id) != "completed":
            raise MissionTransitionRejected("task_must_complete_before_review")
        candidate = self._compose_reviewer(
            mission_id=mission_id,
            task_id=task_id,
            task_payload=task_payload,
            assignment=(state.get("task_assignments") or {}).get(task_id) or {},
            review_round=review_round,
            estimated_tokens=estimated_tokens,
        )
        review_evidence = await self._materialize_task_review_evidence(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            task_result=task_result,
            expected_engine_id=str((state.get("task_assignments") or {}).get(task_id, {}).get("engine_id") or ""),
        )
        latest = current
        existing_agent = (state.get("agents") or {}).get(candidate["agent_id"])
        if existing_agent is None:
            latest = await self.spawn_agent(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                agent_id=candidate["agent_id"],
                engine_id=candidate["engine_id"],
                capability=candidate["capability"],
                role=candidate["role"],
                estimated_tokens=candidate["estimated_tokens"],
                idempotency_key=f"{idempotency_key}:reviewer-spawn",
                correlation_id=correlation_id,
                director_id=director_id,
            )
        elif (
            str(existing_agent.get("role") or "").lower() != "reviewer"
            or str(existing_agent.get("task_id") or "") != task_id
            or str(existing_agent.get("engine_id") or "") != candidate["engine_id"]
            or str(existing_agent.get("capability") or "") != candidate["capability"]
        ):
            raise MissionRuntimeConflict("reviewer_agent_identity_conflict")

        existing_contribution = (
            existing_agent.get("contribution")
            if isinstance(existing_agent, Mapping)
            else None
        )
        wave_id: str | None = None
        if existing_agent is not None and self._contribution_has_adapter_execution(
            existing_contribution
        ):
            latest = current
            try:
                receipt = await self.store.find_worker_wave_by_idempotency_key(
                    workspace_id=workspace_id,
                    mission_id=mission_id,
                    idempotency_key=self._review_wave_prefix(
                        mission_id=mission_id,
                        task_id=task_id,
                        agent_id=candidate["agent_id"],
                        review_round=review_round,
                        idempotency_key=idempotency_key,
                    ),
                )
                wave_id = str((receipt or {}).get("wave_id") or "") or None
            except Exception:
                wave_id = None
        else:
            from .worker_loop import run_spawned_wave

            wave_prefix = self._review_wave_prefix(
                mission_id=mission_id,
                task_id=task_id,
                agent_id=candidate["agent_id"],
                review_round=review_round,
                idempotency_key=idempotency_key,
            )
            wave = await run_spawned_wave(
                self,
                mission_id=mission_id,
                workspace_id=workspace_id,
                agent_ids=[candidate["agent_id"]],
                objectives={
                    candidate["agent_id"]: self._review_objective(
                        task_payload, task_result, review_round, criteria
                    )
                },
                inputs_by_agent={
                    candidate["agent_id"]: self._review_inputs(
                        task_payload,
                        task_result,
                        task_id=task_id,
                        capability=candidate["capability"],
                        review_round=review_round,
                        policy=policy,
                        prior_review=latest_review,
                        revision_context=revision_context,
                        review_evidence=review_evidence,
                    )
                },
                idempotency_prefix=wave_prefix,
                correlation_id=correlation_id,
                timeout_seconds=120.0,
                director_id=director_id,
            )
            wave_id = str(wave.get("wave_id") or "") or None
            if str(wave.get("status") or "") != "completed":
                raise MissionTransitionRejected("reviewer_wave_not_completed")
            latest = await self.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )
        executed_agent = (latest.state_snapshot.get("agents") or {}).get(
            candidate["agent_id"]
        )
        executed_contribution = (
            executed_agent.get("contribution") if isinstance(executed_agent, Mapping) else None
        )
        if not self._contribution_has_adapter_execution(executed_contribution):
            raise MissionTransitionRejected("reviewer_execution_provenance_missing")
        derived, error = self._derive_review_from_contribution(
            executed_contribution,
            task_payload=task_payload,
            task_result=task_result,
            review_round=review_round,
            policy=policy,
        )
        if error:
            raise MissionTransitionRejected(error)
        requested = await self._commit(
            latest,
            event_type="task.review.required",
            idempotency_key=idempotency_key,
            actor_type="director",
            actor_id=director_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "review_policy": policy.to_dict(),
                "reviewer_agent_ids": [candidate["agent_id"]],
                "reviewer_wave_id": wave_id,
                "review_round": review_round,
                "requested_at": datetime.now(timezone.utc).isoformat(),
                "acceptance_criteria_count": len(criteria),
            },
        )
        return await self._apply_derived_review(
            requested,
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            review_round=review_round,
            reviewer_agent_id=candidate["agent_id"],
            reviewer_engine=candidate["engine_id"],
            derived=derived,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
            director_id=director_id,
        )

    @staticmethod
    def _review_wave_prefix(
        *, mission_id: str, task_id: str, agent_id: str, review_round: int, idempotency_key: str
    ) -> str:
        digest = hashlib.sha256(
            f"wave|{mission_id}|{task_id}|{agent_id}|{review_round}|{idempotency_key}".encode("utf-8")
        ).hexdigest()
        return f"review-wave:{digest[:48]}"

    def _derive_review_from_contribution(
        self,
        contribution: Any,
        *,
        task_payload: Mapping[str, Any],
        task_result: Mapping[str, Any],
        review_round: int,
        policy: Any,
    ) -> tuple[dict[str, Any] | None, str | None]:
        if not isinstance(contribution, Mapping):
            return None, "reviewer_execution_provenance_missing"
        if (
            contribution.get("status") != "completed"
            or contribution.get("authority") != "none"
            or contribution.get("side_effect_class") != "advisory_only"
        ):
            return None, "reviewer_contribution_not_advisory_complete"
        evidence_refs = [
            str(item.get("ref") or "").strip()
            for item in (contribution.get("evidence") or [])
            if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
        ]
        return derive_machine_review(
            contribution.get("review_result"),
            expected_result_digest=task_result_review_digest(task_result),
            expected_review_round=review_round,
            acceptance_criteria=acceptance_criteria_from_task_payload(task_payload),
            required_evidence_count=int(getattr(policy, "required_evidence_count", 1)),
            contribution_evidence_refs=evidence_refs,
        )

    async def _apply_derived_review(
        self,
        snapshot: MissionRuntimeSnapshot,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        review_round: int,
        reviewer_agent_id: str,
        reviewer_engine: str,
        derived: Mapping[str, Any],
        idempotency_key: str,
        correlation_id: str,
        director_id: str,
    ) -> MissionRuntimeSnapshot:
        verdict = str(derived.get("verdict") or "")
        challenge_id: str | None = None
        if verdict == REVIEW_VERDICT_CHALLENGED:
            findings = list(derived.get("findings") or [])
            challenge_id = f"review:{task_id}:{review_round}"[:128]
            await self.raise_challenge(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                actor_type="engine",
                actor_engine_id=reviewer_engine,
                reviewer_agent_id=reviewer_agent_id,
                challenge_id=challenge_id,
                claim_id=f"review:{task_id}:{review_round}:finding"[:128],
                challenge=(findings[0] if findings else "Independent review challenged the task.")[:2000],
                evidence_refs=list(derived.get("evidence_refs") or []),
                idempotency_key=f"review-challenge:{task_id}:{review_round}"[:120],
                correlation_id=correlation_id,
                round_number=review_round,
            )
        return await self.record_task_review(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            reviewer_agent_id=reviewer_agent_id,
            verdict=verdict,
            reason_codes=list(derived.get("reason_codes") or []),
            findings=list(derived.get("findings") or []),
            evidence_refs=list(derived.get("evidence_refs") or []),
            challenge_id=challenge_id,
            review_result=dict(derived),
            idempotency_key=f"review-record:{task_id}:{review_round}"[:120],
            correlation_id=correlation_id,
            actor_type="engine",
            actor_id=reviewer_engine,
        )

    async def record_task_review(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        reviewer_agent_id: str,
        verdict: str,
        reason_codes: Sequence[str],
        findings: Sequence[str],
        evidence_refs: Sequence[str],
        idempotency_key: str,
        correlation_id: str,
        challenge_id: str | None = None,
        review_result: Mapping[str, Any] | None = None,
        actor_type: str = "operator",
        actor_id: str = "director",
    ) -> MissionRuntimeSnapshot:
        """Record a review verdict backed by persisted reviewer execution evidence."""
        verdict = str(verdict or "").strip().lower()
        if verdict not in {"passed", "challenged"}:
            raise MissionTransitionRejected("task_review_verdict_invalid")
        reviewer_agent_id = str(reviewer_agent_id or "").strip()
        if not reviewer_agent_id:
            raise MissionTransitionRejected("task_review_reviewer_agent_required")
        actor_type = str(actor_type or "").strip().lower()
        actor_id = str(actor_id or "").strip()
        if actor_type not in {"engine", "operator"} or not actor_id:
            raise MissionTransitionRejected("task_review_actor_invalid")
        refs = [
            {"ref": str(ref).strip()[:200]}
            for ref in evidence_refs
            if str(ref).strip()
        ][:5]
        if not refs:
            raise MissionTransitionRejected("task_review_evidence_required")
        if verdict == "challenged" and not str(challenge_id or "").strip():
            raise MissionTransitionRejected("task_review_challenge_required")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        state = dict(current.state_snapshot or {})
        latest = self.state_machine._latest_review_record(state, task_id)
        if latest is None or latest.get("status") != "pending":
            raise MissionTransitionRejected("task_review_not_pending")
        if reviewer_agent_id not in (latest.get("reviewer_agent_ids") or []):
            raise MissionTransitionRejected("task_review_reviewer_not_authorized")
        reviewer = (state.get("agents") or {}).get(reviewer_agent_id)
        if not isinstance(reviewer, Mapping):
            raise MissionTransitionRejected("task_review_reviewer_not_persisted")
        reviewer_engine = str(reviewer.get("engine_id") or "").strip()
        reviewer_capability = str(reviewer.get("capability") or "").strip()
        if not self.adapters.is_review_capable(reviewer_engine, reviewer_capability):
            raise MissionTransitionRejected("task_review_reviewer_capability_not_review_capable")
        if actor_type == "engine" and actor_id != reviewer_engine:
            raise MissionTransitionRejected("task_review_engine_identity_mismatch")
        contribution = reviewer.get("contribution")
        if not self._contribution_has_adapter_execution(contribution):
            raise MissionTransitionRejected(
                "task_review_requires_persisted_adapter_execution"
            )
        persisted_refs = {
            str(item.get("ref") or "").strip()
            for item in (
                contribution.get("evidence") if isinstance(contribution, Mapping) else []
            ) or []
            if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
        }
        if any(item["ref"] not in persisted_refs for item in refs):
            raise MissionTransitionRejected("task_review_evidence_not_persisted_by_reviewer")
        payload: dict[str, Any] = {
            "reviewer_agent_id": reviewer_agent_id,
            "verdict": verdict,
            "reason_codes": [str(value).strip()[:120] for value in reason_codes if str(value).strip()][:8],
            "findings": [str(value).strip()[:1000] for value in findings if str(value).strip()][:5],
            "challenge_id": str(challenge_id or "").strip(),
            "review_result": normalize_review_result(review_result),
            "reviewed_at": datetime.now(timezone.utc).isoformat(),
        }
        if actor_type == "operator":
            payload["review_provenance"] = "operator_attested_review"
            payload["review_attested_by"] = actor_id
        return await self._commit(
            current,
            event_type="task.review.recorded",
            idempotency_key=idempotency_key,
            actor_type=actor_type,
            actor_id=actor_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload=payload,
            evidence_refs=refs,
        )

    async def request_task_revision(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        idempotency_key: str,
        correlation_id: str,
        actor_id: str = "director",
        actor_type: str = "director",
    ) -> MissionRuntimeSnapshot:
        """Route an evidence-backed review finding back for one bounded revision."""
        actor_type = str(actor_type or "").strip().lower()
        if actor_type not in {"director", "operator"} or not str(actor_id or "").strip():
            raise MissionTransitionRejected("task_revision_requires_director_or_operator")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        state = dict(current.state_snapshot or {})
        latest = self.state_machine._latest_review_record(state, task_id)
        if latest is None or latest.get("status") != "challenged":
            raise MissionTransitionRejected("task_revision_requires_challenged_review")
        return await self._commit(
            current,
            event_type="task.revision.requested",
            idempotency_key=idempotency_key,
            actor_type=actor_type,
            actor_id=actor_id,
            correlation_id=correlation_id,
            task_id=task_id,
            payload={
                "requested_at": datetime.now(timezone.utc).isoformat(),
                "idempotency_key": str(idempotency_key)[:128],
            },
        )

    @staticmethod
    def _revision_objective(
        task_payload: Mapping[str, Any],
        task_result: Mapping[str, Any],
        review: Mapping[str, Any],
        revision: Mapping[str, Any],
    ) -> str:
        description = str(
            task_payload.get("description") or task_payload.get("title") or ""
        ).strip()
        findings = list(review.get("findings") or [])[:5]
        return (
            f"Bounded revision round {int(revision.get('revision_round') or 0)} for task "
            f"{str(task_payload.get('id') or '')[:128]}.\n"
            "You are the original executor. Revise only the persisted completed output to "
            "address the reviewer's evidence-backed findings. Do not publish, execute "
            "external actions, approve, or verify the task.\n"
            f"Task: {description[:2000]}\n"
            f"Reviewer findings: {json.dumps(findings, ensure_ascii=False)}"
        )[:4000]

    @staticmethod
    def _revision_inputs(
        task_payload: Mapping[str, Any],
        task_result: Mapping[str, Any],
        review: Mapping[str, Any],
        revision: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "contract": "director-task-revision/v1",
            "revision_round": int(revision.get("revision_round") or 0),
            "source_review_round": int(review.get("round") or 0),
            "review_findings": list(review.get("findings") or [])[:5],
            "review_reason_codes": list(review.get("reason_codes") or [])[:8],
            "review_evidence_refs": list(review.get("evidence_refs") or [])[:5],
            "prior_summary": str(task_result.get("summary") or "")[:2000],
            "success_criteria": list(
                acceptance_criteria_from_task_payload(task_payload)
            )[:10],
            "instruction": (
                "Correct the persisted output using only the reviewer findings and "
                "evidence refs. Preserve all unrelated content and return a bounded "
                "advisory revision."
            ),
        }

    async def execute_task_revision(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        idempotency_key: str,
        correlation_id: str,
        operator_id: str,
        approved_at: datetime | None = None,
        estimated_tokens: int = 1800,
        timeout_seconds: float | None = None,
    ) -> tuple[MissionRuntimeSnapshot, EngineContribution | None]:
        """Record and dispatch one bounded revision through the original executor.

        The writer revision uses the canonical approved-task execution path so the
        revised output becomes the persisted task result. Worker-wave execution is
        advisory-only and cannot replace canonical output. Re-review remains a
        separate worker-wave reviewer execution.
        """
        operator_id = str(operator_id or "").strip()
        if not operator_id:
            raise MissionTransitionRejected("task_revision_operator_identity_required")
        approved_at = approved_at or datetime.now(timezone.utc)
        estimated_tokens = max(100, min(3000, int(estimated_tokens)))
        if timeout_seconds is not None:
            timeout_seconds = max(1.0, min(120.0, float(timeout_seconds)))
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        state = dict(current.state_snapshot or {})
        task_status = str((state.get("task_status") or {}).get(task_id) or "")
        revision_records = (state.get("task_revisions") or {}).get(task_id) or []
        latest_revision = revision_records[-1] if revision_records else {}

        async def _dispatch_re_review() -> MissionRuntimeSnapshot:
            return await self.request_task_review(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                idempotency_key=f"{idempotency_key}:re-review",
                correlation_id=correlation_id,
                reviewer_estimated_tokens=1500,
                director_id=operator_id,
            )

        if task_status == "completed":
            if latest_revision.get("idempotency_key") == idempotency_key:
                return await _dispatch_re_review(), None
            return current, None
        if task_status not in {
            "review_required", "revision_requested", "approval_required", "approved"
        }:
            raise MissionTransitionRejected("task_revision_state_invalid")
        if (
            task_status == "review_required"
            and latest_revision.get("idempotency_key") == idempotency_key
        ):
            return current, None
        latest_review = self.state_machine._latest_review_record(state, task_id)
        if latest_review is None or latest_review.get("status") != REVIEW_VERDICT_CHALLENGED:
            raise MissionTransitionRejected("task_revision_requires_challenged_review")
        task_row = await self.store.get_workspace_task(
            task_id=task_id, workspace_id=workspace_id, mission_id=mission_id
        )
        if not task_row:
            raise MissionTaskNotReady("canonical_workspace_task_not_found")
        task_payload = task_row.get("payload")
        task_payload = task_payload if isinstance(task_payload, Mapping) else {}
        task_result = ((state.get("task_results") or {}).get(task_id) or {})
        task_result = task_result if isinstance(task_result, Mapping) else {}

        if task_status == "review_required":
            current = await self.request_task_revision(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                idempotency_key=idempotency_key,
                correlation_id=correlation_id,
                actor_id=operator_id,
                actor_type="operator",
            )
            state = dict(current.state_snapshot or {})
            task_status = str((state.get("task_status") or {}).get(task_id) or "")

        if task_status == "revision_requested":
            assignment = (state.get("task_assignments") or {}).get(task_id) or {}
            engine_id = str(assignment.get("engine_id") or "").strip()
            capability = str(assignment.get("capability") or "").strip()
            if not engine_id or not capability:
                raise MissionTransitionRejected("task_revision_executor_assignment_missing")
            current = await self.reassign_task(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                engine_id=engine_id,
                capability=capability,
                idempotency_key=f"{idempotency_key}:reassign",
                correlation_id=correlation_id,
            )
            state = dict(current.state_snapshot or {})
            task_status = str((state.get("task_status") or {}).get(task_id) or "")

        if task_status == "approval_required":
            current = await self.approve_task(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                operator_id=operator_id,
                approved_at=approved_at,
                idempotency_key=f"{idempotency_key}:approval",
                correlation_id=correlation_id,
            )
            state = dict(current.state_snapshot or {})
            task_status = str((state.get("task_status") or {}).get(task_id) or "")

        if task_status != "approved":
            raise MissionTransitionRejected("task_revision_not_approved")
        assignment = (state.get("task_assignments") or {}).get(task_id) or {}
        engine_id = str(assignment.get("engine_id") or "").strip()
        capability = str(assignment.get("capability") or "").strip()
        revisions = (state.get("task_revisions") or {}).get(task_id) or []
        revision = revisions[-1] if revisions else {}
        contribution = await self.execute_approved_task(
            mission_id=mission_id,
            workspace_id=workspace_id,
            task_id=task_id,
            engine_id=engine_id,
            objective=self._revision_objective(
                task_payload, task_result, latest_review, revision
            ),
            inputs=self._revision_inputs(
                task_payload, task_result, latest_review, revision
            ),
            idempotency_prefix=f"{idempotency_key}:execute",
            correlation_id=correlation_id,
            estimated_tokens=estimated_tokens,
            timeout_seconds=timeout_seconds,
            operator_id=operator_id,
        )
        re_review = await _dispatch_re_review()
        return re_review, contribution

    async def raise_challenge(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        actor_engine_id: str | None = None,
        actor_id: str | None = None,
        actor_type: str = "engine",
        challenge_id: str,
        claim_id: str,
        challenge: str,
        evidence_refs: Sequence[str],
        idempotency_key: str,
        correlation_id: str,
        round_number: int = 0,
        reviewer_agent_id: str | None = None,
    ) -> MissionRuntimeSnapshot:
        """Record an engine- or operator-attested advisory challenge."""
        challenge_id = str(challenge_id or "").strip()
        claim_id = str(claim_id or "").strip()
        challenge = str(challenge or "").strip()
        if not challenge_id or len(challenge_id) > 128:
            raise MissionTransitionRejected("challenge_id_invalid")
        if not claim_id or len(claim_id) > 128:
            raise MissionTransitionRejected("challenge_claim_id_invalid")
        if not challenge or len(challenge) > 2000:
            raise MissionTransitionRejected("challenge_text_invalid")
        refs = [
            {"ref": str(ref).strip()[:200]}
            for ref in evidence_refs
            if str(ref).strip()
        ][:5]
        if not refs:
            raise MissionTransitionRejected("challenge_evidence_required")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        if task_id not in current.task_ids:
            raise MissionTransitionRejected("challenge_task_not_in_mission")
        actor_type = str(actor_type or "").strip().lower()
        reviewer_agent_id = str(reviewer_agent_id or "").strip()
        if actor_type == "engine":
            identity = str(actor_engine_id or "").strip()
            assignment = (current.state_snapshot.get("task_assignments") or {}).get(task_id) or {}
            if not identity:
                raise MissionTransitionRejected("challenge_engine_assignment_mismatch")
            if assignment.get("engine_id") != identity:
                reviewer = (current.state_snapshot.get("agents") or {}).get(reviewer_agent_id)
                if (
                    not reviewer_agent_id
                    or not isinstance(reviewer, Mapping)
                    or str(reviewer.get("role") or "").lower() != "reviewer"
                    or str(reviewer.get("task_id") or "") != task_id
                    or str(reviewer.get("engine_id") or "") != identity
                    or str(reviewer.get("status") or "") not in {"running", "completed"}
                    or str(assignment.get("engine_id") or "") == identity
                ):
                    raise MissionTransitionRejected("challenge_engine_assignment_mismatch")
        elif actor_type == "operator":
            identity = str(actor_id or "").strip()
            if not identity:
                raise MissionTransitionRejected("challenge_operator_identity_required")
            if actor_engine_id:
                raise MissionTransitionRejected("operator_challenge_cannot_claim_engine_identity")
            reviewer_agent_id = ""
        else:
            raise MissionTransitionRejected("challenge_actor_type_invalid")
        return await self._commit(
            current,
            event_type="engine.challenge.raised",
            idempotency_key=idempotency_key,
            actor_type=actor_type,
            actor_id=identity,
            correlation_id=correlation_id,
            task_id=task_id,
            message_id=challenge_id,
            thread_id=f"task:{task_id}",
            round_number=round_number,
            payload={
                "challenge_id": challenge_id,
                "claim_id": claim_id,
                "challenge": challenge,
                "evidence_refs": [item["ref"] for item in refs],
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "provenance": (
                    "independent_reviewer_attested" if reviewer_agent_id
                    else "engine_attested" if actor_type == "engine"
                    else "operator_attested"
                ),
                "reviewer_agent_id": reviewer_agent_id or None,
            },
            evidence_refs=refs,
        )

    async def detect_disagreement(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        disagreement_id: str,
        summary: str,
        claim_ids: Sequence[str],
        positions: Mapping[str, Mapping[str, Any]],
        evidence_refs: Sequence[str],
        actor_id: str,
        idempotency_key: str,
        correlation_id: str,
        task_id: str | None = None,
        detected_by_engine_id: str | None = None,
        actor_type: str | None = None,
        round_number: int = 0,
    ) -> MissionRuntimeSnapshot:
        """Record a structured, advisory disagreement with explicit attestation."""
        disagreement_id = str(disagreement_id or "").strip()
        summary = str(summary or "").strip()
        if not disagreement_id or len(disagreement_id) > 128:
            raise MissionTransitionRejected("disagreement_id_invalid")
        if not summary or len(summary) > 2000:
            raise MissionTransitionRejected("disagreement_summary_invalid")
        normalized_claims = [
            str(item).strip()[:128]
            for item in claim_ids
            if str(item).strip()
        ]
        if not normalized_claims:
            raise MissionTransitionRejected("disagreement_claim_ids_required")
        if len(normalized_claims) > 5:
            raise MissionTransitionRejected("disagreement_claim_limit_exceeded")
        if not isinstance(positions, Mapping) or not positions:
            raise MissionTransitionRejected("disagreement_positions_required")
        if len(positions) > 4:
            raise MissionTransitionRejected("disagreement_position_limit_exceeded")
        normalized_positions: dict[str, dict[str, Any]] = {}
        for engine_id, position in positions.items():
            engine_key = str(engine_id or "").strip()
            if not engine_key or not isinstance(position, Mapping):
                raise MissionTransitionRejected("disagreement_position_invalid")
            position_text = str(position.get("position") or "").strip()
            if not position_text:
                raise MissionTransitionRejected("disagreement_position_text_required")
            refs_raw = position.get("evidence_refs") or []
            if not isinstance(refs_raw, (list, tuple)):
                raise MissionTransitionRejected("disagreement_position_evidence_invalid")
            refs = [
                str(ref).strip()[:200]
                for ref in refs_raw
                if str(ref).strip()
            ]
            if not refs:
                raise MissionTransitionRejected("disagreement_position_evidence_required")
            if len(refs) > 5:
                raise MissionTransitionRejected("disagreement_position_evidence_limit_exceeded")
            normalized_positions[engine_key[:128]] = {
                "position": position_text[:2000],
                "evidence_refs": refs,
            }
        refs = [
            {"ref": str(ref).strip()[:200]}
            for ref in evidence_refs
            if str(ref).strip()
        ][:8]
        if not refs and not any(item["evidence_refs"] for item in normalized_positions.values()):
            raise MissionTransitionRejected("disagreement_evidence_required")

        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        if task_id is not None and task_id not in current.task_ids:
            raise MissionTransitionRejected("disagreement_task_not_in_mission")
        if detected_by_engine_id:
            if actor_type not in {None, "engine"}:
                raise MissionTransitionRejected("disagreement_engine_actor_type_mismatch")
            if not task_id:
                raise MissionTransitionRejected("disagreement_engine_requires_task_scope")
            assignment = (current.state_snapshot.get("task_assignments") or {}).get(task_id) or {}
            if assignment.get("engine_id") != detected_by_engine_id:
                raise MissionTransitionRejected("disagreement_engine_assignment_mismatch")
            resolved_actor_type = "engine"
            resolved_actor_id = str(detected_by_engine_id).strip()
            if actor_id and str(actor_id).strip() not in {resolved_actor_id}:
                raise MissionTransitionRejected("disagreement_engine_actor_identity_mismatch")
        else:
            resolved_actor_type = str(actor_type or "director").strip().lower()
            if resolved_actor_type not in {"director", "operator"}:
                raise MissionTransitionRejected("disagreement_actor_type_invalid")
            resolved_actor_id = str(actor_id or "").strip()
            if not resolved_actor_id:
                raise MissionTransitionRejected("disagreement_actor_identity_required")

        return await self._commit(
            current,
            event_type="engine.disagreement.detected",
            idempotency_key=idempotency_key,
            actor_type=resolved_actor_type,
            actor_id=resolved_actor_id,
            correlation_id=correlation_id,
            task_id=task_id,
            message_id=disagreement_id,
            thread_id=f"disagreement:{disagreement_id}",
            round_number=round_number,
            payload={
                "disagreement_id": disagreement_id,
                "summary": summary,
                "claim_ids": normalized_claims,
                "positions": normalized_positions,
                "evidence_refs": [item["ref"] for item in refs],
                "recorded_at": datetime.now(timezone.utc).isoformat(),
                "provenance": "structured",
            },
            evidence_refs=refs,
        )

    async def request_handoff(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        operator_id: str,
        actor_engine_id: str,
        to_engine_id: str,
        reason: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        """Record a workspace operator's request to transfer engine ownership.

        The authenticated human operator is the journal actor; the source and
        recipient engine identities are recorded separately. The request only
        marks a pending handoff; acceptance remains a separate operator action,
        and transferred work requires fresh operator approval. No adapter runs.
        """
        operator_id = str(operator_id or "").strip()
        actor_engine_id = str(actor_engine_id or "").strip()
        to_engine_id = str(to_engine_id or "").strip()
        if not operator_id:
            raise MissionTransitionRejected("handoff_operator_identity_required")
        if not actor_engine_id or not to_engine_id:
            raise MissionTransitionRejected("handoff_engine_identity_required")
        if actor_engine_id == to_engine_id:
            raise MissionTransitionRejected("handoff_recipient_must_differ")
        reason = str(reason or "").strip()
        if not reason:
            raise MissionTransitionRejected("handoff_reason_required")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        state = dict(current.state_snapshot or {})
        prior = await self.store.find_event(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            idempotency_key=idempotency_key,
            event_type="task.handoff.requested",
            task_id=task_id,
        )
        if prior is not None:
            prior_payload = prior.get("payload") or {}
            if (
                prior.get("actor_type") != "operator"
                or prior.get("actor_id") != operator_id
                or prior.get("recipient_id") != to_engine_id
                or str(prior_payload.get("from_engine") or "") != actor_engine_id
                or str(prior_payload.get("reason") or "") != reason[:1000]
            ):
                raise MissionRuntimeConflict("handoff_idempotency_key_already_used")
            return current
        task_status = (state.get("task_status") or {}).get(task_id)
        if task_status != "executing":
            raise MissionTransitionRejected("task_must_be_executing_before_handoff")
        assignment = (state.get("task_assignments") or {}).get(task_id) or {}
        if assignment.get("engine_id") != actor_engine_id:
            raise MissionTransitionRejected("handoff_request_engine_assignment_mismatch")
        capability = str(assignment.get("capability") or "")
        try:
            recipient = self.adapters.get(to_engine_id)
        except KeyError as exc:
            raise MissionTransitionRejected("handoff_recipient_engine_unavailable") from exc
        if capability not in recipient.capabilities:
            raise MissionTransitionRejected("handoff_recipient_capability_unavailable")
        pending = (state.get("pending_handoffs") or {}).get(task_id)
        if pending:
            if pending == to_engine_id:
                return current
            raise MissionRuntimeConflict("handoff_already_pending")
        return await self._commit(
            current,
            event_type="task.handoff.requested",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=operator_id,
            correlation_id=correlation_id,
            task_id=task_id,
            recipient_type="engine",
            recipient_id=to_engine_id,
            payload={
                "from_engine": actor_engine_id,
                "to_engine": to_engine_id,
                "reason": reason[:1000],
            },
        )

    async def accept_handoff(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        operator_id: str,
        actor_engine_id: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        """Record operator acceptance of a pending engine ownership transfer.

        The authenticated human is the journal actor and the recipient engine is
        separately recorded. Ownership changes only after this operator action;
        the task returns to ``approval_required`` and no adapter is invoked.
        """
        operator_id = str(operator_id or "").strip()
        actor_engine_id = str(actor_engine_id or "").strip()
        if not operator_id:
            raise MissionTransitionRejected("handoff_operator_identity_required")
        if not actor_engine_id:
            raise MissionTransitionRejected("handoff_engine_identity_required")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        prior = await self.store.find_event(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            idempotency_key=idempotency_key,
            event_type="task.handoff.accepted",
            task_id=task_id,
        )
        if prior is not None:
            if (
                prior.get("actor_type") != "operator"
                or prior.get("actor_id") != operator_id
                or prior.get("recipient_id") != actor_engine_id
                or str((prior.get("payload") or {}).get("engine_id") or "") != actor_engine_id
            ):
                raise MissionRuntimeConflict("handoff_idempotency_key_already_used")
            return current
        state = dict(current.state_snapshot or {})
        pending = (state.get("pending_handoffs") or {}).get(task_id)
        if not pending:
            raise MissionTransitionRejected("handoff_not_pending")
        if pending != actor_engine_id:
            raise MissionRuntimeConflict("handoff_recipient_mismatch")
        assignment = (state.get("task_assignments") or {}).get(task_id) or {}
        capability = str(assignment.get("capability") or "")
        try:
            recipient = self.adapters.get(actor_engine_id)
        except KeyError as exc:
            raise MissionTransitionRejected("handoff_recipient_engine_unavailable") from exc
        if capability and capability not in recipient.capabilities:
            raise MissionTransitionRejected("handoff_recipient_capability_unavailable")
        return await self._commit(
            current,
            event_type="task.handoff.accepted",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=operator_id,
            correlation_id=correlation_id,
            task_id=task_id,
            recipient_type="engine",
            recipient_id=actor_engine_id,
            payload={"engine_id": actor_engine_id},
        )

    async def ask_engine(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        task_id: str,
        actor_engine_id: str,
        recipient_engine_id: str,
        question: str,
        message_id: str,
        idempotency_key: str,
        correlation_id: str,
        round_number: int,
        context: str = "",
        recipient_capability: str | None = None,
        recipient_inputs: Mapping[str, Any] | None = None,
    ) -> MissionRuntimeSnapshot:
        if actor_engine_id == recipient_engine_id:
            raise MissionTransitionRejected("engine_cannot_question_itself")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        assignment = (current.state_snapshot.get("task_assignments") or {}).get(task_id) or {}
        capability = str(assignment.get("capability") or "")
        if assignment.get("engine_id") != actor_engine_id:
            raise MissionTransitionRejected("question_actor_does_not_own_task")
        target_capability = str(recipient_capability or capability)
        prior_question = await self.store.find_event_by_message_id(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            event_type="engine.question.asked",
            message_id=message_id,
        )
        if prior_question:
            prior_payload = prior_question.get("payload") or {}
            if (
                prior_question.get("actor_id") != actor_engine_id
                or prior_question.get("recipient_id") != recipient_engine_id
                or str(prior_question.get("task_id") or "") != str(task_id)
                or int(prior_question.get("round_number") or 0) != int(round_number)
                or str(prior_payload.get("question") or "") != question[:2000]
                or str(prior_payload.get("context") or "") != context[:4000]
                or str(prior_payload.get("recipient_capability") or "") != target_capability
                or prior_payload.get("recipient_inputs") != self._bounded_input_mapping(recipient_inputs)
            ):
                raise MissionRuntimeConflict("engine_question_message_id_already_used")
            return current
        actor = self.adapters.get(actor_engine_id)
        recipient = self.adapters.get(recipient_engine_id)
        if capability not in actor.capabilities or target_capability not in recipient.capabilities:
            raise MissionTransitionRejected("question_recipient_capability_unavailable")
        return await self._commit(
            current,
            event_type="engine.question.asked",
            idempotency_key=idempotency_key,
            actor_type="engine",
            actor_id=actor_engine_id,
            correlation_id=correlation_id,
            task_id=task_id,
            recipient_type="engine",
            recipient_id=recipient_engine_id,
            message_id=message_id,
            thread_id=f"task:{task_id}",
            round_number=round_number,
            payload={
                "question": question[:2000],
                "context": context[:4000],
                "recipient_capability": target_capability,
                "recipient_inputs": self._bounded_input_mapping(recipient_inputs),
            },
        )

    async def answer_engine_question(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        question_message_id: str,
        answer_message_id: str,
        correlation_id: str,
        idempotency_prefix: str,
    ) -> EngineContribution:
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        pending = (current.state_snapshot.get("pending_questions") or {}).get(question_message_id)
        question_event = await self.store.find_event_by_message_id(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            event_type="engine.question.asked",
            message_id=question_message_id,
        )
        if not question_event:
            raise MissionTaskNotReady("persisted_engine_question_event_missing")
        question_payload = question_event.get("payload") or {}
        question_text = str(question_payload.get("question") or "").strip()
        if not question_text:
            raise MissionTaskNotReady("persisted_engine_question_text_missing")
        if (
            not answer_message_id
            or len(answer_message_id) > 128
            or answer_message_id == question_message_id
        ):
            raise MissionTransitionRejected("engine_answer_message_id_invalid")

        task_id = str((pending or {}).get("task_id") or question_event.get("task_id") or "")
        if not task_id:
            raise MissionTaskNotReady("engine_question_requires_task_scope")
        asker_id = str((pending or {}).get("from_engine") or question_event.get("actor_id") or "")
        recipient_id = str((pending or {}).get("to_engine") or question_event.get("recipient_id") or "")
        if not asker_id or not recipient_id:
            raise MissionTaskNotReady("engine_question_participants_missing")
        assignment = (current.state_snapshot.get("task_assignments") or {}).get(task_id) or {}
        assigned_capability = str(assignment.get("capability") or "")
        recipient_capability = str(
            (pending or {}).get("recipient_capability")
            or question_payload.get("recipient_capability")
            or assigned_capability
        )

        answer_key = f"{idempotency_prefix}:answer"
        existing_answer = await self.store.find_event_by_message_id(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            event_type="engine.answer.received",
            message_id=answer_message_id,
        )
        if not existing_answer:
            existing_answer = await self.store.find_event(
                mission_id=mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
                idempotency_key=answer_key,
                event_type="engine.answer.received",
                task_id=task_id,
            )
        if existing_answer:
            existing_payload = existing_answer.get("payload") or {}
            if (
                str(existing_answer.get("task_id") or "") != task_id
                or str(existing_payload.get("in_reply_to") or "") != question_message_id
            ):
                raise MissionRuntimeConflict("engine_answer_message_id_already_used")
            return self._replayed_answer_contribution(
                existing_answer,
                mission_id=mission_id,
                workspace_id=workspace_id,
                capability=recipient_capability,
            )

        if self.execution_authority is not None:
            await self.execution_authority.require_mission(
                mission_id=mission_id,
                workspace_id=workspace_id,
                task_id=task_id,
                mode="advisory",
            )

        dispatch_key = f"{idempotency_prefix}:dispatching"
        dispatch_message_id = self._dispatch_message_id(answer_message_id)
        prior_dispatch = await self.store.find_event_by_message_id(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            event_type="engine.answer.dispatching",
            message_id=dispatch_message_id,
        )
        if not prior_dispatch:
            prior_dispatch = await self.store.find_event(
                mission_id=mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
                idempotency_key=dispatch_key,
                event_type="engine.answer.dispatching",
                task_id=task_id,
            )
        if not pending:
            if prior_dispatch:
                dispatch_payload = prior_dispatch.get("payload") or {}
                if str(dispatch_payload.get("in_reply_to") or "") != question_message_id:
                    raise MissionRuntimeConflict("engine_answer_message_id_already_used")
                raise MissionTaskNotReady("engine_answer_outcome_unknown")
            raise MissionTaskNotReady("engine_question_not_pending")
        if prior_dispatch:
            dispatch_payload = prior_dispatch.get("payload") or {}
            if str(dispatch_payload.get("in_reply_to") or "") != question_message_id:
                raise MissionRuntimeConflict("engine_answer_message_id_already_used")
            raise MissionTaskNotReady("engine_answer_outcome_unknown")

        recipient = self.adapters.get(recipient_id)
        if recipient_capability not in recipient.capabilities:
            raise MissionTransitionRejected("answer_engine_capability_unavailable")
        self.state_machine.ensure_budget_available(
            current,
            estimated_tokens=1800,
            estimated_provider_calls=1,
        )

        context = MissionTaskContext(
            task_id=task_id,
            mission_id=mission_id,
            workspace_id=workspace_id,
            capability=recipient_capability,
            objective=question_text,
            inputs={
                **self._bounded_input_mapping(question_payload.get("recipient_inputs")),
                "topic": question_text,
                "context": str(question_payload.get("context") or "")[:4000],
            },
            correlation_id=correlation_id,
            attempt_id=idempotency_prefix,
            timeout_seconds=self.default_timeout_seconds,
        )
        # Do not persist the at-most-once dispatch claim until a shared slot exists.
        capacity_lease = await self.adapters.reserve_capacity(recipient_id, context)
        try:
            current, replayed = await self._commit_with_replay(
                current,
                event_type="engine.answer.dispatching",
                idempotency_key=dispatch_key,
                actor_type="engine",
                actor_id=recipient_id,
                correlation_id=correlation_id,
                task_id=task_id,
                recipient_type="engine",
                recipient_id=asker_id,
                message_id=dispatch_message_id,
                thread_id=f"task:{task_id}",
                round_number=int((pending or {}).get("round") or 0),
                payload={
                    "answer_message_id": answer_message_id,
                    "in_reply_to": question_message_id,
                    "capability": recipient_capability,
                },
            )
        except Exception:
            await self.adapters.release_capacity(capacity_lease)
            raise
        if replayed:
            await self.adapters.release_capacity(capacity_lease)
            raise MissionTaskNotReady("engine_answer_dispatch_already_committed")

        contribution = await asyncio.wait_for(
            self.adapters.invoke(
                recipient_id, context, capacity_lease=capacity_lease
            ),
            timeout=context.timeout_seconds,
        )
        refs = self._evidence_refs(contribution)
        if refs:
            current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
            await self._commit(
                current,
                event_type="engine.evidence.submitted",
                idempotency_key=f"{idempotency_prefix}:evidence",
                actor_type="engine",
                actor_id=recipient_id,
                correlation_id=correlation_id,
                task_id=task_id,
                evidence_refs=refs,
                payload={"evidence_count": len(refs), "in_reply_to": question_message_id},
            )

        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        await self._commit(
            current,
            event_type="engine.answer.received",
            idempotency_key=answer_key,
            actor_type="engine",
            actor_id=recipient_id,
            correlation_id=correlation_id,
            task_id=task_id,
            recipient_type="engine",
            recipient_id=asker_id,
            message_id=answer_message_id,
            thread_id=f"task:{task_id}",
            round_number=int((pending or {}).get("round") or 0),
            payload={
                "in_reply_to": question_message_id,
                "answer": contribution.summary[:4000],
                "status": contribution.status,
                "capability": recipient_capability,
                "findings": self._bounded_texts(contribution.findings),
                "recommendations": self._bounded_texts(contribution.recommendations),
                "limitations": self._bounded_texts(contribution.limitations),
                "confidence": contribution.confidence,
                "evidence_refs": [item["ref"] for item in refs],
                **self._usage_metadata(contribution),
            },
        )
        return contribution

    async def reconcile_engine_question(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        question_message_id: str,
        resolution: str,
        operator_id: str,
        reason: str,
        correlation_id: str,
        idempotency_key: str,
        answer: str = "",
        timeout_at: str = "",
    ) -> MissionRuntimeSnapshot:
        if resolution not in {"answered", "abandoned", "timed_out"}:
            raise MissionTransitionRejected("question_reconciliation_resolution_invalid")
        if not str(operator_id or "").strip() or len(str(operator_id)) > 128:
            raise MissionTransitionRejected("question_reconciliation_requires_operator")
        reason = str(reason or "").strip()
        if not reason:
            raise MissionTransitionRejected("question_reconciliation_reason_required")
        answer = str(answer or "").strip()
        timeout_at = str(timeout_at or "").strip()
        if resolution == "answered" and not answer:
            raise MissionTransitionRejected("question_reconciliation_answer_required")
        if resolution in {"abandoned", "timed_out"}:
            answer = ""
        if resolution == "timed_out":
            if not timeout_at:
                raise MissionTransitionRejected("question_reconciliation_timeout_required")
            try:
                parsed_timeout = datetime.fromisoformat(timeout_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise MissionTransitionRejected("question_reconciliation_timeout_invalid") from exc
            if parsed_timeout.tzinfo is None:
                raise MissionTransitionRejected("question_reconciliation_timeout_invalid")
        else:
            timeout_at = ""

        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        pending = (current.state_snapshot.get("pending_questions") or {}).get(question_message_id)
        question_event = await self.store.find_event_by_message_id(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            event_type="engine.question.asked",
            message_id=question_message_id,
        )
        if not question_event:
            raise MissionTaskNotReady("persisted_engine_question_event_missing")
        task_id = str((pending or {}).get("task_id") or question_event.get("task_id") or "")
        if not task_id:
            raise MissionTaskNotReady("engine_question_requires_task_scope")

        reconciliation_message_id = self._reconciliation_message_id(question_message_id)
        prior = await self.store.find_event_by_message_id(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            event_type="engine.question.reconciled",
            message_id=reconciliation_message_id,
        )
        if not prior:
            prior = await self.store.find_event(
                mission_id=mission_id,
                scope_type="workspace",
                workspace_id=workspace_id,
                idempotency_key=idempotency_key,
                event_type="engine.question.reconciled",
                task_id=task_id,
            )
        if prior:
            prior_payload = prior.get("payload") or {}
            if (
                str(prior_payload.get("question_message_id") or "") != question_message_id
                or str(prior_payload.get("resolution") or "") != resolution
                or str(prior_payload.get("answer") or "") != answer[:4000]
                or str(prior_payload.get("reason") or "") != reason[:1000]
                or str(prior_payload.get("timeout_at") or "") != timeout_at[:64]
            ):
                raise MissionRuntimeConflict("engine_question_reconciliation_conflict")
            if pending:
                raise MissionRuntimeConflict("engine_question_reconciliation_state_inconsistent")
            return current
        if not pending:
            raise MissionTaskNotReady("engine_question_not_pending")

        return await self._commit(
            current,
            event_type="engine.question.reconciled",
            idempotency_key=idempotency_key,
            actor_type="operator",
            actor_id=str(operator_id),
            correlation_id=correlation_id,
            task_id=task_id,
            message_id=reconciliation_message_id,
            payload={
                "question_message_id": question_message_id,
                "resolution": resolution,
                "answer": answer[:4000],
                "reason": reason[:1000],
                "timeout_at": timeout_at[:64] or None,
            },
        )

    async def resolve_disagreement(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        disagreement_id: str,
        resolution: str,
        actor_id: str,
        actor_type: str = "director",
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        actor_id = str(actor_id or "").strip()
        actor_type = str(actor_type or "").strip().lower()
        resolution = str(resolution or "").strip()
        if actor_type not in {"director", "operator"}:
            raise MissionTransitionRejected("disagreement_resolution_actor_invalid")
        if not actor_id:
            raise MissionTransitionRejected("disagreement_resolution_actor_identity_required")
        if not disagreement_id or len(disagreement_id) > 128:
            raise MissionTransitionRejected("disagreement_id_invalid")
        if not resolution or len(resolution) > 4000:
            raise MissionTransitionRejected("disagreement_resolution_invalid")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        return await self._commit(
            current,
            event_type="engine.disagreement.resolved",
            idempotency_key=idempotency_key,
            actor_type=actor_type,
            actor_id=actor_id,
            correlation_id=correlation_id,
            payload={
                "disagreement_id": disagreement_id,
                "resolution": resolution,
                "resolved_at": datetime.now(timezone.utc).isoformat(),
                "resolution_provenance": "operator_or_director_attested",
            },
        )

    async def finalize_advisory_mission(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        idempotency_key: str,
        correlation_id: str,
        reason: str | None = None,
    ) -> MissionRuntimeSnapshot:
        """Close a read-only advisory mission without approving its canonical tasks.

        Workspace proposal tasks may remain planned; recovery tasks remain
        approval_required. Once every specialist is terminal and collaboration
        has no outstanding questions/disagreements, the Director records a
        partial outcome for human review rather than marking tasks verified.
        """
        current = await self.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        if current.status in {"completed", "partial", "failed", "cancelled"}:
            return current
        if current.scope_type == "platform":
            if workspace_id is not None or current.workspace_id is not None:
                raise MissionTransitionRejected("advisory_finalization_scope_mismatch")
        elif current.scope_type == "workspace":
            if not workspace_id or current.workspace_id != workspace_id:
                raise MissionTransitionRejected("advisory_finalization_workspace_scope_mismatch")
        else:
            raise MissionTransitionRejected("advisory_finalization_scope_invalid")
        state = dict(current.state_snapshot or {})
        agents = dict(state.get("agents") or {})
        if any(
            (agent or {}).get("status") not in {"completed", "failed", "terminated"}
            for agent in agents.values()
        ):
            raise MissionTransitionRejected("advisory_mission_has_active_agents")
        if (
            state.get("unresolved_disagreements")
            or state.get("pending_handoffs")
            or state.get("pending_questions")
        ):
            raise MissionTransitionRejected("advisory_mission_has_unresolved_collaboration")
        task_status = dict(state.get("task_status") or {})
        if any(
            task_status.get(task_id, "approval_required")
            not in {"approval_required", "planned"}
            for task_id in current.task_ids
        ):
            raise MissionTransitionRejected("advisory_mission_task_authority_changed")
        return await self._commit(
            current,
            event_type="mission.partial",
            idempotency_key=idempotency_key,
            actor_type="director",
            actor_id="director",
            correlation_id=correlation_id,
            payload={
                "reason": (
                    str(reason).strip()[:1000]
                    if isinstance(reason, str) and reason.strip()
                    else (
                        "Read-only diagnosis completed. Canonical recovery tasks remain "
                        "approval_required for separate governed human review."
                    )
                )
            },
        )

    async def record_publication_receipt(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        receipt: Mapping[str, Any],
        correlation_id: str,
        director_id: str = "director",
    ) -> MissionRuntimeSnapshot:
        """Append one governed publication receipt without changing authority.

        The receipt is validated by the state machine (exact contract, mission
        and workspace binding) and never carries a task sync. Recording it is
        idempotent per outbox identity and status.
        """
        outbox_id = str(receipt.get("outbox_id") or "").strip()
        status = str(receipt.get("status") or "").strip().lower()
        if not outbox_id or not status:
            raise MissionTransitionRejected("publication_receipt_identity_required")
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        return await self._commit(
            current,
            event_type=PUBLICATION_RECEIPT_EVENT,
            idempotency_key=receipt_idempotency_key(outbox_id, status),
            actor_type="director",
            actor_id=director_id,
            correlation_id=correlation_id,
            payload=dict(receipt),
        )

    def _adapter_route_seconds(self, engine_id: str) -> float | None:
        """Worst-case seconds the engine's declared route needs for one attempt.

        An adapter may declare a ``route_chain`` (its provider fallback chain);
        otherwise its ``timeout_seconds`` is the requirement. ``None`` means the
        runtime cannot make a route decision and leaves it to the adapter guard.
        """
        try:
            adapter = self.adapters.get(engine_id)
        except Exception:
            return None
        chain = getattr(adapter, "route_chain", None)
        if chain:
            total = 0.0
            try:
                for attempt in chain:
                    value = (
                        attempt.get("timeout_seconds")
                        if isinstance(attempt, Mapping)
                        else attempt
                    )
                    number = float(value)
                    if not math.isfinite(number) or number <= 0:
                        return None
                    total += number
            except (TypeError, ValueError):
                return None
            return total if total > 0 else None
        try:
            number = float(getattr(adapter, "timeout_seconds"))
        except (AttributeError, TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number > 0 else None

    def _verification_available(self) -> bool:
        if self.native_verification_client is not None:
            return True
        checker = getattr(self._verification_authority, "has_trusted_verifiers", None)
        try:
            return bool(checker()) if callable(checker) else False
        except Exception:
            return False

    async def mission_context(
        self,
        *,
        mission_id: str,
        workspace_id: str | None,
        agent_ids: Sequence[str] | None = None,
        wave_budget_seconds: float | None = None,
        brief: str = "",
        sector: str = "",
        vetoes: Sequence[ReviewerVeto] = (),
        memory: Sequence[PrecedentRecord] = (),
        persona_resolver: Callable[[str], bool] | None = None,
    ) -> MissionContext | None:
        """Compose the mission's dispatch context from durable state.

        This is the join between the independent context modules (role plan,
        route-aware deadlines, precedent retrieval) and the live mission. It is
        a pure read: it spawns nothing, invokes no provider and grants no
        authority. ``publish_permitted`` is always ``False``.

        Returns ``None`` only when nothing is selected (no route to derive), so
        callers keep their own empty-selection guard. Once agents are selected,
        an executable agent whose engine route cannot be resolved is a hard
        dispatch blocker: the wave fails closed instead of routing only the
        agents that happened to resolve.
        """
        if not str(workspace_id or "").strip():
            return None
        current = await self.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        state = dict(current.state_snapshot or {})
        agents = dict(state.get("agents") or {})
        selected = [
            str(agent_id).strip()
            for agent_id in (agent_ids if agent_ids is not None else agents.keys())
            if str(agent_id).strip()
        ]
        if not selected:
            return None

        entries: list[RolePlanEntry] = []
        engine_timeouts: dict[str, float] = {}
        route_blockers: set[str] = set()

        def _block_route(agent_id: str) -> None:
            route_blockers.add(ROUTE_BLOCKER_AGENT_UNAVAILABLE)
            route_blockers.add(f"{ROUTE_BLOCKER_AGENT_UNAVAILABLE}:{agent_id}")

        for agent_id in selected:
            agent = agents.get(agent_id)
            if not isinstance(agent, Mapping):
                # A selected agent with no persisted record cannot be routed.
                _block_route(agent_id)
                continue
            capability = str(agent.get("capability") or "").strip()
            entries.append(
                RolePlanEntry(
                    role_id=agent_id,
                    capability_ref=capability,
                    advisory_only=not capability,
                )
            )
            engine_id = str(agent.get("engine_id") or "").strip()
            if not engine_id:
                # No engine means no route. Never drop the agent silently.
                _block_route(agent_id)
                continue
            if engine_id in engine_timeouts:
                continue
            seconds = self._adapter_route_seconds(engine_id)
            if seconds is None:
                # Missing / malformed / non-finite / <=0 route, or the adapter
                # lookup failed. Fail closed rather than route the rest.
                _block_route(agent_id)
            else:
                engine_timeouts[engine_id] = seconds

        # Agents in one wave run in parallel, so the wave budget must cover the
        # slowest single route, not the sum of every agent's route.
        route_attempts: tuple[RouteAttempt, ...] = ()
        required_seconds = 0.0
        if engine_timeouts:
            slowest_engine = max(
                engine_timeouts, key=lambda item: engine_timeouts[item]
            )
            required_seconds = engine_timeouts[slowest_engine]
            route_attempts = (
                RouteAttempt(
                    provider=slowest_engine, timeout_seconds=required_seconds
                ),
            )
        if wave_budget_seconds is not None:
            budget = float(wave_budget_seconds)
        elif route_attempts:
            budget = required_seconds
        else:
            # No resolvable route: the route blockers already fail the wave, so
            # the budget is only a placeholder that never reaches dispatch.
            budget = float(self.default_timeout_seconds)
        role_plan = (
            RolePlan(
                mission_id=mission_id,
                workspace_id=str(workspace_id),
                entries=tuple(entries),
            )
            if entries
            else None
        )
        request = MissionContextRequest(
            mission_id=mission_id,
            workspace_id=str(workspace_id),
            brief=str(brief or f"Mission {mission_id}")[:4000],
            route_attempts=route_attempts,
            wave_budget_seconds=budget,
            route_blockers=tuple(sorted(route_blockers)),
            sector=str(sector or ""),
            capabilities=tuple(
                sorted({entry.capability_ref for entry in entries if entry.capability_ref})
            ),
            role_plan=role_plan,
            verification_available=self._verification_available(),
            vetoes=tuple(vetoes),
            persona_resolver=persona_resolver,
        )
        return assemble_mission_context(request, memory=memory)

    async def _ingest_verified_cycle(
        self,
        *,
        snapshot: MissionRuntimeSnapshot,
        task_id: str,
        record: VerificationRecord,
        correlation_id: str,
        capability: str = "",
    ) -> None:
        """Feed one independently verified outcome into OODA learning.

        Learning is advisory: it never mutates permissions and never fabricates
        success. Any failure here is swallowed so it cannot affect the already
        committed verification.
        """
        if self.ooda_learner is None:
            return
        workspace_id = str(getattr(snapshot, "workspace_id", "") or "").strip()
        if not workspace_id:
            return
        try:
            state = dict(getattr(snapshot, "state_snapshot", {}) or {})
            task_result = (state.get("task_results") or {}).get(task_id)
            task_result = dict(task_result) if isinstance(task_result, Mapping) else {}
            resolved_capability = (
                str(capability or task_result.get("capability") or "").strip()
                or "unspecified"
            )
            evidence_refs = tuple(str(ref) for ref in record.evidence_refs)
            cycle = OODACycle(
                cycle_id=(
                    f"ooda:{workspace_id}:{snapshot.mission_id}:{task_id}:"
                    f"{record.verification_id}"
                )[:256],
                workspace_id=workspace_id,
                mission_id=str(snapshot.mission_id),
                task_id=str(task_id),
                capability=resolved_capability[:256],
                observation=str(
                    task_result.get("summary")
                    or "Task completed with independently verified evidence."
                )[:240],
                orientation=(
                    f"engine={task_result.get('engine_id') or 'unknown'}"
                )[:240],
                decision="task_verified_independent",
                action=f"verify:{record.method}"[:240],
                outcome="success",
                verified=True,
                independent=True,
                evidence_refs=evidence_refs,
                verification=record,
            )
            await asyncio.to_thread(self.ooda_learner.ingest, cycle)
        except Exception:
            logger.warning("director_ooda_ingest_failed", exc_info=True)

    async def reconcile_publication_receipts(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        outbox_records: Mapping[str, Mapping[str, Any]],
        correlation_id: str,
        director_id: str = "director",
        outbox_id: str | None = None,
        max_attempts: int = 3,
    ) -> dict[str, Any]:
        """Append terminal publication receipts observed from the durable outbox.

        The durable outbox remains authoritative for the publication outcome.
        Only an outbox row that is provably linked to this mission and is in a
        terminal status is recorded. A missing row, mismatched linkage, or a
        contradictory terminal state is blocked and reported; it is never
        turned into a success. Mission status/phase, canonical task state,
        execution authority, publish authority and verification are untouched.
        """
        if not mission_id or not workspace_id or not correlation_id:
            raise MissionTransitionRejected("publication_reconciliation_identity_required")
        attempts = max(1, int(max_attempts))
        snapshot = await self.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        appended_receipts: list[dict[str, Any]] = []
        conflict = False
        plan: dict[str, Any] = {
            "to_append": [], "outcomes": [], "blocked": [], "has_blocked": False,
        }
        for _ in range(attempts):
            conflict = False
            state = snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
            plan = plan_terminal_publication_receipts(
                state.get("publication_receipts"),
                outbox_records,
                mission_id=mission_id,
                workspace_id=workspace_id,
                outbox_id=outbox_id,
            )
            for receipt in plan["to_append"]:
                try:
                    snapshot = await self.record_publication_receipt(
                        mission_id=mission_id,
                        workspace_id=workspace_id,
                        receipt=receipt,
                        correlation_id=correlation_id,
                        director_id=director_id,
                    )
                except MissionRuntimeConflict:
                    # Another writer advanced the mission between our read and
                    # append. Reload and re-plan; already-appended receipts
                    # become idempotent no-ops on the next pass.
                    conflict = True
                    break
                appended_receipts.append(dict(receipt))
            if not conflict:
                break
            snapshot = await self.load_snapshot(
                mission_id=mission_id, workspace_id=workspace_id
            )

        final_state = (
            snapshot.state_snapshot if isinstance(snapshot.state_snapshot, Mapping) else {}
        )
        final_plan = plan_terminal_publication_receipts(
            final_state.get("publication_receipts"),
            outbox_records,
            mission_id=mission_id,
            workspace_id=workspace_id,
            outbox_id=outbox_id,
        )
        appended_ids = {
            str(receipt.get("outbox_id") or "") for receipt in appended_receipts
        }
        outcomes: list[dict[str, Any]] = []
        for outcome in final_plan["outcomes"]:
            item = dict(outcome)
            if item.get("outbox_id") in appended_ids and item.get("outcome") in {
                "already_reconciled", "append",
            }:
                item["outcome"] = "appended"
            outcomes.append(item)
        blocked = [
            item for item in outcomes
            if item["outcome"] in BLOCKED_RECONCILIATION_OUTCOMES
        ]
        if conflict:
            blocked.append({
                "outbox_id": None,
                "recorded_status": None,
                "live_status": None,
                "outcome": "concurrency_conflict",
                "reason": "mission_version_conflict",
            })
        return {
            "schema_version": PUBLICATION_RECONCILIATION_SCHEMA,
            "mission_id": mission_id,
            "workspace_id": workspace_id,
            "appended_receipts": appended_receipts,
            "appended_outbox_ids": sorted(appended_ids),
            "outcomes": outcomes,
            "blocked": blocked,
            "has_blocked": bool(blocked),
            "concurrency_conflict": conflict,
            "mission_version": snapshot.version,
            "status": snapshot.status,
            "phase": snapshot.phase,
            "publication_receipts": [
                dict(item) for item in (final_state.get("publication_receipts") or [])
                if isinstance(item, Mapping)
            ],
        }

    async def _mission_event_history(
        self,
        *,
        mission_id: str,
        scope_type: str,
        workspace_id: str | None,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Read the scoped mission journal and report whether it was read whole.

        A single page limit is a read bound, not the length of the history. When
        the store can page, walk it; when it cannot, keep the previous single-read
        behaviour so an unknown-length history still fails closed.
        """
        page_size = min(500, int(getattr(self.store, "MAX_EVENT_READ_LIMIT", 500)))
        scan_limit = max(page_size, int(getattr(self.store, "MAX_EVENT_SCAN_LIMIT", page_size)))
        read_page = getattr(self.store, "list_events_page", None)
        if not callable(read_page):
            events = await self.store.list_events(
                mission_id=mission_id,
                scope_type=scope_type,
                workspace_id=workspace_id,
                limit=page_size,
            )
            return [dict(row) for row in (events or [])], len(events or []) < page_size

        events: list[dict[str, Any]] = []
        after_sequence: int | None = None
        while True:
            page = [
                dict(row)
                for row in (
                    await read_page(
                        mission_id=mission_id,
                        scope_type=scope_type,
                        workspace_id=workspace_id,
                        after_sequence=after_sequence,
                        limit=page_size,
                    )
                    or []
                )
            ]
            if not page:
                return events, True
            events.extend(page)
            last_sequence = page[-1].get("sequence_number")
            if isinstance(last_sequence, bool) or not isinstance(last_sequence, int):
                # Without a usable cursor the next page cannot be proven to be
                # new, so the history must not be reported as complete.
                return events, False
            if len(page) < page_size:
                return events, True
            if after_sequence is not None and last_sequence <= after_sequence:
                return events, False
            if len(events) >= scan_limit:
                return events, False
            after_sequence = last_sequence

    async def assess_mission_health(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        expected_version: int | None = None,
        stale_after_seconds: float = 300.0,
    ) -> MissionHealthAssessment:
        """Project mission health from persisted evidence without changing state."""
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 0
        ):
            raise ValueError("expected_mission_version_invalid")
        if (
            isinstance(stale_after_seconds, bool)
            or not isinstance(stale_after_seconds, (int, float))
            or not math.isfinite(float(stale_after_seconds))
            or stale_after_seconds <= 0
        ):
            raise ValueError("mission_health_stale_after_seconds_invalid")

        snapshot = await self.load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        events, history_complete = await self._mission_event_history(
            mission_id=mission_id,
            scope_type=snapshot.scope_type,
            workspace_id=workspace_id,
        )

        waves: tuple[Mapping[str, Any], ...] = ()
        wave_assessments: tuple[Mapping[str, Any], ...] = ()
        if callable(getattr(self.store, "list_worker_waves", None)):
            waves = tuple(await self.store.list_worker_waves(
                workspace_id=workspace_id, mission_id=mission_id, limit=25,
            ))
        if callable(getattr(self.store, "assess_stale_worker_waves", None)):
            wave_assessments = tuple(await self.store.assess_stale_worker_waves(
                workspace_id=workspace_id, mission_id=mission_id, limit=25,
            ))

        recovery_assessments: tuple[RecoveryAssessment, ...] = ()
        if history_complete:
            recovery_assessments = await self._task_recovery_for_health(
                snapshot=snapshot,
                events=events,
                workspace_id=workspace_id,
                stale_after_seconds=float(stale_after_seconds),
            )

        return project_mission_health(
            snapshot,
            expected_version=(
                expected_version if expected_version is not None else snapshot.version
            ),
            events=events,
            history_complete=history_complete,
            worker_waves=waves,
            worker_wave_assessments=wave_assessments,
            task_recovery_assessments=recovery_assessments,
        )

    async def _task_recovery_for_health(
        self,
        *,
        snapshot: MissionRuntimeSnapshot,
        events: Sequence[Mapping[str, Any]],
        workspace_id: str,
        stale_after_seconds: float,
    ) -> tuple[RecoveryAssessment, ...]:
        state = dict(snapshot.state_snapshot or {})
        task_status = dict(state.get("task_status") or {})
        assignments = dict(state.get("task_assignments") or {})
        assessments: list[RecoveryAssessment] = []
        for task_id in snapshot.task_ids:
            status = str(task_status.get(task_id) or "").strip().lower()
            if status not in {"executing", "failed"}:
                continue
            task = await self.store.get_workspace_task(
                task_id=task_id,
                workspace_id=workspace_id,
                mission_id=snapshot.mission_id,
            )
            if task is None:
                assessments.append(RecoveryAssessment(
                    "outcome_unknown",
                    snapshot.mission_id,
                    workspace_id,
                    task_id,
                    None,
                    None,
                    "canonical_task_row_missing",
                ))
                continue
            assignment = assignments.get(task_id) or {}
            assessments.append(assess_execution_recovery(
                task=task,
                events=events,
                mission_id=snapshot.mission_id,
                workspace_id=workspace_id,
                assigned_engine_id=str(assignment.get("engine_id") or "") or None,
                assigned_capability=str(assignment.get("capability") or "") or None,
                now=datetime.now(timezone.utc),
                stale_after=timedelta(seconds=stale_after_seconds),
            ))
        return tuple(assessments)

    async def complete_mission(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        snapshot, assessment = await self._commit_completion_when_healthy(
            mission_id=mission_id,
            workspace_id=workspace_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
        if snapshot is None:
            raise MissionTransitionRejected(
                f"mission_health_not_healthy:{assessment.classification.lower()}"
            )
        return snapshot

    async def _commit_completion_when_healthy(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        idempotency_key: str,
        correlation_id: str,
        swallow_version_conflict: bool = False,
    ) -> tuple[MissionRuntimeSnapshot | None, MissionHealthAssessment]:
        """Commit ``mission.completed`` only when persisted outcomes are HEALTHY.

        Returns ``(snapshot, assessment)``. ``snapshot`` is ``None`` when the
        health projection is not HEALTHY (or a concurrent change is swallowed),
        so callers can decide whether that is an error. A mission that is
        already completed returns its current snapshot without a second append.
        """
        assessment = await self.assess_mission_health(
            mission_id=mission_id, workspace_id=workspace_id,
        )
        if assessment.classification != HEALTHY:
            return None, assessment
        current = await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        if getattr(current, "status", None) == "completed":
            return current, assessment
        if current.version != assessment.mission_version:
            if swallow_version_conflict:
                return None, assessment
            raise MissionRuntimeConflict("mission_changed_during_health_assessment")
        snapshot = await self._commit(
            current,
            event_type="mission.completed",
            idempotency_key=idempotency_key,
            actor_type="director",
            actor_id="director",
            correlation_id=correlation_id,
        )
        return snapshot, assessment

    async def _derive_completion_after_verification(
        self,
        *,
        mission_id: str,
        workspace_id: str,
        verified_snapshot: MissionRuntimeSnapshot,
        idempotency_key: str,
        correlation_id: str,
    ) -> MissionRuntimeSnapshot:
        """Derive mission completion from the just-persisted verified outcomes.

        Completion is applied only when the health projection classifies the
        mission HEALTHY. The verification always stands: a non-healthy mission,
        a concurrent change, or an already-completed mission returns the
        verified snapshot unchanged. No adapter or external action runs here.
        """
        completed, _ = await self._commit_completion_when_healthy(
            mission_id=mission_id,
            workspace_id=workspace_id,
            idempotency_key=f"{idempotency_key}:derived-completion",
            correlation_id=correlation_id,
            swallow_version_conflict=True,
        )
        return completed or verified_snapshot

    async def timeline(
        self, *, mission_id: str, workspace_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)
        return await self.store.list_events(
            mission_id=mission_id,
            scope_type="workspace",
            workspace_id=workspace_id,
            limit=limit,
        )
