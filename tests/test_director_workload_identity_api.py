import pytest
from types import SimpleNamespace
from datetime import datetime, timezone

from fastapi import HTTPException

from services.director.workload_identity_api import (
    _human_workspace_operator,
    _route_policy,
    WorkloadTokenBody,
)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/missions", "director:read"),
        ("POST", "/workload/resource-nonce", "director:read"),
        ("POST", "/strategic-plans/plan-123/stage", "director:dispatch"),
        ("POST", "/missions/mission-1/orchestration/swarm/assess", "director:swarm"),
        ("POST", "/missions/mission-1/orchestration/worker-wave", "director:swarm"),
    ],
)
def test_workload_route_allowlist(method, path, expected):
    assert _route_policy(method, path) == expected


@pytest.mark.parametrize(
    ("path", "root_path", "expected"),
    [
        ("/director/workload/resource-nonce", "/director", "/workload/resource-nonce"),
        ("/workload/resource-nonce", "/director", "/workload/resource-nonce"),
        ("/workload/resource-nonce", "", "/workload/resource-nonce"),
        ("/director/workload/resource-nonce", "", "/workload/resource-nonce"),
    ],
)
def test_normalize_mounted_workload_route_path(path, root_path, expected):
    from services.director.workload_identity_api import _normalize_workload_route_path

    assert _normalize_workload_route_path(path, root_path) == expected


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/admission/approvals"),
        ("POST", "/admission/approvals/approval-1/revoke"),
        ("POST", "/missions/mission-1/execute"),
        ("POST", "/missions/mission-1/complete"),
        ("POST", "/agents/agent-1/execute"),
        ("POST", "/missions/mission-1/orchestration/swarm/spawn"),
        ("POST", "/missions/mission-1/orchestration/tasks/task-1/assign"),
        ("POST", "/missions/mission-1/orchestration/tasks/task-1/verify"),
        ("POST", "/missions/mission-1/orchestration/worker-waves/wave-1/reconcile"),
        ("POST", "/platform/cognition/authority/mode"),
        ("POST", "/strategic-plans/plan-1/approve"),
        ("POST", "/connectors/facebook/publish"),
        ("DELETE", "/missions/mission-1"),
        ("GET", "/engineering-awareness"),
        ("GET", "/status"),
    ],
)
def test_workload_route_allowlist_denies_unapproved_authority(method, path):
    assert _route_policy(method, path) is None


def test_human_enrollment_requires_verified_owner_or_admin():
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=SimpleNamespace(
                principal_type="human",
                auth_method="supabase_jwt",
                species_privileges=False,
                workspace_id="workspace-a",
                principal_id="human-1",
                role="owner",
            ),
            auth_identity=SimpleNamespace(valid=True),
        )
    )
    assert _human_workspace_operator(request) == ("workspace-a", "human-1")


def test_human_enrollment_accepts_verified_kcpg_signed_admin_context():
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=SimpleNamespace(
                principal_type="human",
                auth_method="supabase_jwt",
                species_privileges=False,
                workspace_id="workspace-a",
                principal_id="human-admin-1",
                role="admin",
                metadata={"authority_source": "verified_kcpg_hmac"},
            ),
            # KCPG service authentication is deliberately replaced by the
            # signed human actor context; no raw auth_identity is attached.
            auth_identity=None,
        )
    )
    assert _human_workspace_operator(request) == ("workspace-a", "human-admin-1")


def test_human_enrollment_accepts_verified_platform_super_admin_for_selected_workspace():
    from core.request_context import RequestContext

    context = RequestContext(
        principal_id="platform-admin-1",
        workspace_id="workspace-a",
        role="viewer",
        platform_role="super_admin",
        principal_type="human",
        auth_method="supabase_jwt",
    )
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=context,
            auth_identity=SimpleNamespace(valid=True),
        )
    )
    assert _human_workspace_operator(request) == ("workspace-a", "platform-admin-1")


def test_human_enrollment_rejects_unverified_platform_super_admin_claim():
    context = SimpleNamespace(
        principal_type="human",
        auth_method="supabase_jwt",
        species_privileges=False,
        workspace_id="workspace-a",
        principal_id="platform-admin-1",
        role="viewer",
        platform_role="super_admin",
        has_permission=lambda _permission: True,
        metadata={"authority_source": "client_supplied"},
    )
    request = SimpleNamespace(
        state=SimpleNamespace(request_context=context, auth_identity=None)
    )
    with pytest.raises(HTTPException) as exc:
        _human_workspace_operator(request)
    assert exc.value.status_code == 403


def test_human_enrollment_rejects_unverified_gateway_metadata():
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=SimpleNamespace(
                principal_type="human",
                auth_method="supabase_jwt",
                species_privileges=False,
                workspace_id="workspace-a",
                principal_id="human-1",
                role="owner",
                metadata={"authority_source": "client_supplied"},
            ),
            auth_identity=None,
        )
    )
    with pytest.raises(HTTPException) as exc:
        _human_workspace_operator(request)
    assert exc.value.status_code == 403


