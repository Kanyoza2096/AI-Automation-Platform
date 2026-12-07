"""Governed mission cancellation coverage.

Mission cancellation is a Phase 1 lifecycle transition: an operator stops a
mission, active agents are terminated in the persisted snapshot, a terminal
outcome is never overwritten, and a retried request stays idempotent. The
transition never invokes an adapter and never grants execution authority.
"""
from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director import Director, create_app
from services.director.orchestration import (
    AdapterRegistry,
    MissionEventCommand,
    MissionOrchestrationRuntime,
    MissionRuntimeConflict,
    MissionRuntimeNotFound,
    MissionRuntimeSnapshot,
    MissionRuntimeStore,
    MissionStateMachine,
    MissionTransitionRejected,
)


WORKSPACE_ID = "workspace-cancel-test"
MISSION_ID = "mission-cancel-test"

CANCEL = {
    "mission_id": MISSION_ID,
    "workspace_id": WORKSPACE_ID,
    "operator_id": "operator-1",
    "reason": "Operator stopped the mission.",
    "idempotency_key": "cancel-mission-0001",
    "correlation_id": "correlation-cancel-001",
}


def _agents():
    base = {
        "task_id": "task-a",
        "engine_id": "content_intelligence",
        "capability": "research.analyze",
        "role": "Researcher",
        "estimated_tokens": 100,
    }
    return {
        "agent-running": {**base, "agent_id": "agent-running", "status": "running"},
        "agent-spawned": {**base, "agent_id": "agent-spawned", "status": "spawned"},
        "agent-unknown": {**base, "agent_id": "agent-unknown", "status": "outcome_unknown"},
        "agent-completed": {**base, "agent_id": "agent-completed", "status": "completed"},
    }


class CancellationMissionStore:
    """In-memory stand-in for the durable, versioned mission RPC boundary."""

    MAX_EVENT_READ_LIMIT = 500
    MAX_EVENT_SCAN_LIMIT = 5000

    def __init__(self, *, status: str = "running", workspace_id: str = WORKSPACE_ID):
        state = MissionStateMachine.initial_state(["task-a"])
        state["agents"] = _agents()
        self.row = {
            "mission_id": MISSION_ID,
            "scope_type": "workspace",
            "workspace_id": workspace_id,
            "version": 3,
            "status": status,
            "phase": "execution" if status == "running" else status,
            "task_ids": ["task-a"],
            "state_snapshot": state,
        }
        self.events: list[dict] = []
        self.idempotency: dict[str, str] = {}

    async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
        if (
            mission_id != MISSION_ID
            or scope_type != "workspace"
            or workspace_id != self.row["workspace_id"]
        ):
            return None
        return copy.deepcopy(self.row)

    async def find_event(self, **_kwargs):
        return None

    async def find_mission_event(
        self, *, mission_id, scope_type, workspace_id, idempotency_key, event_type
    ):
        if (
            mission_id != MISSION_ID
            or scope_type != "workspace"
            or workspace_id != self.row["workspace_id"]
        ):
            return None
        return next(
            (
                copy.deepcopy(event)
                for event in self.events
                if event["idempotency_key"] == idempotency_key
                and event["event_type"] == event_type
            ),
            None,
        )

    async def append_event(self, event):
        existing = self.idempotency.get(event.idempotency_key)
        if existing is not None:
            if existing != event.request_fingerprint:
                return {"error": "director_mission_event_idempotency_conflict"}
            return {"replayed": True, "version": self.row["version"]}
        if event.expected_version != self.row["version"]:
            return {"error": "director_mission_version_conflict"}
        version = self.row["version"] + 1
        self.row.update({
            "version": version,
            "status": event.status,
            "phase": event.phase,
            "state_snapshot": copy.deepcopy(dict(event.state_snapshot)),
        })
        self.events.append({
            "mission_id": MISSION_ID,
            "scope_type": "workspace",
            "workspace_id": self.row["workspace_id"],
            "sequence_number": version,
            "event_type": event.event_type,
            "idempotency_key": event.idempotency_key,
            "request_fingerprint": event.request_fingerprint,
            "actor_type": event.actor_type,
            "actor_id": event.actor_id,
            "correlation_id": event.correlation_id,
            "task_id": event.task_id,
            "payload": copy.deepcopy(dict(event.payload)),
            "evidence_refs": [],
        })
        self.idempotency[event.idempotency_key] = event.request_fingerprint
        return {"version": version}


def _runtime(store) -> MissionOrchestrationRuntime:
    return MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())


