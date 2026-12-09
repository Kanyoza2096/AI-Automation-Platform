"""Persistence adapter for workspace-scoped Director admission policies."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

from .scheduled_mission_admission import (
    MissionAdmissionPolicyError,
    validate_workspace_admission_policy,
)


def _rpc_data(response: Any) -> dict[str, Any] | None:
    value = getattr(response, "data", None)
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return dict(value) if isinstance(value, Mapping) else None


class WorkspaceAdmissionPolicyStore:
    """Narrow RPC-only store; callers must supply trusted workspace and actor IDs."""

    def __init__(self, supabase: Any):
        if supabase is None:
            raise ValueError("workspace_admission_policy_storage_unavailable")
        self.supabase = supabase

    async def get(self, workspace_id: str) -> dict[str, Any] | None:
        response = await asyncio.to_thread(
            lambda: self.supabase.rpc(
                "get_director_workspace_admission_policy",
                {"p_workspace_id": workspace_id},
            ).execute()
        )
        data = _rpc_data(response)
        if not data:
            raise RuntimeError("workspace_admission_policy_read_unconfirmed")
        if data.get("error"):
            raise ValueError(str(data["error"]))
        if not data.get("found"):
            return None
        policy = data.get("policy")
        if not isinstance(policy, Mapping):
            raise RuntimeError("workspace_admission_policy_record_invalid")
        validate_workspace_admission_policy(policy)
        return {
            "workspace_id": workspace_id,
            "policy": dict(policy),
            "revision": int(data["revision"]),
            "updated_by": str(data.get("updated_by") or ""),
            "updated_at": data.get("updated_at"),
        }

    async def save(
        self, *, workspace_id: str, policy: Mapping[str, Any],
        actor_id: str, reason: str, expected_revision: int,
    ) -> dict[str, Any]:
        normalized = validate_workspace_admission_policy(policy)
        if not isinstance(expected_revision, int) or isinstance(expected_revision, bool) or expected_revision < 0:
            raise MissionAdmissionPolicyError("policy_expected_revision_invalid")
        if not isinstance(actor_id, str) or not actor_id.strip() or len(actor_id.strip()) > 128:
            raise MissionAdmissionPolicyError("policy_actor_invalid")
        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
            raise MissionAdmissionPolicyError("policy_reason_invalid")
        response = await asyncio.to_thread(
            lambda: self.supabase.rpc(
                "save_director_workspace_admission_policy",
                {
                    "p_workspace_id": workspace_id,
                    "p_policy": normalized,
                    "p_actor_id": actor_id.strip(),
                    "p_reason": reason.strip(),
                    "p_expected_revision": expected_revision,
                },
            ).execute()
        )
        data = _rpc_data(response)
        if not data or data.get("saved") is not True:
            error = str((data or {}).get("error") or "workspace_admission_policy_save_unconfirmed")
            if error == "policy_revision_conflict":
                raise RuntimeError(f"policy_revision_conflict:{data.get('current_revision')}")
            raise RuntimeError(error)
        return data


__all__ = ["WorkspaceAdmissionPolicyStore"]
