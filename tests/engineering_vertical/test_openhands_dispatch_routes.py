"""Route-level tests for the authenticated OpenHands operator surface.

The routes are exercised through the real engineering console router with the
existing auth dependencies overridden, exactly like the other console route
tests. No network call is made.
"""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.dependencies import (
    auth_user_email_var,
    auth_workspace_id_var,
    require_auth,
    require_workspace_operator,
)
from routes.kdo_engineering_console import router
from services.kdo_engineering_openhands_cloud import (
    OpenHandsCloudSettings,
    OpenHandsCloudTaskProvider,
    OpenHandsConversationLink,
)
from services.kdo_engineering_openhands_dispatch import (
    OpenHandsDispatchError,
    OpenHandsDispatchService,
)
from services.kdo_engineering_openhands_links import (
    SQLiteOpenHandsConversationLinkStore,
)
from services.kdo_engineering_task_repository import SQLiteEngineeringTaskRepository
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

WORKSPACE = "workspace-1"
ACTOR = "operator@example.test"
REPO_FULL_NAME = "Kanyoza2096/AI-Automation-Platform"
BASE_REVISION = "b" * 40
START_TASK_ID = "11111111-1111-4111-8111-111111111111"
CONVERSATION_ID = "22222222-2222-4222-8222-222222222222"


def make_client(*, openhands=None, provider=True) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[require_auth] = lambda: True
    app.dependency_overrides[require_workspace_operator] = lambda: True
    if provider:
        app.state.kdo_engineering_console_provider = SimpleNamespace(openhands=openhands)

    @app.middleware("http")
    async def test_request_scope(request, call_next):
        workspace = auth_workspace_id_var.set(request.headers.get("x-test-workspace", WORKSPACE))
        user = auth_user_email_var.set(request.headers.get("x-test-user", ACTOR))
        try:
            return await call_next(request)
        finally:
            auth_workspace_id_var.reset(workspace)
            auth_user_email_var.reset(user)

    return TestClient(app)


class FakeOpenHandsService:
    def __init__(
        self,
        *,
        readiness: dict | None = None,
        dispatch_result=None,
        dispatch_error: Exception | None = None,
        status_result=None,
        status_error: Exception | None = None,
    ) -> None:
        self.calls: list[tuple[str, dict]] = []
        self._readiness = readiness
        self._dispatch_result = dispatch_result
        self._dispatch_error = dispatch_error
        self._status_result = status_result
        self._status_error = status_error

    def readiness(self, *, workspace_id):
        self.calls.append(("readiness", {"workspace_id": workspace_id}))
        return self._readiness or {
            "provider": "openhands_cloud",
            "status": "ready",
            "reason_code": "openhands_cloud_ready",
            "mutating": False,
            "checked": True,
            "dispatch_available": True,
            "workspace_id": workspace_id,
        }

    def dispatch(self, **kwargs):
        self.calls.append(("dispatch", kwargs))
        if self._dispatch_error is not None:
            raise self._dispatch_error
        return self._dispatch_result

    def status(self, **kwargs):
        self.calls.append(("status", kwargs))
        if self._status_error is not None:
            raise self._status_error
        return self._status_result


def _dispatch_payload(task_id: str = "task-1") -> dict:
    return {
        "provider": "openhands_cloud",
        "status": "conversation_recorded",
        "task_id": task_id,
        "task_revision": 4,
        "task_status": "planned",
        "link": {
            "provider": "openhands_cloud",
            "task_id": task_id,
            "start_task_id": START_TASK_ID,
            "authoritative": False,
            "verification_status": "not_verified",
            "execution_authority_granted": False,
            "publish_authorized": False,
        },
        "dispatch_authorized": False,
        "execution_authority_granted": False,
        "publish_authorized": False,
        "task_lifecycle_modified": False,
    }


