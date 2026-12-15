from types import SimpleNamespace

import pytest

from services.director.workspace_mission_budget import (
    MissionBudgetReservation,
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
    db = _FakeDb([0, {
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
    assert len(db.calls) == 2
    assert db.calls[0][0] == "recover_director_mission_budget_reservations"
    name, params = db.calls[1]
    assert name == "reserve_director_mission_budget"
    assert params["p_workspace_id"] == "workspace-a"
    assert params["p_mission_id"] == "mission-a"
    assert params["p_estimated_tokens"] == 1200
    assert params["p_lease_seconds"] == 900
    assert len(params["p_claim_token"]) >= 32


@pytest.mark.asyncio
async def test_reserve_fails_closed_when_workspace_capacity_is_exhausted():
    db = _FakeDb([0, {
        "reserved": False,
        "error": "director_mission_budget_capacity_exceeded",
    }])
    store = WorkspaceMissionBudgetReservations(db=db, workspace_id="workspace-a")

    with pytest.raises(RuntimeError, match="capacity_exceeded"):
        await store.reserve(mission_id="mission-a", estimated_tokens=1200)


@pytest.mark.asyncio
async def test_uncertain_reservation_is_not_reissued():
    db = _FakeDb([0, {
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
    reservation = MissionBudgetReservation(
        workspace_id="workspace-a",
        mission_id="mission-a",
        reservation_id="dmb-a",
        estimated_tokens=1200,
        status="reserved",
        claim_token="claim-a",
    )

    assert await store.finalize(reservation, outcome="completed") is True


def test_mission_budget_migration_is_workspace_scoped_and_fail_closed():
    from pathlib import Path

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "230_director_durable_mission_budget_reservations.sql"
    ).read_text(encoding="utf-8")
    assert "FOR UPDATE" in migration
    assert "status IN ('reserved', 'uncertain')" in migration
    assert "director_mission_budget_replay_mismatch" in migration
    assert "REVOKE ALL ON FUNCTION public.reserve_director_mission_budget" in migration
    assert "TO service_role" in migration
    assert "estimated_tokens" in migration
    assert "financial-cost accounting" in migration
