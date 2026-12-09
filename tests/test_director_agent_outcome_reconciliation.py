"""Restart-safe reconciliation of an unresolved advisory agent outcome.

A process restart can leave an agent ``running`` or ``outcome_unknown`` with no
writer left to finish it. Those states force the mission health projection to
``UNESTABLISHED``, so the mission could never complete, fail or close. The
reconciliation path only allows a terminal failure resolution and never
dispatches an adapter, records a contribution or grants execution authority.
"""
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director import Director, create_app
from services.director.orchestration import (
    AdapterRegistry,
    MissionOrchestrationRuntime,
    MissionStateMachine,
    MissionTransitionRejected,
)
from services.director.orchestration.mission_health import DEGRADED, UNESTABLISHED
from services.director.orchestration.state_machine import (
    MissionEventCommand,
    MissionRuntimeSnapshot,
)

from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


HEADERS = {"Authorization": "Bearer valid-user-session"}


def _state_snapshot(agent_status):
    state = MissionStateMachine.initial_state(["task-a"])
    state["agents"] = {
        "agent-a": {
            "agent_id": "agent-a",
            "task_id": "task-a",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "role": "Independent researcher",
            "status": agent_status,
        }
    }
    return state


def _snapshot(agent_status):
    return MissionRuntimeSnapshot(
        mission_id="mission-agent-test",
        scope_type="workspace",
        workspace_id="workspace-agent-test",
        version=0,
        status="running",
        phase="collaboration",
        task_ids=("task-a",),
        state_snapshot=_state_snapshot(agent_status),
    )


def _command(status):
    return MissionEventCommand(
        event_type="agent.status.changed",
        idempotency_key=f"agent-outcome-{status}",
        actor_type="director",
        actor_id="director",
        correlation_id="corr-agent-outcome",
        payload={"agent_id": "agent-a", "status": status, "reason": "restart left no writer"},
    )


def _runtime():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter("content_intelligence", "Research contribution.")
    registry.register(adapter)
    return store, adapter, MissionOrchestrationRuntime(store=store, adapters=registry)


async def _unknown_agent_runtime():
    store, adapter, runtime = _runtime()
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="agent-a",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Independent researcher",
        idempotency_key="spawn-agent-a",
        correlation_id="corr-agent-outcome",
    )
    await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-a",
        status="running",
        idempotency_key="agent-a-running",
        correlation_id="corr-agent-outcome",
    )
    await runtime.update_agent_status(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-a",
        status="outcome_unknown",
        idempotency_key="agent-a-outcome-unknown",
        correlation_id="corr-agent-outcome",
        reason="Advisory adapter invocation outcome is unknown: TimeoutError",
    )
    return store, adapter, runtime


def test_state_machine_never_resolves_an_unknown_outcome_as_success():
    machine = MissionStateMachine()

    with pytest.raises(MissionTransitionRejected, match="agent_status_transition_invalid"):
        machine.prepare(_snapshot("outcome_unknown"), _command("completed"))

    prepared = machine.prepare(_snapshot("outcome_unknown"), _command("terminated"))
    agent = prepared.next_snapshot.state_snapshot["agents"]["agent-a"]
    assert agent["status"] == "terminated"
    assert agent["reason"] == "restart left no writer"


@pytest.mark.asyncio
async def test_runtime_reconciles_unknown_outcome_without_adapter_dispatch():
    store, adapter, runtime = await _unknown_agent_runtime()
    events_before = len(store.events)

    snapshot = await runtime.reconcile_agent_outcome(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-a",
        outcome="terminated",
        operator_id="operator-1",
        reason="Process restarted during the advisory attempt.",
        idempotency_key="reconcile-agent-a-outcome",
        correlation_id="corr-agent-outcome",
    )

    assert adapter.calls == []
    assert snapshot.state_snapshot["agents"]["agent-a"]["status"] == "terminated"
    assert len(store.events) == events_before + 1
    event = store.events[-1]
    assert event["event_type"] == "agent.status.changed"
    assert event["actor_type"] == "director"
    assert event["task_id"] == store.task_id
    assert event["payload"]["prior_status"] == "outcome_unknown"
    assert event["payload"]["reconciliation_provenance"] == "operator_attested_outcome"
    assert event["payload"]["reconciled_by"] == "operator-1"
    assert event["payload"]["authority"] == "none"


@pytest.mark.asyncio
async def test_runtime_reconciliation_replay_does_not_append_a_second_event():
    store, _, runtime = await _unknown_agent_runtime()
    first = await runtime.reconcile_agent_outcome(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-a",
        outcome="failed",
        operator_id="operator-1",
        reason="No result was persisted for this attempt.",
        idempotency_key="reconcile-agent-a-outcome",
        correlation_id="corr-agent-outcome",
    )
    events_after_first = len(store.events)

    second = await runtime.reconcile_agent_outcome(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-a",
        outcome="failed",
        operator_id="operator-2",
        reason="Retry of the same operator reconciliation.",
        idempotency_key="reconcile-agent-a-outcome-retry",
        correlation_id="corr-agent-outcome-retry",
    )

    assert second.version == first.version
    assert len(store.events) == events_after_first


