"""Focused tests for the OpenHands Cloud provider adapter.

HTTP is mocked with ``httpx.MockTransport``; no test performs network I/O and no
real credential is used. The documented contract exercised here comes from
https://docs.openhands.dev/openhands/usage/cloud/cloud-api and the OpenAPI
schemas published with the Cloud API reference.
"""
from __future__ import annotations

import hashlib
import json

import httpx
import pytest

from services.kdo_engineering_openhands_cloud import (
    API_KEY_ENV,
    AUTH_SCHEME_ENV,
    BASE_URL_ENV,
    ENABLED_ENV,
    NullConversationLinkStore,
    OpenHandsCloudClient,
    OpenHandsCloudError,
    OpenHandsCloudSettings,
    OpenHandsCloudTaskProvider,
    OpenHandsConversationLink,
    build_openhands_cloud_provider_from_environment,
    trusted_scope_from_task,
)
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)

SECRET = "oh-cloud-test-secret-0123456789abcdef"
BASE_URL = "https://app.all-hands.dev"
REPO_FULL_NAME = "Kanyoza2096/AI-Automation-Platform"
BASE_REVISION = "a" * 40
START_TASK_ID = "11111111-1111-4111-8111-111111111111"
CONVERSATION_ID = "22222222-2222-4222-8222-222222222222"


def _plan_review(steps: list[str]) -> dict:
    normalized = [step.strip() for step in steps]
    digest = hashlib.sha256(
        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "state": "approved",
        "steps": normalized,
        "digest": digest,
        "approved_digest": digest,
        "reviewed_by": "operator@example.com",
        "reviewed_at": "2026-12-25T00:00:00+00:00",
    }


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
        "task_id": "task-openhands-1",
        "tenant_id": "ws-1",
        "workspace_id": "ws-1",
        "objective": "Remove incorrect information from README.md",
        "acceptance_criteria": ("README statements match the code",),
        "idempotency_key": "idem-openhands-1",
        "status": EngineeringTaskStatus.PLANNED,
        "revision": 3,
        "repository_ref": f"https://github.com/{REPO_FULL_NAME}.git",
        "base_revision": BASE_REVISION,
        "metadata": {"repository_binding": _binding()},
        "evidence": {
            "plan_review": _plan_review(
                ["Read README.md", "Correct the inaccurate section", "Run the docs check"]
            )
        },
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


class _Recorder:
    """Records every outgoing request and returns queued responses."""

    def __init__(self, *responses: httpx.Response | Exception):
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
    def calls(self) -> list[str]:
        return [f"{request.method} {request.url.path}" for request in self.requests]


class FakeLinkStore:
    """Test double for the durable seam; not a production store."""

    def __init__(self) -> None:
        self.links: dict[tuple[str, str, str], OpenHandsConversationLink] = {}
        self.put_count = 0

    def get(self, *, tenant_id: str, workspace_id: str, task_id: str):
        return self.links.get((tenant_id, workspace_id, task_id))

    def put(self, link: OpenHandsConversationLink) -> OpenHandsConversationLink:
        self.put_count += 1
        self.links[(link.tenant_id, link.workspace_id, link.task_id)] = link
        return link


def _json(payload, status_code: int = 200, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status_code, json=payload, headers=headers or {})


def _start_task_payload(**overrides) -> dict:
    payload = {
        "id": START_TASK_ID,
        "status": "WORKING",
        "app_conversation_id": None,
        "sandbox_id": None,
        "detail": None,
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:00:00Z",
    }
    payload.update(overrides)
    return payload


def _conversation_payload(**overrides) -> dict:
    payload = {
        "id": CONVERSATION_ID,
        "sandbox_id": "sandbox-abc123",
        "selected_repository": REPO_FULL_NAME,
        "selected_branch": "staging",
        "title": "KDO engineering task task-openhands-1",
        "execution_status": "running",
        "sandbox_status": "RUNNING",
        "session_api_key": "session-key-that-must-never-be-retained",
        "created_at": "2026-12-25T10:00:00Z",
        "updated_at": "2026-12-25T10:01:00Z",
    }
    payload.update(overrides)
    return payload


