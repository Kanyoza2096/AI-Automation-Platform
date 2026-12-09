"""API coverage for the durable mission verification and completion transitions.

These routes only record task verification and derive mission completion from
persisted outcomes. They must never invoke an engine or grant execution
authority.
"""
from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director import Director, create_app


HEADERS = {"Authorization": "Bearer valid-user-session"}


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


def _snapshot(*, status="running", task_status=None, version=4, task_ids=("task-a",), task_results=None):
    return SimpleNamespace(
        version=version,
        status=status,
        task_ids=list(task_ids),
        state_snapshot={
            "task_status": dict(task_status or {"task-a": "verified"}),
            "task_results": dict(task_results or {}),
            "agents": {},
            "pending_questions": {},
            "unresolved_disagreements": [],
            "pending_handoffs": {},
        },
    )


def _store(task_row=None, task_status="completed"):
    class Store:
        async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
            assert (workspace_id, mission_id) == ("ws-a", "mission-a")
            if task_row is None:
                return None
            return {"payload": {
                "id": task_id,
                "workspace_id": workspace_id,
                "mission_id": mission_id,
                "status": task_status,
            }}

    return Store()


def test_verify_mission_task_is_operator_gated(monkeypatch):
    app = _app(monkeypatch, role="viewer")
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-001",
            "idempotency_key": "verify-task-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 403


