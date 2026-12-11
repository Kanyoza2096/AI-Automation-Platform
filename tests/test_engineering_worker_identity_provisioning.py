from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from services.director import workload_identity_api as api
from services.v71_19_agent_registry_postgres_repository import (
    PostgresAgentRegistryRepository,
    RegistryRecordConflict,
)
from services.v71_1_agent_identity import AgentIdentity, AgentStatus


class RecordingRepository:
    def __init__(self, *, duplicate=False):
        self.calls = []
        self.duplicate = duplicate

    def create_engineering_worker_identity(self, **kwargs):
        self.calls.append(kwargs)
        if self.duplicate:
            raise RegistryRecordConflict("already exists")


def _client(monkeypatch, repository, *, operator=("workspace-a", "human-owner", "owner")):
    async def bind_verified_human(request):
        request.state.request_context = SimpleNamespace(
            principal_type="human",
            auth_method="supabase_jwt",
            species_privileges=False,
            workspace_id=operator[0],
            principal_id=operator[1],
            role=operator[2],
            metadata={"authority_source": "verified_kcpg_hmac"},
        )
        request.state.auth_identity = None

    monkeypatch.setattr(api, "require_auth_context", bind_verified_human)
    monkeypatch.setattr(api, "_registry_for_request", lambda _request: repository)
    app = FastAPI()
    api.install_director_workload_identity(app, redis_client=object())
    return TestClient(app)


def test_engineering_worker_identity_is_proposed_and_has_no_authority(monkeypatch):
    repository = RecordingRepository()
    client = _client(monkeypatch, repository)
    response = client.post(
        "/workload/identities/engineering-worker",
        json={
            "worker_id": "kdo-engineering-worker-primary-01",
            "reason": "Register the isolated staging worker identity",
        },
    )

    assert response.status_code == 201
    payload = response.json()
    identity = repository.calls[0]["identity"]
    assert payload["status"] == "proposed"
    assert payload["agent_id"] == identity.agent_id
    import hashlib
    assert identity.agent_id == "kdo-engineering-worker-" + hashlib.sha256(
        b"workspace-a"
    ).hexdigest()[:20]
    assert payload["worker_id"] == "kdo-engineering-worker-primary-01"
    assert identity.workspace_id == "workspace-a"
    assert identity.agent_class == "engineering_worker"
    assert identity.status == AgentStatus.PROPOSED
    assert identity.declared_capabilities == ()
    assert identity.metadata["worker_id"] == payload["worker_id"]
    assert repository.calls[0]["actor_id"] == "human-owner"
    assert payload["permission_grants_created"] == 0
    assert payload["workload_keys_created"] == 0
    assert payload["workload_sessions_created"] == 0
    assert payload["execution_authority"] is False
    assert payload["publishing_authority"] is False
    assert payload["director_authority"] is False


def test_engineering_worker_identity_rejects_non_owner_admin(monkeypatch):
    repository = RecordingRepository()
    client = _client(
        monkeypatch, repository,
        operator=("workspace-a", "human-viewer", "viewer"),
    )
    response = client.post(
        "/workload/identities/engineering-worker",
        json={
            "worker_id": "kdo-engineering-worker-primary-01",
            "reason": "Register the isolated staging worker identity",
        },
    )
    assert response.status_code == 403
    assert repository.calls == []


def test_engineering_worker_identity_duplicate_is_conflict_not_replacement(monkeypatch):
    repository = RecordingRepository(duplicate=True)
    client = _client(monkeypatch, repository)
    response = client.post(
        "/workload/identities/engineering-worker",
        json={
            "worker_id": "kdo-engineering-worker-primary-01",
            "reason": "Register the isolated staging worker identity",
        },
    )
    assert response.status_code == 409
    assert len(repository.calls) == 1


def test_engineering_worker_identity_rejects_invalid_worker_id_and_extra_fields(monkeypatch):
    repository = RecordingRepository()
    client = _client(monkeypatch, repository)
    invalid_id = client.post(
        "/workload/identities/engineering-worker",
        json={"worker_id": "other-worker", "reason": "Register a worker identity"},
    )
    extra = client.post(
        "/workload/identities/engineering-worker",
        json={
            "worker_id": "kdo-engineering-worker-primary-01",
            "reason": "Register the isolated staging worker identity",
            "status": "active",
        },
    )
    assert invalid_id.status_code == 422
    assert extra.status_code == 422
    assert repository.calls == []