@pytest.mark.parametrize(
    "context",
    [
        SimpleNamespace(principal_type="agent", auth_method="workload_token", species_privileges=False,
                        workspace_id="workspace-a", principal_id="agent-a", role="owner"),
        SimpleNamespace(principal_type="human", auth_method="api_key", species_privileges=False,
                        workspace_id="workspace-a", principal_id="human-1", role="owner"),
        SimpleNamespace(principal_type="human", auth_method="supabase_jwt", species_privileges=False,
                        workspace_id="workspace-a", principal_id="human-1", role="viewer"),
        SimpleNamespace(principal_type="human", auth_method="supabase_jwt", species_privileges=True,
                        workspace_id="workspace-a", principal_id="human-1", role="owner"),
    ],
)
def test_human_enrollment_rejects_non_human_or_insufficient_context(context):
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=context,
            auth_identity=SimpleNamespace(valid=True),
        )
    )
    with pytest.raises(HTTPException) as exc:
        _human_workspace_operator(request)
    assert exc.value.status_code == 403


def test_human_enrollment_rejects_missing_verified_auth_identity():
    request = SimpleNamespace(
        state=SimpleNamespace(
            request_context=SimpleNamespace(
                principal_type="human", auth_method="supabase_jwt",
                species_privileges=False, workspace_id="workspace-a",
                principal_id="human-1", role="owner",
            ),
            auth_identity=None,
        )
    )
    with pytest.raises(HTTPException) as exc:
        _human_workspace_operator(request)
    assert exc.value.status_code == 403



def test_upstash_replay_adapter_uses_only_distributed_atomic_commands():
    from core.director_workload_identity import RedisDPoPReplayStore

    class FakeUpstash:
        mode = "upstash"
        is_available = True

        def __init__(self):
            self.distributed_sets = []
            self.commands = []

        def set_distributed(self, key, value, ex=None, nx=False):
            self.distributed_sets.append((key, value, ex, nx))
            return True

        def _cmd(self, *args):
            self.commands.append(args)
            return {"result": 1}

        def set(self, *args, **kwargs):
            raise AssertionError("local-fallback set() must never be used for DPoP")

    redis = FakeUpstash()
    store = RedisDPoPReplayStore(redis)
    assert store.issue_nonce(
        key_thumbprint="thumbprint", session_id="session-a",
        purpose="issuance", nonce="one-time-nonce", ttl_seconds=60,
    )
    assert len(redis.distributed_sets) == 1
    assert store.consume_nonce_and_claim_proof(
        key_thumbprint="thumbprint", session_id="session-a",
        purpose="issuance", nonce="one-time-nonce", proof_jti="proof-1",
        ttl_seconds=120,
    )
    assert redis.commands and redis.commands[0][0] == "EVAL"
    assert redis.commands[0][2] == "2"


def test_runtime_uses_in_process_vault_backed_issuer(monkeypatch):
    from types import SimpleNamespace
    from services.director import workload_identity_api as module

    class AvailableRedis:
        is_available = True

    repository = object()
    provider = object()
    resolver = object()
    replay_store = object()
    verifier = object()
    issuer = object()
    issuer_kwargs = {}
    possession = object()
    dpop = object()

    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ISSUER", "https://kdo.example/issuer")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AUDIENCE", "kdo-director")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "https://api.example")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "production")
    monkeypatch.setenv("KDO_DIRECTOR_SIGNER_DATABASE_URL", "postgresql://restricted")
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_ISSUER_SERVICE_URL", raising=False)
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_ISSUER_SERVICE_TOKEN", raising=False)

    monkeypatch.setattr(module, "_registry_for_request", lambda _request: repository)
    monkeypatch.setattr(module, "VaultDirectorWorkloadKeyProvider", lambda: provider)
    monkeypatch.setattr(module, "PostgresDirectorWorkloadGrantResolver", lambda repo: resolver)
    monkeypatch.setattr(module, "RedisDPoPReplayStore", lambda redis: replay_store)
    monkeypatch.setattr(module, "WorkloadTokenVerifier", lambda **kwargs: verifier)
    monkeypatch.setattr(
        module, "WorkloadTokenIssuer",
        lambda **kwargs: (issuer_kwargs.update(kwargs) or issuer),
    )
    monkeypatch.setattr(module, "WorkloadKeyPossessionVerifier", lambda store: possession)
    monkeypatch.setattr(module, "DPoPVerifier", lambda store, token_verifier: dpop)

    request = SimpleNamespace(
        scope={},
        app=SimpleNamespace(state=SimpleNamespace(
            kdo_director_workload_runtime=None,
            kdo_director_workload_redis=AvailableRedis(),
        )),
    )
    runtime = module._runtime_for_request(request)

    assert runtime["token_issuer"] is issuer
    assert issuer_kwargs["key_provider"] is provider
    assert issuer_kwargs["key_id"] == module.DIRECTOR_SIGNING_KEY_ID
    assert issuer_kwargs["token_endpoint_uri"] == "https://api.example/workload/token"
    assert issuer_kwargs["possession_verifier"] is possession
    assert runtime["token_verifier"] is verifier
    assert runtime["resolver"] is resolver
    assert runtime["dpop_verifier"] is dpop
    assert runtime["public_origin"] == "https://api.example"
    assert "issuer_service_url" not in runtime
    assert "issuer_service_token" not in runtime


def test_runtime_fails_closed_without_restricted_signer_database_url(monkeypatch):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from services.director import workload_identity_api as module

    class AvailableRedis:
        is_available = True

    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ISSUER", "https://kdo.example/issuer")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AUDIENCE", "kdo-director")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "https://api.example")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "production")
    monkeypatch.delenv("KDO_DIRECTOR_SIGNER_DATABASE_URL", raising=False)
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: object())

    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        kdo_director_workload_runtime=None,
        kdo_director_workload_redis=AvailableRedis(),
    )))
    with pytest.raises(HTTPException) as exc:
        module._runtime_for_request(request)
    assert exc.value.status_code == 503