def test_verify_mission_task_records_evidence_without_dispatching(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        store = _store("present", task_status="completed")

        async def load_snapshot(self, *, mission_id, workspace_id):
            assert (workspace_id, mission_id) == ("ws-a", "mission-a")
            return _snapshot(task_status={"task-a": "completed"})

        async def verify_task(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(version=5)

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers={**HEADERS, "X-User-ID": "caller-forged-actor"},
        json={
            "verification_ref": "receipt:verification-001",
            "idempotency_key": "verify-task-api-001",
            "correlation_id": "correlation-api-001",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["verification_recorded"] is True
    assert payload["task_status"] == "verified"
    assert payload["verification_provenance"] == "operator_attested"
    assert payload["verification_actor_id"] == "trusted-operator"
    assert payload["verification_reference_independently_validated"] is False
    assert payload["adapter_invoked"] is False
    assert payload["execution_authority_changed"] is False
    assert calls == [{
        "mission_id": "mission-a",
        "workspace_id": "ws-a",
        "task_id": "task-a",
        "verification_ref": "receipt:verification-001",
        "actor_id": "trusted-operator",
        "idempotency_key": "verify-task-api-001",
        "correlation_id": "correlation-api-001",
        "auto_complete": False,
    }]


def test_verify_mission_task_hides_tasks_outside_workspace_or_mission(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        store = _store(None)

        async def load_snapshot(self, **kwargs):
            raise AssertionError("an unscoped task must be rejected before snapshot load")

        async def verify_task(self, **kwargs):
            raise AssertionError("an unscoped task must never be verified")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-001",
            "idempotency_key": "verify-task-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 404


def test_verify_mission_task_rejects_terminal_missions(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        store = _store("present", task_status="completed")

        async def load_snapshot(self, **kwargs):
            return _snapshot(status="completed", task_status={"task-a": "completed"})

        async def verify_task(self, **kwargs):
            raise AssertionError("a completed mission must not accept verification")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-001",
            "idempotency_key": "verify-task-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 409


def test_verify_mission_task_replay_does_not_append_again(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        store = _store("present", task_status="verified")

        async def load_snapshot(self, **kwargs):
            return _snapshot(status="running", task_status={"task-a": "verified"}, version=8)

        async def verify_task(self, **kwargs):
            raise AssertionError("an already verified task must not be verified again")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-001",
            "idempotency_key": "verify-task-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["replayed"] is True
    assert response.json()["verification_recorded"] is False
    assert response.json()["task_status"] == "verified"


def test_verify_mission_task_replay_reports_persisted_attester(monkeypatch):
    app = _app(monkeypatch, principal_id="operator-2")

    class Runtime:
        store = _store("present", task_status="verified")

        async def load_snapshot(self, **kwargs):
            return _snapshot(
                status="running",
                task_status={"task-a": "verified"},
                version=8,
                task_results={"task-a": {"verification_attested_by": "operator-1"}},
            )

        async def verify_task(self, **kwargs):
            raise AssertionError("an already verified task must not be verified again")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-002",
            "idempotency_key": "verify-task-api-002",
            "correlation_id": "correlation-api-001",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["replayed"] is True
    assert payload["verification_actor_id"] == "operator-1"


def test_verify_mission_task_reports_committed_attester_over_caller(monkeypatch):
    app = _app(monkeypatch, principal_id="operator-2")

    class Runtime:
        store = _store("present", task_status="completed")

        async def load_snapshot(self, **kwargs):
            return _snapshot(task_status={"task-a": "completed"})

        async def verify_task(self, **kwargs):
            return _snapshot(
                version=5,
                task_results={"task-a": {"verification_attested_by": "operator-1"}},
            )

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-003",
            "idempotency_key": "verify-task-api-003",
            "correlation_id": "correlation-api-001",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["verification_recorded"] is True
    assert payload["verification_actor_id"] == "operator-1"


def test_complete_mission_derives_from_verified_task_outcomes(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="running", task_status={"task-a": "verified", "task-b": "verified"})

        async def complete_mission(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(
                status="completed",
                task_status={"task-a": "verified", "task-b": "verified"},
                version=6,
                task_ids=("task-a", "task-b"),
            )

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/complete",
        headers=HEADERS,
        json={
            "idempotency_key": "complete-mission-api-001",
            "correlation_id": "correlation-api-001",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "completed"
    assert payload["completion_derived"] is True
    assert payload["verified_task_count"] == 2
    assert payload["task_count"] == 2
    assert payload["adapter_invoked"] is False
    assert calls == [{
        "mission_id": "mission-a",
        "workspace_id": "ws-a",
        "idempotency_key": "complete-mission-api-001",
        "correlation_id": "correlation-api-001",
    }]


def test_complete_mission_rejects_unverified_task_outcomes(monkeypatch):
    from services.director.orchestration.state_machine import MissionTransitionRejected

    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="running", task_status={"task-a": "verified", "task-b": "completed"})

        async def complete_mission(self, **kwargs):
            raise MissionTransitionRejected("mission_tasks_not_all_verified")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/complete",
        headers=HEADERS,
        json={
            "idempotency_key": "complete-mission-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 409
    assert "mission_tasks_not_all_verified" in response.json()["detail"]


def test_complete_mission_replay_does_not_append_again(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="completed", version=9)

        async def complete_mission(self, **kwargs):
            raise AssertionError("an already completed mission must not be committed again")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/complete",
        headers=HEADERS,
        json={
            "idempotency_key": "complete-mission-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["replayed"] is True
    assert response.json()["mission_status"] == "completed"


def test_complete_mission_rejects_terminal_non_completed_mission(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="partial")

        async def complete_mission(self, **kwargs):
            raise AssertionError("a partial mission must not be completed")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/complete",
        headers=HEADERS,
        json={
            "idempotency_key": "complete-mission-api-001",
            "correlation_id": "correlation-api-001",
        },
    )
    assert response.status_code == 409



def test_verify_mission_task_requires_trusted_operator_identity(monkeypatch):
    app = _app(monkeypatch, principal_id=None)

    class Runtime:
        store = _store("present", task_status="completed")

        async def load_snapshot(self, **kwargs):
            raise AssertionError("identity must be required before loading mission state")

        async def verify_task(self, **kwargs):
            raise AssertionError("verification must not proceed without a trusted actor")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-001",
            "idempotency_key": "verify-task-api-002",
            "correlation_id": "correlation-api-002",
        },
    )
    assert response.status_code == 403


def test_verify_mission_task_forwards_auto_complete_and_reports_derived_completion(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        store = _store("present", task_status="completed")

        async def load_snapshot(self, *, mission_id, workspace_id):
            assert (workspace_id, mission_id) == ("ws-a", "mission-a")
            return _snapshot(task_status={"task-a": "completed"})

        async def verify_task(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(status="completed", version=6)

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/tasks/task-a/verify",
        headers=HEADERS,
        json={
            "verification_ref": "receipt:verification-002",
            "idempotency_key": "verify-task-api-002",
            "correlation_id": "correlation-api-002",
            "auto_complete": True,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "completed"
    assert payload["completion_derived"] is True
    assert payload["adapter_invoked"] is False
    assert calls[0]["auto_complete"] is True


def test_awaiting_review_mission_derives_status_from_completed_tasks(monkeypatch):
    app = _app(monkeypatch)
    calls = []

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="running", task_status={"task-a": "completed", "task-b": "verified"})

        async def awaiting_review_mission(self, **kwargs):
            calls.append(kwargs)
            return _snapshot(
                status="awaiting_review",
                task_status={"task-a": "completed", "task-b": "verified"},
                version=7,
                task_ids=("task-a", "task-b"),
            )

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/awaiting-review",
        headers=HEADERS,
        json={
            "idempotency_key": "awaiting-review-api-001",
            "correlation_id": "correlation-api-001",
            "reason": "Engine work finished.",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["mission_status"] == "awaiting_review"
    assert payload["awaiting_review_derived"] is True
    assert payload["verified_task_count"] == 1
    assert payload["pending_verification_count"] == 1
    assert payload["task_count"] == 2
    assert payload["adapter_invoked"] is False
    assert calls == [{
        "mission_id": "mission-a",
        "workspace_id": "ws-a",
        "idempotency_key": "awaiting-review-api-001",
        "correlation_id": "correlation-api-001",
        "reason": "Engine work finished.",
    }]


def test_awaiting_review_mission_replay_does_not_append_again(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="awaiting_review", version=9)

        async def awaiting_review_mission(self, **kwargs):
            raise AssertionError("an already awaiting-review mission must not be committed again")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/awaiting-review",
        headers=HEADERS,
        json={
            "idempotency_key": "awaiting-review-api-002",
            "correlation_id": "correlation-api-002",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["replayed"] is True
    assert response.json()["mission_status"] == "awaiting_review"


def test_awaiting_review_mission_rejects_a_terminal_mission(monkeypatch):
    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="completed")

        async def awaiting_review_mission(self, **kwargs):
            raise AssertionError("a completed mission must not move to awaiting review")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/awaiting-review",
        headers=HEADERS,
        json={
            "idempotency_key": "awaiting-review-api-003",
            "correlation_id": "correlation-api-003",
        },
    )
    assert response.status_code == 409


def test_awaiting_review_mission_is_operator_gated(monkeypatch):
    from services.director.orchestration.state_machine import MissionTransitionRejected

    app = _app(monkeypatch)

    class Runtime:
        async def load_snapshot(self, **kwargs):
            return _snapshot(status="running", task_status={"task-a": "approved"})

        async def awaiting_review_mission(self, **kwargs):
            raise MissionTransitionRejected("mission_has_pending_or_failed_task_outcomes")

    app.state.director_mission_runtime = Runtime()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/awaiting-review",
        headers=HEADERS,
        json={
            "idempotency_key": "awaiting-review-api-004",
            "correlation_id": "correlation-api-004",
        },
    )
    assert response.status_code == 409
    assert "mission_has_pending_or_failed_task_outcomes" in response.json()["detail"]


def test_awaiting_review_mission_requires_write_auth(monkeypatch):
    app = _app(monkeypatch, role="viewer")
    app.state.director_mission_runtime = SimpleNamespace()
    response = TestClient(app).post(
        "/missions/mission-a/orchestration/awaiting-review",
        headers=HEADERS,
        json={
            "idempotency_key": "awaiting-review-api-005",
            "correlation_id": "correlation-api-005",
        },
    )
    assert response.status_code == 403
