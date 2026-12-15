from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware

from services.director import workload_identity_api as api_module
from services.director import workload_session_probe as probe_module
from services.director_workload_identity_client import (
    DirectorWorkloadClient,
    get_director_workload_session_manager,
    stop_director_workload_session_managers,
)

PROBE_PATH = "/workload/session-renewal-probe"
NOW = datetime.now(timezone.utc)


def _b64u(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _new_key() -> tuple[str, dict[str, str]]:
    private = Ed25519PrivateKey.generate()
    raw = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return (
        base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii"),
        {"kty": "OKP", "crv": "Ed25519", "x": _b64u(public)},
    )


class _MemoryReplayStore:
    def __init__(self, *, fail_issue: bool = False, fail_consume: bool = False) -> None:
        self.nonces: set[tuple] = set()
        self.proofs: set[tuple] = set()
        self.lock = threading.Lock()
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


def _director_identity(*, workspace="workspace-a", agent="director-a"):
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    identity = AgentIdentity(
        agent_id=agent,
        workspace_id=workspace,
        name="KDO Director Workload",
        purpose="Workspace-bound Director",
        agent_class="director",
        version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("director:read", "director:dispatch", "director:swarm"),
        metadata={"provisioning": "verified_human_owner_admin"},
    )
    return AgentIdentity(**{**identity.__dict__, "identity_fingerprint": identity.fingerprint()})


def _records(
    *,
    jwk,
    workspace="workspace-a",
    agent="director-a",
    key_status="active",
    key_revoked=None,
    key_jwk=None,
    grants=None,
):
    from core.director_workload_identity import public_jwk_thumbprint

    identity = _director_identity(workspace=workspace, agent=agent)
    key_jwk = dict(key_jwk or jwk)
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
            "valid_from": NOW - timedelta(hours=1),
            "expires_at": None,
            "revoked_at": key_revoked,
        },
        "sessions": [],
        "permissions": permissions,
    }


class _Repository:
    """Registry double: real route contract, no database, no mission state."""

    def __init__(self, records, *, renew_error=None, session_id="wds_renewed"):
        self.records = records
        self.renew_error = renew_error
        self.session_id = session_id
        self.renewals: list[dict] = []
        self.identity_lookups: list[dict] = []

    def get_workload_grant_records(self, **kwargs):
        return self.records

    def get_agent_identity(self, *, workspace_id, agent_id):
        self.identity_lookups.append(
            {"workspace_id": workspace_id, "agent_id": agent_id}
        )
        identity = self.records["identity"]
        if (
            identity["workspace_id"] != workspace_id
            or identity["agent_id"] != agent_id
        ):
            return None
        return dict(identity)

    def renew_director_workload_session(self, **kwargs):
        self.renewals.append(dict(kwargs))
        if self.renew_error is not None:
            raise self.renew_error
        return {
            "session_id": self.session_id,
            "key_id": "wk-runtime",
            "expires_at": NOW + timedelta(seconds=int(kwargs["session_ttl_seconds"])),
            "environment": kwargs["environment"],
            "key_expires_at": None,
            "reused": False,
        }


@contextlib.contextmanager
def _serve(app: FastAPI):
    import uvicorn

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="warning",
        lifespan="off",
        access_log=False,
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while time.time() < deadline and not server.started:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)


def _build_app(monkeypatch, repository, store) -> FastAPI:
    runtime = {
        "replay_store": store,
        "environment": "production",
        "public_origin": "https://kdo.example",
    }
    monkeypatch.setattr(api_module, "_runtime_for_request", lambda _request: runtime)
    monkeypatch.setattr(api_module, "_registry_for_request", lambda _request: repository)
    app = FastAPI()
    api_module.install_director_workload_identity(app, redis_client=object())
    return app