@pytest.mark.asyncio
async def test_cancel_mission_terminates_active_agents_without_invoking_an_adapter():
    store = CancellationMissionStore()
    runtime = _runtime(store)

    snapshot = await runtime.cancel_mission(**CANCEL)

    assert snapshot.status == "cancelled"
    assert snapshot.version == 4
    agents = snapshot.state_snapshot["agents"]
    assert agents["agent-running"]["status"] == "terminated"
    assert agents["agent-spawned"]["status"] == "terminated"
    assert agents["agent-unknown"]["status"] == "terminated"
    assert agents["agent-completed"]["status"] == "completed"
    assert "Mission cancelled" in agents["agent-running"]["reason"]
    assert len(store.events) == 1
    event = store.events[0]
    assert event["event_type"] == "mission.cancelled"
    assert event["actor_type"] == "operator"
    assert event["actor_id"] == "operator-1"
    assert event["payload"] == {"reason": "Operator stopped the mission."}


@pytest.mark.asyncio
async def test_cancel_mission_replay_returns_the_original_transition():
    store = CancellationMissionStore()
    runtime = _runtime(store)

    first = await runtime.cancel_mission(**CANCEL)
    second = await runtime.cancel_mission(**CANCEL)

    assert second.status == "cancelled"
    assert second.version == first.version
    assert len(store.events) == 1


@pytest.mark.asyncio
async def test_cancel_mission_replay_with_a_different_reason_conflicts():
    store = CancellationMissionStore()
    runtime = _runtime(store)
    await runtime.cancel_mission(**CANCEL)

    with pytest.raises(MissionRuntimeConflict, match="mission_cancellation_replay_conflict"):
        await runtime.cancel_mission(**{**CANCEL, "reason": "A different operator reason."})

    assert len(store.events) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,error",
    [
        ("completed", MissionTransitionRejected),
        ("partial", MissionTransitionRejected),
        ("failed", MissionTransitionRejected),
        ("cancelled", MissionRuntimeConflict),
    ],
)
async def test_cancel_mission_never_overwrites_a_terminal_outcome(status, error):
    store = CancellationMissionStore(status=status)
    runtime = _runtime(store)

    with pytest.raises(error):
        await runtime.cancel_mission(**CANCEL)

    assert store.events == []
    assert store.row["status"] == status


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override,message",
    [
        ({"operator_id": ""}, "mission_cancellation_operator_required"),
        ({"reason": "   "}, "mission_cancellation_reason_required"),
        ({"idempotency_key": ""}, "mission_cancellation_idempotency_key_invalid"),
        ({"correlation_id": ""}, "mission_cancellation_correlation_id_invalid"),
    ],
)
async def test_cancel_mission_requires_a_complete_governed_identity(override, message):
    store = CancellationMissionStore()
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match=message):
        await runtime.cancel_mission(**{**CANCEL, **override})

    assert store.events == []


@pytest.mark.asyncio
async def test_cancel_mission_is_workspace_scoped():
    store = CancellationMissionStore()
    runtime = _runtime(store)

    with pytest.raises(MissionRuntimeNotFound):
        await runtime.cancel_mission(**{**CANCEL, "workspace_id": "workspace-other"})

    assert store.events == []


@pytest.mark.parametrize("status", ["completed", "partial", "failed", "cancelled"])
def test_state_machine_rejects_cancelling_a_terminal_mission(status):
    machine = MissionStateMachine()
    current = MissionRuntimeSnapshot(
        mission_id=MISSION_ID,
        scope_type="workspace",
        workspace_id=WORKSPACE_ID,
        version=2,
        status=status,
        phase="completed",
        task_ids=("task-a",),
        state_snapshot=MissionStateMachine.initial_state(["task-a"]),
    )

    with pytest.raises(MissionTransitionRejected, match="mission_is_terminal"):
        machine.prepare(
            current,
            MissionEventCommand(
                event_type="mission.cancelled",
                idempotency_key="cancel-terminal-0001",
                actor_type="operator",
                actor_id="operator-1",
                correlation_id="correlation-terminal-001",
                payload={"reason": "Late cancellation request."},
            ),
        )


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = []
        self.limit_value = None

    def select(self, fields):
        return self

    def eq(self, field, value):
        self.filters.append((field, value))
        return self

    def is_(self, field, value):
        self.filters.append((field, value))
        return self

    def limit(self, value):
        self.limit_value = value
        return self

    async def execute(self):
        rows = list(self.rows)
        for field, value in self.filters:
            rows = [row for row in rows if row.get(field) == value]
        if self.limit_value is not None:
            rows = rows[: self.limit_value]
        return SimpleNamespace(data=rows)


class _FakeSupabase:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        return _FakeQuery(self.rows)


class _FakeDirectorStore:
    def __init__(self, rows):
        self.supabase = _FakeSupabase(rows)

    async def _execute_with_retry(self, operation, fn):
        return await fn()