def test_workload_token_route_issues_locally_without_remote_issuer(monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module

    class LocalIssuer:
        def __init__(self):
            self.calls = []

        def issue(self, **kwargs):
            self.calls.append(kwargs)
            return "header.payload.signature"

    issuer = LocalIssuer()
    principal = SimpleNamespace(
        expires_at=400, issued_at=100, scopes=frozenset({"director:read"})
    )
    runtime = {
        "environment": "production",
        "token_issuer": issuer,
        "token_verifier": SimpleNamespace(verify=lambda token: principal),
    }
    grant = SimpleNamespace(environment="production")
    monkeypatch.setattr(module, "_runtime_for_request", lambda _request: runtime)
    monkeypatch.setattr(module, "_live_grant", lambda *args: grant)

    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post(
        "/workload/token",
        json={
            "workspace_id": "workspace-a",
            "agent_id": "director-a",
            "public_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
            "requested_scopes": ["director:read"],
            "possession_proof": "signed-proof",
        },
    )

    assert response.status_code == 200
    assert response.json()["access_token"] == "header.payload.signature"
    assert len(issuer.calls) == 1
    assert issuer.calls[0]["workspace_id"] == "workspace-a"
    assert issuer.calls[0]["agent_id"] == "director-a"


def test_canonical_director_app_installs_workload_identity_boundary():
    from types import SimpleNamespace

    from services.director.api import create_app

    redis = object()
    app = create_app(SimpleNamespace(VERSION="test"), redis_client=redis)

    # Exercise the actual ASGI route instead of inspecting FastAPI's
    # internal route representation or generating OpenAPI (which also builds
    # unrelated legacy dependency schemas).
    from fastapi.testclient import TestClient

    response = TestClient(app).post(
        "/workload/nonce",
        json={
            "workspace_id": "workspace-test",
            "agent_id": "agent-test",
            "public_jwk": {
                "kty": "OKP",
                "crv": "Ed25519",
                "x": "A" * 43,
            },
        },
    )
    # The endpoint is mounted; absent issuer/registry configuration must fail
    # closed with 503, not fall through to a 404.
    assert response.status_code == 503
    assert app.state.kdo_director_workload_redis is redis
    assert app.state.kdo_director_workload_runtime is None



def test_advisory_swarm_workload_guard_requires_exact_signed_agent_scope():
    from services.director.api import _require_human_or_advisory_swarm_director_context

    context = SimpleNamespace(
        principal_type="agent",
        auth_method="workload_token",
        species_privileges=False,
        workspace_id="workspace-a",
        principal_id="director-agent-a",
        role="operator",
    )
    identity = SimpleNamespace(valid=True)
    principal = SimpleNamespace(
        actor_type="agent",
        agent_id="director-agent-a",
        workspace_id="workspace-a",
        scopes=frozenset({"director:read", "director:swarm"}),
    )
    assert _require_human_or_advisory_swarm_director_context(
        context, identity, principal, "workspace-a"
    ) == "director-agent-a"


@pytest.mark.parametrize(
    "context,identity,principal,workspace",
    [
        (
            SimpleNamespace(principal_type="agent", auth_method="workload_token",
                            species_privileges=False, workspace_id="workspace-b",
                            principal_id="director-agent-a"),
            SimpleNamespace(valid=True),
            SimpleNamespace(actor_type="agent", agent_id="director-agent-a",
                            workspace_id="workspace-b", scopes={"director:swarm"}),
            "workspace-a",
        ),
        (
            SimpleNamespace(principal_type="agent", auth_method="workload_token",
                            species_privileges=False, workspace_id="workspace-a",
                            principal_id="director-agent-a"),
            SimpleNamespace(valid=True),
            SimpleNamespace(actor_type="agent", agent_id="director-agent-a",
                            workspace_id="workspace-a", scopes={"director:read"}),
            "workspace-a",
        ),
        (
            SimpleNamespace(principal_type="agent", auth_method="workload_token",
                            species_privileges=False, workspace_id="workspace-a",
                            principal_id="other-agent"),
            SimpleNamespace(valid=True),
            SimpleNamespace(actor_type="agent", agent_id="director-agent-a",
                            workspace_id="workspace-a", scopes={"director:swarm"}),
            "workspace-a",
        ),
        (
            SimpleNamespace(principal_type="agent", auth_method="workload_token",
                            species_privileges=False, workspace_id="workspace-a",
                            principal_id="director-agent-a"),
            SimpleNamespace(valid=False),
            SimpleNamespace(actor_type="agent", agent_id="director-agent-a",
                            workspace_id="workspace-a", scopes={"director:swarm"}),
            "workspace-a",
        ),
    ],
)
def test_advisory_swarm_workload_guard_fails_closed_on_scope_identity_or_auth_mismatch(
    context, identity, principal, workspace
):
    from services.director.api import _require_human_or_advisory_swarm_director_context

    with pytest.raises(HTTPException) as exc:
        _require_human_or_advisory_swarm_director_context(
            context, identity, principal, workspace
        )
    assert exc.value.status_code == 403


def test_advisory_swarm_workload_guard_preserves_human_operator_path():
    from services.director.api import _require_human_or_advisory_swarm_director_context

    context = SimpleNamespace(
        principal_type="human", auth_method="supabase_jwt",
        species_privileges=False, workspace_id="workspace-a",
        principal_id="human-1", role="owner", platform_role="",
    )
    assert _require_human_or_advisory_swarm_director_context(
        context, SimpleNamespace(valid=True), None, "workspace-a"
    ) == "human-1"



def test_director_identity_provisioning_is_owner_admin_only_and_least_privilege(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module
    captured = {}
    class Repository:
        def create_director_workload_identity(self, **kwargs):
            captured.update(kwargs)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "production")
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: Repository())
    auth_bind_calls = []

    async def bind_verified_gateway_actor(request):
        auth_bind_calls.append(True)
        request.state.request_context = SimpleNamespace(
            principal_type="human",
            auth_method="supabase_jwt",
            species_privileges=False,
            workspace_id="workspace-a",
            principal_id="human-owner",
            role="owner",
            metadata={"authority_source": "verified_kcpg_hmac"},
        )

    monkeypatch.setattr(module, "require_auth_context", bind_verified_gateway_actor)
    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post(
        "/workload/identities/director",
        json={"reason": "Provision bounded Director workload identity"},
    )
    assert response.status_code == 201
    assert auth_bind_calls == [True]
    payload = response.json()
    assert payload["granted_scopes"] == ["director:read", "director:dispatch"]
    assert payload["key_enrolled"] is False and payload["session_created"] is False
    assert payload["swarm_scope_granted"] is False
    assert payload["execution_authority"] is False and payload["publishing_authority"] is False
    identity = captured["identity"]
    assert identity.workspace_id == "workspace-a" and identity.status.value == "active"
    assert set(identity.declared_capabilities) == {"director:read", "director:dispatch"}
    assert captured["actor_id"] == "human-owner" and captured["environment"] == "production"
    assert {p.capability for p in captured["permissions"]} == {"director:read", "director:dispatch"}
    assert all(p.scope == {"environment": "production"} for p in captured["permissions"])


