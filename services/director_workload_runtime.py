"""Production adapters for Director workload signing and Agent Registry grants.

The signer database login is deliberately separate from the Agent Registry writer
and from Supabase service_role. It can execute one fixed Vault function and has
no direct table or Vault-schema privileges.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from core.director_workload_identity import (
    ALLOWED_DIRECTOR_SCOPES,
    ALLOWED_ENGINEERING_WORKER_SCOPES,
    WorkloadGrant,
    WorkloadIdentityError,
    WorkloadKeyUnavailable,
    public_jwk_thumbprint,
)
from services.v71_1_agent_identity import (
    AgentIdentity,
    AgentIdentityRegistry,
    AgentStatus,
)
from services.v71_2_agent_capability_permissions import (
    AgentCapabilityPermission,
    AgentCapabilityPermissionRegistry,
    PermissionEffect,
)


DIRECTOR_SIGNING_KEY_ID = "kdo-director-workload-v1"
DIRECTOR_SIGNING_SECRET_FUNCTION = "public.kdo_director_signing_key"
DEFAULT_KEY_CACHE_SECONDS = 30


class VaultDirectorWorkloadKeyProvider:
    """Load one Ed25519 private key through the restricted signer-only DB login."""

    def __init__(
        self,
        database_url: str | None = None,
        *,
        connection_factory: Any = None,
        cache_seconds: int = DEFAULT_KEY_CACHE_SECONDS,
        clock=time.monotonic,
    ):
        self.database_url = str(
            database_url or os.getenv("KDO_DIRECTOR_SIGNER_DATABASE_URL", "")
        ).strip()
        if connection_factory is None and not self.database_url:
            raise WorkloadKeyUnavailable(
                "KDO_DIRECTOR_SIGNER_DATABASE_URL is required; no privileged fallback is permitted"
            )
        self.connection_factory = connection_factory
        self.cache_seconds = max(0, min(int(cache_seconds), 60))
        self.clock = clock
        self._lock = threading.Lock()
        self._cached: dict[str, tuple[float, Ed25519PrivateKey]] = {}

    def _connect(self):
        if self.connection_factory is not None:
            return self.connection_factory()
        try:
            import psycopg
            return psycopg.connect(
                self.database_url,
                connect_timeout=3,
                application_name="kdo-director-workload-signer",
            )
        except Exception as exc:
            raise WorkloadKeyUnavailable(
                "restricted Director signer database connection unavailable"
            ) from exc

    def _load_private_key(self, kid: str) -> Ed25519PrivateKey:
        if kid != DIRECTOR_SIGNING_KEY_ID:
            raise WorkloadKeyUnavailable("unknown Director workload signing key")
        now = self.clock()
        with self._lock:
            cached = self._cached.get(kid)
            if cached and cached[0] > now:
                return cached[1]

            connection = None
            try:
                connection = self._connect()
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"SELECT {DIRECTOR_SIGNING_SECRET_FUNCTION}(%s)",
                        (kid,),
                    )
                    row = cursor.fetchone()
                if not row or not isinstance(row[0], str):
                    raise WorkloadKeyUnavailable("Director signing key not found in Vault")
                encoded = row[0]
                raw = base64.urlsafe_b64decode(
                    encoded + "=" * ((4 - len(encoded) % 4) % 4)
                )
                if len(raw) != 32:
                    raise WorkloadKeyUnavailable("Director signing key has invalid Ed25519 length")
                key = Ed25519PrivateKey.from_private_bytes(raw)
                if self.cache_seconds:
                    self._cached[kid] = (now + self.cache_seconds, key)
                return key
            except WorkloadKeyUnavailable:
                raise
            except Exception as exc:
                raise WorkloadKeyUnavailable(
                    "could not retrieve Director signing key from restricted Vault function"
                ) from exc
            finally:
                if connection is not None:
                    try:
                        connection.close()
                    except Exception:
                        pass

    def signing_key(self, kid: str) -> Ed25519PrivateKey:
        return self._load_private_key(kid)

    def verification_key(self, kid: str) -> Ed25519PublicKey:
        return self._load_private_key(kid).public_key()


class PostgresDirectorWorkloadGrantResolver:
    """Resolve active identity, key, session and exact Director scope grants."""

    def __init__(self, repository: Any = None):
        if repository is None:
            from services.v71_19_agent_registry_postgres_repository import (
                PostgresAgentRegistryRepository,
            )
            repository = PostgresAgentRegistryRepository()
        self.repository = repository

    @staticmethod
    def _timestamp(value: Any) -> datetime:
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        else:
            raise ValueError("invalid registry timestamp")
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _scope(value: Any) -> dict[str, Any]:
        if isinstance(value, str):
            value = json.loads(value)
        if not isinstance(value, dict):
            raise ValueError("permission scope must be a JSON object")
        return value

    def resolve_active_grant(
        self, *, workspace_id: str, agent_id: str, key_thumbprint: str
    ) -> WorkloadGrant | None:
        workspace = str(workspace_id or "").strip()
        agent_id = str(agent_id or "").strip()
        thumbprint = str(key_thumbprint or "").strip()
        if not workspace or not agent_id or not thumbprint:
            return None

        try:
            records = self.repository.get_workload_grant_records(
                workspace_id=workspace,
                agent_id=agent_id,
                key_thumbprint=thumbprint,
            )
            identity_row = records.get("identity")
            key_row = records.get("key")
            sessions = records.get("sessions") or []
            permission_rows = records.get("permissions") or []
            if not identity_row or not key_row or len(sessions) != 1:
                return None

            identity = AgentIdentity(
                agent_id=str(identity_row["agent_id"]),
                workspace_id=str(identity_row["workspace_id"]),
                name=str(identity_row["name"]),
                purpose=str(identity_row["purpose"]),
                agent_class=str(identity_row["agent_class"]),
                version=str(identity_row["version"]),
                status=AgentStatus(str(identity_row["status"])),
                declared_capabilities=tuple(identity_row["declared_capabilities"] or ()),
                metadata=identity_row["metadata"] or {},
                identity_fingerprint=str(identity_row["identity_fingerprint"]),
            )
            if identity.workspace_id != workspace or identity.agent_id != agent_id:
                return None
            if identity.status != AgentStatus.ACTIVE or identity.fingerprint() != identity.identity_fingerprint:
                return None

            key = key_row
            if (
                str(key.get("workspace_id")) != workspace
                or str(key.get("agent_id")) != agent_id
                or str(key.get("key_thumbprint")) != thumbprint
                or str(key.get("status")) != "active"
                or public_jwk_thumbprint(key.get("public_jwk") or {}) != thumbprint
            ):
                return None

            now = datetime.now(timezone.utc)
            if self._timestamp(key["valid_from"]) > now:
                return None
            if key.get("expires_at") is not None and self._timestamp(key["expires_at"]) <= now:
                return None

            session = sessions[0]
            if (
                str(session.get("workspace_id")) != workspace
                or str(session.get("agent_id")) != agent_id
                or str(session.get("key_thumbprint")) != thumbprint
                or str(session.get("status")) != "active"
            ):
                return None
            environment = str(session.get("environment") or "").strip()
            session_id = str(session.get("session_id") or "").strip()
            if not environment or not session_id:
                return None
            if not (
                self._timestamp(session["valid_from"]) <= now < self._timestamp(session["expires_at"])
            ):
                return None

            identity_registry = AgentIdentityRegistry(workspace)
            identity_registry._agents[agent_id] = identity
            permission_registry = AgentCapabilityPermissionRegistry(
                workspace, identity_registry
            )
            for row in permission_rows:
                if (
                    str(row.get("workspace_id")) != workspace
                    or str(row.get("agent_id")) != agent_id
                ):
                    return None
                permission = AgentCapabilityPermission(
                    permission_id=str(row["permission_id"]),
                    workspace_id=str(row["workspace_id"]),
                    agent_id=str(row["agent_id"]),
                    capability=str(row["capability"]),
                    effect=PermissionEffect(str(row["effect"])),
                    scope=self._scope(row["scope_json"]),
                    version=str(row["version"]),
                    permission_fingerprint=str(row["permission_fingerprint"]),
                )
                if permission.permission_fingerprint != permission.fingerprint():
                    return None
                if permission.capability not in identity.declared_capabilities:
                    return None
                permission_registry._permissions[permission.permission_id] = permission

            requested_scope = {
                "workspace_id": workspace,
                "environment": environment,
            }
            class_scopes = {
                "director": ALLOWED_DIRECTOR_SCOPES,
                "engineering_worker": ALLOWED_ENGINEERING_WORKER_SCOPES,
            }.get(identity.agent_class, frozenset())
            if not class_scopes:
                return None
            granted = set()
            for scope in class_scopes:
                allowed, _ = permission_registry.check(
                    agent_id=agent_id,
                    capability=scope,
                    requested_scope=requested_scope,
                )
                if allowed:
                    granted.add(scope)
            if not granted:
                return None

            return WorkloadGrant(
                workspace_id=workspace,
                agent_id=agent_id,
                session_id=session_id,
                environment=environment,
                key_thumbprint=thumbprint,
                agent_status=identity.status.value,
                session_status=str(session["status"]),
                granted_scopes=frozenset(granted),
            )
        except Exception:
            # Registry/database failures and malformed rows are authorization
            # failures. Never fall back to process memory or service_role.
            return None


class DirectorWorkloadRequestAuthenticator:
    """Verify a DPoP-bound workload token against live grants for one request."""

    def __init__(self, *, token_verifier: Any, grant_resolver: Any, dpop_verifier: Any):
        self.token_verifier = token_verifier
        self.grant_resolver = grant_resolver
        self.dpop_verifier = dpop_verifier

    def resolve_principal(self, *, access_token: str, workspace_id: str):
        """Verify token and re-resolve its active workspace grant without consuming DPoP."""
        principal = self.token_verifier.verify(access_token)
        workspace = str(workspace_id or "").strip()
        if not workspace or principal.workspace_id != workspace:
            raise WorkloadIdentityError("workload_workspace_mismatch")
        if principal.actor_type != "agent" or "director:swarm" not in principal.scopes:
            raise WorkloadIdentityError("director_swarm_scope_required")

        grant = self.grant_resolver.resolve_active_grant(
            workspace_id=workspace,
            agent_id=principal.agent_id,
            key_thumbprint=principal.confirmation_thumbprint,
        )
        if grant is None:
            raise WorkloadIdentityError("active_workload_grant_required")
        if (
            grant.workspace_id != workspace
            or grant.agent_id != principal.agent_id
            or grant.session_id != principal.session_id
            or grant.environment != principal.environment
            or grant.key_thumbprint != principal.confirmation_thumbprint
            or grant.agent_status != "active"
            or grant.session_status != "active"
            or not principal.scopes.issubset(grant.granted_scopes)
            or "director:swarm" not in grant.granted_scopes
        ):
            raise WorkloadIdentityError("workload_grant_binding_mismatch")
        return principal

    def verify_request(
        self, *, access_token: str, proof: str, method: str,
        target_uri: str, workspace_id: str,
    ):
        principal = self.resolve_principal(
            access_token=access_token,
            workspace_id=workspace_id,
        )
        self.dpop_verifier.verify(
            access_token=access_token,
            principal=principal,
            proof=proof,
            method=method,
            target_uri=target_uri,
        )
        return principal


__all__ = [
    "DIRECTOR_SIGNING_KEY_ID",
    "DirectorWorkloadRequestAuthenticator",
    "PostgresDirectorWorkloadGrantResolver",
    "VaultDirectorWorkloadKeyProvider",
]
