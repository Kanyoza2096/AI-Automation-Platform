"""Verifier-side durable verified-outcome projection.

Deterministic tests: no network, no model, no production state. They prove the
attribution is resolved only from canonical task results (never agent bindings),
that ambiguous multi-agent tasks fail closed, that rows are immutable and
idempotent, and that the projection is signed and independently verifiable.
"""
from __future__ import annotations

import hashlib
import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from services.director.evidence_verification import (
    build_verification_record,
    sign_verification_record,
    verification_binding_hash,
)
from services.verification import verified_outcomes as vo
from services.verification.verified_outcomes import (
    AttributionResolution,
    InMemoryVerifiedOutcomeStore,
    PostgresAttributionResolver,
    PostgresVerifiedOutcomeReader,
    PostgresVerifiedOutcomeStore,
    REASON_AMBIGUOUS_CAPABILITY,
    REASON_AMBIGUOUS_MULTI_AGENT,
    REASON_ASSIGNMENT_MISMATCH,
    REASON_CAPABILITY_MISSING,
    REASON_ENGINE_MISSING,
    REASON_PRODUCER_MISMATCH,
    REASON_RESOLVED,
    REASON_SOURCE_UNAVAILABLE,
    REASON_TASK_RESULT_MISSING,
    VerifiedOutcome,
    VerifiedOutcomeCapacityExceeded,
    VerifiedOutcomeConflict,
    VerifiedOutcomeError,
    VerifiedOutcomeStoreUnavailable,
    build_verified_outcome,
    project_verified_outcome,
    resolve_canonical_attribution,
    sign_verified_outcome,
    verify_verified_outcome_signature,
)

VERIFIER = "kdo-native-verifier"
PRODUCER = "engine-a"
CAPABILITY = "research.analyze"
WORKSPACE = "ws-1"
MISSION = "m-1"
TASK = "t-1"
VERIFIED_AT = "2026-12-21T10:00:00+00:00"


def make_record(
    *,
    key=None,
    verifier_id=VERIFIER,
    producer_id=PRODUCER,
    result="PASS",
    workspace=WORKSPACE,
    mission=MISSION,
    task=TASK,
    verification_id="verify-1",
    independent=True,
):
    key = key or Ed25519PrivateKey.generate()
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=workspace,
        mission_id=mission,
        task_id=task,
        verifier_id=verifier_id,
        producer_id=producer_id,
        method="independent_test",
        independent=independent,
        evidence_refs=("evidence-1",),
        checked_evidence_hashes=(
            "sha256:" + hashlib.sha256(b"evidence-1").hexdigest(),
        ),
        result=result,
        reason="Evidence satisfies the acceptance criteria.",
        verified_at=VERIFIED_AT,
    )
    return sign_verification_record(record, key, signer_key_id=verifier_id), key


def snapshot(*, engine=PRODUCER, capability=CAPABILITY, contributions=(), assignment=None):
    result = {"engine_id": engine, "capability": capability, "status": "completed"}
    if contributions:
        result["agent_contributions"] = list(contributions)
    snap = {"task_results": {TASK: result}}
    if assignment is not None:
        snap["task_assignments"] = {TASK: assignment}
    return snap


def signed_outcome(**kwargs):
    record, key = make_record(**kwargs)
    resolution = resolve_canonical_attribution(
        producer_id=record.producer_id,
        task_id=record.task_id,
        state_snapshot=snapshot(),
    )
    outcome = project_verified_outcome(record=record, resolution=resolution, private_key=key)
    assert outcome is not None
    return outcome, key, record


# --------------------------------------------------------------------------
# Attribution resolution
# --------------------------------------------------------------------------
def test_attribution_resolves_single_agent_from_task_results():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER, task_id=TASK, state_snapshot=snapshot()
    )
    assert resolution.resolved is True
    assert resolution.reason == REASON_RESOLVED
    assert resolution.engine_id == PRODUCER
    assert resolution.capability == CAPABILITY


def test_attribution_ignores_agent_bindings():
    snap = snapshot()
    # An agent-binding view that disagrees must not be consulted.
    snap["agents"] = {
        "agent-x": {"engine_id": "engine-b", "capability": "content.draft_text"}
    }
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER, task_id=TASK, state_snapshot=snap
    )
    assert resolution.resolved is True
    assert resolution.engine_id == PRODUCER


def test_attribution_accepts_json_encoded_snapshot():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER, task_id=TASK, state_snapshot=json.dumps(snapshot())
    )
    assert resolution.resolved is True


def test_attribution_refuses_producer_mismatch():
    resolution = resolve_canonical_attribution(
        producer_id="engine-other", task_id=TASK, state_snapshot=snapshot()
    )
    assert resolution.resolved is False
    assert resolution.reason == REASON_PRODUCER_MISMATCH


