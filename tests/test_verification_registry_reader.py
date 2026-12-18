from types import SimpleNamespace

import pytest

from services.verification.registry_reader import (
    PostgresVerificationRegistryReader,
    VerificationRegistryReadUnavailable,
)


class Cursor:
    def __init__(self, *, role_state=(False, True, False, True, True), bindings=None):
        self.calls = []
        self.role_state = role_state
        self.bindings = bindings if bindings is not None else [("ws-a", True)]
        self.description = [SimpleNamespace(name=name) for name in (
            "workspace_id", "agent_id", "name"
        )]

    def execute(self, query, params=None):
        self.calls.append((query, params))

    def fetchone(self):
        if "FROM pg_roles" in self.calls[-1][0]:
            return self.role_state
        return None

    def fetchall(self):
        if "FROM public.kdo_verification_workspace_bindings" in self.calls[-1][0]:
            return self.bindings
        return []


class Connection:
    def __init__(self, cursor):
        self.c = cursor
        self.closed = False

    def cursor(self):
        return self.c

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        self.closed = True


def test_registry_reader_is_read_only_and_requires_exact_workspace_binding():
    cursor = Cursor()
    connection = Connection(cursor)
    reader = PostgresVerificationRegistryReader(lambda: connection)

    result = reader.get_workload_grant_records(
        workspace_id="ws-a", agent_id="director", key_thumbprint="thumb"
    )

    assert result == {"identity": None, "key": None, "sessions": [], "permissions": []}
    assert "SET TRANSACTION READ ONLY" in cursor.calls[0][0]
    assert "kdo_agent_registry_reader" in cursor.calls[1][0]
    assert "service_role" in cursor.calls[1][0]
    assert "session_user" in cursor.calls[2][0]
    assert connection.closed


@pytest.mark.parametrize(
    "role_state",
    [
        (True, True, False, True, True),
        (False, False, False, True, True),
        (False, True, True, True, True),
        (False, True, False, False, True),
        (False, True, False, True, False),
    ],
)
def test_registry_reader_rejects_privileged_or_wrong_role_membership(role_state):
    cursor = Cursor(role_state=role_state)
    connection = Connection(cursor)
    reader = PostgresVerificationRegistryReader(lambda: connection)

    with pytest.raises(VerificationRegistryReadUnavailable):
        reader.get_workload_grant_records(
            workspace_id="ws-a", agent_id="director", key_thumbprint="thumb"
        )
    assert connection.closed


@pytest.mark.parametrize("bindings", [[], [("ws-b", True)], [("ws-a", False)], [("ws-a", True), ("ws-a", True)]])
def test_registry_reader_rejects_missing_disabled_ambiguous_or_wrong_workspace(bindings):
    cursor = Cursor(bindings=bindings)
    connection = Connection(cursor)
    reader = PostgresVerificationRegistryReader(lambda: connection)

    with pytest.raises(VerificationRegistryReadUnavailable, match="not bound"):
        reader.get_workload_grant_records(
            workspace_id="ws-a", agent_id="director", key_thumbprint="thumb"
        )
    assert connection.closed


def test_registry_reader_rejects_blank_identifiers_before_connecting():
    called = False

    def connect():
        nonlocal called
        called = True
        return Connection(Cursor())

    reader = PostgresVerificationRegistryReader(connect)
    with pytest.raises(ValueError):
        reader.get_workload_grant_records(
            workspace_id=" ", agent_id="director", key_thumbprint="thumb"
        )
    assert not called


def test_migration_grants_select_only_and_binds_registry_reads_to_session_user():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "233_verification_registry_readonly_role.sql"
    ).read_text(encoding="utf-8")

    assert "CREATE ROLE kdo_agent_registry_reader NOLOGIN INHERIT NOBYPASSRLS" in migration
    assert "GRANT SELECT ON TABLE" in migration
    assert "kdo_verification_registry_reader_own_binding" in migration
    assert "database_role_name = session_user::text" in migration
    assert migration.count("workspace_id = (") == 4
    assert "kdo_agent_registry_writer" not in migration
    assert "GRANT INSERT" not in migration
    assert "GRANT UPDATE" not in migration
    assert "GRANT DELETE" not in migration