class FakeCursor:
    def __init__(self, rowcount=1):
        self.calls = []
        self.rowcount = rowcount

    def execute(self, query, params=None):
        self.calls.append((query, params))

    def fetchone(self):
        return (False, True, False, True, True)

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class FakeConnection:
    def __init__(self, rowcount=1):
        self.cursor_instance = FakeCursor(rowcount)
        self.committed = False
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_args):
        self.committed = exc_type is None
        return False

    def close(self):
        self.closed = True


def _identity():
    identity = AgentIdentity(
        agent_id="kdo-engineering-worker-abc123",
        workspace_id="workspace-a",
        name="KDO Engineering Worker",
        purpose="Workspace-bound dedicated Engineering worker",
        agent_class="engineering_worker",
        status=AgentStatus.PROPOSED,
        declared_capabilities=(),
        metadata={"worker_id": "kdo-engineering-worker-primary-01", "authority": "none"},
    )
    return AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })


def test_repository_atomically_writes_proposed_identity_and_audit_without_grants():
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    repository.create_engineering_worker_identity(
        identity=_identity(), actor_id="human-owner",
        worker_id="kdo-engineering-worker-primary-01",
        reason="Register the isolated staging worker identity",
    )

    calls = connection.cursor_instance.calls
    assert len(calls) == 4
    identity_sql, identity_params = calls[2]
    audit_sql, audit_params = calls[3]
    assert "INSERT INTO public.agent_identities" in identity_sql
    assert "ON CONFLICT (workspace_id, agent_id) DO NOTHING" in identity_sql
    assert identity_params[0:2] == ("workspace-a", "kdo-engineering-worker-abc123")
    assert identity_params[6] == "proposed"
    assert identity_params[7] == "[]"
    assert "INSERT INTO public.agent_workload_identity_audit" in audit_sql
    assert "'engineering_worker_identity_proposed'" in audit_sql
    assert audit_params[0:3] == ("workspace-a", "kdo-engineering-worker-abc123", "human-owner")
    assert connection.committed is True
    assert connection.closed is True


def test_repository_duplicate_rolls_back_before_audit_insert():
    connection = FakeConnection(rowcount=0)
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    with pytest.raises(RegistryRecordConflict, match="already exists"):
        repository.create_engineering_worker_identity(
            identity=_identity(), actor_id="human-owner",
            worker_id="kdo-engineering-worker-primary-01",
            reason="Register the isolated staging worker identity",
        )
    assert len(connection.cursor_instance.calls) == 3
    assert connection.committed is False


@pytest.mark.parametrize(
    "identity",
    [
        AgentIdentity(
            agent_id="bad", workspace_id="workspace-a", name="Bad",
            purpose="Bad identity", agent_class="engineering_worker",
            status=AgentStatus.ACTIVE,
            metadata={"worker_id": "kdo-engineering-worker-primary-01"},
        ),
        AgentIdentity(
            agent_id="bad", workspace_id="workspace-a", name="Bad",
            purpose="Bad identity", agent_class="engineering_worker",
            status=AgentStatus.PROPOSED, declared_capabilities=("director:dispatch",),
            metadata={"worker_id": "kdo-engineering-worker-primary-01"},
        ),
    ],
)
def test_repository_rejects_active_or_capability_bearing_identity(identity):
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })
    with pytest.raises(ValueError, match="authority-free"):
        repository.create_engineering_worker_identity(
            identity=identity, actor_id="human-owner",
            worker_id="kdo-engineering-worker-primary-01",
            reason="Register the isolated staging worker identity",
        )
    assert connection.cursor_instance.calls == []