def test_attribution_refuses_missing_engine():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER, task_id=TASK, state_snapshot=snapshot(engine="")
    )
    assert resolution.resolved is False
    assert resolution.reason == REASON_ENGINE_MISSING


def test_attribution_refuses_missing_capability():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER, task_id=TASK, state_snapshot=snapshot(capability="")
    )
    assert resolution.resolved is False
    assert resolution.reason == REASON_CAPABILITY_MISSING


def test_attribution_refuses_missing_task_result():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER, task_id="other-task", state_snapshot=snapshot()
    )
    assert resolution.resolved is False
    assert resolution.reason == REASON_TASK_RESULT_MISSING


def test_attribution_refuses_assignment_mismatch():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER,
        task_id=TASK,
        state_snapshot=snapshot(assignment={"engine_id": "engine-b", "capability": CAPABILITY}),
    )
    assert resolution.resolved is False
    assert resolution.reason == REASON_ASSIGNMENT_MISMATCH


def test_attribution_refuses_ambiguous_multi_agent_task():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER,
        task_id=TASK,
        state_snapshot=snapshot(
            contributions=[{"engine_id": "engine-b", "capability": "content.draft_text"}]
        ),
    )
    assert resolution.resolved is False
    assert resolution.reason == REASON_AMBIGUOUS_MULTI_AGENT


def test_attribution_refuses_ambiguous_capability_for_same_engine():
    resolution = resolve_canonical_attribution(
        producer_id=PRODUCER,
        task_id=TASK,
        state_snapshot=snapshot(
            contributions=[{"engine_id": PRODUCER, "capability": "content.draft_text"}]
        ),
    )
    assert resolution.resolved is False
    assert resolution.reason == REASON_AMBIGUOUS_CAPABILITY


# --------------------------------------------------------------------------
# Row schema and signing
# --------------------------------------------------------------------------
def test_build_and_sign_verified_outcome():
    record, key = make_record()
    resolution = AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY)
    outcome = build_verified_outcome(
        record=record,
        record_hash=verification_binding_hash(record),
        resolution=resolution,
    )
    signed = sign_verified_outcome(outcome, key, signer_key_id=VERIFIER)
    trusted = vo.normalize_trusted_verifiers({VERIFIER: key.public_key()})
    assert verify_verified_outcome_signature(signed, trusted) is True
    assert signed.engine_id == signed.producer_id == PRODUCER
    assert signed.result == "PASS"


def test_outcome_rejects_verifier_equal_producer():
    with pytest.raises(VerifiedOutcomeError, match="not_independent"):
        VerifiedOutcome(
            verification_id="v",
            workspace_id=WORKSPACE,
            mission_id=MISSION,
            task_id=TASK,
            engine_id=PRODUCER,
            capability=CAPABILITY,
            producer_id=PRODUCER,
            verifier_id=PRODUCER,
            result="PASS",
            record_hash="a" * 64,
            verified_at=VERIFIED_AT,
        )


def test_outcome_rejects_engine_producer_mismatch():
    with pytest.raises(VerifiedOutcomeError, match="engine_producer_mismatch"):
        VerifiedOutcome(
            verification_id="v",
            workspace_id=WORKSPACE,
            mission_id=MISSION,
            task_id=TASK,
            engine_id="engine-b",
            capability=CAPABILITY,
            producer_id=PRODUCER,
            verifier_id=VERIFIER,
            result="PASS",
            record_hash="a" * 64,
            verified_at=VERIFIED_AT,
        )


def test_outcome_rejects_non_deterministic_result():
    with pytest.raises(VerifiedOutcomeError, match="result_invalid"):
        VerifiedOutcome(
            verification_id="v",
            workspace_id=WORKSPACE,
            mission_id=MISSION,
            task_id=TASK,
            engine_id=PRODUCER,
            capability=CAPABILITY,
            producer_id=PRODUCER,
            verifier_id=VERIFIER,
            result="UNCERTAIN",
            record_hash="a" * 64,
            verified_at=VERIFIED_AT,
        )


def test_signature_invalid_after_tamper():
    outcome, key, _ = signed_outcome()
    tampered = VerifiedOutcome.from_mapping(
        {**outcome.to_dict(), "capability": "content.draft_text"}
    )
    trusted = vo.normalize_trusted_verifiers({VERIFIER: key.public_key()})
    assert verify_verified_outcome_signature(tampered, trusted) is False


def test_signature_untrusted_key_rejected():
    outcome, _key, _ = signed_outcome()
    other = Ed25519PrivateKey.generate()
    trusted = vo.normalize_trusted_verifiers({VERIFIER: other.public_key()})
    assert verify_verified_outcome_signature(outcome, trusted) is False


