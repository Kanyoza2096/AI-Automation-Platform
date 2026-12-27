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
    ("path", "root_path", "expected"),
    [
        ("/workload/session-renewal", "", ""),
        ("/director/workload/session-renewal", "", "/director"),
        ("/director/workload/session-renewal", "/director", "/director"),
        ("/api/director/workload/session-renewal", "/api/director", "/api/director"),
        ("/other/workload/session-renewal", "", ""),
    ],
)
def test_external_mount_prefix_matches_gateway_and_mount_forms(path, root_path, expected):
    from services.director.workload_identity_api import _external_mount_prefix

    class Request:
        scope = {"root_path": root_path}
        url = SimpleNamespace(path=path)

    assert _external_mount_prefix(Request()) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2026-12-14T10:00:00Z", datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)),
        ("2026-12-14T10:00:00+02:00", datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)),
        (datetime(2026, 12, 14, 10, 0), datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)),
        ("not-a-timestamp", None),
        (None, None),
    ],
)
def test_workload_timestamp_normalization(value, expected):
    from services.director.workload_identity_api import _as_utc_datetime

    assert _as_utc_datetime(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"environment": "production"}, {"environment": "production"}),
        ('{"environment": "production"}', {"environment": "production"}),
        ('["production"]', None),
        ("not-json", None),
        (None, None),
    ],
)
def test_workload_json_object_normalization(value, expected):
    from services.director.workload_identity_api import _json_object

    assert _json_object(value) == expected


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/missions", "director:read"),
        ("POST", "/workload/resource-nonce", "director:read"),
        ("POST", "/strategic-plans/plan-123/stage", "director:dispatch"),
        ("POST", "/missions/mission-1/orchestration/swarm/assess", "director:swarm"),
        ("POST", "/missions/mission-1/orchestration/worker-wave", "director:swarm"),
        ("POST", "/missions/mission-1/orchestration/advisory/finalize", "director:swarm"),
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
        ("POST", "/missions/mission-1/orchestration/advisory/finalize/extra"),
        ("POST", "/missions/mission-1/orchestration/advisory/finalize/approve"),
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



def test_publish_handoff_route_requires_its_dedicated_scope():
    from services.director.workload_identity_api import _route_policy

    assert _route_policy("POST", "/missions/mission-a/orchestration/publish/handoff") == "director:publish_handoff"
    assert _route_policy("POST", "/missions/mission-a/orchestration/advisory/finalize") == "director:swarm"
    assert _route_policy("GET", "/missions/mission-a/orchestration/publish/handoff") is None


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


def test_director_publish_handoff_guard_requires_its_own_scope():
    from fastapi import HTTPException
    from services.director.api import _require_director_publish_handoff_context

    context = SimpleNamespace(principal_type="agent", auth_method="workload_token",
        species_privileges=False, workspace_id="workspace-a",
        principal_id="director-agent-a", role="operator")
    identity = SimpleNamespace(valid=True)
    swarm_only = SimpleNamespace(actor_type="agent", agent_id="director-agent-a",
        workspace_id="workspace-a", scopes=frozenset({"director:swarm"}))
    with pytest.raises(HTTPException) as exc:
        _require_director_publish_handoff_context(context, identity, swarm_only, "workspace-a")
    assert exc.value.status_code == 403

    publish = SimpleNamespace(actor_type="agent", agent_id="director-agent-a",
        workspace_id="workspace-a", scopes=frozenset({"director:read", "director:publish_handoff"}))
    assert _require_director_publish_handoff_context(context, identity, publish, "workspace-a") == "director-agent-a"


def test_director_publish_handoff_guard_rejects_cross_workspace_and_unverified_identity():
    from fastapi import HTTPException
    from services.director.api import _require_director_publish_handoff_context

    context = SimpleNamespace(principal_type="agent", auth_method="workload_token",
        species_privileges=False, workspace_id="workspace-a",
        principal_id="director-agent-a", role="operator")
    principal = SimpleNamespace(actor_type="agent", agent_id="director-agent-a",
        workspace_id="workspace-b", scopes=frozenset({"director:publish_handoff"}))
    with pytest.raises(HTTPException) as exc:
        _require_director_publish_handoff_context(context, SimpleNamespace(valid=True), principal, "workspace-a")
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        _require_director_publish_handoff_context(context, SimpleNamespace(valid=False), principal, "workspace-a")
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
    from services.v71_1_agent_identity import AgentIdentity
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
        declared_capabilities=(
            "director:read", "director:dispatch", "director:swarm",
            "director:publish_handoff", "verification:request", "verification:read",
        ),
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


