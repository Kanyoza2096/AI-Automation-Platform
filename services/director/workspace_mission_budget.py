"""Durable workspace token-capacity reservations for Director dispatch.

Reservations bound concurrent specialist dispatch against the existing workspace
mission token ceiling. They are estimates, not provider billing or execution
authority. Ambiguous dispatch outcomes remain reserved and become uncertain.
"""
from __future__ import annotations

import asyncio
import secrets
from dataclasses import dataclass
from typing import Any, Mapping


@dataclass(frozen=True)
class MissionBudgetReservation:
    workspace_id: str
    mission_id: str
    reservation_id: str
    estimated_tokens: int
    status: str
    claim_token: str


class WorkspaceMissionBudgetReservations:
    def __init__(self, *, db: Any, workspace_id: str, lease_seconds: int = 900):
        self.db = db
        self.workspace_id = str(workspace_id or "").strip()
        if not self.workspace_id:
            raise ValueError("director_mission_budget_workspace_required")
        self.lease_seconds = max(60, int(lease_seconds))

    async def reserve(self, *, mission_id: str, estimated_tokens: int) -> MissionBudgetReservation:
        mission = str(mission_id or "").strip()
        tokens = int(estimated_tokens)
        if not mission or tokens < 1:
            raise ValueError("director_mission_budget_input_invalid")
        await self.recover_expired(limit=100)
        claim_token = secrets.token_urlsafe(32)
        result = await asyncio.to_thread(lambda: self.db.rpc(
            "reserve_director_mission_budget",
            {
                "p_workspace_id": self.workspace_id,
                "p_mission_id": mission,
                "p_estimated_tokens": tokens,
                "p_claim_token": claim_token,
                "p_lease_seconds": self.lease_seconds,
            },
        ).execute())
        data = getattr(result, "data", None)
        if isinstance(data, list):
            data = data[0] if data else None
        if not isinstance(data, Mapping):
            raise RuntimeError("director_mission_budget_reservation_unavailable")
        status = str(data.get("status") or "")
        if data.get("reserved") is not True and status != "completed":
            raise RuntimeError(str(data.get("error") or "director_mission_budget_reservation_denied"))
        return MissionBudgetReservation(
            workspace_id=self.workspace_id,
            mission_id=mission,
            reservation_id=str(data.get("reservation_id") or ""),
            estimated_tokens=int(data.get("estimated_tokens") or tokens),
            status=status,
            claim_token=str(data.get("claim_token") or ""),
        )

    async def recover_expired(self, *, limit: int = 100) -> int:
        result = await asyncio.to_thread(lambda: self.db.rpc(
            "recover_director_mission_budget_reservations",
            {"p_limit": max(1, int(limit))},
        ).execute())
        return int(getattr(result, "data", 0) or 0)

    async def finalize(
        self, reservation: MissionBudgetReservation, *, outcome: str
    ) -> bool:
        if outcome not in {"completed", "released"}:
            raise ValueError("director_mission_budget_outcome_invalid")
        result = await asyncio.to_thread(lambda: self.db.rpc(
            "finalize_director_mission_budget",
            {
                "p_workspace_id": reservation.workspace_id,
                "p_mission_id": reservation.mission_id,
                "p_claim_token": reservation.claim_token,
                "p_outcome": outcome,
            },
        ).execute())
        data = getattr(result, "data", None)
        if isinstance(data, list):
            data = data[0] if data else None
        return isinstance(data, Mapping) and data.get("finalized") is True


__all__ = ["MissionBudgetReservation", "WorkspaceMissionBudgetReservations"]
