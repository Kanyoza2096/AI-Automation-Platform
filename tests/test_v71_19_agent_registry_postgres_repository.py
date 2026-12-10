import pytest
from types import SimpleNamespace

from services.v71_19_agent_registry_postgres_repository import (
    PostgresAgentRegistryRepository,
    RegistryPersistenceUnavailable,
)


class FakeCursor:
    def __init__(self):
        self.calls = []
        self.description = [
            SimpleNamespace(name=name) for name in (
                "workspace_id", "agent_id", "name", "purpose", "agent_class",
                "version", "status", "declared_capabilities", "metadata",
                "identity_fingerprint", "created_at", "updated_at",
            )
        ]
        self.rowcount = 1

    def execute(self, query, params=None):
        self.calls.append((query, params))

    def fetchone(self):
        return (False, True, False, True, True)

    def fetchall(self):
        return []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConnection:
    def __init__(self):
        self.cursor_instance = FakeCursor()
        self.committed = False
        self.closed = False

    def cursor(self):
        return self.cursor_instance

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.committed = exc_type is None
        return False

    def close(self):
        self.closed = True


def test_repository_refuses_missing_dedicated_dsn_without_privileged_fallback(monkeypatch):
    monkeypatch.delenv("KDO_AGENT_REGISTRY_DATABASE_URL", raising=False)
    with pytest.raises(RegistryPersistenceUnavailable):
        PostgresAgentRegistryRepository()


def test_each_transaction_pins_workspace_locally_and_closes_connection():
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)

    assert repository.list_identities("workspace-a") == []

    assert "rolsuper" in connection.cursor_instance.calls[0][0]
    assert "rolbypassrls" in connection.cursor_instance.calls[0][0]
    assert "rolinherit" in connection.cursor_instance.calls[0][0]
    assert "rolcreatedb" in connection.cursor_instance.calls[0][0]
    assert "rolcreaterole" in connection.cursor_instance.calls[0][0]
    assert "pg_has_role(current_user, 'service_role', 'member')" in connection.cursor_instance.calls[0][0]
    assert "pg_auth_members" in connection.cursor_instance.calls[0][0]
    assert connection.cursor_instance.calls[1] == (
        "SELECT set_config('app.workspace_id', %s, true)",
        ("workspace-a",),
    )
    query, params = connection.cursor_instance.calls[2]
    assert "WHERE workspace_id = %s" in query
    assert params == ("workspace-a",)
    assert connection.committed is True
    assert connection.closed is True


def test_blank_workspace_is_rejected_before_connecting():
    called = False

    def connect():
        nonlocal called
        called = True
        return FakeConnection()

    repository = PostgresAgentRegistryRepository(connection_factory=connect)
    with pytest.raises(ValueError, match="workspace_id is required"):
        repository.list_identities(" ")
    assert called is False


def test_migration_keeps_legacy_service_role_access_until_consumer_cutover():
    from pathlib import Path

    migration = Path("migrations/212_v71_19_agent_registry_writer_rls.sql").read_text()
    assert "CREATE ROLE kdo_agent_registry_writer NOLOGIN NOBYPASSRLS" in migration
    assert "FORCE ROW LEVEL SECURITY" in migration
    assert "current_setting('app.workspace_id', true)" in migration
    revoke_statements = [
        line.strip() for line in migration.splitlines()
        if line.strip().upper().startswith("REVOKE ")
    ]
    assert revoke_statements
    assert all("kdo_agent_registry_writer" in line for line in revoke_statements)
    assert all("service_role" not in line for line in revoke_statements)


class RecordingPersistence:
    def __init__(self, fail=False):
        self.identities = []
        self.permissions = []
        self.fail = fail

    def save_identity(self, identity):
        if self.fail:
            raise RuntimeError("database unavailable")
        self.identities.append(identity)

    def save_permission(self, permission):
        if self.fail:
            raise RuntimeError("database unavailable")
        self.permissions.append(permission)


