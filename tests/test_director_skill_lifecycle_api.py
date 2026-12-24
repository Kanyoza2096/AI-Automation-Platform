"""API tests for workspace-scoped skill lifecycle management.

These exercise the real Director app and the real SkillService/registry. They
cover authentication, tenant/workspace isolation, trust rejection, the audited
lifecycle graph, determined validation gating and truthful persistence reporting.
No authority is granted by any route here.
"""
from __future__ import annotations

from types import SimpleNamespace

from fastapi.testclient import TestClient

from services.director.skills.service import SkillService
from tests.skill_support import FakeAdapter, FakeAdapterRegistry

HEADERS = {"Authorization": "Bearer valid-user-session"}


class _FailingStore:
    """Real store surface whose only implemented write fails."""

    def record_version(self, payload, *, actor_id):
        raise RuntimeError("durable write refused")


def _service() -> SkillService:
    registry = FakeAdapterRegistry([FakeAdapter("fake_engine", "test.run")])
    return SkillService(adapter_registry=registry, runtime_version="1.0.0")


def _body(binding_engine: str = "fake_engine", capability: str = "test.run", **overrides):
    body = {
        "skill_id": "tenant.skill.api",
        "name": "Tenant API Skill",
        "description": "Registered through the lifecycle API.",
        "version": "1.0.0",
        "capability": capability,
        "capability_tags": ["test"],
        "task_applicability": ["test"],
        "inputs": {
            "fields": [
                {"name": "content", "type": "string", "required": False, "max_length": 2000}
            ],
            "additional_properties": True,
        },
        "outputs": {
            "fields": [
                {"name": "summary", "type": "string", "required": True, "max_length": 5000}
            ],
            "additional_properties": True,
        },
        "binding": {
            "adapter_kind": "native_adapter",
            "engine_id": binding_engine,
            "capability": capability,
            "input_contract": "test.input.v1",
            "output_contract": "test.output.v1",
        },
        "expected_evidence": ["test_evidence"],
        "provenance": {
            "owner": "tenant-owner",
            "source": "tenant",
            "created_at": "2026-12-23T00:00:00+00:00",
            "reference": "tests",
        },
        "trust_level": "tenant_verified",
        "side_effect_class": "read_only",
        "risk_class": "LOW",
        "lifecycle": "DRAFT",
    }
    body.update(overrides)
    return body


def _build_app(
    monkeypatch,
    *,
    workspace_id: str = "ws-a",
    with_context: bool = True,
    principal_type: str = "human",
    role: str = "owner",
    service: SkillService | None = None,
):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    if with_context:
        @app.middleware("http")
        async def canonical_context(request, call_next):
            request.state.request_context = SimpleNamespace(
                workspace_id=workspace_id,
                principal_id="trusted-operator-1",
                principal_type=principal_type,
                auth_method="supabase_jwt",
                role=role,
                species_privileges=False,
                platform_role=None,
            )
            request.state.auth_identity = SimpleNamespace(valid=True)
            return await call_next(request)

    app.state.director_skill_service = service or _service()
    return app


def test_register_requires_authentication(monkeypatch):
    app = _build_app(monkeypatch, with_context=False)
    response = TestClient(app).post("/workspace/skills/register", json=_body())
    assert response.status_code == 401


def test_register_requires_human_operator(monkeypatch):
    app = _build_app(monkeypatch, principal_type="agent")
    response = TestClient(app).post("/workspace/skills/register", json=_body(), headers=HEADERS)
    assert response.status_code == 403


