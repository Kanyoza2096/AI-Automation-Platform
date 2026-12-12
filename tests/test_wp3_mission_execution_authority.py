"""WP3: one canonical mission execution authority at the real dispatch boundary."""
from __future__ import annotations

import pytest

from services.action_kernel import ActionContract, ActionKernel
from services.director import Director
from services.director.execution_authority import (
    InMemoryMissionAuthorityStore,
    MissionAuthorityDenied,
    MissionExecutionAuthority,
    SupabaseMissionAuthorityStore,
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
from services.director.orchestration.contracts import (
    AdapterRegistry,
    EngineContribution,
    MissionTaskContext,
)
from services.director.orchestration.runtime import MissionOrchestrationRuntime


def _capability(mode=ExecutionGovernanceMode.READ_ONLY, handler=None):
    return Capability(
        name="review_task",
        sector=Sector.HEALTH,
        description="review",
        handler=handler or (lambda _params: {"ok": True}),
        authority=Authority.AUTO,
        risk=Risk.LOW,
        governance_mode=mode,
        action_kernel_handler=(
            (handler or (lambda _params: {"ok": True}))
            if mode == ExecutionGovernanceMode.ACTION_KERNEL
            else None
        ),
    )


def _task(
    *,
    task_id="task-1",
    mission_id="mission-1",
    workspace_id="ws-1",
    params=None,
    proposal_id=None,
):
    return Task(
        id=task_id,
        sector=Sector.HEALTH,
        description="review task",
        capability="review_task",
        authority=Authority.AUTO,
        risk=Risk.LOW,
        params=params or {},
        status=Status.APPROVED,
        workspace_id=workspace_id,
        mission_id=mission_id,
        proposal_id=proposal_id,
    )


def _v2_mission(
    *,
    mission_id="mission-1",
    workspace_id="ws-1",
    status="running",
    task_ids=("task-1",),
    scope_type="workspace",
):
    return {
        "mission_id": mission_id,
        "scope_type": scope_type,
        "workspace_id": workspace_id,
        "version": 1,
        "status": status,
        "phase": "execution",
        "plan_id": "plan-1",
        "task_ids": list(task_ids),
        "state_snapshot": {},
    }


@pytest.mark.asyncio
async def test_mission_task_without_admission_is_denied():
    authority = MissionExecutionAuthority(InMemoryMissionAuthorityStore())
    task = _task()

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_task(task=task, capability=_capability())

    assert exc.value.reason == "mission_admission_required"
    assert exc.value.decision.allowed is False


@pytest.mark.asyncio
async def test_legacy_admission_requires_task_membership():
    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission({
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_ids": ["other-task"],
    })
    authority = MissionExecutionAuthority(store)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_task(task=_task(), capability=_capability())

    assert exc.value.reason == "task_not_in_mission_admission"


@pytest.mark.asyncio
async def test_legacy_admission_allows_only_its_own_task():
    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission({
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_ids": ["task-1"],
    })
    authority = MissionExecutionAuthority(store)

    decision = await authority.require_task(task=_task(), capability=_capability())

    assert decision.allowed is True
    assert decision.owner == "legacy_director"
    assert decision.admission_source == "director_mission_admissions"


@pytest.mark.asyncio
async def test_v2_mission_owns_execution_and_legacy_director_is_denied():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission())
    store.register_legacy_admission({
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_ids": ["task-1"],
    })
    authority = MissionExecutionAuthority(store)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_task(task=_task(), capability=_capability())

    assert exc.value.reason == "canonical_mission_runtime_owns_execution"
    assert exc.value.decision.owner == "mission_runtime_v2"


@pytest.mark.asyncio
async def test_v2_ownership_wins_over_missing_decision_context():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission())
    authority = MissionExecutionAuthority(store)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_task(
            task=_task(),
            capability=_capability(ExecutionGovernanceMode.ACTION_KERNEL),
        )

    assert exc.value.reason == "canonical_mission_runtime_owns_execution"
    assert exc.value.decision.owner == "mission_runtime_v2"