def test_workload_token_body_rejects_more_than_four_scopes():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        WorkloadTokenBody(
            workspace_id="workspace-a",
            agent_id="director-a",
            public_jwk={"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
            requested_scopes=["director:read", "director:dispatch", "director:swarm", "director:publish_handoff", "engineering:execute_build"],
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
                    "workspace_id": "workspace-a", "agent_id": "engineering-worker-a",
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
                    "workspace_id": "workspace-a", "agent_id": "engineering-worker-a",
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


def test_runtime_enrollment_scopes_are_narrow_and_fail_closed():
    from fastapi import HTTPException
    from services.director.workload_identity_api import _runtime_enrollment_scopes

    existing_grants = {
        "director:read", "director:dispatch", "director:swarm",
        "director:publish_handoff", "verification:request", "verification:read",
    }
    assert _runtime_enrollment_scopes(existing_grants) == frozenset({
        "director:read", "director:dispatch", "director:swarm",
    })

    for missing in ("director:read", "director:dispatch"):
        with pytest.raises(HTTPException) as exc:
            _runtime_enrollment_scopes(existing_grants - {missing})
        assert exc.value.status_code == 403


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
        # These six grants already exist on the identity. Enrollment must mint
        # only the three bounded runtime scopes without altering those grants.
        granted_scopes=frozenset({
            "director:read", "director:dispatch", "director:swarm",
            "director:publish_handoff", "verification:request", "verification:read",
        }),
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
            assert kwargs["requested_scopes"] == [
                "director:dispatch", "director:read", "director:swarm",
            ]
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
    assert payload["granted_scopes"] == ["director:dispatch", "director:read", "director:swarm"]
    assert payload["execution_authority"] is False
    assert payload["publishing_authority"] is False
    assert "private_key" not in payload and "access_token" not in payload


def _director_self_renewal_repository(*, identity=None, key_expiry=None, key_status="active",
                                      key_revoked=None, key_valid_from=None, permissions=None,
                                      live=None, expired=None, key_rows=None):
    from contextlib import contextmanager
    from services.v71_19_agent_registry_postgres_repository import PostgresAgentRegistryRepository

    identity = identity or _director_identity()
    identity_tuple = (
        identity.workspace_id, identity.agent_id, identity.name, identity.purpose,
        identity.agent_class, identity.version, identity.status.value,
        list(identity.declared_capabilities), dict(identity.metadata),
        identity.identity_fingerprint,
    )
    if permissions is None:
        permissions = [
            (capability, "allow", {"environment": "production"})
            for capability in identity.declared_capabilities
        ]
    if key_valid_from is None:
        key_valid_from = _dt.now(_tz.utc) - _td(minutes=1)
    if key_rows is None:
        key_rows = [(
            "wk-runtime", _records(jwk={"kty": "OKP", "crv": "Ed25519", "x": "A" * 43})["key"]["key_thumbprint"],
            {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}, key_status,
            key_valid_from, key_expiry, key_revoked,
        )]

    class Cursor:
        def __init__(self):
            self.rowcount = 1
            self.current = ("all", [])
            self.statements = []
            self.inserted_session = None
            self.audit = []
            self.retired = []
            self.extended = []
            self.live_state = live if isinstance(live, list) else None

        def execute(self, sql, params=None):
            self.statements.append((sql, params))
            if "FROM public.agent_identities" in sql:
                self.current = ("one", identity_tuple)
            elif "FROM public.agent_workload_key_bindings" in sql:
                self.current = ("all", list(key_rows))
            elif "FROM public.agent_capability_permissions" in sql:
                self.current = ("all", list(permissions))
            elif "FROM public.agent_workload_sessions" in sql and "expires_at > now()" in sql:
                self.current = ("all", list(live or []))
            elif "FROM public.agent_workload_sessions" in sql and "expires_at <= now()" in sql:
                self.current = ("all", [(sid,) for sid in (expired or [])])
            elif "UPDATE public.agent_workload_sessions" in sql:
                if "SET expires_at" in sql:
                    self.extended.append(params)
                    if self.live_state is not None and len(self.live_state) == 1:
                        self.live_state[0] = (params[3], params[0], params[5])
                else:
                    self.retired.append(params)
                self.rowcount = 1
            elif "INSERT INTO public.agent_workload_sessions" in sql:
                self.inserted_session = params
                self.rowcount = 1
            elif "INSERT INTO public.agent_workload_identity_audit" in sql:
                self.audit.append((sql, params))
                self.rowcount = 1

        def fetchone(self):
            return self.current[1]

        def fetchall(self):
            return self.current[1]

    cursor = Cursor()

    class Repository(PostgresAgentRegistryRepository):
        @contextmanager
        def _transaction(self, workspace_id):
            assert workspace_id == identity.workspace_id
            yield cursor

    return object.__new__(Repository), cursor, identity


def test_director_self_renewal_repository_rotates_session_with_machine_actor_and_audit():
    from core.director_workload_identity import public_jwk_thumbprint

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    repository, cursor, identity = _director_self_renewal_repository(expired=["ws-expired"])
    result = repository.renew_director_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        environment="production", session_id="wds-new", session_ttl_seconds=28800,
    )
    assert result["reused"] is False
    assert result["key_id"] == "wk-runtime"
    # The session row is attributed to the workload itself, never a human actor.
    assert cursor.inserted_session[6] == "machine:director-a"
    assert cursor.inserted_session[5] > _dt.now(_tz.utc)
    # The expired session is retired with the same machine attribution.
    assert cursor.retired and cursor.retired[0][0] == "workspace-a"
    assert any(
        "'director_workload_session_expired_on_renewal'" in sql for sql, _ in cursor.audit
    )
    assert any("'director_workload_session_renewed'" in sql for sql, _ in cursor.audit)
    renewed = [
        params for sql, params in cursor.audit
        if "'director_workload_session_renewed'" in sql
    ][0]
    assert renewed[2] == "machine:director-a"
    details = _json.loads(renewed[4])
    assert details["renewal_source"] == "director_workload_self_renewal"
    assert details["actor_type"] == "workload"
    assert details["authority_added"] is False
    assert details["granted_scopes"] == ["director:dispatch", "director:read", "director:swarm"]
    # No key promotion is permitted on a self-renewal path.
    assert not any("SET expires_at = NULL" in sql for sql, _ in cursor.statements)
    # Identity and key rows are locked to serialize concurrent renewals.
    assert any("FROM public.agent_identities" in sql and "FOR UPDATE" in sql for sql, _ in cursor.statements)
    assert any("FROM public.agent_workload_key_bindings" in sql and "FOR UPDATE" in sql for sql, _ in cursor.statements)


def test_director_self_renewal_repository_extends_live_session_before_expiry():
    from core.director_workload_identity import public_jwk_thumbprint

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    live_expiry = _dt.now(_tz.utc) + _td(minutes=30)
    repository, cursor, _ = _director_self_renewal_repository(
        live=[("ws-live", live_expiry, "production")]
    )
    result = repository.renew_director_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        environment="production", session_id="wds-racing", session_ttl_seconds=28800,
    )
    assert result["reused"] is False
    assert result["session_id"] == "ws-live"
    assert result["expires_at"] > live_expiry
    assert result["key_expires_at"] is None
    # The session id is preserved so already-issued tokens keep their sid binding.
    assert cursor.inserted_session is None
    assert not cursor.retired
    assert len(cursor.extended) == 1
    assert cursor.extended[0][0] == result["expires_at"]
    assert cursor.extended[0][3] == "ws-live"
    renewed = [
        params for sql, params in cursor.audit
        if "'director_workload_session_renewed'" in sql
    ]
    assert len(renewed) == 1
    details = _json.loads(renewed[0][4])
    assert details["session_id"] == "ws-live"
    assert details["session_id_preserved"] is True
    assert details["session_rotated"] is False
    assert details["previous_expires_at"] == live_expiry.isoformat()
    assert details["expires_at"] == result["expires_at"].isoformat()
    assert details["authority_added"] is False