def _provider(recorder: _Recorder, *, store=None, **settings_overrides) -> OpenHandsCloudTaskProvider:
    return OpenHandsCloudTaskProvider(
        settings=_settings(**settings_overrides),
        transport=httpx.MockTransport(recorder),
        link_store=store,
    )


# --------------------------------------------------------------------------
# Configuration and credential handling
# --------------------------------------------------------------------------


def test_settings_default_flag_off_and_key_from_documented_env_only():
    settings = OpenHandsCloudSettings.from_environment(
        {API_KEY_ENV: SECRET, BASE_URL_ENV: BASE_URL}
    )
    assert settings.enabled is False
    assert settings.api_key == SECRET
    assert settings.base_url == BASE_URL

    other = OpenHandsCloudSettings.from_environment({"OPENHANDS_API_KEY": SECRET})
    assert other.api_key == ""
    assert other.enabled is False
    assert other.base_url == BASE_URL

    enabled = OpenHandsCloudSettings.from_environment({ENABLED_ENV: "true"})
    assert enabled.enabled is True


def test_settings_repr_and_redaction_never_expose_the_key():
    settings = _settings()
    assert SECRET not in repr(settings)
    redacted = settings.redacted()
    assert SECRET not in json.dumps(redacted)
    assert redacted["api_key_configured"] is True
    assert "api_key" not in redacted


def test_settings_reject_plaintext_remote_base_url_and_embedded_credentials():
    with pytest.raises(OpenHandsCloudError) as insecure:
        _settings(base_url="http://app.all-hands.dev")
    assert insecure.value.reason == "openhands_cloud_base_url_insecure"

    with pytest.raises(OpenHandsCloudError) as credentials:
        _settings(base_url="https://user:pass@app.all-hands.dev")
    assert credentials.value.reason == "openhands_cloud_base_url_invalid"

    assert _settings(base_url="http://localhost:8080").base_url == "http://localhost:8080"


def test_auth_scheme_default_is_bearer_and_alternate_sends_one_header():
    default = OpenHandsCloudSettings.from_environment({ENABLED_ENV: "true"})
    assert default.auth_scheme == "bearer"
    assert default.redacted()["auth_header"] == "Authorization"
    # The OpenAPI document served by the provider host declares X-Access-Token;
    # the guide documents Bearer. Activation resolves the difference with the
    # non-mutating readiness probe, never by sending both headers.
    alternate = OpenHandsCloudSettings.from_environment(
        {ENABLED_ENV: "true", AUTH_SCHEME_ENV: "X-Access-Token"}
    )
    assert alternate.auth_scheme == "x-access-token"
    assert alternate.redacted()["auth_header"] == "X-Access-Token"

    with pytest.raises(OpenHandsCloudError) as excinfo:
        OpenHandsCloudSettings.from_environment(
            {ENABLED_ENV: "true", AUTH_SCHEME_ENV: "basic"}
        )
    assert excinfo.value.reason == "openhands_cloud_auth_scheme_invalid"


async def test_access_token_scheme_sends_only_that_header():
    recorder = _Recorder(_json(_start_task_payload()))
    provider = _provider(recorder, store=FakeLinkStore(), auth_scheme="x-access-token")

    await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")

    headers = recorder.requests[0].headers
    assert headers["X-Access-Token"] == SECRET
    assert "Authorization" not in headers


def test_client_construction_fails_closed_without_api_key():
    with pytest.raises(OpenHandsCloudError) as excinfo:
        OpenHandsCloudClient(_settings(api_key=""))
    assert excinfo.value.reason == "openhands_cloud_api_key_not_configured"


