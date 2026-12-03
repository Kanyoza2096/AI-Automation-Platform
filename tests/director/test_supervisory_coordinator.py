from datetime import datetime, timezone
from dataclasses import replace

import pytest

from services.director.supervision.contracts import (
    AssessmentStatus, ObservationReceipt, ReceiptDisposition, ScopeType,
    SupervisorIdentity, SupervisorScope,
)
from services.director.supervision.coordinator import PersistentSupervisionCoordinator


NOW = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)


class FakeStore:
    def __init__(
        self,
        reservation=None,
        *,
        reserve_error=None,
        commit_error=None,
        unknown_error=None,
    ):
        self.reservation = reservation or {"status": "running", "cycle_id": "cycle-1", "version": 1}
        self.reserve_error = reserve_error
        self.commit_error = commit_error
        self.unknown_error = unknown_error
        self.reserved = []
        self.committed = []
        self.unknown = []

    async def reserve_cycle(self, cycle):
        self.reserved.append(cycle)
        if self.reserve_error:
            raise self.reserve_error
        return self.reservation

    async def commit_cycle(self, **kwargs):
        self.committed.append(kwargs)
        if self.commit_error:
            raise self.commit_error
        return {"status": "committed", "cycle_id": kwargs["cycle_id"]}

    async def mark_cycle_unknown(self, **kwargs):
        self.unknown.append(kwargs)
        if self.unknown_error:
            raise self.unknown_error
        return {"status": "outcome_unknown", "cycle_id": kwargs["cycle_id"]}


def identity():
    return SupervisorIdentity(SupervisorScope(ScopeType.WORKSPACE, "ws-a"), "ambient", "v1")


def receipt(ident= None):
    ident = ident or identity()
    return ObservationReceipt(
        "obs-1", "cycle-1", ident.scope,
        SupervisorScope(ScopeType.PLATFORM, "platform"),
        "health-monitor", "snapshot/v1", "rev-1", NOW,
        ReceiptDisposition.ACCEPTED, evidence_ref="platform-snapshot:rev-1",
    )


@pytest.mark.asyncio
async def test_coordinator_reserves_and_commits_advisory_batch():
    backend = FakeStore()
    coordinator = PersistentSupervisionCoordinator(backend)
    result = await coordinator.commit_observation_batch(
        identity=identity(), expected_version=0, cycle_id="cycle-1",
        idempotency_key="idempotency-1", receipts=(receipt(),),
        status=AssessmentStatus.PARTIAL, unknowns=("facebook-health-unknown",),
        recommendation_refs=("recommendation:director/1",),
        source_cursors={" platform_state ": " rev-1 "},
    )
    assert result["status"] == "committed"
    assert len(backend.reserved) == 1 and len(backend.committed) == 1
    kwargs = backend.committed[0]
    assert kwargs["expected_version"] == 1
    assert kwargs["checkpoint"].aggregate_version == 2
    assert kwargs["assessment"].authority == "advisory"
    assert kwargs["assessment"].grants_execution_authority is False
    assert kwargs["assessment"].recommendation_refs == ("recommendation:director/1",)
    assert kwargs["source_cursors"] == {"platform_state": "rev-1"}


@pytest.mark.asyncio
async def test_coordinator_does_not_fence_a_reservation_that_may_belong_to_a_peer():
    backend = FakeStore(reserve_error=TimeoutError("reservation response lost"))

    with pytest.raises(TimeoutError, match="reservation response lost"):
        await PersistentSupervisionCoordinator(backend).commit_observation_batch(
            identity=identity(),
            expected_version=4,
            cycle_id="cycle-1",
            idempotency_key="idempotency-ambiguous-reservation",
            receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL,
        )

    assert len(backend.reserved) == 1
    assert backend.committed == []
    # The durable reservation may belong to another instance. A failed
    # response must not let this caller fence that peer's still-live cycle.
    assert backend.unknown == []


