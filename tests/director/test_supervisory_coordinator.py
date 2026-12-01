from datetime import datetime, timezone

import pytest

from services.director.supervision.contracts import (
    AssessmentStatus, ObservationReceipt, ReceiptDisposition, ScopeType,
    SupervisorIdentity, SupervisorScope,
)
from services.director.supervision.coordinator import PersistentSupervisionCoordinator


NOW = datetime(2026, 12, 1, 13, 0, tzinfo=timezone.utc)


class FakeStore:
    def __init__(self, reservation=None):
        self.reservation = reservation or {"status": "running", "cycle_id": "cycle-1"}
        self.reserved = []
        self.committed = []

    async def reserve_cycle(self, cycle):
        self.reserved.append(cycle)
        return self.reservation

    async def commit_cycle(self, **kwargs):
        self.committed.append(kwargs)
        return {"status": "committed", "cycle_id": kwargs["cycle_id"]}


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
    )
    assert result["status"] == "committed"
    assert len(backend.reserved) == 1 and len(backend.committed) == 1
    kwargs = backend.committed[0]
    assert kwargs["checkpoint"].aggregate_version == 1
    assert kwargs["assessment"].authority == "advisory"
    assert kwargs["assessment"].grants_execution_authority is False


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
