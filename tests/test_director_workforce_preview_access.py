"""Temporary Design/Preview-only workforce access path.

These tests prove the access contract: authenticated human identity, fixed
workspace/mission binding, a dedicated permission, an opt-in flag, audit
records, rate/size bounds, and no execution, spawn, dispatch, mutation or
publish side effects. They also prove the existing preview route is unchanged.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from core.request_context import RequestContext
from services.director.orchestration.state_machine import MissionStateMachine
from services.director.workforce import preview_access
from tests.test_director_adaptive_workforce_api import SECOND_TASK_ID, _runtime
from tests.test_director_mission_runtime import MemoryMissionStore

TARGET_WORKSPACE = preview_access.PREVIEW_ACCESS_WORKSPACE_ID
TARGET_MISSION = preview_access.PREVIEW_ACCESS_MISSION_ID
PERMISSION = preview_access.PREVIEW_ACCESS_PERMISSION
OTHER_WORKSPACE = "ws-other-workspace"
OTHER_MISSION = "mission_other_mission"
USER_BEARER = {"Authorization": "Bearer valid-user-session"}


class _AllowLimiter:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def is_allowed(self, key: str, limit: int) -> bool:
        self.calls.append((key, limit))
        return True


class _DenyLimiter:
    def is_allowed(self, key: str, limit: int) -> bool:
        return False


class _ForbiddenCallRecorder:
    """Proxy the runtime and fail loudly if any mutating method is reached."""

    FORBIDDEN = frozenset(
        {
            "admit_mission",
            "spawn_agent",
            "spawn_swarm",
            "dispatch",
            "dispatch_agent",
            "execute_task",
            "finalize_advisory_mission",
            "publish",
            "record_publish_handoff",
        }
    )

    def __init__(self, inner) -> None:
        self.inner = inner
        self.forbidden_invocations: list[str] = []
        self.preview_calls = 0

    async def load_snapshot(self, **kwargs):
        return await self.inner.load_snapshot(**kwargs)

    async def preview_swarm(self, **kwargs):
        self.preview_calls += 1
        return await self.inner.preview_swarm(**kwargs)

    def __getattr__(self, name):
        if name in self.FORBIDDEN:
            async def _forbidden(*args, **kwargs):
                self.forbidden_invocations.append(name)
                raise AssertionError(f"forbidden runtime method invoked: {name}")

            return _forbidden
        return getattr(self.inner, name)


def _target_store() -> MemoryMissionStore:
    store = MemoryMissionStore()
    store.workspace_id = TARGET_WORKSPACE
    store.mission_id = TARGET_MISSION
    store.row["workspace_id"] = TARGET_WORKSPACE
    store.row["mission_id"] = TARGET_MISSION
    store.task["workspace_id"] = TARGET_WORKSPACE
    store.task["payload"]["workspace_id"] = TARGET_WORKSPACE
    store.task["payload"]["mission_id"] = TARGET_MISSION
    store.row["task_ids"] = [store.task_id, SECOND_TASK_ID]
    store.row["state_snapshot"] = MissionStateMachine.initial_state(
        [store.task_id, SECOND_TASK_ID]
    )
    store.task["payload"]["description"] = "Research the campaign"
    store.task["payload"]["capability"] = "research.analyze"
    store.extra_tasks[SECOND_TASK_ID] = {
        "id": SECOND_TASK_ID,
        "scope_type": "workspace",
        "workspace_id": TARGET_WORKSPACE,
        "status": "approval_required",
        "payload": {
            "id": SECOND_TASK_ID,
            "scope_type": "workspace",
            "workspace_id": TARGET_WORKSPACE,
            "mission_id": TARGET_MISSION,
            "status": "approval_required",
            "description": "Draft the campaign brief",
            "capability": "content.draft_text",
        },
    }
    return store


def _context(
    *,
    workspace=TARGET_WORKSPACE,
    role="operator",
    permissions=(PERMISSION,),
    principal="operator-1",
    principal_type="human",
    auth_method="supabase_jwt",
    species=False,
    platform_role="",
    metadata=None,
):
    return RequestContext(
        principal_id=principal,
        workspace_id=workspace,
        role=role,
        permissions=permissions,
        species_privileges=species,
        platform_role=platform_role,
        principal_type=principal_type,
        auth_method=auth_method,
        metadata=dict(metadata or {}),
    )


def _authorized_context(**overrides):
    values = {"role": "operator", "permissions": (PERMISSION,)}
    values.update(overrides)
    return _context(**values)


def _build_app(
    monkeypatch,
    runtime,
    *,
    context=None,
    identity=SimpleNamespace(valid=True),
    enabled="true",
    limiter=None,
    max_body_bytes=None,
):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    monkeypatch.delenv("KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_ENABLED", raising=False)
    if enabled is None:
        monkeypatch.delenv(
            preview_access.PREVIEW_ACCESS_ENABLED_ENV, raising=False
        )
    else:
        monkeypatch.setenv(preview_access.PREVIEW_ACCESS_ENABLED_ENV, enabled)
    if max_body_bytes is not None:
        monkeypatch.setenv(
            preview_access.PREVIEW_ACCESS_MAX_BODY_BYTES_ENV, str(max_body_bytes)
        )
    else:
        monkeypatch.delenv(
            preview_access.PREVIEW_ACCESS_MAX_BODY_BYTES_ENV, raising=False
        )

    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))
    if context is not None:
        @app.middleware("http")
        async def canonical_context(request, call_next):
            request.state.request_context = context
            request.state.auth_identity = identity
            return await call_next(request)

    audit: list[dict] = []
    app.state.director_mission_runtime = runtime
    app.state.director_workforce_preview_audit_sink = audit.append
    app.state.director_workforce_preview_rate_limiter = limiter or _AllowLimiter()
    app.state.preview_access_audit = audit
    return app


def _url(mission_id: str = TARGET_MISSION) -> str:
    return f"/missions/{mission_id}/orchestration/workforce/preview-access"


def _body(**overrides) -> dict:
    payload = {
        "objective": "Research and draft the campaign",
        "task_ids": [],
        "requested_requirements": [],
    }
    payload.update(overrides)
    return payload


def _post(app, *, mission_id=TARGET_MISSION, headers=None, json=None, **kwargs):
    return TestClient(app).post(
        _url(mission_id),
        headers=USER_BEARER if headers is None else headers,
        json=_body() if json is None else json,
        **kwargs,
    )


def _denied_events(audit: list[dict]) -> list[dict]:
    return [entry for entry in audit if entry["action"] == preview_access.AUDIT_DENIED_EVENT]


def _allowed_events(audit: list[dict]) -> list[dict]:
    return [entry for entry in audit if entry["action"] == preview_access.AUDIT_ALLOWED_EVENT]


def test_unauthenticated_access_is_denied_and_audited(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(monkeypatch, runtime)

    response = _post(app, headers={})

    assert response.status_code == 401, response.text
    audit = app.state.preview_access_audit
    assert len(audit) == 1
    entry = audit[0]
    assert entry["action"] == preview_access.AUDIT_DENIED_EVENT
    assert entry["metadata"]["reason"] == "authentication_required"
    assert entry["actor"] == "anonymous"
    assert entry["result"] == "denied"
    assert entry["correlation_id"]


def test_machine_master_token_cannot_use_the_route(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(monkeypatch, runtime)

    response = _post(app, headers={"X-API-Key": "master-test-token"})

    assert response.status_code == 401, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "authentication_required"


def test_wrong_workspace_is_denied(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch,
        runtime,
        context=_context(workspace=OTHER_WORKSPACE, role="owner", permissions=()),
    )

    response = _post(app)

    assert response.status_code == 403, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "workspace_not_permitted"
    assert entry["workspace_id"] == OTHER_WORKSPACE


def test_missing_permission_is_denied_for_operator(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch,
        runtime,
        context=_context(role="operator", permissions=()),
    )

    response = _post(app)

    assert response.status_code == 403, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "permission_required"


def test_viewer_with_permission_is_still_denied(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch,
        runtime,
        context=_context(role="viewer", permissions=(PERMISSION,)),
    )

    response = _post(app)

    assert response.status_code == 403, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "permission_required"


def test_feature_flag_off_denies_even_authorized_identity(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch,
        runtime,
        context=_context(role="owner", permissions=()),
        enabled=None,
    )

    response = _post(app)

    assert response.status_code == 404, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "preview_access_disabled"
    assert entry["metadata"]["feature_enabled"] is False
    assert runtime.store.events == []


def test_wrong_mission_binding_is_denied(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch,
        runtime,
        context=_context(role="owner", permissions=()),
    )

    response = _post(app, mission_id=OTHER_MISSION)

    assert response.status_code == 403, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "mission_not_permitted"
    assert entry["resource_id"] == OTHER_MISSION


def test_mission_bound_to_another_workspace_is_denied(monkeypatch):
    store = _target_store()
    store.row["workspace_id"] = OTHER_WORKSPACE
    runtime = _runtime(store)
    app = _build_app(
        monkeypatch,
        runtime,
        context=_context(role="owner", permissions=()),
    )

    response = _post(app)

    assert response.status_code == 404, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "mission_not_found"


def test_target_workspace_and_permission_returns_read_only_preview(monkeypatch):
    store = _target_store()
    inner_runtime = _runtime(store)
    runtime = _ForbiddenCallRecorder(inner_runtime)
    app = _build_app(monkeypatch, runtime, context=_authorized_context())
    state_before = copy.deepcopy(store.row["state_snapshot"])
    task_before = copy.deepcopy(store.task)
    version_before = store.row["version"]

    response = _post(
        app,
        headers={
            **USER_BEARER,
            "X-Correlation-ID": "corr-preview-access-1",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["accepted"] is True
    assert payload["mission_id"] == TARGET_MISSION
    assert payload["design"]["status"] == "READY"
    assert payload["validation"]["status"] == "VALIDATED"
    assert len(payload["preview"]["selected_agents"]) == 2
    assert payload["preview"]["state_changed"] is False
    assert payload["authority"] == "advisory_only"
    assert payload["execution_authority_granted"] is False
    assert payload["execution_started"] is False

    access_view = payload["preview_access"]
    assert access_view["scope"] == "design_preview_only"
    assert access_view["workspace_id"] == TARGET_WORKSPACE
    assert access_view["mission_id"] == TARGET_MISSION
    assert access_view["permission"] == PERMISSION
    assert access_view["correlation_id"] == "corr-preview-access-1"
    for denied_flag in (
        "mission_admission_allowed",
        "task_execution_allowed",
        "agent_spawn_allowed",
        "dispatch_allowed",
        "mutation_allowed",
        "publish_allowed",
        "execution_authority_granted",
    ):
        assert access_view[denied_flag] is False
    assert response.headers["X-KDO-Workforce-Preview-Access"] == "design-preview-only"
    assert response.headers["X-Correlation-ID"] == "corr-preview-access-1"

    entry = _allowed_events(app.state.preview_access_audit)[0]
    assert entry["result"] == "success"
    assert entry["actor"] == "operator-1"
    assert entry["workspace_id"] == TARGET_WORKSPACE
    assert entry["resource_id"] == TARGET_MISSION
    assert entry["correlation_id"] == "corr-preview-access-1"
    assert entry["metadata"]["reason"] == "preview_allowed"
    assert entry["metadata"]["http_status"] == 200
    assert entry["metadata"]["design_status"] == "READY"
    assert entry["metadata"]["validation_status"] == "VALIDATED"
    assert entry["metadata"]["selected_agent_count"] == 2
    assert entry["metadata"]["agent_spawn_allowed"] is False

    # No execution, spawn, dispatch, mutation or publish side effects.
    assert runtime.forbidden_invocations == []
    assert store.events == []
    assert store.row["version"] == version_before
    assert store.row["state_snapshot"] == state_before
    assert store.task == task_before
    registered_adapters = list(inner_runtime.adapters._adapters.values())
    assert len(registered_adapters) == 2
    assert all(not getattr(adapter, "calls", []) for adapter in registered_adapters)


def test_execution_inputs_are_rejected(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(monkeypatch, runtime, context=_authorized_context())

    response = _post(
        app,
        json=_body(idempotency_prefix="preview-must-not-execute"),
    )

    assert response.status_code == 422, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "invalid_request_body"
    assert runtime.store.events == []


def test_rate_limit_denies_and_audits(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch, runtime, context=_authorized_context(), limiter=_DenyLimiter()
    )

    response = _post(app)

    assert response.status_code == 429, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "rate_limited"


def test_missing_rate_limiter_fails_closed_before_preview(monkeypatch):
    store = _target_store()
    inner_runtime = _runtime(store)
    runtime = _ForbiddenCallRecorder(inner_runtime)
    app = _build_app(monkeypatch, runtime, context=_authorized_context())
    app.state.director_workforce_preview_rate_limiter = None
    version_before = store.row["version"]
    snapshot_before = copy.deepcopy(store.row["state_snapshot"])

    response = _post(app)

    assert response.status_code == 503, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "rate_limit_unavailable"
    assert entry["metadata"]["http_status"] == 503
    assert _allowed_events(app.state.preview_access_audit) == []
    assert runtime.preview_calls == 0
    assert runtime.forbidden_invocations == []
    assert store.events == []
    assert store.row["version"] == version_before
    assert store.row["state_snapshot"] == snapshot_before


def test_oversized_request_is_denied(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch, runtime, context=_authorized_context(), max_body_bytes=1024
    )

    response = _post(app, json=_body(objective="x" * 4096))

    assert response.status_code == 413, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "request_too_large"


def test_gateway_signed_human_context_is_accepted(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    runtime = _runtime(_target_store())
    machine_context = RequestContext(
        principal_id="gateway-service",
        workspace_id=TARGET_WORKSPACE,
        role="species",
        species_privileges=True,
        principal_type="machine",
        auth_method="python_service",
    )
    app = _build_app(
        monkeypatch,
        runtime,
        context=machine_context,
        identity=SimpleNamespace(valid=True),
    )

    response = _post(app, headers={**USER_BEARER, **_signed_headers(secret)})

    assert response.status_code == 200, response.text
    entry = _allowed_events(app.state.preview_access_audit)[0]
    assert entry["actor"] == "gateway-owner-1"
    assert entry["workspace_id"] == TARGET_WORKSPACE
    assert runtime.store.events == []


def test_unsigned_machine_service_context_is_denied(monkeypatch):
    runtime = _runtime(_target_store())
    machine_context = RequestContext(
        principal_id="service-account",
        workspace_id=TARGET_WORKSPACE,
        role="species",
        species_privileges=True,
        principal_type="machine",
        auth_method="python_service",
    )
    app = _build_app(
        monkeypatch,
        runtime,
        context=machine_context,
        identity=SimpleNamespace(valid=True),
    )

    response = _post(app)

    assert response.status_code == 403, response.text
    entry = _denied_events(app.state.preview_access_audit)[0]
    assert entry["metadata"]["reason"] == "human_workspace_identity_required"
    assert runtime.store.events == []


def test_existing_preview_and_design_routes_are_unchanged(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(
        monkeypatch,
        runtime,
        context=_context(role="owner", permissions=()),
        enabled=None,
    )
    client = TestClient(app)

    preview = client.post(
        f"/missions/{TARGET_MISSION}/orchestration/workforce/preview",
        headers=USER_BEARER,
        json=_body(),
    )
    assert preview.status_code == 200, preview.text
    payload = preview.json()
    assert payload["accepted"] is True
    assert len(payload["preview"]["selected_agents"]) == 2
    assert "preview_access" not in payload

    design = client.post(
        f"/missions/{TARGET_MISSION}/orchestration/workforce/design",
        headers=USER_BEARER,
        json=_body(),
    )
    assert design.status_code == 200, design.text
    assert design.json()["execution_started"] is False

    assert app.state.preview_access_audit == []
    assert runtime.store.events == []


def test_audit_entry_carries_no_payload_or_secret(monkeypatch):
    runtime = _runtime(_target_store())
    app = _build_app(monkeypatch, runtime, context=_authorized_context())

    response = _post(app, json=_body(objective="SENSITIVE mission objective text"))
    assert response.status_code == 200, response.text

    entry = _allowed_events(app.state.preview_access_audit)[0]
    rendered = repr(entry)
    assert "SENSITIVE mission objective text" not in rendered
    assert set(entry) == {
        "action",
        "resource",
        "resource_id",
        "actor",
        "workspace_id",
        "result",
        "correlation_id",
        "metadata",
    }
    assert entry["metadata"]["route"] == preview_access.PREVIEW_ACCESS_ROUTE


def _signed_headers(secret: str, *, actor: str = "gateway-owner-1", role: str = "owner"):
    timestamp = str(int(time.time() * 1000))
    request_id = "req-preview-access-1"
    canonical = "|".join(
        (timestamp, request_id, TARGET_WORKSPACE, actor, role, "")
    )
    signature = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {
        "x-kcpg-context-timestamp": timestamp,
        "x-kcpg-context-request-id": request_id,
        "x-kcpg-context-workspace-id": TARGET_WORKSPACE,
        "x-kcpg-context-actor-id": actor,
        "x-kcpg-context-actor-role": role,
        "x-kcpg-context-platform-role": "",
        "x-kcpg-context-signature": signature,
        "X-Workspace-ID": TARGET_WORKSPACE,
    }


class _FakeAuditDb:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    def table(self, name: str):
        assert name == "audit_logs"
        rows = self.rows

        class _Query:
            def insert(self, entry):
                self.entry = entry
                return self

            def execute(self):
                rows.append(self.entry)
                return SimpleNamespace(data=[self.entry])

        return _Query()


def test_canonical_audit_service_persists_allowed_and_denied(monkeypatch):
    from core.audit_service import audit_service

    db = _FakeAuditDb()
    monkeypatch.setattr(audit_service, "_db", db, raising=False)

    runtime = _runtime(_target_store())
    app = _build_app(monkeypatch, runtime, context=_authorized_context())
    app.state.director_workforce_preview_audit_sink = None

    response = _post(
        app,
        headers={**USER_BEARER, "X-Correlation-ID": "corr-audit-1"},
    )
    assert response.status_code == 200, response.text
    assert len(db.rows) == 1
    allowed = db.rows[0]
    assert allowed["action"] == preview_access.AUDIT_ALLOWED_EVENT
    assert allowed["result"] == "success"
    assert allowed["actor"] == "operator-1"
    assert allowed["workspace_id"] == TARGET_WORKSPACE
    assert allowed["resource_id"] == TARGET_MISSION
    assert allowed["correlation_id"] == "corr-audit-1"
    assert allowed["metadata"]["execution_authority_granted"] is False
    assert allowed["metadata"]["publish_allowed"] is False

    db.rows.clear()
    denied_app = _build_app(
        monkeypatch,
        runtime,
        context=_context(workspace=OTHER_WORKSPACE, role="owner", permissions=()),
    )
    denied_app.state.director_workforce_preview_audit_sink = None
    denied_response = _post(denied_app)
    assert denied_response.status_code == 403, denied_response.text
    assert len(db.rows) == 1
    denied = db.rows[0]
    assert denied["action"] == preview_access.AUDIT_DENIED_EVENT
    assert denied["result"] == "denied"
    assert denied["metadata"]["reason"] == "workspace_not_permitted"
    assert denied["workspace_id"] == OTHER_WORKSPACE


class _FakeAuth:
    def get_user(self, token):
        return SimpleNamespace(
            user=SimpleNamespace(email="admin@example.com", id="user-admin-1")
        )


class _FakeTable:
    def __init__(self, rows):
        self._rows = rows

    def select(self, *args, **kwargs):
        return self

    def eq(self, *args, **kwargs):
        return self

    def limit(self, *args, **kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=list(self._rows))


class _FakeSupabase:
    def __init__(self) -> None:
        self.auth = _FakeAuth()

    def table(self, name):
        if name == "workspaces":
            return _FakeTable(
                [
                    {
                        "id": TARGET_WORKSPACE,
                        "status": "active",
                        "owner_email": "workspace-owner@example.com",
                    }
                ]
            )
        if name == "workspace_members":
            return _FakeTable(
                [
                    {
                        "workspace_id": TARGET_WORKSPACE,
                        "role": "admin",
                        "accepted_at": "2026-01-01T00:00:00Z",
                    }
                ]
            )
        return _FakeTable([])


def _build_mounted_app(monkeypatch, runtime, *, supabase_client):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    monkeypatch.delenv("KDO_DIRECTOR_WORKFORCE_MODEL_INFERENCE_ENABLED", raising=False)
    monkeypatch.setenv(preview_access.PREVIEW_ACCESS_ENABLED_ENV, "true")

    from config.settings import settings

    monkeypatch.setattr(settings, "master_api_token", "master-test-token", raising=False)
    monkeypatch.setattr(
        settings, "python_service_token", "service-test-token", raising=False
    )

    from core.organism import organism_registry

    async def _noop(*args, **kwargs):
        return None

    monkeypatch.setattr(organism_registry, "ensure_started", _noop, raising=False)
    # The middleware resolves its Supabase client from the module shim first,
    # so expose the test client through the same boundary production uses.
    monkeypatch.setattr(
        "services.supabase._service_client", supabase_client, raising=False
    )
    monkeypatch.setattr(
        "services.supabase._anon_client", supabase_client, raising=False
    )

    from fastapi import FastAPI
    from middleware.request_context_middleware import RequestContextMiddleware
    from services.director import Director, create_app as create_director_app

    director_app = create_director_app(Director(supabase_client=None))
    audit: list[dict] = []
    director_app.state.director_mission_runtime = runtime
    director_app.state.director_workforce_preview_audit_sink = audit.append
    director_app.state.director_workforce_preview_rate_limiter = _AllowLimiter()

    container = SimpleNamespace(
        supabase_service=SimpleNamespace(client=supabase_client)
    )
    parent = FastAPI()
    parent.state.container = container
    director_app.state.container = container
    parent.mount("/director", director_app)
    parent.add_middleware(RequestContextMiddleware)
    return parent, audit


def test_real_middleware_binds_supabase_jwt_human_and_allows(monkeypatch):
    runtime = _runtime(_target_store())
    parent, audit = _build_mounted_app(
        monkeypatch, runtime, supabase_client=_FakeSupabase()
    )

    response = TestClient(parent).post(
        "/director" + _url(),
        headers={"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.fake.signature"},
        json=_body(),
    )

    assert response.status_code == 200, response.text
    entry = _allowed_events(audit)[0]
    assert entry["actor"] == "user-admin-1"
    assert entry["workspace_id"] == TARGET_WORKSPACE
    assert entry["metadata"]["role"] == "admin"
    assert response.json()["preview_access"]["scope"] == "design_preview_only"
    assert runtime.store.events == []


def test_real_middleware_binds_kcpg_human_envelope_and_allows(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    runtime = _runtime(_target_store())
    parent, audit = _build_mounted_app(
        monkeypatch, runtime, supabase_client=_FakeSupabase()
    )

    response = TestClient(parent).post(
        "/director" + _url(),
        headers={"X-API-Key": "service-test-token", **_signed_headers(secret)},
        json=_body(),
    )

    assert response.status_code == 200, response.text
    entry = _allowed_events(audit)[0]
    assert entry["actor"] == "gateway-owner-1"
    assert entry["workspace_id"] == TARGET_WORKSPACE
    assert entry["metadata"]["role"] == "owner"
    assert runtime.store.events == []


def test_real_middleware_rejects_unsigned_service_identity(monkeypatch):
    runtime = _runtime(_target_store())
    parent, audit = _build_mounted_app(
        monkeypatch, runtime, supabase_client=_FakeSupabase()
    )

    response = TestClient(parent).post(
        "/director" + _url(),
        headers={
            "X-API-Key": "service-test-token",
            "X-Workspace-ID": TARGET_WORKSPACE,
        },
        json=_body(),
    )

    assert response.status_code == 403, response.text
    entry = _denied_events(audit)[0]
    assert entry["metadata"]["reason"] == "human_workspace_identity_required"
    assert runtime.store.events == []


def test_create_app_wires_canonical_audit_client_when_missing(monkeypatch):
    from core.audit_service import audit_service
    from services.director import Director, create_app

    fake_client = object()
    monkeypatch.setattr(audit_service, "_db", None, raising=False)
    director = Director(supabase_client=None)
    director.store = SimpleNamespace(supabase=fake_client)

    create_app(director)

    assert audit_service._db is fake_client