def _install_operator(
    monkeypatch,
    *,
    workspace="workspace-a",
    role="owner",
    principal_id="human-operator-1",
    principal_type="human",
    auth_method="supabase_jwt",
):
    async def fake_auth(request):
        request.state.request_context = SimpleNamespace(
            principal_type=principal_type,
            auth_method=auth_method,
            species_privileges=False,
            workspace_id=workspace,
            principal_id=principal_id,
            role=role,
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return request.state.request_context

    monkeypatch.setattr(api_module, "require_auth_context", fake_auth)


@pytest.fixture(autouse=True)
def _clean_session_managers():
    stop_director_workload_session_managers()
    yield
    stop_director_workload_session_managers()


@pytest.fixture
def probe_env(monkeypatch):
    seed, jwk = _new_key()
    monkeypatch.setenv(probe_module.PROBE_ENABLE_ENV, "true")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_PUBLIC_ORIGIN", "https://kdo.example")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID", "director-a")
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", seed)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_MOUNT_PATH", "")
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "production")
    monkeypatch.setenv(probe_module.PROBE_WORKSPACE_ENV, "workspace-a")
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", raising=False)
    monkeypatch.delenv(probe_module.PROBE_TIMEOUT_ENV, raising=False)
    return {"seed": seed, "jwk": jwk}


# ── authorization ───────────────────────────────────────────────────────────


def test_probe_route_rejects_unauthenticated_caller(monkeypatch, probe_env):
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _build_app(monkeypatch, repository, _MemoryReplayStore())
    response = TestClient(app).post(PROBE_PATH)
    assert response.status_code == 401
    assert repository.renewals == []


@pytest.mark.parametrize(
    "context",
    [
        {"role": "viewer"},
        {"role": "operator"},
        {"principal_type": "agent", "auth_method": "workload_token"},
        {"auth_method": "api_key"},
    ],
)
def test_probe_route_rejects_non_operator_callers(monkeypatch, probe_env, context):
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _build_app(monkeypatch, repository, _MemoryReplayStore())
    _install_operator(monkeypatch, **context)
    response = TestClient(app).post(PROBE_PATH)
    assert response.status_code == 403
    assert repository.renewals == []


def test_probe_route_is_not_available_to_workload_principals():
    assert api_module._route_policy("POST", PROBE_PATH) is None


def test_probe_route_requires_explicit_operator_opt_in(monkeypatch, probe_env):
    monkeypatch.setenv(probe_module.PROBE_ENABLE_ENV, "false")
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _build_app(monkeypatch, repository, _MemoryReplayStore())
    _install_operator(monkeypatch)
    response = TestClient(app).post(PROBE_PATH)
    assert response.status_code == 503
    assert repository.renewals == []


def test_probe_route_rejects_workspace_outside_configured_director_workspace(
    monkeypatch, probe_env
):
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _build_app(monkeypatch, repository, _MemoryReplayStore())
    _install_operator(monkeypatch, workspace="workspace-b")
    response = TestClient(app).post(PROBE_PATH)
    assert response.status_code == 403
    assert repository.renewals == []


def test_probe_route_rejects_unregistered_director_identity(monkeypatch, probe_env):
    repository = _Repository(_records(jwk=probe_env["jwk"], workspace="other"))
    app = _build_app(monkeypatch, repository, _MemoryReplayStore())
    _install_operator(monkeypatch)
    response = TestClient(app).post(PROBE_PATH)
    assert response.status_code == 403
    assert repository.renewals == []


# ── KCPG signed gateway envelope ────────────────────────────────────────────

KCPG_CONTEXT_SECRET = "test-kcpg-context-secret-that-is-long-enough"


def _gateway_machine_context(
    *,
    workspace="workspace-a",
    principal_type="machine",
    auth_method="python_service",
    species=True,
):
    from core.request_context import RequestContext

    return RequestContext(
        principal_id="kcpg-gateway",
        workspace_id=workspace,
        role="species" if species else "viewer",
        permissions=("read", "write", "admin", "owner", "species") if species else (),
        species_privileges=species,
        principal_type=principal_type,
        auth_method=auth_method,
    )


def _kcpg_envelope(
    *,
    workspace="workspace-a",
    actor="owner-1",
    role="owner",
    platform_role="",
    timestamp_ms=None,
    request_id="req-probe-1",
    selected_workspace=None,
    include_platform_role=True,
):
    timestamp = str(int(time.time() * 1000) if timestamp_ms is None else timestamp_ms)
    parts = [timestamp, request_id, workspace, actor, role]
    if include_platform_role:
        parts.append(platform_role)
    headers = {
        "authorization": "Bearer kcpg-python-service-token",
        "X-Workspace-ID": workspace if selected_workspace is None else selected_workspace,
        "x-kcpg-context-timestamp": timestamp,
        "x-kcpg-context-request-id": request_id,
        "x-kcpg-context-workspace-id": workspace,
        "x-kcpg-context-actor-id": actor,
        "x-kcpg-context-actor-role": role,
        "x-kcpg-context-signature": hmac.new(
            KCPG_CONTEXT_SECRET.encode(), "|".join(parts).encode(), hashlib.sha256
        ).hexdigest(),
    }
    if include_platform_role:
        headers["x-kcpg-context-platform-role"] = platform_role
    return headers


