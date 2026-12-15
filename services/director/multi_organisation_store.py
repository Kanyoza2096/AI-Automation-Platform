"""Durable persistence for workspace-scoped multi-organisation grants."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping


class MultiOrganisationStoreError(RuntimeError):
    pass


def _rows(result: Any) -> list[dict[str, Any]]:
    return [
        dict(item) for item in (getattr(result, "data", None) or [])
        if isinstance(item, Mapping)
    ]


def _parse_timestamp(value: Any) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise MultiOrganisationStoreError("cross_tenant_grant_timestamp_invalid")
    if parsed.tzinfo is None:
        raise MultiOrganisationStoreError("cross_tenant_grant_timestamp_timezone_required")
    return parsed.astimezone(timezone.utc)


class SupabaseMultiOrganisationStore:
    """Service-role-only durable record store. It never proves request identity."""

    def __init__(self, client: Any) -> None:
        if client is None or not callable(getattr(client, "table", None)):
            raise MultiOrganisationStoreError("multi_organisation_service_role_client_required")
        self._client = client

    @staticmethod
    def _run(operation: str, callback):
        try:
            return callback()
        except MultiOrganisationStoreError:
            raise
        except Exception as exc:
            raise MultiOrganisationStoreError(
                f"multi_organisation_{operation}_unavailable"
            ) from exc

    def list_workspaces(self) -> tuple[dict[str, Any], ...]:
        result = self._run(
            "workspace_list",
            lambda: self._client.table("director_tenant_workspaces")
            .select("tenant_id,workspace_id,policy_version,enabled,registered_by,registered_at")
            .order("tenant_id")
            .order("workspace_id")
            .limit(1000)
            .execute(),
        )
        return tuple(_rows(result))

    def get_workspace(
        self, *, tenant_id: str, workspace_id: str
    ) -> dict[str, Any] | None:
        result = self._run(
            "workspace_read",
            lambda: self._client.table("director_tenant_workspaces")
            .select("tenant_id,workspace_id,policy_version,enabled,registered_by,registered_at")
            .eq("tenant_id", tenant_id)
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute(),
        )
        values = _rows(result)
        return values[0] if values else None

    def register_workspace(
        self, *, tenant_id: str, workspace_id: str,
        policy_version: str, registered_by: str,
    ) -> dict[str, Any]:
        required = (tenant_id, workspace_id, policy_version, registered_by)
        if any(not str(value or "").strip() for value in required):
            raise MultiOrganisationStoreError("tenant_workspace_registration_invalid")
        existing = self.get_workspace(
            tenant_id=tenant_id, workspace_id=workspace_id
        )
        if existing is not None:
            if (
                existing["policy_version"] == policy_version
                and existing["enabled"] is True
            ):
                return existing
            raise MultiOrganisationStoreError("tenant_workspace_policy_conflict")
        by_workspace = self._run(
            "workspace_unique_check",
            lambda: self._client.table("director_tenant_workspaces")
            .select("tenant_id,workspace_id")
            .eq("workspace_id", workspace_id)
            .limit(1)
            .execute(),
        )
        rows = _rows(by_workspace)
        if rows:
            raise MultiOrganisationStoreError("workspace_already_bound_to_another_tenant")
        row = {
            "tenant_id": tenant_id,
            "workspace_id": workspace_id,
            "policy_version": policy_version,
            "enabled": True,
            "registered_by": registered_by,
        }
        try:
            result = self._run(
                "workspace_register",
                lambda: self._client.table("director_tenant_workspaces")
                .insert(row)
                .execute(),
            )
            values = _rows(result)
            if values:
                return values[0]
        except MultiOrganisationStoreError as exc:
            current = self.get_workspace(
                tenant_id=tenant_id, workspace_id=workspace_id
            )
            if (
                current is not None
                and current["policy_version"] == policy_version
                and current["enabled"] is True
            ):
                return current
            raise MultiOrganisationStoreError(
                "tenant_workspace_registration_conflict"
            ) from exc
        current = self.get_workspace(
            tenant_id=tenant_id, workspace_id=workspace_id
        )
        if current is not None:
            return current
        raise MultiOrganisationStoreError("tenant_workspace_registration_unconfirmed")

    def list_grants(
        self, *, source_tenant_id: str, source_workspace_id: str, limit: int = 200
    ) -> tuple[dict[str, Any], ...]:
        if not 1 <= int(limit) <= 500:
            raise MultiOrganisationStoreError("cross_tenant_grant_limit_invalid")
        result = self._run(
            "grant_list",
            lambda: self._client.table("director_cross_tenant_grants")
            .select("*")
            .eq("source_tenant_id", source_tenant_id)
            .eq("source_workspace_id", source_workspace_id)
            .order("created_at", desc=True)
            .limit(int(limit))
            .execute(),
        )
        return tuple(_rows(result))

    def get_grant(self, grant_id: str) -> dict[str, Any] | None:
        result = self._run(
            "grant_read",
            lambda: self._client.table("director_cross_tenant_grants")
            .select("*")
            .eq("grant_id", grant_id)
            .limit(1)
            .execute(),
        )
        values = _rows(result)
        return values[0] if values else None

    def create_grant(self, grant: Mapping[str, Any]) -> dict[str, Any]:
        row = dict(grant)
        required = (
            "grant_id", "source_tenant_id", "source_workspace_id",
            "target_tenant_id", "target_workspace_id", "resource_type",
            "resource_id", "granted_by", "reason", "expires_at",
        )
        if any(not str(row.get(key) or "").strip() for key in required):
            raise MultiOrganisationStoreError("cross_tenant_grant_record_invalid")
        row["expires_at"] = _parse_timestamp(row["expires_at"]).isoformat()
        existing = self.get_grant(str(row["grant_id"]))
        if existing is not None:
            same = all(
                str(existing.get(key) or "") == str(row.get(key) or "")
                for key in required
            )
            if same:
                return existing
            raise MultiOrganisationStoreError("cross_tenant_grant_idempotency_conflict")
        try:
            result = self._run(
                "grant_create",
                lambda: self._client.table("director_cross_tenant_grants")
                .insert(row)
                .execute(),
            )
            values = _rows(result)
            if values:
                return values[0]
        except MultiOrganisationStoreError as exc:
            existing = self.get_grant(str(row["grant_id"]))
            if existing is not None and all(
                str(existing.get(key) or "") == str(row.get(key) or "")
                for key in required
            ):
                return existing
            raise MultiOrganisationStoreError(
                "cross_tenant_grant_create_conflict"
            ) from exc
        existing = self.get_grant(str(row["grant_id"]))
        if existing is not None:
            return existing
        raise MultiOrganisationStoreError("cross_tenant_grant_create_unconfirmed")

    def revoke_grant(
        self, *, grant_id: str, revoked_by: str, reason: str
    ) -> dict[str, Any]:
        if not str(revoked_by or "").strip() or not str(reason or "").strip():
            raise MultiOrganisationStoreError("cross_tenant_grant_revocation_invalid")
        existing = self.get_grant(grant_id)
        if existing is None:
            raise MultiOrganisationStoreError("cross_tenant_grant_not_found")
        if existing.get("revoked_at") is not None:
            return existing
        revoked_at = datetime.now(timezone.utc).isoformat()
        try:
            result = self._run(
                "grant_revoke",
                lambda: self._client.table("director_cross_tenant_grants")
                .update({
                    "revoked_at": revoked_at,
                    "revoked_by": revoked_by,
                    "revocation_reason": reason,
                })
                .eq("grant_id", grant_id)
                .is_("revoked_at", "null")
                .execute(),
            )
            values = _rows(result)
            if values:
                return values[0]
        except MultiOrganisationStoreError as exc:
            current = self.get_grant(grant_id)
            if current is not None and current.get("revoked_at") is not None:
                return current
            raise
        current = self.get_grant(grant_id)
        if current is not None and current.get("revoked_at") is not None:
            return current
        raise MultiOrganisationStoreError("cross_tenant_grant_revocation_conflict")

    def record_audit(self, event: Mapping[str, Any]) -> None:
        value = dict(event)
        row = {
            "event_type": str(value.get("event") or "").strip(),
            "grant_id": value.get("grant_id"),
            "source_tenant_id": value.get("source_tenant_id"),
            "source_workspace_id": value.get("source_workspace_id"),
            "target_tenant_id": value.get("target_tenant_id"),
            "target_workspace_id": value.get("target_workspace_id"),
            "actor_id": str(
                value.get("principal_id")
                or value.get("granted_by")
                or value.get("revoked_by")
                or value.get("actor_id")
                or "system"
            ),
            "reason": str(value.get("reason") or value.get("event") or "cross_tenant_access"),
            "payload": value,
        }
        self._run(
            "audit_write",
            lambda: self._client.table("director_cross_tenant_audit")
            .insert(row)
            .execute(),
        )

    def list_audit(
        self, *, workspace_id: str, limit: int = 200
    ) -> tuple[dict[str, Any], ...]:
        if not 1 <= int(limit) <= 500:
            raise MultiOrganisationStoreError("cross_tenant_audit_limit_invalid")
        result = self._run(
            "audit_read",
            lambda: self._client.table("director_cross_tenant_audit")
            .select("*")
            .or_(
                f"source_workspace_id.eq.{workspace_id},target_workspace_id.eq.{workspace_id}"
            )
            .order("recorded_at", desc=True)
            .limit(int(limit))
            .execute(),
        )
        return tuple(_rows(result))


__all__ = ["MultiOrganisationStoreError", "SupabaseMultiOrganisationStore"]