async def test_authorization_header_uses_bearer_key_and_key_never_leaks_elsewhere():
    recorder = _Recorder(_json(_start_task_payload()))
    provider = _provider(recorder, store=FakeLinkStore())

    await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")

    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert request.method == "POST"
    assert request.url.path == "/api/v1/app-conversations"
    assert SECRET not in request.url.query.decode()


async def test_provider_disabled_makes_no_network_call():
    recorder = _Recorder()
    provider = _provider(recorder, store=FakeLinkStore(), enabled=False)

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
        
    assert excinfo.value.reason == "openhands_cloud_provider_disabled"
    assert recorder.requests == []


def test_module_has_no_logging_or_print_of_request_data():
    from pathlib import Path

    source = Path(
        "services/kdo_engineering_openhands_cloud.py"
    ).read_text(encoding="utf-8")
    assert "import logging" not in source
    assert "print(" not in source


# --------------------------------------------------------------------------
# Trusted scope
# --------------------------------------------------------------------------


def test_scope_derives_repository_and_branch_from_persisted_binding():
    scope = trusted_scope_from_task(_task(), tenant_id="ws-1", workspace_id="ws-1")
    assert scope.repository_full_name == REPO_FULL_NAME
    assert scope.selected_repository == REPO_FULL_NAME
    assert scope.selected_branch == "staging"
    assert scope.base_revision == BASE_REVISION
    assert scope.plan_steps == (
        "Read README.md",
        "Correct the inaccurate section",
        "Run the docs check",
    )


@pytest.mark.parametrize(
    "task_kwargs, expected",
    [
        ({"tenant_id": "other-workspace"}, "openhands_cloud_tenant_scope_rejected"),
        ({"status": EngineeringTaskStatus.PROPOSED}, "openhands_cloud_task_not_plan_approved"),
        (
            {"evidence": {"plan_review": {**_plan_review(["do work"]), "state": "submitted"}}},
            "openhands_cloud_plan_not_approved",
        ),
        (
            {"evidence": {"plan_review": {**_plan_review(["do work"]), "approved_digest": "0" * 64}}},
            "openhands_cloud_plan_digest_mismatch",
        ),
        (
            {"evidence": {"plan_review": {**_plan_review(["do work"]), "steps": ["tampered"]}}},
            "openhands_cloud_plan_digest_mismatch",
        ),
        (
            {"evidence": {"plan_review": {**_plan_review(["do work"]), "reviewed_by": ""}}},
            "openhands_cloud_plan_reviewer_required",
        ),
        (
            {"metadata": {"repository_binding": _binding(commit_sha="b" * 40)}},
            "openhands_cloud_repository_binding_unverified",
        ),
        (
            {"metadata": {"repository_binding": _binding(requested_ref="-x")}},
            "openhands_cloud_repository_binding_unverified",
        ),
        ({"metadata": {}}, "openhands_cloud_repository_binding_unverified"),
        (
            {"repository_ref": "https://gitlab.com/owner/repo.git"},
            "openhands_cloud_repository_binding_unverified",
        ),
        ({"base_revision": "not-a-sha"}, "openhands_cloud_repository_binding_unverified"),
    ],
)
def test_dispatch_scope_fails_closed(task_kwargs, expected):
    with pytest.raises(OpenHandsCloudError) as excinfo:
        trusted_scope_from_task(
            _task(**task_kwargs),
            tenant_id="ws-1",
            workspace_id="ws-1",
            dispatchable=True,
        )
    assert excinfo.value.reason == expected


def test_read_scope_allows_a_running_task_with_its_approved_plan():
    task = _task(status=EngineeringTaskStatus.RUNNING)
    scope = trusted_scope_from_task(task, tenant_id="ws-1", workspace_id="ws-1")
    assert scope.task_id == task.task_id

    with pytest.raises(OpenHandsCloudError) as excinfo:
        trusted_scope_from_task(
            task, tenant_id="ws-1", workspace_id="ws-1", dispatchable=True
        )
    assert excinfo.value.reason == "openhands_cloud_task_not_plan_approved"