def _gateway_request(headers, *, context=None):
    return SimpleNamespace(
        headers=Headers(headers),
        state=SimpleNamespace(
            request_context=context or _gateway_machine_context(),
            auth_identity=SimpleNamespace(valid=True),
        ),
    )


async def _resolve_gateway_authority(monkeypatch, headers, *, context=None):
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", KCPG_CONTEXT_SECRET)
    from core.security.deps import require_auth_context

    request = _gateway_request(headers, context=context)
    await require_auth_context(request)
    return api_module._human_workspace_operator(request)


@pytest.mark.parametrize(
    ("role", "actor", "platform_role"),
    [
        ("owner", "owner-1", ""),
        ("admin", "admin-1", ""),
        ("viewer", "platform-admin-1", "super_admin"),
    ],
)
async def test_probe_accepts_verified_gateway_owner_admin_or_platform_super_admin(
    monkeypatch, role, actor, platform_role
):
    result = await _resolve_gateway_authority(
        monkeypatch,
        _kcpg_envelope(actor=actor, role=role, platform_role=platform_role),
    )
    assert result == ("workspace-a", actor)


@pytest.mark.parametrize("role", ["owner", "admin"])
async def test_probe_accepts_legacy_gateway_envelope_without_platform_role_header(
    monkeypatch, role
):
    # KCPG omits the platform-role header for ordinary human workspace actors.
    result = await _resolve_gateway_authority(
        monkeypatch,
        _kcpg_envelope(
            actor=f"{role}-1", role=role, include_platform_role=False
        ),
    )
    assert result == ("workspace-a", f"{role}-1")


@pytest.mark.parametrize("role", ["operator", "viewer"])
async def test_probe_rejects_verified_gateway_operator_or_member(monkeypatch, role):
    with pytest.raises(HTTPException) as exc:
        await _resolve_gateway_authority(
            monkeypatch, _kcpg_envelope(actor="human-1", role=role)
        )
    assert exc.value.status_code == 403
    assert "owner, admin" in exc.value.detail