def test_director_identity_provisioning_rejects_missing_reason():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module
    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post("/workload/identities/director", json={"reason": "short"})
    assert response.status_code == 422


def test_workload_key_enrollment_uses_server_environment_when_omitted():
    from services.director.workload_identity_api import WorkloadKeyEnrollmentBody

    body = WorkloadKeyEnrollmentBody(
        agent_id="director-a",
        public_jwk={"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
        reason="Enroll the workspace Director key.",
    )
    assert body.environment is None


def test_initial_workload_nonce_returns_canonical_token_endpoint(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module

    runtime = {
        "public_origin": "https://api.example",
        "environment": "production",
        "replay_store": object(),
        "token_issuer": SimpleNamespace(
            token_endpoint_uri="https://api.example/workload/token"
        ),
    }
    monkeypatch.setattr(module, "_runtime_for_request", lambda _request: runtime)
    monkeypatch.setattr(
        module, "_live_grant",
        lambda *_args: SimpleNamespace(environment="production", session_id="session-a"),
    )
    monkeypatch.setattr(module, "issue_dpop_nonce", lambda *_args, **_kwargs: "one-time-nonce")

    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post(
        "/workload/nonce",
        json={
            "workspace_id": "workspace-a",
            "agent_id": "director-a",
            "public_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
        },
    )
    assert response.status_code == 200
    assert response.json() == {
        "nonce": "one-time-nonce",
        "expires_in": 60,
        "purpose": "issuance",
        "token_endpoint_uri": "https://api.example/workload/token",
    }



def test_director_session_renewal_route_is_verified_owner_only_and_preserves_scopes(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    identity = AgentIdentity(
        agent_id="director-a",
        workspace_id="workspace-a",
        name="Director",
        purpose="Workspace Director",
        agent_class="director",
        version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch"),
        metadata={},
    )
    identity = AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})
    captured = {}

    class Repository:
        def get_agent_identity(self, *, workspace_id, agent_id):
            assert workspace_id == "workspace-a" and agent_id == "director-a"
            return {
                "workspace_id": identity.workspace_id,
                "agent_id": identity.agent_id,
                "name": identity.name,
                "purpose": identity.purpose,
                "agent_class": identity.agent_class,
                "version": identity.version,
                "status": identity.status.value,
                "declared_capabilities": list(identity.declared_capabilities),
                "metadata": {},
                "identity_fingerprint": identity.identity_fingerprint,
            }

        def renew_workload_session(self, **kwargs):
            captured.update(kwargs)
            return {
                "key_id": "wk-existing",
                "session_id": kwargs["session_id"],
                "environment": "production",
                "expires_at": datetime.now(timezone.utc) + timedelta(hours=8),
            }

    async def bind_verified_owner(request):
        request.state.request_context = SimpleNamespace(
            principal_type="human", auth_method="supabase_jwt",
            species_privileges=False, workspace_id="workspace-a",
            principal_id="human-owner", role="owner",
            metadata={"authority_source": "verified_kcpg_hmac"},
        )

    monkeypatch.setattr(module, "require_auth_context", bind_verified_owner)
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: Repository())
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "production")
    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())

    response = TestClient(app).post(
        "/workload/sessions/renew",
        json={
            "agent_id": "director-a",
            "public_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
            "session_ttl_seconds": 28800,
            "reason": "Renew expired Director session",
        },
    )
    assert response.status_code == 201
    payload = response.json()
    assert payload["workspace_id"] == "workspace-a"
    assert payload["agent_id"] == "director-a"
    assert payload["key_id"] == "wk-existing"
    assert payload["key_expires_at"] is None
    assert payload["authority_added"] is False
    assert captured["created_by"] == "human-owner"
    assert captured["session_ttl_seconds"] == 28800
    assert captured["environment"] == "production"