@pytest.mark.asyncio
async def test_v2_ownership_wins_over_unapproved_legacy_proposal():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission())
    authority = MissionExecutionAuthority(store)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_task(
            task=_task(proposal_id="proposal-1"),
            capability=_capability(ExecutionGovernanceMode.ACTION_KERNEL),
            proposal=None,
        )

    assert exc.value.reason == "canonical_mission_runtime_owns_execution"


@pytest.mark.asyncio
async def test_v2_mission_requires_active_status_at_execution_boundary():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission(status="completed"))
    authority = MissionExecutionAuthority(store, require_legacy_admission=False)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_mission(
            mission_id="mission-1", workspace_id="ws-1", task_id="task-1"
        )

    assert exc.value.reason == "mission_not_active"


@pytest.mark.asyncio
async def test_v2_mission_requires_task_membership_at_execution_boundary():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission(task_ids=("other-task",)))
    authority = MissionExecutionAuthority(store, require_legacy_admission=False)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_mission(
            mission_id="mission-1", workspace_id="ws-1", task_id="task-1"
        )

    assert exc.value.reason == "task_not_in_mission"


@pytest.mark.asyncio
async def test_blank_decision_id_is_not_authorization_for_mission_execution():
    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission({
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_ids": ["task-1"],
    })
    authority = MissionExecutionAuthority(store)
    task = _task(params={"decision_id": "   "})

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_task(
            task=task,
            capability=_capability(ExecutionGovernanceMode.ACTION_KERNEL),
        )

    assert exc.value.reason == "decision_context_required"
    assert exc.value.decision.decision_present is False


@pytest.mark.asyncio
async def test_valid_decision_id_allows_action_kernel_mission_task():
    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission({
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_ids": ["task-1"],
    })
    authority = MissionExecutionAuthority(store)

    decision = await authority.require_task(
        task=_task(params={"decision_id": " dec-1 "}),
        capability=_capability(ExecutionGovernanceMode.ACTION_KERNEL),
    )

    assert decision.allowed is True
    assert decision.decision_present is True


@pytest.mark.asyncio
async def test_authority_store_failure_fails_closed():
    class BrokenStore(InMemoryMissionAuthorityStore):
        async def get_v2_mission(self, *, mission_id, workspace_id):
            raise RuntimeError("admission_read_failed")

    authority = MissionExecutionAuthority(BrokenStore())

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_task(task=_task(), capability=_capability())

    assert exc.value.reason == "mission_authority_store_unavailable"


@pytest.mark.asyncio
async def test_supabase_authority_treats_missing_v2_relation_as_absent():
    class MissingRelationQuery:
        def select(self, *_args, **_kwargs):
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def is_(self, *_args, **_kwargs):
            return self

        def limit(self, *_args, **_kwargs):
            return self

        def execute(self):
            raise RuntimeError('relation "director_missions" does not exist')

    class MissingRelationSupabase:
        def table(self, _name):
            return MissingRelationQuery()

    class MissingRelationStore:
        def __init__(self):
            self.supabase = MissingRelationSupabase()
            self.last_error = None

        async def _execute_with_retry(self, _operation, fn):
            try:
                return fn()
            except Exception as exc:
                self.last_error = exc
                raise

    store = SupabaseMissionAuthorityStore(MissingRelationStore())

    assert await store.get_v2_mission(mission_id="mission-1", workspace_id="ws-1") is None


@pytest.mark.asyncio
async def test_non_mission_task_keeps_existing_governance_path():
    authority = MissionExecutionAuthority(InMemoryMissionAuthorityStore())
    task = _task(mission_id=None, workspace_id=None)

    decision = await authority.require_task(task=task, capability=_capability())

    assert decision.allowed is True
    assert decision.owner == "non_mission"


@pytest.mark.asyncio
async def test_direct_execute_api_refuses_mission_staged_capability():
    director = Director(supabase_client=None)

    result = await director.execute_capability(
        "calculate_brand_health", {"brand_id": "brand-1"}
    )

    assert result["ok"] is False
    assert result["status"] == "governance_required"
    assert result["error"] == "mission_execution_requires_orchestration"


