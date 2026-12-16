from types import SimpleNamespace

import pytest
from starlette.requests import Request

from core.director_workload_identity import WorkloadGrant, WorkloadIdentityError
from services.verification.workload_auth import DirectorVerificationWorkloadAuthenticator


class TokenVerifier:
    def __init__(self, principal):
        self.principal = principal

    def verify(self, token):
        assert token == "signed-access-token"
        return self.principal


class GrantResolver:
    def __init__(self, grant):
        self.grant = grant

    def resolve_active_grant(self, **kwargs):
        assert kwargs == {
            "workspace_id": "ws-1",
            "agent_id": "kdo-director-service",
            "key_thumbprint": "thumbprint-1",
        }
        return self.grant


class DPoPVerifier:
    def __init__(self):
        self.calls = []

    def verify(self, **kwargs):
        self.calls.append(kwargs)


def make_request(method="POST", host="attacker.invalid"):
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "https",
        "server": (host, 443),
        "client": ("127.0.0.1", 1234),
        "root_path": "",
        "path": "/internal/verification/workspaces/ws-1/missions/m1/tasks/t1",
        "raw_path": b"/internal/verification/workspaces/ws-1/missions/m1/tasks/t1",
        "query_string": b"",
        "headers": [
            (b"authorization", b"Bearer signed-access-token"),
            (b"dpop", b"request-proof"),
            (b"host", host.encode()),
        ],
        "path_params": {"workspace_id": "ws-1"},
    }
    return Request(scope)


def make_authenticator(scopes=("verification:request", "verification:read"), grant_scopes=None):
    principal = SimpleNamespace(
        actor_type="agent",
        agent_id="kdo-director-service",
        workspace_id="ws-1",
        environment="production",
        session_id="session-1",
        confirmation_thumbprint="thumbprint-1",
        scopes=frozenset(scopes),
    )
    granted = frozenset(grant_scopes if grant_scopes is not None else scopes)
    grant = WorkloadGrant(
        workspace_id="ws-1",
        agent_id="kdo-director-service",
        session_id="session-1",
        environment="production",
        key_thumbprint="thumbprint-1",
        agent_status="active",
        session_status="active",
        granted_scopes=granted,
    )
    dpop = DPoPVerifier()
    auth = DirectorVerificationWorkloadAuthenticator(
        token_verifier=TokenVerifier(principal),
        grant_resolver=GrantResolver(grant),
        dpop_verifier=dpop,
        expected_service_id="kdo-director-service",
        expected_origin="https://kdo-autonomous-system.onrender.com",
    )
    return auth, dpop


@pytest.mark.asyncio
async def test_verifier_workload_auth_uses_live_grants_and_request_bound_dpop():
    auth, dpop = make_authenticator()

    caller = await auth.authenticate(make_request())

    assert caller.service_id == "kdo-director-service"
    assert caller.workspace_id == "ws-1"
    assert set(caller.scopes) == {"verification:request", "verification:read"}
    assert caller.principal_type == "service"
    assert len(dpop.calls) == 1
    assert dpop.calls[0]["target_uri"] == (
        "https://kdo-autonomous-system.onrender.com"
        "/internal/verification/workspaces/ws-1/missions/m1/tasks/t1"
    )


@pytest.mark.asyncio
async def test_verifier_workload_auth_rejects_unrelated_director_authority():
    auth, dpop = make_authenticator(
        scopes=("verification:request", "director:publish_handoff")
    )

    with pytest.raises(WorkloadIdentityError, match="identity_or_scope_mismatch"):
        await auth.authenticate(make_request())

    assert dpop.calls == []


@pytest.mark.asyncio
async def test_verifier_workload_auth_rejects_scope_missing_from_live_registry():
    auth, dpop = make_authenticator(
        scopes=("verification:request",),
        grant_scopes=(),
    )

    with pytest.raises(WorkloadIdentityError, match="live_registry_grant_required"):
        await auth.authenticate(make_request())

    assert dpop.calls == []


@pytest.mark.asyncio
async def test_verifier_workload_auth_rejects_missing_dpop_proof():
    auth, _ = make_authenticator()
    request = make_request()
    request.scope["headers"] = [
        (key, value) for key, value in request.scope["headers"] if key != b"dpop"
    ]

    with pytest.raises(WorkloadIdentityError, match="credentials_required"):
        await auth.authenticate(request)
