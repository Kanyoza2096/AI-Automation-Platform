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
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS public.agent_identities CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_capability_permissions CASCADE")
        conn.execute("DROP ROLE IF EXISTS kdo_agent_registry_writer")
        conn.execute("DROP ROLE IF EXISTS service_role")
        conn.execute("CREATE ROLE service_role NOLOGIN BYPASSRLS")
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
               AND c.relname IN ('agent_identities', 'agent_capability_permissions')
        """).fetchone()[0]
        assert rls is True

        policies = conn.execute("""
            SELECT count(*)
              FROM pg_policies
             WHERE schemaname = 'public'
               AND policyname IN (
                   'kdo_registry_writer_workspace_identity',
                   'kdo_registry_writer_workspace_permissions'
               )
        """).fetchone()[0]
        assert policies == 2

        privileges = conn.execute("""
            SELECT
                has_schema_privilege('kdo_agent_registry_writer', 'public', 'USAGE'),
                has_schema_privilege('kdo_agent_registry_writer', 'public', 'CREATE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'SELECT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'INSERT'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'UPDATE'),
                has_table_privilege('kdo_agent_registry_writer', 'public.agent_identities', 'DELETE'),
                pg_has_role('service_role', 'kdo_agent_registry_writer', 'member')
        """).fetchone()
        assert privileges == (True, False, True, True, True, False, False)


def test_director_session_expiry_extension_migration_on_disposable_postgres():
    import os
    from pathlib import Path

    dsn = os.getenv("KDO_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("disposable PostgreSQL DSN not configured")

    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute("DROP TABLE IF EXISTS public.agent_workload_sessions CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_workload_key_bindings CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_identities CASCADE")
        for role in ("anon", "authenticated", "service_role", "kdo_agent_registry_writer"):
            conn.execute(
                f"DO $$ BEGIN CREATE ROLE {role} NOLOGIN; "
                "EXCEPTION WHEN duplicate_object THEN NULL; END $$"
            )
        conn.execute(
            """CREATE TABLE public.agent_identities (
                   workspace_id text NOT NULL,
                   agent_id text NOT NULL,
                   PRIMARY KEY (workspace_id, agent_id)
               )"""
        )
        for path in (
            "migrations/213_v71_20_director_workload_key_sessions.sql",
            "migrations/222_v71_21_persistent_director_workload_keys.sql",
            "migrations/229_director_workload_session_expiry_extension.sql",
        ):
            sql = Path(path).read_text()
            with conn.cursor() as cursor:
                cursor.execute(sql, prepare=False)
        # Migration 229 must be safe to re-run.
        with conn.cursor() as cursor:
            cursor.execute(
                Path(
                    "migrations/229_director_workload_session_expiry_extension.sql"
                ).read_text(),
                prepare=False,
            )

        assert conn.execute(
            """SELECT has_column_privilege(
                       'kdo_agent_registry_writer',
                       'public.agent_workload_sessions', 'expires_at', 'UPDATE'),
                      has_column_privilege(
                       'kdo_agent_registry_writer',
                       'public.agent_workload_sessions', 'session_id', 'UPDATE')"""
        ).fetchone() == (True, False)

        conn.execute(
            "INSERT INTO public.agent_identities (workspace_id, agent_id) "
            "VALUES ('ws-test', 'agent-test')"
        )
        conn.execute(
            """INSERT INTO public.agent_workload_key_bindings
                   (workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                    expires_at, created_by, creation_reason, valid_from)
               VALUES ('ws-test', 'agent-test', 'key-1', 'thumb-1', '{}'::jsonb,
                       NULL, 'test', 'test', now() - interval '1 hour')"""
        )
        conn.execute(
            """INSERT INTO public.agent_workload_sessions
                   (workspace_id, agent_id, session_id, key_thumbprint,
                    environment, expires_at, created_by, creation_reason, valid_from)
               VALUES ('ws-test', 'agent-test', 'sess-1', 'thumb-1',
                       'production', now() + interval '1 hour',
                       'test', 'test', now() - interval '1 hour')"""
        )

        with conn.transaction():
            conn.execute(
                "SELECT set_config('app.actor_id', 'machine:agent-test', true), "
                "set_config('app.session_renewal_reason', 'test extension', true)"
            )
            conn.execute(
                "UPDATE public.agent_workload_sessions "
                "SET expires_at = now() + interval '8 hours' "
                "WHERE session_id = 'sess-1'"
            )
        assert conn.execute(
            "SELECT expires_at > now() + interval '7 hours' "
            "FROM public.agent_workload_sessions WHERE session_id = 'sess-1'"
        ).fetchone()[0] is True

        for statement in (
            "UPDATE public.agent_workload_sessions "
            "SET expires_at = now() + interval '13 hours' WHERE session_id = 'sess-1'",
            "UPDATE public.agent_workload_sessions "
            "SET expires_at = now() + interval '9 hours', environment = 'staging' "
            "WHERE session_id = 'sess-1'",
        ):
            with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
                with conn.transaction():
                    conn.execute(
                        "SELECT set_config('app.actor_id', 'machine:agent-test', true), "
                        "set_config('app.session_renewal_reason', 'test extension', true)"
                    )
                    conn.execute(statement)

        with pytest.raises(psycopg.errors.RaiseException, match="immutable"):
            with conn.transaction():
                conn.execute(
                    "SELECT set_config('app.actor_id', 'machine:agent-test', true), "
                    "set_config('app.session_renewal_reason', '', true)"
                )
                conn.execute(
                    "UPDATE public.agent_workload_sessions "
                    "SET expires_at = now() + interval '10 hours' "
                    "WHERE session_id = 'sess-1'"
                )

        with conn.transaction():
            conn.execute(
                "SELECT set_config('app.actor_id', 'machine:agent-test', true), "
                "set_config('app.revocation_reason', 'test revoke', true)"
            )
            conn.execute(
                "UPDATE public.agent_workload_sessions SET revoked_at = now() "
                "WHERE session_id = 'sess-1'"
            )
        assert conn.execute(
            "SELECT status, revoked_by FROM public.agent_workload_sessions "
            "WHERE session_id = 'sess-1'"
        ).fetchone() == ("revoked", "machine:agent-test")

        conn.execute(
            """INSERT INTO public.agent_workload_key_bindings
                   (workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                    expires_at, created_by, creation_reason, valid_from)
               VALUES ('ws-test', 'agent-test', 'key-2', 'thumb-2', '{}'::jsonb,
                       now() + interval '1 day', 'test', 'test',
                       now() - interval '1 hour')"""
        )
        with conn.transaction():
            conn.execute(
                "SELECT set_config('app.actor_id', 'machine:agent-test', true), "
                "set_config('app.key_lifetime_extension_reason', 'test promotion', true)"
            )
            conn.execute(
                "UPDATE public.agent_workload_key_bindings SET expires_at = NULL "
                "WHERE key_id = 'key-2'"
            )
        assert conn.execute(
            "SELECT expires_at FROM public.agent_workload_key_bindings "
            "WHERE key_id = 'key-2'"
        ).fetchone()[0] is None

        conn.execute("DROP TABLE IF EXISTS public.agent_workload_sessions CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_workload_key_bindings CASCADE")
        conn.execute("DROP TABLE IF EXISTS public.agent_identities CASCADE")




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

def test_director_swarm_authority_audit_migration_preserves_existing_events():
    from pathlib import Path

    migration = Path("migrations/225_director_swarm_authority_audit_event.sql").read_text()
    assert "DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check" in migration
    assert "ADD CONSTRAINT agent_workload_identity_audit_event_type_check" in migration
    for event_type in (
        "director_identity_provisioned",
        "director_workload_key_made_non_expiring",
        "director_workload_session_expired_on_renewal",
        "director_workload_session_renewed",
        "director_swarm_authority_granted",
        "engineering_worker_identity_proposed",
        "engineering_worker_identity_activated",
    ):
        assert f"'{event_type}'" in migration


def test_engineering_worker_session_renewal_audit_migration_preserves_existing_events():
    from pathlib import Path

    migration = Path("migrations/226_engineering_worker_session_renewal_audit_events.sql").read_text()
    assert "DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check" in migration
    assert "ADD CONSTRAINT agent_workload_identity_audit_event_type_check" in migration
    for event_type in (
        "director_identity_provisioned",
        "director_workload_session_renewed",
        "engineering_worker_identity_activated",
        "engineering_worker_workload_session_expired",
        "engineering_worker_workload_session_renewed",
    ):
        assert f"'{event_type}'" in migration


@pytest.mark.parametrize("has_expired_session", [False, True])
def test_engineering_worker_session_renewal_preserves_key_and_build_only_grant(has_expired_session):
    from datetime import datetime, timedelta, timezone
    from core.director_workload_identity import public_jwk_thumbprint
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus

    workspace = "workspace-a"
    agent_id = "engineering-worker-a"
    worker_id = "kdo-engineering-worker-primary-01"
    jwk = {"kty": "OKP", "crv": "Ed25519", "x": "A" * 43}
    thumbprint = public_jwk_thumbprint(jwk)
    identity = AgentIdentity(
        agent_id=agent_id, workspace_id=workspace, name="Engineering Worker",
        purpose="Build execution", agent_class="engineering_worker", version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=("engineering:execute_build",),
        metadata={"worker_id": worker_id},
    )
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })
    key_expiry = datetime.now(timezone.utc) + timedelta(days=3)
    class Cursor:
        def __init__(self):
            self.rowcount = 1
            self.fetchone_calls = 0
            self.fetchall_calls = 0
            self.calls = []
        def execute(self, query, params=None):
            self.calls.append((query, params))
        def fetchone(self):
            self.fetchone_calls += 1
            if self.fetchone_calls == 1:
                return (False, True, False, True, True)
            return (
                workspace, agent_id, identity.name, identity.purpose,
                identity.agent_class, identity.version, "active",
                ["engineering:execute_build"], {"worker_id": worker_id},
                identity.identity_fingerprint,
            )
        def fetchall(self):
            self.fetchall_calls += 1
            if self.fetchall_calls == 1:
                return [("key-a", thumbprint, jwk, "active", key_expiry, None)]
            if self.fetchall_calls == 2:
                return [("engineering:execute_build", "allow", {"environment": "production"})]
            if self.fetchall_calls == 3:
                return []
            if self.fetchall_calls == 4:
                return [("expired-session-a",)] if has_expired_session else []
            return []
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
    class Connection:
        def __init__(self):
            self.cursor_instance = Cursor()
            self.committed = False
        def cursor(self):
            return self.cursor_instance
        def __enter__(self):
            return self
        def __exit__(self, exc_type, *args):
            self.committed = exc_type is None
            return False
        def close(self):
            pass

    connection = Connection()
    repository = PostgresAgentRegistryRepository(connection_factory=lambda: connection)
    result = repository.renew_engineering_worker_session(
        workspace_id=workspace, agent_id=agent_id, worker_id=worker_id,
        key_thumbprint=thumbprint, public_jwk=jwk, environment="production",
        session_id="new-session", session_ttl_seconds=28800,
    )
    assert result["session_id"] == "new-session"
    assert result["key_expires_at"] == key_expiry
    assert result["reused"] is False
    assert connection.committed is True
    sql = "\n".join(query for query, _ in connection.cursor_instance.calls)
    assert "UPDATE public.agent_workload_key_bindings" not in sql
    assert any(
        "SELECT capability, effect, scope_json" in query
        and "FROM public.agent_capability_permissions" in query
        for query, _ in connection.cursor_instance.calls
    )
    assert not any(
        "INSERT INTO public.agent_capability_permissions" in query
        or "UPDATE public.agent_capability_permissions" in query
        for query, _ in connection.cursor_instance.calls
    )
    assert "engineering_worker_workload_session_renewed" in sql
    if has_expired_session:
        assert "engineering_worker_workload_session_expired" in sql
        assert "SET revoked_at = now()" in sql
    else:
        assert "engineering_worker_workload_session_expired" not in sql



def test_director_verification_authority_grant_is_atomic_and_audited():
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus
    from services.v71_2_agent_capability_permissions import (
        AgentCapabilityPermission, PermissionEffect,
    )

    workspace = "workspace-a"
    agent_id = "director-agent-a"
    previous = {"director:read", "director:dispatch", "director:swarm"}
    target = previous | {"verification:request", "verification:read"}
    current = AgentIdentity(
        agent_id=agent_id,
        workspace_id=workspace,
        name="KDO Director",
        purpose="Workspace Director",
        agent_class="director",
        version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=tuple(sorted(target)),
        metadata={"verification_authority": "native_verifier_request_and_read_only"},
    )
    identity = AgentIdentity(**{
        **current.__dict__, "identity_fingerprint": current.fingerprint()
    })
    permissions = []
    for capability in ("verification:request", "verification:read"):
        permission = AgentCapabilityPermission(
            permission_id="perm-" + capability,
            workspace_id=workspace,
            agent_id=agent_id,
            capability=capability,
            effect=PermissionEffect.ALLOW,
            scope={"environment": "production"},
            version="1",
        )
        permissions.append(AgentCapabilityPermission(**{
            **permission.__dict__,
            "permission_fingerprint": permission.fingerprint(),
        }))

    connection = FakeConnection()
    connection.cursor_instance.fetchall = lambda: [
        (capability, "allow", {"environment": "production"})
        for capability in sorted(previous)
    ]
    repository = PostgresAgentRegistryRepository(
        connection_factory=lambda: connection
    )
    repository.grant_director_verification_authority(
        identity=identity,
        expected_fingerprint="previous-fingerprint",
        permissions=tuple(permissions),
        actor_id="operator-a",
        reason="Enable independent task verification only",
        environment="production",
    )

    calls = connection.cursor_instance.calls
    assert connection.committed is True
    assert connection.closed is True
    permission_lock = next(
        call for call in calls
        if "SELECT capability, effect, scope_json" in call[0]
    )
    assert "FOR UPDATE" in permission_lock[0]
    update_call = next(
        call for call in calls if "UPDATE public.agent_identities" in call[0]
    )
    assert update_call[1][3] == workspace
    assert update_call[1][4] == agent_id
    assert update_call[1][5] == repository._json(sorted(previous))
    assert update_call[1][6] == "previous-fingerprint"
    permission_inserts = [
        call for call in calls
        if "INSERT INTO public.agent_capability_permissions" in call[0]
    ]
    assert len(permission_inserts) == 2
    assert {call[1][3] for call in permission_inserts} == {
        "verification:request", "verification:read"
    }
    audit_sql, audit_params = calls[-1]
    assert "director_verification_authority_granted" in audit_sql
    assert audit_params[2] == "operator-a"
    assert audit_params[3] == "Enable independent task verification only"
    assert "publishing_authority" in audit_params[4]
    assert "execution_authority" in audit_params[4]


def test_director_verification_authority_rejects_extra_or_missing_scopes():
    from services.v71_1_agent_identity import AgentIdentity, AgentStatus
    from services.v71_2_agent_capability_permissions import (
        AgentCapabilityPermission, PermissionEffect,
    )

    permission_items = []
    for capability in ("verification:request", "verification:read"):
        item = AgentCapabilityPermission(
            permission_id="perm-" + capability,
            workspace_id="workspace-a",
            agent_id="director-agent-a",
            capability=capability,
            effect=PermissionEffect.ALLOW,
            scope={"environment": "production"},
            version="1",
        )
        permission_items.append(AgentCapabilityPermission(**{
            **item.__dict__, "permission_fingerprint": item.fingerprint()
        }))
    identity = AgentIdentity(
        agent_id="director-agent-a",
        workspace_id="workspace-a",
        name="KDO Director",
        purpose="Workspace Director",
        agent_class="director",
        version="1",
        status=AgentStatus.ACTIVE,
        declared_capabilities=(
            "director:read", "director:dispatch",
            "verification:request", "verification:read",
            "director:publish_handoff",
        ),
    )
    identity = AgentIdentity(**{
        **identity.__dict__, "identity_fingerprint": identity.fingerprint()
    })
    connection = FakeConnection()
    repository = PostgresAgentRegistryRepository(
        connection_factory=lambda: connection
    )

    with pytest.raises(ValueError, match="narrow authority contract"):
        repository.grant_director_verification_authority(
            identity=identity,
            expected_fingerprint="previous-fingerprint",
            permissions=tuple(permission_items),
            actor_id="operator-a",
            reason="Invalidly add unsupported publish scope",
            environment="production",
        )
    assert connection.cursor_instance.calls == []
    assert connection.committed is False


def test_director_verification_authority_migration_preserves_existing_audit_events():
    from pathlib import Path

    migration = Path(
        "migrations/232_director_verification_authority_audit_event.sql"
    ).read_text()
    assert "DROP CONSTRAINT IF EXISTS agent_workload_identity_audit_event_type_check" in migration
    assert "ADD CONSTRAINT agent_workload_identity_audit_event_type_check" in migration
    for event_type in (
        "director_identity_provisioned",
        "director_swarm_authority_granted",
        "director_publish_handoff_authority_granted",
        "director_verification_authority_granted",
        "engineering_worker_identity_activated",
        "engineering_worker_workload_session_renewed",
    ):
        assert f"'{event_type}'" in migration
