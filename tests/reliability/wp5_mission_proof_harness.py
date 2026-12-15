"""WP5 deterministic integration harness for the canonical mission lifecycle.

This module composes the real governance components (planning, mission
admission authority, DecisionGate, Director task execution, the governed Action
Kernel, the durable outbox projection, the Mission Runtime v2 and the OODA
outcome gate) on top of local fakes only.

Boundaries deliberately preserved:
- No production Supabase/Postgres, no provider HTTP, no tenant data.
- No migration, no worker activation, no Engineering Worker / Action Outbox
  drainer.
- Fakes model durable *shape* (rows, leases, events) but live in process memory.

The harness exists so WP5 tests exercise real code paths rather than mocks of
the governance components themselves.
"""
from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from services.action_kernel import ActionContract, ActionKernel
from services.director.execution_authority import InMemoryMissionAuthorityStore
from services.director.models import (
    Authority,
    Capability,
    ExecutionGovernanceMode,
    Risk,
    Sector,
    Status,
    Task,
)
from services.director.orchestration.contracts import AdapterRegistry, EngineContribution
from services.director.orchestration.runtime import MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionStateMachine
from services.execution_ledger import ExecutionLedger
from services.external_action_executor import ExternalActionExecutor


# ---------------------------------------------------------------------------
# Durable outbox substrate (Supabase-shaped, in-process)
# ---------------------------------------------------------------------------


class _Result:
    def __init__(self, data: Any) -> None:
        self.data = data

    def execute(self) -> "_Result":
        return self


class _FakeTable:
    """Minimal Supabase-shaped table supporting the calls used by WP5."""

    def __init__(self, db: "DurableOutboxSubstrate", name: str) -> None:
        self.db = db
        self.name = name
        self.mode: Optional[str] = None
        self.payload: Optional[dict[str, Any]] = None
        self.fields: Optional[dict[str, Any]] = None
        self.filters: dict[str, Any] = {}
        self.limit_value: Optional[int] = None

    def select(self, *args: Any, **kwargs: Any) -> "_FakeTable":
        self.mode = "select"
        return self

    def upsert(self, payload: dict[str, Any], **kwargs: Any) -> "_FakeTable":
        self.mode = "upsert"
        self.payload = dict(payload)
        return self

    def insert(self, payload: dict[str, Any]) -> "_FakeTable":
        self.mode = "upsert"
        self.payload = dict(payload)
        return self

    def update(self, fields: dict[str, Any]) -> "_FakeTable":
        self.mode = "update"
        self.fields = dict(fields)
        return self

    def eq(self, column: str, value: Any) -> "_FakeTable":
        self.filters[column] = value
        return self

    def limit(self, value: int) -> "_FakeTable":
        self.limit_value = value
        return self

    def order(self, _column: str, *, desc: bool = False) -> "_FakeTable":
        # DecisionGate uses a deterministic ordered lookup when resolving an
        # existing Director approval by correlation ID.
        return self

    def maybe_single(self) -> "_FakeTable":
        return self

    def execute(self) -> _Result:
        if self.name == "action_outbox":
            return self._action_outbox()
        if self.name == "decisions":
            return self._decisions()
        return _Result([])

    def _action_outbox(self) -> _Result:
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
                return _Result([copy.deepcopy(row)] if row else [])
            rows = [
                copy.deepcopy(row)
                for row in self.db.decisions.values()
                if all(row.get(k) == v for k, v in self.filters.items())
            ]
            return _Result(rows)
        return _Result([])