@pytest.mark.asyncio
async def test_director_denies_unadmitted_mission_task_before_handler(monkeypatch):
    director = Director(supabase_client=None)
    calls = []
    director.capabilities["review_task"] = _capability(handler=lambda params: calls.append(params))
    director.set_execution_authority(
        MissionExecutionAuthority(InMemoryMissionAuthorityStore())
    )
    task = _task()
    director.tasks[task.id] = task
    events = []
    monkeypatch.setattr(
        "services.director.core._publish_event",
        lambda name, payload=None: events.append((name, payload or {})),
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.FLAGGED
    assert result.error == "mission_authority_denied:mission_admission_required"
    assert calls == []
    assert any(name == "mission_execution_denied" for name, _ in events)


@pytest.mark.asyncio
async def test_director_defers_v2_owned_task_without_mutating_canonical_status(monkeypatch):
    director = Director(supabase_client=None)
    calls = []
    director.capabilities["review_task"] = _capability(handler=lambda params: calls.append(params))
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission())
    director.set_execution_authority(MissionExecutionAuthority(store))
    task = _task()
    director.tasks[task.id] = task
    events = []
    monkeypatch.setattr(
        "services.director.core._publish_event",
        lambda name, payload=None: events.append((name, payload or {})),
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.APPROVED
    assert calls == []
    assert task.id in director._mission_owned_by_v2
    assert any(name == "mission_execution_owner_v2" for name, _ in events)


@pytest.mark.asyncio
async def test_director_defers_store_unavailable_without_mutating_status(monkeypatch):
    class BrokenStore(InMemoryMissionAuthorityStore):
        async def get_v2_mission(self, *, mission_id, workspace_id):
            raise RuntimeError("admission_read_failed")

    director = Director(supabase_client=None)
    calls = []
    director.capabilities["review_task"] = _capability(handler=lambda params: calls.append(params))
    director.set_execution_authority(MissionExecutionAuthority(BrokenStore()))
    task = _task()
    director.tasks[task.id] = task
    events = []
    monkeypatch.setattr(
        "services.director.core._publish_event",
        lambda name, payload=None: events.append((name, payload or {})),
    )

    result = await director._execute_async(task.id)

    assert result.status is Status.APPROVED
    assert calls == []
    assert any(name == "mission_execution_deferred" for name, _ in events)


@pytest.mark.asyncio
async def test_director_allows_admitted_legacy_mission_task():
    director = Director(supabase_client=None)
    calls = []
    director.capabilities["review_task"] = _capability(
        handler=lambda params: calls.append(params) or {"ok": True}
    )
    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission({
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "task_ids": ["task-1"],
    })
    director.set_execution_authority(MissionExecutionAuthority(store))
    task = _task()
    director.tasks[task.id] = task

    result = await director._execute_async(task.id)

    assert result.status is Status.COMPLETED
    assert calls == [{}]


@pytest.mark.asyncio
async def test_runtime_denies_inactive_mission_before_adapter_lookup():
    class FakeStore:
        async def find_event(self, **_kwargs):
            return None

        async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
            return _v2_mission(status="completed", task_ids=("task-1",))

        async def get_workspace_task(self, **_kwargs):
            return {
                "id": "task-1",
                "workspace_id": "ws-1",
                "scope_type": "workspace",
                "status": "approved",
                "payload": {
                    "approved_by": "operator",
                    "mission_id": "mission-1",
                    "workspace_id": "ws-1",
                    "scope_type": "workspace",
                    "status": "approved",
                },
            }

    class FakeAdapters:
        def __init__(self):
            self.looked_up = False

        def get(self, engine_id):
            self.looked_up = True
            raise AssertionError("adapter lookup must not happen before authority")

    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission(status="completed"))
    adapters = FakeAdapters()
    runtime = MissionOrchestrationRuntime(
        store=FakeStore(),
        adapters=adapters,
        execution_authority=MissionExecutionAuthority(store, require_legacy_admission=False),
    )

    with pytest.raises(MissionAuthorityDenied) as exc:
        await runtime.execute_approved_task(
            mission_id="mission-1",
            workspace_id="ws-1",
            task_id="task-1",
            engine_id="engine-1",
            objective="review",
            inputs={},
            idempotency_prefix="attempt-1",
            correlation_id="corr-1",
        )

    assert exc.value.reason == "mission_not_active"
    assert adapters.looked_up is False