def test_engineering_worker_activation_is_human_authorized_and_atomic(monkeypatch):
    import base64
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    proposed = _identity()
    class ActivationRepository:
        def __init__(self):
            self.calls = []
        def get_agent_identity(self, *, workspace_id, agent_id):
            assert workspace_id == "workspace-a"
            assert agent_id == proposed.agent_id
            return {
                "workspace_id": proposed.workspace_id, "agent_id": proposed.agent_id,
                "name": proposed.name, "purpose": proposed.purpose,
                "agent_class": proposed.agent_class, "version": proposed.version,
                "status": proposed.status.value,
                "declared_capabilities": [],
                "metadata": dict(proposed.metadata),
                "identity_fingerprint": proposed.identity_fingerprint,
            }
        def activate_engineering_worker_identity(self, **kwargs):
            self.calls.append(kwargs)

    repository = ActivationRepository()
    client = _client(monkeypatch, repository)
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    jwk = {
        "kty": "OKP", "crv": "Ed25519",
        "x": base64.urlsafe_b64encode(raw).rstrip(b"=").decode(),
    }
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "staging")
    response = client.post(
        f"/workload/identities/engineering-worker/{proposed.agent_id}/activate",
        json={
            "worker_id": "kdo-engineering-worker-primary-01",
            "public_jwk": jwk,
            "reason": "Authorize isolated build execution for the worker",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["status"] == "active"
    assert payload["granted_scopes"] == ["engineering:execute_build"]
    assert payload["publishing_authority"] is False
    assert payload["director_authority"] is False
    assert len(repository.calls) == 1
    activation = repository.calls[0]
    assert activation["expected_fingerprint"] == proposed.identity_fingerprint
    assert activation["identity"].status == AgentStatus.ACTIVE
    assert activation["identity"].declared_capabilities == ("engineering:execute_build",)
    assert activation["permission"].capability == "engineering:execute_build"
    assert activation["permission"].scope == {"environment": "staging"}
    assert activation["actor_id"] == "human-owner"


def test_engineering_worker_activation_rejects_wrong_worker_binding(monkeypatch):
    proposed = _identity()
    class ActivationRepository:
        def __init__(self):
            self.calls = []
        def get_agent_identity(self, **_kwargs):
            return {
                "workspace_id": proposed.workspace_id, "agent_id": proposed.agent_id,
                "name": proposed.name, "purpose": proposed.purpose,
                "agent_class": proposed.agent_class, "version": proposed.version,
                "status": proposed.status.value, "declared_capabilities": [],
                "metadata": dict(proposed.metadata),
                "identity_fingerprint": proposed.identity_fingerprint,
            }
        def activate_engineering_worker_identity(self, **kwargs):
            self.calls.append(kwargs)
    repository = ActivationRepository()
    client = _client(monkeypatch, repository)
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_ENVIRONMENT", "staging")
    response = client.post(
        f"/workload/identities/engineering-worker/{proposed.agent_id}/activate",
        json={
            "worker_id": "kdo-engineering-worker-other-01",
            "public_jwk": {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43},
            "reason": "Authorize isolated build execution for the worker",
        },
    )
    assert response.status_code == 409
    assert repository.calls == []


def test_repository_activation_commits_identity_grant_key_session_and_audit_atomically():
    import base64
    from datetime import datetime, timedelta, timezone
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect

    proposed = _identity()
    active = AgentIdentity(**{
        **proposed.__dict__,
        "status": AgentStatus.ACTIVE,
        "declared_capabilities": ("engineering:execute_build",),
        "identity_fingerprint": "",
    })
    active = AgentIdentity(**{
        **active.__dict__, "identity_fingerprint": active.fingerprint()
    })
    permission = AgentCapabilityPermission(
        permission_id="perm-build", workspace_id=active.workspace_id,
        agent_id=active.agent_id, capability="engineering:execute_build",
        effect=PermissionEffect.ALLOW, scope={"environment": "staging"},
    )
    permission = AgentCapabilityPermission(**{
        **permission.__dict__, "permission_fingerprint": permission.fingerprint()
    })
    private = Ed25519PrivateKey.generate()
    raw = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    jwk = {"kty": "OKP", "crv": "Ed25519",
           "x": base64.urlsafe_b64encode(raw).rstrip(b"=").decode()}
    from core.director_workload_identity import public_jwk_thumbprint
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    now = datetime.now(timezone.utc)
    repository.activate_engineering_worker_identity(
        identity=active, expected_fingerprint=proposed.identity_fingerprint,
        permission=permission, key_id="key-build",
        key_thumbprint=public_jwk_thumbprint(jwk), public_jwk=jwk,
        key_expires_at=now + timedelta(days=30), session_id="session-build",
        environment="staging", session_expires_at=now + timedelta(hours=8),
        actor_id="human-owner", reason="Approve bounded Engineering build execution",
    )
    calls = connection.cursor_instance.calls
    assert len(calls) == 7
    assert "UPDATE public.agent_identities" in calls[2][0]
    assert "INSERT INTO public.agent_capability_permissions" in calls[3][0]
    assert "INSERT INTO public.agent_workload_key_bindings" in calls[4][0]
    assert "INSERT INTO public.agent_workload_sessions" in calls[5][0]
    assert "'engineering_worker_identity_activated'" in calls[6][0]
    assert connection.committed is True
    assert connection.closed is True