async def test_probe_rejects_unsigned_gateway_machine_principal(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _resolve_gateway_authority(
            monkeypatch,
            {
                "authorization": "Bearer kcpg-python-service-token",
                "X-Workspace-ID": "workspace-a",
            },
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "A verified human workspace operator is required"


@pytest.mark.parametrize(
    "context",
    [
        {"principal_type": "agent", "auth_method": "workload_token", "species": False},
        {"principal_type": "machine", "auth_method": "workspace_token", "species": False},
    ],
)
async def test_probe_rejects_workload_or_machine_principal_even_with_envelope(
    monkeypatch, context
):
    with pytest.raises(HTTPException) as exc:
        await _resolve_gateway_authority(
            monkeypatch,
            _kcpg_envelope(),
            context=_gateway_machine_context(**context),
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "A verified human workspace operator is required"


@pytest.mark.parametrize(
    ("mutate", "detail"),
    [
        (lambda headers: headers.pop("x-kcpg-context-signature"), "incomplete_kcpg_context"),
        (lambda headers: headers.update({"x-kcpg-context-signature": "0" * 64}), "invalid_kcpg_context_signature"),
        (lambda headers: headers.update({"x-kcpg-context-actor-role": "owner"}), "invalid_kcpg_context_signature"),
        (
            lambda headers: headers.update(
                {"x-kcpg-context-timestamp": str(int(time.time() * 1000) - 400000)}
            ),
            "expired_kcpg_context",
        ),
        (lambda headers: headers.update({"x-kcpg-context-actor-role": "root"}), "invalid_kcpg_context_role"),
    ],
)
async def test_probe_rejects_missing_invalid_or_tampered_human_context(
    monkeypatch, mutate, detail
):
    headers = _kcpg_envelope(role="operator")
    mutate(headers)
    with pytest.raises(HTTPException) as exc:
        await _resolve_gateway_authority(monkeypatch, headers)
    assert exc.value.status_code == 403
    assert exc.value.detail == detail


async def test_probe_workspace_binding_cannot_be_spoofed(monkeypatch):
    with pytest.raises(HTTPException) as exc:
        await _resolve_gateway_authority(
            monkeypatch,
            _kcpg_envelope(workspace="workspace-a", selected_workspace="workspace-b"),
        )
    assert exc.value.status_code == 403
    assert exc.value.detail == "kcpg_context_workspace_mismatch"


class _GatewayContextMiddleware(BaseHTTPMiddleware):
    """Stand in for RequestContextMiddleware's KCPG service binding."""

    async def dispatch(self, request, call_next):
        request.state.request_context = _gateway_machine_context()
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)


def _build_gateway_probe_app(monkeypatch, repository, *, calls):
    monkeypatch.setenv("KCPG_CONTEXT_SIGNING_SECRET", KCPG_CONTEXT_SECRET)
    app = FastAPI()
    app.add_middleware(_GatewayContextMiddleware)
    monkeypatch.setattr(api_module, "_runtime_for_request", lambda _request: {
        "replay_store": _MemoryReplayStore(),
        "environment": "production",
        "public_origin": "https://kdo.example",
    })
    monkeypatch.setattr(api_module, "_registry_for_request", lambda _request: repository)

    def _probe(*, workspace_id):
        calls.append(workspace_id)
        return {
            "status": "not_due",
            "probe": "director_workload_session_renewal",
            "renewal_attempted": False,
            "renewal_succeeded": False,
            "reason": None,
            "previous_expires_at": None,
            "new_expires_at": None,
            "session_reused": False,
            "session_id_fingerprint": None,
            "audit": {"confirmed": False},
            "authority_added": False,
            "dispatch_triggered": False,
        }

    monkeypatch.setattr(
        probe_module, "run_director_workload_session_renewal_probe", _probe
    )
    api_module.install_director_workload_identity(app, redis_client=object())
    return app


def test_probe_route_accepts_gateway_envelope_and_never_dispatches(monkeypatch, probe_env):
    calls: list[str] = []

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("dispatch must never run from the probe")

    monkeypatch.setattr(
        DirectorWorkloadClient, "dispatch_mission", _forbidden, raising=True
    )
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _build_gateway_probe_app(monkeypatch, repository, calls=calls)

    response = TestClient(app).post(PROBE_PATH, headers=_kcpg_envelope())

    assert response.status_code == 200, response.text
    assert response.json()["dispatch_triggered"] is False
    assert response.json()["authority_added"] is False
    assert calls == ["workspace-a"]
    assert repository.renewals == []


def test_probe_route_rejects_gateway_operator_envelope_without_running(monkeypatch, probe_env):
    calls: list[str] = []
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _build_gateway_probe_app(monkeypatch, repository, calls=calls)

    response = TestClient(app).post(
        PROBE_PATH, headers=_kcpg_envelope(actor="operator-1", role="operator")
    )

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "Workspace owner, admin, or verified platform super-admin authority is required"
    )
    assert calls == []
    assert repository.renewals == []


# ── live renewal through the real client ────────────────────────────────────


def _live_app(monkeypatch, repository, store) -> FastAPI:
    app = FastAPI()
    monkeypatch.setattr(api_module, "_runtime_for_request", lambda _request: {
        "replay_store": store,
        "environment": "production",
        "public_origin": "https://kdo.example",
    })
    monkeypatch.setattr(api_module, "_registry_for_request", lambda _request: repository)
    api_module.install_director_workload_identity(app, redis_client=object())
    _install_operator(monkeypatch)
    return app


def test_probe_renews_expired_session_through_the_real_client(
    monkeypatch, probe_env
):
    from core.director_workload_identity import public_jwk_thumbprint

    repository = _Repository(_records(jwk=probe_env["jwk"]))
    store = _MemoryReplayStore()
    app = _live_app(monkeypatch, repository, store)
    with _serve(app) as base_url:
        monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", base_url)
        response = httpx.post(base_url + PROBE_PATH, timeout=30)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "renewed"
    assert payload["renewal_attempted"] is True
    assert payload["renewal_succeeded"] is True
    assert payload["reason"] == "session_renewed"
    assert payload["workspace_id"] == "workspace-a"
    assert payload["agent_id"] == "director-a"
    assert payload["previous_expires_at"] is None
    assert payload["new_expires_at"]
    assert payload["session_reused"] is False
    assert payload["session_id_returned"] is False
    assert payload["authority_added"] is False
    assert payload["dispatch_triggered"] is False
    assert payload["audit"] == {
        "event": "director_workload_session_renewed",
        "confirmed": True,
        "basis": "registry_renewal_receipt",
    }
    # The fingerprint identifies the renewed session without disclosing it.
    assert payload["session_id_fingerprint"] == hashlib.sha256(
        b"wds_renewed"
    ).hexdigest()[:16]
    assert payload["session_id_fingerprint"] != "wds_renewed"

    assert len(repository.renewals) == 1
    renewal = repository.renewals[0]
    assert renewal["workspace_id"] == "workspace-a"
    assert renewal["agent_id"] == "director-a"
    assert renewal["key_thumbprint"] == public_jwk_thumbprint(probe_env["jwk"])
    assert renewal["environment"] == "production"
    # The one-time renewal nonce was issued and consumed by the real verifier.
    assert store.nonces == set()
    assert len(store.proofs) == 1


def test_probe_does_not_renew_an_active_non_due_session(monkeypatch, probe_env):
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    store = _MemoryReplayStore()
    app = _live_app(monkeypatch, repository, store)

    with _serve(app) as base_url:
        monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", base_url)
        # Seed the process manager with a live, not-yet-due session.
        seeded = DirectorWorkloadClient(
            origin="https://kdo.example",
            transport_origin=base_url,
            workspace_id="workspace-a",
            agent_id="director-a",
            private_key_b64=probe_env["seed"],
            mount_path="",
            timeout_seconds=5.0,
        )
        seeded.session_expires_at = time.time() + 8 * 3600
        manager = get_director_workload_session_manager(
            workspace_id="workspace-a", client=seeded, start=False
        )
        response = httpx.post(base_url + PROBE_PATH, timeout=30)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "not_due"
    assert payload["renewal_attempted"] is False
    assert payload["renewal_succeeded"] is False
    assert payload["reason"] == "session_not_due"
    assert payload["new_expires_at"] == payload["previous_expires_at"]
    assert payload["new_expires_at"]
    assert payload["dispatch_triggered"] is False
    assert repository.renewals == []
    assert store.nonces == set()
    assert manager.session_expires_at is not None


def test_probe_renewal_failure_returns_only_a_sanitized_error(monkeypatch, probe_env):
    from services.v71_19_agent_registry_postgres_repository import (
        RegistryRecordConflict,
    )

    repository = _Repository(
        _records(jwk=probe_env["jwk"]),
        renew_error=RegistryRecordConflict(
            "Director identity is inactive or outside the swarm workload contract"
        ),
    )
    store = _MemoryReplayStore()
    app = _live_app(monkeypatch, repository, store)

    with _serve(app) as base_url:
        monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", base_url)
        response = httpx.post(base_url + PROBE_PATH, timeout=30)

    assert response.status_code == 502, response.text
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["renewal_succeeded"] is False
    assert payload["dispatch_triggered"] is False
    assert payload["reason"].startswith("renewal_failed:")
    assert payload["reason"].count(":") == 1
    body = response.text
    assert "Director identity is inactive" not in body
    assert "RegistryRecordConflict" not in body
    assert "Traceback" not in body
    assert len(repository.renewals) == 1


@pytest.mark.parametrize("case", ["revoked_key", "wrong_key", "missing_swarm", "extra_grant"])
def test_probe_rejects_out_of_contract_key_or_scopes(monkeypatch, probe_env, case):
    kwargs = {}
    if case == "revoked_key":
        kwargs = {"key_status": "revoked", "key_revoked": NOW}
    elif case == "wrong_key":
        _, other_jwk = _new_key()
        kwargs = {"key_jwk": other_jwk}
    elif case == "missing_swarm":
        kwargs = {"grants": [
            {
                "permission_id": "perm_read",
                "workspace_id": "workspace-a",
                "agent_id": "director-a",
                "capability": "director:read",
                "effect": "allow",
                "scope_json": {"environment": "production"},
                "version": "1",
                "permission_fingerprint": "",
            }
        ]}
    elif case == "extra_grant":
        base = _records(jwk=probe_env["jwk"])["permissions"]
        kwargs = {"grants": base + [{
            "permission_id": "perm_extra",
            "workspace_id": "workspace-a",
            "agent_id": "director-a",
            "capability": "director:publish",
            "effect": "allow",
            "scope_json": {"environment": "production"},
            "version": "1",
            "permission_fingerprint": "",
        }]}

    repository = _Repository(_records(jwk=probe_env["jwk"], **kwargs))
    store = _MemoryReplayStore()
    app = _live_app(monkeypatch, repository, store)
    with _serve(app) as base_url:
        monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", base_url)
        response = httpx.post(base_url + PROBE_PATH, timeout=30)

    assert response.status_code == 502, response.text
    payload = response.json()
    assert payload["status"] == "failed"
    assert payload["renewal_succeeded"] is False
    assert payload["reason"].startswith("renewal_failed:")
    assert payload["dispatch_triggered"] is False
    assert repository.renewals == []


def test_probe_never_invokes_dispatch_or_the_mission_processor(monkeypatch, probe_env):
    from services.director import scheduled_mission_processor

    calls: list[str] = []

    def _forbidden(*_args, **_kwargs):
        calls.append("dispatch")
        raise AssertionError("dispatch must never run from the probe")

    async def _forbidden_async(*_args, **_kwargs):
        calls.append("processor")
        raise AssertionError("mission processor must never run from the probe")

    monkeypatch.setattr(
        DirectorWorkloadClient, "dispatch_mission", _forbidden, raising=True
    )
    monkeypatch.setattr(
        scheduled_mission_processor.ScheduledMissionProposalProcessor,
        "_dispatch_admitted_mission",
        _forbidden_async,
        raising=True,
    )

    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _live_app(monkeypatch, repository, _MemoryReplayStore())

    with _serve(app) as base_url:
        monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", base_url)
        response = httpx.post(base_url + PROBE_PATH, timeout=30)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "renewed"
    assert calls == []

    source = probe_module.__file__
    with open(source, "r", encoding="utf-8") as handle:
        text = handle.read()
    # Inspect the implementation only: the module docstring states the
    # no-dispatch guarantee and is excluded from the token scan.
    code = text.replace(probe_module.__doc__ or "", "")
    assert "dispatch_mission" not in code
    assert "scheduled_mission_processor" not in code
    assert "_dispatch_admitted_mission" not in code
    assert "orchestration/" not in code
    assert "admit" not in code
    assert "swarm" not in code


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            "director_workload_http_rejected:/director/workload/session-renewal-nonce:403:request_rejected",
            "path=/director/workload/session-renewal-nonce status=403 code=request_rejected",
        ),
        (
            "director_workload_http_rejected:/director/workload/session-renewal:401:workload_credential_or_proof_rejected",
            "path=/director/workload/session-renewal status=401 code=workload_credential_or_proof_rejected",
        ),
        ("some arbitrary exception containing secret material", "unclassified"),
    ],
)
def test_safe_failure_context_reports_only_renewal_route_status_and_code(error, expected):
    exc = RuntimeError(error)
    assert probe_module._safe_failure_context(exc) == expected