@pytest.mark.asyncio
async def test_coordinator_does_not_fence_peer_after_same_key_fingerprint_conflict():
    backend = FakeStore(
        reserve_error=RuntimeError("director_supervisor_cycle_idempotency_conflict"),
    )

    with pytest.raises(RuntimeError, match="idempotency_conflict"):
        await PersistentSupervisionCoordinator(backend).commit_observation_batch(
            identity=identity(),
            expected_version=4,
            cycle_id="cycle-1",
            idempotency_key="same-window-cycle",
            receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL,
        )

    assert len(backend.reserved) == 1
    assert backend.committed == []
    assert backend.unknown == []


@pytest.mark.asyncio
async def test_coordinator_stops_when_reservation_is_not_confirmed():
    backend = FakeStore({"status": "outcome_unknown", "cycle_id": "cycle-1"})
    result = await PersistentSupervisionCoordinator(backend).commit_observation_batch(
        identity=identity(), expected_version=0, cycle_id="cycle-1",
        idempotency_key="idempotency-1", receipts=(receipt(),),
        status=AssessmentStatus.UNKNOWN,
    )
    assert result["status"] == "outcome_unknown"
    assert backend.committed == []


@pytest.mark.asyncio
async def test_coordinator_rejects_receipts_from_another_supervisor_scope():
    backend = FakeStore()
    other = SupervisorIdentity(SupervisorScope(ScopeType.WORKSPACE, "ws-b"), "ambient", "v1")
    with pytest.raises(ValueError, match="scope_mismatch"):
        await PersistentSupervisionCoordinator(backend).commit_observation_batch(
            identity=identity(), expected_version=0, cycle_id="cycle-1",
            idempotency_key="idempotency-1", receipts=(receipt(other),),
            status=AssessmentStatus.UNKNOWN,
        )
    assert backend.reserved == []

def test_idempotency_fingerprint_covers_receipt_provenance_recommendations_and_cursors():
    ident = identity()
    item = receipt()
    fingerprint = PersistentSupervisionCoordinator._fingerprint(
        ident, (item,), AssessmentStatus.PARTIAL, ("source_partial",),
        ("facebook_unknown",), ("engine_disagreement",), ("recommendation-a",),
        {"platform_state": "rev-1", "workspace_tasks": "rev-7"},
    )

    changed_recommendation = PersistentSupervisionCoordinator._fingerprint(
        ident, (item,), AssessmentStatus.PARTIAL, ("source_partial",),
        ("facebook_unknown",), ("engine_disagreement",), ("recommendation-b",),
        {"platform_state": "rev-1", "workspace_tasks": "rev-7"},
    )
    changed_cursor = PersistentSupervisionCoordinator._fingerprint(
        ident, (item,), AssessmentStatus.PARTIAL, ("source_partial",),
        ("facebook_unknown",), ("engine_disagreement",), ("recommendation-a",),
        {"platform_state": "rev-2", "workspace_tasks": "rev-7"},
    )
    changed_receipt = PersistentSupervisionCoordinator._fingerprint(
        ident, (replace(item, source_version="rev-2"),), AssessmentStatus.PARTIAL,
        ("source_partial",), ("facebook_unknown",), ("engine_disagreement",),
        ("recommendation-a",), {"platform_state": "rev-1", "workspace_tasks": "rev-7"},
    )
    reordered_cursors = PersistentSupervisionCoordinator._fingerprint(
        ident, (item,), AssessmentStatus.PARTIAL, ("source_partial",),
        ("facebook_unknown",), ("engine_disagreement",), ("recommendation-a",),
        {"workspace_tasks": "rev-7", "platform_state": "rev-1"},
    )

    assert len({fingerprint, changed_recommendation, changed_cursor, changed_receipt}) == 4
    assert fingerprint == reordered_cursors

