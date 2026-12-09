import pytest

from services.v71_19_agent_registry_postgres_repository import (
    PostgresAgentRegistryRepository,
    RegistryPersistenceUnavailable,
)


class FakeCursor:
    def __init__(self):
        self.calls = []
        self.description = None
        self.rowcount = 1

    def execute(self, query, params=None):
        self.calls.append((query, params))

    def fetchone(self):
        return (False, True)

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

    assert "rolbypassrls" in connection.cursor_instance.calls[0][0]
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
    assert "REVOKE" not in migration