def test_director_self_renewal_repository_reuses_already_extended_live_session():
    from core.director_workload_identity import public_jwk_thumbprint

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    live_expiry = _dt.now(_tz.utc) + _td(hours=8) - _td(seconds=60)
    repository, cursor, _ = _director_self_renewal_repository(
        live=[("ws-live", live_expiry, "production")]
    )
    result = repository.renew_director_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        environment="production", session_id="wds-racing", session_ttl_seconds=28800,
    )
    assert result["reused"] is True
    assert result["session_id"] == "ws-live"
    assert result["expires_at"] == live_expiry
    assert not cursor.extended
    assert not cursor.audit
    assert cursor.inserted_session is None


def test_director_self_renewal_repository_serialized_second_renewal_reuses_first_extension():
    from core.director_workload_identity import public_jwk_thumbprint

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    live_expiry = _dt.now(_tz.utc) + _td(minutes=30)
    live = [("ws-live", live_expiry, "production")]
    repository, cursor, _ = _director_self_renewal_repository(live=live)
    first = repository.renew_director_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        environment="production", session_id="wds-first", session_ttl_seconds=28800,
    )
    second = repository.renew_director_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        environment="production", session_id="wds-second", session_ttl_seconds=28800,
    )
    assert first["reused"] is False
    assert second["reused"] is True
    assert first["session_id"] == second["session_id"] == "ws-live"
    assert second["expires_at"] == first["expires_at"]
    # Only the first call extended the row and wrote the renewal audit.
    assert len(cursor.extended) == 1
    assert len(cursor.audit) == 1
    assert cursor.inserted_session is None


@pytest.mark.parametrize(
    "live",
    [
        [("ws-1", "2099-01-01T00:00:00+00:00", "production"),
         ("ws-2", "2099-01-01T00:00:00+00:00", "production")],
        [("ws-live", "2099-01-01T00:00:00+00:00", "staging")],
        [("ws-live", "not-a-timestamp", "production")],
    ],
)
def test_director_self_renewal_repository_rejects_ambiguous_or_invalid_live_session(live):
    from core.director_workload_identity import public_jwk_thumbprint
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    repository, cursor, _ = _director_self_renewal_repository(live=live)
    with _pytest.raises(RegistryRecordConflict):
        repository.renew_director_workload_session(
            workspace_id="workspace-a", agent_id="director-a",
            key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
            environment="production", session_id="wds-new", session_ttl_seconds=28800,
        )
    assert not cursor.extended
    assert cursor.inserted_session is None


def test_director_self_renewal_repository_parses_string_key_valid_from():
    from core.director_workload_identity import public_jwk_thumbprint
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    repository, cursor, _ = _director_self_renewal_repository(
        key_valid_from=(_dt.now(_tz.utc) - _td(minutes=1)).isoformat()
    )
    result = repository.renew_director_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        environment="production", session_id="wds-new", session_ttl_seconds=28800,
    )
    assert result["reused"] is False
    assert cursor.inserted_session is not None

    repository, cursor, _ = _director_self_renewal_repository(
        key_valid_from=(_dt.now(_tz.utc) + _td(minutes=5)).isoformat()
    )
    with _pytest.raises(RegistryRecordConflict, match="not yet valid"):
        repository.renew_director_workload_session(
            workspace_id="workspace-a", agent_id="director-a",
            key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
            environment="production", session_id="wds-new", session_ttl_seconds=28800,
        )
    assert cursor.inserted_session is None


def test_director_session_expiry_extension_migration_is_bounded_and_audited():
    from pathlib import Path

    migration = Path(
        "migrations/229_director_workload_session_expiry_extension.sql"
    ).read_text()
    assert (
        "GRANT UPDATE (expires_at) ON TABLE public.agent_workload_sessions"
        in migration
    )
    assert "app.session_renewal_reason" in migration
    assert "NEW.expires_at > OLD.expires_at" in migration
    assert "NEW.expires_at <= now() + interval '12 hours 5 minutes'" in migration
    assert "NEW.expires_at > now()" in migration
    assert "one-way revocation, key lifetime promotion, or bounded session expiry extension" in migration


@pytest.mark.parametrize(
    "case",
    ["expiring_key", "revoked_key", "missing_swarm_grant", "extra_grant", "inactive_identity", "wrong_key"],
)
def test_director_self_renewal_repository_rejects_out_of_contract_state(case):
    from core.director_workload_identity import public_jwk_thumbprint
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    kwargs = {}
    if case == "expiring_key":
        kwargs["key_expiry"] = _dt.now(_tz.utc) + _td(hours=1)
    elif case == "revoked_key":
        kwargs["key_status"] = "revoked"
        kwargs["key_revoked"] = _dt.now(_tz.utc)
    elif case == "missing_swarm_grant":
        kwargs["permissions"] = [
            ("director:read", "allow", {"environment": "production"}),
            ("director:dispatch", "allow", {"environment": "production"}),
        ]
    elif case == "extra_grant":
        kwargs["permissions"] = [
            ("director:read", "allow", {"environment": "production"}),
            ("director:dispatch", "allow", {"environment": "production"}),
            ("director:swarm", "allow", {"environment": "production"}),
            ("director:publish", "allow", {"environment": "production"}),
        ]
    elif case == "inactive_identity":
        kwargs["identity"] = _director_identity(status="suspended")
    elif case == "wrong_key":
        kwargs["key_rows"] = []
    repository, cursor, _ = _director_self_renewal_repository(**kwargs)
    with _pytest.raises(RegistryRecordConflict):
        repository.renew_director_workload_session(
            workspace_id="workspace-a", agent_id="director-a",
            key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
            environment="production", session_id="wds-new", session_ttl_seconds=28800,
        )
    assert cursor.inserted_session is None



def test_director_self_renewal_repository_rejects_future_key_valid_from():
    from core.director_workload_identity import public_jwk_thumbprint
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    repository, cursor, _ = _director_self_renewal_repository(
        key_valid_from=_dt.now(_tz.utc) + _td(minutes=5)
    )
    with _pytest.raises(RegistryRecordConflict, match="not yet valid"):
        repository.renew_director_workload_session(
            workspace_id="workspace-a", agent_id="director-a",
            key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
            environment="production", session_id="wds-new", session_ttl_seconds=28800,
        )
    assert cursor.inserted_session is None


