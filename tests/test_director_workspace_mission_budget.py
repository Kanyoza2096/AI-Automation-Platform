from types import SimpleNamespace

import pytest

from services.director.workspace_mission_budget import (
    WorkspaceMissionBudgetReservations,
)


class _FakeRpc:
    def __init__(self, data):
        self.data = data

    def execute(self):
        return SimpleNamespace(data=self.data)


class _FakeDb:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return _FakeRpc(self.responses.pop(0))


@pytest.mark.asyncio
async def test_reserve_uses_workspace_mission_estimated_token_envelope():
    db = _FakeDb([{
        "reserved": True,
        "status": "reserved",
        "reservation_id": "dmb-a",
        "estimated_tokens": 1200,
        "claim_token": "claim-a",
    }])
    store = WorkspaceMissionBudgetReservations(db=db, workspace_id="workspace-a")

    reservation = await store.reserve(mission_id="mission-a", estimated_tokens=1200)

    assert reservation.status == "reserved"
    assert reservation.estimated_tokens == 1200
    assert db.calls == [(
        "reserve_director_mission_budget",
        {
            "p_workspace_id": "workspace-a",
            "p_mission_id": "mission-a",
            "p_estimated_tokens": 1200,
            "p_lease_seconds": 300,
        },
    )]


@pytest.mark.asyncio
async def test_reserve_fails_closed_when_workspace_capacity_is_exhausted():
    db = _FakeDb([{
        "reserved": False,
        "error": "director_mission_budget_capacity_exceeded",
    }])
    store = WorkspaceMissionBudgetReservations(db=db, workspace_id="workspace-a")

    with pytest.raises(RuntimeError, match="capacity_exceeded"):
        await store.reserve(mission_id="mission-a", estimated_tokens=1200)


@pytest.mark.asyncio
async def test_uncertain_or_completed_reservation_is_not_reissued():
    db = _FakeDb([{
        "reserved": False,
        "status": "uncertain",
        "reservation_id": "dmb-a",
        "estimated_tokens": 1200,
        "claim_token": "claim-a",
    }])
    store = WorkspaceMissionBudgetReservations(db=db, workspace_id="workspace-a")

    with pytest.raises(RuntimeError, match="reservation_denied"):
        await store.reserve(mission_id="mission-a", estimated_tokens=1200)


@pytest.mark.asyncio
async def test_finalize_requires_positive_database_receipt():
    db = _FakeDb([{"finalized": True, "status": "completed"}])
    store = WorkspaceMissionBudgetReservations(db=db, workspace_id="workspace-a")
    reservation = await store.reserve if False else None
    from services.director.workspace_mission_budget import MissionBudgetReservation
    reservation = MissionBudgetReservation(
        workspace_id="workspace-a",
        mission_id="mission-a",
        reservation_id="dmb-a",
        estimated_tokens=1200,
        status="reserved",
        claim_token="claim-a",
    )

    assert await store.finalize(reservation, outcome="completed") is True
