"""Mission pause/resume lifecycle coverage.

``mission.paused`` and ``mission.resumed`` were handled by the mission state
machine but nothing could emit them, so an operator had no governed way to stop
new mission work or restart it. These tests cover the runtime transitions, the
lifecycle gate a pause creates, and the two operator routes.
"""
import copy
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director import Director, create_app
from services.director.orchestration.runtime import (
    MissionOrchestrationRuntime,
    MissionRuntimeNotFound,
)
from services.director.orchestration.state_machine import (
    MissionEventCommand,
    MissionRuntimeSnapshot,
    MissionStateMachine,
    MissionTransitionRejected,
)


WORKSPACE = "ws-pause"
MISSION = "mission-pause"
TASK = "task-pause"
HEADERS = {"Authorization": "Bearer valid-user-session"}


class PauseStore:
    """Minimal canonical mission store covering mission-level events."""

    def __init__(self, *, status="running", phase="delegation", version=3):
        self.row = {
            "mission_id": MISSION,
            "scope_type": "workspace",
            "workspace_id": WORKSPACE,
            "version": version,
            "status": status,
            "phase": phase,
            "task_ids": [TASK],
            "state_snapshot": MissionStateMachine.initial_state([TASK]),
        }
        self.events = []
        self.task = {
            "id": TASK,
            "scope_type": "workspace",
            "workspace_id": WORKSPACE,
            "status": "approval_required",
            "payload": {
                "id": TASK,
                "scope_type": "workspace",
                "workspace_id": WORKSPACE,
                "mission_id": MISSION,
                "status": "approval_required",
            },
        }

    async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
        if (
            mission_id != MISSION
            or scope_type != "workspace"
            or workspace_id != WORKSPACE
        ):
            return None
        return copy.deepcopy(self.row)

    async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
        if (workspace_id, mission_id) != (WORKSPACE, MISSION):
            return None
        return copy.deepcopy(self.task) if task_id == TASK else None

    async def find_event(self, *, mission_id, scope_type, workspace_id, idempotency_key, event_type, task_id):
        if (mission_id, scope_type, workspace_id) != (MISSION, "workspace", WORKSPACE):
            return None
        return next(
            (
                copy.deepcopy(event)
                for event in self.events
                if event["idempotency_key"] == idempotency_key
                and event["event_type"] == event_type
                and event["task_id"] == task_id
            ),
            None,
        )

    async def append_event(self, event):
        if event.expected_version != self.row["version"]:
            return {"error": "director_mission_version_conflict"}
        self.row.update(
            {
                "version": self.row["version"] + 1,
                "status": event.status,
                "phase": event.phase,
                "state_snapshot": copy.deepcopy(dict(event.state_snapshot)),
            }
        )
        self.events.append(
            {
                "event_id": f"event-{self.row['version']}",
                "mission_id": MISSION,
                "event_type": event.event_type,
                "idempotency_key": event.idempotency_key,
                "actor_type": event.actor_type,
                "actor_id": event.actor_id,
                "correlation_id": event.correlation_id,
                "task_id": event.task_id,
                "payload": copy.deepcopy(dict(event.payload)),
            }
        )
        return {"version": self.row["version"], "replayed": False}


def _runtime(store):
    return MissionOrchestrationRuntime(store=store, adapters=SimpleNamespace())


@pytest.mark.asyncio
async def test_pause_mission_records_operator_pause_and_blocks_new_work():
    store = PauseStore()
    runtime = _runtime(store)

    paused = await runtime.pause_mission(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        operator_id="operator-1",
        reason="Cost review before further dispatch",
        idempotency_key="pause-mission-001",
        correlation_id="correlation-pause-001",
    )

    assert paused.status == "paused"
    assert paused.phase == "recovery"
    assert store.row["version"] == 4
    assert len(store.events) == 1
    event = store.events[0]
    assert event["event_type"] == "mission.paused"
    assert event["actor_type"] == "operator"
    assert event["actor_id"] == "operator-1"
    assert event["payload"]["reason"] == "Cost review before further dispatch"

    with pytest.raises(MissionTransitionRejected, match="mission_not_accepting_work"):
        await runtime.approve_task(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            task_id=TASK,
            operator_id="operator-1",
            approved_at=datetime.now(timezone.utc),
            idempotency_key="approve-after-pause-001",
            correlation_id="correlation-pause-002",
        )