def test_director_session_renewal_requires_reason_and_bounded_ttl():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module

    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    body = {
        "agent_id": "director-a",
        "public_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
        "session_ttl_seconds": 86400,
        "reason": "short",
    }
    response = TestClient(app).post("/workload/sessions/renew", json=body)
    assert response.status_code == 422


def test_director_session_renewal_repository_locks_identity_and_key_and_audits_atomically():
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus
    from services.v71_19_agent_registry_postgres_repository import PostgresAgentRegistryRepository
    from core.director_workload_identity import public_jwk_thumbprint

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    thumbprint = public_jwk_thumbprint(jwk)
    now = datetime.now(timezone.utc)
    key_expiry = now + timedelta(hours=2)
    identity = AgentIdentity(
        agent_id="director-a", workspace_id="workspace-a", name="Director",
        purpose="Workspace Director", agent_class="director", version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch", "director:swarm"),
        metadata={"swarm_authority": "bounded_worker_wave_and_advisory_assessment"},
    )
    identity = AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})
    identity_tuple = (
        identity.workspace_id, identity.agent_id, identity.name, identity.purpose,
        identity.agent_class, identity.version, identity.status.value,
        list(identity.declared_capabilities), dict(identity.metadata), identity.identity_fingerprint,
    )

    class Cursor:
        def __init__(self):
            self.rowcount = 1
            self.current = None
            self.statements = []
            self.session_exists = False
            self.expired_sessions = [("ws-expired-session",)]
            self.inserted_session = None
            self.expired_session_revoked = False

        def execute(self, sql, params=None):
            self.statements.append((sql, params))
            if "FROM public.agent_identities" in sql:
                self.current = ("identity", identity_tuple)
            elif "FROM public.agent_workload_key_bindings" in sql and "FOR UPDATE" in sql:
                self.current = ("keys", [(
                    "wk-existing", thumbprint, jwk, "active", key_expiry, None
                )])
            elif "FROM public.agent_capability_permissions" in sql:
                self.current = ("permissions", [
                    ("director:read", "allow", {"environment": "production"}),
                    ("director:dispatch", "allow", {"environment": "production"}),
                    ("director:swarm", "allow", {"environment": "production"}),
                ])
            elif "UPDATE public.agent_workload_key_bindings" in sql:
                self.key_promoted = True
                self.rowcount = 1
            elif "FROM public.agent_workload_sessions" in sql and "expires_at <= now()" in sql:
                self.current = ("expired", self.expired_sessions)
            elif "UPDATE public.agent_workload_sessions" in sql:
                self.expired_session_revoked = True
                self.rowcount = 1
            elif "FROM public.agent_workload_sessions" in sql and "expires_at > now()" in sql:
                self.current = ("session", ("session-existing", datetime.now(timezone.utc) + timedelta(hours=2), "production") if self.session_exists else None)
            elif "INSERT INTO public.agent_workload_sessions" in sql:
                self.inserted_session = params
                self.rowcount = 1
            elif "INSERT INTO public.agent_workload_identity_audit" in sql:
                self.audit_params = params
                self.rowcount = 1

        def fetchone(self):
            kind, value = self.current
            return value

        def fetchall(self):
            kind, value = self.current
            return value

    cursor = Cursor()

    class Repository(PostgresAgentRegistryRepository):
        @contextmanager
        def _transaction(self, workspace_id):
            assert workspace_id == "workspace-a"
            yield cursor

    repository = object.__new__(Repository)
    result = repository.renew_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=thumbprint, public_jwk=jwk,
        environment="production", session_id="ws-new-session",
        session_ttl_seconds=28800, created_by="human-owner",
        creation_reason="Renew expired Director session",
    )
    assert result["key_id"] == "wk-existing"
    assert result["expires_at"] > key_expiry
    assert cursor.inserted_session[5] > key_expiry
    assert cursor.key_promoted is True
    assert cursor.expired_session_revoked is True
    assert any("SET expires_at = NULL" in sql for sql, _ in cursor.statements)
    assert any("SET revoked_at = now()" in sql and "expires_at <= now()" in sql for sql, _ in cursor.statements)
    assert cursor.audit_params[3] == "Renew expired Director session"
    assert any("FROM public.agent_identities" in sql and "FOR UPDATE" in sql for sql, _ in cursor.statements)
    assert any("FROM public.agent_workload_key_bindings" in sql and "FOR UPDATE" in sql for sql, _ in cursor.statements)
    assert any("INSERT INTO public.agent_workload_identity_audit" in sql for sql, _ in cursor.statements)
    assert any("expires_at > now()" in sql and "revoked_at IS NULL" in sql for sql, _ in cursor.statements)
    assert any("expires_at <= now()" in sql and "FOR UPDATE" in sql for sql, _ in cursor.statements)