def test_director_self_renewal_repository_share_locks_and_revalidates_exact_grants():
    from core.director_workload_identity import public_jwk_thumbprint
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    repository, cursor, _ = _director_self_renewal_repository()
    repository.renew_director_workload_session(
        workspace_id="workspace-a", agent_id="director-a",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        environment="production", session_id="wds-new", session_ttl_seconds=28800,
    )
    permission_sql = [
        sql for sql, _ in cursor.statements
        if "FROM public.agent_capability_permissions" in sql
    ]
    assert permission_sql and "FOR SHARE" in permission_sql[0]
    assert cursor.inserted_session is not None

    # A grant change or revocation is rejected even when row shapes look valid.
    repository, cursor, _ = _director_self_renewal_repository(
        permissions=[
            ("director:read", "allow", {"environment": "production"}),
            ("director:dispatch", "allow", {"environment": "production"}),
            ("director:swarm", "allow", {"environment": "staging"}),
        ]
    )
    with _pytest.raises(RegistryRecordConflict, match="exact swarm contract"):
        repository.renew_director_workload_session(
            workspace_id="workspace-a", agent_id="director-a",
            key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
            environment="production", session_id="wds-new", session_ttl_seconds=28800,
        )
    assert cursor.inserted_session is None


# ── Director workload self-renewal (proactive + bounded recovery) ──────────────
import base64 as _b64
import json as _json
import secrets as _secrets
import time as _time
from datetime import datetime as _dt, timedelta as _td, timezone as _tz
from threading import Lock as _Lock

import pytest as _pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey as _Ed25519
from cryptography.hazmat.primitives.serialization import Encoding as _Enc, PublicFormat as _PubFmt


def _b64u(value: bytes) -> str:
    return _b64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _new_director_key():
    private = _Ed25519.generate()
    public = private.public_key().public_bytes(_Enc.Raw, _PubFmt.Raw)
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": _b64u(public)}
    return private, jwk


class _MemoryReplayStore:
    def __init__(self, *, fail_issue=False, fail_consume=False):
        self.nonces = set()
        self.proofs = set()
        self.lock = _Lock()
        self.fail_issue = fail_issue
        self.fail_consume = fail_consume

    def issue_nonce(self, *, key_thumbprint, session_id, purpose, nonce, ttl_seconds):
        if self.fail_issue:
            raise RuntimeError("redis unavailable")
        with self.lock:
            binding = (key_thumbprint, session_id, purpose, nonce)
            if binding in self.nonces:
                return False
            self.nonces.add(binding)
            return True

    def consume_nonce_and_claim_proof(
        self, *, key_thumbprint, session_id, purpose, nonce, proof_jti, ttl_seconds
    ):
        if self.fail_consume:
            raise RuntimeError("redis unavailable")
        with self.lock:
            binding = (key_thumbprint, session_id, purpose, nonce)
            proof = (key_thumbprint, session_id, purpose, proof_jti)
            if binding not in self.nonces or proof in self.proofs:
                return False
            self.nonces.remove(binding)
            self.proofs.add(proof)
            return True


def _sign_renewal_proof(private, jwk, *, uri, nonce, method="POST", iat=None, jti=None):
    header = {"typ": "dpop+jwt", "alg": "EdDSA", "jwk": jwk}
    claims = {
        "htm": method,
        "htu": uri,
        "iat": int(_time.time()) if iat is None else int(iat),
        "jti": jti or ("jti-" + _secrets.token_urlsafe(8)),
        "nonce": nonce,
    }
    left = _b64u(_json.dumps(header, sort_keys=True, separators=(",", ":")).encode())
    right = _b64u(_json.dumps(claims, sort_keys=True, separators=(",", ":")).encode())
    signing_input = f"{left}.{right}".encode("ascii")
    return f"{left}.{right}.{_b64u(private.sign(signing_input))}"


def _director_identity(workspace="workspace-a", agent="director-a", *,
                       status="active", declared=("director:read", "director:dispatch", "director:swarm")):
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    identity = AgentIdentity(
        agent_id=agent, workspace_id=workspace, name="KDO Director Workload",
        purpose="Workspace-bound Director", agent_class="director", version="1",
        status=AgentStatus(status), declared_capabilities=tuple(declared),
        metadata={"provisioning": "verified_human_owner_admin"},
    )
    return AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})


def _records(*, identity=None, jwk, key_status="active", key_expiry=None,
             key_revoked=None, key_jwk=None, grants=None):
    identity = identity or _director_identity()
    from core.director_workload_identity import public_jwk_thumbprint

    key_jwk = dict(key_jwk or jwk)
    now = _dt.now(_tz.utc)
    permissions = grants
    if permissions is None:
        permissions = [
            {
                "permission_id": "perm_" + capability,
                "workspace_id": identity.workspace_id,
                "agent_id": identity.agent_id,
                "capability": capability,
                "effect": "allow",
                "scope_json": {"environment": "production"},
                "version": "1",
                "permission_fingerprint": "",
            }
            for capability in identity.declared_capabilities
        ]
    return {
        "identity": {
            "workspace_id": identity.workspace_id,
            "agent_id": identity.agent_id,
            "name": identity.name,
            "purpose": identity.purpose,
            "agent_class": identity.agent_class,
            "version": identity.version,
            "status": identity.status.value,
            "declared_capabilities": list(identity.declared_capabilities),
            "metadata": dict(identity.metadata),
            "identity_fingerprint": identity.identity_fingerprint,
        },
        "key": {
            "workspace_id": identity.workspace_id,
            "agent_id": identity.agent_id,
            "key_id": "wk-runtime",
            "key_thumbprint": public_jwk_thumbprint(key_jwk),
            "public_jwk": key_jwk,
            "status": key_status,
            "valid_from": now - _td(hours=1),
            "expires_at": key_expiry,
            "revoked_at": key_revoked,
        },
        "sessions": [],
        "permissions": permissions,
    }


def _install_runtime(monkeypatch, module, *, store, records, renew=None, registry_error=None):
    class Repository:
        def get_workload_grant_records(self, **kwargs):
            if registry_error is not None:
                raise registry_error
            return records

        def renew_director_workload_session(self, **kwargs):
            if renew is not None:
                return renew(kwargs)
            return {
                "session_id": kwargs["session_id"], "key_id": "wk-runtime",
                "expires_at": _dt.now(_tz.utc) + _td(seconds=kwargs["session_ttl_seconds"]),
                "environment": kwargs["environment"], "key_expires_at": None, "reused": False,
            }

    runtime = {
        "replay_store": store,
        "environment": "production",
        "public_origin": "https://kdo.example",
    }
    monkeypatch.setattr(module, "_runtime_for_request", lambda _request: runtime)
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: Repository())
    return runtime