def test_identity_registry_persists_before_exposing_registration():
    from services.v71_1_agent_identity import AgentIdentityRegistry

    store = RecordingPersistence()
    registry = AgentIdentityRegistry("w1", persistence=store)
    identity = registry.register(agent_id="a1", name="Research", purpose="Research tasks",
                                 declared_capabilities=("research",))
    assert registry.get("a1") == identity
    assert store.identities == [identity]


def test_identity_registry_does_not_mutate_memory_when_durable_write_fails():
    from services.v71_1_agent_identity import AgentIdentityRegistry

    registry = AgentIdentityRegistry("w1", persistence=RecordingPersistence(fail=True))
    with pytest.raises(RuntimeError, match="database unavailable"):
        registry.register(agent_id="a1", name="Research", purpose="Research tasks")
    assert registry.get("a1") is None


def test_permission_registry_persists_allow_and_deny_before_memory_mutation():
    from services.v71_1_agent_identity import AgentIdentityRegistry
    from services.v71_2_agent_capability_permissions import AgentCapabilityPermissionRegistry

    store = RecordingPersistence()
    identities = AgentIdentityRegistry("w1")
    identities.register(agent_id="a1", name="Research", purpose="Research tasks",
                        declared_capabilities=("research",))
    permissions = AgentCapabilityPermissionRegistry("w1", identities, persistence=store)
    allowed = permissions.grant(permission_id="p1", agent_id="a1", capability="research")
    denied = permissions.deny(permission_id="p2", agent_id="a1", capability="research",
                               scope={"source": "restricted"})
    assert permissions.get("p1") == allowed
    assert permissions.get("p2") == denied
    assert store.permissions == [allowed, denied]


def test_permission_registry_does_not_mutate_memory_when_durable_write_fails():
    from services.v71_1_agent_identity import AgentIdentityRegistry
    from services.v71_2_agent_capability_permissions import AgentCapabilityPermissionRegistry

    identities = AgentIdentityRegistry("w1")
    identities.register(agent_id="a1", name="Research", purpose="Research tasks",
                        declared_capabilities=("research",))
    permissions = AgentCapabilityPermissionRegistry("w1", identities,
                                                     persistence=RecordingPersistence(fail=True))
    with pytest.raises(RuntimeError, match="database unavailable"):
        permissions.grant(permission_id="p1", agent_id="a1", capability="research")
    assert permissions.list_permissions() == ()

def test_permission_repository_writes_scope_as_json_text():
    from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect

    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    permission = AgentCapabilityPermission(
        permission_id="p1",
        workspace_id="workspace-a",
        agent_id="a1",
        capability="research",
        effect=PermissionEffect.ALLOW,
        scope={"sources": ["approved"]},
        version="1",
    )
    permission = AgentCapabilityPermission(**{
        **permission.__dict__,
        "permission_fingerprint": permission.fingerprint(),
    })

    repository.save_permission(permission)

    query, params = connection.cursor_instance.calls[2]
    assert "scope_json" in query
    assert "scope_json" in query
    assert "::jsonb" not in query
    assert params[5] == '{"sources":["approved"]}'
    assert "ON CONFLICT (permission_id) DO NOTHING" in query
    assert "DO UPDATE" not in query
    assert len(params) == 8
    assert connection.committed is True
    assert connection.closed is True


def test_permission_registry_does_not_mutate_memory_when_deny_persistence_fails():
    from services.v71_1_agent_identity import AgentIdentityRegistry
    from services.v71_2_agent_capability_permissions import AgentCapabilityPermissionRegistry

    identities = AgentIdentityRegistry("w1")
    identities.register(agent_id="a1", name="Research", purpose="Research tasks",
                        declared_capabilities=("research",))
    permissions = AgentCapabilityPermissionRegistry("w1", identities,
                                                     persistence=RecordingPersistence(fail=True))
    with pytest.raises(RuntimeError, match="database unavailable"):
        permissions.deny(permission_id="p1", agent_id="a1", capability="research")
    assert permissions.list_permissions() == ()