def _status_payload(task_id: str = "task-1") -> dict:
    return {
        "provider": "openhands_cloud",
        "task_id": task_id,
        "task_revision": 4,
        "task_status": "planned",
        "link": {"task_id": task_id, "authoritative": False},
        "start_task": None,
        "conversation": None,
        "provider_state": {"start_task_status": None},
        "authoritative": False,
        "verification_status": "not_verified",
        "task_lifecycle_modified": False,
        "provider_completion_is_not_kdo_completion": True,
    }


# ---------------------------------------------------------------------------
# Readiness
# ---------------------------------------------------------------------------


def test_readiness_reports_disabled_without_any_service_call():
    client = make_client(openhands=None)
    response = client.get("/api/v1/engineering/console/openhands/readiness")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "disabled"
    assert body["reason_code"] == "openhands_cloud_provider_disabled"
    assert body["mutating"] is False
    assert body["dispatch_available"] is False


def test_readiness_returns_the_service_projection_for_the_authenticated_workspace():
    service = FakeOpenHandsService()
    client = make_client(openhands=service)

    response = client.get("/api/v1/engineering/console/openhands/readiness")

    assert response.status_code == 200
    assert response.json()["status"] == "ready"
    assert service.calls == [("readiness", {"workspace_id": WORKSPACE})]


def test_readiness_rejects_a_mutating_service_projection():
    service = FakeOpenHandsService(
        readiness={"status": "ready", "mutating": True, "dispatch_available": True}
    )
    client = make_client(openhands=service)

    assert client.get("/api/v1/engineering/console/openhands/readiness").status_code == 502


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------


def test_dispatch_is_unavailable_while_the_feature_is_disabled():
    client = make_client(openhands=None)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/openhands/dispatch", json={}
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "openhands_cloud_provider_disabled"


def test_dispatch_uses_only_the_authenticated_scope_and_actor():
    service = FakeOpenHandsService(dispatch_result=_dispatch_payload())
    client = make_client(openhands=service)

    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/openhands/dispatch",
        json={},
        headers={"x-test-workspace": WORKSPACE, "x-test-user": ACTOR},
    )

    assert response.status_code == 202
    assert response.json()["link"]["start_task_id"] == START_TASK_ID
    assert service.calls == [
        (
            "dispatch",
            {
                "task_id": "task-1",
                "tenant_id": WORKSPACE,
                "workspace_id": WORKSPACE,
                "actor_id": ACTOR,
                "autorun": True,
            },
        )
    ]


def test_dispatch_rejects_caller_supplied_repository_branch_or_plan_fields():
    service = FakeOpenHandsService(dispatch_result=_dispatch_payload())
    client = make_client(openhands=service)

    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/openhands/dispatch",
        json={
            "repository_full_name": "attacker/repo",
            "selected_branch": "evil",
            "plan_digest": "e" * 64,
            "actor_id": "someone-else",
            "autorun": False,
        },
    )

    assert response.status_code == 202
    kwargs = service.calls[0][1]
    assert kwargs["actor_id"] == ACTOR
    # Only autorun is honoured.
    assert kwargs["autorun"] is False
    assert set(kwargs) == {"task_id", "tenant_id", "workspace_id", "actor_id", "autorun"}


def test_dispatch_requires_an_authenticated_operator_identity():
    service = FakeOpenHandsService(dispatch_result=_dispatch_payload())
    client = make_client(openhands=service)

    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/openhands/dispatch",
        json={},
        headers={"x-test-user": "authenticated_user"},
    )

    assert response.status_code == 403
    assert service.calls == []


@pytest.mark.parametrize("body", [{"autorun": "yes"}, {"autorun": 1}])
def test_dispatch_validates_autorun(body):
    service = FakeOpenHandsService(dispatch_result=_dispatch_payload())
    client = make_client(openhands=service)

    assert (
        client.post(
            "/api/v1/engineering/console/tasks/task-1/openhands/dispatch", json=body
        ).status_code
        == 422
    )
    assert service.calls == []