def _client_for(module):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    return TestClient(app)


def test_director_session_renewal_challenge_issues_bound_nonce_for_registered_key(monkeypatch):
    from services.director import workload_identity_api as module

    private, jwk = _new_director_key()
    store = _MemoryReplayStore()
    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk))
    response = _client_for(module).post(
        "/workload/session-renewal-nonce",
        json={"workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["purpose"] == "session_renewal"
    assert payload["nonce"]
    assert payload["session_ttl_seconds"] == 28800
    assert payload["renewal_endpoint_uri"] == "https://kdo.example/workload/session-renewal"


@pytest.mark.parametrize(
    "case",
    ["wrong_workspace", "wrong_key", "revoked_key", "inactive_identity", "missing_swarm", "extra_grant"],
)
def test_director_session_renewal_challenge_rejects_out_of_contract_state(monkeypatch, case):
    from services.director import workload_identity_api as module

    private, jwk = _new_director_key()
    store = _MemoryReplayStore()
    body = {"workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk}
    kwargs = {}
    if case == "wrong_workspace":
        body["workspace_id"] = "workspace-b"
    elif case == "wrong_key":
        _, other = _new_director_key()
        body["public_jwk"] = other
    elif case == "revoked_key":
        kwargs["key_status"] = "revoked"
        kwargs["key_revoked"] = _dt.now(_tz.utc)
    elif case == "inactive_identity":
        kwargs["identity"] = _director_identity(status="suspended")
    elif case == "missing_swarm":
        kwargs["identity"] = _director_identity(declared=("director:read", "director:dispatch"))
    elif case == "extra_grant":
        base = _records(jwk=jwk)
        kwargs["grants"] = base["permissions"] + [{
            "permission_id": "perm_extra", "workspace_id": "workspace-a",
            "agent_id": "director-a", "capability": "director:publish",
            "effect": "allow", "scope_json": {"environment": "production"},
            "version": "1", "permission_fingerprint": "",
        }]
    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk, **kwargs))
    response = _client_for(module).post("/workload/session-renewal-nonce", json=body)
    assert response.status_code == 403


def test_director_session_renewal_challenge_fails_closed_when_redis_unavailable(monkeypatch):
    from services.director import workload_identity_api as module

    private, jwk = _new_director_key()
    _install_runtime(
        monkeypatch, module, store=_MemoryReplayStore(fail_issue=True),
        records=_records(jwk=jwk),
    )
    response = _client_for(module).post(
        "/workload/session-renewal-nonce",
        json={"workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk},
    )
    assert response.status_code == 503


def test_director_session_renewal_challenge_fails_closed_when_registry_unavailable(monkeypatch):
    from services.director import workload_identity_api as module
    from services.v71_19_agent_registry_postgres_repository import RegistryPersistenceUnavailable

    private, jwk = _new_director_key()
    _install_runtime(
        monkeypatch, module, store=_MemoryReplayStore(), records=_records(jwk=jwk),
        registry_error=RegistryPersistenceUnavailable("down"),
    )
    response = _client_for(module).post(
        "/workload/session-renewal-nonce",
        json={"workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk},
    )
    assert response.status_code == 503


def test_director_session_renewal_succeeds_with_registered_key_proof(monkeypatch):
    from services.director import workload_identity_api as module
    from core.director_workload_identity import public_jwk_thumbprint

    private, jwk = _new_director_key()
    store = _MemoryReplayStore()
    captured = {}

    def renew(kwargs):
        captured.update(kwargs)
        return {
            "session_id": kwargs["session_id"], "key_id": "wk-runtime",
            "expires_at": _dt.now(_tz.utc) + _td(hours=8),
            "environment": "production", "key_expires_at": None, "reused": False,
        }

    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk), renew=renew)
    proof = _sign_renewal_proof(
        private, jwk, uri="https://kdo.example/workload/session-renewal", nonce="renewal-nonce"
    )
    store.issue_nonce(
        key_thumbprint=public_jwk_thumbprint(jwk),
        session_id="director-renewal:workspace-a:director-a",
        purpose="session_renewal", nonce="renewal-nonce", ttl_seconds=60,
    )
    response = _client_for(module).post(
        "/workload/session-renewal",
        json={
            "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
            "possession_proof": proof, "session_ttl_seconds": 28800,
        },
    )
    assert response.status_code == 201, response.text
    payload = response.json()
    assert payload["status"] == "active"
    assert payload["workspace_id"] == "workspace-a"
    assert payload["agent_id"] == "director-a"
    assert payload["granted_scopes"] == ["director:read", "director:dispatch", "director:swarm"]
    assert payload["authority_added"] is False
    assert payload["renewal_source"] == "director_workload_self_renewal"
    assert captured["environment"] == "production"
    assert captured["session_ttl_seconds"] == 28800


def test_director_session_renewal_rejects_nonce_replay(monkeypatch):
    from services.director import workload_identity_api as module
    from core.director_workload_identity import public_jwk_thumbprint

    private, jwk = _new_director_key()
    store = _MemoryReplayStore()
    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk))
    proof = _sign_renewal_proof(
        private, jwk, uri="https://kdo.example/workload/session-renewal", nonce="replay-nonce"
    )
    store.issue_nonce(
        key_thumbprint=public_jwk_thumbprint(jwk),
        session_id="director-renewal:workspace-a:director-a",
        purpose="session_renewal", nonce="replay-nonce", ttl_seconds=60,
    )
    client = _client_for(module)
    body = {
        "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
        "possession_proof": proof,
    }
    assert client.post("/workload/session-renewal", json=body).status_code == 201
    assert client.post("/workload/session-renewal", json=body).status_code == 401


