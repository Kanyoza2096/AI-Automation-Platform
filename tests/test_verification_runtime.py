import base64
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi.testclient import TestClient

from core.director_workload_identity import WorkloadKeyUnavailable
from services.verification import runtime
from services.verification.runtime import (
    DATABASE_URL_ENV,
    DIRECTOR_AUDIENCE_ENV,
    DIRECTOR_ISSUER_ENV,
    DIRECTOR_PUBLIC_KEY_ENV,
    DIRECTOR_PUBLIC_KEY_ID_ENV,
    DIRECTOR_SERVICE_ID_ENV,
    DPOP_REDIS_URL_ENV,
    DPOP_REDIS_TOKEN_ENV,
    PUBLIC_ORIGIN_ENV,
    REGISTRY_READ_URL_ENV,
    REVIEWER_CALLER_ENV,
    SIGNING_KEY_ID_ENV,
    SIGNING_PRIVATE_KEY_ENV,
    StaticEd25519PublicKeyProvider,
    VERIFIER_ID_ENV,
    VerificationRuntimeConfig,
    VerificationRuntimeConfigurationError,
    create_app_from_environment,
)
from services.verification.key_provider import VerificationSigningKey
from services.verification.service import create_verification_app


def signing_key():
    return VerificationSigningKey(
        verifier_id="kdo-native-verifier",
        key_id="kdo-native-verifier",
        private_key=Ed25519PrivateKey.generate(),
    )


def director_public_key_b64url():
    public = Ed25519PrivateKey.generate().public_key()
    raw = public.public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def environment(**overrides):
    values = {
        VERIFIER_ID_ENV: "kdo-native-verifier",
        SIGNING_KEY_ID_ENV: "kdo-native-verifier",
        SIGNING_PRIVATE_KEY_ENV: base64.b64encode(os.urandom(32)).decode("ascii"),
        DATABASE_URL_ENV: "postgresql://verifier_login@db.internal/verifier",
        DIRECTOR_SERVICE_ID_ENV: "kdo-director-service",
        PUBLIC_ORIGIN_ENV: "https://verifier.example.com",
        DIRECTOR_ISSUER_ENV: "kdo-director",
        DIRECTOR_AUDIENCE_ENV: "kdo-verification-engine",
        DIRECTOR_PUBLIC_KEY_ENV: director_public_key_b64url(),
        DIRECTOR_PUBLIC_KEY_ID_ENV: "kdo-director-workload-v1",
        REGISTRY_READ_URL_ENV: "postgresql://registry_reader@db.internal/registry",
        DPOP_REDIS_URL_ENV: "redis://redis.internal:6379/0",
    }
    values.update(overrides)
    return values


class FakeGateway:
    def __init__(self, *, configured=True, allowed=True):
        self.configured = configured
        self.allowed = allowed

    async def complete_async_structured(self, prompt, **kwargs):
        raise AssertionError("runtime composition must not call the model")

    def health(self):
        return {"providers_configured": self.configured}

    def caller_allowed(self, caller):
        return self.allowed


def test_runtime_config_is_read_from_explicit_environment_only():
    config = VerificationRuntimeConfig.from_environment(environment())

    assert config.verifier_id == "kdo-native-verifier"
    assert config.public_origin == "https://verifier.example.com"
    assert config.reviewer_caller == "verification_reviewer"
    assert config.reviewer_allowed_providers == ()
    assert config.reviewer_max_tokens == 1800
    assert config.max_chain_records == 5000



def test_runtime_config_accepts_upstash_rest_only_with_token():
    values = environment(**{
        DPOP_REDIS_URL_ENV: "https://example.upstash.io",
        DPOP_REDIS_TOKEN_ENV: "upstash-test-token",
    })
    config = VerificationRuntimeConfig.from_environment(values)
    assert config.dpop_redis_url == "https://example.upstash.io"
    assert config.dpop_redis_token == "upstash-test-token"
    assert "upstash-test-token" not in repr(config)


def test_runtime_config_rejects_upstash_rest_without_token():
    values = environment(**{
        DPOP_REDIS_URL_ENV: "https://example.upstash.io",
    })
    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        VerificationRuntimeConfig.from_environment(values)
    assert DPOP_REDIS_TOKEN_ENV in excinfo.value.invalid