class _FakeAdapter:
    engine_id = "engine-1"
    capabilities = frozenset({"review_task"})
    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(self):
        self.calls = 0

    async def invoke(self, context):
        self.calls += 1
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status="completed",
            summary="done",
            correlation_id=context.correlation_id,
            scope_type=context.scope_type,
        )


def _context():
    return MissionTaskContext(
        task_id="task-1",
        mission_id="mission-1",
        workspace_id="ws-1",
        capability="review_task",
        objective="review",
        correlation_id="corr-1",
        scope_type="workspace",
    )


@pytest.mark.asyncio
async def test_adapter_registry_guard_denies_before_adapter_invoke():
    adapter = _FakeAdapter()
    registry = AdapterRegistry()
    registry.register(adapter)
    authority = MissionExecutionAuthority(InMemoryMissionAuthorityStore())
    registry.set_execution_guard(authority.require_context)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await registry.invoke("engine-1", _context())

    assert exc.value.reason == "mission_runtime_admission_required"
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_adapter_registry_guard_allows_admitted_mission():
    adapter = _FakeAdapter()
    registry = AdapterRegistry()
    registry.register(adapter)
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_v2_mission())
    authority = MissionExecutionAuthority(store, require_legacy_admission=False)
    registry.set_execution_guard(authority.require_context)

    contribution = await registry.invoke("engine-1", _context())

    assert adapter.calls == 1
    assert contribution.task_id == "task-1"
    assert contribution.authority == "none"


@pytest.mark.asyncio
async def test_action_kernel_whitespace_decision_does_not_execute_inline():
    calls = []

    async def handler(_params, _intent):
        calls.append(True)
        return {"status": "succeeded"}

    kernel = ActionKernel(db=None, allow_in_memory=True, decision_gate=object())
    kernel.register(ActionContract(
        action_type="publish_test",
        risk_level="low",
        requires_approval=True,
        handler=handler,
    ))

    result = await kernel.execute(
        workspace_id="ws-1",
        action_type="publish_test",
        parameters={},
        risk_level="low",
        decision_id="   ",
        idempotency_key="idem-1",
        source="test",
    )

    assert result["status"] == "governance_required"
    assert calls == []


@pytest.mark.asyncio
async def test_action_kernel_whitespace_decision_is_not_approvable():
    kernel = ActionKernel(db=None, allow_in_memory=True, decision_gate=object())
    kernel.register(ActionContract(
        action_type="publish_test",
        risk_level="low",
        requires_approval=True,
        handler=lambda _params, _intent: {"status": "succeeded"},
    ))

    accepted = await kernel.enqueue(
        workspace_id="ws-1",
        action_type="publish_test",
        parameters={},
        risk_level="low",
        decision_id="dec-1",
        idempotency_key="idem-1",
        source="test",
    )
    row = kernel._memory_intents[accepted["intent_id"]]
    row["decision_id"] = "   "
    row["status"] = "approval_required"

    with pytest.raises(ValueError, match="governance decision required"):
        await kernel.approve(
            workspace_id="ws-1",
            intent_id=accepted["intent_id"],
            approver_id="operator-1",
            approver_role="operator",
        )


