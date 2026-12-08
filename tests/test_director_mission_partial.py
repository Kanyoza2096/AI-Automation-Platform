"""Outcome-derived partial mission coverage.

These tests pin the Phase 1 lifecycle rule that a mission is recorded as
partial only when its persisted canonical tasks prove a genuine mixed outcome:
at least one task verified and at least one task not successful, with no
recoverable or in-flight work. The transition is deterministic, journaled and
never synthesises results or invokes an adapter.
"""
import copy
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director import Director, create_app
from services.director.orchestration import (
    AdapterRegistry,
    MissionOrchestrationRuntime,
    MissionRuntimeNotFound,
    MissionStateMachine,
    MissionTaskNotReady,
)
from services.director.orchestration.state_machine import MissionTransitionRejected


HEADERS = {"Authorization": "Bearer valid-user-session"}
PARTIAL = {
    "mission_id": "mission-partial",
    "workspace_id": "ws-a",
    "idempotency_key": "mission-partial-key-001",
    "correlation_id": "correlation-partial-001",
    "reason": "One specialist task failed; the rest were verified.",
}


class FakeMissionStore:
    MAX_EVENT_READ_LIMIT = 500
    MAX_EVENT_SCAN_LIMIT = 5000

    def __init__(self, *, task_statuses, status="running"):
        self.mission_id = PARTIAL["mission_id"]
        self.workspace_id = PARTIAL["workspace_id"]
        task_ids = list(task_statuses)
        state = MissionStateMachine.initial_state(task_ids)
        state["task_status"] = dict(task_statuses)
        self.row = {
            "mission_id": self.mission_id,
            "scope_type": "workspace",
            "workspace_id": self.workspace_id,
            "version": 7,
            "status": status,
            "phase": "execution",
            "task_ids": task_ids,
            "state_snapshot": state,
        }
        self.tasks = {
            task_id: {
                "id": task_id,
                "scope_type": "workspace",
                "workspace_id": self.workspace_id,
                "status": value,
                "payload": {
                    "id": task_id,
                    "scope_type": "workspace",
                    "workspace_id": self.workspace_id,
                    "mission_id": self.mission_id,
                    "status": value,
                },
            }
            for task_id, value in task_statuses.items()
        }
        self.events = []
        self.idempotency = {}

    async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
        if (
            mission_id != self.mission_id
            or scope_type != "workspace"
            or workspace_id != self.workspace_id
        ):
            return None
        return copy.deepcopy(self.row)

    async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
        if workspace_id != self.workspace_id or mission_id != self.mission_id:
            return None
        row = self.tasks.get(task_id)
        return copy.deepcopy(row) if row else None

    async def append_event(self, event):
        existing = self.idempotency.get(event.idempotency_key)
        if existing:
            if existing["fingerprint"] != event.request_fingerprint:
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
            "event_id": f"event-{version}",
            "mission_id": self.mission_id,
            "scope_type": "workspace",
            "workspace_id": self.workspace_id,
            "sequence_number": version,
            "event_type": event.event_type,
            "idempotency_key": event.idempotency_key,
            "request_fingerprint": event.request_fingerprint,
            "actor_type": event.actor_type,
            "actor_id": event.actor_id,
            "task_id": event.task_id,
            "correlation_id": event.correlation_id,
            "payload": copy.deepcopy(dict(event.payload)),
            "status": event.status,
            "phase": event.phase,
        })
        self.idempotency[event.idempotency_key] = {
            "fingerprint": event.request_fingerprint,
            "version": version,
        }
        return {"replayed": False, "version": version}

    async def find_event(self, *, mission_id, scope_type, workspace_id, idempotency_key, event_type, task_id):
        return None


def _runtime(store):
    return MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())


@pytest.mark.asyncio
async def test_partial_mission_derives_partial_from_persisted_task_outcomes():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    runtime = _runtime(store)

    snapshot = await runtime.partial_mission(**PARTIAL)

    assert snapshot.status == "partial"
    assert snapshot.phase == "review"
    assert len(store.events) == 1
    event = store.events[0]
    assert event["event_type"] == "mission.partial"
    assert event["actor_type"] == "director"
    assert event["task_id"] is None
    assert "task-a=verified" in event["payload"]["reason"]
    assert "task-b=failed" in event["payload"]["reason"]
    assert "1 verified, 1 unsuccessful" in event["payload"]["reason"]
    assert "One specialist task failed" in event["payload"]["reason"]
    # Partial derivation only records the outcome; it never rewrites task rows.
    assert store.tasks["task-a"]["status"] == "verified"
    assert store.tasks["task-b"]["status"] == "failed"


