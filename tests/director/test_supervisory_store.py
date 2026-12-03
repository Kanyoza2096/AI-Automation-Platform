import asyncio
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
        self.filters = []

    def select(self, fields):
        return self

    def eq(self, key, value):
        self.filters.append((key, value))
        return self

    def limit(self, count):
        self.filters.append(("limit", count))
        return self

    def order(self, key, desc=False):
        self.filters.append(("order", key, desc))
        return self

    def range(self, start, end):
        self.filters.append(("range", start, end))
        return self

    def execute(self):
        return self.response


class FakeSupabase:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.table_calls = []
        self.queries = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return FakeQuery(self.response)

    def table(self, name):
        self.table_calls.append(name)
        if isinstance(self.response, list):
            response = self.response.pop(0)
        else:
            response = self.response
        query = FakeQuery(response)
        self.queries.append((name, query))
        return query


class FakeDirectorStore:
    def __init__(self, response, *, delay_seconds=0):
        self.supabase = FakeSupabase(response)
        self.delay_seconds = delay_seconds
        self.retry_limits = []

    async def _execute_with_retry(self, operation, fn, max_retries=2):
        self.retry_limits.append((operation, max_retries))
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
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
    assert backend.retry_limits == [("reserve persistent Director supervisory cycle", 0)]


def test_supervisor_write_rpc_times_out_without_retrying():
    backend = FakeDirectorStore(
        SimpleNamespace(data={"replayed": False}),
        delay_seconds=0.05,
    )
    store = PersistentSupervisorStore(backend, rpc_timeout_seconds=0.005)

    with pytest.raises(PersistentSupervisorStoreError, match="supervisor_store_timeout"):
        asyncio.run(store.reserve_cycle(cycle()))

    assert backend.retry_limits == [("reserve persistent Director supervisory cycle", 0)]
    assert backend.supabase.calls == []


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
            identity=ident, cycle_id="cycle-a", expected_version=0,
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
    assert backend.retry_limits == [("commit persistent Director supervisory checkpoint", 0)]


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



def test_load_state_reads_only_the_exact_supervisor_partition():
    aggregate = {
        "supervisor_id": "director-ambient",
        "scope_type": "workspace",
        "scope_id": "ws-a",
        "last_cycle_id": None,
        "latest_checkpoint_id": None,
        "version": 0,
    }
    backend = FakeDirectorStore([SimpleNamespace(data=[aggregate])])
    result = __import__("asyncio").run(PersistentSupervisorStore(backend).load_state(identity()))
    assert result["aggregate"]["scope_id"] == "ws-a"
    assert backend.supabase.table_calls == ["director_supervisors"]


def test_load_state_distinguishes_empty_from_unavailable():
    backend = FakeDirectorStore([SimpleNamespace(data=[])])
    assert __import__("asyncio").run(PersistentSupervisorStore(backend).load_state(identity())) is None

    unavailable = FakeDirectorStore(None)
    with pytest.raises(PersistentSupervisorStoreError, match="store_unavailable"):
        __import__("asyncio").run(PersistentSupervisorStore(unavailable).load_state(identity()))



def test_commit_rejects_checkpoint_version_not_matching_cas_successor():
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
        "obs-a", "cycle-a", ident.scope,
        SupervisorScope(ScopeType.PLATFORM, "platform"),
        "health-monitor", "platform.snapshot/v1", "rev:1", NOW,
        ReceiptDisposition.ACCEPTED,
    )
    with pytest.raises(ValueError, match="checkpoint_version_mismatch"):
        __import__("asyncio").run(store.commit_cycle(
            identity=ident, cycle_id="cycle-a", expected_version=2,
            checkpoint=checkpoint, assessment=assessment, receipts=(receipt,),
        ))
    assert backend.supabase.calls == []

def test_load_state_pages_transitions_and_receipts_with_explicit_completeness():
    aggregate = {
        "supervisor_id": "director-ambient", "scope_type": "workspace",
        "scope_id": "ws-a", "last_cycle_id": "cycle-a",
        "latest_checkpoint_id": "checkpoint-a", "version": 8,
    }
    cycle_row = {"cycle_id": "cycle-a", "status": "committed"}
    transitions = [{"sequence_number": n} for n in range(3)]
    receipts = [{"receipt_id": f"receipt-{n}"} for n in range(4)]
    checkpoint = {"checkpoint_id": "checkpoint-a", "cycle_id": "cycle-a"}
    assessment = {"assessment_id": "assessment-a", "cycle_id": "cycle-a"}
    backend = FakeDirectorStore([
        SimpleNamespace(data=[aggregate]),
        SimpleNamespace(data=[cycle_row]),
        SimpleNamespace(data=transitions),
        SimpleNamespace(data=receipts),
        SimpleNamespace(data=[checkpoint]),
        SimpleNamespace(data=[assessment]),
    ])

    result = __import__("asyncio").run(
        PersistentSupervisorStore(backend).load_state(
            identity(), transition_offset=10, transition_limit=2,
            receipt_offset=20, receipt_limit=3,
        )
    )

    assert result["transitions"] == transitions[:2]
    assert result["transitions_page"] == {
        "offset": 10, "limit": 2, "has_more": True, "next_offset": 12,
    }
    assert result["receipts"] == receipts[:3]
    assert result["receipts_page"] == {
        "offset": 20, "limit": 3, "has_more": True, "next_offset": 23,
    }
    transition_query = backend.supabase.queries[2][1]
    receipt_query = backend.supabase.queries[3][1]
    assert ("range", 10, 12) in transition_query.filters
    assert ("range", 20, 23) in receipt_query.filters
    assert ("order", "receipt_id", True) in receipt_query.filters


