"""Authorized OpenHands Cloud dispatch tests.

Everything here is offline: HTTP is mocked with ``httpx.MockTransport``, task
persistence uses the real SQLite engineering task repository, and the durable
link store is the real SQLite store. No credential is real and no network call
is made.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import threading

import httpx
import pytest

from services.kdo_engineering_openhands_cloud import (
    ENABLED_ENV,
    API_KEY_ENV,
    NullConversationLinkStore,
    OpenHandsCloudSettings,
    OpenHandsCloudTaskProvider,
)
from services.kdo_engineering_openhands_dispatch import (
    OpenHandsDispatchError,
    OpenHandsDispatchService,
    build_openhands_dispatch_service_from_environment,
)
from services.kdo_engineering_openhands_links import (
    CONVERSATION_LINK_EVENT_TYPE,
    PostgresOpenHandsConversationLinkStore,
    SQLiteOpenHandsConversationLinkStore,
)
from services.kdo_engineering_task_repository import SQLiteEngineeringTaskRepository
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

SECRET = "oh-cloud-dispatch-secret-0123456789"
BASE_URL = "https://app.all-hands.dev"
REPO_FULL_NAME = "Kanyoza2096/AI-Automation-Platform"
BASE_REVISION = "b" * 40
START_TASK_ID = "11111111-1111-4111-8111-111111111111"
CONVERSATION_ID = "22222222-2222-4222-8222-222222222222"
TENANT = "ws-1"


# ---------------------------------------------------------------------------
# Fixtures and doubles
# ---------------------------------------------------------------------------


class Recorder:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError(f"unexpected request: {request.method} {request.url}")
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    @property
    def methods(self) -> list[str]:
        return [request.method for request in self.requests]

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


class AuditRecorder:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        return kwargs

    @property
    def link_events(self) -> list[dict]:
        return [call for call in self.calls if call["event_type"] == CONVERSATION_LINK_EVENT_TYPE]

    @property
    def rejection_events(self) -> list[dict]:
        return [call for call in self.calls if call["event_type"] == "openhands_dispatch_rejected"]

    @property
    def dispatch_events(self) -> list[dict]:
        return [call for call in self.calls if call["event_type"] == "openhands_task_dispatched"]


def _json(payload, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, json=payload)


def _start_task(**overrides) -> dict:
    payload = {
        "id": START_TASK_ID,
        "status": "READY",
        "app_conversation_id": CONVERSATION_ID,
        "sandbox_id": "sandbox-abc123",
        "agent_server_url": "https://sandbox.example.invalid",
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:00:00Z",
    }
    payload.update(overrides)
    return payload


def _conversation(**overrides) -> dict:
    payload = {
        "id": CONVERSATION_ID,
        "sandbox_id": "sandbox-abc123",
        "selected_repository": REPO_FULL_NAME,
        "selected_branch": "staging",
        "title": "KDO engineering task task-1",
        "execution_status": "running",
        "sandbox_status": "RUNNING",
        "session_api_key": "session-key-that-must-never-be-retained",
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:01:00Z",
    }
    payload.update(overrides)
    return payload


def _plan_review(steps: list[str], **overrides) -> dict:
    normalized = [step.strip() for step in steps]
    digest = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    review = {
        "state": "approved",
        "steps": normalized,
        "digest": digest,
        "approved_digest": digest,
        "reviewed_by": "reviewer@example.com",
        "reviewed_at": "2026-12-25T00:00:00+00:00",
    }
    review.update(overrides)
    return review


def _binding(**overrides) -> dict:
    binding = {
        "provider": "github",
        "repository_id": 123456,
        "repository_full_name": REPO_FULL_NAME,
        "private": True,
        "default_branch": "staging",
        "requested_ref": "staging",
        "commit_sha": BASE_REVISION,
        "bound_by": "operator@example.com",
        "bound_at": "2026-12-25T00:00:00+00:00",
    }
    binding.update(overrides)
    return binding


def _task(**overrides) -> EngineeringTaskContract:
    fields: dict = {
        "task_id": "task-1",
        "tenant_id": TENANT,
        "workspace_id": TENANT,
        "objective": "Correct the README so it matches the code",
        "acceptance_criteria": ("README statements match the code",),
        "idempotency_key": "idem-task-1",
        "status": EngineeringTaskStatus.PLANNED,
        "revision": 4,
        "repository_ref": f"https://github.com/{REPO_FULL_NAME}.git",
        "base_revision": BASE_REVISION,
        "metadata": {"repository_binding": _binding()},
        "evidence": {"plan_review": _plan_review(["Read the README", "Fix statements"])},
    }
    fields.update(overrides)
    return EngineeringTaskContract(**fields)


def _settings(**overrides) -> OpenHandsCloudSettings:
    values = {
        "api_key": SECRET,
        "base_url": BASE_URL,
        "enabled": True,
        "connect_timeout_seconds": 1.0,
        "read_timeout_seconds": 2.0,
    }
    values.update(overrides)
    return OpenHandsCloudSettings(**values)


def _compose(
    *,
    tasks: SQLiteEngineeringTaskRepository | None = None,
    transport=None,
    store=None,
    audit=None,
    settings: OpenHandsCloudSettings | None = None,
) -> tuple[OpenHandsDispatchService, SQLiteEngineeringTaskRepository, AuditRecorder]:
    tasks = tasks or SQLiteEngineeringTaskRepository()
    audit = audit if audit is not None else AuditRecorder()
    store = store if store is not None else SQLiteOpenHandsConversationLinkStore(audit_sink=audit)
    resolved_settings = settings if settings is not None else _settings()
    provider = OpenHandsCloudTaskProvider(
        settings=resolved_settings,
        transport=transport,
        link_store=store,
    )
    service = OpenHandsDispatchService(
        provider=provider,
        tasks_repo=tasks,
        settings=resolved_settings,
        audit_sink=audit,
    )
    return service, tasks, audit


def _dispatch(service: OpenHandsDispatchService, **overrides) -> dict:
    kwargs = {
        "task_id": "task-1",
        "tenant_id": TENANT,
        "workspace_id": TENANT,
        "actor_id": "operator@example.com",
    }
    kwargs.update(overrides)
    return service.dispatch(**kwargs)


# ---------------------------------------------------------------------------
# Composition: disabled means inert
# ---------------------------------------------------------------------------


def test_disabled_composition_returns_none_and_parses_nothing():
    # An invalid timeout would raise if settings were parsed; the flag is off, so
    # the integration must stay completely inert.
    assert (
        build_openhands_dispatch_service_from_environment(
            environ={"KDO_OPENHANDS_CLOUD_CONNECT_TIMEOUT_SECONDS": "not-a-number"}
        )
        is None
    )
    assert build_openhands_dispatch_service_from_environment(environ={}) is None
    assert (
        build_openhands_dispatch_service_from_environment(
            environ={ENABLED_ENV: "false", API_KEY_ENV: SECRET}
        )
        is None
    )


def test_enabled_composition_uses_the_durable_audited_store():
    audit = AuditRecorder()
    service = build_openhands_dispatch_service_from_environment(
        tasks_repo=SQLiteEngineeringTaskRepository(),
        connection_factory=lambda: None,
        audit_sink=audit,
        environ={ENABLED_ENV: "true", API_KEY_ENV: SECRET},
    )

    assert isinstance(service, OpenHandsDispatchService)
    assert service.enabled is True
    assert isinstance(
        service._provider._link_store, PostgresOpenHandsConversationLinkStore
    )
    assert not isinstance(service._provider._link_store, NullConversationLinkStore)


def test_enabled_without_persistence_fails_closed():
    service = build_openhands_dispatch_service_from_environment(
        environ={ENABLED_ENV: "true", API_KEY_ENV: SECRET},
    )
    assert service is not None
    readiness = service.readiness(workspace_id=TENANT)
    assert readiness["status"] == "blocked"
    assert readiness["reason_code"] == "openhands_dispatch_task_persistence_unavailable"
    assert readiness["checked"] is False

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    assert excinfo.value.reason == "openhands_dispatch_task_persistence_unavailable"
    assert excinfo.value.category == "unavailable"


def test_console_host_composition_keeps_dispatch_inert_until_enabled(monkeypatch):
    from services.kdo_engineering_console_provider import (
        create_console_provider_from_environment,
    )

    monkeypatch.setenv("KDO_ENGINEERING_DATABASE_URL", "postgresql://user:pass@127.0.0.1:1/nodb")
    monkeypatch.delenv(ENABLED_ENV, raising=False)
    monkeypatch.delenv(API_KEY_ENV, raising=False)

    disabled = create_console_provider_from_environment()
    assert disabled is not None
    # Disabled: no service, therefore no client, store, or network at boot.
    assert disabled.openhands is None

    monkeypatch.setenv(ENABLED_ENV, "true")
    monkeypatch.setenv(API_KEY_ENV, SECRET)
    enabled = create_console_provider_from_environment()
    service = enabled.openhands
    assert isinstance(service, OpenHandsDispatchService)
    # Enabled: the durable audited store is used, and construction still opened
    # no connection and created no HTTP client.
    assert isinstance(service._provider._link_store, PostgresOpenHandsConversationLinkStore)
    assert service._provider._client is None
    enabled.close()


def test_invalid_configuration_is_reported_without_a_provider():
    service = build_openhands_dispatch_service_from_environment(
        environ={ENABLED_ENV: "true", "KDO_OPENHANDS_CLOUD_READ_TIMEOUT_SECONDS": "0"},
    )
    assert service is not None
    readiness = service.readiness()
    assert readiness["status"] == "not_configured"
    assert readiness["reason_code"] == "openhands_cloud_timeout_configuration_invalid"


def test_enabled_without_a_key_is_not_configured_and_sends_nothing():
    recorder = Recorder()
    service, _tasks, _audit = _compose(
        transport=httpx.MockTransport(recorder), settings=_settings(api_key="")
    )

    readiness = service.readiness(workspace_id=TENANT)
    assert readiness["status"] == "not_configured"
    assert readiness["reason_code"] == "openhands_cloud_api_key_not_configured"
    assert readiness["checked"] is False

    tasks = SQLiteEngineeringTaskRepository()
    tasks.create(_task())
    service._tasks = tasks
    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    assert excinfo.value.reason == "openhands_cloud_api_key_not_configured"
    assert recorder.requests == []


# ---------------------------------------------------------------------------
# Authorized dispatch
# ---------------------------------------------------------------------------


def test_authorized_dispatch_records_the_conversation_and_never_touches_lifecycle():
    recorder = Recorder(_json(_start_task()))
    service, tasks, audit = _compose(transport=httpx.MockTransport(recorder))
    original = tasks.create(_task())

    result = _dispatch(service)

    assert result["task_id"] == "task-1"
    assert result["task_revision"] == 4
    assert result["task_status"] == "planned"
    assert result["repository_full_name"] == REPO_FULL_NAME
    assert result["base_revision"] == BASE_REVISION
    assert result["link"]["start_task_id"] == START_TASK_ID
    assert result["link"]["app_conversation_id"] == CONVERSATION_ID
    assert result["link"]["authoritative"] is False
    assert result["dispatch_authorized"] is False
    assert result["execution_authority_granted"] is False
    assert result["publish_authorized"] is False
    assert result["task_lifecycle_modified"] is False
    assert "not_verified" == result["verification_status"]

    stored = tasks.get("task-1", tenant_id=TENANT, workspace_id=TENANT)
    assert stored == original
    assert stored.fingerprint() == original.fingerprint()

    assert recorder.methods == ["POST"]
    assert recorder.paths == ["/api/v1/app-conversations"]
    body = json.loads(recorder.requests[0].content)
    assert body["selected_repository"] == REPO_FULL_NAME
    assert body["selected_branch"] == "staging"
    # Dispatch is the authorization boundary, so it starts the agent explicitly.
    assert body["initial_message"]["run"] is True
    assert SECRET not in json.dumps(body)

    assert len(audit.link_events) == 1
    assert audit.link_events[0]["payload"]["start_task_id"] == START_TASK_ID


def test_dispatch_can_create_an_idle_conversation_when_asked():
    recorder = Recorder(_json(_start_task()))
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    result = _dispatch(service, autorun=False)

    assert result["agent_loop_started"] is False
    body = json.loads(recorder.requests[0].content)
    assert body["initial_message"]["run"] is False


def test_second_dispatch_is_idempotent_and_does_not_post_again():
    recorder = Recorder(_json(_start_task()))
    service, tasks, audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    first = _dispatch(service)
    second = _dispatch(service)

    assert first["link"] == second["link"]
    assert recorder.methods == ["POST"]
    # The durable write is audited once; both dispatch attempts are audited.
    assert len(audit.link_events) == 1
    assert len(audit.dispatch_events) == 2


def test_dispatch_signature_accepts_no_repository_branch_or_plan_input():
    parameters = set(inspect.signature(OpenHandsDispatchService.dispatch).parameters)
    assert parameters == {"self", "task_id", "tenant_id", "workspace_id", "actor_id", "autorun"}


# ---------------------------------------------------------------------------
# Rejected dispatch
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"evidence": {"plan_review": _plan_review(["a", "b"], state="submitted")}},
        {"evidence": {"plan_review": _plan_review(["a", "b"], approved_digest="c" * 64)}},
        {"evidence": {"plan_review": _plan_review(["a", "b"], reviewed_by="")}},
        {"evidence": {}},
        {"metadata": {}},
        {"metadata": {"repository_binding": _binding(commit_sha="e" * 40)}},
        {"metadata": {"repository_binding": _binding(provider="gitlab")}},
        {"repository_ref": "https://gitlab.com/other/repo.git"},
        {"base_revision": "short"},
        {"status": EngineeringTaskStatus.QUEUED},
        {"status": EngineeringTaskStatus.RUNNING},
        {"status": EngineeringTaskStatus.PROPOSED},
    ],
)
def test_dispatch_is_refused_without_exact_approved_plan_and_binding(overrides):
    recorder = Recorder()
    service, tasks, audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task(**overrides))

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)

    error = excinfo.value
    assert error.category == "conflict"
    assert recorder.requests == []
    assert [event["payload"]["reason"] for event in audit.rejection_events] == [str(error)]


@pytest.mark.parametrize("actor", ["", "   ", "authenticated_user", None, 42])
def test_dispatch_requires_a_trusted_operator_identity(actor):
    recorder = Recorder()
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service, actor_id=actor)
    assert excinfo.value.reason == "openhands_dispatch_operator_identity_required"
    assert excinfo.value.category == "unauthorized"
    assert recorder.requests == []


def test_dispatch_never_reads_or_writes_outside_the_authenticated_workspace():
    recorder = Recorder()
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task(tenant_id="ws-2", workspace_id="ws-2"))

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)  # authenticated workspace ws-1
    assert excinfo.value.reason == "engineering_task_not_found"
    assert excinfo.value.category == "not_found"
    assert recorder.requests == []


def test_unknown_task_is_not_found_and_audits_nothing():
    recorder = Recorder()
    service, _tasks, audit = _compose(transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    assert excinfo.value.reason == "engineering_task_not_found"
    assert recorder.requests == []
    assert audit.calls == []


@pytest.mark.parametrize(
    "response, expected_reason",
    [
        (_json({"error": "bad"}, 403), "openhands_cloud_authentication_failed"),
        (_json({"error": "boom"}, 500), "openhands_cloud_provider_unavailable"),
        (_json({"error": "slow"}, 429), "openhands_cloud_rate_limited"),
    ],
)
def test_provider_failures_map_to_unavailable_and_audit_the_attempt(response, expected_reason):
    recorder = Recorder(response)
    service, tasks, audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    error = excinfo.value
    assert error.reason == expected_reason
    assert error.category == "unavailable"
    assert [event["payload"]["reason"] for event in audit.rejection_events] == [expected_reason]
    # No conversation was recorded and the client is not retained.
    assert service._provider._client is None


def test_ambiguous_post_requires_reconciliation_without_a_pending_link():
    # A 5xx on a POST may have created the conversation, so it must be
    # reconciled rather than replayed.
    recorder = Recorder(_json({"error": "boom"}, 503))
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    error = excinfo.value
    assert error.reason == "openhands_cloud_provider_unavailable"
    assert error.ambiguous is True
    assert error.reconciliation_required is True
    assert error.pending_link is None


def test_persistence_failure_after_a_real_post_exposes_the_pending_link():
    recorder = Recorder(_json(_start_task()), _json(_start_task()))
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    # First dispatch records the link; drop the row so the replay must POST again
    # and then fail while persisting the created conversation.
    _dispatch(service)
    service._provider._link_store._db.execute(
        "DELETE FROM kdo_engineering_openhands_conversations"
    )

    class FailingStore(SQLiteOpenHandsConversationLinkStore):
        def put(self, link):
            raise RuntimeError("database unavailable")

    service._provider._link_store = FailingStore()

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    error = excinfo.value
    assert error.reason == "openhands_conversation_link_persistence_failed"
    assert error.ambiguous is True
    assert error.reconciliation_required is True
    assert error.pending_link is not None
    assert error.pending_link.start_task_id == START_TASK_ID
    assert recorder.methods == ["POST", "POST"]


def test_audit_failure_is_reconciled_by_an_idempotent_replay():
    class SwitchableAudit(AuditRecorder):
        broken = True

        def __call__(self, **kwargs):
            if self.broken:
                raise RuntimeError("audit chain unavailable")
            return super().__call__(**kwargs)

    audit = SwitchableAudit()
    recorder = Recorder(_json(_start_task()))
    store = SQLiteOpenHandsConversationLinkStore(audit_sink=audit)
    service, tasks, _ = _compose(
        transport=httpx.MockTransport(recorder), store=store, audit=audit
    )
    tasks.create(_task())

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    assert excinfo.value.reason == "openhands_conversation_link_audit_failed"
    assert excinfo.value.reconciliation_required is True
    assert excinfo.value.pending_link is not None

    audit.broken = False
    reconciled = _dispatch(service)
    # A replay records the dispatch attempt and never posts a second time; it does
    # not create a second conversation or a second link row.
    assert reconciled["link"]["start_task_id"] == START_TASK_ID
    assert recorder.methods == ["POST"]
    assert len(audit.link_events) == 0
    assert len(audit.dispatch_events) == 1


def test_plan_change_after_dispatch_is_a_conflict_not_a_second_conversation():
    recorder = Recorder(_json(_start_task()))
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())
    _dispatch(service)

    changed = tasks.update_evidence(
        "task-1",
        tenant_id=TENANT,
        workspace_id=TENANT,
        expected_revision=4,
        evidence={"plan_review": _plan_review(["Read the README", "Rewrite it"])},
    )
    assert changed.revision == 5

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    assert excinfo.value.reason == "openhands_conversation_link_stale"
    assert excinfo.value.category == "conflict"
    assert recorder.methods == ["POST"]


# ---------------------------------------------------------------------------
# Readiness and status
# ---------------------------------------------------------------------------


def test_readiness_probe_is_read_only_and_reports_ready():
    recorder = Recorder(_json({"items": [], "next_page_id": None}))
    service, _tasks, _audit = _compose(transport=httpx.MockTransport(recorder))

    readiness = service.readiness(workspace_id=TENANT)

    assert readiness["status"] == "ready"
    assert readiness["ready"] is True
    assert readiness["checked"] is True
    assert readiness["mutating"] is False
    assert readiness["dispatch_available"] is True
    assert readiness["api_key_configured"] is True
    assert SECRET not in json.dumps(readiness)
    assert recorder.methods == ["GET"]
    assert recorder.paths == ["/api/v1/app-conversations/search"]


def test_readiness_reports_disabled_settings_without_network():
    recorder = Recorder()
    service, _tasks, _audit = _compose(
        transport=httpx.MockTransport(recorder), settings=_settings(enabled=False)
    )
    readiness = service.readiness(workspace_id=TENANT)
    assert readiness["status"] == "disabled"
    assert readiness["checked"] is False
    assert readiness["dispatch_available"] is False
    assert recorder.requests == []


def test_readiness_reports_unauthorized_and_unavailable():
    for response, status in (
        (_json({"error": "bad"}, 401), "unauthorized"),
        (_json({"error": "boom"}, 500), "unavailable"),
    ):
        service, _tasks, _audit = _compose(
            transport=httpx.MockTransport(Recorder(response))
        )
        readiness = service.readiness(workspace_id=TENANT)
        assert readiness["status"] == status
        assert readiness["dispatch_available"] is False
        assert readiness["mutating"] is False


def test_status_reports_provider_state_without_completing_the_task():
    recorder = Recorder(
        _json([_start_task()]),
        _json([_conversation(execution_status="finished")]),
    )
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    original = tasks.create(_task())
    # Record the association first, then read provider state through the service.
    service._provider._link_store.put(_link_for(original))

    status = service.status(task_id="task-1", tenant_id=TENANT, workspace_id=TENANT)

    assert status["provider_state"]["execution_status"] == "finished"
    assert status["provider_state"]["start_task_ready"] is True
    assert status["provider_state"]["agent_server_contacted"] is False
    assert status["authoritative"] is False
    assert status["task_lifecycle_modified"] is False
    assert status["provider_completion_is_not_kdo_completion"] is True
    assert status["task_status"] == "planned"
    stored = tasks.get("task-1", tenant_id=TENANT, workspace_id=TENANT)
    assert stored == original


def test_status_before_dispatch_is_not_found():
    recorder = Recorder()
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    with pytest.raises(OpenHandsDispatchError) as excinfo:
        service.status(task_id="task-1", tenant_id=TENANT, workspace_id=TENANT)
    assert excinfo.value.reason == "openhands_conversation_link_not_found"
    assert excinfo.value.category == "not_found"
    assert recorder.requests == []


def _link_for(task: EngineeringTaskContract):
    from services.kdo_engineering_openhands_cloud import OpenHandsConversationLink

    digest = hashlib.sha256(
        json.dumps(
            list(task.evidence["plan_review"]["steps"]),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    return OpenHandsConversationLink(
        tenant_id=task.tenant_id,
        workspace_id=task.workspace_id,
        task_id=task.task_id,
        task_revision=task.revision,
        plan_digest=digest,
        repository_full_name=REPO_FULL_NAME,
        base_revision=BASE_REVISION,
        start_task_id=START_TASK_ID,
        app_conversation_id=CONVERSATION_ID,
        sandbox_id="sandbox-abc123",
        agent_server_url=None,
        start_task_status="READY",
        correlation_id="correlation-1",
        created_at="2026-12-25T10:00:00+00:00",
    )


# ---------------------------------------------------------------------------
# Client lifetime
# ---------------------------------------------------------------------------


def test_client_is_closed_after_each_operation_and_close_is_idempotent():
    recorder = Recorder(_json(_start_task()))
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())

    _dispatch(service)
    assert service._provider._client is None

    service.close()
    service.close()
    with pytest.raises(OpenHandsDispatchError) as excinfo:
        _dispatch(service)
    assert excinfo.value.reason == "openhands_dispatch_service_closed"


def test_close_is_safe_when_the_provider_never_built_a_client():
    service, _tasks, _audit = _compose(transport=httpx.MockTransport(Recorder()))
    service.close()
    assert service._provider._client is None


def test_concurrent_dispatch_of_one_task_posts_once():
    recorder = Recorder(_json(_start_task()))
    service, tasks, _audit = _compose(transport=httpx.MockTransport(recorder))
    tasks.create(_task())
    results: list[dict] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def run() -> None:
        try:
            barrier.wait(timeout=10)
            results.append(_dispatch(service))
        except Exception as exc:  # pragma: no cover - only on a real defect
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(results) == 4
    assert recorder.methods == ["POST"]
    assert {result["link"]["start_task_id"] for result in results} == {START_TASK_ID}