# --------------------------------------------------------------------------
# project_verified_outcome fail-closed
# --------------------------------------------------------------------------
def test_project_skips_uncertain_result():
    record, key = make_record(result="UNCERTAIN")
    resolution = AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY)
    assert project_verified_outcome(record=record, resolution=resolution, private_key=key) is None


def test_project_skips_unresolved_attribution():
    record, key = make_record()
    refused = AttributionResolution.refused(REASON_AMBIGUOUS_MULTI_AGENT)
    assert project_verified_outcome(record=record, resolution=refused, private_key=key) is None


def test_project_skips_attribution_engine_mismatch():
    record, key = make_record()
    resolution = AttributionResolution.ok(engine_id="engine-b", capability=CAPABILITY)
    assert project_verified_outcome(record=record, resolution=resolution, private_key=key) is None


# --------------------------------------------------------------------------
# In-memory store: idempotency, conflict, capacity
# --------------------------------------------------------------------------
def test_in_memory_store_idempotent_and_conflict():
    store = InMemoryVerifiedOutcomeStore()
    outcome, _key, _ = signed_outcome()
    store.persist(outcome)
    store.persist(outcome)  # identical retry is a no-op
    assert len(store) == 1

    conflicting = VerifiedOutcome.from_mapping(
        {**outcome.to_dict(), "verified_at": "2026-12-21T11:00:00+00:00"}
    )
    conflicting = sign_verified_outcome(
        conflicting, Ed25519PrivateKey.generate(), signer_key_id=VERIFIER
    )
    with pytest.raises(VerifiedOutcomeConflict):
        store.persist(conflicting)


def test_in_memory_store_requires_signature():
    store = InMemoryVerifiedOutcomeStore()
    record, _key = make_record()
    resolution = AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY)
    unsigned = build_verified_outcome(
        record=record,
        record_hash=verification_binding_hash(record),
        resolution=resolution,
    )
    with pytest.raises(VerifiedOutcomeError, match="requires_signature"):
        store.persist(unsigned)


def test_in_memory_store_capacity_cap():
    store = InMemoryVerifiedOutcomeStore(max_rows_per_workspace=1)
    first, _k1, _ = signed_outcome(verification_id="verify-1")
    second, _k2, _ = signed_outcome(verification_id="verify-2")
    store.persist(first)
    with pytest.raises(VerifiedOutcomeCapacityExceeded):
        store.persist(second)


def test_in_memory_reader_filters_by_scope():
    store = InMemoryVerifiedOutcomeStore()
    outcome, _k, _ = signed_outcome()
    store.persist(outcome)
    assert store.outcomes_for(
        workspace_id=WORKSPACE, engine_id=PRODUCER, capability=CAPABILITY
    ) == (outcome,)
    assert store.outcomes_for(
        workspace_id="ws-other", engine_id=PRODUCER, capability=CAPABILITY
    ) == ()


# --------------------------------------------------------------------------
# PostgreSQL store / reader with a recording fake
# --------------------------------------------------------------------------
class FakeCursor:
    def __init__(self, *, count=0, existing=None, insert_rowcount=1, binding=(WORKSPACE, True)):
        self.count = count
        self.existing = existing
        self.insert_rowcount = insert_rowcount
        self.binding = binding
        self.calls = []
        self._fetchone = None
        self._fetchall = []
        self.rowcount = 0

    def execute(self, query, params=None):
        self.calls.append((query, params))
        self.rowcount = 0
        if "pg_roles" in query:
            self._fetchone = (False, True, False, True, True)
        elif "SELECT workspace_id, enabled" in query:
            self._fetchone = self.binding
        elif "count(*)" in query:
            self._fetchone = (self.count,)
        elif "SELECT outcome_json, outcome_hash" in query:
            self._fetchall = list(self.existing or [])
            self._fetchone = (self.existing or [None])[0]
        elif "SELECT workspace_id, outcome_hash" in query:
            self._fetchone = self.existing
        elif query.strip().startswith("INSERT"):
            self.rowcount = self.insert_rowcount
        else:
            self._fetchone = None

    def fetchone(self):
        return self._fetchone

    def fetchall(self):
        return self._fetchall

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
        self.closed = False

    def cursor(self):
        return self._cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def close(self):
        self.closed = True


def store_with(cursor):
    return PostgresVerifiedOutcomeStore(connection_factory=lambda: FakeConnection(cursor))


def test_postgres_store_inserts_once_with_binding():
    cursor = FakeCursor()
    store = store_with(cursor)
    outcome, _key, _ = signed_outcome()
    store.persist(outcome)
    inserts = [call for call in cursor.calls if call[0].strip().startswith("INSERT")]
    assert len(inserts) == 1
    assert outcome.outcome_hash() in inserts[0][1]