def test_v71_18_reads_identity_and_permissions_from_restricted_registry_repository():
    from services.v71_18_workforce_control_plane_persistence import WorkforceControlPlanePersistence

    class FakeRegistryRepository:
        def list_identities(self, workspace_id):
            assert workspace_id == "w1"
            return [{"agent_id": "a1"}]

        def list_permissions(self, workspace_id):
            assert workspace_id == "w1"
            return [{"permission_id": "p1"}]

    class FakeQuery:
        def __init__(self, table, calls):
            self.table_name = table
            self.calls = calls

        def select(self, _columns):
            return self

        def eq(self, _column, _workspace):
            return self

        def execute(self):
            self.calls.append(self.table_name)
            return type("Result", (), {"data": []})()

    class FakeDb:
        def __init__(self):
            self.calls = []

        def table(self, table):
            return FakeQuery(table, self.calls)

    db = FakeDb()
    persistence = WorkforceControlPlanePersistence(
        workspace_id="w1", db=db, registry_repository=FakeRegistryRepository()
    )

    assert persistence._rows("agent_identities") == [{"agent_id": "a1"}]
    assert persistence._rows("agent_capability_permissions") == [{"permission_id": "p1"}]
    assert persistence._rows("agent_memories") == []
    assert db.calls == ["agent_memories"]



def test_identity_repository_create_is_insert_only():
    from types import SimpleNamespace
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    identity = AgentIdentity(
        agent_id="a1", workspace_id="workspace-a", name="Research",
        purpose="Research tasks", status=AgentStatus.PROPOSED,
        declared_capabilities=("research",),
    )
    identity = AgentIdentity(**{
        **identity.__dict__,
        "identity_fingerprint": identity.fingerprint(),
    })

    repository.create_identity(identity)

    query, params = connection.cursor_instance.calls[2]
    assert "ON CONFLICT (workspace_id, agent_id) DO NOTHING" in query
    assert "DO UPDATE" not in query
    assert params[0:2] == ("workspace-a", "a1")
    assert connection.committed is True


def test_identity_repository_refuses_duplicate_create():
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    connection = FakeConnection()
    connection.cursor_instance.rowcount = 0
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    identity = AgentIdentity(
        agent_id="a1", workspace_id="workspace-a", name="Research",
        purpose="Research tasks", status=AgentStatus.PROPOSED,
    )
    identity = AgentIdentity(**{
        **identity.__dict__,
        "identity_fingerprint": identity.fingerprint(),
    })

    with pytest.raises(RegistryRecordConflict, match="already exists"):
        repository.create_identity(identity)
    assert connection.committed is False


def test_identity_status_update_uses_compare_and_swap_fingerprint():
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    identity = AgentIdentity(
        agent_id="a1", workspace_id="workspace-a", name="Research",
        purpose="Research tasks", status=AgentStatus.ACTIVE,
    )
    identity = AgentIdentity(**{
        **identity.__dict__,
        "identity_fingerprint": identity.fingerprint(),
    })

    repository.update_identity(identity, expected_fingerprint="old-fingerprint")

    query, params = connection.cursor_instance.calls[2]
    assert query.lstrip().startswith("UPDATE public.agent_identities")
    assert "SET status = %s" in query
    assert "SET name" not in query
    assert "declared_capabilities =" not in query
    assert "AND identity_fingerprint = %s" in query
    assert params[-1] == "old-fingerprint"
    assert connection.committed is True


def test_identity_status_update_rejects_stale_fingerprint():
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus
    from services.v71_19_agent_registry_postgres_repository import RegistryRecordConflict

    connection = FakeConnection()
    connection.cursor_instance.rowcount = 0
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    identity = AgentIdentity(
        agent_id="a1", workspace_id="workspace-a", name="Research",
        purpose="Research tasks", status=AgentStatus.ACTIVE,
    )
    identity = AgentIdentity(**{
        **identity.__dict__,
        "identity_fingerprint": identity.fingerprint(),
    })

    with pytest.raises(RegistryRecordConflict, match="changed or disappeared"):
        repository.update_identity(identity, expected_fingerprint="stale-fingerprint")
    assert connection.committed is False



