"""Durable workspace autonomy-policy storage for the canonical Action Kernel."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Mapping


class ControlledAutonomyStoreError(RuntimeError):
    pass


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return value


class SupabaseControlledAutonomyPolicyStore:
    def __init__(self, client: Any) -> None:
        if client is None or not callable(getattr(client, "table", None)):
            raise ControlledAutonomyStoreError("autonomy_policy_database_required")
        self._client = client

    async def _run(self, operation: str, callback):
        try:
            return await asyncio.to_thread(callback)
        except Exception as exc:
            raise ControlledAutonomyStoreError(
                f"autonomy_policy_{operation}_unavailable"
            ) from exc

    async def get(self, workspace_id: str) -> dict[str, Any] | None:
        if not str(workspace_id or "").strip():
            raise ControlledAutonomyStoreError("autonomy_policy_workspace_required")
        result = await self._run(
            "read",
            lambda: self._client.table("director_controlled_autonomy_policies")
            .select("workspace_id,policy,allowed_actions,revision,updated_by,updated_at")
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute(),
        )
        rows = list(getattr(result, "data", None) or [])
        if not rows:
            return None
        row = rows[0]
        policy = _json_value(row.get("policy"))
        actions = _json_value(row.get("allowed_actions"))
        if not isinstance(policy, Mapping) or not isinstance(actions, list):
            raise ControlledAutonomyStoreError("autonomy_policy_record_invalid")
        return {
            "workspace_id": str(row.get("workspace_id") or ""),
            "policy": dict(policy),
            "allowed_actions": [str(value) for value in actions],
            "revision": int(row.get("revision") or 0),
            "updated_by": str(row.get("updated_by") or ""),
            "updated_at": row.get("updated_at"),
        }

    async def create(
        self, *, workspace_id: str, policy: Mapping[str, Any],
        allowed_actions: list[str], updated_by: str,
    ) -> dict[str, Any]:
        row = {
            "workspace_id": workspace_id,
            "policy": dict(policy),
            "allowed_actions": list(allowed_actions),
            "revision": 1,
            "updated_by": updated_by,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            result = await self._run(
                "create",
                lambda: self._client.table("director_controlled_autonomy_policies")
                .insert(row)
                .execute(),
            )
            if getattr(result, "data", None):
                return row
        except ControlledAutonomyStoreError:
            existing = await self.get(workspace_id)
            if existing is not None:
                if (
                    existing["policy"] == row["policy"]
                    and existing["allowed_actions"] == row["allowed_actions"]
                ):
                    return existing
                raise ControlledAutonomyStoreError("autonomy_policy_already_configured")
            raise
        existing = await self.get(workspace_id)
        if existing is not None:
            if (
                existing["policy"] == row["policy"]
                and existing["allowed_actions"] == row["allowed_actions"]
            ):
                return existing
            raise ControlledAutonomyStoreError("autonomy_policy_already_configured")
        raise ControlledAutonomyStoreError("autonomy_policy_create_unconfirmed")

    async def update(
        self, *, workspace_id: str, policy: Mapping[str, Any],
        allowed_actions: list[str], expected_revision: int, updated_by: str,
    ) -> dict[str, Any]:
        row = {
            "policy": dict(policy),
            "allowed_actions": list(allowed_actions),
            "revision": int(expected_revision) + 1,
            "updated_by": updated_by,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        result = await self._run(
            "update",
            lambda: self._client.table("director_controlled_autonomy_policies")
            .update(row)
            .eq("workspace_id", workspace_id)
            .eq("revision", int(expected_revision))
            .execute(),
        )
        if getattr(result, "data", None):
            return {"workspace_id": workspace_id, **row}
        current = await self.get(workspace_id)
        if (
            current is not None
            and current["revision"] == row["revision"]
            and current["policy"] == row["policy"]
            and current["allowed_actions"] == row["allowed_actions"]
        ):
            return current
        raise ControlledAutonomyStoreError("autonomy_policy_revision_conflict")


__all__ = [
    "ControlledAutonomyStoreError",
    "SupabaseControlledAutonomyPolicyStore",
]