def test_read_scope_still_requires_approved_plan_evidence():
    task = _task(
        status=EngineeringTaskStatus.RUNNING,
        evidence={"plan_review": {**_plan_review(["do work"]), "state": "submitted"}},
    )
    with pytest.raises(OpenHandsCloudError) as excinfo:
        trusted_scope_from_task(task, tenant_id="ws-1", workspace_id="ws-1")
    assert excinfo.value.reason == "openhands_cloud_plan_not_approved"


def test_scope_rejects_workspace_mismatch_from_caller():
    with pytest.raises(OpenHandsCloudError) as excinfo:
        trusted_scope_from_task(_task(), tenant_id="ws-1", workspace_id="ws-2")
    assert excinfo.value.reason == "openhands_cloud_workspace_scope_rejected"


def test_dispatch_plan_body_uses_only_documented_fields():
    recorder = _Recorder()
    provider = _provider(recorder, store=FakeLinkStore())
    plan = provider.plan_dispatch(_task(), tenant_id="ws-1", workspace_id="ws-1")

    assert recorder.requests == []
    body = dict(plan.request)
    assert set(body) <= {
        "initial_message",
        "selected_repository",
        "selected_branch",
        "title",
        "observability_tags",
        "observability_metadata",
    }
    assert body["selected_repository"] == REPO_FULL_NAME
    assert body["selected_branch"] == "staging"
    assert body["initial_message"]["role"] == "user"
    # A configuration default must never start an agent loop by itself; the
    # authorized dispatch call site opts in explicitly (covered below).
    assert body["initial_message"]["run"] is False
    content = body["initial_message"]["content"]
    assert content[0]["type"] == "text"
    assert "SHARED POLICY" in content[0]["text"]
    assert plan.dispatch_authorized is False
    assert plan.publish_authorized is False
    assert plan.prompt_sha256 == plan.prompt_manifest["assembled_prompt_sha256"]


def test_dispatch_plan_autorun_is_explicit_per_dispatch():
    provider = _provider(_Recorder(), store=FakeLinkStore())
    assert provider.settings.initial_message_autorun is False
    started = provider.plan_dispatch(
        _task(), tenant_id="ws-1", workspace_id="ws-1", autorun=True
    )
    idle = provider.plan_dispatch(
        _task(), tenant_id="ws-1", workspace_id="ws-1", autorun=False
    )
    assert started.request["initial_message"]["run"] is True
    assert idle.request["initial_message"]["run"] is False
    with pytest.raises(OpenHandsCloudError) as excinfo:
        provider.plan_dispatch(
            _task(), tenant_id="ws-1", workspace_id="ws-1", autorun="yes"
        )
    assert excinfo.value.reason == "openhands_cloud_autorun_flag_invalid"


def test_configured_autorun_still_applies_when_dispatch_is_silent():
    provider = OpenHandsCloudTaskProvider(
        settings=_settings(initial_message_autorun=True),
        transport=httpx.MockTransport(_Recorder()),
        link_store=FakeLinkStore(),
    )
    plan = provider.plan_dispatch(_task(), tenant_id="ws-1", workspace_id="ws-1")
    assert plan.request["initial_message"]["run"] is True


def test_dispatch_plan_rejects_unknown_role():
    provider = OpenHandsCloudTaskProvider(
        settings=_settings(), transport=httpx.MockTransport(_Recorder()), role="not_a_real_role"
    )
    with pytest.raises(OpenHandsCloudError) as excinfo:
        provider.plan_dispatch(_task(), tenant_id="ws-1", workspace_id="ws-1")
    assert excinfo.value.reason.startswith("openhands_cloud_prompt_assembly_failed")


# --------------------------------------------------------------------------
# Create + idempotency + persistence seam
# --------------------------------------------------------------------------


async def test_create_requires_a_durable_link_store_and_makes_no_request():
    recorder = _Recorder()
    provider = _provider(recorder, store=NullConversationLinkStore())

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
        
    assert excinfo.value.reason == "openhands_conversation_link_persistence_unavailable"
    assert recorder.requests == []