class DurableOutboxSubstrate:
    """Deterministic durable projection for Action Kernel intents.

    The real ``ActionKernel`` persists its intent row here and finalizes it in
    place. ``rows`` therefore models the durable outbox evidence for one
    governed action, while the provider receipt is held by the execution
    ledger.
    """

    def __init__(self) -> None:
        self.outbox: dict[str, dict[str, Any]] = {}
        self.decisions: dict[str, dict[str, Any]] = {}
        self.updates: list[dict[str, Any]] = []

    def table(self, name: str) -> _FakeTable:
        return _FakeTable(self, name)

    def rpc(self, name: str, payload: dict[str, Any]) -> _Result:
        if name != "consume_decision_for_action":
            return _Result(True)

        decision_id = str(payload.get("p_decision_id") or "")
        workspace_id = str(payload.get("p_workspace_id") or "")
        action_name = str(payload.get("p_action_name") or "")
        parameter_digest = str(payload.get("p_parameter_digest") or "")
        consumption_key = str(payload.get("p_consumption_key") or "")
        row = self.decisions.get(decision_id)
        if row is None:
            return _Result({"allowed": False, "reason": "decision_not_found"})
        if row.get("workspace_id") != workspace_id:
            return _Result({"allowed": False, "reason": "decision_workspace_mismatch"})
        if row.get("action_name") != action_name:
            return _Result({"allowed": False, "reason": "decision_action_mismatch"})
        expected_digest = str((row.get("metadata") or {}).get("action_parameter_digest") or "")
        if expected_digest and expected_digest != parameter_digest:
            return _Result({"allowed": False, "reason": "decision_parameter_binding_mismatch"})

        consumed_at = row.get("consumed_at")
        if consumed_at:
            same_intent = (
                row.get("consumption_key") == consumption_key
                and row.get("consumed_action") == action_name
                and row.get("consumed_workspace_id") == workspace_id
                and row.get("consumed_parameter_digest") == parameter_digest
            )
            if same_intent:
                return _Result({
                    "allowed": True,
                    "replayed": True,
                    "reason": "same_action_intent_already_consumed",
                    "decision_id": decision_id,
                    "consumed_at": consumed_at,
                })
            return _Result({"allowed": False, "reason": "decision_already_consumed"})

        consumed_at = datetime.now(timezone.utc).isoformat()
        row.update({
            "consumed_at": consumed_at,
            "consumption_key": consumption_key,
            "consumed_action": action_name,
            "consumed_workspace_id": workspace_id,
            "consumed_parameter_digest": parameter_digest,
        })
        return _Result({
            "allowed": True,
            "replayed": False,
            "reason": "decision_consumed",
            "decision_id": decision_id,
            "consumed_at": consumed_at,
        })

    def get_outbox(self, intent_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.outbox[intent_id])


# ---------------------------------------------------------------------------
# Governed Action Kernel wiring
# ---------------------------------------------------------------------------


def build_governed_kernel(
    *,
    gate: Any,
    calls: list[int],
    db: DurableOutboxSubstrate,
    action_type: str = "mission_action",
    handler_result: Optional[dict[str, Any]] = None,
) -> ActionKernel:
    """Build an Action Kernel whose handler records one side effect.

    The provider receipt is kept in a process-local execution ledger (with the
    literal workspace id) while the outbox intent row is persisted in the fake
    durable substrate. This mirrors the WP4 durable-path fakes.
    """

    result = handler_result or {"ok": True, "object_id": "obj-wp5"}

    def handler(params: dict[str, Any], intent: Any) -> dict[str, Any]:
        calls.append(1)
        return copy.deepcopy(result)

    kernel = ActionKernel(db=db, allow_in_memory=True, decision_gate=gate)
    kernel.register(
        ActionContract(
            action_type,
            risk_level="high",
            requires_approval=True,
            inline_with_decision=True,
            decision_action=action_type,
            handler=handler,
        )
    )
    kernel.executor = ExternalActionExecutor(
        ExecutionLedger(db=None, allow_in_memory=True)
    )
    return kernel


def build_mission_capability(
    *,
    kernel: ActionKernel,
    mission_id: str,
    task_id: str,
    action_type: str = "mission_action",
) -> Capability:
    """Bind an ACTION_KERNEL Director capability to the governed kernel.

    The handler forwards the task's authoritative decision into the kernel and
    carries mission/task provenance in the persisted action parameters.
    """

    async def handler(params: dict[str, Any]) -> dict[str, Any]:
        return await kernel.execute(
            workspace_id=params["workspace_id"],
            action_type=action_type,
            parameters={
                "mission_id": mission_id,
                "task_id": task_id,
                "decision_id": params["decision_id"],
            },
            risk_level="high",
            decision_id=params["decision_id"],
            idempotency_key=params["idempotency_key"],
            correlation_id=params.get("correlation_id"),
            source="wp5-mission-proof",
            metadata={"mission_id": mission_id, "task_id": task_id},
        )

    return Capability(
        name=action_type,
        sector=Sector.HEALTH,
        description="WP5 governed mission action",
        handler=handler,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=ExecutionGovernanceMode.ACTION_KERNEL,
        action_kernel_handler=handler,
    )