@pytest.mark.asyncio
async def test_pause_mission_is_idempotent_without_a_second_journal_event():
    store = PauseStore()
    runtime = _runtime(store)
    first = await runtime.pause_mission(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        operator_id="operator-1",
        reason="Operator hold",
        idempotency_key="pause-mission-002",
        correlation_id="correlation-pause-003",
    )

    second = await runtime.pause_mission(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        operator_id="operator-2",
        reason="Duplicate pause request",
        idempotency_key="pause-mission-003",
        correlation_id="correlation-pause-004",
    )

    assert second.version == first.version
    assert second.status == "paused"
    assert len(store.events) == 1


@pytest.mark.asyncio
async def test_pause_refuses_a_terminal_mission():
    store = PauseStore(status="completed", phase="completed")
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_is_terminal"):
        await runtime.pause_mission(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            operator_id="operator-1",
            reason="Too late",
            idempotency_key="pause-mission-004",
            correlation_id="correlation-pause-005",
        )

    assert store.events == []


def test_pause_event_requires_an_auditable_reason():
    with pytest.raises(MissionTransitionRejected, match="reason_required"):
        MissionStateMachine().prepare(
            MissionRuntimeSnapshot(
                mission_id=MISSION,
                scope_type="workspace",
                workspace_id=WORKSPACE,
                version=1,
                status="running",
                phase="delegation",
                task_ids=(TASK,),
                state_snapshot=MissionStateMachine.initial_state([TASK]),
            ),
            MissionEventCommand(
                event_type="mission.paused",
                idempotency_key="pause-mission-005",
                actor_type="operator",
                actor_id="operator-1",
                correlation_id="correlation-pause-006",
                payload={},
            ),
        )


@pytest.mark.asyncio
async def test_resume_mission_returns_a_paused_mission_to_running():
    store = PauseStore()
    runtime = _runtime(store)
    await runtime.pause_mission(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        operator_id="operator-1",
        reason="Operator hold",
        idempotency_key="pause-mission-006",
        correlation_id="correlation-pause-007",
    )

    resumed = await runtime.resume_mission(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        operator_id="operator-1",
        idempotency_key="resume-mission-001",
        correlation_id="correlation-resume-001",
    )

    assert resumed.status == "running"
    assert resumed.phase == "delegation"
    assert store.events[-1]["event_type"] == "mission.resumed"
    assert store.events[-1]["actor_id"] == "operator-1"


@pytest.mark.asyncio
async def test_resume_refuses_a_mission_that_is_not_paused():
    store = PauseStore(status="awaiting_review", phase="review")
    runtime = _runtime(store)

    with pytest.raises(MissionTransitionRejected, match="mission_not_paused"):
        await runtime.resume_mission(
            mission_id=MISSION,
            workspace_id=WORKSPACE,
            operator_id="operator-1",
            idempotency_key="resume-mission-002",
            correlation_id="correlation-resume-002",
        )

    assert store.events == []


@pytest.mark.asyncio
async def test_resume_of_a_running_mission_is_a_no_op():
    store = PauseStore()
    runtime = _runtime(store)

    snapshot = await runtime.resume_mission(
        mission_id=MISSION,
        workspace_id=WORKSPACE,
        operator_id="operator-1",
        idempotency_key="resume-mission-003",
        correlation_id="correlation-resume-003",
    )

    assert snapshot.status == "running"
    assert snapshot.version == 3
    assert store.events == []


def _app(monkeypatch, *, role="operator", principal_id="trusted-operator"):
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


def _snapshot(*, status, version):
    return SimpleNamespace(
        version=version,
        status=status,
        task_ids=[TASK],
        state_snapshot=MissionStateMachine.initial_state([TASK]),
    )


def test_pause_route_is_operator_gated(monkeypatch):
    app = _app(monkeypatch, role="viewer")
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/pause",
        headers=HEADERS,
        json={
            "reason": "Operator hold",
            "idempotency_key": "pause-route-001",
            "correlation_id": "correlation-route-001",
        },
    )
    assert response.status_code == 403


