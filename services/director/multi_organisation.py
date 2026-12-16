"""Multi-organisation platform boundary.

Tenants and workspaces are registered explicitly. Resource access is fenced by
the canonical tenant isolation service, budgets are independent per workspace,
and cross-tenant access requires an explicit, audited, expiring grant.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .resource_governor import (
    ResourceDecision,
    ResourceGovernor,
    ResourceLimits,
    ResourceRequest,
)
from .tenant_boundary import (
    DirectorTenantBoundary,
    IdentityAccessVerifier,
    TenantBoundaryError,
    TenantContext,
)
from services.v83_identity_access_hardening import IdentityAccessHardening


class MultiOrganisationError(ValueError):
    pass


class CrossTenantAccessDenied(PermissionError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: Any, name: str, *, limit: int = 128) -> str:
    value = str(value or "").strip()
    if not value:
        raise MultiOrganisationError(f"{name}_required")
    if len(value) > limit:
        raise MultiOrganisationError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class TenantWorkspace:
    tenant_id: str
    workspace_id: str
    policy_version: str
    enabled: bool = True

    def __post_init__(self) -> None:
        for name in ("tenant_id", "workspace_id", "policy_version"):
            _text(getattr(self, name), f"organisation_{name}")
        if not isinstance(self.enabled, bool):
            raise MultiOrganisationError("organisation_enabled_flag_invalid")


@dataclass(frozen=True)
class CrossTenantGrant:
    grant_id: str
    source_tenant_id: str
    source_workspace_id: str
    target_tenant_id: str
    target_workspace_id: str
    resource_type: str
    resource_id: str
    granted_by: str
    reason: str
    expires_at: datetime
    revoked: bool = False

    def __post_init__(self) -> None:
        for name in (
            "grant_id",
            "source_tenant_id",
            "source_workspace_id",
            "target_tenant_id",
            "target_workspace_id",
            "resource_type",
            "resource_id",
            "granted_by",
            "reason",
        ):
            _text(getattr(self, name), f"grant_{name}")

    def active(self, now: datetime) -> bool:
        return not self.revoked and now < self.expires_at



class SQLiteMultiOrganisationStore:
    """Durable, integrity-checked tenant, grant and audit storage."""

    def __init__(self, db_path: str, integrity_key: str) -> None:
        path = str(db_path or "").strip()
        key = str(integrity_key or "").encode("utf-8")
        if not path or path == ":memory:":
            raise MultiOrganisationError("durable_organisation_store_path_required")
        if len(key) < 32:
            raise MultiOrganisationError("durable_organisation_integrity_key_too_short")
        self.db_path = path
        self.integrity_mode = "hmac_sha256"
        self._key = key
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=10000")
        self._db.execute("""CREATE TABLE IF NOT EXISTS organisation_tenants (
            tenant_id TEXT NOT NULL, workspace_id TEXT NOT NULL,
            payload TEXT NOT NULL, fingerprint TEXT NOT NULL,
            PRIMARY KEY (tenant_id, workspace_id), UNIQUE (workspace_id)
        )""")
        self._db.execute("""CREATE TABLE IF NOT EXISTS organisation_grants (
            grant_id TEXT PRIMARY KEY, payload TEXT NOT NULL, fingerprint TEXT NOT NULL
        )""")
        self._db.execute("""CREATE TABLE IF NOT EXISTS organisation_audit (
            sequence INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL, fingerprint TEXT NOT NULL
        )""")
        self._db.commit()

    def _seal(self, payload: dict[str, Any]) -> tuple[str, str]:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        fingerprint = hmac.new(self._key, encoded.encode("utf-8"), hashlib.sha256).hexdigest()
        return encoded, fingerprint

    def _open(self, payload: str, fingerprint: str) -> dict[str, Any]:
        expected = hmac.new(self._key, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, str(fingerprint)):
            raise MultiOrganisationError("durable_organisation_record_integrity_failed")
        try:
            value = json.loads(payload)
        except (TypeError, ValueError) as exc:
            raise MultiOrganisationError("durable_organisation_record_invalid") from exc
        if not isinstance(value, dict):
            raise MultiOrganisationError("durable_organisation_record_invalid")
        return value

    def put_tenant(self, tenant: TenantWorkspace) -> None:
        payload = {"tenant_id": tenant.tenant_id, "workspace_id": tenant.workspace_id,
                   "policy_version": tenant.policy_version, "enabled": tenant.enabled}
        encoded, fingerprint = self._seal(payload)
        with self._lock:
            try:
                self._db.execute("INSERT INTO organisation_tenants VALUES (?, ?, ?, ?)",
                                 (tenant.tenant_id, tenant.workspace_id, encoded, fingerprint))
                self._db.commit()
            except sqlite3.IntegrityError as exc:
                self._db.rollback()
                raise MultiOrganisationError("tenant_workspace_already_registered_or_bound") from exc

    def resolve_workspace(self, workspace_id: str) -> TenantWorkspace | None:
        """Resolve one workspace from the integrity-checked durable registry."""
        workspace_id = _text(workspace_id, "organisation_workspace_id")
        with self._lock:
            row = self._db.execute(
                "SELECT tenant_id, workspace_id, payload, fingerprint "
                "FROM organisation_tenants WHERE workspace_id=?",
                (workspace_id,),
            ).fetchone()
        if row is None:
            return None
        entry = TenantWorkspace(**self._open(row["payload"], row["fingerprint"]))
        if (
            entry.workspace_id != workspace_id
            or entry.workspace_id != row["workspace_id"]
            or entry.tenant_id != row["tenant_id"]
        ):
            raise MultiOrganisationError("tenant_workspace_registry_binding_mismatch")
        return entry

    def list_tenants(self) -> list[TenantWorkspace]:
        with self._lock:
            rows = self._db.execute("SELECT payload, fingerprint FROM organisation_tenants ORDER BY tenant_id, workspace_id").fetchall()
        return [TenantWorkspace(**self._open(row["payload"], row["fingerprint"])) for row in rows]

    def put_grant(self, grant: CrossTenantGrant) -> None:
        payload = {"grant_id": grant.grant_id, "source_tenant_id": grant.source_tenant_id,
                   "source_workspace_id": grant.source_workspace_id, "target_tenant_id": grant.target_tenant_id,
                   "target_workspace_id": grant.target_workspace_id, "resource_type": grant.resource_type,
                   "resource_id": grant.resource_id, "granted_by": grant.granted_by, "reason": grant.reason,
                   "expires_at": grant.expires_at.isoformat(), "revoked": grant.revoked}
        encoded, fingerprint = self._seal(payload)
        with self._lock:
            try:
                self._db.execute("INSERT INTO organisation_grants VALUES (?, ?, ?)",
                                 (grant.grant_id, encoded, fingerprint))
                self._db.commit()
            except sqlite3.IntegrityError as exc:
                self._db.rollback()
                raise MultiOrganisationError("cross_tenant_grant_id_collision") from exc


    def put_grant_and_audit(self, grant: CrossTenantGrant, event: dict[str, Any]) -> None:
        payload = {"grant_id": grant.grant_id, "source_tenant_id": grant.source_tenant_id,
                   "source_workspace_id": grant.source_workspace_id, "target_tenant_id": grant.target_tenant_id,
                   "target_workspace_id": grant.target_workspace_id, "resource_type": grant.resource_type,
                   "resource_id": grant.resource_id, "granted_by": grant.granted_by, "reason": grant.reason,
                   "expires_at": grant.expires_at.isoformat(), "revoked": grant.revoked}
        encoded, fingerprint = self._seal(payload)
        event_id = uuid.uuid4().hex
        audit_encoded, audit_fingerprint = self._seal(event)
        with self._lock, self._db:
            self._db.execute("INSERT INTO organisation_grants VALUES (?, ?, ?)",
                             (grant.grant_id, encoded, fingerprint))
            self._db.execute(
                "INSERT INTO organisation_audit (event_id, payload, fingerprint) VALUES (?, ?, ?)",
                (event_id, audit_encoded, audit_fingerprint),
            )

    def revoke_grant_and_audit(self, grant_id: str, event: dict[str, Any]) -> CrossTenantGrant | None:
        with self._lock:
            grant = self.get_grant(grant_id)
            if grant is None:
                return None
            revoked = CrossTenantGrant(**{**grant.__dict__, "revoked": True})
            payload = {"grant_id": revoked.grant_id, "source_tenant_id": revoked.source_tenant_id,
                       "source_workspace_id": revoked.source_workspace_id, "target_tenant_id": revoked.target_tenant_id,
                       "target_workspace_id": revoked.target_workspace_id, "resource_type": revoked.resource_type,
                       "resource_id": revoked.resource_id, "granted_by": revoked.granted_by, "reason": revoked.reason,
                       "expires_at": revoked.expires_at.isoformat(), "revoked": True}
            encoded, fingerprint = self._seal(payload)
            event_id = uuid.uuid4().hex
            audit_encoded, audit_fingerprint = self._seal(event)
            with self._db:
                self._db.execute(
                    "UPDATE organisation_grants SET payload=?, fingerprint=? WHERE grant_id=?",
                    (encoded, fingerprint, str(grant_id)),
                )
                self._db.execute(
                    "INSERT INTO organisation_audit (event_id, payload, fingerprint) VALUES (?, ?, ?)",
                    (event_id, audit_encoded, audit_fingerprint),
                )
            return revoked

    def get_grant(self, grant_id: str) -> CrossTenantGrant | None:
        with self._lock:
            row = self._db.execute("SELECT payload, fingerprint FROM organisation_grants WHERE grant_id=?",
                                   (str(grant_id),)).fetchone()
        if row is None:
            return None
        item = self._open(row["payload"], row["fingerprint"])
        item["expires_at"] = datetime.fromisoformat(item["expires_at"])
        return CrossTenantGrant(**item)

    def revoke_grant(self, grant_id: str) -> CrossTenantGrant | None:
        grant = self.get_grant(grant_id)
        if grant is None:
            return None
        revoked = CrossTenantGrant(**{**grant.__dict__, "revoked": True})
        payload = {"grant_id": revoked.grant_id, "source_tenant_id": revoked.source_tenant_id,
                   "source_workspace_id": revoked.source_workspace_id, "target_tenant_id": revoked.target_tenant_id,
                   "target_workspace_id": revoked.target_workspace_id, "resource_type": revoked.resource_type,
                   "resource_id": revoked.resource_id, "granted_by": revoked.granted_by, "reason": revoked.reason,
                   "expires_at": revoked.expires_at.isoformat(), "revoked": True}
        encoded, fingerprint = self._seal(payload)
        with self._lock:
            self._db.execute("UPDATE organisation_grants SET payload=?, fingerprint=? WHERE grant_id=?",
                             (encoded, fingerprint, str(grant_id)))
            self._db.commit()
        return revoked

    def append_audit(self, event: dict[str, Any]) -> None:
        event_id = uuid.uuid4().hex
        encoded, fingerprint = self._seal(event)
        with self._lock:
            self._db.execute("INSERT INTO organisation_audit (event_id, payload, fingerprint) VALUES (?, ?, ?)",
                             (event_id, encoded, fingerprint))
            self._db.commit()

    def list_audit(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT payload, fingerprint FROM organisation_audit ORDER BY sequence").fetchall()
        return [self._open(row["payload"], row["fingerprint"]) for row in rows]

    def close(self) -> None:
        with self._lock:
            self._db.close()


class MultiOrganisationPlatform:
    def __init__(
        self,
        *,
        boundary: DirectorTenantBoundary | None = None,
        governor: ResourceGovernor | None = None,
        now: Any = None,
        identity_authority: IdentityAccessHardening | None = None,
        require_durable: bool = True,
        resource_ledger: Any = None,
        organisation_store: SQLiteMultiOrganisationStore | None = None,
    ) -> None:
        self._now = now or _now
        if boundary is None:
            boundary = DirectorTenantBoundary(
                identity_verifier=IdentityAccessVerifier(
                    identity_authority or IdentityAccessHardening()
                ),
                now=self._now,
            )
        self._boundary = boundary
        self._require_durable = bool(require_durable)
        self._organisation_store = organisation_store
        if self._require_durable:
            isolation = getattr(self._boundary, "isolation", None)
            if (
                identity_authority is None
                or getattr(identity_authority, "db_path", ":memory:") == ":memory:"
                or getattr(isolation, "db_path", ":memory:") == ":memory:"
                or getattr(isolation, "integrity_mode", "") != "hmac_sha256"
            ):
                raise MultiOrganisationError(
                    "durable_identity_and_isolation_authorities_required"
                )
            if self._organisation_store is None:
                store_path = (os.getenv("KDO_ORGANISATION_STORE_PATH") or "").strip()
                integrity_key = (os.getenv("KDO_ORGANISATION_STORE_INTEGRITY_KEY") or "").strip()
                if not store_path or not integrity_key:
                    raise MultiOrganisationError(
                        "durable_cross_tenant_grant_store_unavailable"
                    )
                self._organisation_store = SQLiteMultiOrganisationStore(
                    store_path, integrity_key
                )
            if (
                getattr(self._organisation_store, "db_path", ":memory:") == ":memory:"
                or getattr(self._organisation_store, "integrity_mode", "") != "hmac_sha256"
            ):
                raise MultiOrganisationError(
                    "durable_cross_tenant_grant_store_required"
                )
        self._governor = governor or ResourceGovernor(
            resource_ledger, require_durable=require_durable
        )
        if self._require_durable and not bool(getattr(self._governor, "durable", False)):
            raise MultiOrganisationError("durable_resource_ledger_required")
        self._tenants: dict[tuple[str, str], TenantWorkspace] = {}
        self._grants: dict[str, CrossTenantGrant] = {}
        self._audit: list[dict[str, Any]] = []
        if self._organisation_store is not None:
            for tenant in self._organisation_store.list_tenants():
                self._tenants[(tenant.tenant_id, tenant.workspace_id)] = tenant

    def register(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        policy_version: str,
        limits: ResourceLimits | None = None,
    ) -> TenantWorkspace:
        entry = TenantWorkspace(
            tenant_id=_text(tenant_id, "organisation_tenant_id"),
            workspace_id=_text(workspace_id, "organisation_workspace_id"),
            policy_version=_text(policy_version, "organisation_policy_version"),
        )
        key = (entry.tenant_id, entry.workspace_id)
        if key in self._tenants:
            raise MultiOrganisationError("tenant_workspace_already_registered")
        if any(
            existing.workspace_id == entry.workspace_id
            for existing in self._tenants.values()
        ):
            raise MultiOrganisationError("workspace_already_bound_to_another_tenant")
        if self._organisation_store is not None:
            self._organisation_store.put_tenant(entry)
        self._tenants[key] = entry
        self._governor.configure(
            limits
            or ResourceLimits(workspace_id=entry.workspace_id)
        )
        self._record_audit(
            {
                "event": "organisation.registered",
                "tenant_id": entry.tenant_id,
                "workspace_id": entry.workspace_id,
                "policy_version": entry.policy_version,
            }
        )
        return entry

    def resolve_workspace(self, workspace_id: str) -> TenantWorkspace:
        """Return the registered tenant binding for one workspace, fail closed."""
        workspace_id = _text(workspace_id, "organisation_workspace_id")
        if self._require_durable and self._organisation_store is None:
            raise MultiOrganisationError("durable_workspace_tenant_registry_unavailable")
        if self._organisation_store is not None:
            entry = self._organisation_store.resolve_workspace(workspace_id)
        else:
            matches = [
                item for item in self._tenants.values()
                if item.workspace_id == workspace_id
            ]
            if len(matches) > 1:
                raise MultiOrganisationError("workspace_tenant_registry_ambiguous")
            entry = matches[0] if matches else None
        if entry is None:
            raise MultiOrganisationError("workspace_tenant_binding_not_found")
        if not entry.enabled:
            raise MultiOrganisationError("workspace_tenant_binding_disabled")
        if entry.workspace_id != workspace_id or not entry.tenant_id.strip():
            raise MultiOrganisationError("workspace_tenant_registry_binding_invalid")
        return entry

    def bind_resource(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        principal_id: str,
        session_id: str,
        resource_type: str,
        resource_id: str,
    ) -> None:
        context = self._context(
            tenant_id, workspace_id, actor_id, principal_id, session_id
        )
        try:
            self._boundary.bind(
                context, resource_type=resource_type, resource_id=resource_id
            )
        except TenantBoundaryError as exc:
            raise CrossTenantAccessDenied(str(exc)) from exc

    def authorize_resource(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        principal_id: str,
        session_id: str,
        resource_type: str,
        resource_id: str,
    ) -> bool:
        context = self._context(
            tenant_id, workspace_id, actor_id, principal_id, session_id
        )
        try:
            self._boundary.authorize(
                context, resource_type=resource_type, resource_id=resource_id
            )
        except TenantBoundaryError as exc:
            self._record_audit(
                {
                    "event": "organisation.access_denied",
                    "tenant_id": tenant_id,
                    "workspace_id": workspace_id,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "reason": str(exc),
                }
            )
            raise CrossTenantAccessDenied(str(exc)) from exc
        return True

    def grant_cross_tenant(
        self,
        *,
        source_tenant_id: str,
        source_workspace_id: str,
        target_tenant_id: str,
        target_workspace_id: str,
        resource_type: str,
        resource_id: str,
        granted_by: str,
        reason: str,
        grantor_actor_id: str,
        grantor_principal_id: str,
        grantor_session_id: str,
        ttl_seconds: int = 3600,
    ) -> CrossTenantGrant:
        if self._require_durable and self._organisation_store is None:
            raise MultiOrganisationError("durable_cross_tenant_grant_store_unavailable")
        if isinstance(ttl_seconds, bool) or not 60 <= ttl_seconds <= 7 * 24 * 3600:
            raise MultiOrganisationError("cross_tenant_grant_ttl_invalid")
        if (source_tenant_id, source_workspace_id) == (target_tenant_id, target_workspace_id):
            raise MultiOrganisationError("cross_tenant_grant_requires_distinct_scope")
        for key in (
            (source_tenant_id, source_workspace_id),
            (target_tenant_id, target_workspace_id),
        ):
            if key not in self._tenants:
                raise MultiOrganisationError("cross_tenant_grant_scope_not_registered")
        source_context = self._context(
            source_tenant_id,
            source_workspace_id,
            grantor_actor_id,
            grantor_principal_id,
            grantor_session_id,
        )
        if str(granted_by).strip() != source_context.actor_id:
            raise CrossTenantAccessDenied("cross_tenant_grantor_identity_mismatch")
        try:
            self._boundary.authorize_cross_tenant_resource(
                source_context,
                target_tenant_id=target_tenant_id,
                target_workspace_id=target_workspace_id,
                resource_type=resource_type,
                resource_id=resource_id,
            )
        except TenantBoundaryError as exc:
            raise CrossTenantAccessDenied(str(exc)) from exc
        current = self._now()
        grant = CrossTenantGrant(
            grant_id="grant:" + uuid.uuid4().hex,
            source_tenant_id=source_tenant_id,
            source_workspace_id=source_workspace_id,
            target_tenant_id=target_tenant_id,
            target_workspace_id=target_workspace_id,
            resource_type=resource_type,
            resource_id=resource_id,
            granted_by=granted_by,
            reason=reason,
            expires_at=current + timedelta(seconds=ttl_seconds),
        )
        grant_event = {
            "event": "organisation.cross_tenant_granted",
            "grant_id": grant.grant_id,
            "source_tenant_id": source_tenant_id,
            "target_tenant_id": target_tenant_id,
            "resource_id": resource_id,
            "granted_by": grant.granted_by,
        }
        if self._organisation_store is not None:
            self._organisation_store.put_grant_and_audit(grant, grant_event)
        else:
            self._grants[grant.grant_id] = grant
            self._record_audit(grant_event)
        return grant

    def authorize_cross_tenant(
        self,
        grant_id: str,
        *,
        actor_id: str,
        principal_id: str,
        session_id: str,
    ) -> CrossTenantGrant:
        grant = (
            self._organisation_store.get_grant(str(grant_id))
            if self._organisation_store is not None
            else self._grants.get(str(grant_id))
        )
        if grant is None:
            raise CrossTenantAccessDenied("cross_tenant_grant_not_found")
        if not grant.active(self._now()):
            raise CrossTenantAccessDenied("cross_tenant_grant_inactive")
        context = self._context(
            grant.source_tenant_id,
            grant.source_workspace_id,
            actor_id,
            principal_id,
            session_id,
        )
        try:
            self._boundary.authorize_cross_tenant_resource(
                context,
                target_tenant_id=grant.target_tenant_id,
                target_workspace_id=grant.target_workspace_id,
                resource_type=grant.resource_type,
                resource_id=grant.resource_id,
            )
        except TenantBoundaryError as exc:
            self._record_audit(
                {
                    "event": "organisation.cross_tenant_denied",
                    "grant_id": grant.grant_id,
                    "principal_id": principal_id,
                    "reason": str(exc),
                }
            )
            raise CrossTenantAccessDenied(str(exc)) from exc
        self._record_audit(
            {
                "event": "organisation.cross_tenant_access",
                "grant_id": grant.grant_id,
                "source_tenant_id": grant.source_tenant_id,
                "target_tenant_id": grant.target_tenant_id,
                "resource_id": grant.resource_id,
                "principal_id": principal_id,
            }
        )
        return grant

    def revoke_cross_tenant(self, grant_id: str) -> CrossTenantGrant:
        revoke_event = {
            "event": "organisation.cross_tenant_revoked",
            "grant_id": grant_id,
        }
        if self._organisation_store is not None:
            revoked = self._organisation_store.revoke_grant_and_audit(
                str(grant_id), revoke_event
            )
            if revoked is None:
                raise MultiOrganisationError("cross_tenant_grant_not_found")
        else:
            grant = self._grants.get(str(grant_id))
            if grant is None:
                raise MultiOrganisationError("cross_tenant_grant_not_found")
            revoked = CrossTenantGrant(**{**grant.__dict__, "revoked": True})
            self._grants[grant_id] = revoked
            self._record_audit(revoke_event)
        return revoked

    def reserve(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        request: ResourceRequest,
    ) -> ResourceDecision:
        if (tenant_id, workspace_id) not in self._tenants:
            raise MultiOrganisationError("tenant_workspace_not_registered")
        if request.workspace_id != workspace_id:
            raise MultiOrganisationError("resource_request_workspace_mismatch")
        return self._governor.reserve(request, now=self._now())

    def _context(
        self,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
        principal_id: str,
        session_id: str,
    ) -> TenantContext:
        if (tenant_id, workspace_id) not in self._tenants:
            raise MultiOrganisationError("tenant_workspace_not_registered")
        return TenantContext(
            tenant_id=tenant_id,
            workspace_id=workspace_id,
            actor_id=actor_id,
            principal_id=principal_id,
            session_id=session_id,
        )

    def _record_audit(self, event: dict[str, Any]) -> None:
        if self._organisation_store is not None:
            self._organisation_store.append_audit(event)
        else:
            self._audit.append(event)

    @property
    def audit(self) -> tuple[dict[str, Any], ...]:
        if self._organisation_store is not None:
            return tuple(self._organisation_store.list_audit())
        return tuple(self._audit)


__all__ = [
    "CrossTenantAccessDenied",
    "CrossTenantGrant",
    "MultiOrganisationError",
    "MultiOrganisationPlatform",
    "SQLiteMultiOrganisationStore",
    "TenantWorkspace",
]