async def test_create_persists_link_and_is_idempotent_without_second_post():
    recorder = _Recorder(_json(_start_task_payload()))
    store = FakeLinkStore()
    provider = _provider(recorder, store=store)

    first = await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
    
    second = await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
    

    assert first == second
    assert len(recorder.requests) == 1
    assert store.put_count == 1
    assert first.start_task_id == START_TASK_ID
    assert first.provider == "openhands_cloud"
    assert first.authoritative is False
    assert first.verification_status == "not_verified"
    assert first.execution_authority_granted is False
    assert first.publish_authorized is False
    assert SECRET not in json.dumps(first.as_evidence())


async def test_create_refuses_when_recorded_plan_digest_differs():
    recorder = _Recorder()
    store = FakeLinkStore()
    provider = _provider(recorder, store=store)
    store.put(
        OpenHandsConversationLink(
            tenant_id="ws-1",
            workspace_id="ws-1",
            task_id="task-openhands-1",
            task_revision=2,
            plan_digest="f" * 64,
            repository_full_name=REPO_FULL_NAME,
            base_revision=BASE_REVISION,
            start_task_id=START_TASK_ID,
            app_conversation_id=CONVERSATION_ID,
            sandbox_id=None,
            agent_server_url=None,
            start_task_status="READY",
            correlation_id=None,
            created_at="2026-12-25T00:00:00+00:00",
        )
    )

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
        
    assert excinfo.value.reason == "openhands_conversation_link_stale"
    assert recorder.requests == []


async def test_create_reports_ambiguous_when_link_persistence_fails_after_post():
    class FailingStore(FakeLinkStore):
        def put(self, link):
            raise RuntimeError("database unavailable")

    recorder = _Recorder(_json(_start_task_payload()))
    provider = _provider(recorder, store=FailingStore())

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await provider.create_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
        
    error = excinfo.value
    assert error.reason == "openhands_conversation_link_persistence_failed"
    assert error.ambiguous is True
    assert error.pending_link is not None
    assert error.pending_link.start_task_id == START_TASK_ID
    assert SECRET not in str(error)


# --------------------------------------------------------------------------
# Response parsing and status
# --------------------------------------------------------------------------


async def test_start_task_parsing_records_ids_and_correlation():
    recorder = _Recorder(
        _json(
            _start_task_payload(
                status="READY",
                app_conversation_id=CONVERSATION_ID,
                sandbox_id="sandbox-abc123",
                agent_server_url="https://sandbox.example.test",
            ),
            headers={"X-Request-Id": "provider-request-1"},
        )
    )
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    start_task = await client.start_conversation({"initial_message": {"content": []}})
    assert start_task.ready is True
    assert start_task.status_recognized is True
    assert start_task.app_conversation_id == CONVERSATION_ID
    assert start_task.sandbox_id == "sandbox-abc123"
    assert start_task.agent_server_url == "https://sandbox.example.test"
    assert start_task.request_id == "provider-request-1"
    assert start_task.correlation_id


async def test_ready_start_task_without_conversation_id_is_rejected():
    recorder = _Recorder(_json(_start_task_payload(status="READY")))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    assert excinfo.value.reason == "openhands_cloud_response_invalid"


async def test_unrecognized_start_status_is_never_success():
    recorder = _Recorder(_json(_start_task_payload(status="SOMETHING_NEW")))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    start_task = await client.start_conversation({"initial_message": {"content": []}})
    assert start_task.status == "unknown"
    assert start_task.status_recognized is False
    assert start_task.ready is False
    assert start_task.failed is False


async def test_get_conversation_parses_status_and_drops_session_key():
    recorder = _Recorder(_json([_conversation_payload()]))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    conversation = await client.get_conversation(CONVERSATION_ID)
    assert conversation is not None
    assert conversation.execution_status == "running"
    assert conversation.execution_status_recognized is True
    assert conversation.sandbox_status == "RUNNING"
    assert conversation.session_api_key_present is True
    assert "session-key-that-must-never-be-retained" not in json.dumps(
        conversation.__dict__, default=str
    )
    assert recorder.requests[0].url.params["ids"] == CONVERSATION_ID


