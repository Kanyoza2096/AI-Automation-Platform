"""Mission lifecycle routes must not report a deterministic refusal as uncertainty.

A ``MissionRuntimeConflict`` means the runtime refused the request before it
could have an effect (a reused attempt identity, a replayed claim, a duplicate
idempotency key). Reporting that refusal as HTTP 503 "could not be confirmed"
falsely tells an operator that a side effect may have happened, which is the
opposite of the Phase 1 duplicate-execution and truthful-status requirement.

These tests pin the task outcome lifecycle routes: execute -> verify (canonical
and advisory) -> complete. A conflict is a 409; a genuinely unconfirmed runtime
failure stays a 503.
"""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director import Director, create_app
from services.director.orchestration.state_machine import MissionRuntimeConflict


HEADERS = {"Authorization": "Bearer valid-user-session"}


class _Store:
    async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
        return {
            "payload": {
                "id": task_id,
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "status": "completed",
            }
        }


def _snapshot(status="running"):
    return SimpleNamespace(
        version=5,
        status=status,
        task_ids=["task-a"],
        state_snapshot={
            "task_status": {"task-a": "completed"},
            "task_results": {},
            "agents": {},
            "pending_questions": {},
            "unresolved_disagreements": [],
            "pending_handoffs": {},
        },
    )


def _app(monkeypatch, runtime):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    director = Director(supabase_client=None)
    app = create_app(director)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id="ws-a",
            principal_id="trusted-operator",
            role="operator",
            species_privileges=False,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = runtime
    director.tasks["task-a"] = SimpleNamespace(
        id="task-a", workspace_id="ws-a", mission_id="mission-a",
    )
    return app


class _ExecuteConflictRuntime:
    async def execute_approved_task(self, **kwargs):
        raise MissionRuntimeConflict("execution_attempt_identity_already_used")


class _VerifyConflictRuntime:
    store = _Store()

    async def load_snapshot(self, **kwargs):
        return _snapshot()

    async def verify_task(self, **kwargs):
        raise MissionRuntimeConflict("mission_event_idempotency_conflict")


class _PromoteConflictRuntime:
    store = _Store()

    async def load_snapshot(self, **kwargs):
        return _snapshot()

    async def promote_advisory_task(self, **kwargs):
        raise MissionRuntimeConflict("mission_event_idempotency_conflict")


class _CompleteConflictRuntime:
    async def load_snapshot(self, **kwargs):
        return _snapshot()

    async def complete_mission(self, **kwargs):
        raise MissionRuntimeConflict("mission_event_idempotency_conflict")


class _ExecuteUnavailableRuntime:
    async def execute_approved_task(self, **kwargs):
        raise RuntimeError("adapter_transport_reset")


def test_task_execution_conflict_is_reported_as_409(monkeypatch):
    app = _app(monkeypatch, _ExecuteConflictRuntime())
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/execute",
        headers=HEADERS,
        json={
            "engine_id": "content_intelligence",
            "objective": "Run the approved task",
            "inputs": {},
            "idempotency_prefix": "execute-conflict-001",
            "correlation_id": "correlation-conflict-001",
        },
    )
    assert response.status_code == 409, response.text
    assert "execution_attempt_identity_already_used" in response.json()["detail"]


def test_task_verification_conflict_is_reported_as_409(monkeypatch):
    app = _app(monkeypatch, _VerifyConflictRuntime())
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-001",
            "idempotency_key": "verify-conflict-001",
            "correlation_id": "correlation-conflict-001",
        },
    )
    assert response.status_code == 409, response.text
    assert "mission_event_idempotency_conflict" in response.json()["detail"]


def test_advisory_promotion_conflict_is_reported_as_409(monkeypatch):
    app = _app(monkeypatch, _PromoteConflictRuntime())
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/promote-advisory",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-002",
            "idempotency_key": "promote-conflict-001",
            "correlation_id": "correlation-conflict-001",
        },
    )
    assert response.status_code == 409, response.text
    assert "mission_event_idempotency_conflict" in response.json()["detail"]


def test_mission_completion_conflict_is_reported_as_409(monkeypatch):
    app = _app(monkeypatch, _CompleteConflictRuntime())
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/complete",
        headers=HEADERS,
        json={
            "idempotency_key": "complete-conflict-001",
            "correlation_id": "correlation-conflict-001",
        },
    )
    assert response.status_code == 409, response.text
    assert "mission_event_idempotency_conflict" in response.json()["detail"]


def test_unconfirmed_execution_failure_stays_503(monkeypatch):
    app = _app(monkeypatch, _ExecuteUnavailableRuntime())
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/execute",
        headers=HEADERS,
        json={
            "engine_id": "content_intelligence",
            "objective": "Run the approved task",
            "inputs": {},
            "idempotency_prefix": "execute-unavailable-001",
            "correlation_id": "correlation-unavailable-001",
        },
    )
    assert response.status_code == 503, response.text