def test_upstash_rest_dpop_transport_uses_atomic_distributed_commands(monkeypatch):
    calls = []

    class Response:
        status_code = 200
        def __init__(self, payload):
            self.payload = payload
        def json(self):
            return self.payload

    class Session:
        def __init__(self):
            self.headers = {}
        def get(self, url, timeout):
            calls.append(("GET", url, timeout, dict(self.headers)))
            return Response({"result": "PONG"})
        def post(self, url, json, timeout):
            calls.append(("POST", url, json, timeout, dict(self.headers)))
            if json[0] == "SET":
                return Response({"result": "OK"})
            return Response({"result": 1})
        def close(self):
            calls.append(("CLOSE",))

    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=Session))
    client = runtime.UpstashRESTDPoPClient(
        "https://example.upstash.io", "test-token"
    )
    assert client.ping() is True

    from core.director_workload_identity import RedisDPoPReplayStore
    store = RedisDPoPReplayStore(client)
    assert store.issue_nonce(
        key_thumbprint="thumb", session_id="session",
        purpose="resource", nonce="nonce-1", ttl_seconds=60,
    )
    assert store.consume_nonce_and_claim_proof(
        key_thumbprint="thumb", session_id="session",
        purpose="resource", nonce="nonce-1", proof_jti="proof-1",
        ttl_seconds=120,
    )

    set_call = next(call for call in calls if call[0] == "POST" and call[2][0] == "SET")
    eval_call = next(call for call in calls if call[0] == "POST" and call[2][0] == "EVAL")
    assert set_call[2][-2:] == ["EX", 60]
    assert "NX" in set_call[2]
    assert eval_call[2][2] == "2"
    assert eval_call[2][1].count("redis.call") >= 4
    assert set_call[4]["Authorization"] == "Bearer test-token"
    client.close()


def test_upstash_rest_dpop_transport_fails_closed_on_http_error(monkeypatch):
    class Response:
        status_code = 401
        def json(self):
            return {"error": "unauthorized"}
    class Session:
        def __init__(self):
            self.headers = {}
        def get(self, url, timeout):
            return Response()
    monkeypatch.setitem(sys.modules, "requests", SimpleNamespace(Session=Session))
    client = runtime.UpstashRESTDPoPClient(
        "https://example.upstash.io", "bad-token"
    )
    with pytest.raises(RuntimeError, match="Upstash REST request failed"):
        client.ping()


def test_runtime_config_reports_missing_variables_without_values():
    values = environment()
    del values[VERIFIER_ID_ENV]
    del values[DATABASE_URL_ENV]

    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        VerificationRuntimeConfig.from_environment(values)

    assert set(excinfo.value.missing) == {VERIFIER_ID_ENV, DATABASE_URL_ENV}
    assert "postgresql://" not in str(excinfo.value)


@pytest.mark.parametrize(
    "overrides, invalid",
    [
        ({PUBLIC_ORIGIN_ENV: "http://verifier.example.com"}, PUBLIC_ORIGIN_ENV),
        ({PUBLIC_ORIGIN_ENV: "https://verifier.example.com/path"}, PUBLIC_ORIGIN_ENV),
        ({SIGNING_KEY_ID_ENV: "other-verifier"}, SIGNING_KEY_ID_ENV),
        ({SIGNING_PRIVATE_KEY_ENV: "not-base64"}, SIGNING_PRIVATE_KEY_ENV),
        ({SIGNING_PRIVATE_KEY_ENV: base64.b64encode(b"short").decode()}, SIGNING_PRIVATE_KEY_ENV),
        ({DIRECTOR_PUBLIC_KEY_ENV: "not-a-key"}, DIRECTOR_PUBLIC_KEY_ENV),
        ({DATABASE_URL_ENV: "mysql://db/verifier"}, DATABASE_URL_ENV),
        ({REGISTRY_READ_URL_ENV: "https://db/registry"}, REGISTRY_READ_URL_ENV),
        ({DPOP_REDIS_URL_ENV: "http://redis"}, DPOP_REDIS_URL_ENV),
    ],
)
def test_runtime_config_rejects_invalid_values_by_name_only(overrides, invalid):
    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        VerificationRuntimeConfig.from_environment(environment(**overrides))

    assert invalid in excinfo.value.invalid
    assert "not-a-key" not in str(excinfo.value)
    assert "not-base64" not in str(excinfo.value)


def test_runtime_config_rejects_unsafe_reviewer_caller_and_provider_list():
    values = environment(
        **{
            REVIEWER_CALLER_ENV: "x" * 65,
        }
    )

    with pytest.raises(VerificationRuntimeConfigurationError) as excinfo:
        VerificationRuntimeConfig.from_environment(values)

    assert REVIEWER_CALLER_ENV in excinfo.value.invalid