def test_director_session_renewal_repository_reuses_existing_live_session_and_promotes_key():
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus
    from services.v71_19_agent_registry_postgres_repository import PostgresAgentRegistryRepository
    from core.director_workload_identity import public_jwk_thumbprint
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    thumbprint = public_jwk_thumbprint(jwk)
    expiry = datetime.now(timezone.utc) + timedelta(days=1)
    identity = AgentIdentity(
        agent_id="director-a", workspace_id="workspace-a", name="Director",
        purpose="Workspace Director", agent_class="director", version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch"), metadata={},
    )
    identity = AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})
    identity_tuple = (
        identity.workspace_id, identity.agent_id, identity.name, identity.purpose,
        identity.agent_class, identity.version, identity.status.value,
        list(identity.declared_capabilities), {}, identity.identity_fingerprint,
    )

    class Cursor:
        rowcount = 1
        def __init__(self):
            self.statements = []
        def execute(self, sql, params=None):
            self.statements.append((sql, params))
            if "FROM public.agent_identities" in sql:
                self.current = identity_tuple
            elif "FROM public.agent_workload_key_bindings" in sql:
                self.current = [("wk-existing", thumbprint, jwk, "active", expiry, None)]
            elif "FROM public.agent_capability_permissions" in sql:
                self.current = [
                    ("director:read", "allow", {"environment": "production"}),
                    ("director:dispatch", "allow", {"environment": "production"}),
                ]
            elif "FROM public.agent_workload_sessions" in sql and "expires_at <= now()" in sql:
                self.current = []
            elif "FROM public.agent_workload_sessions" in sql and "expires_at > now()" in sql:
                self.current = ("session-still-live", expiry, "production")
            elif "INSERT INTO public.agent_workload_identity_audit" in sql:
                self.current = None
            elif "INSERT INTO public.agent_workload_sessions" in sql:
                raise AssertionError("No session insert is permitted when a live session exists")
        def fetchone(self): return self.current
        def fetchall(self): return self.current

    cursor = Cursor()
    class Repository(PostgresAgentRegistryRepository):
        @contextmanager
        def _transaction(self, workspace_id):
            yield cursor
    repository = object.__new__(Repository)

    result = repository.renew_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=thumbprint, public_jwk=jwk,
        environment="production", session_id="ws-new-session",
        session_ttl_seconds=28800, created_by="human-owner",
        creation_reason="Renew expired Director session",
    )
    assert result["session_id"] == "session-still-live"
    assert result["expires_at"] == expiry
    assert result["environment"] == "production"
    assert not any("INSERT INTO public.agent_workload_sessions" in sql for sql, _ in cursor.statements)



@pytest.mark.parametrize("key_status,key_revoked_at,key_expiry_is_past", [
    ("revoked", datetime.now(timezone.utc), False),
    ("active", None, True),
])
def test_director_session_renewal_rejects_revoked_or_expired_key(key_status, key_revoked_at, key_expiry_is_past):
    from contextlib import contextmanager
    from datetime import datetime, timedelta, timezone
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus
    from services.v71_19_agent_registry_postgres_repository import (
        PostgresAgentRegistryRepository, RegistryRecordConflict,
    )
    from core.director_workload_identity import public_jwk_thumbprint

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    thumbprint = public_jwk_thumbprint(jwk)
    expiry = datetime.now(timezone.utc) - timedelta(minutes=1) if key_expiry_is_past else datetime.now(timezone.utc) + timedelta(days=1)
    identity = AgentIdentity(
        agent_id="director-a", workspace_id="workspace-a", name="Director",
        purpose="Workspace Director", agent_class="director", version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch"), metadata={},
    )
    identity = AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})
    identity_tuple = (
        identity.workspace_id, identity.agent_id, identity.name, identity.purpose,
        identity.agent_class, identity.version, identity.status.value,
        list(identity.declared_capabilities), {}, identity.identity_fingerprint,
    )

    class Cursor:
        rowcount = 1
        def execute(self, sql, params=None):
            if "FROM public.agent_identities" in sql:
                self.current = identity_tuple
            elif "FROM public.agent_workload_key_bindings" in sql:
                self.current = [("wk-existing", thumbprint, jwk, key_status, expiry, key_revoked_at)]
            elif "INSERT INTO" in sql:
                raise AssertionError("Invalid key must never create a session or audit")
        def fetchone(self): return self.current
        def fetchall(self): return self.current

    cursor = Cursor()
    class Repository(PostgresAgentRegistryRepository):
        @contextmanager
        def _transaction(self, workspace_id):
            yield cursor
    repository = object.__new__(Repository)

    with pytest.raises(RegistryRecordConflict, match="revoked, expired or mismatched"):
        repository.renew_workload_session(
            workspace_id="workspace-a", agent_id="director-a",
            key_thumbprint=thumbprint, public_jwk=jwk,
            environment="production", session_id="ws-new-session",
            session_ttl_seconds=28800, created_by="human-owner",
            creation_reason="Renew expired Director session",
        )



