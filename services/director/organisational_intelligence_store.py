"""Durable, workspace-scoped storage for verified organisational intelligence."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any, Mapping


class OrganisationalIntelligenceStoreError(RuntimeError):
    pass


def _payload(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(row, Mapping):
        return None
    value = row.get("payload")
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return None
    return dict(value) if isinstance(value, Mapping) else None


class SupabaseOrganisationalIntelligenceStore:
    """Backend-only persistence; callers must provide trusted tenant/workspace IDs."""

    def __init__(self, client: Any) -> None:
        if client is None or not callable(getattr(client, "table", None)):
            raise OrganisationalIntelligenceStoreError("organisational_intelligence_database_required")
        self._client = client

    async def _run(self, operation: str, callback):
        try:
            return await asyncio.to_thread(callback)
        except Exception as exc:
            raise OrganisationalIntelligenceStoreError(
                f"organisational_intelligence_{operation}_unavailable"
            ) from exc

    async def get_memory(
        self, *, record_id: str, tenant_id: str, workspace_id: str
    ) -> dict[str, Any] | None:
        result = await self._run(
            "memory_read",
            lambda: self._client.table("director_organisational_memory")
            .select("payload")
            .eq("record_id", record_id)
            .eq("tenant_id", tenant_id)
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute(),
        )
        rows = list(getattr(result, "data", None) or [])
        return _payload(rows[0]) if rows else None

    async def save_memory(self, record: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(record)
        required = ("record_id", "tenant_id", "workspace_id", "mission_id", "task_id", "kind", "content_hash")
        if any(not str(payload.get(key) or "").strip() for key in required):
            raise OrganisationalIntelligenceStoreError("organisational_memory_scope_invalid")
        if payload.get("verified") is not True:
            raise OrganisationalIntelligenceStoreError("organisational_memory_requires_verified_evidence")
        row = {
            "record_id": str(payload["record_id"]),
            "tenant_id": str(payload["tenant_id"]),
            "workspace_id": str(payload["workspace_id"]),
            "mission_id": str(payload["mission_id"]),
            "task_id": str(payload["task_id"]),
            "kind": str(payload["kind"]),
            "content_hash": str(payload["content_hash"]),
            "evidence_refs": list(payload.get("evidence_refs") or []),
            "verified": True,
            "payload": payload,
            "created_at": payload.get("created_at"),
        }
        existing = await self.get_memory(
            record_id=row["record_id"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
        )
        if existing is not None:
            if existing != payload:
                raise OrganisationalIntelligenceStoreError("organisational_memory_idempotency_conflict")
            return existing
        try:
            result = await self._run(
                "memory_write",
                lambda: self._client.table("director_organisational_memory").insert(row).execute(),
            )
            rows = list(getattr(result, "data", None) or [])
            if not rows:
                raise OrganisationalIntelligenceStoreError("organisational_memory_write_unconfirmed")
            return payload
        except OrganisationalIntelligenceStoreError as exc:
            # A concurrent identical insert is a replay; a different payload
            # under the same scoped ID is a conflict, never an overwrite.
            existing = await self.get_memory(
                record_id=row["record_id"],
                tenant_id=row["tenant_id"],
                workspace_id=row["workspace_id"],
            )
            if existing == payload:
                return existing
            if existing is not None:
                raise OrganisationalIntelligenceStoreError(
                    "organisational_memory_idempotency_conflict"
                ) from exc
            raise

    async def list_memory(
        self, *, tenant_id: str, workspace_id: str, kind: str | None = None, limit: int = 100
    ) -> tuple[dict[str, Any], ...]:
        if not 1 <= int(limit) <= 500:
            raise OrganisationalIntelligenceStoreError("organisational_memory_limit_invalid")
        def query():
            statement = (
                self._client.table("director_organisational_memory")
                .select("payload")
                .eq("tenant_id", tenant_id)
                .eq("workspace_id", workspace_id)
            )
            if kind is not None:
                statement = statement.eq("kind", kind)
            return statement.order("created_at", desc=True).limit(int(limit)).execute()
        result = await self._run("memory_list", query)
        return tuple(
            payload for row in (getattr(result, "data", None) or [])
            if (payload := _payload(row)) is not None
        )

    async def get_goal(
        self, *, goal_id: str, tenant_id: str, workspace_id: str
    ) -> dict[str, Any] | None:
        result = await self._run(
            "goal_read",
            lambda: self._client.table("director_organisational_goals")
            .select("payload")
            .eq("goal_id", goal_id)
            .eq("tenant_id", tenant_id)
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute(),
        )
        rows = list(getattr(result, "data", None) or [])
        return _payload(rows[0]) if rows else None

    async def save_goal(self, goal: Mapping[str, Any]) -> dict[str, Any]:
        payload = dict(goal)
        required = ("goal_id", "tenant_id", "workspace_id", "mission_id", "task_id", "metric")
        if any(not str(payload.get(key) or "").strip() for key in required):
            raise OrganisationalIntelligenceStoreError("organisational_goal_scope_invalid")
        if payload.get("verified") is not True:
            raise OrganisationalIntelligenceStoreError("organisational_goal_requires_verified_evidence")
        row = {
            "goal_id": str(payload["goal_id"]),
            "tenant_id": str(payload["tenant_id"]),
            "workspace_id": str(payload["workspace_id"]),
            "mission_id": str(payload["mission_id"]),
            "task_id": str(payload["task_id"]),
            "metric": str(payload["metric"]),
            "evidence_refs": list(payload.get("evidence_refs") or []),
            "verified": True,
            "payload": payload,
            "recorded_at": payload.get("recorded_at"),
        }
        existing = await self.get_goal(
            goal_id=row["goal_id"],
            tenant_id=row["tenant_id"],
            workspace_id=row["workspace_id"],
        )
        if existing is not None:
            if existing != payload:
                raise OrganisationalIntelligenceStoreError("organisational_goal_idempotency_conflict")
            return existing
        try:
            result = await self._run(
                "goal_write",
                lambda: self._client.table("director_organisational_goals").insert(row).execute(),
            )
            rows = list(getattr(result, "data", None) or [])
            if not rows:
                raise OrganisationalIntelligenceStoreError("organisational_goal_write_unconfirmed")
            return payload
        except OrganisationalIntelligenceStoreError as exc:
            existing = await self.get_goal(
                goal_id=row["goal_id"],
                tenant_id=row["tenant_id"],
                workspace_id=row["workspace_id"],
            )
            if existing == payload:
                return existing
            if existing is not None:
                raise OrganisationalIntelligenceStoreError(
                    "organisational_goal_idempotency_conflict"
                ) from exc
            raise

    async def list_goals(
        self, *, tenant_id: str, workspace_id: str, limit: int = 100
    ) -> tuple[dict[str, Any], ...]:
        if not 1 <= int(limit) <= 500:
            raise OrganisationalIntelligenceStoreError("organisational_goal_limit_invalid")
        result = await self._run(
            "goal_list",
            lambda: self._client.table("director_organisational_goals")
            .select("payload")
            .eq("tenant_id", tenant_id)
            .eq("workspace_id", workspace_id)
            .order("recorded_at", desc=True)
            .limit(int(limit))
            .execute(),
        )
        return tuple(
            payload for row in (getattr(result, "data", None) or [])
            if (payload := _payload(row)) is not None
        )


    async def get_cross_domain_certification(
        self, *, workspace_id: str, mission_id: str
    ) -> dict[str, Any] | None:
        result = await self._run(
            "cross_domain_certification_read",
            lambda: self._client.table("director_cross_domain_certifications")
            .select("payload,request_fingerprint,created_by,created_at")
            .eq("workspace_id", workspace_id)
            .eq("mission_id", mission_id)
            .limit(1)
            .execute(),
        )
        rows = list(getattr(result, "data", None) or [])
        if not rows:
            return None
        row = rows[0]
        payload = row.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                return None
        if not isinstance(payload, Mapping):
            return None
        return {
            "payload": dict(payload),
            "request_fingerprint": str(row.get("request_fingerprint") or ""),
            "created_by": str(row.get("created_by") or ""),
            "created_at": row.get("created_at"),
        }

    async def save_cross_domain_certification(
        self, *, certification_id: str, workspace_id: str, mission_id: str,
        request_fingerprint: str, certified: bool, payload: Mapping[str, Any],
        created_by: str,
    ) -> dict[str, Any]:
        if (
            not certification_id or not workspace_id or not mission_id
            or not created_by or len(request_fingerprint) != 64
            or any(ch not in "0123456789abcdef" for ch in request_fingerprint)
            or not isinstance(payload, Mapping)
        ):
            raise OrganisationalIntelligenceStoreError(
                "cross_domain_certification_record_invalid"
            )
        row = {
            "certification_id": certification_id,
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "request_fingerprint": request_fingerprint,
            "certified": bool(certified),
            "payload": dict(payload),
            "created_by": created_by,
        }
        existing = await self.get_cross_domain_certification(
            workspace_id=workspace_id, mission_id=mission_id
        )
        if existing is not None:
            if existing["request_fingerprint"] == request_fingerprint:
                return existing
            raise OrganisationalIntelligenceStoreError(
                "cross_domain_certification_already_recorded"
            )
        try:
            result = await self._run(
                "cross_domain_certification_write",
                lambda: self._client.table("director_cross_domain_certifications")
                .insert(row)
                .execute(),
            )
            rows = list(getattr(result, "data", None) or [])
            if rows:
                return {
                    "payload": dict(payload),
                    "request_fingerprint": request_fingerprint,
                    "created_by": created_by,
                }
        except OrganisationalIntelligenceStoreError:
            existing = await self.get_cross_domain_certification(
                workspace_id=workspace_id, mission_id=mission_id
            )
            if existing is not None and existing["request_fingerprint"] == request_fingerprint:
                return existing
            if existing is not None:
                raise OrganisationalIntelligenceStoreError(
                    "cross_domain_certification_already_recorded"
                )
            raise
        existing = await self.get_cross_domain_certification(
            workspace_id=workspace_id, mission_id=mission_id
        )
        if existing is not None and existing["request_fingerprint"] == request_fingerprint:
            return existing
        raise OrganisationalIntelligenceStoreError(
            "cross_domain_certification_write_unconfirmed"
        )

    async def get_domain_profile(
        self, *, workspace_id: str, domain_key: str
    ) -> dict[str, Any] | None:
        result = await self._run(
            "domain_profile_read",
            lambda: self._client.table("director_domain_profiles")
            .select("profile,revision,updated_by,updated_at")
            .eq("workspace_id", workspace_id)
            .eq("domain_key", domain_key)
            .limit(1)
            .execute(),
        )
        rows = list(getattr(result, "data", None) or [])
        if not rows:
            return None
        row = rows[0]
        profile = row.get("profile")
        if isinstance(profile, str):
            try:
                profile = json.loads(profile)
            except (TypeError, ValueError):
                return None
        if not isinstance(profile, Mapping):
            return None
        return {
            "profile": dict(profile),
            "revision": int(row.get("revision") or 0),
            "updated_by": str(row.get("updated_by") or ""),
            "updated_at": row.get("updated_at"),
        }

    async def create_domain_profile(
        self, *, workspace_id: str, domain_key: str,
        profile: Mapping[str, Any], updated_by: str,
    ) -> dict[str, Any]:
        payload = dict(profile)
        row = {
            "workspace_id": workspace_id,
            "domain_key": domain_key,
            "profile": payload,
            "revision": 1,
            "updated_by": str(updated_by or "")[:200],
        }
        try:
            result = await self._run(
                "domain_profile_create",
                lambda: self._client.table("director_domain_profiles").insert(row).execute(),
            )
            rows = list(getattr(result, "data", None) or [])
            if rows:
                return {"profile": payload, "revision": 1, "updated_by": row["updated_by"]}
        except OrganisationalIntelligenceStoreError:
            existing = await self.get_domain_profile(
                workspace_id=workspace_id, domain_key=domain_key
            )
            if existing is not None and existing["profile"] == payload:
                return existing
            if existing is not None:
                raise OrganisationalIntelligenceStoreError("domain_profile_already_exists")
            raise
        existing = await self.get_domain_profile(
            workspace_id=workspace_id, domain_key=domain_key
        )
        if existing is not None and existing["profile"] == payload:
            return existing
        raise OrganisationalIntelligenceStoreError("domain_profile_create_unconfirmed")

    async def update_domain_profile(
        self, *, workspace_id: str, domain_key: str,
        profile: Mapping[str, Any], expected_revision: int, updated_by: str,
    ) -> dict[str, Any]:
        next_revision = int(expected_revision) + 1
        payload = dict(profile)
        result = await self._run(
            "domain_profile_update",
            lambda: self._client.table("director_domain_profiles")
            .update({
                "profile": payload,
                "revision": next_revision,
                "updated_by": str(updated_by or "")[:200],
                "updated_at": datetime.now(timezone.utc).isoformat(),
            })
            .eq("workspace_id", workspace_id)
            .eq("domain_key", domain_key)
            .eq("revision", int(expected_revision))
            .execute(),
        )
        rows = list(getattr(result, "data", None) or [])
        if rows:
            return {
                "profile": payload,
                "revision": next_revision,
                "updated_by": str(updated_by or "")[:200],
            }
        current = await self.get_domain_profile(
            workspace_id=workspace_id, domain_key=domain_key
        )
        if (
            current is not None
            and current["revision"] == next_revision
            and current["profile"] == payload
        ):
            return current
        raise OrganisationalIntelligenceStoreError("domain_profile_revision_conflict")


__all__ = [
    "OrganisationalIntelligenceStoreError",
    "SupabaseOrganisationalIntelligenceStore",
]
