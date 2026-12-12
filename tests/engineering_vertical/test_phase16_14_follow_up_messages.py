"""Phase 16.14: durable engineering follow-up messages.

These tests prove the follow-up contract is real backend behavior, not browser
state: authenticated, workspace-scoped, idempotent, audited, and truthful about
delivery. They also prove a follow-up never approves a plan, starts execution, or
creates a duplicate task.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from api.dependencies import (
    auth_user_email_var,
    auth_workspace_id_var,
    require_auth,
    require_workspace_operator,
)
from routes.kdo_engineering_console import router
from services.kdo_engineering_console_provider import (
    EngineeringConsoleProviderError,
    PostgresEngineeringConsoleProvider,
)
from services.kdo_engineering_task_messages import (
    DELIVERY_DISPATCHED,
    DELIVERY_DISPATCH_FAILED,
    DELIVERY_PENDING_CONSUMER,
    EngineeringFollowUpInvalid,
    EngineeringFollowUpRejected,
    SQLiteEngineeringTaskMessageRepository,
    normalize_follow_up,
)
from services.kdo_engineering_task_repository import (
    EngineeringTaskConflict,
    EngineeringTaskNotFound,
    EngineeringTaskScopeError,
    SQLiteEngineeringTaskRepository,
)
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

# Same value as the existing console test module: the route verifies one process-wide
# signing secret, so parallel modules must agree on it.
TEST_CONTEXT_SECRET = "engineering-console-test-context-secret-long-enough"
os.environ["KCPG_CONTEXT_SIGNING_SECRET"] = TEST_CONTEXT_SECRET

FOLLOW_UP_PATH = "/api/v1/engineering/console/tasks/{task_id}/messages"
REPOSITORY_REF = "https://github.com/example/calculator.git"
BASE_REVISION = "a" * 40


# --------------------------------------------------------------------------- #
# HTTP helpers
# --------------------------------------------------------------------------- #


def signed_gateway_context(
    workspace_id="workspace-2", actor_id="reviewer-42", actor_role="operator",
):
    timestamp = str(int(time.time() * 1000))
    request_id = "follow-up-request-1"
    canonical = "|".join((timestamp, request_id, workspace_id, actor_id, actor_role, ""))
    signature = hmac.new(
        TEST_CONTEXT_SECRET.encode(), canonical.encode(), hashlib.sha256
    ).hexdigest()
    return {
        "x-kcpg-context-timestamp": timestamp,
        "x-kcpg-context-request-id": request_id,
        "x-kcpg-context-workspace-id": workspace_id,
        "x-kcpg-context-actor-id": actor_id,
        "x-kcpg-context-actor-role": actor_role,
        "x-kcpg-context-platform-role": "",
        "x-kcpg-context-signature": signature,
    }


def make_client(provider=None, *, operator_exception: HTTPException | None = None):
    app = FastAPI()
    app.include_router(router)
    app.state.container = SimpleNamespace()
    app.dependency_overrides[require_auth] = lambda: True
    if operator_exception is None:
        app.dependency_overrides[require_workspace_operator] = lambda: True
    else:
        def _raise():
            raise operator_exception

        app.dependency_overrides[require_workspace_operator] = _raise
    if provider is not None:
        app.state.kdo_engineering_console_provider = provider

    @app.middleware("http")
    async def test_request_scope(request, call_next):
        ws = auth_workspace_id_var.set(request.headers.get("x-test-workspace", "workspace-1"))
        user = auth_user_email_var.set(
            request.headers.get("x-test-user", "operator@example.test")
        )
        try:
            return await call_next(request)
        finally:
            auth_workspace_id_var.reset(ws)
            auth_user_email_var.reset(user)

    return TestClient(app)


class FakeFollowUpProvider:
    """Records delegation and returns a truthful default response."""

    def __init__(self, *, status="accepted", delivery=None, overrides=None):
        self.calls: list[dict] = []
        self.status = status
        self.delivery = delivery or {
            "status": "recorded_pending_consumer",
            "consumer": None,
            "dispatched": False,
            "retryable": False,
        }
        self.overrides = overrides or {}

    def append_follow_up(self, *, task_id, workspace_id, user_id, message, idempotency_key):
        self.calls.append({
            "task_id": task_id,
            "workspace_id": workspace_id,
            "user_id": user_id,
            "message": message,
            "idempotency_key": idempotency_key,
        })
        payload = {
            "task_id": task_id,
            "workspace_id": workspace_id,
            "status": self.status,
            "message_id": "msg-1",
            "correlation_id": "corr-1",
            "idempotency_key": idempotency_key or "generated-key",
            "sequence_no": 1,
            "replayed": False,
            "task_status": "proposed",
            "task_revision": 1,
            "repository_ref": REPOSITORY_REF,
            "base_revision": BASE_REVISION,
            "delivery": self.delivery,
            "agent_dispatched": self.delivery.get("dispatched") is True,
            "consumer_integration": "not_wired",
            "approval_triggered": False,
            "execution_started": False,
            "recorded_at": "2026-12-12T00:00:00+00:00",
        }
        payload.update(self.overrides)
        return payload


class RaisingProvider:
    def __init__(self, exc):
        self.exc = exc
        self.calls = []

    def append_follow_up(self, **kwargs):
        self.calls.append(kwargs)
        raise self.exc


class RecordingDispatcher:
    def __init__(self, behavior):
        self.behavior = behavior
        self.calls: list[dict] = []

    def dispatch(self, **kwargs):
        self.calls.append(kwargs)
        return self.behavior(kwargs) if callable(self.behavior) else self.behavior


# --------------------------------------------------------------------------- #
# Provider/real-repository fixtures
# --------------------------------------------------------------------------- #


def _task_contract(status=EngineeringTaskStatus.PROPOSED, *, task_id="task-follow-1"):
    return EngineeringTaskContract(
        task_id=task_id,
        tenant_id="ws-1",
        workspace_id="ws-1",
        objective="Add a calculator",
        acceptance_criteria=("All four operations work",),
        idempotency_key="intake-1",
        status=status,
        repository_ref=REPOSITORY_REF,
        base_revision=BASE_REVISION,
        metadata={
            "submitted_by": "operator@example.test",
            "intake_source": "kdo_control_plane",
            "repository_binding": {
                "provider": "github",
                "repository_full_name": "example/calculator",
                "repository_id": 123,
                "requested_ref": "main",
                "bound_by": "operator@example.test",
                "commit_sha": BASE_REVISION,
            },
        },
    )


def _build_provider(*, dispatcher=None, status=EngineeringTaskStatus.PROPOSED):
    tasks = SQLiteEngineeringTaskRepository()
    tasks.create(_task_contract(status))
    provider = PostgresEngineeringConsoleProvider(
        lambda: None, follow_up_dispatcher=dispatcher
    )
    provider.tasks = tasks
    provider.messages = SQLiteEngineeringTaskMessageRepository()
    events: list[dict] = []

    def append_event(**kwargs):
        event = {**kwargs, "event_id": f"evt-{len(events) + 1}", "sequence_no": len(events) + 1}
        events.append(event)
        return event

    provider._append_event = append_event
    return provider, tasks, events


def _call(provider, **overrides):
    kwargs = {
        "task_id": "task-follow-1",
        "workspace_id": "ws-1",
        "user_id": "operator@example.test",
        "message": "Please also add integer division.",
        "idempotency_key": "follow-up-1",
    }
    kwargs.update(overrides)
    return provider.append_follow_up(**kwargs)


# --------------------------------------------------------------------------- #
# Route contract
# --------------------------------------------------------------------------- #


def _follow_up_route():
    for route in router.routes:
        if getattr(route, "path", None) == FOLLOW_UP_PATH and "POST" in getattr(route, "methods", set()):
            return route
    raise AssertionError("follow-up route is not registered")


def test_follow_up_route_requires_workspace_operator_authority():
    route = _follow_up_route()
    dependencies = [dependency.call for dependency in route.dependant.dependencies]
    assert require_workspace_operator in dependencies
    assert route.status_code == 202


def test_follow_up_unauthenticated_request_is_rejected_before_the_provider():
    provider = FakeFollowUpProvider()
    client = make_client(provider, operator_exception=HTTPException(status_code=401, detail="unauthorized"))
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 401
    assert provider.calls == []


def test_follow_up_insufficient_role_is_rejected_before_the_provider():
    provider = FakeFollowUpProvider()
    client = make_client(
        provider,
        operator_exception=HTTPException(status_code=403, detail="workspace_operator_required"),
    )
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 403
    assert provider.calls == []


def test_follow_up_success_is_authenticated_workspace_scoped_and_truthful():
    provider = FakeFollowUpProvider()
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1", "x-test-user": "operator@example.test"},
        json={"message": "  Add division too  ", "idempotency_key": "follow-42"},
    )
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "accepted"
    assert body["message_id"] == "msg-1"
    assert body["correlation_id"] == "corr-1"
    assert body["approval_triggered"] is False
    assert body["execution_started"] is False
    assert provider.calls == [{
        "task_id": "task-1",
        "workspace_id": "workspace-1",
        "user_id": "operator@example.test",
        "message": "Add division too",
        "idempotency_key": "follow-42",
    }]


def test_follow_up_uses_signed_gateway_workspace_and_actor_scope():
    provider = FakeFollowUpProvider()
    client = make_client(provider)
    headers = signed_gateway_context(workspace_id="workspace-9", actor_id="operator-9")
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers=headers,
        json={"message": "hello"},
    )
    assert response.status_code == 202
    assert provider.calls[0]["workspace_id"] == "workspace-9"
    assert provider.calls[0]["user_id"] == "operator-9"


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"message": ""},
        {"message": "   "},
        {"message": 123},
        {"message": "x" * 4001},
        {"message": "ok", "idempotency_key": 5},
        {"message": "ok", "idempotency_key": "k" * 201},
        {"message": "bad\x00nul"},
    ],
)
def test_follow_up_rejects_invalid_or_oversized_input(payload):
    provider = FakeFollowUpProvider()
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json=payload,
    )
    assert response.status_code == 422
    assert provider.calls == []


def test_follow_up_rejects_missing_trusted_actor_identity():
    provider = FakeFollowUpProvider()
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1", "x-test-user": ""},
        json={"message": "hello"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "authenticated_operator_identity_required"
    assert provider.calls == []


def test_follow_up_terminal_task_returns_typed_conflict():
    provider = RaisingProvider(EngineeringFollowUpRejected("engineering_task_terminal_state"))
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "error": "engineering_follow_up_rejected",
        "reason": "engineering_task_terminal_state",
        "retryable": False,
    }


def test_follow_up_resource_limit_returns_429():
    provider = RaisingProvider(EngineeringFollowUpRejected("engineering_follow_up_limit_reached"))
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 429
    assert response.json()["detail"]["reason"] == "engineering_follow_up_limit_reached"


def test_follow_up_unknown_task_is_404_not_500():
    provider = RaisingProvider(EngineeringTaskNotFound("engineering_task_not_found"))
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-missing/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 404


def test_follow_up_persistence_failure_is_not_reported_as_accepted():
    provider = RaisingProvider(EngineeringConsoleProviderError("engineering_event_persistence_failed"))
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 503
    assert "message_id" not in response.json()


def test_follow_up_rejects_untruthful_provider_response():
    provider = FakeFollowUpProvider(overrides={"approval_triggered": True})
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 502
    assert response.json()["detail"] == "invalid_engineering_follow_up_response"


def test_follow_up_rejects_response_without_message_identity():
    provider = FakeFollowUpProvider(overrides={"message_id": ""})
    client = make_client(provider)
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 502


def test_follow_up_requires_provider_integration():
    client = make_client(SimpleNamespace())
    response = client.post(
        "/api/v1/engineering/console/tasks/task-1/messages",
        headers={"x-test-workspace": "workspace-1"},
        json={"message": "hello"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "engineering_provider_missing_append_follow_up"


# --------------------------------------------------------------------------- #
# Real provider behavior: persistence, audit, idempotency, no side effects
# --------------------------------------------------------------------------- #


def test_follow_up_is_persisted_audited_and_reports_pending_consumer():
    provider, tasks, events = _build_provider()
    result = _call(provider)

    assert result["status"] == "accepted"
    assert result["delivery"]["status"] == "recorded_pending_consumer"
    assert result["agent_dispatched"] is False
    assert result["consumer_integration"] == "not_wired"
    assert result["approval_triggered"] is False
    assert result["execution_started"] is False
    assert result["task_id"] == "task-follow-1"
    assert result["base_revision"] == BASE_REVISION

    stored = provider.messages.list_for_task(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )
    assert len(stored) == 1
    assert stored[0]["message_id"] == result["message_id"]
    assert stored[0]["body"] == "Please also add integer division."
    assert stored[0]["delivery_state"] == DELIVERY_PENDING_CONSUMER
    assert stored[0]["event_sequence_no"] == 1

    assert [event["event_type"] for event in events] == ["follow_up_message_recorded"]
    payload = events[0]["payload"]
    assert payload["message_id"] == result["message_id"]
    assert payload["message"] == "Please also add integer division."
    assert payload["approval_triggered"] is False
    assert payload["execution_started"] is False
    assert payload["base_revision"] == BASE_REVISION
    assert events[0]["actor_id"] == "operator@example.test"


def test_follow_up_preserves_task_identity_revision_pin_and_creates_no_task():
    provider, tasks, events = _build_provider()
    before = tasks.get("task-follow-1", tenant_id="ws-1", workspace_id="ws-1")
    result = _call(provider)
    after = tasks.get("task-follow-1", tenant_id="ws-1", workspace_id="ws-1")

    assert after.fingerprint() == before.fingerprint()
    assert after.task_id == "task-follow-1"
    assert after.status is EngineeringTaskStatus.PROPOSED
    assert after.revision == 1
    assert after.base_revision == BASE_REVISION
    assert after.repository_ref == REPOSITORY_REF
    assert after.metadata["repository_binding"]["commit_sha"] == BASE_REVISION
    assert result["task_revision"] == 1
    assert len(tasks.list_scope(tenant_id="ws-1", workspace_id="ws-1")) == 1
    assert events[0]["payload"]["approval_triggered"] is False


def test_follow_up_never_calls_plan_decision_or_admission_paths():
    provider, _tasks, events = _build_provider()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("follow-up must not invoke plan/decision/admission paths")

    provider.generate_plan = forbidden
    provider.submit_plan = forbidden
    provider.decide = forbidden
    provider.admit_build = forbidden
    provider._build_admission = forbidden
    provider._plan_generator = forbidden

    result = _call(provider)
    assert result["status"] == "accepted"
    assert result["approval_triggered"] is False
    assert result["execution_started"] is False
    assert len(events) == 1


def test_follow_up_idempotent_replay_returns_same_message_and_single_event():
    provider, _tasks, events = _build_provider()
    first = _call(provider)
    second = _call(provider)

    assert second["replayed"] is True
    assert second["message_id"] == first["message_id"]
    assert second["correlation_id"] == first["correlation_id"]
    assert len(events) == 1
    assert len(provider.messages.list_for_task(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )) == 1


def test_follow_up_idempotency_key_reuse_with_different_message_conflicts():
    provider, _tasks, _events = _build_provider()
    _call(provider)
    with pytest.raises(EngineeringTaskConflict):
        _call(provider, message="A different follow-up")


def test_follow_up_rejects_terminal_task_without_persisting():
    provider, _tasks, events = _build_provider(status=EngineeringTaskStatus.COMPLETED)
    with pytest.raises(EngineeringFollowUpRejected) as excinfo:
        _call(provider)
    assert excinfo.value.reason == "engineering_task_terminal_state"
    assert provider.messages.list_for_task(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    ) == []
    assert events == []


def test_follow_up_cross_workspace_is_not_found_and_never_persists():
    provider, _tasks, events = _build_provider()
    with pytest.raises(EngineeringTaskNotFound):
        _call(provider, workspace_id="ws-other")
    assert events == []


def test_follow_up_unknown_task_is_not_found():
    provider, _tasks, _events = _build_provider()
    with pytest.raises(EngineeringTaskNotFound):
        _call(provider, task_id="task-does-not-exist")


def test_follow_up_event_failure_is_retryable_and_retry_recovers():
    provider, _tasks, events = _build_provider()
    original = provider._append_event

    def failing(**kwargs):
        raise EngineeringConsoleProviderError("engineering_event_persistence_failed")

    provider._append_event = failing
    with pytest.raises(EngineeringConsoleProviderError):
        _call(provider)

    stored = provider.messages.list_for_task(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )
    assert len(stored) == 1
    assert stored[0]["event_sequence_no"] is None
    assert events == []

    provider._append_event = original
    recovered = _call(provider)
    assert recovered["replayed"] is True
    assert recovered["sequence_no"] == 1
    assert len(events) == 1
    assert len(provider.messages.list_for_task(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )) == 1


def test_follow_up_dispatch_success_reports_queued_and_records_dispatch():
    dispatcher = RecordingDispatcher({"status": "queued", "consumer": "engineering_planner"})
    provider, _tasks, events = _build_provider(dispatcher=dispatcher)
    result = _call(provider)

    assert result["status"] == "queued"
    assert result["delivery"]["status"] == "queued"
    assert result["agent_dispatched"] is True
    assert result["consumer_integration"] == "wired"
    assert dispatcher.calls[0]["workspace_id"] == "ws-1"
    assert dispatcher.calls[0]["task"]["base_revision"] == BASE_REVISION
    assert dispatcher.calls[0]["message"]["body"] == "Please also add integer division."
    stored = provider.messages.get(
        result["message_id"], tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )
    assert stored["delivery_state"] == DELIVERY_DISPATCHED
    assert stored["delivery_consumer"] == "engineering_planner"
    assert [event["event_type"] for event in events] == [
        "follow_up_message_recorded", "follow_up_message_dispatched"
    ]


def test_follow_up_dispatch_failure_is_truthful_and_retryable_without_duplicates():
    def boom(_kwargs):
        raise RuntimeError("upstream agent unavailable")

    dispatcher = RecordingDispatcher(boom)
    provider, _tasks, events = _build_provider(dispatcher=dispatcher)
    first = _call(provider)

    assert first["status"] == "accepted"
    assert first["delivery"]["status"] == "dispatch_failed"
    assert first["delivery"]["retryable"] is True
    assert first["agent_dispatched"] is False
    stored = provider.messages.get(
        first["message_id"], tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )
    assert stored["delivery_state"] == DELIVERY_DISPATCH_FAILED
    assert stored["dispatch_attempts"] == 1
    assert "upstream agent unavailable" not in (stored["last_dispatch_error"] or "")
    assert [event["event_type"] for event in events] == [
        "follow_up_message_recorded", "follow_up_message_dispatch_failed"
    ]

    dispatcher.behavior = {"status": "delivered", "consumer": "engineering_planner"}
    retried = _call(provider)
    assert retried["replayed"] is True
    assert retried["message_id"] == first["message_id"]
    assert retried["delivery"]["status"] == "dispatched"
    assert retried["agent_dispatched"] is True
    stored = provider.messages.get(
        retried["message_id"], tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )
    assert stored["dispatch_attempts"] == 2
    assert len(provider.messages.list_for_task(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-follow-1"
    )) == 1


def test_follow_up_dispatch_invalid_result_never_claims_delivery():
    dispatcher = RecordingDispatcher({"status": "probably"})
    provider, _tasks, _events = _build_provider(dispatcher=dispatcher)
    result = _call(provider)
    assert result["status"] == "accepted"
    assert result["delivery"]["status"] == "dispatch_failed"
    assert result["agent_dispatched"] is False


def test_capabilities_truthfully_report_follow_up_delivery():
    without_consumer = PostgresEngineeringConsoleProvider(lambda: None)
    caps = without_consumer.capabilities(workspace_id="ws-1")
    assert caps["follow_up_messages"] is True
    assert caps["follow_up_dispatch"] is False
    assert any("Follow-up messages" in limitation for limitation in caps["limitations"])

    dispatcher = RecordingDispatcher({"status": "queued"})
    with_consumer = PostgresEngineeringConsoleProvider(lambda: None, follow_up_dispatcher=dispatcher)
    caps = with_consumer.capabilities(workspace_id="ws-1")
    assert caps["follow_up_dispatch"] is True
    assert not any("Follow-up messages" in limitation for limitation in caps["limitations"])


# --------------------------------------------------------------------------- #
# Message repository contract
# --------------------------------------------------------------------------- #


def test_message_repository_is_scope_isolated():
    repo = SQLiteEngineeringTaskMessageRepository()
    record, replayed = repo.create(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-1",
        actor_id="operator@example.test", body="hello", idempotency_key="k1",
    )
    assert replayed is False
    assert record["delivery_state"] == DELIVERY_PENDING_CONSUMER
    assert repo.get(record["message_id"], tenant_id="ws-1", workspace_id="ws-1", task_id="task-1")
    with pytest.raises(EngineeringTaskNotFound):
        repo.get(record["message_id"], tenant_id="ws-1", workspace_id="ws-2", task_id="task-1")
    assert repo.list_for_task(tenant_id="ws-1", workspace_id="ws-2", task_id="task-1") == []
    with pytest.raises(EngineeringTaskScopeError):
        repo.create(
            tenant_id="", workspace_id="ws-1", task_id="task-1",
            actor_id="operator@example.test", body="hello", idempotency_key="k2",
        )


def test_message_repository_records_event_sequence_and_dispatch_outcome():
    repo = SQLiteEngineeringTaskMessageRepository()
    record, _ = repo.create(
        tenant_id="ws-1", workspace_id="ws-1", task_id="task-1",
        actor_id="operator@example.test", body="hello", idempotency_key="k1",
    )
    with_event = repo.mark_event_recorded(
        record["message_id"], tenant_id="ws-1", workspace_id="ws-1",
        task_id="task-1", sequence_no=7,
    )
    assert with_event["event_sequence_no"] == 7
    dispatched = repo.record_dispatch_outcome(
        record["message_id"], tenant_id="ws-1", workspace_id="ws-1",
        task_id="task-1", delivery_state=DELIVERY_DISPATCHED, consumer="planner",
    )
    assert dispatched["delivery_state"] == DELIVERY_DISPATCHED
    assert dispatched["dispatch_attempts"] == 1
    assert dispatched["delivery_consumer"] == "planner"
    with pytest.raises(ValueError):
        repo.record_dispatch_outcome(
            record["message_id"], tenant_id="ws-1", workspace_id="ws-1",
            task_id="task-1", delivery_state="nonsense",
        )


def test_message_repository_enforces_per_task_message_budget(monkeypatch):
    from services import kdo_engineering_task_messages as module

    monkeypatch.setattr(module, "FOLLOW_UP_MAX_MESSAGES_PER_TASK", 2)
    repo = SQLiteEngineeringTaskMessageRepository()
    for key in ("k1", "k2"):
        repo.create(
            tenant_id="ws-1", workspace_id="ws-1", task_id="task-1",
            actor_id="operator@example.test", body=f"message {key}", idempotency_key=key,
        )
    with pytest.raises(EngineeringFollowUpRejected) as excinfo:
        repo.create(
            tenant_id="ws-1", workspace_id="ws-1", task_id="task-1",
            actor_id="operator@example.test", body="third", idempotency_key="k3",
        )
    assert excinfo.value.reason == "engineering_follow_up_limit_reached"


def test_normalize_follow_up_bounds_and_server_generated_keys():
    body, key = normalize_follow_up(message="  hello  ")
    assert body == "hello"
    assert len(key) == 32
    with pytest.raises(EngineeringFollowUpInvalid):
        normalize_follow_up(message="")
    with pytest.raises(EngineeringFollowUpInvalid):
        normalize_follow_up(message="x" * 4001)
    with pytest.raises(EngineeringFollowUpInvalid):
        normalize_follow_up(message="ok", idempotency_key="k" * 201)


# --------------------------------------------------------------------------- #
# Real event-chain integration (fake PostgreSQL DB-API boundary)
# --------------------------------------------------------------------------- #


class FakeEventCursor:
    def __init__(self, connection):
        self.connection = connection
        self.one = None

    def execute(self, sql, params=None):
        if "pg_advisory_xact_lock" in sql:
            self.one = None
        elif "SELECT sequence_no,event_hash" in sql:
            latest = self.connection.events[-1] if self.connection.events else None
            self.one = None if latest is None else (latest["sequence_no"], latest["event_hash"])
        elif "INSERT INTO public.kdo_engineering_console_events" in sql:
            self.connection.events.append({
                "event_id": params[0], "task_id": params[1], "tenant_id": params[2],
                "workspace_id": params[3], "sequence_no": params[4], "event_type": params[5],
                "actor_id": params[6], "payload_json": params[7], "previous_hash": params[9],
                "event_hash": params[10],
            })
        else:  # pragma: no cover - unexpected SQL
            raise AssertionError(f"unexpected SQL: {sql}")

    def fetchone(self):
        return self.one

    def fetchall(self):
        return []

    def close(self):
        pass


class FakeEventConnection:
    def __init__(self):
        self.events: list[dict] = []

    def cursor(self):
        return FakeEventCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


def test_follow_up_writes_real_hash_chained_event_with_task_scope():
    connection = FakeEventConnection()
    tasks = SQLiteEngineeringTaskRepository()
    tasks.create(_task_contract())
    provider = PostgresEngineeringConsoleProvider(lambda: connection)
    provider.tasks = tasks
    provider.messages = SQLiteEngineeringTaskMessageRepository()

    result = _call(provider)

    assert result["sequence_no"] == 1
    assert len(connection.events) == 1
    event = connection.events[0]
    assert event["task_id"] == "task-follow-1"
    assert event["tenant_id"] == "ws-1"
    assert event["workspace_id"] == "ws-1"
    assert event["event_type"] == "follow_up_message_recorded"
    assert event["actor_id"] == "operator@example.test"
    assert event["previous_hash"] == "GENESIS"
    assert len(event["event_hash"]) == 64
