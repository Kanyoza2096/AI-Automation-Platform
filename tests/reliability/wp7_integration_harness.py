"""WP7 deterministic integration harness.

Composes the real AI Brain evidence/decision/governance path with the real
Director admission and orchestration path, the real bounded swarm runtime, the
real engineering-worker handoff contract, the canonical DecisionGate, and the
Action Kernel outbox boundary.

Everything is local: in-process stores, a Supabase-shaped outbox fake and
disposable SQLite files. No worker process is started, no provider is called,
no migration runs and no production data is read.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Mapping, Optional

from core.decision_gate import decision_gate
from core.request_context import RequestContext
from services.action_kernel import ActionContract, ActionKernel
from services.director import Director
from services.director.execution_authority import (
    InMemoryMissionAuthorityStore,
    MissionExecutionAuthority,
)
from services.director.models import (
    Authority,
    Capability,
    ExecutionGovernanceMode,
    Risk,
    Sector,
    Status,
    Task,
)
from services.execution_ledger import ExecutionLedger
from services.external_action_executor import ExternalActionExecutor
from services.intelligence_action_intent_admission import (
    ActionIntentAdmission,
    IntelligenceActionIntentAdmissionGate,
)
from services.intelligence_action_kernel_handoff import IntelligenceActionKernelHandoff
from services.intelligence_decision_engine import (
    IntelligenceDecisionEngine,
    IntelligenceDecisionPolicy,
    IntelligenceDecisionResult,
)
from services.intelligence_evidence_graph import EvidenceNode, IntelligenceEvidenceGraph
from services.intelligence_policy_governance import (
    GovernanceEvaluation,
    IntelligencePolicy,
    IntelligencePolicyGovernor,
    RiskClass,
)
from tests.reliability.wp5_mission_proof_harness import (
    assemble_mission_receipt,
    verified_outcome_from_kernel_result,
)


# ---------------------------------------------------------------------------
# Supabase-shaped durable outbox fake with insert-conflict semantics
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, data: Any) -> None:
        self.data = data

    def execute(self) -> "_Result":
        return self


class _OutboxTable:
    def __init__(self, db: "WP7OutboxSubstrate", name: str) -> None:
        self.db = db
        self.name = name
        self.mode: Optional[str] = None
        self.payload: Optional[dict[str, Any]] = None
        self.fields: Optional[dict[str, Any]] = None
        self.filters: dict[str, Any] = {}
        self.limit_value: Optional[int] = None
        self.single = False

    def insert(self, payload: dict[str, Any]) -> "_OutboxTable":
        self.mode = "insert"
        self.payload = dict(payload)
        return self

    def upsert(self, payload: dict[str, Any], **_: Any) -> "_OutboxTable":
        self.mode = "upsert"
        self.payload = dict(payload)
        return self

    def select(self, *_: Any, **__: Any) -> "_OutboxTable":
        self.mode = "select"
        return self

    def update(self, fields: dict[str, Any]) -> "_OutboxTable":
        self.mode = "update"
        self.fields = dict(fields)
        return self

    def eq(self, column: str, value: Any) -> "_OutboxTable":
        self.filters[column] = value
        return self

    def limit(self, value: int) -> "_OutboxTable":
        self.limit_value = value
        return self

    def maybe_single(self) -> "_OutboxTable":
        self.single = True
        return self

    def execute(self) -> _Result:
        if self.name == "action_outbox":
            return self._action_outbox()
        if self.name == "decisions":
            return self._decisions()
        return _Result([])

    def _action_outbox(self) -> _Result:
        if self.mode == "insert":
            key = self.payload.get("intent_id")
            conflict = key in self.db.outbox or any(
                row.get("workspace_id") == self.payload.get("workspace_id")
                and row.get("idempotency_key") == self.payload.get("idempotency_key")
                for row in self.db.outbox.values()
            )
            if conflict:
                # The real insert raises a uniqueness conflict; enqueue() then
                # recovers the authoritative existing row instead of resetting
                # a terminal status.
                return _Result([])
            self.db.outbox[key] = copy.deepcopy(self.payload)
            return _Result([copy.deepcopy(self.payload)])
        if self.mode == "upsert":
            key = self.payload.get("intent_id")
            row = self.db.outbox.get(key, {})
            row.update(copy.deepcopy(self.payload))
            self.db.outbox[key] = row
            return _Result([copy.deepcopy(row)])
        if self.mode == "update":
            intent_id = self.filters.get("intent_id")
            row = self.db.outbox.get(intent_id)
            if row is None:
                return _Result([])
            if all(row.get(key) == value for key, value in self.filters.items()):
                row.update(copy.deepcopy(self.fields or {}))
                self.db.updates.append(
                    {"intent_id": intent_id, "fields": dict(self.fields or {})}
                )
                return _Result([copy.deepcopy(row)])
            return _Result([])
        if self.mode == "select":
            rows = [
                copy.deepcopy(row)
                for row in self.db.outbox.values()
                if all(row.get(key) == value for key, value in self.filters.items())
            ]
            if self.limit_value:
                rows = rows[: self.limit_value]
            if self.single:
                return _Result(rows[0] if rows else None)
            return _Result(rows)
        return _Result([])

    def _decisions(self) -> _Result:
        if self.mode == "upsert":
            self.db.decisions[self.payload["decision_id"]] = copy.deepcopy(self.payload)
            return _Result([copy.deepcopy(self.payload)])
        if self.mode == "select":
            key = self.filters.get("decision_id")
            if key is not None:
                row = self.db.decisions.get(key)
                if self.single:
                    return _Result(copy.deepcopy(row) if row else None)
                return _Result([copy.deepcopy(row)] if row else [])
            rows = [
                copy.deepcopy(row)
                for row in self.db.decisions.values()
                if all(row.get(k) == v for k, v in self.filters.items())
            ]
            return _Result(rows)
        return _Result([])


class WP7OutboxSubstrate:
    """In-process durable-shape action_outbox and decisions projection."""

    def __init__(self) -> None:
        self.outbox: dict[str, dict[str, Any]] = {}
        self.decisions: dict[str, dict[str, Any]] = {}
        self.updates: list[dict[str, Any]] = []

    def table(self, name: str) -> _OutboxTable:
        return _OutboxTable(self, name)

    def rpc(self, name: str, payload: dict[str, Any]) -> _Result:
        if name == "finalize_action_outbox":
            row = self.outbox.get(payload.get("p_intent_id"))
            if row is not None:
                row.update(
                    {
                        "status": payload.get("p_status"),
                        "execution_id": payload.get("p_execution_id"),
                        "provider_object_id": payload.get("p_provider_object_id"),
                        "output": copy.deepcopy(payload.get("p_output") or {}),
                        "error": payload.get("p_error"),
                    }
                )
                self.updates.append(
                    {"intent_id": payload.get("p_intent_id"), "fields": dict(payload)}
                )
            return _Result(True)
        if name == "claim_action_outbox":
            return _Result([])
        return _Result(True)

    def get_outbox(self, intent_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.outbox[intent_id])


# ---------------------------------------------------------------------------
# AI Brain -> policy -> admitted ActionIntent
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AIBrainAction:
    graph: IntelligenceEvidenceGraph
    decision_result: IntelligenceDecisionResult
    policy: IntelligencePolicy
    evaluation: GovernanceEvaluation
    action_intent: Optional[EvidenceNode]
    admission: Optional[ActionIntentAdmission]
    action_type: str
    idempotency_key: str


def build_ai_brain_action(
    *,
    workspace_id: str,
    mission_id: str = "mission-wp7",
    task_id: str = "task-wp7",
    action_type: str = "wp7_governed_action",
    confidence: float = 0.92,
    uncertainty: float = 0.05,
    risk_class: RiskClass = RiskClass.LOW,
    autonomy_level: str = "L1",
    evidence_refs: tuple[str, ...] = ("source:wp7-request",),
    idempotency_key: str | None = None,
) -> AIBrainAction:
    graph = IntelligenceEvidenceGraph()
    signal = graph.add_node(
        node_type="signal",
        workspace_id=workspace_id,
        payload={"request": "Resolve the organisational request through the governed path."},
        provenance={"source": "wp7-organisational-request"},
    )
    interpretation = graph.add_node(
        node_type="interpretation",
        workspace_id=workspace_id,
        payload={"summary": "The request needs one governed operational action."},
        provenance={
            "signal_node_id": signal.node_id,
            "ai_receipt_fingerprint": "wp7-ai-receipt",
            "ai_interpretation_semantic_fingerprint": "wp7-ai-interpretation",
            "ai_provider": "local-fake",
            "ai_model": "deterministic-wp7",
            "ai_correlation_id": "corr-wp7-ai",
            "ai_request_fingerprint": "wp7-ai-request",
            "ai_status": "ok",
            "ai_authority": "none",
        },
    )
    graph.link(signal.node_id, interpretation.node_id, relation="supports")
    decision_result = IntelligenceDecisionEngine().construct(
        graph=graph,
        interpretation_node_id=interpretation.node_id,
        policy=IntelligenceDecisionPolicy(
            policy_id="policy-wp7", workspace_id=workspace_id
        ),
        decision={
            "summary": "Perform one governed operational action.",
            "request": "resolve-organisational-request",
        },
        recommendation={
            "action_type": action_type,
            "risk_class": risk_class.value,
            "confidence": confidence,
            "uncertainty": uncertainty,
            "evidence_refs": list(evidence_refs),
            "autonomy_level": autonomy_level,
        },
    )
    policy = IntelligencePolicy(
        policy_id="policy-wp7",
        workspace_id=workspace_id,
        min_confidence_by_risk={
            RiskClass.LOW: 0.60,
            RiskClass.MEDIUM: 0.75,
            RiskClass.HIGH: 0.90,
            RiskClass.CRITICAL: 0.95,
        },
        approval_required_by_risk={
            RiskClass.LOW: False,
            RiskClass.MEDIUM: False,
            RiskClass.HIGH: True,
            RiskClass.CRITICAL: True,
        },
        allowed_action_types=frozenset({action_type}),
        max_uncertainty=0.20,
        minimum_evidence_refs=1,
    )
    idem = idempotency_key or f"idem-wp7-{workspace_id}"
    evaluation, action_intent = IntelligencePolicyGovernor().govern_to_action_intent(
        graph=graph,
        recommendation_node_id=decision_result.recommendation.node_id,
        policy=policy,
        idempotency_key=idem,
        extra_action_fields={
            "parameters": {
                "request": "resolve-organisational-request",
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "task_id": task_id,
            }
        },
    )
    admission = None
    if action_intent is not None:
        admission = IntelligenceActionIntentAdmissionGate().admit(
            graph=graph,
            action_intent_node_id=action_intent.node_id,
            policy=policy,
            evaluation=evaluation,
        )
    return AIBrainAction(
        graph=graph,
        decision_result=decision_result,
        policy=policy,
        evaluation=evaluation,
        action_intent=action_intent,
        admission=admission,
        action_type=action_type,
        idempotency_key=idem,
    )


# ---------------------------------------------------------------------------
# Governed kernel and Director capability
# ---------------------------------------------------------------------------


def build_wp7_kernel(
    *,
    outbox: WP7OutboxSubstrate,
    calls: list[int],
    action_type: str = "wp7_governed_action",
    handler_result: Optional[dict[str, Any]] = None,
) -> ActionKernel:
    result = handler_result or {"ok": True, "object_id": "obj-wp7"}

    def handler(params: dict[str, Any], intent: Any) -> dict[str, Any]:
        calls.append(1)
        return copy.deepcopy(result)

    kernel = ActionKernel(db=outbox, allow_in_memory=False, decision_gate=decision_gate)
    kernel.register(
        ActionContract(
            action_type,
            risk_level="low",
            requires_approval=False,
            inline_with_decision=False,
            decision_action=action_type,
            handler=handler,
        )
    )
    kernel.executor = ExternalActionExecutor(
        ExecutionLedger(db=None, allow_in_memory=True)
    )
    return kernel


def build_intelligence_capability(
    *,
    kernel: ActionKernel,
    outbox: WP7OutboxSubstrate,
    ai: AIBrainAction,
    request_context: RequestContext,
    mission_id: str,
    task_id: str,
    workspace_id: str,
) -> Capability:
    async def handler(_params: dict[str, Any]) -> dict[str, Any]:
        handoff = IntelligenceActionKernelHandoff(kernel=kernel)
        handed = await handoff.handoff(
            graph=ai.graph,
            admission=ai.admission,
            action_intent_node_id=ai.action_intent.node_id,
            policy=ai.policy,
            evaluation=ai.evaluation,
            request_context=request_context,
        )
        row = outbox.get_outbox(handed.kernel_intent_id)
        row["lease_token"] = f"lease-{task_id}"
        kernel_result = await kernel.process_outbox_row(row)
        return {
            **kernel_result,
            "mission_id": mission_id,
            "task_id": task_id,
            "workspace_id": workspace_id,
            "decision_id": handed.decision_id,
            "intelligence_handoff": handed.to_dict(),
        }

    return Capability(
        name=ai.action_type,
        sector=Sector.HEALTH,
        description="WP7 AI Brain governed integration action",
        handler=handler,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=handler,
    )


def build_director_task(
    *,
    director: Director,
    capability: Capability,
    mission_id: str,
    task_id: str,
    workspace_id: str,
    action_type: str,
    idempotency_key: str,
) -> Task:
    director.capabilities[action_type] = capability
    task = Task(
        id=task_id,
        sector=Sector.HEALTH,
        description="WP7 governed integration task",
        capability=action_type,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        params={
            "workspace_id": workspace_id,
            "decision_id": "pending_canonical_handoff",
            "idempotency_key": idempotency_key,
            "correlation_id": f"corr-{task_id}",
        },
        status=Status.APPROVED,
        workspace_id=workspace_id,
        mission_id=mission_id,
    )
    director.tasks[task.id] = task
    return task


def build_director_with_mission_admission(
    *,
    workspace_id: str,
    mission_id: str,
    task_id: str,
) -> Director:
    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission(
        {
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "task_ids": [task_id],
        }
    )
    director = Director(supabase_client=None)
    director.set_execution_authority(MissionExecutionAuthority(store))
    return director


# ---------------------------------------------------------------------------
# Bounded swarm runtime (real runner, local fake runtime/store)
# ---------------------------------------------------------------------------


class WP7SwarmStore:
    def __init__(self) -> None:
        self.admissions: list[dict[str, Any]] = []
        self.agent_results: dict[str, str] = {}

    async def admit_worker_wave(self, **kwargs: Any) -> dict[str, Any]:
        self.admissions.append(kwargs)
        return {"wave_id": "wave-wp7", "status": "admitted", "replayed": False}

    async def find_worker_wave_by_idempotency_key(self, **_: Any) -> None:
        return None

    async def claim_worker_wave_agent(self, **_: Any) -> dict[str, Any]:
        return {"claimed": True, "status": "dispatching"}

    async def finish_worker_wave_agent(
        self, *, agent_id: str, status: str, **_: Any
    ) -> dict[str, Any]:
        self.agent_results[agent_id] = status
        return {"updated": True, "status": status}

    async def finalize_worker_wave(self, **_: Any) -> dict[str, Any]:
        return {"status": "completed"}


class WP7SwarmRuntime:
    """Local runtime for the real run_spawned_wave runner.

    The engineering-worker specialist is an advisory adapter. It does not
    execute a build, call a provider or grant authority.
    """

    def __init__(self) -> None:
        self.store = WP7SwarmStore()
        self.calls: list[dict[str, Any]] = []
        self.task_ids = ["task-wp7-specialist"]

    @staticmethod
    def _bounded_input_mapping(values: Mapping[str, Any] | None) -> dict[str, Any]:
        return dict(values or {})

    async def ensure_task_dependencies_ready(self, **_: Any) -> None:
        return None

    async def load_snapshot(self, *, mission_id: str, workspace_id: str) -> Any:
        return SimpleNamespace(
            state_snapshot={
                "agents": {
                    "eng-specialist": {
                        "status": "spawned",
                        "task_id": "task-wp7-specialist",
                        "engine_id": "engineering-worker",
                        "capability": "engineering.review",
                        "estimated_tokens": 500,
                    }
                }
            },
            task_ids=self.task_ids,
            version=1,
        )

    async def execute_agent(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            status="completed",
            summary="Engineering specialist advisory contribution.",
            confidence=0.84,
            evidence=[{"ref": "source:engineering-worker-advisory"}],
            limitations=[],
        )


# ---------------------------------------------------------------------------
# Engineering-worker task handoff (real coordination contract)
# ---------------------------------------------------------------------------


def build_engineering_worker_handoff(tmp_path: Any, workspace_id: str) -> tuple[Any, Any]:
    from services.v71_1_agent_identity import AgentIdentityRegistry, AgentStatus
    from services.v71_2_agent_capability_permissions import (
        AgentCapabilityPermissionRegistry,
    )
    from services.v71_9_worker_selection import WorkerCapacityRegistry, WorkerSelectionRegistry
    from services.v71_21_worker_registry import (
        WorkerHealth,
        WorkerKind,
        WorkerLifecycle,
        WorkerRegistry,
    )
    from services.v71_23_workforce_demand_planning import (
        DemandDisposition,
        WorkforceDemandPlan,
    )
    from services.v71_24_workforce_capacity_allocation import WorkforceCapacityAllocation
    from services.v71_25_worker_assignment import WorkerAssignmentAdmission
    from services.v71_26_worker_assignment_lifecycle import (
        WorkerAssignmentLifecycleRegistry,
    )
    from services.v71_12_worker_task_handoff import WorkerTaskHandoffRegistry

    identities = AgentIdentityRegistry(workspace_id)
    identities.register(
        agent_id="wp7-worker",
        name="WP7 Engineering Worker",
        purpose="governed engineering review",
        declared_capabilities=("engineering.review",),
    )
    identities.transition(agent_id="wp7-worker", status=AgentStatus.ACTIVE)
    perms = AgentCapabilityPermissionRegistry(workspace_id, identities)
    perms.grant(
        permission_id="perm-wp7",
        agent_id="wp7-worker",
        capability="engineering.review",
        scope={},
    )
    caps = WorkerCapacityRegistry(workspace_id, identities)
    caps.register(agent_id="wp7-worker", max_concurrent_tasks=1, active_tasks=0)
    selection = WorkerSelectionRegistry(workspace_id, identities, perms, caps)
    registry = WorkerRegistry(workspace_id, identities, caps)
    registry.create_pool(
        pool_id="pool-wp7",
        name="WP7 Engineering",
        worker_kind=WorkerKind.WORKFLOW,
        capability_profile=("engineering.review",),
        min_instances=1,
        desired_instances=1,
        max_instances=2,
    )
    registry.register(
        worker_id="wp7-worker",
        pool_id="pool-wp7",
        name="WP7 Engineering Worker",
        worker_kind=WorkerKind.WORKFLOW,
        declared_capabilities=("engineering.review",),
        health=WorkerHealth.HEALTHY,
        max_concurrent_tasks=1,
    )
    registry.transition(worker_id="wp7-worker", lifecycle=WorkerLifecycle.READY)
    registry.transition(worker_id="wp7-worker", lifecycle=WorkerLifecycle.ACTIVE)
    selection.worker_registry = registry
    selected = selection.select(
        selection_id="sel-wp7",
        task_id="task-wp7-specialist",
        capability="engineering.review",
    )
    plan = WorkforceDemandPlan(
        "plan-wp7",
        workspace_id,
        "pool-wp7",
        DemandDisposition.EXPAND,
        1,
        1,
        1,
        2,
        ("wp7",),
        "policy-wp7",
        "observation-wp7",
        "",
        True,
        False,
        False,
        "",
    )
    plan = WorkforceDemandPlan(**{**plan.__dict__, "plan_fingerprint": plan.fingerprint()})
    allocation = WorkforceCapacityAllocation(
        workspace_id, registry, str(tmp_path / "wp7-alloc.db")
    )
    reservation = allocation.allocate(
        reservation_id="res-wp7", plan=plan, requested_slots=1
    )
    admission = WorkerAssignmentAdmission(
        workspace_id,
        registry,
        selection,
        allocation,
        str(tmp_path / "wp7-assign.db"),
    )
    assignment = admission.assign(
        assignment_id="assign-wp7",
        task_id="task-wp7-specialist",
        selection_id=selected.selection_id,
        reservation_id=reservation.reservation_id,
    )
    lifecycle = WorkerAssignmentLifecycleRegistry(
        workspace_id, admission, caps, str(tmp_path / "wp7-life.db")
    )
    lifecycle.start(lifecycle_id="life-wp7", assignment_id=assignment.assignment_id)
    handoff = WorkerTaskHandoffRegistry(
        workspace_id, admission, lifecycle, str(tmp_path / "wp7-handoff.db")
    )
    return handoff, assignment


# ---------------------------------------------------------------------------
# Receipt and outcome helpers
# ---------------------------------------------------------------------------


def build_receipt(
    *,
    mission_id: str,
    task_id: str,
    workspace_id: str,
    decision_id: str,
    kernel_result: Mapping[str, Any],
    outbox_row: Mapping[str, Any],
    ledger_record: Any,
) -> dict[str, Any]:
    return assemble_mission_receipt(
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        decision_id=decision_id,
        kernel_result=kernel_result,
        outbox_row=outbox_row,
        ledger_record=ledger_record,
    )


__all__ = [
    "AIBrainAction",
    "WP7OutboxSubstrate",
    "WP7SwarmRuntime",
    "build_ai_brain_action",
    "build_director_task",
    "build_director_with_mission_admission",
    "build_engineering_worker_handoff",
    "build_intelligence_capability",
    "build_receipt",
    "build_wp7_kernel",
    "verified_outcome_from_kernel_result",
]