@pytest.mark.asyncio
async def test_invalid_advisory_payload_does_not_leave_a_reserved_cycle():
    backend = FakeStore()
    coordinator = PersistentSupervisionCoordinator(backend)

    with pytest.raises(ValueError, match="recommendation_refs_required"):
        await coordinator.commit_observation_batch(
            identity=identity(), expected_version=0, cycle_id="cycle-1",
            idempotency_key="idempotency-invalid-recommendation", receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL, recommendation_refs=("",),
        )
    assert backend.reserved == [] and backend.committed == []

    with pytest.raises(ValueError, match="recommendation_refs_must_be_unique"):
        await coordinator.commit_observation_batch(
            identity=identity(), expected_version=0, cycle_id="cycle-1",
            idempotency_key="idempotency-duplicate-recommendation", receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL, recommendation_refs=("same-ref", "same-ref"),
        )
    assert backend.reserved == [] and backend.committed == []

    with pytest.raises(ValueError, match="supervisor_source_cursor_value_invalid"):
        await coordinator.commit_observation_batch(
            identity=identity(), expected_version=0, cycle_id="cycle-1",
            idempotency_key="idempotency-invalid-cursor", receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL, source_cursors={"platform_state": " "},
        )
    assert backend.reserved == [] and backend.committed == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reservation",
    [
        {"status": "running", "cycle_id": "cycle-1"},
        {"status": "running", "cycle_id": "cycle-1", "version": True},
        {"status": "running", "cycle_id": "cycle-1", "version": 0},
        {"status": "running", "cycle_id": "cycle-1", "version": 2},
    ],
)
async def test_coordinator_rejects_invalid_reserved_version_before_commit(reservation):
    backend = FakeStore(reservation)
    with pytest.raises(ValueError, match="reserved_version_invalid"):
        await PersistentSupervisionCoordinator(backend).commit_observation_batch(
            identity=identity(),
            expected_version=0,
            cycle_id="cycle-1",
            idempotency_key="idempotency-1",
            receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL,
        )
    assert len(backend.reserved) == 1
    assert backend.committed == []
    assert backend.unknown == []


@pytest.mark.asyncio
async def test_coordinator_rejects_ambiguous_expected_version_before_reserving():
    backend = FakeStore()
    with pytest.raises(ValueError, match="expected_version_invalid"):
        await PersistentSupervisionCoordinator(backend).commit_observation_batch(
            identity=identity(),
            expected_version=True,
            cycle_id="cycle-1",
            idempotency_key="idempotency-1",
            receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL,
        )
    assert backend.reserved == []
    assert backend.committed == []


@pytest.mark.asyncio
async def test_coordinator_marks_reserved_cycle_unknown_when_commit_result_is_ambiguous():
    backend = FakeStore(
        {"status": "running", "cycle_id": "cycle-1", "version": 5},
        commit_error=TimeoutError("commit response lost"),
    )
    with pytest.raises(TimeoutError, match="response lost"):
        await PersistentSupervisionCoordinator(backend).commit_observation_batch(
            identity=identity(),
            expected_version=4,
            cycle_id="cycle-1",
            idempotency_key="idempotency-ambiguous-commit",
            receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL,
        )

    assert len(backend.reserved) == 1
    assert len(backend.committed) == 1
    assert len(backend.unknown) == 1
    assert backend.unknown[0]["identity"] == identity()
    assert backend.unknown[0]["cycle_id"] == "cycle-1"
    assert backend.unknown[0]["expected_version"] == 5
    assert backend.unknown[0]["reason_code"] == "commit_outcome_unknown"


@pytest.mark.asyncio
async def test_coordinator_does_not_retry_commit_or_overwrite_if_unknown_mark_fails():
    backend = FakeStore(
        commit_error=TimeoutError("commit response lost"),
        unknown_error=RuntimeError("mark-unknown write unavailable"),
    )
    with pytest.raises(TimeoutError):
        await PersistentSupervisionCoordinator(backend).commit_observation_batch(
            identity=identity(),
            expected_version=0,
            cycle_id="cycle-1",
            idempotency_key="idempotency-mark-fails",
            receipts=(receipt(),),
            status=AssessmentStatus.PARTIAL,
        )

    assert len(backend.committed) == 1
    assert len(backend.unknown) == 1