def test_repository_rejects_identity_with_missing_or_invalid_fingerprint():
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    identity = AgentIdentity(
        agent_id="a1", workspace_id="workspace-a", name="Research",
        purpose="Research tasks", status=AgentStatus.PROPOSED,
    )

    with pytest.raises(ValueError, match="identity fingerprint is missing or invalid"):
        repository.create_identity(identity)
    assert connection.cursor_instance.calls == []


def test_repository_rejects_permission_with_invalid_fingerprint():
    from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect

    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    permission = AgentCapabilityPermission(
        permission_id="p1", workspace_id="workspace-a", agent_id="a1",
        capability="research", effect=PermissionEffect.ALLOW,
    )

    with pytest.raises(ValueError, match="permission fingerprint is missing or invalid"):
        repository.save_permission(permission)
    assert connection.cursor_instance.calls == []



def test_v71_19_migration_on_disposable_postgres():
    import os
    from pathlib import Path

    dsn = os.getenv("KDO_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("disposable PostgreSQL DSN not configured")

    import psycopg

    migration = Path("migrations/212_v71_19_agent_registry_writer_rls.sql").read_text()
    workload_migration = Path("migrations/213_v71_20_director_workload_key_sessions.sql").read_text()
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS public.agent_identities CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_capability_permissions CASCADE")
        conn.execute("DROP ROLE IF EXISTS kdo_agent_registry_writer")
        conn.execute("DROP ROLE IF EXISTS service_role")
        conn.execute("DROP ROLE IF EXISTS anon")
        conn.execute("DROP ROLE IF EXISTS authenticated")
        conn.execute("CREATE ROLE service_role NOLOGIN BYPASSRLS")
        conn.execute("CREATE ROLE anon NOLOGIN")
        conn.execute("CREATE ROLE authenticated NOLOGIN")
        conn.execute("""
            CREATE TABLE public.agent_identities (
                workspace_id text NOT NULL,
                agent_id text NOT NULL,
                PRIMARY KEY (workspace_id, agent_id)
            )
        """)
        conn.execute("""
            CREATE TABLE public.agent_capability_permissions (
                permission_id text PRIMARY KEY,
                workspace_id text NOT NULL
            )
        """)

        # Execute the actual migration twice to verify syntax and idempotency.
        with conn.cursor() as cursor:
            cursor.execute(migration, prepare=False)
            cursor.execute(migration, prepare=False)
            cursor.execute(workload_migration, prepare=False)
            cursor.execute(workload_migration, prepare=False)

        role = conn.execute("""
            SELECT rolcanlogin, rolsuper, rolbypassrls, rolinherit,
                   rolcreatedb, rolcreaterole, rolreplication
              FROM pg_roles WHERE rolname = 'kdo_agent_registry_writer'
        """).fetchone()
        assert role == (False, False, False, True, False, False, False)

        rls = conn.execute("""
            SELECT bool_and(c.relrowsecurity AND c.relforcerowsecurity)
              FROM pg_class AS c
              JOIN pg_namespace AS n ON n.oid = c.relnamespace
             WHERE n.nspname = 'public'
               AND c.relname IN ('agent_identities', 'agent_capability_permissions', 'agent_workload_key_bindings', 'agent_workload_sessions')
        """).fetchone()[0]
        assert rls is True

        policies = conn.execute("""
            SELECT count(*)
              FROM pg_policies
             WHERE schemaname = 'public'
               AND policyname IN (
                   'kdo_registry_writer_workspace_identity',
                   'kdo_registry_writer_workspace_permissions',
                   'kdo_registry_writer_workspace_workload_keys',
                   'kdo_registry_writer_workspace_workload_sessions'
               )
        """).fetchone()[0]
        assert policies == 4

        privileges = conn.execute("""
            SELECT
                has_schema_privilege('kdo_agent_registry_writer', 'public', 'USAGE'),
                has_schema_privilege('kdo_agent_registry_writer', 'public', 'CREATE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'SELECT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'INSERT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'UPDATE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'DELETE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_key_bindings', 'SELECT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_key_bindings', 'INSERT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_key_bindings', 'UPDATE'),
                has_column_privilege('kdo_agent_registry_writer', 'public.agent_workload_key_bindings', 'revoked_at', 'UPDATE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_key_bindings', 'DELETE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_sessions', 'SELECT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_sessions', 'INSERT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_sessions', 'UPDATE'),
                has_column_privilege('kdo_agent_registry_writer', 'public.agent_workload_sessions', 'revoked_at', 'UPDATE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_workload_sessions', 'DELETE'),
                pg_has_role('service_role', 'kdo_agent_registry_writer', 'member')
        """).fetchone()
        assert privileges == (True, False, True, True, True, False, True, True, False, True, False, True, True, False, True, False, False)

        conn.execute(
            "INSERT INTO public.agent_identities (workspace_id, agent_id) VALUES ('workspace-a', 'agent-a')"
        )
        conn.execute(
            """INSERT INTO public.agent_workload_key_bindings
                   (workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                    expires_at, created_by, creation_reason)
               VALUES ('workspace-a', 'agent-a', 'key-a', 'thumbprint-a',
                       '{"kty":"OKP","crv":"Ed25519","x":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"}'::jsonb,
                       now() + interval '1 day', 'human-1', 'test enrollment')"""
        )
        conn.execute(
            """INSERT INTO public.agent_workload_sessions
                   (workspace_id, agent_id, session_id, key_thumbprint, environment,
                    expires_at, created_by, creation_reason)
               VALUES ('workspace-a', 'agent-a', 'session-a', 'thumbprint-a', 'staging',
                       now() + interval '1 hour', 'human-1', 'test enrollment')"""
        )
        with conn.transaction():
            conn.execute("SELECT set_config('app.actor_id', 'human-2', true)")
            conn.execute("SELECT set_config('app.revocation_reason', 'operator key rotation', true)")
            conn.execute(
                "UPDATE public.agent_workload_key_bindings SET revoked_at = now() WHERE workspace_id = 'workspace-a' AND key_thumbprint = 'thumbprint-a'"
            )
            conn.execute(
                "UPDATE public.agent_workload_sessions SET revoked_at = now() WHERE workspace_id = 'workspace-a' AND session_id = 'session-a'"
            )
        key_state = conn.execute(
            "SELECT status, revoked_by, revocation_reason FROM public.agent_workload_key_bindings WHERE workspace_id = 'workspace-a' AND key_thumbprint = 'thumbprint-a'"
        ).fetchone()
        session_state = conn.execute(
            "SELECT status, revoked_by, revocation_reason FROM public.agent_workload_sessions WHERE workspace_id = 'workspace-a' AND session_id = 'session-a'"
        ).fetchone()
        assert key_state == ("revoked", "human-2", "operator key rotation")
        assert session_state == ("revoked", "human-2", "operator key rotation")
        with pytest.raises(psycopg.Error):
            with conn.transaction():
                conn.execute(
                    "UPDATE public.agent_workload_key_bindings SET key_id = 'reactivated' WHERE workspace_id = 'workspace-a' AND key_thumbprint = 'thumbprint-a'"
                )



@pytest.mark.parametrize(
    "role_state",
    [
        (True, True, False, True, True),   # elevated login attributes
        (False, False, False, True, True), # not a writer-role member
        (False, True, True, True, True),   # inherits service_role
        (False, True, False, False, True), # has another role membership
        (False, True, False, True, False), # writer role inherits another role
    ],
)
def test_registry_repository_rejects_unsafe_database_login(role_state):
    connection = FakeConnection()
    connection.cursor_instance.fetchone = lambda: role_state
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)

    with pytest.raises(RegistryPersistenceUnavailable, match="least-privilege"):
        repository.verify("workspace-a")

    # The workspace GUC must not be set after an identity-role check fails.
    assert len(connection.cursor_instance.calls) == 1
    assert connection.closed is True
    assert connection.committed is False