def test_postgres_store_conflict_on_changed_content():
    cursor = FakeCursor(insert_rowcount=0, existing=(WORKSPACE, "f" * 64))
    store = store_with(cursor)
    outcome, _key, _ = signed_outcome()
    with pytest.raises(VerifiedOutcomeConflict):
        store.persist(outcome)


def test_postgres_store_idempotent_when_hash_matches():
    outcome, _key, _ = signed_outcome()
    cursor = FakeCursor(insert_rowcount=0, existing=(WORKSPACE, outcome.outcome_hash()))
    store = store_with(cursor)
    store.persist(outcome)  # no raise


def test_postgres_store_capacity_exceeded():
    cursor = FakeCursor(count=5)
    store = PostgresVerifiedOutcomeStore(
        connection_factory=lambda: FakeConnection(cursor), max_rows_per_workspace=5
    )
    outcome, _key, _ = signed_outcome()
    with pytest.raises(VerifiedOutcomeCapacityExceeded):
        store.persist(outcome)


def test_postgres_store_rejects_wrong_workspace_binding():
    cursor = FakeCursor(binding=("ws-other", True))
    store = store_with(cursor)
    outcome, _key, _ = signed_outcome()
    with pytest.raises(VerifiedOutcomeStoreUnavailable):
        store.persist(outcome)


def test_postgres_store_requires_signature_before_db():
    store = store_with(FakeCursor())
    record, _key = make_record()
    unsigned = build_verified_outcome(
        record=record,
        record_hash=verification_binding_hash(record),
        resolution=AttributionResolution.ok(engine_id=PRODUCER, capability=CAPABILITY),
    )
    with pytest.raises(VerifiedOutcomeError, match="requires_signature"):
        store.persist(unsigned)


def test_postgres_reader_detects_tampered_row():
    outcome, _key, _ = signed_outcome()
    tampered = {**outcome.to_dict(), "capability": "content.draft_text"}
    cursor = FakeCursor(existing=[(json.dumps(tampered), outcome.outcome_hash())])
    reader = PostgresVerifiedOutcomeReader(
        connection_factory=lambda: FakeConnection(cursor)
    )
    with pytest.raises(VerifiedOutcomeStoreUnavailable, match="integrity"):
        reader.outcomes_for(
            workspace_id=WORKSPACE, engine_id=PRODUCER, capability=CAPABILITY
        )


def test_postgres_reader_returns_intact_rows():
    outcome, _key, _ = signed_outcome()
    cursor = FakeCursor(
        existing=[(json.dumps(outcome.to_dict()), outcome.outcome_hash())]
    )
    reader = PostgresVerifiedOutcomeReader(
        connection_factory=lambda: FakeConnection(cursor)
    )
    rows = reader.outcomes_for(
        workspace_id=WORKSPACE, engine_id=PRODUCER, capability=CAPABILITY
    )
    assert rows == (outcome,)


# --------------------------------------------------------------------------
# Attribution resolver adapter
# --------------------------------------------------------------------------
class ResolverCursor:
    def __init__(self, snapshot_value):
        self.snapshot_value = snapshot_value
        self._fetchone = None

    def execute(self, query, params=None):
        if "pg_roles" in query:
            self._fetchone = (False, True, False, True, True)
        elif "SELECT workspace_id, enabled" in query:
            self._fetchone = (WORKSPACE, True)
        elif "SELECT state_snapshot" in query:
            self._fetchone = (self.snapshot_value,) if self.snapshot_value is not None else None
        else:
            self._fetchone = None

    def fetchone(self):
        return self._fetchone

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_attribution_resolver_reads_canonical_snapshot():
    record, _key = make_record()
    resolver = PostgresAttributionResolver(
        connection_factory=lambda: FakeConnection(ResolverCursor(snapshot()))
    )
    resolution = resolver.resolve(record)
    assert resolution.resolved is True
    assert resolution.capability == CAPABILITY


def test_attribution_resolver_fails_closed_on_missing_snapshot():
    record, _key = make_record()
    resolver = PostgresAttributionResolver(
        connection_factory=lambda: FakeConnection(ResolverCursor(None))
    )
    resolution = resolver.resolve(record)
    assert resolution.resolved is False
    assert resolution.reason == REASON_TASK_RESULT_MISSING


def test_attribution_resolver_fails_closed_on_connection_error():
    record, _key = make_record()

    def broken():
        raise RuntimeError("db down")

    resolver = PostgresAttributionResolver(connection_factory=broken)
    resolution = resolver.resolve(record)
    assert resolution.resolved is False
    assert resolution.reason == REASON_SOURCE_UNAVAILABLE
