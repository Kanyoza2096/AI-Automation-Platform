from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies import auth_user_email_var, auth_workspace_id_var, require_auth, require_workspace_operator
from routes.kdo_engineering_console import _call, router
from services.kdo_engineering_console_provider import PostgresEngineeringConsoleProvider
from services.kdo_engineering_vertical_contracts import EngineeringTaskStatus
from types import SimpleNamespace

TEST_CONTEXT_SECRET = "engineering-console-test-context-secret-long-enough"
os.environ["KCPG_CONTEXT_SIGNING_SECRET"] = TEST_CONTEXT_SECRET

def signed_gateway_context(workspace_id="workspace-2", actor_id="reviewer-42", actor_role="operator", platform_role="", include_platform_role=True):
    timestamp = str(int(time.time() * 1000))
    request_id = "test-request-123"
    parts = (timestamp, request_id, workspace_id, actor_id, actor_role)
    canonical = "|".join(parts + (platform_role,)) if include_platform_role else "|".join(parts)
    signature = hmac.new(TEST_CONTEXT_SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    headers = {
        "x-kcpg-context-timestamp": timestamp,
        "x-kcpg-context-request-id": request_id,
        "x-kcpg-context-workspace-id": workspace_id,
        "x-kcpg-context-actor-id": actor_id,
        "x-kcpg-context-actor-role": actor_role,
        "x-kcpg-context-signature": signature,
    }
    if include_platform_role:
        headers["x-kcpg-context-platform-role"] = platform_role
    return headers


class FakeEngineeringConsoleProvider:
    def __init__(self):
        self.calls = []
        self.tasks = [{"task_id": "task-1", "workspace_id": "workspace-1", "objective": "Build a test app", "status": "awaiting_review", "revision": 3}]
        self.events = [{"event_id": "e1", "sequence_no": 1, "event_type": "agent_message", "actor_id": "agent-frontend", "created_at": "2026-10-29T08:00:00Z", "payload": {"agent_name": "Frontend Engineer", "message": "Implementing the settings page"}}]

    def capabilities(self, *, workspace_id):
        self.calls.append(("capabilities", workspace_id))
        return {"runtime_connected": True, "live_events": True, "workspace_id": workspace_id, "workspace_recovery": True}

    def list_tasks(self, *, workspace_id, limit):
        self.calls.append(("list_tasks", workspace_id, limit))
        return {"tasks": [t for t in self.tasks if t["workspace_id"] == workspace_id][:limit]}

    def submit_task(self, *, workspace_id, user_id, objective, acceptance_criteria, idempotency_key):
        self.calls.append(("submit_task", workspace_id, user_id, objective, acceptance_criteria, idempotency_key))
        task = {"task_id": "task-new", "workspace_id": workspace_id, "objective": objective, "status": "proposed", "revision": 1}
        self.tasks.append(task)
        return task

    def get_task(self, *, task_id, workspace_id):
        self.calls.append(("get_task", task_id, workspace_id))
        return next((t for t in self.tasks if t["task_id"] == task_id and t["workspace_id"] == workspace_id), None)

    def list_events(self, *, task_id, workspace_id, after_sequence, limit):
        self.calls.append(("list_events", task_id, workspace_id, after_sequence, limit))
        return {"events": self.events if task_id == "task-1" and workspace_id == "workspace-1" else []}

    def generate_plan(self, *, task_id, workspace_id):
        self.calls.append(("generate_plan", task_id, workspace_id))
        return {"task_id": task_id, "revision": 1, "summary": "A bounded calculator implementation plan", "steps": ["Inspect repository", "Implement calculator operations", "Add unit tests", "Run tests"]}

    def submit_plan(self, *, task_id, workspace_id, user_id, steps, assignments=None, summary=None, planner=None):
        self.calls.append(("submit_plan", task_id, workspace_id, user_id, steps))
        self.submitted_plan_metadata = {"assignments": assignments, "summary": summary, "planner": planner}
        task = self.get_task(task_id=task_id, workspace_id=workspace_id)
        task["revision"] += 1
        task["approval_required"] = True
        task["evidence"] = {"plan_review": {"state": "submitted", "steps": steps, "submitted_by": user_id}}
        return task

    def decide(self, *, task_id, workspace_id, user_id, decision, expected_revision):
        self.calls.append(("decide", task_id, workspace_id, user_id, decision, expected_revision))
        return {"task_id": task_id, "decision": decision, "status": "decision_recorded", "revision": expected_revision + 1}
    def reconcile_workspace(self, *, task_id, workspace_id, user_id):
        self.calls.append(("reconcile_workspace", task_id, workspace_id, user_id))
        return {
            "task_id": task_id,
            "status": "restored_for_review",
            "artifact_id": "artifact-test-1",
            "restored_revision": "b" * 40,
            "restored_base_revision": "a" * 40,
            "task_status": "awaiting_review",
            "automatic_resume": False,
            "release_authorized": False,
        }

    def admit_build(self, *, task_id, workspace_id, user_id):
        self.calls.append(("admit_build", task_id, workspace_id, user_id))
        return {
            "status": "admitted", "task_id": task_id, "workspace_id": workspace_id,
            "job_id": "kdojob-test-1", "decision_id": "governance-decision-1",
            "admission_receipt_verified": True, "execution_started": False,
        }


def make_client(provider=None):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: True
    app.dependency_overrides[require_workspace_operator] = lambda: True
    if provider is not None:
        app.state.kdo_engineering_console_provider = provider

    @app.middleware("http")
    async def test_request_scope(request, call_next):
        ws = auth_workspace_id_var.set(request.headers.get("x-test-workspace", "workspace-1"))
        user = auth_user_email_var.set(request.headers.get("x-test-user", "operator@example.test"))
        try:
            return await call_next(request)
        finally:
            auth_workspace_id_var.reset(ws)
            auth_user_email_var.reset(user)

    return TestClient(app)


def test_sync_engineering_provider_runs_outside_the_async_event_loop():
    main_thread = threading.get_ident()
    observed = []

    def blocking_provider():
        observed.append(threading.get_ident())
        return "completed"

    async def invoke():
        return await _call(blocking_provider)

    assert asyncio.run(invoke()) == "completed"
    assert len(observed) == 1
    assert observed[0] != main_thread


def test_console_html_is_served_and_uses_live_provider_not_mock_data():
    client = make_client(FakeEngineeringConsoleProvider())
    response = client.get("/engineering/console")
    assert response.status_code == 200
    assert "AI Software Engineering" in response.text
    assert "No simulated tasks or agent messages" in response.text
    assert "Generate implementation plan" in response.text
    assert "/plan/generate" in response.text
    assert "Submit plan for review" in response.text
    assert "setInterval(refreshAll,2500)" in response.text


def test_provider_missing_fails_closed_instead_of_showing_fake_activity():
    client = make_client()
    response = client.get("/api/v1/engineering/console/tasks")
    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "engineering_runtime_not_connected"


def test_task_list_is_workspace_scoped_and_provider_is_explicit():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.get("/api/v1/engineering/console/tasks", headers={"x-test-workspace": "workspace-1"})
    assert response.status_code == 200
    assert [t["task_id"] for t in response.json()["tasks"]] == ["task-1"]
    assert provider.calls[0] == ("list_tasks", "workspace-1", 30)


def test_task_submission_validates_and_delegates_to_provider():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.post("/api/v1/engineering/console/tasks", headers={"x-test-workspace": "workspace-1", "x-test-user": "operator@example.test"}, json={
        "objective": "Build a task tracker", "acceptance_criteria": ["Users can create tasks"],
        "idempotency_key": "request-1",
    })
    assert response.status_code == 202
    assert response.json()["task_id"] == "task-new"
    assert provider.calls[-1][0:5] == ("submit_task", "workspace-1", "operator@example.test", "Build a task tracker", ["Users can create tasks"])


def test_event_feed_returns_real_provider_events_scoped_to_workspace():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.get("/api/v1/engineering/console/tasks/task-1/events?after_sequence=0", headers={"x-test-workspace": "workspace-1"})
    assert response.status_code == 200
    assert response.json()["events"][0]["payload"]["message"] == "Implementing the settings page"


def test_approval_decision_requires_revision_and_delegates_to_policy_provider():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.post("/api/v1/engineering/console/tasks/task-1/decision", headers={"x-test-workspace": "workspace-1", "x-test-user": "reviewer@example.test"}, json={
        "decision": "approve", "expected_revision": 3,
    })
    assert response.status_code == 200
    assert response.json()["status"] == "decision_recorded"
    assert provider.calls[-1] == ("decide", "task-1", "workspace-1", "reviewer@example.test", "approve", 3)


def test_approval_rejects_missing_or_invalid_revision():
    client = make_client(FakeEngineeringConsoleProvider())
    response = client.post("/api/v1/engineering/console/tasks/task-1/decision", headers={"x-test-workspace": "workspace-1"}, json={"decision": "approve"})
    assert response.status_code == 422
    assert response.json()["detail"] == "expected_revision_required"


def test_plan_generation_is_workspace_scoped_and_proposal_only():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.post("/api/v1/engineering/console/tasks/task-1/plan/generate", headers={"x-test-workspace": "workspace-1"})
    assert response.status_code == 200
    assert response.json()["steps"][0] == "Inspect repository"
    assert provider.calls[-1] == ("generate_plan", "task-1", "workspace-1")


def test_plan_submission_is_validated_and_delegated_to_provider():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.post("/api/v1/engineering/console/tasks/task-1/plan", headers={"x-test-workspace": "workspace-1", "x-test-user": "planner@example.test"}, json={"steps": ["Inspect repository", "Implement change", "Run tests"]})
    assert response.status_code == 200
    assert response.json()["approval_required"] is True
    assert ("submit_plan", "task-1", "workspace-1", "planner@example.test", ["Inspect repository", "Implement change", "Run tests"]) in provider.calls


def test_plan_submission_preserves_structured_specialist_assignments():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    assignments = [
        {"task_id": "requirements", "role": "planner", "objective": "Refine scope",
         "acceptance_criteria": ["Scope is explicit"], "depends_on": [], "deliverables": ["scope"],
         "policy_refs": [], "requested_capabilities": []},
        {"task_id": "implementation", "role": "backend_engineer", "objective": "Implement calculator",
         "acceptance_criteria": ["Operations work"], "depends_on": ["requirements"], "deliverables": ["calculator.py"],
         "policy_refs": [], "requested_capabilities": []},
        {"task_id": "tests", "role": "test_engineer", "objective": "Verify calculator",
         "acceptance_criteria": ["Tests pass"], "depends_on": ["implementation"], "deliverables": ["test_calculator.py"],
         "policy_refs": [], "requested_capabilities": []},
    ]
    response = client.post("/api/v1/engineering/console/tasks/task-1/plan",
        headers={"x-test-workspace": "workspace-1", "x-test-user": "planner@example.test"},
        json={"steps": ["Inspect", "Implement", "Test"], "assignments": assignments,
              "summary": "Calculator plan", "planner": {"provider": "test"}})
    assert response.status_code == 200
    assert provider.submitted_plan_metadata["assignments"] == assignments
    assert provider.submitted_plan_metadata["summary"] == "Calculator plan"
    assert provider.submitted_plan_metadata["planner"] == {"provider": "test"}


def test_postgres_console_provider_persists_validated_specialist_plan_evidence():
    task = SimpleNamespace(
        task_id="task-structured", tenant_id="workspace-a", workspace_id="workspace-a",
        objective="Build a calculator", acceptance_criteria=("All operations work",),
        idempotency_key="structured-plan", status=EngineeringTaskStatus.PROPOSED,
        repository_ref="https://github.com/example/calculator.git", base_revision="a" * 40,
        metadata={"repository_binding": {
            "provider": "github",
            "repository_full_name": "example/calculator",
            "repository_id": 123,
            "requested_ref": "main",
            "bound_by": "operator@example.test",
            "commit_sha": "a" * 40,
        }},
        evidence={}, revision=1,
    )

    class TaskRepository:
        def get(self, *args, **kwargs):
            return task

        def update_evidence(self, task_id, *, expected_revision, evidence, **kwargs):
            assert expected_revision == task.revision
            task.evidence.update(evidence)
            task.revision += 1
            return task

    provider = PostgresEngineeringConsoleProvider(lambda: None)
    provider.tasks = TaskRepository()
    provider._append_event = lambda **kwargs: None
    assignments = [
        {"task_id": "scope", "role": "planner", "objective": "Define calculator scope",
         "acceptance_criteria": ["Scope is clear"], "depends_on": [], "deliverables": ["scope.md"],
         "policy_refs": [], "requested_capabilities": []},
        {"task_id": "implementation", "role": "backend_engineer", "objective": "Implement operations",
         "acceptance_criteria": ["Four operations work"], "depends_on": ["scope"],
         "deliverables": ["calculator.py"], "policy_refs": [], "requested_capabilities": ["python"]},
        {"task_id": "verification", "role": "test_engineer", "objective": "Verify operations",
         "acceptance_criteria": ["All tests pass"], "depends_on": ["implementation"],
         "deliverables": ["test_calculator.py"], "policy_refs": [], "requested_capabilities": ["pytest"]},
    ]
    result = provider.submit_plan(
        task_id=task.task_id, workspace_id="workspace-a", user_id="operator@example.test",
        steps=["Define scope", "Implement", "Test"], assignments=assignments,
        summary="Calculator plan", planner={"provider": "test", "evidence_authority": "model_proposal_unverified"},
    )
    review = result["evidence"]["plan_review"]
    assert review["assignments"] == assignments
    assert review["summary"] == "Calculator plan"
    assert review["planner"]["trust"] == "model_proposal_unverified"
    assert review["state"] == "submitted"
    assert result["approval_required"] is True


def test_plan_submission_rejects_empty_steps():
    client = make_client(FakeEngineeringConsoleProvider())
    response = client.post("/api/v1/engineering/console/tasks/task-1/plan", headers={"x-test-workspace": "workspace-1"}, json={"steps": []})
    assert response.status_code == 422


def test_signed_gateway_context_overrides_service_identity_workspace_and_actor():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    headers = signed_gateway_context(workspace_id="workspace-2", actor_id="real-operator-42")
    response = client.post("/api/v1/engineering/console/tasks", headers=headers, json={
        "objective": "Use gateway identity", "acceptance_criteria": ["Actor is attributed correctly"]
    })
    assert response.status_code == 202
    assert provider.calls[-1][1] == "workspace-2"
    assert provider.calls[-1][2] == "real-operator-42"



def test_signed_gateway_context_accepts_legacy_five_field_envelope():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    headers = signed_gateway_context(include_platform_role=False)
    response = client.get("/api/v1/engineering/console/capabilities", headers=headers)
    assert response.status_code == 200
    assert response.json()["workspace_id"] == "workspace-2"


def test_signed_gateway_context_binds_explicit_platform_role_claim():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    headers = signed_gateway_context(platform_role="")
    headers["x-kcpg-context-platform-role"] = "super_admin"
    response = client.get("/api/v1/engineering/console/capabilities", headers=headers)
    assert response.status_code == 403
    assert response.json()["detail"] == "invalid_kcpg_context_signature"

def test_tampered_signed_gateway_context_is_rejected():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    headers = signed_gateway_context(workspace_id="workspace-2", actor_id="real-operator-42")
    headers["x-kcpg-context-workspace-id"] = "workspace-evil"
    response = client.get("/api/v1/engineering/console/capabilities", headers=headers)
    assert response.status_code == 403


def test_task_board_only_projects_a_worker_with_a_live_lease():
    from datetime import datetime, timedelta, timezone
    from services.kdo_engineering_console_provider import _active_agents_for_job

    now = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
    active = _active_agents_for_job({
        "job_id": "job-1", "status": "running", "lease_owner": "worker-7",
        "lease_expires_at": now + timedelta(seconds=45),
    }, now=now)
    assert len(active) == 1
    assert active[0]["agent_id"] == "worker-7"
    assert active[0]["role"] == "Build Worker"

    expired = _active_agents_for_job({
        "job_id": "job-1", "status": "running", "lease_owner": "worker-7",
        "lease_expires_at": now - timedelta(seconds=1),
    }, now=now)
    assert expired == []
    assert _active_agents_for_job({
        "job_id": "job-2", "status": "queued", "lease_owner": None,
        "lease_expires_at": None,
    }, now=now) == []


def test_task_board_build_job_projection_is_tenant_and_workspace_scoped():
    from datetime import datetime, timezone
    from services.kdo_engineering_console_provider import PostgresEngineeringConsoleProvider

    class Cursor:
        def __init__(self):
            self.query = None
            self.params = None
        def execute(self, query, params):
            self.query, self.params = query, params
        def fetchall(self):
            return [(
                "job-1", "task-1", "running", 2, "worker-7",
                datetime(2026, 11, 3, 12, 5, tzinfo=timezone.utc),
                datetime(2026, 11, 3, 11, 0, tzinfo=timezone.utc),
                datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc),
            )]
        def close(self):
            pass

    class Connection:
        def __init__(self):
            self.cur = Cursor()
            self.closed = False
        def cursor(self):
            return self.cur
        def close(self):
            self.closed = True

    connection = Connection()
    provider = PostgresEngineeringConsoleProvider(lambda: connection)
    jobs = provider._load_build_jobs(
        tenant_id="tenant-1", workspace_id="workspace-9", task_ids=["task-1"]
    )
    assert jobs["task-1"]["job_id"] == "job-1"
    assert jobs["task-1"]["attempts"] == 2
    assert connection.cur.params == ("tenant-1", "workspace-9", ["task-1"])
    assert "tenant_id=%s AND workspace_id=%s" in connection.cur.query
    assert connection.closed is True