@pytest.mark.parametrize("mismatch", ["method", "uri"])
def test_director_session_renewal_rejects_method_or_uri_mismatch(monkeypatch, mismatch):
    from services.director import workload_identity_api as module
    from core.director_workload_identity import public_jwk_thumbprint

    private, jwk = _new_director_key()
    store = _MemoryReplayStore()
    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk))
    if mismatch == "method":
        kwargs = {"method": "GET", "uri": "https://kdo.example/workload/session-renewal"}
    else:
        kwargs = {"uri": "https://kdo.example/workload/other"}
    proof = _sign_renewal_proof(private, jwk, nonce="mismatch-nonce", **kwargs)
    store.issue_nonce(
        key_thumbprint=public_jwk_thumbprint(jwk),
        session_id="director-renewal:workspace-a:director-a",
        purpose="session_renewal", nonce="mismatch-nonce", ttl_seconds=60,
    )
    response = _client_for(module).post(
        "/workload/session-renewal",
        json={
            "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
            "possession_proof": proof,
        },
    )
    assert response.status_code == 401


def test_director_session_renewal_rejects_proof_signed_by_a_different_key(monkeypatch):
    from services.director import workload_identity_api as module
    from core.director_workload_identity import public_jwk_thumbprint

    private, jwk = _new_director_key()
    other_private, _ = _new_director_key()
    store = _MemoryReplayStore()
    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk))
    proof = _sign_renewal_proof(
        other_private, jwk, uri="https://kdo.example/workload/session-renewal", nonce="wrong-key-nonce"
    )
    store.issue_nonce(
        key_thumbprint=public_jwk_thumbprint(jwk),
        session_id="director-renewal:workspace-a:director-a",
        purpose="session_renewal", nonce="wrong-key-nonce", ttl_seconds=60,
    )
    response = _client_for(module).post(
        "/workload/session-renewal",
        json={
            "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
            "possession_proof": proof,
        },
    )
    assert response.status_code == 401


def test_director_session_renewal_fails_closed_when_redis_unavailable(monkeypatch):
    from services.director import workload_identity_api as module

    private, jwk = _new_director_key()
    _install_runtime(
        monkeypatch, module, store=_MemoryReplayStore(fail_consume=True),
        records=_records(jwk=jwk),
    )
    proof = _sign_renewal_proof(
        private, jwk, uri="https://kdo.example/workload/session-renewal", nonce="any"
    )
    response = _client_for(module).post(
        "/workload/session-renewal",
        json={
            "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
            "possession_proof": proof,
        },
    )
    assert response.status_code == 503


def test_director_session_renewal_fails_closed_when_registry_unavailable(monkeypatch):
    from services.director import workload_identity_api as module
    from services.v71_19_agent_registry_postgres_repository import RegistryPersistenceUnavailable
    from core.director_workload_identity import public_jwk_thumbprint

    private, jwk = _new_director_key()
    store = _MemoryReplayStore()

    def renew(_kwargs):
        raise RegistryPersistenceUnavailable("down")

    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk), renew=renew)
    proof = _sign_renewal_proof(
        private, jwk, uri="https://kdo.example/workload/session-renewal", nonce="reg-nonce"
    )
    store.issue_nonce(
        key_thumbprint=public_jwk_thumbprint(jwk),
        session_id="director-renewal:workspace-a:director-a",
        purpose="session_renewal", nonce="reg-nonce", ttl_seconds=60,
    )
    response = _client_for(module).post(
        "/workload/session-renewal",
        json={
            "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
            "possession_proof": proof,
        },
    )
    assert response.status_code == 503


def test_director_session_renewal_rejects_revoked_or_altered_registry_state(monkeypatch):
    from services.director import workload_identity_api as module
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict
    from core.director_workload_identity import public_jwk_thumbprint

    private, jwk = _new_director_key()
    store = _MemoryReplayStore()

    def renew(_kwargs):
        raise RegistryRecordConflict("revoked or altered")

    _install_runtime(monkeypatch, module, store=store, records=_records(jwk=jwk), renew=renew)
    proof = _sign_renewal_proof(
        private, jwk, uri="https://kdo.example/workload/session-renewal", nonce="conflict-nonce"
    )
    store.issue_nonce(
        key_thumbprint=public_jwk_thumbprint(jwk),
        session_id="director-renewal:workspace-a:director-a",
        purpose="session_renewal", nonce="conflict-nonce", ttl_seconds=60,
    )
    response = _client_for(module).post(
        "/workload/session-renewal",
        json={
            "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
            "possession_proof": proof,
        },
    )
    assert response.status_code == 403


def test_director_session_renewal_rejects_ttl_above_contract():
    from services.director import workload_identity_api as module

    _, jwk = _new_director_key()
    response = _client_for(module).post(
        "/workload/session-renewal",
        json={
            "workspace_id": "workspace-a", "agent_id": "director-a", "public_jwk": jwk,
            "possession_proof": "x", "session_ttl_seconds": 86400,
        },
    )
    assert response.status_code == 422


class _DirectorRegistryState:
    """Minimal stateful DB double for the real registry repository methods."""

    IDENTITY_COLUMNS = [
        "workspace_id", "agent_id", "name", "purpose", "agent_class", "version",
        "status", "declared_capabilities", "metadata", "identity_fingerprint",
    ]
    KEY_COLUMNS = [
        "workspace_id", "agent_id", "key_id", "key_thumbprint", "public_jwk",
        "status", "valid_from", "expires_at", "revoked_at",
    ]
    PERMISSION_COLUMNS = [
        "permission_id", "workspace_id", "agent_id", "capability", "effect",
        "scope_json", "version", "permission_fingerprint",
    ]
    SESSION_COLUMNS = [
        "workspace_id", "agent_id", "session_id", "key_thumbprint", "environment",
        "status", "valid_from", "expires_at", "revoked_at",
    ]

    def __init__(self, *, identity, key, permissions, sessions):
        self.identity = identity
        self.key = key
        self.permissions = permissions
        self.sessions = sessions
        self.audit = []