@pytest.mark.asyncio
async def test_action_kernel_worker_whitespace_decision_reholds_without_handler():
    calls = []

    async def handler(_params, _intent):
        calls.append(True)
        return {"status": "succeeded"}

    kernel = ActionKernel(db=None, allow_in_memory=True, decision_gate=object())
    kernel.register(ActionContract(
        action_type="publish_test",
        risk_level="low",
        requires_approval=True,
        handler=handler,
    ))

    result = await kernel.process_outbox_row({
        "intent_id": "act-1",
        "workspace_id": "ws-1",
        "action_type": "publish_test",
        "parameters": {},
        "risk_level": "low",
        "decision_id": "   ",
        "idempotency_key": "idem-1",
        "source": "test",
        "status": "processing",
        "lease_token": "lease-1",
        "approved": True,
        "approved_by": "operator-1",
        "approved_role": "operator",
        "approved_at": "2026-01-01T00:00:00+00:00",
    })

    assert result["status"] == "governance_required"
    assert calls == []


def _workspace_native_mission(**overrides):
    row = _v2_mission()
    row.update({
        "plan_id": None,
        "workspace_plan_id": "wplan-1",
        "workspace_admission_idempotency_key": "wadmit-1",
    })
    row.update(overrides)
    return row


def _workspace_native_receipt(**overrides):
    row = {
        "workspace_id": "ws-1",
        "idempotency_key": "wadmit-1",
        "plan_id": "wplan-1",
        "mission_id": "mission-1",
        "proposal_id": "proposal-1",
        "request_fingerprint": "a" * 64,
        "policy_revision": 4,
        "decision": "auto_admit",
        "approval_mode": "none",
        "provenance": {
            "source": "workspace_policy",
            "policy_revision": 4,
            "policy_updated_by": "owner-1",
            "action_type": "scheduled_content_research",
        },
        "task_ids": ["task-1"],
    }
    row.update(overrides)
    return row


@pytest.mark.asyncio
async def test_workspace_native_policy_receipt_satisfies_runtime_authority_without_legacy_receipt():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_workspace_native_mission())
    store.register_workspace_admission(_workspace_native_receipt())
    # Durable stores require legacy receipts by default. The native reference
    # must select its own exact receipt rather than requiring a compatibility row.
    authority = MissionExecutionAuthority(store, require_legacy_admission=True)

    decision = await authority.require_mission(
        mission_id="mission-1", workspace_id="ws-1", task_id="task-1", mode="advisory"
    )

    assert decision.allowed is True
    assert decision.owner == "mission_runtime_v2"
    assert decision.admission_source == "director_workspace_mission_admissions"
    assert decision.reason == "workspace_policy_mission_admission_verified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receipt_overrides", "expected_reason"),
    [
        ({"workspace_id": "ws-other"}, "workspace_mission_admission_required"),
        ({"mission_id": "mission-other"}, "workspace_mission_admission_receipt_invalid"),
        ({"plan_id": "wplan-other"}, "workspace_mission_admission_receipt_invalid"),
        ({"task_ids": ["task-other"]}, "workspace_mission_admission_receipt_invalid"),
        ({"decision": "approval_required"}, "workspace_mission_admission_receipt_invalid"),
        ({"approval_mode": "single"}, "workspace_mission_admission_receipt_invalid"),
        ({"provenance": {"source": "human_approval", "policy_revision": 4}}, "workspace_mission_admission_receipt_invalid"),
        ({"provenance": {"source": "workspace_policy", "policy_revision": 3, "action_type": "scheduled_content_research"}}, "workspace_mission_admission_receipt_invalid"),
    ],
)
async def test_workspace_native_receipt_must_match_exact_scope_and_auto_admit_policy(
    receipt_overrides, expected_reason
):
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_workspace_native_mission())
    store.register_workspace_admission(_workspace_native_receipt(**receipt_overrides))
    authority = MissionExecutionAuthority(store, require_legacy_admission=True)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_mission(
            mission_id="mission-1", workspace_id="ws-1", task_id="task-1"
        )

    assert exc.value.reason == expected_reason


@pytest.mark.asyncio
async def test_workspace_native_mission_missing_receipt_fails_closed_without_legacy_fallback():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_workspace_native_mission())
    store.register_legacy_admission({
        "workspace_id": "ws-1", "mission_id": "mission-1", "task_ids": ["task-1"]
    })
    authority = MissionExecutionAuthority(store, require_legacy_admission=True)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_mission(
            mission_id="mission-1", workspace_id="ws-1", task_id="task-1"
        )

    assert exc.value.reason == "workspace_mission_admission_required"


