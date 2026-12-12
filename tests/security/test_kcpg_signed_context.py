from __future__ import annotations

import hashlib
import hmac
import time
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core.request_context import RequestContext
from core.security.deps import _bind_verified_gateway_human_context


class FakeRequest:
    def __init__(self, headers):
        self.headers = headers
        self.state = SimpleNamespace()


def signed_headers(secret, workspace="ws-test", actor="owner-1", role="owner", age_ms=0, platform_role="", workload_htu=None):
    timestamp = str(int(time.time() * 1000) - age_ms)
    request_id = "req-test-1"
    canonical_parts = [timestamp, request_id, workspace, actor, role, platform_role]
    if workload_htu is not None:
        canonical_parts.append(workload_htu)
    canonical = "|".join(canonical_parts)
    signature = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    headers = {
        "x-kcpg-context-timestamp": timestamp,
        "x-kcpg-context-request-id": request_id,
        "x-kcpg-context-workspace-id": workspace,
        "x-kcpg-context-actor-id": actor,
        "x-kcpg-context-actor-role": role,
        "x-kcpg-context-platform-role": platform_role,
        "x-kcpg-context-signature": signature,
        "X-Workspace-ID": workspace,
    }
    if workload_htu is not None:
        headers["x-kcpg-context-workload-htu"] = workload_htu
    return headers


def machine_context():
    return RequestContext(
        principal_id="gateway-service",
        workspace_id="ws-test",
        role="species",
        species_privileges=True,
        principal_type="machine",
        auth_method="species_api_key",
    )