class _StatefulDirectorCursor:
    def __init__(self, state):
        self.state = state
        self.description = []
        self._rows = []
        self.rowcount = 0

    def _set(self, columns, rows):
        self.description = [SimpleNamespace(name=name) for name in columns]
        self._rows = list(rows)
        self.rowcount = len(self._rows)

    def execute(self, sql, params=None):
        normalized = " ".join(str(sql).split())
        state = self.state
        if "FROM public.agent_identities" in normalized:
            self._set(state.IDENTITY_COLUMNS, [state.identity])
        elif "FROM public.agent_workload_key_bindings" in normalized:
            if "workspace_id, agent_id, key_id" in normalized:
                self._set(
                    state.KEY_COLUMNS,
                    [tuple(state.key[column] for column in state.KEY_COLUMNS)],
                )
            else:
                self._set(
                    ["key_id", "key_thumbprint", "public_jwk", "status", "valid_from", "expires_at", "revoked_at"],
                    [(
                        state.key["key_id"], state.key["key_thumbprint"], state.key["public_jwk"],
                        state.key["status"], state.key["valid_from"],
                        state.key["expires_at"], state.key["revoked_at"],
                    )],
                )
        elif "FROM public.agent_capability_permissions" in normalized:
            if "permission_id" in normalized:
                self._set(
                    state.PERMISSION_COLUMNS,
                    [tuple(item[column] for column in state.PERMISSION_COLUMNS) for item in state.permissions],
                )
            else:
                self._set(
                    ["capability", "effect", "scope_json"],
                    [(item["capability"], item["effect"], item["scope_json"]) for item in state.permissions],
                )
        elif "FROM public.agent_workload_sessions" in normalized:
            if "valid_from" in normalized:
                self._set(
                    state.SESSION_COLUMNS,
                    [(
                        item["workspace_id"], item["agent_id"], item["session_id"],
                        item["key_thumbprint"], item["environment"], item["status"],
                        item["valid_from"], item["expires_at"], item["revoked_at"],
                    ) for item in state.sessions if item["status"] == "active"],
                )
            elif "expires_at > now()" in normalized:
                now = _dt.now(_tz.utc)
                self._set(
                    ["session_id", "expires_at", "environment"],
                    [(item["session_id"], item["expires_at"], item["environment"])
                     for item in state.sessions
                     if item["status"] == "active" and item["revoked_at"] is None
                     and item["expires_at"] > now],
                )
            elif "expires_at <= now()" in normalized:
                now = _dt.now(_tz.utc)
                self._set(
                    ["session_id"],
                    [(item["session_id"],) for item in state.sessions
                     if item["status"] == "active" and item["revoked_at"] is None
                     and item["expires_at"] <= now],
                )
        elif "UPDATE public.agent_workload_sessions SET expires_at" in normalized:
            target, workspace, agent, session_id, thumbprint, environment = params
            matches = [
                item for item in state.sessions
                if item["workspace_id"] == workspace and item["agent_id"] == agent
                and item["session_id"] == session_id and item["key_thumbprint"] == thumbprint
                and item["environment"] == environment and item["status"] == "active"
                and item["revoked_at"] is None and item["expires_at"] > _dt.now(_tz.utc)
            ]
            for item in matches:
                item["expires_at"] = target
            self.rowcount = len(matches)
        elif "UPDATE public.agent_workload_sessions SET revoked_at" in normalized:
            workspace, agent, session_id = params
            matches = [
                item for item in state.sessions
                if item["workspace_id"] == workspace and item["agent_id"] == agent
                and item["session_id"] == session_id and item["status"] == "active"
                and item["revoked_at"] is None
            ]
            for item in matches:
                item["status"] = "revoked"
                item["revoked_at"] = _dt.now(_tz.utc)
            self.rowcount = len(matches)
        elif "INSERT INTO public.agent_workload_sessions" in normalized:
            workspace, agent, session_id, thumbprint, environment, expires_at, created_by, reason = params
            if any(item["session_id"] == session_id for item in state.sessions):
                self.rowcount = 0
            else:
                state.sessions.append({
                    "workspace_id": workspace, "agent_id": agent, "session_id": session_id,
                    "key_thumbprint": thumbprint, "environment": environment, "status": "active",
                    "valid_from": _dt.now(_tz.utc), "expires_at": expires_at,
                    "revoked_at": None, "created_by": created_by, "creation_reason": reason,
                })
                self.rowcount = 1
        elif "INSERT INTO public.agent_workload_identity_audit" in normalized:
            state.audit.append((normalized, params))
            self.rowcount = 1
        elif normalized.startswith("SELECT set_config"):
            self.rowcount = 1
        else:
            raise AssertionError(f"unexpected registry SQL: {normalized}")

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