def test_workload_token_body_accepts_exact_director_swarm_scope_set():
    body = WorkloadTokenBody(
        workspace_id="workspace-a",
        agent_id="director-a",
        public_jwk={"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
        requested_scopes=["director:read", "director:dispatch", "director:swarm"],
        possession_proof="proof",
    )
    assert body.requested_scopes == ["director:read", "director:dispatch", "director:swarm"]


def test_workload_token_body_rejects_more_than_three_scopes():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        WorkloadTokenBody(
            workspace_id="workspace-a",
            agent_id="director-a",
            public_jwk={"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
            requested_scopes=["director:read", "director:dispatch", "director:swarm", "engineering:execute_build"],
            possession_proof="proof",
        )


def test_engineering_session_renewal_challenge_is_machine_key_scoped_not_human_auth(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    thumbprint = module.public_jwk_thumbprint(jwk)
    identity = AgentIdentity(
        agent_id="engineering-worker-a", workspace_id="workspace-a",
        name="Engineering Worker", purpose="Build execution",
        agent_class="engineering_worker", version="1", status=AgentStatus.ACTIVE,
        declared_capabilities=("engineering:execute_build",),
        metadata={"worker_id": "kdo-engineering-worker-primary-01"},
    )
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })

    class Repository:
        def get_workload_grant_records(self, **kwargs):
            assert kwargs == {
                "workspace_id": "workspace-a", "agent_id": "engineering-worker-a",
                "key_thumbprint": thumbprint,
            }
            return {
                "identity": {
                    **identity.__dict__,
                    "status": "active",
                    "declared_capabilities": ["engineering:execute_build"],
                },
                "key": {
                    "status": "active", "key_thumbprint": thumbprint,
                    "public_jwk": jwk, "valid_from": datetime.now(timezone.utc) - timedelta(minutes=1),
                    "expires_at": datetime.now(timezone.utc) + timedelta(days=2),
                    "revoked_at": None,
                },
                "permissions": [{
                    "capability": "engineering:execute_build", "effect": "allow",
                    "scope_json": {"environment": "production"},
                }],
            }

    monkeypatch.setattr(module, "_runtime_for_request", lambda _request: {
        "environment": "production", "public_origin": "https://api.example",
        "replay_store": object(),
    })
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: Repository())
    monkeypatch.setattr(module, "issue_dpop_nonce", lambda *args, **kwargs: "one-time-renewal-nonce")
    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post(
        "/workload/engineering/session-renewal-nonce",
        json={
            "workspace_id": "workspace-a",
            "agent_id": "engineering-worker-a",
            "worker_id": "kdo-engineering-worker-primary-01",
            "public_jwk": jwk,
        },
    )
    assert response.status_code == 200
    assert response.json()["purpose"] == "session_renewal"
    assert response.json()["nonce"] == "one-time-renewal-nonce"
    assert response.json()["renewal_endpoint_uri"] == (
        "https://api.example/workload/engineering/session-renewal"
    )


def test_engineering_session_renewal_challenge_rejects_revoked_key(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    thumbprint = module.public_jwk_thumbprint(jwk)
    identity = AgentIdentity(
        agent_id="engineering-worker-a", workspace_id="workspace-a",
        name="Engineering Worker", purpose="Build execution",
        agent_class="engineering_worker", version="1", status=AgentStatus.ACTIVE,
        declared_capabilities=("engineering:execute_build",),
        metadata={"worker_id": "kdo-engineering-worker-primary-01"},
    )
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })

    class Repository:
        def get_workload_grant_records(self, **kwargs):
            return {
                "identity": {
                    **identity.__dict__,
                    "status": "active",
                    "declared_capabilities": ["engineering:execute_build"],
                },
                "key": {
                    "status": "active", "key_thumbprint": thumbprint,
                    "public_jwk": jwk, "valid_from": datetime.now(timezone.utc) - timedelta(minutes=1),
                    "expires_at": datetime.now(timezone.utc) + timedelta(days=2),
                    "revoked_at": datetime.now(timezone.utc),
                },
                "permissions": [{
                    "capability": "engineering:execute_build", "effect": "allow",
                    "scope_json": {"environment": "production"},
                }],
            }

    monkeypatch.setattr(module, "_runtime_for_request", lambda _request: {
        "environment": "production", "public_origin": "https://api.example",
        "replay_store": object(),
    })
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: Repository())
    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post(
        "/workload/engineering/session-renewal-nonce",
        json={
            "workspace_id": "workspace-a",
            "agent_id": "engineering-worker-a",
            "worker_id": "kdo-engineering-worker-primary-01",
            "public_jwk": jwk,
        },
    )
    assert response.status_code == 403


def test_workload_rejection_log_code_is_bounded_and_never_accepts_arbitrary_text():
    from core.director_workload_identity import WorkloadIdentityError
    from services.director.workload_identity_api import _safe_workload_rejection_code

    assert _safe_workload_rejection_code(
        WorkloadIdentityError("workload_possession_nonce_invalid_or_proof_replayed")
    ) == "workload_possession_nonce_invalid_or_proof_replayed"
    assert _safe_workload_rejection_code(
        WorkloadIdentityError("proof=do-not-log-this")
    ) == "unclassified_workload_identity_error"
    assert _safe_workload_rejection_code(
        WorkloadIdentityError("x" * 500)
    ) == "unclassified_workload_identity_error"


def test_advisory_swarm_workload_guard_rejects_agent_context_without_verified_principal():
    from services.director.api import _require_human_or_advisory_swarm_director_context

    context = SimpleNamespace(
        principal_type="agent",
        auth_method="workload_token",
        species_privileges=False,
        workspace_id="workspace-a",
        principal_id="director-agent-a",
        role="operator",
    )
    with pytest.raises(HTTPException) as exc:
        _require_human_or_advisory_swarm_director_context(
            context, SimpleNamespace(valid=True), None, "workspace-a"
        )
    assert exc.value.status_code == 403