def test_probe_response_and_logs_never_contain_secret_material(
    monkeypatch, probe_env, caplog
):
    caplog.set_level("DEBUG")
    repository = _Repository(_records(jwk=probe_env["jwk"]))
    app = _live_app(monkeypatch, repository, _MemoryReplayStore())

    with _serve(app) as base_url:
        monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_TRANSPORT_ORIGIN", base_url)
        response = httpx.post(base_url + PROBE_PATH, timeout=30)

    assert response.status_code == 200, response.text
    payload = response.json()
    assert set(payload).isdisjoint(
        {"session_id", "access_token", "possession_proof", "private_key", "proof"}
    )
    logs = "\n".join(record.getMessage() for record in caplog.records)
    for leaked in (
        probe_env["seed"],
        probe_env["jwk"]["x"],
        "wds_renewed",
        "access_token",
        "possession_proof",
        "BEGIN PRIVATE KEY",
    ):
        assert leaked not in response.text
        assert leaked not in logs


# ── core configuration guards ───────────────────────────────────────────────


def test_probe_reports_missing_configuration_without_values(monkeypatch, probe_env):
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_AGENT_ID")
    with pytest.raises(probe_module.DirectorWorkloadProbeConfigurationError) as caught:
        probe_module.run_director_workload_session_renewal_probe(
            workspace_id="workspace-a"
        )
    assert str(caught.value) == "probe_setting_missing:KDO_DIRECTOR_WORKLOAD_AGENT_ID"