@pytest.mark.parametrize(
    "error, status_code, expected_error",
    [
        (
            OpenHandsDispatchError(
                "openhands_cloud_repository_binding_unverified", category="conflict"
            ),
            409,
            "openhands_dispatch_rejected",
        ),
        (
            OpenHandsDispatchError("engineering_task_not_found", category="not_found"),
            404,
            "openhands_conversation_not_found",
        ),
        (
            OpenHandsDispatchError(
                "openhands_dispatch_operator_identity_required", category="unauthorized"
            ),
            403,
            "openhands_dispatch_not_authorized",
        ),
        (
            OpenHandsDispatchError(
                "openhands_cloud_provider_unavailable", category="unavailable"
            ),
            503,
            "openhands_provider_unavailable",
        ),
    ],
)
def test_dispatch_error_categories_map_to_the_operator_status(error, status_code, expected_error):
    service = FakeOpenHandsService(dispatch_error=error)
    client = make_client(openhands=service)

    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/openhands/dispatch", json={}
    )

    assert response.status_code == status_code
    assert response.json()["detail"]["error"] == expected_error
    assert response.json()["detail"]["reason"] == error.reason


def test_dispatch_reconciliation_exposes_the_pending_link():
    pending = OpenHandsConversationLink(
        tenant_id=WORKSPACE,
        workspace_id=WORKSPACE,
        task_id="task-1",
        task_revision=4,
        plan_digest="a" * 64,
        repository_full_name=REPO_FULL_NAME,
        base_revision=BASE_REVISION,
        start_task_id=START_TASK_ID,
        app_conversation_id=CONVERSATION_ID,
        sandbox_id=None,
        agent_server_url=None,
        start_task_status="READY",
        correlation_id="correlation-1",
        created_at="2026-12-25T10:00:00+00:00",
    )
    service = FakeOpenHandsService(
        dispatch_error=OpenHandsDispatchError(
            "openhands_conversation_link_persistence_failed",
            category="unavailable",
            ambiguous=True,
            reconciliation_required=True,
            pending_link=pending,
        )
    )
    client = make_client(openhands=service)

    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/openhands/dispatch", json={}
    )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["error"] == "openhands_dispatch_reconciliation_required"
    assert detail["reconciliation_required"] is True
    assert detail["ambiguous"] is True
    assert detail["link"]["start_task_id"] == START_TASK_ID


def test_dispatch_rejects_a_response_that_claims_authority():
    payload = _dispatch_payload()
    payload["dispatch_authorized"] = True
    service = FakeOpenHandsService(dispatch_result=payload)
    client = make_client(openhands=service)

    assert (
        client.post(
            "/api/v1/engineering/console/tasks/task-1/openhands/dispatch", json={}
        ).status_code
        == 502
    )


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------


def test_status_is_unavailable_while_the_feature_is_disabled():
    client = make_client(openhands=None)
    response = client.get("/api/v1/engineering/console/tasks/task-1/openhands")

    assert response.status_code == 503
    assert response.json()["detail"]["error"] == "openhands_cloud_provider_disabled"


def test_status_returns_the_projection_for_the_authenticated_workspace():
    service = FakeOpenHandsService(status_result=_status_payload())
    client = make_client(openhands=service)

    response = client.get("/api/v1/engineering/console/tasks/task-1/openhands")

    assert response.status_code == 200
    assert response.json()["provider_completion_is_not_kdo_completion"] is True
    assert service.calls == [
        ("status", {"task_id": "task-1", "tenant_id": WORKSPACE, "workspace_id": WORKSPACE})
    ]


def test_status_not_found_maps_to_404():
    service = FakeOpenHandsService(
        status_error=OpenHandsDispatchError(
            "openhands_conversation_link_not_found", category="not_found"
        )
    )
    client = make_client(openhands=service)

    response = client.get("/api/v1/engineering/console/tasks/task-1/openhands")

    assert response.status_code == 404
    assert response.json()["detail"]["error"] == "openhands_conversation_not_found"