def test_runtime_config_signs_with_the_configured_seed():
    values = environment()
    config = VerificationRuntimeConfig.from_environment(values)

    key = config.signing_key()

    raw = key.private_key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    expected = Ed25519PrivateKey.from_private_bytes(
        base64.b64decode(values[SIGNING_PRIVATE_KEY_ENV])
    )
    assert raw == expected.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )


def test_static_provider_only_trusts_the_configured_public_key():
    provider = StaticEd25519PublicKeyProvider(
        key_id="kdo-director-workload-v1",
        public_key_b64url=director_public_key_b64url(),
    )

    assert provider.verification_key("kdo-director-workload-v1") is not None
    with pytest.raises(WorkloadKeyUnavailable, match="unknown Director"):
        provider.verification_key("other-key")
    with pytest.raises(WorkloadKeyUnavailable, match="does not hold Director"):
        provider.signing_key("kdo-director-workload-v1")


def test_runtime_composes_app_without_connecting_or_mutating():
    config = VerificationRuntimeConfig.from_environment(environment())

    app = create_app_from_environment(config, gateway=FakeGateway())

    paths = {route.path for route in app.routes}
    assert "/health/live" in paths
    assert "/health/ready" in paths
    assert any(path.startswith("/internal/verification/") for path in paths)
    assert app.state.kdo_verification_engine.verifier_id == "kdo-native-verifier"
    assert app.state.kdo_verification_director_service_id == "kdo-director-service"
    assert not hasattr(runtime, "app")


def test_reviewer_readiness_probe_fails_closed_on_missing_provider_or_caller():
    with pytest.raises(RuntimeError, match="reviewer_providers_not_configured"):
        runtime._reviewer_probe(FakeGateway(configured=False), "verification_reviewer")()
    with pytest.raises(RuntimeError, match="reviewer_caller_not_allowed"):
        runtime._reviewer_probe(FakeGateway(allowed=False), "verification_reviewer")()


def test_database_probe_bundle_contains_all_workspace_fenced_sources():
    probes = runtime._database_probes("postgresql://verifier_login@db.internal/verifier")

    assert set(probes) == {"database"}
    assert set(runtime.READABLE_TABLES) == {
        "kdo_verification_records",
        "kdo_verification_workspace_bindings",
        "director_tasks",
        "director_missions",
        "director_mission_events",
        "kdo_system_testing_evidence",
    }


class ProbeCursor:
    def __init__(self, *, policy_state=(True, True, True, False, False)):
        self.query = ""
        self.params = None
        self.policy_state = policy_state
        self.source_tables = []

    def execute(self, query, params=None):
        self.query = query
        self.params = params
        if query.startswith("SELECT 1 FROM public."):
            self.source_tables.append(query.split("public.", 1)[1].split(" ", 1)[0])

    def fetchone(self):
        if "FROM pg_roles AS r" in self.query:
            return (False, True, False, True, True)
        if "FROM public.kdo_verification_workspace_bindings" in self.query:
            return ("ws-1", True)
        if "FROM pg_class AS c" in self.query:
            return self.policy_state
        return None

    def fetchall(self):
        if "FROM public.kdo_verification_workspace_bindings" in self.query:
            return [("ws-1",)]
        return []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ProbeConnection:
    def __init__(self, cursor):
        self.cursor_instance = cursor
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        self.closed = True


def test_database_readiness_requires_forced_rls_and_workspace_policy(monkeypatch):
    cursor = ProbeCursor()
    connection = ProbeConnection(cursor)
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        SimpleNamespace(connect=lambda *args, **kwargs: connection),
    )

    runtime._database_probes(
        "postgresql://verifier_login@db.internal/verifier"
    )["database"]()

    assert set(cursor.source_tables) == set(runtime.READABLE_TABLES)
    assert connection.closed is True


@pytest.mark.parametrize(
    "policy_state",
    [
        (False, False, True, False, False),
        (True, False, True, False, False),
        (True, True, False, False, False),
        (True, True, True, True, False),
        (True, True, True, False, True),
    ],
)
def test_database_readiness_fails_when_a_source_is_not_workspace_fenced(monkeypatch, policy_state):
    cursor = ProbeCursor(policy_state=policy_state)
    connection = ProbeConnection(cursor)
    monkeypatch.setitem(
        sys.modules,
        "psycopg",
        SimpleNamespace(connect=lambda *args, **kwargs: connection),
    )

    with pytest.raises(RuntimeError, match="verification_table_not_workspace_fenced"):
        runtime._database_probes(
            "postgresql://verifier_login@db.internal/verifier"
        )["database"]()