def test_pause_route_requires_a_trusted_actor(monkeypatch):
    app = _app(monkeypatch, principal_id=None)
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/pause",
        headers=HEADERS,
        json={
            "reason": "Operator hold",
            "idempotency_key": "pause-route-002",
            "correlation_id": "correlation-route-002",
        },
    )
    assert response.status_code == 403


def test_pause_route_reports_the_committed_operator_pause(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            assert (workspace_id, mission_id) == ("ws-a", MISSION)
            return _snapshot(status="running", version=4)

        async def pause_mission(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(status="paused", version=5)

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/pause",
        headers={**HEADERS, "X-User-ID": "caller-forged-actor"},
        json={
            "reason": "Cost review",
            "idempotency_key": "pause-route-003",
            "correlation_id": "correlation-route-003",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "paused"
    assert payload["mission_version"] == 5
    assert payload["pause_reason"] == "Cost review"
    assert payload["replayed"] is False
    assert payload["in_flight_attempts_terminated"] is False
    assert payload["adapter_invoked"] is False
    assert payload["execution_authority_changed"] is False
    assert calls == [
        {
            "mission_id": MISSION,
            "workspace_id": "ws-a",
            "operator_id": "trusted-operator",
            "reason": "Cost review",
            "idempotency_key": "pause-route-003",
            "correlation_id": "correlation-route-003",
        }
    ]


def test_pause_route_reports_a_replay_without_a_new_version(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="paused", version=5)

        async def pause_mission(self, **kwargs):
            return _snapshot(status="paused", version=5)

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/pause",
        headers=HEADERS,
        json={
            "reason": "Operator hold",
            "idempotency_key": "pause-route-004",
            "correlation_id": "correlation-route-004",
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["replayed"] is True


def test_pause_route_maps_a_rejected_transition_to_conflict(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="running", version=4)

        async def pause_mission(self, **kwargs):
            raise MissionTransitionRejected("mission_is_terminal")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/pause",
        headers=HEADERS,
        json={
            "reason": "Operator hold",
            "idempotency_key": "pause-route-005",
            "correlation_id": "correlation-route-005",
        },
    )

    assert response.status_code == 409
    assert "mission_is_terminal" in response.json()["detail"]


def test_pause_route_maps_an_unknown_mission_to_not_found(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            raise MissionRuntimeNotFound("workspace_mission_not_found")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/pause",
        headers=HEADERS,
        json={
            "reason": "Operator hold",
            "idempotency_key": "pause-route-006",
            "correlation_id": "correlation-route-006",
        },
    )

    assert response.status_code == 404


def test_resume_route_reports_the_running_mission(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="paused", version=5)

        async def resume_mission(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(status="running", version=6)

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/resume",
        headers=HEADERS,
        json={
            "idempotency_key": "resume-route-001",
            "correlation_id": "correlation-route-101",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "running"
    assert payload["mission_version"] == 6
    assert payload["replayed"] is False
    assert payload["adapter_invoked"] is False
    assert payload["execution_authority_changed"] is False
    assert calls == [
        {
            "mission_id": MISSION,
            "workspace_id": "ws-a",
            "operator_id": "trusted-operator",
            "idempotency_key": "resume-route-001",
            "correlation_id": "correlation-route-101",
        }
    ]


def test_resume_route_maps_a_not_paused_mission_to_conflict(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, *, mission_id, workspace_id):
            return _snapshot(status="awaiting_review", version=5)

        async def resume_mission(self, **kwargs):
            raise MissionTransitionRejected("mission_not_paused")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/resume",
        headers=HEADERS,
        json={
            "idempotency_key": "resume-route-002",
            "correlation_id": "correlation-route-102",
        },
    )

    assert response.status_code == 409
    assert "mission_not_paused" in response.json()["detail"]


def test_resume_route_requires_a_trusted_actor(monkeypatch):
    app = _app(monkeypatch, principal_id=None)
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        f"/missions/{MISSION}/orchestration/resume",
        headers=HEADERS,
        json={
            "idempotency_key": "resume-route-003",
            "correlation_id": "correlation-route-103",
        },
    )
    assert response.status_code == 403