@pytest.mark.asyncio
async def test_partial_mission_counts_cancelled_tasks_as_unsuccessful():
    store = FakeMissionStore(
        task_statuses={"task-a": "verified", "task-b": "cancelled", "task-c": "verified"}
    )
    runtime = _runtime(store)

    snapshot = await runtime.partial_mission(**PARTIAL)

    assert snapshot.status == "partial"
    assert "2 verified, 1 unsuccessful" in store.events[0]["payload"]["reason"]
    assert "task-b=cancelled" in store.events[0]["payload"]["reason"]


@pytest.mark.parametrize(
    "recoverable_status",
    ["approval_required", "approved", "executing", "completed", "blocked"],
)
@pytest.mark.asyncio
async def test_partial_mission_refuses_while_any_task_can_still_complete(recoverable_status):
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": recoverable_status})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_has_recoverable_task_outcomes"
    ):
        await runtime.partial_mission(**PARTIAL)

    assert store.events == []
    assert store.row["status"] == "running"


@pytest.mark.asyncio
async def test_partial_mission_refuses_when_every_task_was_verified():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "verified"})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_has_no_failed_task_outcome"
    ):
        await runtime.partial_mission(**PARTIAL)

    assert store.events == []


@pytest.mark.asyncio
async def test_partial_mission_refuses_when_no_task_succeeded():
    store = FakeMissionStore(task_statuses={"task-a": "failed", "task-b": "cancelled"})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_has_no_successful_task_outcome"
    ):
        await runtime.partial_mission(**PARTIAL)

    assert store.events == []


@pytest.mark.asyncio
async def test_partial_mission_refuses_while_an_agent_is_active():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    store.row["state_snapshot"]["agents"] = {
        "agent-1": {"agent_id": "agent-1", "status": "running"}
    }
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_has_active_agents"):
        await runtime.partial_mission(**PARTIAL)

    assert store.events == []


@pytest.mark.parametrize(
    "key,value",
    [
        ("pending_questions", {"message-1": {"message_id": "message-1"}}),
        ("pending_handoffs", {"task-a": "engine-b"}),
        ("unresolved_disagreements", [{"disagreement_id": "d-1"}]),
    ],
)
@pytest.mark.asyncio
async def test_partial_mission_refuses_while_collaboration_is_pending(key, value):
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    store.row["state_snapshot"][key] = value
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_has_unresolved_collaboration"):
        await runtime.partial_mission(**PARTIAL)

    assert store.events == []


@pytest.mark.asyncio
async def test_partial_mission_refuses_when_journal_and_canonical_status_disagree():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    store.row["state_snapshot"]["task_status"]["task-b"] = "cancelled"
    runtime = _runtime(store)

    with pytest.raises(MissionTaskNotReady, match="mission_task_state_not_reconciled"):
        await runtime.partial_mission(**PARTIAL)

    assert store.events == []


@pytest.mark.asyncio
async def test_partial_mission_is_idempotent_after_partial():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    runtime = _runtime(store)

    first = await runtime.partial_mission(**PARTIAL)
    second = await runtime.partial_mission(**PARTIAL)

    assert first.status == "partial"
    assert second.status == "partial"
    assert len(store.events) == 1


@pytest.mark.parametrize("terminal_status", ["completed", "failed", "cancelled"])
@pytest.mark.asyncio
async def test_partial_mission_never_overwrites_a_terminal_outcome(terminal_status):
    store = FakeMissionStore(
        task_statuses={"task-a": "verified", "task-b": "failed"}, status=terminal_status
    )
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_is_terminal"):
        await runtime.partial_mission(**PARTIAL)

    assert store.events == []


@pytest.mark.asyncio
async def test_partial_mission_requires_workspace_scope():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_partial_requires_workspace_scope"
    ):
        await runtime.partial_mission(**{**PARTIAL, "workspace_id": ""})


@pytest.mark.asyncio
async def test_partial_mission_is_workspace_scoped():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    runtime = _runtime(store)

    with pytest.raises(MissionRuntimeNotFound):
        await runtime.partial_mission(**{**PARTIAL, "workspace_id": "ws-other"})

    assert store.events == []


