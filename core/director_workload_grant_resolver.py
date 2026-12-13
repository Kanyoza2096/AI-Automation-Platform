"""Live, fail-closed Director grant resolution from the V71 Agent Registry."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any, Mapping

from core.director_workload_identity import (
    ALLOWED_DIRECTOR_SCOPES, ALLOWED_ENGINEERING_WORKER_SCOPES,
    WorkloadGrant, public_jwk_thumbprint,
)
from services.v71_1_agent_identity import AgentIdentity, AgentStatus
from services.v71_2_agent_capability_permissions import AgentCapabilityPermission, PermissionEffect
from services.v71_19_agent_registry_postgres_repository import RegistryPersistenceUnavailable


class DirectorGrantResolutionError(RuntimeError):
    """Registry state could not safely establish an active Director grant."""


def _as_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    else:
        raise DirectorGrantResolutionError("invalid_registry_timestamp")
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _json_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise DirectorGrantResolutionError("invalid_registry_json_object")
    return dict(value)


class PostgresDirectorWorkloadGrantResolver:
    """Resolve one unambiguous active key/session and current V71.2 grants."""

    def __init__(self, repository: Any, *, clock=time.time):
        if repository is None:
            raise ValueError("restricted Agent Registry repository is required")
        self.repository = repository
        self.clock = clock

    @staticmethod
    def _permission_applies(permission: AgentCapabilityPermission, environment: str) -> bool:
        scope = dict(permission.scope)
        if permission.effect == PermissionEffect.DENY:
            if not scope:
                return True
            if set(scope) != {"environment"}:
                return True
            allowed = scope["environment"]
            return environment in allowed if isinstance(allowed, (list, tuple, set)) else allowed == environment
        if set(scope) != {"environment"}:
            return False
        allowed = scope["environment"]
        return environment in allowed if isinstance(allowed, (list, tuple, set)) else allowed == environment

    def resolve_active_grant(self, *, workspace_id: str, agent_id: str, key_thumbprint: str) -> WorkloadGrant | None:
        workspace = str(workspace_id or "").strip()
        agent = str(agent_id or "").strip()
        thumbprint = str(key_thumbprint or "").strip()
        if not workspace or not agent or not thumbprint:
            return None
        try:
            state = self.repository.get_workload_grant_records(
                workspace_id=workspace, agent_id=agent, key_thumbprint=thumbprint
            )
        except Exception as exc:
            raise RegistryPersistenceUnavailable("live Agent Registry grant resolution unavailable") from exc
        if not isinstance(state, Mapping):
            return None
        identity_row, key_row = state.get("identity"), state.get("key")
        sessions, permission_rows = state.get("sessions"), state.get("permissions")
        if not isinstance(identity_row, Mapping) or not isinstance(key_row, Mapping):
            return None
        if not isinstance(sessions, (list, tuple)) or not isinstance(permission_rows, (list, tuple)):
            return None
        try:
            declared = identity_row["declared_capabilities"]
            if isinstance(declared, str):
                declared = json.loads(declared)
            if not isinstance(declared, (list, tuple)) or any(not isinstance(x, str) for x in declared):
                return None
            identity = AgentIdentity(
                agent_id=str(identity_row["agent_id"]), workspace_id=str(identity_row["workspace_id"]),
                name=str(identity_row["name"]), purpose=str(identity_row["purpose"]),
                agent_class=str(identity_row["agent_class"]), version=str(identity_row["version"]),
                status=AgentStatus(str(identity_row["status"])),
                declared_capabilities=tuple(declared),
                metadata=_json_mapping(identity_row["metadata"]),
                identity_fingerprint=str(identity_row["identity_fingerprint"]),
            )
            if identity.workspace_id != workspace or identity.agent_id != agent:
                return None
            if identity.status != AgentStatus.ACTIVE or identity.identity_fingerprint != identity.fingerprint():
                return None
            if str(key_row["workspace_id"]) != workspace or str(key_row["agent_id"]) != agent:
                return None
            if str(key_row["key_thumbprint"]) != thumbprint or str(key_row["status"]) != "active":
                return None
            if key_row.get("revoked_at") is not None:
                return None
            if public_jwk_thumbprint(_json_mapping(key_row["public_jwk"])) != thumbprint:
                return None
            now = datetime.fromtimestamp(float(self.clock()), tz=timezone.utc)
            if _as_datetime(key_row["valid_from"]) > now:
                return None
            if key_row.get("expires_at") is not None and _as_datetime(key_row["expires_at"]) <= now:
                return None
            active_sessions = []
            for row in sessions:
                if not isinstance(row, Mapping):
                    return None
                if (str(row.get("workspace_id")) == workspace and str(row.get("agent_id")) == agent
                    and str(row.get("key_thumbprint")) == thumbprint and str(row.get("status")) == "active"
                    and row.get("revoked_at") is None
                    and _as_datetime(row["valid_from"]) <= now and _as_datetime(row["expires_at"]) > now):
                    active_sessions.append(row)
            if len(active_sessions) != 1:
                return None
            session = active_sessions[0]
            environment, session_id = str(session.get("environment") or "").strip(), str(session.get("session_id") or "").strip()
            if not environment or not session_id:
                return None
            class_scopes = {
                "director": ALLOWED_DIRECTOR_SCOPES,
                "engineering_worker": ALLOWED_ENGINEERING_WORKER_SCOPES,
            }.get(identity.agent_class, frozenset())
            if not class_scopes:
                return None
            permissions = []
            for row in permission_rows:
                if not isinstance(row, Mapping):
                    return None
                if str(row.get("workspace_id")) != workspace or str(row.get("agent_id")) != agent:
                    return None
                permission = AgentCapabilityPermission(
                    permission_id=str(row["permission_id"]), workspace_id=str(row["workspace_id"]),
                    agent_id=str(row["agent_id"]), capability=str(row["capability"]),
                    effect=PermissionEffect(str(row["effect"])),
                    scope=_json_mapping(row.get("scope_json", row.get("scope", {}))),
                    version=str(row["version"]), permission_fingerprint=str(row["permission_fingerprint"]),
                )
                if permission.permission_fingerprint != permission.fingerprint():
                    return None
                if permission.capability in class_scopes:
                    if permission.capability not in identity.declared_capabilities:
                        return None
                    permissions.append(permission)
                else:
                    return None
            granted = set()
            for scope_name in class_scopes:
                candidates = [p for p in permissions if p.capability == scope_name]
                if any(p.effect == PermissionEffect.DENY and self._permission_applies(p, environment) for p in candidates):
                    continue
                if any(p.effect == PermissionEffect.ALLOW and self._permission_applies(p, environment) for p in candidates):
                    granted.add(scope_name)
            return WorkloadGrant(
                workspace_id=workspace, agent_id=agent, session_id=session_id, environment=environment,
                key_thumbprint=thumbprint, agent_status=identity.status.value,
                session_status=str(session["status"]), granted_scopes=frozenset(granted),
                session_expires_at=_as_datetime(session["expires_at"]),
            )
        except (KeyError, TypeError, ValueError, DirectorGrantResolutionError):
            return None


__all__ = ["DirectorGrantResolutionError", "PostgresDirectorWorkloadGrantResolver"]