def test_repository_key_and_session_registration_are_insert_only():
    from core.director_workload_identity import public_jwk_thumbprint
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64

    public = Ed25519PrivateKey.generate().public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": base64.urlsafe_b64encode(public).rstrip(b"=").decode()}
    thumbprint = public_jwk_thumbprint(jwk)
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)

    repository.register_workload_key(
        workspace_id="workspace-a", agent_id="agent-a", key_id="key-a",
        key_thumbprint=thumbprint, public_jwk=jwk,
        expires_at="2030-01-01T00:00:00Z", created_by="human-1",
        creation_reason="Approved Director workload registration",
    )
    query, params = connection.cursor_instance.calls[2]
    assert "INSERT INTO public.agent_workload_key_bindings" in query
    assert "ON CONFLICT DO NOTHING" in query
    assert params[0:4] == ("workspace-a", "agent-a", "key-a", thumbprint)

    session_connection = FakeConnection()
    session_repository = PostgresAgentRegistryRepository(connection_factory=lambda: session_connection)
    session_repository.create_workload_session(
        workspace_id="workspace-a", agent_id="agent-a", session_id="session-a",
        key_thumbprint=thumbprint, environment="staging",
        expires_at="2030-01-01T00:05:00Z", created_by="human-1",
        creation_reason="Approved bounded Director session",
    )
    session_query, session_params = session_connection.cursor_instance.calls[2]
    assert "INSERT INTO public.agent_workload_sessions" in session_query
    assert "ON CONFLICT DO NOTHING" in session_query
    assert session_params[0:5] == ("workspace-a", "agent-a", "session-a", thumbprint, "staging")