def test_valid_signed_context_binds_human_owner(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    request = FakeRequest(signed_headers(secret))
    result = _bind_verified_gateway_human_context(request, machine_context(), "req-test-1")
    assert result is not None
    assert result.principal_id == "owner-1"
    assert result.workspace_id == "ws-test"
    assert result.role == "owner"
    assert result.principal_type == "human"
    assert result.auth_method == "supabase_jwt"
    assert result.species_privileges is False


def test_invalid_signature_is_rejected(monkeypatch):
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", "test-kcpg-context-secret-that-is-long-enough")
    headers = signed_headers("test-kcpg-context-secret-that-is-long-enough")
    headers["x-kcpg-context-signature"] = "0" * 64
    with pytest.raises(HTTPException) as exc:
        _bind_verified_gateway_human_context(FakeRequest(headers), machine_context(), "req-test-1")
    assert exc.value.status_code == 403


def test_expired_context_is_rejected(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    headers = signed_headers(secret, age_ms=300001)
    with pytest.raises(HTTPException) as exc:
        _bind_verified_gateway_human_context(FakeRequest(headers), machine_context(), "req-test-1")
    assert exc.value.status_code == 403


def test_unsigned_machine_request_does_not_become_human():
    result = _bind_verified_gateway_human_context(FakeRequest({"X-Workspace-ID": "ws-test"}), machine_context(), "")
    assert result is None


def test_non_species_identity_cannot_be_overridden(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    human = RequestContext(principal_id="human-1", workspace_id="ws-test", role="owner", principal_type="human", auth_method="supabase_jwt")
    result = _bind_verified_gateway_human_context(FakeRequest(signed_headers(secret)), human, "")
    assert result is None


def test_valid_signed_platform_super_admin_context_preserves_platform_grant(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    request = FakeRequest(signed_headers(secret, platform_role="super_admin"))
    result = _bind_verified_gateway_human_context(request, machine_context(), "req-test-1")
    assert result is not None
    assert result.platform_role == "super_admin"
    assert result.has_permission("platform:control_plane:access") is True
    assert result.workspace_id == "ws-test"


def test_unrecognized_signed_platform_role_is_rejected(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    headers = signed_headers(secret, platform_role="platform_admin")
    with pytest.raises(HTTPException) as exc:
        _bind_verified_gateway_human_context(FakeRequest(headers), machine_context(), "req-test-1")
    assert exc.value.status_code == 403


def test_legacy_signed_context_without_platform_role_remains_workspace_scoped(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    headers = signed_headers(secret)
    headers.pop("x-kcpg-context-platform-role")
    timestamp = headers["x-kcpg-context-timestamp"]
    canonical = "|".join((timestamp, headers["x-kcpg-context-request-id"], headers["x-kcpg-context-workspace-id"], headers["x-kcpg-context-actor-id"], headers["x-kcpg-context-actor-role"]))
    headers["x-kcpg-context-signature"] = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    result = _bind_verified_gateway_human_context(FakeRequest(headers), machine_context(), "req-test-1")
    assert result is not None
    assert result.platform_role == ""
    assert result.has_permission("platform:control_plane:access") is False


def test_signed_platform_super_admin_with_selected_workspace_uses_platform_supervisor_scope():
    from services.director.api import _is_platform_supervisor_scope

    context = RequestContext(
        principal_id="platform-admin-1",
        workspace_id="ws-selected",
        role="owner",
        platform_role="super_admin",
        principal_type="human",
        auth_method="supabase_jwt",
    )
    assert _is_platform_supervisor_scope(context) is True


def test_workspace_owner_without_platform_grant_remains_workspace_scoped():
    from services.director.api import _is_platform_supervisor_scope

    context = RequestContext(
        principal_id="workspace-owner-1",
        workspace_id="ws-selected",
        role="owner",
        principal_type="human",
        auth_method="supabase_jwt",
    )
    assert _is_platform_supervisor_scope(context) is False



def test_signed_workload_target_is_bound_to_kcpg_hmac_context(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    htu = "https://gateway.example/api/v1/commands/director.mission.runtime.swarm.assess"
    request = FakeRequest(signed_headers(secret, workload_htu=htu))
    result = _bind_verified_gateway_human_context(request, machine_context(), "req-test-1")
    assert result is not None
    assert request.state.director_workload_htu == htu


def test_tampered_workload_target_or_non_swarm_target_is_rejected(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    htu = "https://gateway.example/api/v1/commands/director.mission.runtime.swarm.assess"
    headers = signed_headers(secret, workload_htu=htu)
    headers["x-kcpg-context-workload-htu"] = "https://gateway.example/api/v1/commands/director.task.approve"
    with pytest.raises(HTTPException) as exc:
        _bind_verified_gateway_human_context(FakeRequest(headers), machine_context(), "req-test-1")
    assert exc.value.status_code == 403

    bad = "https://gateway.example/api/v1/commands/director.task.approve"
    with pytest.raises(HTTPException) as exc:
        _bind_verified_gateway_human_context(
            FakeRequest(signed_headers(secret, workload_htu=bad)),
            machine_context(),
            "req-test-1",
        )
    assert exc.value.status_code == 403


def gateway_service_context():
    return RequestContext(
        principal_id="gateway-service",
        workspace_id="ws-test",
        role="viewer",
        species_privileges=False,
        principal_type="machine",
        auth_method="python_service",
    )


def test_valid_signed_context_binds_human_from_prebound_gateway_service(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    request = FakeRequest(signed_headers(secret, platform_role="super_admin"))
    result = _bind_verified_gateway_human_context(request, gateway_service_context(), "req-test-1")
    assert result is not None
    assert result.principal_id == "owner-1"
    assert result.workspace_id == "ws-test"
    assert result.principal_type == "human"
    assert result.platform_role == "super_admin"
    assert result.metadata["authority_source"] == "verified_kcpg_hmac"


def test_prebound_non_gateway_machine_cannot_be_overridden(monkeypatch):
    secret = "test-kcpg-context-secret-that-is-long-enough"
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", secret)
    context = RequestContext(
        principal_id="worker-1", workspace_id="ws-test", role="operator",
        principal_type="machine", auth_method="workspace_token",
    )
    result = _bind_verified_gateway_human_context(
        FakeRequest(signed_headers(secret, platform_role="super_admin")), context, "req-test-1"
    )
    assert result is None