def test_director_in_process_client_derives_public_key_without_exposing_private_jwk():
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, NoEncryption
    from services.director_workload_identity_client import DirectorWorkloadClient

    private = Ed25519PrivateKey.generate()
    seed = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    encoded = base64.urlsafe_b64encode(seed).rstrip(b"=").decode("ascii")
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id="workspace-a",
        agent_id="director-agent-a",
        private_key_b64=encoded,
    )
    assert set(client.public_jwk) == {"kty", "crv", "x"}
    assert client.public_jwk["kty"] == "OKP"
    assert client.public_jwk["crv"] == "Ed25519"
    assert len(client.public_jwk["x"]) == 43


def test_runtime_director_key_enrollment_is_owner_authorized_and_never_returns_private_key(monkeypatch):
    from datetime import datetime, timedelta, timezone
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from services.director import workload_identity_api as module
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    agent_id = "director-runtime-test"
    workspace_id = "workspace-a"
    identity = AgentIdentity(
        agent_id=agent_id, workspace_id=workspace_id, name="Director",
        purpose="Workspace Director", agent_class="director", version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch", "director:swarm"),
        metadata={},
    )
    identity = AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})
    private_key = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    public_jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    grant = SimpleNamespace(
        workspace_id=workspace_id, agent_id=agent_id, environment="production",
        agent_status="active", session_status="active", session_id="session-a",
        key_thumbprint="thumb-a",
        granted_scopes=frozenset({"director:read", "director:dispatch", "director:swarm"}),
    )
    expiry = datetime.now(timezone.utc) + timedelta(hours=8)

    class Repository:
        def get_agent_identity(self, *, workspace_id, agent_id):
            assert workspace_id == 'workspace-a' and agent_id == 'director-runtime-test'
            return {
                "workspace_id": identity.workspace_id, "agent_id": identity.agent_id,
                "name": identity.name, "purpose": identity.purpose,
                "agent_class": identity.agent_class, "version": identity.version,
                "status": identity.status.value,
                "declared_capabilities": list(identity.declared_capabilities),
                "metadata": {}, "identity_fingerprint": identity.identity_fingerprint,
            }

        def get_workload_grant_records(self, **kwargs):
            return {
                "key": {"key_id": "runtime-key-1"},
                "sessions": [{"session_id": "session-a", "expires_at": expiry}],
            }

    class KeyProvider:
        def signing_key(self, kid):
            assert kid == module.DIRECTOR_SIGNING_KEY_ID
            return object()

    class TokenIssuer:
        key_provider = KeyProvider()
        token_endpoint_uri = "https://api.example/director/workload/token"

        def issue(self, **kwargs):
            assert kwargs["workspace_id"] == workspace_id
            assert kwargs["agent_id"] == agent_id
            assert kwargs["possession_proof"] == "backend-signed-proof"
            return "short-lived-token"

    principal = SimpleNamespace(
        workspace_id=workspace_id, agent_id=agent_id, session_id="session-a",
        confirmation_thumbprint="thumb-a",
        scopes=frozenset({"director:read", "director:dispatch", "director:swarm"}),
    )
    runtime = {
        "environment": "production", "resolver": SimpleNamespace(resolve_active_grant=lambda **_: grant),
        "token_issuer": TokenIssuer(), "token_verifier": SimpleNamespace(verify=lambda token: principal),
        "replay_store": object(),
    }

    async def bind_owner(request):
        request.state.request_context = SimpleNamespace(
            principal_type="human", auth_method="supabase_jwt",
            species_privileges=False, workspace_id=workspace_id,
            principal_id="owner-a", role="owner",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)

    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "production")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", agent_id)
    monkeypatch.setattr(module, "require_auth_context", bind_owner)
    monkeypatch.setattr(module, "_human_workspace_operator", lambda _request: (workspace_id, "owner-a"))
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: Repository())
    monkeypatch.setattr(module, "_runtime_for_request", lambda _request: runtime)
    monkeypatch.setattr(module, "public_jwk_thumbprint", lambda _jwk: "thumb-a")
    monkeypatch.setattr(module, "issue_dpop_nonce", lambda *_args, **_kwargs: "one-time-nonce")
    monkeypatch.setattr(
        "services.director.runtime_agent_proof_key.load_runtime_director_proof_key",
        lambda: (private_key, public_jwk),
    )
    monkeypatch.setattr(
        "services.director.runtime_agent_proof_key.create_runtime_possession_proof",
        lambda *_args, **_kwargs: "backend-signed-proof",
    )

    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post(
        "/workload/runtime-key/enroll-and-verify",
        json={"reason": "Verify backend-held Director proof key"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["runtime_key_custody"] == "backend_secret"
    assert payload["dpop_possession_verified"] is True
    assert payload["vault_signer_verified"] is True
    assert payload["token_discarded"] is True
    assert payload["key_thumbprint"] == "thumb-a"
    assert payload["key_id"] == "runtime-key-1"
    assert payload["session_expires_at"] == expiry.isoformat()
    assert payload["execution_authority"] is False
    assert payload["publishing_authority"] is False
    assert "private_key" not in payload and "access_token" not in payload
