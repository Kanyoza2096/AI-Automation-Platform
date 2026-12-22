"""Durable Supabase RPC adapter for the Director skill ecosystem.

The store is opt-in. When it is not attached, the in-memory registry, journal and
outcome ledger remain authoritative for the process and the API reports
``durable: false``. No code path writes directly to skill tables.
"""
from __future__ import annotations

import json
from typing import Any, Mapping


class SkillStoreError(RuntimeError):
    """Durable skill state could not be read or committed."""


def _decode(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


class SupabaseSkillStore:
    """Service-role RPC surface for the skill ecosystem."""

    def __init__(self, supabase_client: Any) -> None:
        if supabase_client is None or not callable(getattr(supabase_client, "rpc", None)):
            raise TypeError("skill_store_supabase_rpc_client_required")
        self._supabase = supabase_client

    def _rpc(self, name: str, params: Mapping[str, Any]) -> Any:
        try:
            response = self._supabase.rpc(name, dict(params)).execute()
            return _decode(getattr(response, "data", None))
        except Exception as exc:
            raise SkillStoreError(f"skill_store_rpc_failed:{name}") from exc

    # --------------------------------------------------------------- registry
    def record_version(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_version",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    def transition_version(
        self,
        *,
        skill_id: str,
        version: str,
        workspace_id: str | None,
        target: str,
        from_state: str,
        actor_id: str,
        reason: str,
    ) -> Any:
        return self._rpc(
            "transition_director_skill_version",
            {
                "p_skill_id": skill_id,
                "p_version": version,
                "p_workspace_id": workspace_id,
                "p_target": target,
                "p_from_state": from_state,
                "p_actor_id": actor_id,
                "p_reason": reason,
            },
        )

    def list_versions(self, workspace_id: str | None) -> Any:
        return self._rpc("list_director_skill_versions", {"p_workspace_id": workspace_id})

    def get_version(self, skill_id: str, version: str, workspace_id: str | None) -> Any:
        return self._rpc(
            "get_director_skill_version",
            {"p_skill_id": skill_id, "p_version": version, "p_workspace_id": workspace_id},
        )

    def append_audit(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "append_director_skill_audit_event",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    # ------------------------------------------------------------------ plans
    def record_plan(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_plan",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    def get_plan(self, plan_id: str, workspace_id: str) -> Any:
        return self._rpc(
            "get_director_skill_plan",
            {"p_plan_id": plan_id, "p_workspace_id": workspace_id},
        )

    # ------------------------------------------------------------- executions
    def record_execution(self, payload: Mapping[str, Any], *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_execution",
            {"p_payload": dict(payload), "p_actor_id": actor_id},
        )

    def get_execution(self, workspace_id: str, plan_id: str, idempotency_key: str) -> Any:
        return self._rpc(
            "get_director_skill_execution",
            {
                "p_workspace_id": workspace_id,
                "p_plan_id": plan_id,
                "p_idempotency_key": idempotency_key,
            },
        )

    def list_executions(self, workspace_id: str, plan_id: str, *, limit: int = 100) -> Any:
        return self._rpc(
            "list_director_skill_executions",
            {"p_workspace_id": workspace_id, "p_plan_id": plan_id, "p_limit": int(limit)},
        )

    # --------------------------------------------------------------- outcomes
    def record_outcomes(self, payload: Any, *, actor_id: str) -> Any:
        return self._rpc(
            "record_director_skill_outcomes",
            {"p_payload": list(payload), "p_actor_id": actor_id},
        )

    def list_outcomes(self, workspace_id: str, *, limit: int = 100) -> Any:
        return self._rpc(
            "list_director_skill_outcomes",
            {"p_workspace_id": workspace_id, "p_limit": int(limit)},
        )


def build_skill_store(director_store: Any) -> SupabaseSkillStore | None:
    """Build a durable store only for the canonical durable Director store."""
    if getattr(director_store, "durable", False) is not True:
        return None
    supabase = getattr(director_store, "supabase", None)
    if supabase is None:
        return None
    return SupabaseSkillStore(supabase)


__all__ = ["SkillStoreError", "SupabaseSkillStore", "build_skill_store"]