def build_mission_task(
    *,
    task_id: str,
    mission_id: str,
    workspace_id: str,
    decision_id: str,
    idempotency_key: str,
    action_type: str = "mission_action",
    status: Status = Status.APPROVED,
    correlation_id: str = "corr-wp5",
) -> Task:
    return Task(
        id=task_id,
        sector=Sector.HEALTH,
        description="WP5 governed mission task",
        capability=action_type,
        authority=Authority.AUTO,
        risk=Risk.LOW,
        params={
            "workspace_id": workspace_id,
            "decision_id": decision_id,
            "idempotency_key": idempotency_key,
            "correlation_id": correlation_id,
        },
        status=status,
        workspace_id=workspace_id,
        mission_id=mission_id,
    )


# ---------------------------------------------------------------------------
# Mission Runtime v2 store + adapter
# ---------------------------------------------------------------------------


class MemoryMissionRuntimeStore:
    """Minimal in-process Mission Runtime store for one approved workspace task.

    Only the surface used by ``execute_approved_task`` is implemented, with
    deterministic event sequencing and idempotency so replay is observable.
    """

    def __init__(
        self,
        *,
        mission_id: str = "mission-rt",
        workspace_id: str = "ws-rt",
        task_id: str = "task-rt",
        engine_id: str = "engine-rt",
        capability: str = "research.analyze",
        mission_status: str = "running",
    ) -> None:
        self.mission_id = mission_id
        self.workspace_id = workspace_id
        self.task_id = task_id
        self.engine_id = engine_id
        self.capability = capability
        state = MissionStateMachine.initial_state([task_id])
        state["task_status"][task_id] = "approved"
        state["task_assignments"][task_id] = {
            "engine_id": engine_id,
            "capability": capability,
        }
        self.row = {
            "mission_id": mission_id,
            "scope_type": "workspace",
            "workspace_id": workspace_id,
            "version": 0,
            "status": mission_status,
            "phase": "execution",
            "task_ids": [task_id],
            "state_snapshot": state,
        }
        self.task = {
            "id": task_id,
            "scope_type": "workspace",
            "workspace_id": workspace_id,
            "status": "approved",
            "payload": {
                "id": task_id,
                "scope_type": "workspace",
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "status": "approved",
                "approved_by": "operator-wp5",
                "approved_at": "2026-01-01T00:00:00+00:00",
                "depends_on": [],
            },
        }
        self.events: list[dict[str, Any]] = []
        self._idempotency: dict[str, str] = {}
        self.workspace_admission_policy = {
            "schema_version": "kdo.director.mission-admission-policy.v1",
            "enabled": True,
            "auto_admit_actions": [],
            "approval_modes": {},
            "max_estimated_tokens": 12000,
            "max_tasks": 6,
            "allowed_specialists": [
                {"engine_id": engine_id, "capability": capability},
            ],
        }

    async def get_workspace_admission_policy_record(self, workspace_id: str):
        if workspace_id != self.workspace_id:
            return None
        return {
            "workspace_id": workspace_id,
            "policy": copy.deepcopy(self.workspace_admission_policy),
            "revision": 1,
            "updated_at": "2026-01-01T00:00:00+00:00",
        }

    async def get_mission(
        self, *, mission_id: str, scope_type: str, workspace_id: str | None = None
    ) -> dict[str, Any] | None:
        if (
            mission_id != self.mission_id
            or scope_type != "workspace"
            or workspace_id != self.workspace_id
        ):
            return None
        return copy.deepcopy(self.row)

    async def get_workspace_task(
        self, *, task_id: str, workspace_id: str, mission_id: str
    ) -> dict[str, Any] | None:
        if (
            workspace_id != self.workspace_id
            or mission_id != self.mission_id
            or task_id != self.task_id
        ):
            return None
        return copy.deepcopy(self.task)

    async def find_event(
        self,
        *,
        mission_id: str,
        scope_type: str,
        workspace_id: str | None,
        idempotency_key: str,
        event_type: str,
        task_id: str | None,
    ) -> dict[str, Any] | None:
        for event in self.events:
            if (
                event["idempotency_key"] == idempotency_key
                and event["event_type"] == event_type
                and event.get("task_id") == task_id
            ):
                return copy.deepcopy(event)
        return None

    async def append_event(self, event: Any) -> dict[str, Any]:
        existing = self._idempotency.get(event.idempotency_key)
        if existing is not None:
            if existing != event.request_fingerprint:
                return {"error": "event_idempotency_conflict"}
            return {"replayed": True, "version": self.row["version"]}
        if event.expected_version != self.row["version"]:
            return {"error": "mission_version_conflict"}
        sync = event.task_sync
        if sync:
            target = sync["target_status"]
            current = self.task["status"]
            if current != target and current not in set(sync["expected_statuses"]):
                return {"error": "atomic_task_sync_status_conflict"}
            if current != target:
                self.task["status"] = target
                self.task["payload"]["status"] = target
                if sync.get("result") is not None:
                    self.task["payload"]["result"] = copy.deepcopy(sync["result"])
                if sync.get("error") is not None:
                    self.task["payload"]["error"] = sync["error"]
        version = self.row["version"] + 1
        self.row.update(
            {
                "version": version,
                "status": event.status,
                "phase": event.phase,
                "state_snapshot": copy.deepcopy(dict(event.state_snapshot)),
            }
        )
        self.events.append(
            {
                "mission_id": self.mission_id,
                "scope_type": "workspace",
                "workspace_id": self.workspace_id,
                "sequence_number": version,
                "event_type": event.event_type,
                "idempotency_key": event.idempotency_key,
                "actor_type": event.actor_type,
                "actor_id": event.actor_id,
                "task_id": event.task_id,
                "correlation_id": event.correlation_id,
                "evidence_refs": copy.deepcopy(list(event.evidence_refs)),
                "payload": copy.deepcopy(dict(event.payload)),
            }
        )
        self._idempotency[event.idempotency_key] = event.request_fingerprint
        return {"replayed": False, "version": version}

    def event_types(self) -> list[str]:
        return [event["event_type"] for event in self.events]


