"""API-level tests for the KDO System Testing Engine routes and MCP endpoint."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from api.dependencies import (
    auth_user_email_var,
    auth_workspace_id_var,
    require_workspace_operator,
)
from core.request_context import RequestContext
from core.security.deps import require_auth_context
from routes.kdo_system_testing_routes import router, require_system_testing_operator
from services.kdo_system_testing_engine import KdoSystemTestingEngine
from services.kdo_system_testing_integrations import SubsystemIntegrationAdapter

BASE = "/api/v1/kdo/system-testing"
MCP_TEST_SECRET = "test-only-mcp-identity-secret-at-least-32-bytes"


@pytest.fixture
def engine(tmp_path):
    instance = KdoSystemTestingEngine(
        db_path=str(tmp_path / "engine.db"),
        environment="staging",
        allow_mutation=True,
        sandbox_root=str(tmp_path / "sandbox"),
    )
    yield instance
    instance.close()


def make_client(engine, *, operator=True):
    app = FastAPI()
    app.include_router(router)
    app.state.kdo_system_testing_engine = engine

    async def fake_auth_context(request: Request) -> RequestContext:
        return RequestContext(
            principal_id=request.headers.get("x-test-user", "operator@example.test"),
            workspace_id=request.headers.get("x-test-workspace", "ws-1"),
            role=request.headers.get("x-test-role", "operator"),
            principal_type="human",
            auth_method="supabase_jwt",
        )

    app.dependency_overrides[require_auth_context] = fake_auth_context
    if operator:
        async def fake_system_testing_operator(request: Request) -> RequestContext:
            return RequestContext(
                principal_id=request.headers.get("x-test-user", "operator@example.test"),
                workspace_id=request.headers.get("x-test-workspace", "ws-1"),
                role=request.headers.get("x-test-role", "operator"),
                principal_type="human",
                auth_method="supabase_jwt",
            )

        app.dependency_overrides[require_system_testing_operator] = fake_system_testing_operator
    else:
        async def denied_system_testing_operator(request: Request) -> RequestContext:
            raise HTTPException(status_code=403, detail="operator_required")

        app.dependency_overrides[require_system_testing_operator] = denied_system_testing_operator

    if operator:
        async def fake_operator(request: Request) -> RequestContext:
            return RequestContext(
                principal_id=request.headers.get("x-test-user", "operator@example.test"),
                workspace_id=request.headers.get("x-test-workspace", "ws-1"),
                role="operator",
            )

        app.dependency_overrides[require_workspace_operator] = fake_operator
    else:
        async def denied_operator(request: Request) -> RequestContext:
            raise HTTPException(status_code=403, detail="operator_required")

        app.dependency_overrides[require_workspace_operator] = denied_operator

    @app.middleware("http")
    async def request_scope(request, call_next):
        workspace = auth_workspace_id_var.set(
            request.headers.get("x-test-workspace", "ws-1")
        )
        user = auth_user_email_var.set(
            request.headers.get("x-test-user", "operator@example.test")
        )
        try:
            return await call_next(request)
        finally:
            auth_workspace_id_var.reset(workspace)
            auth_user_email_var.reset(user)

    return TestClient(app)


@pytest.fixture(autouse=True)
def mcp_actor_registry(monkeypatch):
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES",
        json.dumps(
            {
                "mcp@example.test": {
                    "role": "operator",
                    "tenant_id": "tenant-1",
                    "workspace_id": "ws-1",
                }
            }
        ),
    )


def mcp_headers(token, *, tenant="tenant-1", workspace="ws-1", actor="mcp@example.test", role="operator", scopes=None):
    if scopes is None:
        scopes = {
            "viewer": ("kdo.testing.read",),
            "operator": ("kdo.testing.read", "kdo.testing.mutate", "kdo.testing.certify"),
            "admin": ("kdo.testing.read", "kdo.testing.mutate", "kdo.testing.certify"),
            "owner": ("kdo.testing.read", "kdo.testing.mutate", "kdo.testing.certify"),
        }.get(role, ())
    scopes_csv = ",".join(scopes)
    timestamp = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex
    canonical = "|".join((tenant, workspace, actor, role, scopes_csv, timestamp, nonce))
    signature = hmac.new(MCP_TEST_SECRET.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {
        "Authorization": f"Bearer {token}",
        "X-KDO-MCP-Tenant-Id": tenant,
        "X-KDO-MCP-Workspace-Id": workspace,
        "X-KDO-MCP-Actor-Id": actor,
        "X-KDO-MCP-Role": role,
        "X-KDO-MCP-Scopes": scopes_csv,
        "X-KDO-MCP-Timestamp": timestamp,
        "X-KDO-MCP-Nonce": nonce,
        "X-KDO-MCP-Signature": signature,
    }


def test_read_routes_use_verified_gateway_actor_context(engine):
    client = make_client(engine)
    captured = {}
    original = engine.catalog

    def capture_catalog(principal):
        captured["actor_id"] = principal.actor_id
        captured["workspace_id"] = principal.workspace_id
        captured["role"] = principal.role
        return original(principal)

    engine.catalog = capture_catalog
    response = client.get(
        f"{BASE}/catalog",
        headers={
            "x-test-user": "gateway-human-actor",
            "x-test-workspace": "ws-gateway",
            "x-test-role": "viewer",
        },
    )
    assert response.status_code == 200
    assert captured == {
        "actor_id": "gateway-human-actor",
        "workspace_id": "ws-gateway",
        "role": "viewer",
    }


def test_catalog_diagnostics_and_health(engine):
    client = make_client(engine)
    catalog = client.get(f"{BASE}/catalog")
    assert catalog.status_code == 200
    assert catalog.json()["total"] == 41

    diagnostics = client.post(f"{BASE}/diagnostics")
    assert diagnostics.status_code == 200
    assert diagnostics.json()["read_only"] is True
    assert diagnostics.json()["mutations_performed"] is False

    health = client.get(f"{BASE}/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["evidence"]["chain_valid"] is True


def test_integration_targets_and_probe_are_read_only(engine):
    engine.integrations = SubsystemIntegrationAdapter.from_environment(
        environment="staging", environ={}
    )
    client = make_client(engine)

    targets = client.get(f"{BASE}/integrations")
    assert targets.status_code == 200
    body = targets.json()
    assert body["included_in_local_certification"] is False
    assert body["end_to_end_verified"] is False
    assert len(body["targets"]) == 5
    assert all(target["configured"] is False for target in body["targets"])

    probes = client.post(f"{BASE}/integrations/probe")
    assert probes.status_code == 200
    result = probes.json()
    assert result["summary"]["PASS"] == 0
    assert result["summary"]["NOT_CONFIGURED"] == 2
    assert result["summary"]["NOT_TESTED"] == 3
    assert result["end_to_end_verified"] is False
    assert result["mutating_methods"] == []


def test_enqueue_execute_and_read_evidence(engine):
    client = make_client(engine)
    enqueued = client.post(f"{BASE}/runs", json={"mode": "read_only"})
    assert enqueued.status_code == 200
    run_id = enqueued.json()["run"]["run_id"]
    assert len(enqueued.json()["selected_tests"]) == 25

    executed = client.post(f"{BASE}/runs/{run_id}/execute", json={"worker_id": "test-worker"})
    assert executed.status_code == 200
    body = executed.json()
    assert body["run_status"] == "succeeded"
    assert body["passed"] is True
    assert body["total"] == 25

    status = client.get(f"{BASE}/runs/{run_id}")
    assert status.status_code == 200
    assert status.json()["status"] == "succeeded"

    evidence = client.get(f"{BASE}/evidence", params={"run_id": run_id, "limit": 1000})
    assert evidence.status_code == 200
    assert evidence.json()["chain"]["valid"] is True
    assert evidence.json()["count"] > 0


def test_staging_mutation_run_is_isolated(engine):
    client = make_client(engine)
    enqueued = client.post(f"{BASE}/runs", json={"mode": "staging_mutation"})
    assert enqueued.status_code == 200
    run_id = enqueued.json()["run"]["run_id"]
    executed = client.post(f"{BASE}/runs/{run_id}/execute", json={})
    assert executed.status_code == 200
    assert executed.json()["run_status"] == "succeeded"
    assert executed.json()["total"] == 31
    assert executed.json()["sandbox_cleaned"] is True


def test_operator_routes_fail_closed_without_operator_authority(engine):
    client = make_client(engine, operator=False)
    assert client.post(f"{BASE}/runs", json={"mode": "read_only"}).status_code == 403
    assert client.post(f"{BASE}/certify", json={}).status_code == 403
    assert client.post(f"{BASE}/recover").status_code == 403


def test_workspace_scoping_hides_other_workspace_runs(engine):
    client = make_client(engine)
    run_id = client.post(f"{BASE}/runs", json={"mode": "read_only"}).json()["run"]["run_id"]

    other = client.get(f"{BASE}/runs", headers={"x-test-workspace": "ws-2"})
    assert other.status_code == 200
    assert other.json()["count"] == 0

    hidden = client.get(f"{BASE}/runs/{run_id}", headers={"x-test-workspace": "ws-2"})
    assert hidden.status_code == 404


def test_certification_endpoint_read_only_and_staging(engine):
    client = make_client(engine)
    read_only = client.post(f"{BASE}/certify", json={})
    assert read_only.status_code == 200
    assert read_only.json()["certified"] is True
    assert read_only.json()["passed"] == 25
    assert read_only.json()["production_mutations"] is False

    staging = client.post(f"{BASE}/certify", json={"include_staging_mutation": True})
    assert staging.status_code == 200
    assert staging.json()["certified"] is True
    assert staging.json()["passed"] == 31


def test_missing_engine_fails_closed_with_503(engine):
    client = make_client(engine)
    client.app.state.kdo_system_testing_engine = None
    response = client.get(f"{BASE}/catalog")
    assert response.status_code == 503


def test_mcp_endpoint_authentication_and_tools(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    client = make_client(engine)

    unauthenticated = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
    )
    assert unauthenticated.status_code == 200
    assert unauthenticated.json()["error"]["code"] == -32001

    initialized = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "initialize"},
        headers=mcp_headers(token),
    )
    assert initialized.status_code == 200
    assert initialized.json()["result"]["serverInfo"]["name"] == "kdo-system-testing"

    tools = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
        headers=mcp_headers(token),
    )
    assert tools.status_code == 200
    assert len(tools.json()["result"]["tools"]) == 17

    health = client.post(
        f"{BASE}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "kdo_testing_health", "arguments": {}},
        },
        headers=mcp_headers(token),
    )
    assert health.status_code == 200
    assert health.json()["result"]["isError"] is False

    unknown = client.post(
        f"{BASE}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "kdo_testing_unknown", "arguments": {}},
        },
        headers=mcp_headers(token),
    )
    assert unknown.status_code == 200
    assert unknown.json()["error"]["code"] == -32601


def test_mcp_integration_probe_tool_is_read_only(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    engine.integrations = SubsystemIntegrationAdapter.from_environment(
        environment="staging", environ={}
    )
    client = make_client(engine)
    response = client.post(
        f"{BASE}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "kdo_testing_integration_probes", "arguments": {}},
        },
        headers=mcp_headers(token),
    )
    assert response.status_code == 200
    payload = response.json()["result"]["structuredContent"]
    assert response.json()["result"]["isError"] is False
    assert payload["summary"]["PASS"] == 0
    assert payload["end_to_end_verified"] is False
    assert payload["mutating_methods"] == []


def test_mcp_endpoint_rejects_malformed_json(engine):
    client = make_client(engine)
    response = client.post(
        f"{BASE}/mcp",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == -32700


def test_mcp_notification_returns_accepted(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    client = make_client(engine)
    response = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=mcp_headers(token),
    )
    assert response.status_code == 202


def test_mcp_fails_closed_without_identity_signing_secret(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.delenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", raising=False)
    client = make_client(engine)
    response = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 9, "method": "initialize"},
        headers=mcp_headers(token),
    )
    assert response.status_code == 200
    assert response.json()["error"]["message"] == "mcp_identity_signing_unconfigured"


def test_mcp_rejects_replayed_signed_identity_envelope(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    client = make_client(engine)
    headers = mcp_headers(token)

    first = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 10, "method": "initialize"},
        headers=headers,
    )
    replay = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 11, "method": "initialize"},
        headers=headers,
    )
    assert first.status_code == 200
    assert "result" in first.json()
    assert replay.status_code == 200
    assert replay.json()["error"]["message"] == "replayed_identity_envelope"


def test_mcp_rejects_unauthenticated_notifications(engine):
    client = make_client(engine)
    response = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32001


def _mcp_request(client, headers, *, request_id=1, name="kdo_testing_health", arguments=None):
    return client.post(
        f"{BASE}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        },
        headers=headers,
    )


def test_mcp_rejects_actor_absent_from_server_registry(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    client = make_client(engine)

    response = _mcp_request(client, mcp_headers(token, actor="stranger@example.test"))
    assert response.json()["error"]["message"] == "actor_not_registered"


def test_mcp_accepts_gateway_signed_read_only_actor_for_explicit_workspace(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES", "")
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES",
        json.dumps({"ws-1": "tenant-1"}),
    )
    client = make_client(engine)

    headers = mcp_headers(
        token,
        actor="verified-kcpg-human-subject",
        role="viewer",
        scopes=("kdo.testing.read",),
    )
    response = _mcp_request(client, headers, name="kdo_testing_health")
    assert response.status_code == 200
    assert "result" in response.json()
    assert response.json()["result"]["isError"] is False


def test_mcp_gateway_workspace_binding_rejects_cross_workspace_and_tenant(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES", "")
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES",
        json.dumps({"ws-1": "tenant-1"}),
    )
    client = make_client(engine)

    cross_workspace = _mcp_request(
        client,
        mcp_headers(token, actor="verified-kcpg-human-subject", workspace="ws-2", role="viewer", scopes=("kdo.testing.read",)),
    )
    assert cross_workspace.json()["error"]["message"] == "actor_not_registered"

    cross_tenant = _mcp_request(
        client,
        mcp_headers(token, actor="verified-kcpg-human-subject", tenant="tenant-2", role="viewer", scopes=("kdo.testing.read",)),
    )
    assert cross_tenant.json()["error"]["code"] == -32002
    assert cross_tenant.json()["error"]["message"] == "identity_scope_mismatch"


def test_mcp_gateway_workspace_binding_never_grants_mutation_or_certification(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES", "")
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES",
        json.dumps({"ws-1": "tenant-1"}),
    )
    client = make_client(engine)

    elevated_role = _mcp_request(
        client,
        mcp_headers(token, actor="verified-kcpg-human-subject", role="operator"),
    )
    assert elevated_role.json()["error"]["code"] == -32002
    assert elevated_role.json()["error"]["message"] == "gateway_identity_read_only_viewer_required"

    elevated_scope = _mcp_request(
        client,
        mcp_headers(
            token,
            actor="verified-kcpg-human-subject",
            role="viewer",
            scopes=("kdo.testing.read", "kdo.testing.mutate"),
        ),
    )
    assert elevated_scope.json()["error"]["code"] == -32002
    assert elevated_scope.json()["error"]["message"] == "gateway_identity_read_scope_required"


def test_mcp_gateway_workspace_binding_rejects_invalid_configuration(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES", "")
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES", "{invalid")
    client = make_client(engine)

    response = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "initialize"},
        headers=mcp_headers(token, actor="verified-kcpg-human-subject", role="viewer", scopes=("kdo.testing.read",)),
    )
    assert response.json()["error"]["message"] == "mcp_gateway_workspace_bindings_invalid"


def test_mcp_rejects_cross_tenant_identity_substitution(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    client = make_client(engine)

    response = _mcp_request(client, mcp_headers(token, tenant="tenant-2"))
    assert response.json()["error"]["code"] == -32002
    assert response.json()["error"]["message"] == "identity_scope_mismatch"


def test_mcp_rejects_cross_workspace_identity_substitution(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    client = make_client(engine)

    response = _mcp_request(client, mcp_headers(token, workspace="ws-2"))
    assert response.json()["error"]["code"] == -32002
    assert response.json()["error"]["message"] == "identity_scope_mismatch"


def test_mcp_rejects_role_only_actor_registry(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES",
        json.dumps({"mcp@example.test": "operator"}),
    )
    client = make_client(engine)

    response = _mcp_request(client, mcp_headers(token))
    assert response.json()["error"]["code"] == -32001
    assert response.json()["error"]["message"] == "mcp_actor_registry_binding_required"


def test_mcp_cannot_self_assert_role_above_registry_binding(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES",
        json.dumps(
            {
                "mcp@example.test": {
                    "role": "viewer",
                    "tenant_id": "tenant-1",
                    "workspace_id": "ws-1",
                }
            }
        ),
    )
    client = make_client(engine)

    response = _mcp_request(client, mcp_headers(token, role="operator"))
    assert response.json()["error"]["code"] == -32002
    assert (
        response.json()["error"]["message"]
        == "requested_role_exceeds_registered_authority"
    )


def test_mcp_cannot_self_assert_scope_above_registered_role(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    client = make_client(engine)

    headers = mcp_headers(
        token,
        role="viewer",
        scopes=("kdo.testing.read", "kdo.testing.superuser"),
    )
    response = _mcp_request(client, headers)
    assert response.json()["error"]["code"] == -32002
    assert response.json()["error"]["message"] == "scope_exceeds_role_authority"


def test_mcp_fails_closed_when_multi_instance_without_acknowledgement(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_INSTANCE_COUNT", "2")
    monkeypatch.delenv(
        "KDO_SYSTEM_TESTING_MCP_ALLOW_IN_PROCESS_REPLAY_STATE", raising=False
    )
    client = make_client(engine)

    response = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        headers=mcp_headers(token),
    )
    assert (
        response.json()["error"]["message"]
        == "mcp_in_process_replay_state_not_multi_instance_safe"
    )


def test_mcp_multi_instance_allows_explicit_acknowledgement(engine, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_INSTANCE_COUNT", "2")
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_ALLOW_IN_PROCESS_REPLAY_STATE", "true"
    )
    client = make_client(engine)

    response = client.post(
        f"{BASE}/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        headers=mcp_headers(token),
    )
    assert "result" in response.json()


def test_catalog_does_not_expose_integration_endpoints_or_tokens(engine):
    secret = "operator-target-token-value"
    engine.integrations = SubsystemIntegrationAdapter.from_environment(
        environment="staging",
        environ={
            "KDO_SYSTEM_TESTING_TARGET_BACKEND_API_URL": "https://internal.example.test",
            "KDO_SYSTEM_TESTING_TARGET_BACKEND_API_BEARER_TOKEN": secret,
            "KDO_SYSTEM_TESTING_TARGET_ALLOWED_HOSTS": "internal.example.test",
        },
    )
    client = make_client(engine)
    response = client.get(f"{BASE}/catalog")
    assert response.status_code == 200
    body = response.json()
    serialized = json.dumps(body, sort_keys=True)
    assert "internal.example.test" not in serialized
    assert secret not in serialized
    assert "targets" not in body["integrations"]
    assert body["integrations"]["details_route"] == f"{BASE}/integrations"


def test_health_reports_process_local_replay_protection(engine):
    client = make_client(engine)
    response = client.get(f"{BASE}/health")
    assert response.status_code == 200
    posture = response.json()["mcp_replay_protection"]
    assert posture["replay_protection"] == "in_process"
    assert posture["shared_store"] is False
    assert posture["ingress_rate_limiting_required"] is True


def test_readiness_route_reports_durable_single_instance(engine):
    client = make_client(engine)
    response = client.get(f"{BASE}/readiness")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready"
    assert body["deployment_ready"] is True
    assert body["persistence"]["mode"] == "durable_local"
    assert body["persistence"]["shared_across_processes"] is False
    assert body["queued_execution_enabled"] is True
    assert body["certification_enabled"] is True


def test_ephemeral_engine_returns_503_and_mcp_unavailable(tmp_path, monkeypatch):
    token = "api-test-token-0123456789abcdef"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", token)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    ephemeral = KdoSystemTestingEngine(
        db_path=str(tmp_path / "ephemeral-api.db"),
        environment="staging",
        allow_mutation=True,
        sandbox_root=str(tmp_path / "ephemeral-api-sandbox"),
        durable_storage=False,
    )
    try:
        client = make_client(ephemeral)

        readiness = client.get(f"{BASE}/readiness")
        assert readiness.status_code == 200
        assert readiness.json()["status"] == "not_ready"
        assert readiness.json()["persistence"]["mode"] == "ephemeral"

        health = client.get(f"{BASE}/health")
        assert health.status_code == 200
        assert health.json()["status"] == "degraded"

        enqueued = client.post(f"{BASE}/runs", json={"mode": "read_only"})
        assert enqueued.status_code == 503
        assert "ephemeral_storage" in enqueued.json()["detail"]["error"]

        certified = client.post(f"{BASE}/certify", json={})
        assert certified.status_code == 503
        assert "ephemeral_storage" in certified.json()["detail"]["error"]

        diagnostics = client.post(f"{BASE}/diagnostics")
        assert diagnostics.status_code == 200
        assert diagnostics.json()["read_only"] is True

        mcp = client.post(
            f"{BASE}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "kdo_testing_enqueue_run", "arguments": {"mode": "read_only"}},
            },
            headers=mcp_headers(token),
        )
        assert mcp.status_code == 200
        result = mcp.json()["result"]
        assert result["isError"] is True
        assert result["structuredContent"]["error"]["code"] == -32006
        assert "ephemeral_storage" in result["structuredContent"]["error"]["message"]
    finally:
        ephemeral.close()


def test_liveness_registry_and_worker_state(engine):
    client = make_client(engine)
    liveness = client.get(f"{BASE}/liveness")
    assert liveness.status_code == 200
    assert liveness.json()["status"] == "alive"

    registry = client.get(f"{BASE}/registry")
    assert registry.status_code == 200
    assert registry.json()["validation"]["valid"] is True

    worker = client.get(f"{BASE}/worker")
    assert worker.status_code == 200
    assert worker.json()["read_only"] is True
    assert "queue" in worker.json()


def test_discover_labels_live_probes_and_audits_opt_in(engine, monkeypatch):
    monkeypatch.delenv("KDO_SYSTEM_TESTING_LIVE_PROBES", raising=False)
    client = make_client(engine)

    contract_only = client.post(f"{BASE}/discover")
    assert contract_only.status_code == 200
    assert contract_only.json()["live_integration_included"] is False
    assert contract_only.json()["whole_kdo_live_verified"] is False

    with_live = client.post(f"{BASE}/discover?include_live=true")
    assert with_live.status_code == 200
    body = with_live.json()
    assert body["live_integration_included"] is True
    assert body["whole_kdo_live_verified"] is False
    live = [item for item in body["results"] if item["scope"] == "integration"]
    assert live and all(item["status"] == "not_tested" for item in live)
    from services.kdo_system_testing_engine import TestingPrincipal

    principal = TestingPrincipal(
        tenant_id="ws-1",
        workspace_id="ws-1",
        actor_id="operator@example.test",
        role="operator",
    )
    events = engine.list_evidence(principal, run_id="live-probe")
    assert any(item["event_type"] == "live_probe_executed" for item in events)


def test_schedule_lifecycle_and_authorization(engine):
    client = make_client(engine)
    created = client.post(
        f"{BASE}/schedules",
        json={"interval_seconds": 3600, "suite": "local_contract"},
    )
    assert created.status_code == 200
    schedule_id = created.json()["schedule_id"]

    listed = client.get(f"{BASE}/schedules")
    assert listed.status_code == 200
    assert listed.json()["count"] == 1

    paused = client.patch(
        f"{BASE}/schedules/{schedule_id}", json={"enabled": False}
    )
    assert paused.status_code == 200
    assert paused.json()["enabled"] is False

    denied = make_client(engine, operator=False)
    assert denied.post(f"{BASE}/schedules", json={"interval_seconds": 3600}).status_code == 403

    deleted = client.delete(f"{BASE}/schedules/{schedule_id}")
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] is True


def test_worker_pause_resume_and_verify_run(engine):
    client = make_client(engine)
    assert client.post(f"{BASE}/worker/pause", json={"reason": "test"}).status_code == 200
    assert client.get(f"{BASE}/worker").json()["paused"] is True
    assert client.post(f"{BASE}/worker/resume").status_code == 200
    assert client.get(f"{BASE}/worker").json()["paused"] is False

    run = engine.enqueue_run(
        engine._normalize_principal(
            __import__("services.kdo_system_testing_engine", fromlist=["TestingPrincipal"]).TestingPrincipal(
                tenant_id="ws-1", workspace_id="ws-1", actor_id="operator@example.test", role="operator"
            )
        ),
        test_ids=["catalog.uniqueness"],
    )["run"]
    execute = client.post(f"{BASE}/runs/{run['run_id']}/execute", json={})
    assert execute.status_code == 200
    verified = client.get(f"{BASE}/runs/{run['run_id']}/verify")
    assert verified.status_code == 200
    assert verified.json()["outcome"] == "passed"


def test_certification_verify_gate(engine):
    client = make_client(engine)
    certified = client.post(f"{BASE}/certify", json={})
    assert certified.status_code == 200
    manifest = certified.json()
    gate = client.post(f"{BASE}/certify/verify", json={"manifest": manifest})
    assert gate.status_code == 200
    assert gate.json()["allowed"] is True
    tampered = dict(manifest)
    tampered["passed"] = tampered["passed"] + 1
    rejected = client.post(f"{BASE}/certify/verify", json={"manifest": tampered})
    assert rejected.status_code == 200
    assert rejected.json()["allowed"] is False


def test_director_advisory_endpoint_is_read_only(engine):
    client = make_client(engine)
    certified = client.post(f"{BASE}/certify", json={})
    manifest = certified.json()
    advisory = client.post(f"{BASE}/director/advisory", json={"manifest": manifest})
    assert advisory.status_code == 200
    body = advisory.json()
    assert body["outcome"] == "passed"
    assert body["authority"] == "none"
    assert body["can_execute"] is False
    assert body["can_authorize"] is False
    assert body["advisory_only"] is True


def test_system_testing_operator_dependency_resolves_gateway_human_context(monkeypatch):
    """A pre-bound KCPG machine context must not mask its signed human actor."""
    import asyncio
    import routes.kdo_system_testing_routes as module

    machine_context = RequestContext(
        principal_id="kcpg-service",
        workspace_id="machine-workspace",
        role="viewer",
        principal_type="machine",
        auth_method="python_service",
    )
    human_context = RequestContext(
        principal_id="owner-user",
        workspace_id="ws-owner",
        role="owner",
        principal_type="human",
        auth_method="supabase_jwt",
        metadata={"authority_source": "verified_kcpg_hmac"},
    )
    request = type("RequestStub", (), {"state": type("State", (), {"request_context": machine_context})()})()
    calls = {"count": 0}

    async def resolve_signed_human(_request):
        calls["count"] += 1
        return human_context

    monkeypatch.setattr(module, "require_auth_context", resolve_signed_human)
    resolved = asyncio.run(module.require_system_testing_operator(request))
    assert calls["count"] == 1
    assert resolved is human_context
    assert resolved.principal_id == "owner-user"


def test_system_testing_operator_dependency_rejects_viewer():
    import asyncio
    from types import SimpleNamespace
    from routes.kdo_system_testing_routes import require_system_testing_operator

    viewer = RequestContext(
        principal_id="viewer-user", workspace_id="ws-1", role="viewer",
        principal_type="human", auth_method="supabase_jwt",
    )
    async def resolve_viewer(_request):
        return viewer

    import routes.kdo_system_testing_routes as module
    original = module.require_auth_context
    module.require_auth_context = resolve_viewer
    try:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(require_system_testing_operator(SimpleNamespace(state=SimpleNamespace())))
        assert exc.value.status_code == 403
        assert exc.value.detail == "workspace_operator_required"
    finally:
        module.require_auth_context = original
