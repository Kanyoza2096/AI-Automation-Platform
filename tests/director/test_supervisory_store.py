from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.director.supervision.contracts import (
    AssessmentStatus,
    CycleStatus,
    ObservationReceipt,
    ReceiptDisposition,
    ScopeType,
    SupervisoryAssessment,
    SupervisoryCheckpoint,
    SupervisoryCycle,
    SupervisorIdentity,
    SupervisorScope,
    evidence_set_digest,
)
from services.director.supervision.store import (
    PersistentSupervisorStore,
    PersistentSupervisorStoreError,
)


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
FINGERPRINT = "a" * 64


class FakeQuery:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return self.response


class FakeSupabase:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return FakeQuery(self.response)


class FakeDirectorStore:
    def __init__(self, response):
        self.supabase = FakeSupabase(response)

    async def _execute_with_retry(self, operation, fn):
        return fn()


def identity():
    return SupervisorIdentity(
        SupervisorScope(ScopeType.WORKSPACE, "ws-a"),
        "director-ambient",
        "supervision/v1",
    )


def cycle():
    return SupervisoryCycle(
        "cycle-a", identity(), "idem-a", FINGERPRINT,
        CycleStatus.RUNNING, 0, NOW,
    )


def test_reserve_cycle_uses_exact_scope_and_rpc_only():
    backend = FakeDirectorStore(SimpleNamespace(data={
        "replayed": False, "cycle_id": "cycle-a", "status": "running", "version": 1,
    }))
    store = PersistentSupervisorStore(backend)
    result = __import__("asyncio").run(store.reserve_cycle(cycle()))
    name, params = backend.supabase.calls[0]
    assert name == "reserve_director_supervisor_cycle"
    assert params["p_workspace_id"] == "ws-a"
    assert params["p_scope_type"] == "workspace"
    assert result["version"] == 1


def test_commit_rejects_receipt_set_mismatch_before_database_call():
    backend = FakeDirectorStore(SimpleNamespace(data={}))
    store = PersistentSupervisorStore(backend)
    ident = identity()
    checkpoint = SupervisoryCheckpoint(
        "checkpoint-a", ident, "cycle-a", 1, ("obs-a",),
        evidence_set_digest(("obs-a",)), NOW,
    )
    assessment = SupervisoryAssessment(
        "assessment-a", ident, "cycle-a", AssessmentStatus.COMPLETE,
        checkpoint.evidence_digest,
    )
    receipt = ObservationReceipt(
        "obs-b", "cycle-a", ident.scope,
        SupervisorScope(ScopeType.PLATFORM, "platform"),
        "health-monitor", "platform.snapshot/v1", "rev:1", NOW,
        ReceiptDisposition.ACCEPTED,
    )
    with pytest.raises(ValueError, match="receipt_set_mismatch"):
        __import__("asyncio").run(store.commit_cycle(
            identity=ident, cycle_id="cycle-a", expected_version=1,
            checkpoint=checkpoint, assessment=assessment, receipts=(receipt,),
        ))
    assert backend.supabase.calls == []


def test_commit_persists_both_supervisor_and_source_scope_separately():
    backend = FakeDirectorStore(SimpleNamespace(data={"committed": True, "version": 2}))
    store = PersistentSupervisorStore(backend)
    ident = identity()
    receipt = ObservationReceipt(
        "obs-a", "cycle-a", ident.scope,
        SupervisorScope(ScopeType.PLATFORM, "platform"),
        "health-monitor", "platform.snapshot/v1", "rev:1", NOW,
        ReceiptDisposition.ACCEPTED,
    )
    digest = evidence_set_digest(("obs-a",))
    checkpoint = SupervisoryCheckpoint(
        "checkpoint-a", ident, "cycle-a", 2, ("obs-a",), digest, NOW,
    )
    assessment = SupervisoryAssessment(
        "assessment-a", ident, "cycle-a", AssessmentStatus.PARTIAL,
        digest, unknowns=("facebook_unknown",),
    )
    result = __import__("asyncio").run(store.commit_cycle(
        identity=ident, cycle_id="cycle-a", expected_version=1,
        checkpoint=checkpoint, assessment=assessment, receipts=(receipt,),
        source_cursors={"platform_state": "rev:1"},
    ))
    name, params = backend.supabase.calls[0]
    assert name == "commit_director_supervisor_cycle"
    assert params["p_receipts"][0]["source_scope_type"] == "platform"
    assert params["p_receipts"][0]["source_workspace_id"] is None
    assert params["p_assessment_payload"]["authority"] == "advisory"
    assert result["committed"] is True


def test_unavailable_store_fails_closed():
    backend = FakeDirectorStore(None)
    store = PersistentSupervisorStore(backend)
    with pytest.raises(PersistentSupervisorStoreError, match="store_unavailable"):
        __import__("asyncio").run(store.reserve_cycle(cycle()))


def test_commit_rejects_receipt_from_another_supervisor_scope():
    backend = FakeDirectorStore(SimpleNamespace(data={}))
    store = PersistentSupervisorStore(backend)
    ident = identity()
    digest = evidence_set_digest(("obs-a",))
    checkpoint = SupervisoryCheckpoint(
        "checkpoint-a", ident, "cycle-a", 2, ("obs-a",), digest, NOW,
    )
    assessment = SupervisoryAssessment(
        "assessment-a", ident, "cycle-a", AssessmentStatus.COMPLETE, digest,
    )
    receipt = ObservationReceipt(
        "obs-a", "cycle-a", SupervisorScope(ScopeType.PLATFORM, "platform"),
        SupervisorScope(ScopeType.PLATFORM, "platform"),
        "health-monitor", "platform.snapshot/v1", "rev:1", NOW,
        ReceiptDisposition.ACCEPTED,
    )
    with pytest.raises(ValueError, match="receipt_scope_mismatch"):
        __import__("asyncio").run(store.commit_cycle(
            identity=ident, cycle_id="cycle-a", expected_version=1,
            checkpoint=checkpoint, assessment=assessment, receipts=(receipt,),
        ))