@pytest.mark.asyncio
async def test_partial_mission_requires_a_mission_with_tasks():
    store = FakeMissionStore(task_statuses={})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTaskNotReady, match="mission_partial_requires_workspace_tasks"
    ):
        await runtime.partial_mission(**PARTIAL)


@pytest.mark.asyncio
async def test_partial_mission_refuses_when_a_canonical_task_is_missing():
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    del store.tasks["task-b"]
    runtime = _runtime(store)

    with pytest.raises(MissionTaskNotReady, match="mission_task_not_found"):
        await runtime.partial_mission(**PARTIAL)


@pytest.mark.parametrize(
    "override,message",
    [
        ({"idempotency_key": " short "}, "mission_partial_idempotency_key_invalid"),
        ({"correlation_id": ""}, "mission_partial_correlation_id_invalid"),
        ({"reason": "x" * 1001}, "mission_partial_reason_too_long"),
    ],
)
@pytest.mark.asyncio
async def test_partial_mission_requires_a_complete_governed_identity(override, message):
    store = FakeMissionStore(task_statuses={"task-a": "verified", "task-b": "failed"})
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match=message):
        await runtime.partial_mission(**{**PARTIAL, **override})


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


def _snapshot(*, status="running", task_status=None, version=8, task_ids=("task-a",)):
    return SimpleNamespace(
        version=version,
        status=status,
        task_ids=list(task_ids),
        state_snapshot={
            "task_status": dict(task_status or {"task-a": "verified", "task-b": "failed"}),
            "agents": {},
            "pending_questions": {},
            "unresolved_disagreements": [],
            "pending_handoffs": {},
        },
    )


def _post(app, body=None):
    return TestClient(app).post(
        "/missions/mission-partial/orchestration/partial",
        headers=HEADERS,
        json=body or {
            "reason": "One specialist task failed; the rest were verified.",
            "idempotency_key": "mission-partial-api-001",
            "correlation_id": "correlation-partial-api-001",
        },
    )


def test_partial_mission_route_requires_operator_role(monkeypatch):
    app = _app(monkeypatch, role="viewer")
    app.state.director_mission_runtime = SimpleNamespace()

    response = _post(app)

    assert response.status_code == 403


def test_partial_mission_route_records_the_outcome_derived_transition(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            assert (workspace_id, mission_id) == ("ws-a", "mission-partial")
            return _snapshot(status="running")

        async def partial_mission(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(
                status="partial",
                task_status={"task-a": "verified", "task-b": "failed", "task-c": "cancelled"},
                task_ids=("task-a", "task-b", "task-c"),
            )

    app.state.director_mission_runtime = Runtime()
    response = _post(app, {
        "reason": "One specialist task failed; the rest were verified.",
        "idempotency_key": "mission-partial-api-001",
        "correlation_id": "correlation-partial-api-001",
    })

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["mission_status"] == "partial"
    assert payload["partial_derived"] is True
    assert payload["verified_task_count"] == 1
    assert payload["failed_task_count"] == 1
    assert payload["cancelled_task_count"] == 1
    assert payload["task_count"] == 3
    assert payload["replayed"] is False
    assert payload["results_synthesized"] is False
    assert payload["adapter_invoked"] is False
    assert payload["execution_authority_changed"] is False
    assert calls == [{
        "mission_id": "mission-partial",
        "workspace_id": "ws-a",
        "idempotency_key": "mission-partial-api-001",
        "correlation_id": "correlation-partial-api-001",
        "reason": "One specialist task failed; the rest were verified.",
    }]


def test_partial_mission_route_maps_recoverable_outcomes_to_conflict(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="running")

        async def partial_mission(self, **kwargs):
            raise MissionTransitionRejected("mission_has_recoverable_task_outcomes")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 409
    assert "mission_has_recoverable_task_outcomes" in response.text


def test_partial_mission_route_returns_not_found(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            raise MissionRuntimeNotFound("workspace_mission_not_found")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 404


def test_partial_mission_route_preserves_a_terminal_outcome(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="completed")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 409
    assert "terminal" in response.text


def test_partial_mission_route_reports_an_already_partial_mission_as_replayed(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="partial")

        async def partial_mission(self, **kwargs):
            raise AssertionError("an already partial mission must not append another event")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "partial"
    assert payload["partial_derived"] is False
    assert payload["replayed"] is True
    assert payload["results_synthesized"] is False