@pytest.mark.asyncio
async def test_find_mission_event_is_scoped_by_mission_workspace_and_identity():
    rows = [
        {
            "mission_id": MISSION_ID, "scope_type": "workspace",
            "workspace_id": WORKSPACE_ID, "idempotency_key": "k-1",
            "event_type": "mission.cancelled", "actor_id": "operator-1",
        },
        {
            "mission_id": MISSION_ID, "scope_type": "workspace",
            "workspace_id": "workspace-other", "idempotency_key": "k-1",
            "event_type": "mission.cancelled", "actor_id": "operator-2",
        },
        {
            "mission_id": MISSION_ID, "scope_type": "workspace",
            "workspace_id": WORKSPACE_ID, "idempotency_key": "k-2",
            "event_type": "mission.cancelled", "actor_id": "operator-3",
        },
    ]
    store = MissionRuntimeStore(_FakeDirectorStore(rows))

    found = await store.find_mission_event(
        mission_id=MISSION_ID,
        scope_type="workspace",
        workspace_id=WORKSPACE_ID,
        idempotency_key="k-1",
        event_type="mission.cancelled",
    )

    assert found["actor_id"] == "operator-1"
    assert await store.find_mission_event(
        mission_id=MISSION_ID,
        scope_type="workspace",
        workspace_id=WORKSPACE_ID,
        idempotency_key="k-missing",
        event_type="mission.cancelled",
    ) is None


@pytest.mark.asyncio
async def test_find_mission_event_rejects_ambiguous_platform_scope():
    store = MissionRuntimeStore(_FakeDirectorStore([]))

    with pytest.raises(ValueError, match="platform_mission_event_lookup_cannot_include_workspace_id"):
        await store.find_mission_event(
            mission_id=MISSION_ID,
            scope_type="platform",
            workspace_id=WORKSPACE_ID,
            idempotency_key="k-1",
            event_type="mission.cancelled",
        )


HEADERS = {"Authorization": "Bearer valid-user-session"}


def _app(monkeypatch, role="operator", principal_id="trusted-operator"):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=WORKSPACE_ID,
            principal_id=principal_id,
            role=role,
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    return app


def _cancelled_snapshot(version=4):
    return SimpleNamespace(
        version=version,
        status="cancelled",
        task_ids=["task-a"],
        state_snapshot={
            "agents": {
                "agent-running": {"status": "terminated"},
                "agent-spawned": {"status": "terminated"},
                "agent-completed": {"status": "completed"},
            }
        },
    )


def _cancel_body():
    return {
        "reason": "Operator stopped the mission.",
        "idempotency_key": "cancel-api-0001",
        "correlation_id": "correlation-api-001",
    }


def test_cancel_mission_route_records_the_operator_transition(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        async def cancel_mission(self, **kwargs):
            calls.append(kwargs)
            return _cancelled_snapshot()

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION_ID}/orchestration/cancel",
        headers=HEADERS,
        json=_cancel_body(),
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "cancelled"
    assert payload["mission_version"] == 4
    assert payload["cancelled_by"] == "trusted-operator"
    assert payload["terminated_agent_count"] == 2
    assert payload["adapter_invoked"] is False
    assert payload["execution_authority_changed"] is False
    assert calls == [{
        "mission_id": MISSION_ID,
        "workspace_id": WORKSPACE_ID,
        "operator_id": "trusted-operator",
        "reason": "Operator stopped the mission.",
        "idempotency_key": "cancel-api-0001",
        "correlation_id": "correlation-api-001",
    }]


def test_cancel_mission_route_requires_operator_role(monkeypatch):
    app = _app(monkeypatch, role="viewer")
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        f"/missions/{MISSION_ID}/orchestration/cancel",
        headers=HEADERS,
        json=_cancel_body(),
    )

    assert response.status_code == 403


def test_cancel_mission_route_requires_an_actor_identity(monkeypatch):
    app = _app(monkeypatch, principal_id=None)
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        f"/missions/{MISSION_ID}/orchestration/cancel",
        headers=HEADERS,
        json=_cancel_body(),
    )

    assert response.status_code == 403


def test_cancel_mission_route_maps_a_terminal_mission_to_conflict(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def cancel_mission(self, **kwargs):
            raise MissionTransitionRejected("mission_is_terminal")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION_ID}/orchestration/cancel",
        headers=HEADERS,
        json=_cancel_body(),
    )

    assert response.status_code == 409


def test_cancel_mission_route_maps_an_unknown_mission_to_not_found(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def cancel_mission(self, **kwargs):
            raise MissionRuntimeNotFound("workspace_mission_not_found")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION_ID}/orchestration/cancel",
        headers=HEADERS,
        json=_cancel_body(),
    )

    assert response.status_code == 404