def test_register_creates_draft_and_forces_workspace(monkeypatch):
    service = _service()
    app = _build_app(monkeypatch, service=service)
    client = TestClient(app)

    response = client.post(
        "/workspace/skills/register",
        json=_body(workspace_id="ws-evil"),
        headers=HEADERS,
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["workspace_id"] == "ws-a"
    assert payload["skill"]["workspace_id"] == "ws-a"
    assert payload["skill"]["lifecycle"] == "DRAFT"
    assert payload["skill"]["trust_level"] == "tenant_verified"
    assert payload["skill"]["fingerprint"].startswith("sha256:")
    assert "VALIDATED" in payload["next_allowed_transitions"]
    assert "ACTIVE" not in payload["next_allowed_transitions"]
    assert payload["publish_permitted"] is False
    assert payload["execution_authority_granted"] is False

    # The registration is audited in-memory with the operator as actor.
    events = service.audit("ws-a")
    assert any(
        event.action == "register" and event.actor_id == "trusted-operator-1"
        for event in events
    )


def test_register_is_idempotent_and_version_immutable(monkeypatch):
    app = _build_app(monkeypatch)
    client = TestClient(app)

    first = client.post("/workspace/skills/register", json=_body(), headers=HEADERS)
    assert first.status_code == 200, first.text
    again = client.post("/workspace/skills/register", json=_body(), headers=HEADERS)
    assert again.status_code == 200, again.text
    assert again.json()["skill"]["fingerprint"] == first.json()["skill"]["fingerprint"]

    changed = client.post(
        "/workspace/skills/register", json=_body(timeout_seconds=99.0), headers=HEADERS
    )
    assert changed.status_code == 409
    assert changed.json()["detail"] == "skill_version_immutable_conflict"


def test_register_rejects_builtin_trust(monkeypatch):
    app = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/workspace/skills/register",
        json=_body(trust_level="builtin"),
        headers=HEADERS,
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "tenant_cannot_register_global_builtin"


def test_register_rejects_non_draft_lifecycle(monkeypatch):
    app = _build_app(monkeypatch)
    response = TestClient(app).post(
        "/workspace/skills/register",
        json=_body(lifecycle="ACTIVE"),
        headers=HEADERS,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "skill_registration_must_start_draft"


def test_registration_is_workspace_isolated(monkeypatch):
    service = _service()
    client_a = TestClient(_build_app(monkeypatch, workspace_id="ws-a", service=service))
    registered = client_a.post("/workspace/skills/register", json=_body(), headers=HEADERS)
    assert registered.status_code == 200, registered.text

    client_b = TestClient(_build_app(monkeypatch, workspace_id="ws-b", service=service))
    detail = client_b.get("/workspace/skills/tenant.skill.api", headers=HEADERS)
    assert detail.status_code == 404
    transition = client_b.post(
        "/workspace/skills/tenant.skill.api/transition",
        json={"version": "1.0.0", "target": "VALIDATED", "reason": "leak attempt"},
        headers=HEADERS,
    )
    assert transition.status_code == 404


def test_validate_reports_results_without_activating(monkeypatch):
    app = _build_app(monkeypatch)
    client = TestClient(app)
    client.post("/workspace/skills/register", json=_body(), headers=HEADERS)

    validated = client.post("/workspace/skills/tenant.skill.api/validate", headers=HEADERS)
    assert validated.status_code == 200, validated.text
    payload = validated.json()
    assert payload["validation"]["valid"] is True
    assert payload["validation"]["blocked_reasons"] == []
    assert payload["validation"]["automatically_validated"] is False
    assert payload["lifecycle"] == "DRAFT"
    assert payload["publish_permitted"] is False

    # The lifecycle was not changed by validation.
    detail = client.get("/workspace/skills/tenant.skill.api", headers=HEADERS)
    assert detail.json()["skill"]["lifecycle"] == "DRAFT"


def test_validate_reports_blocked_reasons_for_missing_binding(monkeypatch):
    app = _build_app(monkeypatch)
    client = TestClient(app)
    client.post(
        "/workspace/skills/register",
        json=_body(skill_id="tenant.skill.ghost", binding_engine="ghost_engine"),
        headers=HEADERS,
    )
    response = client.post("/workspace/skills/tenant.skill.ghost/validate", headers=HEADERS)
    assert response.status_code == 200, response.text
    validation = response.json()["validation"]
    assert validation["valid"] is False
    assert "binding_engine_unregistered" in validation["blocked_reasons"]


def test_direct_active_from_draft_is_rejected(monkeypatch):
    app = _build_app(monkeypatch)
    client = TestClient(app)
    client.post("/workspace/skills/register", json=_body(), headers=HEADERS)
    response = client.post(
        "/workspace/skills/tenant.skill.api/transition",
        json={"version": "1.0.0", "target": "ACTIVE", "reason": "skip validation"},
        headers=HEADERS,
    )
    assert response.status_code == 409
    assert response.json()["detail"] == "skill_lifecycle_transition_rejected"


def test_transition_requires_reason(monkeypatch):
    app = _build_app(monkeypatch)
    client = TestClient(app)
    client.post("/workspace/skills/register", json=_body(), headers=HEADERS)
    response = client.post(
        "/workspace/skills/tenant.skill.api/transition",
        json={"version": "1.0.0", "target": "VALIDATED", "reason": "   "},
        headers=HEADERS,
    )
    assert response.status_code == 422
    assert response.json()["detail"] == "skill_transition_reason_required"


def test_validated_transition_is_blocked_without_real_binding(monkeypatch):
    app = _build_app(monkeypatch)
    client = TestClient(app)
    client.post(
        "/workspace/skills/register",
        json=_body(skill_id="tenant.skill.ghost", binding_engine="ghost_engine"),
        headers=HEADERS,
    )
    response = client.post(
        "/workspace/skills/tenant.skill.ghost/transition",
        json={"version": "1.0.0", "target": "VALIDATED", "reason": "attempt"},
        headers=HEADERS,
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["reason"] == "skill_validation_blocked"
    assert "binding_engine_unregistered" in detail["validation"]["blocked_reasons"]

    still_draft = client.get("/workspace/skills/tenant.skill.ghost", headers=HEADERS)
    assert still_draft.json()["skill"]["lifecycle"] == "DRAFT"


def test_validated_then_active_with_audited_actor_and_reason(monkeypatch):
    service = _service()
    app = _build_app(monkeypatch, service=service)
    client = TestClient(app)
    client.post("/workspace/skills/register", json=_body(), headers=HEADERS)

    validated = client.post(
        "/workspace/skills/tenant.skill.api/transition",
        json={"version": "1.0.0", "target": "VALIDATED", "reason": "adapter contract verified"},
        headers=HEADERS,
    )
    assert validated.status_code == 200, validated.text
    assert validated.json()["lifecycle"] == "VALIDATED"
    assert validated.json()["transition"]["actor_id"] == "trusted-operator-1"
    assert validated.json()["transition"]["reason"] == "adapter contract verified"

    activated = client.post(
        "/workspace/skills/tenant.skill.api/transition",
        json={"version": "1.0.0", "target": "ACTIVE", "reason": "promote to active"},
        headers=HEADERS,
    )
    assert activated.status_code == 200, activated.text
    payload = activated.json()
    assert payload["lifecycle"] == "ACTIVE"
    assert payload["skill"]["lifecycle"] == "ACTIVE"
    # Activation is a lifecycle fact, never an authority grant.
    assert payload["publish_permitted"] is False
    assert payload["execution_authority_granted"] is False
    assert payload["authority"] == "advisory_only"
    assert payload["skill"]["publish_permitted"] is False

    transitions = [e for e in service.audit("ws-a") if e.action == "transition"]
    reasons = {e.reason for e in transitions}
    assert "adapter contract verified" in reasons
    assert "promote to active" in reasons
    assert all(e.actor_id == "trusted-operator-1" for e in transitions)


def test_persistence_failure_is_reported_not_claimed_durable(monkeypatch):
    service = SkillService(
        adapter_registry=FakeAdapterRegistry([FakeAdapter("fake_engine", "test.run")]),
        store=_FailingStore(),
        runtime_version="1.0.0",
    )
    app = _build_app(monkeypatch, service=service)
    client = TestClient(app)

    response = client.post("/workspace/skills/register", json=_body(), headers=HEADERS)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["durable"] is True
    assert payload["durable_verified"] is False
    assert payload["persistence"]["status"] == "degraded"
    assert any(
        code.startswith("persistence_last_write_failed")
        for code in payload["persistence"]["reason_codes"]
    )
    # The in-memory audit is still real evidence of the attempted registration.
    assert any(event.action == "register" for event in service.audit("ws-a"))