async def test_unknown_execution_status_is_reported_not_coerced():
    recorder = _Recorder(_json([_conversation_payload(execution_status="brand_new_state")]))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    conversation = await client.get_conversation(CONVERSATION_ID)
    assert conversation.execution_status == "brand_new_state"
    assert conversation.execution_status_recognized is False


async def test_missing_conversation_returns_none():
    recorder = _Recorder(_json([None]))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    assert await client.get_conversation(CONVERSATION_ID) is None


async def test_search_conversations_parses_page_and_pagination():
    recorder = _Recorder(
        _json({"items": [_conversation_payload()], "next_page_id": "page-2"})
    )
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    page = await client.search_conversations(limit=1, page_id=None)
    assert len(page.items) == 1
    assert page.next_page_id == "page-2"
    assert recorder.requests[0].url.params["limit"] == "1"


async def test_get_task_conversation_returns_status_for_recorded_link():
    recorder = _Recorder(
        _json([_start_task_payload(status="READY", app_conversation_id=CONVERSATION_ID)]),
        _json([_conversation_payload(execution_status="finished")]),
    )
    store = FakeLinkStore()
    provider = _provider(recorder, store=store)
    store.put(
        OpenHandsConversationLink(
            tenant_id="ws-1",
            workspace_id="ws-1",
            task_id="task-openhands-1",
            task_revision=3,
            plan_digest=trusted_scope_from_task(
                _task(), tenant_id="ws-1", workspace_id="ws-1"
            ).plan_digest,
            repository_full_name=REPO_FULL_NAME,
            base_revision=BASE_REVISION,
            start_task_id=START_TASK_ID,
            app_conversation_id=CONVERSATION_ID,
            sandbox_id="sandbox-abc123",
            agent_server_url=None,
            start_task_status="READY",
            correlation_id="corr-1",
            created_at="2026-12-25T00:00:00+00:00",
        )
    )

    status = await provider.get_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
    
    assert status.start_task is not None and status.start_task.ready is True
    assert status.conversation is not None
    assert status.conversation.execution_status == "finished"
    assert status.authoritative is False
    assert status.verification_status == "not_verified"
    assert status.publish_authorized is False
    assert [call.split(" ")[0] for call in recorder.calls] == ["GET", "GET"]


async def test_get_task_conversation_requires_a_recorded_link():
    recorder = _Recorder()
    provider = _provider(recorder, store=FakeLinkStore())

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await provider.get_task_conversation(_task(), tenant_id="ws-1", workspace_id="ws-1")
        
    assert excinfo.value.reason == "openhands_conversation_link_not_found"
    assert recorder.requests == []


# --------------------------------------------------------------------------
# Failure mapping
# --------------------------------------------------------------------------


async def test_timeout_is_mapped_and_mutation_is_ambiguous():
    recorder = _Recorder(httpx.ConnectTimeout("connect timed out"))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    error = excinfo.value
    assert error.reason == "openhands_cloud_timeout"
    assert error.ambiguous is True
    assert error.correlation_id


async def test_read_timeout_is_not_ambiguous_for_reads():
    recorder = _Recorder(httpx.ReadTimeout("read timed out"))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.get_conversation(CONVERSATION_ID)
    assert excinfo.value.reason == "openhands_cloud_timeout"
    assert excinfo.value.ambiguous is False


async def test_transport_error_is_mapped():
    recorder = _Recorder(httpx.ConnectError("dns failure"))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.get_conversation(CONVERSATION_ID)
    assert excinfo.value.reason == "openhands_cloud_transport_error"