@pytest.mark.asyncio
async def test_runtime_reconciliation_refuses_success_and_resolved_agents():
    store, _, runtime = await _unknown_agent_runtime()

    with pytest.raises(MissionTransitionRejected, match="agent_outcome_target_invalid"):
        await runtime.reconcile_agent_outcome(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="agent-a",
            outcome="completed",
            operator_id="operator-1",
            reason="Attempting to claim success without evidence.",
            idempotency_key="reconcile-agent-a-completed",
            correlation_id="corr-agent-outcome",
        )

    await runtime.reconcile_agent_outcome(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-a",
        outcome="failed",
        operator_id="operator-1",
        reason="No result was persisted for this attempt.",
        idempotency_key="reconcile-agent-a-failed",
        correlation_id="corr-agent-outcome",
    )
    with pytest.raises(MissionTransitionRejected, match="agent_outcome_is_already_resolved"):
        await runtime.reconcile_agent_outcome(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            agent_id="agent-a",
            outcome="terminated",
            operator_id="operator-1",
            reason="Second, conflicting resolution attempt.",
            idempotency_key="reconcile-agent-a-terminated",
            correlation_id="corr-agent-outcome",
        )


@pytest.mark.asyncio
async def test_reconciliation_clears_the_unknown_outcome_health_dead_end():
    store, _, runtime = await _unknown_agent_runtime()

    before = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert before.classification == UNESTABLISHED
    assert "canonical_mission_agent_identity_or_status_invalid" in before.reason_codes

    await runtime.reconcile_agent_outcome(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="agent-a",
        outcome="terminated",
        operator_id="operator-1",
        reason="Process restarted during the advisory attempt.",
        idempotency_key="reconcile-agent-a-outcome",
        correlation_id="corr-agent-outcome",
    )

    after = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert after.classification == DEGRADED
    assert "mission_agent_not_completed_or_terminal_failure" in after.reason_codes


def _app(monkeypatch, role="operator", principal_id="trusted-operator"):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a",
            principal_id=principal_id,
            role=role,
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


def _mission_snapshot(*, agent_status="outcome_unknown", status="running", version=3):
    return SimpleNamespace(
        version=version,
        status=status,
        task_ids=["task-a"],
        state_snapshot={
            "task_status": {"task-a": "approval_required"},
            "task_results": {},
            "agents": {
                "agent-a": {
                    "agent_id": "agent-a",
                    "task_id": "task-a",
                    "status": agent_status,
                }
            },
            "pending_questions": {},
            "unresolved_disagreements": [],
            "pending_handoffs": {},
        },
    )


class _ReconcilingRuntime:
    def __init__(self, snapshot, *, outcome="terminated", error=None):
        self.snapshot = snapshot
        self.outcome = outcome
        self.error = error
        self.calls = []

    async def load_snapshot(self, *, mission_id, workspace_id):
        assert (mission_id, workspace_id) == ("mission-a", "ws-a")
        return self.snapshot

    async def reconcile_agent_outcome(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        resolved = _mission_snapshot(agent_status=self.outcome, version=4)
        return resolved


def _body(**overrides):
    payload = {
        "outcome": "terminated",
        "reason": "Process restarted during the advisory attempt.",
        "idempotency_key": "reconcile-agent-api-001",
        "correlation_id": "correlation-agent-api-001",
    }
    payload.update(overrides)
    return payload


def test_reconcile_agent_outcome_route_is_operator_gated(monkeypatch):
    app = _app(monkeypatch, role="viewer")
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/agents/agent-a/reconcile-outcome",
        headers=HEADERS,
        json=_body(),
    )
    assert response.status_code == 403


def test_reconcile_agent_outcome_route_attests_the_operator(monkeypatch):
    app = _app(monkeypatch)
    runtime = _ReconcilingRuntime(_mission_snapshot())
    app.state.director_mission_runtime = runtime

    response = TestClient(app).post(
        "/missions/mission-a/orchestration/agents/agent-a/reconcile-outcome",
        headers=HEADERS,
        json=_body(),
    )

    assert response.status_code == 200
    body = response.json()
    assert body["agent_status"] == "terminated"
    assert body["prior_agent_status"] == "outcome_unknown"
    assert body["adapter_invoked"] is False
    assert body["execution_authority_changed"] is False
    assert body["replayed"] is False
    assert runtime.calls[0]["operator_id"] == "trusted-operator"
    assert runtime.calls[0]["outcome"] == "terminated"


def test_reconcile_agent_outcome_route_rejects_success_target(monkeypatch):
    app = _app(monkeypatch)
    app.state.director_mission_runtime = _ReconcilingRuntime(
        _mission_snapshot(),
        error=MissionTransitionRejected("agent_outcome_target_invalid"),
    )

    response = TestClient(app).post(
        "/missions/mission-a/orchestration/agents/agent-a/reconcile-outcome",
        headers=HEADERS,
        json=_body(outcome="completed"),
    )

    assert response.status_code == 409
    assert "agent_outcome_target_invalid" in response.json()["detail"]


def test_reconcile_agent_outcome_route_refuses_an_already_resolved_agent(monkeypatch):
    app = _app(monkeypatch)
    app.state.director_mission_runtime = _ReconcilingRuntime(
        _mission_snapshot(agent_status="completed")
    )

    response = TestClient(app).post(
        "/missions/mission-a/orchestration/agents/agent-a/reconcile-outcome",
        headers=HEADERS,
        json=_body(),
    )

    assert response.status_code == 409
    assert "already resolved" in response.json()["detail"]