@pytest.mark.parametrize("expired", [False, True])
@pytest.mark.parametrize("include_verification_scopes", [False, True])
def test_director_renewal_router_repository_and_client_contract(
    monkeypatch, expired, include_verification_scopes
):
    import base64
    import io
    from contextlib import contextmanager
    from urllib.error import HTTPError
    from urllib.parse import urlsplit

    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.director_workload_identity import public_jwk_thumbprint
    from services.director import workload_identity_api as module
    from services.director_workload_identity_client import DirectorWorkloadClient
    from services.v71_1_agent_identity import AgentIdentity
    from services.v71_19_agent_registry_postgres_repository import PostgresAgentRegistryRepository

    private, jwk = _new_director_key()
    thumbprint = public_jwk_thumbprint(jwk)
    identity = _director_identity()
    if include_verification_scopes:
        identity = AgentIdentity(**{
            **identity.__dict__,
            "declared_capabilities": tuple(sorted(
                set(identity.declared_capabilities)
                | {"verification:request", "verification:read"}
            )),
            "identity_fingerprint": "",
        })
        identity = AgentIdentity(**{
            **identity.__dict__,
            "identity_fingerprint": identity.fingerprint(),
        })
    now = _dt.now(_tz.utc)
    live_expiry = now - _td(hours=1) if expired else now + _td(minutes=30)
    state = _DirectorRegistryState(
        identity=(
            identity.workspace_id, identity.agent_id, identity.name, identity.purpose,
            identity.agent_class, identity.version, identity.status.value,
            list(identity.declared_capabilities), dict(identity.metadata),
            identity.identity_fingerprint,
        ),
        key={
            "workspace_id": identity.workspace_id, "agent_id": identity.agent_id,
            "key_id": "wk-runtime", "key_thumbprint": thumbprint, "public_jwk": jwk,
            "status": "active", "valid_from": now - _td(minutes=1),
            "expires_at": None, "revoked_at": None,
        },
        permissions=[
            {
                "permission_id": "perm_" + capability,
                "workspace_id": identity.workspace_id,
                "agent_id": identity.agent_id,
                "capability": capability,
                "effect": "allow",
                "scope_json": {"environment": "production"},
                "version": "1",
                "permission_fingerprint": "",
            }
            for capability in identity.declared_capabilities
        ],
        sessions=[{
            "workspace_id": identity.workspace_id, "agent_id": identity.agent_id,
            "session_id": "ws-live", "key_thumbprint": thumbprint,
            "environment": "production", "status": "active",
            "valid_from": now - _td(hours=1), "expires_at": live_expiry,
            "revoked_at": None,
        }],
    )
    cursor = _StatefulDirectorCursor(state)

    class Repository(PostgresAgentRegistryRepository):
        @contextmanager
        def _transaction(self, workspace_id):
            assert workspace_id == identity.workspace_id
            yield cursor

    repository = object.__new__(Repository)
    store = _MemoryReplayStore()
    runtime = {
        "replay_store": store, "environment": "production",
        "public_origin": "https://kdo.example",
    }
    monkeypatch.setattr(module, "_runtime_for_request", lambda _request: runtime)
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: repository)

    app = FastAPI(root_path="/director")
    module.install_director_workload_identity(app, redis_client=object())
    test_client = TestClient(app)

    class _Response:
        def __init__(self, response):
            self.response = response

        def read(self, size=-1):
            return self.response.content[:size] if size >= 0 else self.response.content

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(request, timeout=None):
        parsed = urlsplit(request.full_url)
        assert parsed.path.startswith("/director/")
        local_path = parsed.path[len("/director"):]
        response = test_client.request(
            request.get_method(),
            local_path,
            content=request.data,
            headers={key: value for key, value in request.header_items()},
        )
        if response.status_code >= 400:
            raise HTTPError(
                request.full_url, response.status_code, "rejected", {},
                io.BytesIO(response.content),
            )
        return _Response(response)

    monkeypatch.setattr("services.director_workload_identity_client.urlopen", fake_urlopen)

    seed = base64.urlsafe_b64encode(
        private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    ).rstrip(b"=").decode("ascii")
    client = DirectorWorkloadClient(
        origin="https://kdo.example",
        workspace_id=identity.workspace_id,
        agent_id=identity.agent_id,
        private_key_b64=seed,
        mount_path="/director",
    )
    client.renew_session()

    if include_verification_scopes:
        assert set(state.identity[7]) >= {
            "verification:request", "verification:read"
        }
        assert client.last_renewal_receipt["renewal_source"] == "director_workload_self_renewal"

    assert client.session_expires_at is not None
    assert client.session_expires_at > now.timestamp()
    assert state.key["expires_at"] is None
    assert any(
        "'director_workload_session_renewed'" in sql or
        "'director_workload_session_expired_on_renewal'" in sql
        for sql, _ in state.audit
    )
    if expired:
        assert len(state.sessions) == 2
        old = next(item for item in state.sessions if item["session_id"] == "ws-live")
        assert old["status"] == "revoked"
        assert old["revoked_at"] is not None
        renewed = next(item for item in state.sessions if item["session_id"] != "ws-live")
        assert renewed["status"] == "active"
        assert any(
            "'director_workload_session_expired_on_renewal'" in sql
            for sql, _ in state.audit
        )
    else:
        assert len(state.sessions) == 1
        renewed = state.sessions[0]
        assert renewed["session_id"] == "ws-live"
    assert renewed["expires_at"] == _dt.fromtimestamp(client.session_expires_at, tz=_tz.utc)
    assert renewed["environment"] == "production"
    assert renewed["key_thumbprint"] == thumbprint


def test_director_verification_authority_route_grants_only_two_verifier_scopes(monkeypatch):
    import hashlib
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    agent_id = "director-" + hashlib.sha256(b"workspace-a").hexdigest()[:20]
    identity = AgentIdentity(
        agent_id=agent_id,
        workspace_id="workspace-a",
        name="Director",
        purpose="Workspace Director",
        agent_class="director",
        version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch"),
        metadata={},
    )
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })
    captured = {}

    class Repository:
        def get_agent_identity(self, *, workspace_id, agent_id):
            assert (workspace_id, agent_id) == ("workspace-a", identity.agent_id)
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

        def grant_director_verification_authority(self, **kwargs):
            captured.update(kwargs)

    async def verified_owner(_request):
        return None

    monkeypatch.setattr(module, "require_auth_context", verified_owner)
    monkeypatch.setattr(
        module, "_human_workspace_operator",
        lambda _request: ("workspace-a", "human-owner"),
    )
    monkeypatch.setattr(module, "_registry_for_request", lambda _request: Repository())
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "production")

    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).post(
        "/workload/identities/director/verification-authority",
        json={"reason": "Enable independent verifier request and read only"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["authority_added"] is True
    assert payload["execution_authority"] is False
    assert payload["publishing_authority"] is False
    assert payload["mission_admission_authority"] is False
    assert set(payload["new_scopes"]) == {
        "verification:request", "verification:read"
    }
    assert set(captured["identity"].declared_capabilities) == {
        "director:read", "director:dispatch",
        "verification:request", "verification:read",
    }
    assert {item.capability for item in captured["permissions"]} == {
        "verification:request", "verification:read"
    }
    assert captured["actor_id"] == "human-owner"
    assert captured["reason"] == "Enable independent verifier request and read only"
    assert captured["environment"] == "production"


def test_workload_jwks_exposes_only_vault_backed_public_signing_key(monkeypatch):
    import base64
    from types import SimpleNamespace
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from services.director import workload_identity_api as module

    private_key = Ed25519PrivateKey.generate()
    public_key = private_key.public_key()
    provider = SimpleNamespace(verification_key=lambda kid: public_key)
    monkeypatch.setattr(module, "VaultDirectorWorkloadKeyProvider", lambda: provider)
    monkeypatch.setattr(
        module,
        "_runtime_for_request",
        lambda _request: (_ for _ in ()).throw(AssertionError("JWKS must not initialize Redis or registry")),
    )

    app = FastAPI()
    module.install_director_workload_identity(app, redis_client=object())
    response = TestClient(app).get("/workload/jwks")

    expected_raw = public_key.public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload == {
        "keys": [{
            "kty": "OKP",
            "crv": "Ed25519",
            "use": "sig",
            "alg": "EdDSA",
            "kid": module.DIRECTOR_SIGNING_KEY_ID,
            "x": base64.urlsafe_b64encode(expected_raw).rstrip(b"=").decode("ascii"),
        }]
    }
    assert "d" not in payload["keys"][0]
    assert private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    ) not in response.content