@pytest.mark.asyncio
async def test_workspace_native_mission_rejects_incomplete_reference_pair():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_workspace_native_mission(workspace_admission_idempotency_key=None))
    authority = MissionExecutionAuthority(store, require_legacy_admission=True)

    with pytest.raises(MissionAuthorityDenied) as exc:
        await authority.require_mission(
            mission_id="mission-1", workspace_id="ws-1", task_id="task-1"
        )

    assert exc.value.reason == "workspace_mission_admission_reference_invalid"


@pytest.mark.asyncio
async def test_supabase_workspace_admission_lookup_is_exactly_workspace_and_key_scoped():
    class Query:
        def __init__(self):
            self.filters = []
            self.table_name = None

        def select(self, columns):
            self.columns = columns
            return self

        def eq(self, key, value):
            self.filters.append((key, value))
            return self

        def limit(self, count):
            self.limit_value = count
            return self

        def execute(self):
            return type("Response", (), {"data": [_workspace_native_receipt()]})()

    class Supabase:
        def __init__(self):
            self.query = Query()

        def table(self, name):
            self.query.table_name = name
            return self.query

    class Store:
        def __init__(self):
            self.supabase = Supabase()
            self.last_error = None

        async def _execute_with_retry(self, _operation, fn):
            return fn()

    store = Store()
    authority_store = SupabaseMissionAuthorityStore(store)
    receipt = await authority_store.get_workspace_admission(
        workspace_id="ws-1", idempotency_key="wadmit-1"
    )

    assert receipt["mission_id"] == "mission-1"
    assert store.supabase.query.table_name == "director_workspace_mission_admissions"
    assert store.supabase.query.filters == [
        ("workspace_id", "ws-1"), ("idempotency_key", "wadmit-1")
    ]
    assert store.supabase.query.limit_value == 1


@pytest.mark.asyncio
async def test_adapter_registry_guard_accepts_native_workspace_policy_receipt():
    adapter = _FakeAdapter()
    registry = AdapterRegistry()
    registry.register(adapter)
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission(_workspace_native_mission())
    store.register_workspace_admission(_workspace_native_receipt())
    authority = MissionExecutionAuthority(store, require_legacy_admission=True)
    registry.set_execution_guard(authority.require_context)

    contribution = await registry.invoke("engine-1", _context())

    assert adapter.calls == 1
    assert contribution.task_id == "task-1"
    assert contribution.authority == "none"


@pytest.mark.asyncio
async def test_manual_content_admission_receipt_is_valid_for_execution_authority():
    store = InMemoryMissionAuthorityStore()
    store.register_v2_mission({
        **_v2_mission(),
        "workspace_plan_id": "workspace-plan-1",
        "workspace_admission_idempotency_key": "workspace-admit-1",
    })
    class ReceiptStore(InMemoryMissionAuthorityStore):
        async def get_workspace_admission(self, *, workspace_id, idempotency_key):
            return {
                "workspace_id": workspace_id,
                "mission_id": "mission-1",
                "plan_id": "workspace-plan-1",
                "idempotency_key": idempotency_key,
                "task_ids": ["task-1"],
                "decision": "auto_admit",
                "approval_mode": "none",
                "policy_revision": 8,
                "provenance": {
                    "source": "workspace_policy",
                    "policy_revision": 8,
                    "action_type": "manual_content_research",
                },
            }
    store = ReceiptStore()
    store.register_v2_mission({
        **_v2_mission(),
        "workspace_plan_id": "workspace-plan-1",
        "workspace_admission_idempotency_key": "workspace-admit-1",
    })
    decision = await MissionExecutionAuthority(store).require_mission(
        mission_id="mission-1", workspace_id="ws-1", task_id="task-1"
    )
    assert decision.allowed is True
    assert decision.reason == "workspace_policy_mission_admission_verified"