def test_status_rejects_a_response_that_claims_authority():
    payload = _status_payload()
    payload["authoritative"] = True
    service = FakeOpenHandsService(status_result=payload)
    client = make_client(openhands=service)

    assert (
        client.get("/api/v1/engineering/console/tasks/task-1/openhands").status_code == 502
    )


# ---------------------------------------------------------------------------
# End-to-end through the real service, provider and store
# ---------------------------------------------------------------------------


def _plan_review(steps):
    normalized = [step.strip() for step in steps]
    digest = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "state": "approved",
        "steps": normalized,
        "digest": digest,
        "approved_digest": digest,
        "reviewed_by": "reviewer@example.com",
    }


def _planned_task() -> EngineeringTaskContract:
    return EngineeringTaskContract(
        task_id="task-1",
        tenant_id=WORKSPACE,
        workspace_id=WORKSPACE,
        objective="Correct the README so it matches the code",
        acceptance_criteria=("README statements match the code",),
        idempotency_key="idem-task-1",
        status=EngineeringTaskStatus.PLANNED,
        revision=4,
        repository_ref=f"https://github.com/{REPO_FULL_NAME}.git",
        base_revision=BASE_REVISION,
        metadata={
            "repository_binding": {
                "provider": "github",
                "repository_id": 123456,
                "repository_full_name": REPO_FULL_NAME,
                "requested_ref": "staging",
                "commit_sha": BASE_REVISION,
                "bound_by": ACTOR,
            }
        },
        evidence={"plan_review": _plan_review(["Read the README", "Fix statements"])},
    )


def _real_service(transport) -> tuple[OpenHandsDispatchService, SQLiteEngineeringTaskRepository]:
    tasks = SQLiteEngineeringTaskRepository()
    tasks.create(_planned_task())
    store = SQLiteOpenHandsConversationLinkStore()
    provider = OpenHandsCloudTaskProvider(
        settings=OpenHandsCloudSettings(
            api_key="route-test-key", base_url="https://app.all-hands.dev", enabled=True
        ),
        transport=transport,
        link_store=store,
    )
    service = OpenHandsDispatchService(
        provider=provider,
        tasks_repo=tasks,
        settings=provider.settings,
    )
    return service, tasks


def test_dispatch_and_status_round_trip_through_the_real_service():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "id": START_TASK_ID,
                    "status": "READY",
                    "app_conversation_id": CONVERSATION_ID,
                    "sandbox_id": "sandbox-abc123",
                    "created_at": "2026-12-25T10:00:00Z",
                    "updated_at": "2026-12-25T10:00:00Z",
                },
            )
        if request.url.path.endswith("/start-tasks"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": START_TASK_ID,
                        "status": "READY",
                        "app_conversation_id": CONVERSATION_ID,
                    }
                ],
            )
        return httpx.Response(
            200,
            json=[
                {
                    "id": CONVERSATION_ID,
                    "execution_status": "finished",
                    "sandbox_status": "RUNNING",
                }
            ],
        )

    service, tasks = _real_service(httpx.MockTransport(handler))
    client = make_client(openhands=service)

    dispatched = client.post(
        "/api/v1/engineering/console/tasks/task-1/openhands/dispatch", json={}
    )
    assert dispatched.status_code == 202
    body = dispatched.json()
    assert body["link"]["start_task_id"] == START_TASK_ID
    assert body["task_status"] == "planned"
    assert body["task_lifecycle_modified"] is False

    status = client.get("/api/v1/engineering/console/tasks/task-1/openhands")
    assert status.status_code == 200
    projection = status.json()
    assert projection["provider_state"]["execution_status"] == "finished"
    assert projection["authoritative"] is False
    # A finished provider conversation never completes the KDO task.
    stored = tasks.get("task-1", tenant_id=WORKSPACE, workspace_id=WORKSPACE)
    assert stored.status is EngineeringTaskStatus.PLANNED
    assert "review_status" not in stored.evidence
    service.close()