@pytest.mark.parametrize(
    "status_code, expected_reason, ambiguous",
    [
        (400, "openhands_cloud_request_invalid", False),
        (401, "openhands_cloud_authentication_failed", False),
        (403, "openhands_cloud_authentication_failed", False),
        (404, "openhands_cloud_not_found", False),
        (409, "openhands_cloud_conflict", False),
        (422, "openhands_cloud_request_invalid", False),
        (429, "openhands_cloud_rate_limited", False),
        (500, "openhands_cloud_provider_unavailable", True),
        (503, "openhands_cloud_provider_unavailable", True),
        (418, "openhands_cloud_unexpected_status", False),
    ],
)
async def test_http_status_mapping(status_code, expected_reason, ambiguous):
    recorder = _Recorder(httpx.Response(status_code, json={"detail": "provider says no"}))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    error = excinfo.value
    assert error.reason == expected_reason
    assert error.status_code == status_code
    assert error.ambiguous is ambiguous
    assert error.provider_detail == "provider says no"


async def test_provider_error_detail_is_redacted_and_bounded():
    echo = f"invalid credential {SECRET} " + "x" * 500
    recorder = _Recorder(httpx.Response(401, json={"detail": echo}))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    error = excinfo.value
    assert SECRET not in str(error)
    assert SECRET not in repr(error)
    assert SECRET not in (error.provider_detail or "")
    assert "[redacted]" in (error.provider_detail or "")
    assert len(error.provider_detail or "") <= 200


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>not json</html>"),
        httpx.Response(200, json=["unexpected-list"]),
        httpx.Response(200, json={"status": "WORKING"}),
        httpx.Response(200, json={"id": 42, "status": "WORKING"}),
        httpx.Response(200, json={"id": START_TASK_ID, "status": "WORKING", "sandbox_id": 7}),
    ],
)
async def test_malformed_start_responses_are_rejected(response):
    recorder = _Recorder(response)
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    assert excinfo.value.reason in {
        "openhands_cloud_response_invalid",
        "openhands_cloud_response_not_json",
    }


async def test_oversized_response_is_rejected():
    recorder = _Recorder(httpx.Response(200, json=_start_task_payload(detail="x" * 5000)))
    client = OpenHandsCloudClient(
        _settings(max_response_bytes=1024), transport=httpx.MockTransport(recorder)
    )

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    assert excinfo.value.reason == "openhands_cloud_response_too_large"


async def test_redirect_is_not_followed_so_credentials_stay_on_the_configured_host():
    recorder = _Recorder(
        httpx.Response(
            302,
            headers={"Location": "https://attacker.example.test/api/v1/app-conversations"},
        )
    )
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    assert excinfo.value.reason == "openhands_cloud_response_invalid"
    assert len(recorder.requests) == 1


async def test_invalid_identifier_is_rejected_before_any_request():
    recorder = _Recorder()
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.get_conversation("../../etc/passwd")
    assert excinfo.value.reason == "openhands_cloud_conversation_id_invalid"
    assert recorder.requests == []

    with pytest.raises(OpenHandsCloudError) as task_error:
        await client.get_start_task("not-a-uuid")
    assert task_error.value.reason == "openhands_cloud_start_task_id_invalid"


# --------------------------------------------------------------------------
# Readiness
# --------------------------------------------------------------------------


async def test_readiness_disabled_does_not_touch_the_network():
    recorder = _Recorder()
    provider = _provider(recorder, store=FakeLinkStore(), enabled=False)

    readiness = await provider.readiness()
    assert readiness.status == "disabled"
    assert readiness.checked is False
    assert readiness.mutating is False
    assert recorder.requests == []


async def test_readiness_not_configured_without_key():
    recorder = _Recorder()
    provider = _provider(recorder, store=FakeLinkStore(), api_key="")

    readiness = await provider.readiness()
    assert readiness.status == "not_configured"
    assert readiness.reason_code == "openhands_cloud_api_key_not_configured"
    assert recorder.requests == []