def test_load_state_rejects_invalid_page_bounds_and_unavailable_page_data():
    backend = FakeDirectorStore([SimpleNamespace(data=[])])
    store = PersistentSupervisorStore(backend)
    with pytest.raises(ValueError, match="transition_limit_invalid"):
        __import__("asyncio").run(store.load_state(identity(), transition_limit=0))

    aggregate = {
        "supervisor_id": "director-ambient", "scope_type": "workspace",
        "scope_id": "ws-a", "last_cycle_id": "cycle-a",
        "latest_checkpoint_id": None, "version": 1,
    }
    cycle_row = {"cycle_id": "cycle-a", "status": "running"}
    unavailable = FakeDirectorStore([
        SimpleNamespace(data=[aggregate]),
        SimpleNamespace(data=[cycle_row]),
        SimpleNamespace(data=None),
    ])
    with pytest.raises(PersistentSupervisorStoreError, match="transition_page_read_unacknowledged"):
        __import__("asyncio").run(PersistentSupervisorStore(unavailable).load_state(identity()))



def test_mark_cycle_unknown_uses_single_attempt_rpc_and_exact_scope():
    backend = FakeDirectorStore(SimpleNamespace(data={
        "cycle_id": "cycle-a", "status": "outcome_unknown", "version": 3,
    }))
    store = PersistentSupervisorStore(backend)

    result = asyncio.run(store.mark_cycle_unknown(
        identity=identity(),
        cycle_id="cycle-a",
        expected_version=2,
        reason_code="supervisor_cycle_runtime_budget_expired",
    ))

    name, params = backend.supabase.calls[0]
    assert name == "mark_director_supervisor_cycle_unknown"
    assert params["p_scope_type"] == "workspace"
    assert params["p_scope_id"] == "ws-a"
    assert "p_workspace_id" not in params
    assert result["status"] == "outcome_unknown"
    assert backend.retry_limits == [(
        "mark interrupted Director supervisory cycle outcome unknown",
        0,
    )]


def test_reconcile_unknown_cycle_uses_service_rpc_and_exact_scope():
    backend = FakeDirectorStore(SimpleNamespace(data={
        "cycle_id": "cycle-a", "status": "failed", "version": 3, "replayed": False,
    }))
    store = PersistentSupervisorStore(backend)
    ident = identity()
    result = __import__("asyncio").run(store.reconcile_unknown_cycle(
        identity=ident,
        cycle_id="cycle-a",
        expected_version=2,
        idempotency_key="operator-decision-1",
        actor_id="trusted-owner-123",
        evidence_refs=("audit:cycle-a", "operator:review-42"),
        reason_code="confirmed_not_committed",
    ))
    name, params = backend.supabase.calls[0]
    assert name == "reconcile_director_supervisor_unknown_cycle"
    assert params == {
        "p_supervisor_id": "director-ambient",
        "p_scope_type": "workspace",
        "p_scope_id": "ws-a",
        "p_cycle_id": "cycle-a",
        "p_expected_version": 2,
        "p_idempotency_key": "operator-decision-1",
        "p_actor_id": "trusted-owner-123",
        "p_evidence_refs": ["audit:cycle-a", "operator:review-42"],
        "p_reason_code": "confirmed_not_committed",
    }
    assert result["status"] == "failed"
    assert backend.retry_limits == [("reconcile unknown persistent Director cycle by operator", 0)]


@pytest.mark.parametrize(
    "overrides,code",
    [
        ({"evidence_refs": ()}, "evidence_count_invalid"),
        ({"evidence_refs": ("audit:a", "audit:a")}, "evidence_duplicate"),
        ({"evidence_refs": (" audit:a",)}, "evidence_invalid"),
        ({"actor_id": " "}, "actor_id_invalid"),
        ({"expected_version": True}, "expected_version_invalid"),
    ],
)
def test_reconcile_unknown_cycle_rejects_invalid_input_before_rpc(overrides, code):
    backend = FakeDirectorStore(SimpleNamespace(data={}))
    kwargs = {
        "identity": identity(),
        "cycle_id": "cycle-a",
        "expected_version": 2,
        "idempotency_key": "operator-decision-1",
        "actor_id": "trusted-owner-123",
        "evidence_refs": ("audit:cycle-a",),
        "reason_code": "confirmed_not_committed",
    }
    kwargs.update(overrides)
    with pytest.raises(ValueError, match=code):
        __import__("asyncio").run(
            PersistentSupervisorStore(backend).reconcile_unknown_cycle(**kwargs)
        )
    assert backend.supabase.calls == []