class RecordingNativeAdapter:
    """Read-only advisory adapter that records every invocation."""

    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(
        self,
        *,
        engine_id: str,
        capability: str = "research.analyze",
        status: str = "completed",
        confidence: float = 0.82,
    ) -> None:
        self.engine_id = engine_id
        self.capabilities = frozenset({capability})
        self.status = status
        self.confidence = confidence
        self.calls: list[Any] = []

    async def invoke(self, context: Any) -> EngineContribution:
        self.calls.append(context)
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status=self.status,
            summary="WP5 advisory contribution",
            findings=("wp5 finding",),
            recommendations=("wp5 recommendation",),
            evidence=({"ref": f"source:{self.engine_id}"},),
            confidence=self.confidence,
            source_metadata={"providers": ["local-fake"], "usage_tokens": 42},
            correlation_id=context.correlation_id,
        )


def build_mission_runtime(
    *,
    store: MemoryMissionRuntimeStore,
    adapter: RecordingNativeAdapter,
    authority: InMemoryMissionAuthorityStore,
) -> MissionOrchestrationRuntime:
    from services.director.execution_authority import MissionExecutionAuthority

    registry = AdapterRegistry()
    registry.register(adapter)
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        execution_authority=MissionExecutionAuthority(
            authority, require_legacy_admission=False
        ),
    )


def register_v2_mission(
    authority: InMemoryMissionAuthorityStore,
    store: MemoryMissionRuntimeStore,
    *,
    status: str | None = None,
) -> None:
    authority.register_v2_mission(
        {
            "mission_id": store.mission_id,
            "scope_type": "workspace",
            "workspace_id": store.workspace_id,
            "status": status or store.row["status"],
            "task_ids": [store.task_id],
        }
    )


# ---------------------------------------------------------------------------
# Evidence / receipt assembly
# ---------------------------------------------------------------------------


def assemble_mission_receipt(
    *,
    mission_id: str,
    task_id: str,
    workspace_id: str,
    decision_id: str,
    kernel_result: Mapping[str, Any],
    outbox_row: Mapping[str, Any],
    ledger_record: Any,
) -> dict[str, Any]:
    """Link mission, task, intent, workspace and provider receipt in one record."""
    receipt = (kernel_result.get("output") or {}).get("receipt") or {}
    return {
        "mission_id": mission_id,
        "task_id": task_id,
        "workspace_id": workspace_id,
        "decision_id": decision_id,
        "action_type": kernel_result.get("action_type"),
        "intent_id": kernel_result.get("intent_id"),
        "execution_id": kernel_result.get("execution_id"),
        "status": kernel_result.get("status"),
        "provider": receipt.get("provider"),
        "provider_object_id": receipt.get("provider_object_id"),
        "outbox_intent_id": outbox_row.get("intent_id"),
        "outbox_workspace_id": outbox_row.get("workspace_id"),
        "outbox_decision_id": outbox_row.get("decision_id"),
        "outbox_status": outbox_row.get("status"),
        "outbox_execution_id": outbox_row.get("execution_id"),
        "outbox_mission_id": (outbox_row.get("parameters") or {}).get("mission_id"),
        "outbox_task_id": (outbox_row.get("parameters") or {}).get("task_id"),
        "ledger_execution_id": getattr(ledger_record, "execution_id", None),
        "ledger_workspace_id": getattr(ledger_record, "workspace_id", None),
        "ledger_action": getattr(ledger_record, "action", None),
        "ledger_idempotency_key": getattr(ledger_record, "idempotency_key", None),
        "ledger_status": getattr(ledger_record, "status", None),
    }


