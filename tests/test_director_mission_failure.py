"""Outcome-derived mission failure coverage.

These tests pin the Phase 1 lifecycle rule that a mission is only recorded as
failed when its persisted canonical tasks prove it can no longer succeed. The
transition is deterministic, journaled and never invokes an adapter.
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
FAIL = {
    "mission_id": "mission-failure",
    "workspace_id": "ws-a",
    "idempotency_key": "mission-failure-key-001",
    "correlation_id": "correlation-failure-001",
    "reason": "All specialist tasks failed.",
}


class FakeMissionStore:
    MAX_EVENT_READ_LIMIT = 500
    MAX_EVENT_SCAN_LIMIT = 5000

    def __init__(self, *, task_statuses, status="running"):
        self.mission_id = FAIL["mission_id"]
        self.workspace_id = FAIL["workspace_id"]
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
async def test_fail_mission_derives_failure_from_persisted_task_outcomes():
    store = FakeMissionStore(task_statuses={"task-a": "failed", "task-b": "cancelled"})
    runtime = _runtime(store)

    snapshot = await runtime.fail_mission(**FAIL)

    assert snapshot.status == "failed"
    assert snapshot.phase == "recovery"
    assert len(store.events) == 1
    event = store.events[0]
    assert event["event_type"] == "mission.failed"
    assert event["actor_type"] == "director"
    assert event["task_id"] is None
    assert "task-a=failed" in event["payload"]["reason"]
    assert "task-b=cancelled" in event["payload"]["reason"]
    assert "All specialist tasks failed." in event["payload"]["reason"]
    # Failure derivation only records the outcome; it never rewrites task rows.
    assert store.tasks["task-a"]["status"] == "failed"


@pytest.mark.parametrize(
    "recoverable_status",
    ["approval_required", "approved", "executing", "completed", "verified", "blocked"],
)
@pytest.mark.asyncio
async def test_fail_mission_refuses_while_any_task_can_still_succeed(recoverable_status):
    store = FakeMissionStore(task_statuses={"task-a": "failed", "task-b": recoverable_status})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_has_recoverable_task_outcomes"
    ):
        await runtime.fail_mission(**FAIL)

    assert store.events == []
    assert store.row["status"] == "running"


@pytest.mark.asyncio
async def test_fail_mission_refuses_when_every_task_was_cancelled_not_failed():
    store = FakeMissionStore(task_statuses={"task-a": "cancelled", "task-b": "cancelled"})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_has_no_failed_task_outcome"
    ):
        await runtime.fail_mission(**FAIL)

    assert store.events == []


@pytest.mark.asyncio
async def test_fail_mission_refuses_while_an_agent_is_active():
    store = FakeMissionStore(task_statuses={"task-a": "failed"})
    store.row["state_snapshot"]["agents"] = {
        "agent-1": {"agent_id": "agent-1", "status": "running"}
    }
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_has_active_agents"):
        await runtime.fail_mission(**FAIL)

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
async def test_fail_mission_refuses_while_collaboration_is_pending(key, value):
    store = FakeMissionStore(task_statuses={"task-a": "failed"})
    store.row["state_snapshot"][key] = value
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_has_unresolved_collaboration"):
        await runtime.fail_mission(**FAIL)

    assert store.events == []


@pytest.mark.asyncio
async def test_fail_mission_refuses_when_journal_and_canonical_status_disagree():
    store = FakeMissionStore(task_statuses={"task-a": "failed"})
    store.row["state_snapshot"]["task_status"]["task-a"] = "cancelled"
    runtime = _runtime(store)

    with pytest.raises(MissionTaskNotReady, match="mission_task_state_not_reconciled"):
        await runtime.fail_mission(**FAIL)

    assert store.events == []


@pytest.mark.asyncio
async def test_fail_mission_is_idempotent_after_failure():
    store = FakeMissionStore(task_statuses={"task-a": "failed"})
    runtime = _runtime(store)

    first = await runtime.fail_mission(**FAIL)
    second = await runtime.fail_mission(**FAIL)

    assert first.status == "failed"
    assert second.status == "failed"
    assert len(store.events) == 1


@pytest.mark.parametrize("terminal_status", ["completed", "partial", "cancelled"])
@pytest.mark.asyncio
async def test_fail_mission_never_overwrites_a_terminal_outcome(terminal_status):
    store = FakeMissionStore(
        task_statuses={"task-a": "failed"}, status=terminal_status
    )
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_is_terminal"):
        await runtime.fail_mission(**FAIL)

    assert store.events == []


@pytest.mark.asyncio
async def test_fail_mission_requires_workspace_scope():
    store = FakeMissionStore(task_statuses={"task-a": "failed"})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTransitionRejected, match="mission_failure_requires_workspace_scope"
    ):
        await runtime.fail_mission(**{**FAIL, "workspace_id": ""})


@pytest.mark.asyncio
async def test_fail_mission_is_workspace_scoped():
    store = FakeMissionStore(task_statuses={"task-a": "failed"})
    runtime = _runtime(store)

    with pytest.raises(MissionRuntimeNotFound):
        await runtime.fail_mission(**{**FAIL, "workspace_id": "ws-other"})

    assert store.events == []


@pytest.mark.asyncio
async def test_fail_mission_requires_a_mission_with_tasks():
    store = FakeMissionStore(task_statuses={})
    runtime = _runtime(store)

    with pytest.raises(
        MissionTaskNotReady, match="mission_failure_requires_workspace_tasks"
    ):
        await runtime.fail_mission(**FAIL)


@pytest.mark.asyncio
async def test_fail_mission_refuses_when_a_canonical_task_is_missing():
    store = FakeMissionStore(task_statuses={"task-a": "failed", "task-b": "failed"})
    del store.tasks["task-b"]
    runtime = _runtime(store)

    with pytest.raises(MissionTaskNotReady, match="mission_task_not_found"):
        await runtime.fail_mission(**FAIL)


@pytest.mark.parametrize(
    "override,message",
    [
        ({"idempotency_key": " short "}, "mission_failure_idempotency_key_invalid"),
        ({"correlation_id": ""}, "mission_failure_correlation_id_invalid"),
        ({"reason": "x" * 1001}, "mission_failure_reason_too_long"),
    ],
)
@pytest.mark.asyncio
async def test_fail_mission_requires_a_complete_governed_identity(override, message):
    store = FakeMissionStore(task_statuses={"task-a": "failed"})
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match=message):
        await runtime.fail_mission(**{**FAIL, **override})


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
            "task_status": dict(task_status or {"task-a": "failed"}),
            "agents": {},
            "pending_questions": {},
            "unresolved_disagreements": [],
            "pending_handoffs": {},
        },
    )


def _post(app, body=None):
    return TestClient(app).post(
        "/missions/mission-failure/orchestration/fail",
        headers=HEADERS,
        json=body or {
            "reason": "All specialist tasks failed.",
            "idempotency_key": "mission-failure-api-001",
            "correlation_id": "correlation-failure-api-001",
        },
    )


def test_fail_mission_route_requires_operator_role(monkeypatch):
    app = _app(monkeypatch, role="viewer")
    app.state.director_mission_runtime = SimpleNamespace()

    response = _post(app)

    assert response.status_code == 403


def test_fail_mission_route_records_the_outcome_derived_transition(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            assert (workspace_id, mission_id) == ("ws-a", "mission-failure")
            return _snapshot(status="running")

        async def fail_mission(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(
                status="failed",
                task_status={"task-a": "failed", "task-b": "cancelled"},
                task_ids=("task-a", "task-b"),
            )

    app.state.director_mission_runtime = Runtime()
    response = _post(app, {
        "reason": "All specialist tasks failed.",
        "idempotency_key": "mission-failure-api-001",
        "correlation_id": "correlation-failure-api-001",
    })

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["mission_status"] == "failed"
    assert payload["failure_derived"] is True
    assert payload["failed_task_count"] == 1
    assert payload["task_count"] == 2
    assert payload["replayed"] is False
    assert payload["adapter_invoked"] is False
    assert payload["execution_authority_changed"] is False
    assert calls == [{
        "mission_id": "mission-failure",
        "workspace_id": "ws-a",
        "idempotency_key": "mission-failure-api-001",
        "correlation_id": "correlation-failure-api-001",
        "reason": "All specialist tasks failed.",
    }]


def test_fail_mission_route_maps_recoverable_outcomes_to_conflict(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="running")

        async def fail_mission(self, **kwargs):
            raise MissionTransitionRejected("mission_has_recoverable_task_outcomes")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 409
    assert "mission_has_recoverable_task_outcomes" in response.text


def test_fail_mission_route_returns_not_found(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            raise MissionRuntimeNotFound("workspace_mission_not_found")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 404


def test_fail_mission_route_preserves_a_terminal_outcome(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="completed")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 409
    assert "terminal" in response.text


def test_fail_mission_route_reports_an_already_failed_mission_as_replayed(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="failed")

        async def fail_mission(self, **kwargs):
            raise AssertionError("an already failed mission must not append another event")

    app.state.director_mission_runtime = Runtime()
    response = _post(app)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "failed"
    assert payload["failure_derived"] is False
    assert payload["replayed"] is True