def test_repository_key_and_session_revocation_are_conditional():
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    repository.revoke_workload_key(
        workspace_id="workspace-a", key_thumbprint="thumbprint",
        revoked_by="human-1", reason="Key owner requested rotation",
    )
    key_query, key_params = connection.cursor_instance.calls[3]
    assert "SET revoked_at = now()" in key_query
    assert "AND status = 'active'" in key_query
    assert key_params == ("workspace-a", "thumbprint")
    cascade_query, cascade_params = connection.cursor_instance.calls[4]
    assert "UPDATE public.agent_workload_sessions AS s" in cascade_query
    assert "k.status = 'revoked'" in cascade_query
    assert cascade_params == ("workspace-a", "workspace-a", "thumbprint")

    second = FakeConnection()
    session_repository = PostgresAgentRegistryRepository(connection_factory=lambda: second)
    session_repository.revoke_workload_session(
        workspace_id="workspace-a", agent_id="agent-a", session_id="session-a",
        revoked_by="human-1", reason="Session access no longer required",
    )
    query, params = second.cursor_instance.calls[3]
    assert "SET revoked_at = now()" in query
    assert "AND status = 'active'" in query
    assert params == ("workspace-a", "agent-a", "session-a")


def test_register_workload_binding_inserts_key_and_session_atomically():
    from core.director_workload_identity import public_jwk_thumbprint
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64

    public = Ed25519PrivateKey.generate().public_key().public_bytes(
        encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw
    )
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": base64.urlsafe_b64encode(public).rstrip(b"=").decode()}
    thumbprint = public_jwk_thumbprint(jwk)
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    repository.register_workload_binding(
        workspace_id="workspace-a", agent_id="agent-a", key_id="key-a",
        key_thumbprint=thumbprint, public_jwk=jwk,
        key_expires_at="2030-01-01T00:00:00Z", session_id="session-a",
        environment="staging", session_expires_at="2030-01-01T00:05:00Z",
        created_by="human-1", creation_reason="Approved Director workload enrollment",
    )
    calls = connection.cursor_instance.calls
    assert "INSERT INTO public.agent_workload_key_bindings" in calls[2][0]
    assert "INSERT INTO public.agent_workload_sessions" in calls[3][0]
    assert calls[2][1][0:4] == ("workspace-a", "agent-a", "key-a", thumbprint)
    assert calls[3][1][0:5] == ("workspace-a", "agent-a", "session-a", thumbprint, "staging")
    assert connection.committed and connection.closed