def test_probe_rejects_invalid_workspace_input(monkeypatch, probe_env):
    with pytest.raises(probe_module.DirectorWorkloadProbeConfigurationError) as caught:
        probe_module.run_director_workload_session_renewal_probe(
            workspace_id="../other-workspace"
        )
    assert str(caught.value) == "probe_workspace_invalid"


def test_probe_rejects_workspace_that_is_not_the_configured_director_workspace(
    monkeypatch, probe_env
):
    with pytest.raises(probe_module.DirectorWorkloadProbeConfigurationError) as caught:
        probe_module.run_director_workload_session_renewal_probe(
            workspace_id="workspace-b"
        )
    assert str(caught.value) == "probe_workspace_not_configured_director_workspace"


def test_probe_rejects_invalid_proof_key_without_echoing_it(monkeypatch, probe_env):
    monkeypatch.setenv("KDO_DIRECTOR_AGENT_PROOF_KEY_B64", "not-a-valid-seed")
    with pytest.raises(probe_module.DirectorWorkloadProbeConfigurationError) as caught:
        probe_module.run_director_workload_session_renewal_probe(
            workspace_id="workspace-a"
        )
    assert str(caught.value) == (
        "probe_director_identity_invalid:director_workload_proof_key_invalid"
    )
    assert "not-a-valid-seed" not in str(caught.value)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, 10.0), ("1", 2.0), ("9999", 30.0), ("not-a-number", 10.0)],
)
def test_probe_timeout_is_bounded(monkeypatch, configured, expected):
    if configured is None:
        monkeypatch.delenv(probe_module.PROBE_TIMEOUT_ENV, raising=False)
    else:
        monkeypatch.setenv(probe_module.PROBE_TIMEOUT_ENV, configured)
    assert probe_module._bounded_timeout(None) == expected