# ---------------------------------------------------------------------------
# OODA outcome bridge
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VerifiedOutcome:
    verified: bool
    outcome: str | None
    score: float | None
    reason: str


def verified_outcome_from_kernel_result(result: Mapping[str, Any]) -> VerifiedOutcome:
    """Derive an OODA outcome only from authoritative terminal evidence.

    A success needs both the canonical Action Kernel receipt (execution_id and
    intent_id) and a succeeded status. An uncertain/approval/governance result
    is not authoritative and must never be learned as success.
    """
    status = str(result.get("status") or "").strip().lower()
    has_receipt = bool(result.get("execution_id") and result.get("intent_id"))
    if status == "succeeded" and has_receipt:
        return VerifiedOutcome(True, "success", 1.0, "action_kernel_receipt")
    if status == "failed":
        return VerifiedOutcome(True, "failure", 0.0, "action_kernel_terminal_failure")
    return VerifiedOutcome(
        False,
        None,
        None,
        f"non_authoritative_status:{status or 'unknown'}",
    )


def verified_outcome_from_contribution(contribution: EngineContribution) -> VerifiedOutcome:
    """Derive an OODA outcome from a Mission Runtime advisory contribution.

    The runtime only persists bounded, attributed contributions; ``completed``
    and ``partial`` are authoritative advisory outcomes. ``unavailable`` is not
    an outcome and is withheld.
    """
    status = str(contribution.status or "").strip().lower()
    if status == "completed":
        score = contribution.confidence if contribution.confidence is not None else 1.0
        return VerifiedOutcome(True, "success", float(score), "runtime_contribution_completed")
    if status == "partial":
        score = contribution.confidence if contribution.confidence is not None else 0.5
        return VerifiedOutcome(True, "partial", float(score), "runtime_contribution_partial")
    if status == "failed":
        return VerifiedOutcome(True, "failure", 0.0, "runtime_contribution_failed")
    return VerifiedOutcome(False, None, None, f"non_authoritative_status:{status or 'unknown'}")


def seed_ooda_decision(
    loop: Any,
    decision_id: str,
    *,
    state: str = "mission",
    action: str = "act",
    workspace_id: str | None = None,
) -> None:
    """Seed workspace-bound decision history for OODA boundary tests."""
    loop.intelligence._decision_history.append(
        {
            "workspace_id": workspace_id,
            "decision": {
                "decision_id": decision_id,
                "workspace_id": workspace_id,
                "state": state,
                "action": action,
            },
        }
    )


async def deliver_verified_outcome(
    loop: Any,
    *,
    decision_id: str,
    verified: VerifiedOutcome,
    correlation_id: str | None = None,
) -> bool:
    """Deliver execution telemetry; do not turn it into business outcome proof.

    Verified Action Kernel receipts and Mission Runtime task contributions
    prove execution/task status only. They are not independently measured
    business results, so workforce transport must not update OODA learning.
    """
    before = loop._metrics.verified_outcomes_learned
    await loop._handle_workforce_execution_result({
        "workspace_id": getattr(loop, "workspace_id", None),
        "verified_outcome": bool(verified.verified),
        "decision_id": decision_id,
        "correlation_id": correlation_id,
        "outcome_evidence": {
            "outcome": verified.outcome,
            "score": verified.score,
            "decision_id": decision_id,
            "reason": verified.reason,
            "outcome_kind": "execution_receipt",
            "business_outcome_verified": False,
            "verified_by": "server_execution_receipt_verifier" if verified.verified else None,
        } if verified.verified else None,
    })
    return loop._metrics.verified_outcomes_learned > before

def stable_id(prefix: str, *parts: str) -> str:
    material = "|".join(parts)
    return f"{prefix}_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
