"""Transport authentication for the KDO MCP bridge.

The KCPG gateway forwards MCP requests with a dedicated bearer token plus an
HMAC identity envelope that is not a SpeciesAuth credential. These tests prove
the outer ``RequestContextMiddleware`` is skipped only for the exact MCP POST
and that the route's own adapter remains the authentication boundary.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from middleware.request_context_middleware import (
    KDO_MCP_TRANSPORT_PATH,
    RequestContextMiddleware,
    _is_kdo_mcp_transport,
)
from routes.kdo_system_testing_routes import router
from services.kdo_system_testing_engine import KdoSystemTestingEngine

MCP_PATH = KDO_MCP_TRANSPORT_PATH
MCP_TEST_SECRET = "test-only-mcp-identity-secret-at-least-32-bytes"
# Deliberately not a SpeciesAuth-shaped credential (no eyJ/KDO_API_/kny_/kz_
# prefix), so the real SpeciesAuth rejects it instead of probing Supabase.
MCP_TEST_TOKEN = "test-only-dedicated-mcp-bridge-token"
GATEWAY_WORKSPACES = {"ws-1": "tenant-1"}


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


def make_client(engine) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.state.kdo_system_testing_engine = engine
    app.add_middleware(RequestContextMiddleware)
    return TestClient(app)


def configure_gateway(monkeypatch, *, workspaces=None) -> None:
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_TOKEN", MCP_TEST_TOKEN)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_SIGNING_SECRET", MCP_TEST_SECRET)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_ACTOR_ROLES", "")
    monkeypatch.setenv(
        "KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES",
        json.dumps(GATEWAY_WORKSPACES if workspaces is None else workspaces),
    )


def mcp_headers(
    *,
    token=MCP_TEST_TOKEN,
    tenant="tenant-1",
    workspace="ws-1",
    actor="verified-kcpg-human-subject",
    role="viewer",
    scopes=("kdo.testing.read",),
    timestamp=None,
    nonce=None,
    signing_secret=MCP_TEST_SECRET,
):
    scopes_csv = ",".join(scopes)
    timestamp = str(int(time.time() * 1000)) if timestamp is None else str(timestamp)
    nonce = uuid.uuid4().hex if nonce is None else nonce
    canonical = "|".join((tenant, workspace, actor, role, scopes_csv, timestamp, nonce))
    signature = hmac.new(
        signing_secret.encode(), canonical.encode(), hashlib.sha256
    ).hexdigest()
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


def mcp_post(client, headers, *, request_id=1, method="initialize"):
    return client.post(
        MCP_PATH,
        json={"jsonrpc": "2.0", "id": request_id, "method": method},
        headers=headers,
    )


def _error_message(response) -> str:
    return response.json()["error"]["message"]


def test_exact_post_reaches_adapter_without_species_auth_credentials(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    response = mcp_post(client, mcp_headers())

    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "kdo-system-testing"
    assert response.headers.get("X-Correlation-ID")

    # The dedicated bridge token is not a SpeciesAuth credential: the same
    # Authorization header on any other route is rejected by the middleware.
    sibling = client.get(
        "/api/v1/kdo/system-testing/catalog",
        headers={"Authorization": f"Bearer {MCP_TEST_TOKEN}"},
    )
    assert sibling.status_code == 401
    assert sibling.json()["detail"] == "Invalid credentials"


def test_missing_bearer_fails_closed_inside_adapter(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    headers = mcp_headers()
    headers.pop("Authorization")
    response = mcp_post(client, headers)

    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32001
    assert _error_message(response) == "bearer_token_required"


def test_invalid_bearer_fails_closed_inside_adapter(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    response = mcp_post(client, mcp_headers(token="not-the-dedicated-token"))

    assert response.status_code == 200
    assert _error_message(response) == "invalid_bearer_token"


def test_invalid_signature_fails_closed_inside_adapter(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    headers = mcp_headers()
    headers["X-KDO-MCP-Signature"] = "0" * 64
    response = mcp_post(client, headers)

    assert response.status_code == 200
    assert _error_message(response) == "invalid_identity_signature"


def test_stale_timestamp_fails_closed_inside_adapter(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    stale = int(time.time() * 1000) - 600_000
    response = mcp_post(client, mcp_headers(timestamp=stale))

    assert response.status_code == 200
    assert _error_message(response) == "expired_identity_envelope"


def test_replayed_nonce_fails_closed_inside_adapter(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    headers = mcp_headers()
    first = mcp_post(client, headers, request_id=1)
    replay = mcp_post(client, headers, request_id=2)

    assert first.status_code == 200
    assert "result" in first.json()
    assert replay.status_code == 200
    assert _error_message(replay) == "replayed_identity_envelope"


def test_missing_workspace_binding_fails_closed(engine, monkeypatch):
    configure_gateway(monkeypatch, workspaces={})
    client = make_client(engine)

    response = mcp_post(client, mcp_headers())

    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32001
    assert _error_message(response) == "mcp_actor_registry_not_configured"


def test_invalid_workspace_binding_fails_closed(engine, monkeypatch):
    configure_gateway(monkeypatch)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_MCP_GATEWAY_WORKSPACES", "{not-json")
    client = make_client(engine)

    response = mcp_post(client, mcp_headers())

    assert response.status_code == 200
    assert response.json()["error"]["code"] == -32001
    assert _error_message(response) == "mcp_gateway_workspace_bindings_invalid"


def test_unbound_workspace_and_cross_tenant_fail_closed(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    unbound = mcp_post(client, mcp_headers(workspace="ws-2"), request_id=1)
    assert unbound.status_code == 200
    assert _error_message(unbound) == "actor_not_registered"

    cross_tenant = mcp_post(client, mcp_headers(tenant="tenant-2"), request_id=2)
    assert cross_tenant.status_code == 200
    assert cross_tenant.json()["error"]["code"] == -32002
    assert _error_message(cross_tenant) == "identity_scope_mismatch"


def test_missing_identity_envelope_fails_closed(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    headers = mcp_headers()
    headers.pop("X-KDO-MCP-Tenant-Id")
    response = mcp_post(client, headers)

    assert response.status_code == 200
    assert _error_message(response) == "identity_envelope_required"


def test_get_and_sibling_paths_remain_under_species_auth(engine, monkeypatch):
    configure_gateway(monkeypatch)
    client = make_client(engine)

    get_same_path = client.get(MCP_PATH, headers=mcp_headers())
    assert get_same_path.status_code == 401

    post_sibling = client.post(
        "/api/v1/kdo/system-testing/mcp/extra", json={}, headers=mcp_headers()
    )
    assert post_sibling.status_code == 401

    post_worker_route = client.post(
        "/api/v1/kdo/system-testing/worker/pause", json={}, headers=mcp_headers()
    )
    assert post_worker_route.status_code == 401

    get_catalog = client.get("/api/v1/kdo/system-testing/catalog")
    assert get_catalog.status_code == 401
    assert get_catalog.json()["detail"] == "Authentication required"


@pytest.mark.parametrize(
    "case",
    [
        SimpleNamespace(method="POST", url=SimpleNamespace(path=MCP_PATH)),
        SimpleNamespace(method="post", url=SimpleNamespace(path=MCP_PATH)),
    ],
)
def test_transport_helper_accepts_only_exact_post(case):
    assert _is_kdo_mcp_transport(case) is True


@pytest.mark.parametrize(
    "case",
    [
        SimpleNamespace(method="GET", url=SimpleNamespace(path=MCP_PATH)),
        SimpleNamespace(method="PUT", url=SimpleNamespace(path=MCP_PATH)),
        SimpleNamespace(method="OPTIONS", url=SimpleNamespace(path=MCP_PATH)),
        SimpleNamespace(method="POST", url=SimpleNamespace(path=MCP_PATH + "/")),
        SimpleNamespace(method="POST", url=SimpleNamespace(path=MCP_PATH + "/extra")),
        SimpleNamespace(method="POST", url=SimpleNamespace(path="/api/v1/kdo/system-testing/worker/pause")),
        SimpleNamespace(method="POST", url=SimpleNamespace(path="/api/v1/kdo/system-testing")),
        SimpleNamespace(method="POST", url=SimpleNamespace(path="/api/v1/kdo/system-testing/mcpx")),
        SimpleNamespace(method="POST", url=None),
    ],
)
def test_transport_helper_rejects_any_other_method_or_path(case):
    assert _is_kdo_mcp_transport(case) is False