def test_build_admission_requires_explicit_workspace_operator_request_and_verified_receipt():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    headers = signed_gateway_context(workspace_id="workspace-2", actor_id="real-operator-92")
    response = client.post(
        "/api/v1/engineering/console/tasks/task-9/build/admit",
        headers=headers,
    )
    assert response.status_code == 202
    assert response.json()["job_id"] == "kdojob-test-1"
    assert response.json()["admission_receipt_verified"] is True
    assert response.json()["execution_started"] is False
    assert provider.calls[-1] == ("admit_build", "task-9", "workspace-2", "real-operator-92")


def test_build_admission_rejects_missing_trusted_actor_identity():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-9/build/admit",
        headers={"x-test-workspace": "workspace-1", "x-test-user": ""},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "authenticated_operator_identity_required"
    assert not any(call[0] == "admit_build" for call in provider.calls)


def test_build_admission_fails_closed_when_provider_feature_is_disabled():
    provider = PostgresEngineeringConsoleProvider(lambda: None)
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-9/build/admit",
        headers={"x-test-workspace": "workspace-1", "x-test-user": "operator@example.test"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "engineering_persistence_or_provider_unavailable"


def test_build_admission_requires_provider_integration():
    client = make_client(SimpleNamespace())
    response = client.post(
        "/api/v1/engineering/console/tasks/task-9/build/admit",
        headers={"x-test-workspace": "workspace-1", "x-test-user": "operator@example.test"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "engineering_provider_missing_admit_build"


def test_workspace_recovery_route_is_workspace_operator_scoped_and_non_resuming():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    headers = signed_gateway_context(workspace_id="workspace-2", actor_id="operator-92")
    response = client.post(
        "/api/v1/engineering/console/tasks/task-9/workspace/reconcile",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["status"] == "restored_for_review"
    assert response.json()["automatic_resume"] is False
    assert response.json()["release_authorized"] is False
    assert provider.calls[-1] == ("reconcile_workspace", "task-9", "workspace-2", "operator-92")


def test_workspace_recovery_route_rejects_missing_trusted_operator_identity():
    provider = FakeEngineeringConsoleProvider()
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-9/workspace/reconcile",
        headers={"x-test-workspace": "workspace-1", "x-test-user": ""},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "authenticated_operator_identity_required"
    assert not any(call[0] == "reconcile_workspace" for call in provider.calls)


def test_workspace_recovery_route_fails_closed_when_provider_feature_is_disabled():
    provider = PostgresEngineeringConsoleProvider(lambda: None)
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-9/workspace/reconcile",
        headers={"x-test-workspace": "workspace-1", "x-test-user": "operator@example.test"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "engineering_persistence_or_provider_unavailable"


def test_console_provider_uses_binding_capable_postgres_task_repository():
    from services.kdo_engineering_postgres_repositories import (
        PostgresEngineeringTaskRepository as BindingCapableTaskRepository,
    )

    provider = PostgresEngineeringConsoleProvider(lambda: None)
    assert isinstance(provider.tasks, BindingCapableTaskRepository)
    assert callable(getattr(provider.tasks, "bind_repository", None))


def test_task_list_integrity_conflict_is_reported_as_conflict_not_internal_server_error():
    from services.kdo_engineering_task_repository import EngineeringTaskConflict

    class IntegrityFailureProvider:
        def list_tasks(self, *, workspace_id, limit):
            raise EngineeringTaskConflict("stored_task_fingerprint_mismatch")

    client = make_client(IntegrityFailureProvider())
    response = client.get("/api/v1/engineering/console/tasks")
    assert response.status_code == 409
    assert response.json()["detail"] == "engineering_task_revision_or_workflow_conflict"