# ── CLI fallback ────────────────────────────────────────────────────────────


def test_cli_requires_explicit_opt_in(monkeypatch, capsys):
    from scripts import director_workload_session_renewal_probe as cli

    monkeypatch.delenv(probe_module.PROBE_ENABLE_ENV, raising=False)
    assert cli.run() == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "blocked"
    assert payload["reason"] == "explicit_probe_opt_in_required"


def test_cli_requires_configured_director_workspace(monkeypatch, capsys, probe_env):
    from scripts import director_workload_session_renewal_probe as cli

    monkeypatch.delenv(probe_module.PROBE_WORKSPACE_ENV, raising=False)
    assert cli.run() == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "blocked"
    assert payload["reason"] == "director_workspace_configuration_required"


def test_cli_reports_sanitized_probe_result(monkeypatch, capsys, probe_env):
    from scripts import director_workload_session_renewal_probe as cli

    monkeypatch.setattr(
        cli,
        "run_director_workload_session_renewal_probe",
        lambda *, workspace_id: {
            "status": "renewed",
            "renewal_succeeded": True,
            "workspace_id": workspace_id,
            "dispatch_triggered": False,
        },
    )
    assert cli.run() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "renewed"
    assert payload["workspace_id"] == "workspace-a"


def test_cli_returns_failure_exit_code_for_failed_renewal(
    monkeypatch, capsys, probe_env
):
    from scripts import director_workload_session_renewal_probe as cli

    monkeypatch.setattr(
        cli,
        "run_director_workload_session_renewal_probe",
        lambda *, workspace_id: {
            "status": "failed",
            "renewal_succeeded": False,
            "reason": "renewal_failed:request_rejected",
        },
    )
    assert cli.run() == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
