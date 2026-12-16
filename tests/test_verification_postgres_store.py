import json
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    build_verification_record,
    sign_verification_record,
)
from services.verification.postgres_store import (
    PostgresVerificationRecordStore,
    VerificationRecordConflict,
    VerificationStoreUnavailable,
)


def signed_record():
    key = Ed25519PrivateKey.generate()
    record = build_verification_record(
        verification_id="verify-1",
        workspace_id="ws-1",
        mission_id="mission-1",
        task_id="task-1",
        verifier_id="kdo-native-verifier",
        producer_id="content-drafter",
        method="independent_test",
        independent=True,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + __import__("hashlib").sha256(b"evidence-1").hexdigest(),
        ),
        result="PASS",
        reason="Evidence satisfies the acceptance criteria.",
    )
    return sign_verification_record(
        record, key, signer_key_id="kdo-native-verifier"
    )


class FakeCursor:
    def __init__(self, *, rowcount=1, existing=None):
        self.calls = []
        self.rowcount = rowcount
        self.existing = existing

    def execute(self, query, params=None):
        self.calls.append((query, params))

    def fetchone(self):
        if len(self.calls) == 1:
            return (False, True, False, True, True)
        return self.existing

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConnection:
    def __init__(self, *, rowcount=1, existing=None):
        self.cursor_instance = FakeCursor(rowcount=rowcount, existing=existing)
        self.closed = False
        self.committed = False

    def cursor(self):
        return self.cursor_instance

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.committed = exc_type is None
        return False

    def close(self):
        self.closed = True


def test_store_requires_dedicated_dsn_without_privileged_fallback(monkeypatch):
    monkeypatch.delenv("KDO_VERIFICATION_DATABASE_URL", raising=False)
    with pytest.raises(VerificationStoreUnavailable, match="privileged fallback"):
        PostgresVerificationRecordStore()


def test_store_persists_signed_record_with_workspace_pinned_transaction():
    connection = FakeConnection()
    store = PostgresVerificationRecordStore(
        connection_factory=lambda: connection
    )
    record = signed_record()

    store.persist(record)

    calls = connection.cursor_instance.calls
    assert "kdo_verification_writer" in calls[0][0]
    assert "service_role" in calls[0][0]
    assert calls[1] == (
        "SELECT set_config('app.workspace_id', %s, true)", ("ws-1",)
    )
    query, params = calls[2]
    assert "INSERT INTO public.kdo_verification_records" in query
    assert "ON CONFLICT (verification_id) DO NOTHING" in query
    assert params[0:8] == (
        "verify-1", "ws-1", "mission-1", "task-1",
        "kdo-native-verifier", "content-drafter",
        "kdo-native-verifier", "PASS",
    )
    assert json.loads(params[9])["signature"] == record.signature
    assert connection.committed is True
    assert connection.closed is True


def test_store_duplicate_identical_record_is_idempotent():
    record = signed_record()
    from services.director.evidence_verification import verification_binding_hash

    connection = FakeConnection(
        rowcount=0,
        existing=("ws-1", "mission-1", "task-1", verification_binding_hash(record)),
    )
    store = PostgresVerificationRecordStore(
        connection_factory=lambda: connection
    )

    store.persist(record)

    assert "SELECT workspace_id, mission_id, task_id, record_hash" in (
        connection.cursor_instance.calls[3][0]
    )
    assert connection.committed is True


def test_store_rejects_duplicate_id_with_different_hash():
    connection = FakeConnection(
        rowcount=0,
        existing=("ws-1", "mission-1", "task-1", "0" * 64),
    )
    store = PostgresVerificationRecordStore(
        connection_factory=lambda: connection
    )

    with pytest.raises(VerificationRecordConflict, match="already_bound"):
        store.persist(signed_record())


def test_store_rejects_unsigned_or_non_independent_records_before_connecting():
    record = signed_record()
    unsigned = record.__class__(**{
        **record.__dict__,
        "signature": "",
        "signer_key_id": "",
    })
    called = False

    def connect():
        nonlocal called
        called = True
        return FakeConnection()

    store = PostgresVerificationRecordStore(connection_factory=connect)
    with pytest.raises(ValueError, match="signed_independent"):
        store.persist(unsigned)
    assert called is False


def test_store_rejects_workspace_missing_before_connecting():
    called = False

    def connect():
        nonlocal called
        called = True
        return FakeConnection()

    store = PostgresVerificationRecordStore(connection_factory=connect)
    with pytest.raises(ValueError, match="workspace_id is required"):
        with store._transaction(" "):
            pass
    assert called is False


def test_migration_defines_append_only_scope_guard_and_no_service_role_grant():
    from pathlib import Path

    migration = Path(
        "migrations/20261216103000_native_kdo_verification_records.sql"
    ).read_text()
    assert "CREATE ROLE kdo_verification_writer NOLOGIN NOBYPASSRLS" in migration
    assert "FORCE ROW LEVEL SECURITY" in migration
    assert "current_setting('app.workspace_id', true)" in migration
    assert "BEFORE UPDATE OR DELETE" in migration
    assert "GRANT SELECT, INSERT ON TABLE public.kdo_verification_records TO kdo_verification_writer" in migration
    assert "TO service_role" in migration  # revocation only, never a grant
    assert "GRANT" not in "\n".join(
        line for line in migration.splitlines()
        if "service_role" in line and line.strip().startswith("GRANT")
    )