def test_readiness_route_reports_probe_failures_without_details():
    app = create_verification_app(
        signing_key=signing_key(),
        evidence_source=object(),
        reviewer=object(),
        record_store=object(),
        workload_authenticator=object(),
        canonical_task_source=object(),
        expected_director_service_id="kdo-director-service",
        readiness_probes={
            "database": lambda: None,
            "reviewer": lambda: (_ for _ in ()).throw(
                RuntimeError("postgresql://user:secret@db/verifier")
            ),
        },
    )
    response = TestClient(app).get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "ok", "reviewer": "unavailable"},
        "check_reasons": {
            "reviewer": {
                "reason_code": "unexpected",
                "error_class": "RuntimeError",
            }
        },
    }
    assert "secret" not in response.text


def test_readiness_route_reports_a_sanitized_reason_code_without_secrets():
    class DatabaseAuthenticationError(Exception):
        sqlstate = "28P01"

    def database():
        raise DatabaseAuthenticationError(
            "postgresql://kdo_verification_writer_login:s3cr3t-pw@db.internal/kdo"
        )

    app = create_verification_app(
        signing_key=signing_key(),
        evidence_source=object(),
        reviewer=object(),
        record_store=object(),
        workload_authenticator=object(),
        canonical_task_source=object(),
        expected_director_service_id="kdo-director-service",
        readiness_probes={"database": database},
    )
    response = TestClient(app).get("/health/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "unavailable"},
        "check_reasons": {
            "database": {
                "reason_code": "authentication_failed",
                "error_class": "DatabaseAuthenticationError",
                "sqlstate_class": "28",
                "sqlstate_code": "28P01",
            }
        },
    }
    for secret in ("s3cr3t-pw", "db.internal", "kdo_verification_writer_login", "postgresql://"):
        assert secret not in response.text


def test_readiness_route_reports_ready_when_all_probes_succeed():
    async def ok():
        return None

    app = create_verification_app(
        signing_key=signing_key(),
        evidence_source=object(),
        reviewer=object(),
        record_store=object(),
        workload_authenticator=object(),
        canonical_task_source=object(),
        expected_director_service_id="kdo-director-service",
        readiness_probes={"database": ok},
    )
    response = TestClient(app).get("/health/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "checks": {"database": "ok"}}


def test_verifier_migration_provisions_workspace_fenced_source_access():
    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "20261216103000_native_kdo_verification_records.sql"
    ).read_text(encoding="utf-8")

    for table in (
        "director_tasks",
        "director_missions",
        "director_mission_events",
        "kdo_system_testing_evidence",
        "kdo_verification_workspace_bindings",
    ):
        assert f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY" in migration
        assert f"ALTER TABLE public.{table} FORCE ROW LEVEL SECURITY" in migration

    assert "kdo_verification_writer_workspace_scope" in migration
    assert "kdo_verification_writer_own_binding" in migration
    assert "database_role_name = session_user::text" in migration
    assert "workspace_id = current_setting('app.workspace_id', true)" in migration
    assert "service_role_must_bypass_rls_for_existing_backend_access" in migration



def test_registry_probe_is_read_only_and_checks_connectivity(monkeypatch):
    calls = []
    class Cursor:
        def execute(self, query, params=None):
            calls.append(query)
        def fetchone(self): return (1,)
        def __enter__(self): return self
        def __exit__(self, *args): return False
    class Connection:
        def __init__(self): self.c = Cursor(); self.closed = False
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def cursor(self): return self.c
        def close(self): self.closed = True
    connection = Connection()
    class Psycopg:
        @staticmethod
        def connect(*args, **kwargs): return connection
    monkeypatch.setitem(sys.modules, "psycopg", Psycopg)
    runtime._registry_probe("postgresql://registry_reader@db/registry")()
    assert any("SET TRANSACTION READ ONLY" in q.upper() for q in calls)
    assert calls[-1] == "SELECT 1"
    assert connection.closed


def test_redis_probe_requires_successful_ping(monkeypatch):
    class Redis:
        def ping(self): return True
        def close(self): pass
    monkeypatch.setattr(runtime, "_redis_client", lambda url, token="": Redis())
    runtime._redis_probe("redis://redis.internal:6379/0")()
    class FailedRedis(Redis):
        def ping(self): return False
    monkeypatch.setattr(runtime, "_redis_client", lambda url, token="": FailedRedis())
    with pytest.raises(RuntimeError, match="dpop_redis_probe_failed"):
        runtime._redis_probe("redis://redis.internal:6379/0")()