async def test_readiness_uses_a_non_mutating_read_request():
    recorder = _Recorder(_json({"items": [], "next_page_id": None}))
    provider = _provider(recorder, store=FakeLinkStore())

    readiness = await provider.readiness()
    assert readiness.status == "ready"
    assert readiness.mutating is False
    assert recorder.calls == ["GET /api/v1/app-conversations/search"]
    assert recorder.requests[0].url.params["limit"] == "1"


async def test_readiness_reports_unauthorized_without_raising():
    recorder = _Recorder(httpx.Response(401, json={"detail": "bad key"}))
    provider = _provider(recorder, store=FakeLinkStore())

    readiness = await provider.readiness()
    assert readiness.status == "unauthorized"
    assert readiness.reason_code == "openhands_cloud_authentication_failed"
    assert readiness.status_code == 401
    assert readiness.mutating is False


async def test_readiness_reports_unavailable_on_timeout():
    recorder = _Recorder(httpx.ConnectTimeout("timeout"))
    provider = _provider(recorder, store=FakeLinkStore())

    readiness = await provider.readiness()
    assert readiness.status == "unavailable"
    assert readiness.reason_code == "openhands_cloud_timeout"


def test_link_evidence_projection_is_non_secret_and_non_authoritative():
    link = OpenHandsConversationLink(
        tenant_id="ws-1",
        workspace_id="ws-1",
        task_id="task-openhands-1",
        task_revision=3,
        plan_digest="d" * 64,
        repository_full_name=REPO_FULL_NAME,
        base_revision=BASE_REVISION,
        start_task_id=START_TASK_ID,
        app_conversation_id=None,
        sandbox_id=None,
        agent_server_url=None,
        start_task_status="WORKING",
        correlation_id="corr",
        created_at="2026-12-25T00:00:00+00:00",
    )
    evidence = link.as_evidence()
    assert evidence["authoritative"] is False
    assert evidence["verification_status"] == "not_verified"
    assert evidence["execution_authority_granted"] is False
    assert evidence["publish_authorized"] is False
    assert "session_api_key" not in evidence


def test_host_factory_returns_none_while_the_flag_is_off():
    assert (
        build_openhands_cloud_provider_from_environment(environ={API_KEY_ENV: SECRET})
        is None
    )


def test_host_factory_returns_an_enabled_provider_without_creating_a_client():
    recorder = _Recorder()
    provider = build_openhands_cloud_provider_from_environment(
        environ={ENABLED_ENV: "1", API_KEY_ENV: SECRET},
        transport=httpx.MockTransport(recorder),
        link_store=FakeLinkStore(),
    )
    assert provider is not None
    assert provider.settings.enabled is True
    assert provider._client is None
    assert recorder.requests == []


async def test_batch_response_for_a_different_id_is_rejected():
    other_id = "33333333-3333-4333-8333-333333333333"
    recorder = _Recorder(_json([_conversation_payload(id=other_id)]))
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.get_conversation(CONVERSATION_ID)
    assert excinfo.value.reason == "openhands_cloud_response_invalid"


async def test_error_start_task_is_recorded_and_reported_as_not_success():
    recorder = _Recorder(_json(_start_task_payload(status="ERROR", detail="repo not found")))
    store = FakeLinkStore()
    provider = _provider(recorder, store=store)

    link = await provider.create_task_conversation(
        _task(), tenant_id="ws-1", workspace_id="ws-1"
    )
    assert link.start_task_status == "ERROR"
    assert link.app_conversation_id is None
    # Recorded once so a retry cannot silently create a second conversation.
    assert store.put_count == 1
    assert link.authoritative is False


async def test_malformed_agent_server_url_is_rejected():
    recorder = _Recorder(
        _json(_start_task_payload(status="WORKING", agent_server_url="not a url"))
    )
    client = OpenHandsCloudClient(_settings(), transport=httpx.MockTransport(recorder))

    with pytest.raises(OpenHandsCloudError) as excinfo:
        await client.start_conversation({"initial_message": {"content": []}})
    assert excinfo.value.reason == "openhands_cloud_response_invalid"
