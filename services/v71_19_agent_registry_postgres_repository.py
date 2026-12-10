"""Transactional V71.1/V71.2 registry repository.

This repository is deliberately separate from the Supabase service-role client.
It uses a dedicated PostgreSQL login whose membership grants only the registry
writer role. Every operation pins the workspace in transaction-local state and
also includes an explicit workspace predicate.

The connection URL is KDO_AGENT_REGISTRY_DATABASE_URL. Never fall back to the
general Supabase service-role client or the Engineering Worker database URL.

IMPORTANT: app.workspace_id is set by this application process. This RLS guard
is defense-in-depth against missing workspace predicates; it is NOT an
independent tenant-authentication boundary against a compromised process holding
this shared DSN. Strong isolation requires a per-workspace credential or a
separately trusted workspace-binding broker before this DSN is used as a
cross-tenant security boundary.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from typing import Any, Iterator, Mapping


class RegistryPersistenceUnavailable(RuntimeError):
    """Raised when durable registry storage is not configured or unavailable."""


class RegistryRecordConflict(RegistryPersistenceUnavailable):
    """Raised when a create/update conflicts with an existing registry version."""


class PostgresAgentRegistryRepository:
    """Small transactional repository for the existing V71 identity/grant tables."""

    def __init__(self, connection_factory=None, *, database_url: str | None = None):
        self._database_url = (database_url if database_url is not None else
                              os.getenv("KDO_AGENT_REGISTRY_DATABASE_URL", "")).strip()
        self._connection_factory = connection_factory
        if not self._database_url and self._connection_factory is None:
            raise RegistryPersistenceUnavailable(
                "KDO_AGENT_REGISTRY_DATABASE_URL is required; no privileged fallback is permitted"
            )

    def _connect(self):
        if self._connection_factory is not None:
            return self._connection_factory()
        try:
            import psycopg
            return psycopg.connect(self._database_url, connect_timeout=5)
        except Exception as exc:
            raise RegistryPersistenceUnavailable("could not connect to restricted registry database") from exc

    @contextmanager
    def _transaction(self, workspace_id: str) -> Iterator[Any]:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise ValueError("workspace_id is required")
        connection = self._connect()
        try:
            with connection:
                with connection.cursor() as cursor:
                    # Reject accidental use of postgres/service_role or any
                    # other BYPASSRLS connection before touching registry data.
                    cursor.execute(
                        """SELECT (
                                      r.rolsuper OR r.rolbypassrls OR NOT r.rolinherit
                                      OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                                  ),
                                  pg_has_role(current_user, 'kdo_agent_registry_writer', 'member'),
                                  pg_has_role(current_user, 'service_role', 'member'),
                                  NOT EXISTS (
                                      SELECT 1
                                        FROM pg_auth_members AS m
                                        JOIN pg_roles AS granted ON granted.oid = m.roleid
                                       WHERE m.member = r.oid
                                         AND granted.rolname <> 'kdo_agent_registry_writer'
                                  ),
                                  NOT EXISTS (
                                      SELECT 1
                                        FROM pg_auth_members AS m
                                       WHERE m.member = (
                                           SELECT oid FROM pg_roles
                                            WHERE rolname = 'kdo_agent_registry_writer'
                                       )
                                  )
                             FROM pg_roles AS r
                            WHERE r.rolname = current_user"""
                    )
                    role_state = cursor.fetchone()
                    if (
                        not role_state
                        or role_state[0]
                        or not role_state[1]
                        or role_state[2]
                        or not role_state[3]
                        or not role_state[4]
                    ):
                        raise RegistryPersistenceUnavailable(
                            "database login must be a least-privilege INHERIT member of kdo_agent_registry_writer only"
                        )
                    # RLS policies use this transaction-local setting. It cannot
                    # leak to a later transaction on a pooled/reused connection.
                    cursor.execute("SELECT set_config('app.workspace_id', %s, true)", (workspace,))
                    yield cursor
        finally:
            connection.close()

    @staticmethod
    def _json(value: Any) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)

    def verify(self, workspace_id: str) -> None:
        """Verify the configured DSN is restricted and the writer role is active."""
        with self._transaction(workspace_id):
            return None

    def list_identities(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._transaction(workspace_id) as cursor:
            cursor.execute(
                """SELECT workspace_id, agent_id, name, purpose, agent_class, version,
                          status, declared_capabilities, metadata, identity_fingerprint,
                          created_at, updated_at
                     FROM public.agent_identities
                    WHERE workspace_id = %s
                    ORDER BY agent_id""",
                (str(workspace_id),),
            )
            columns = [item.name for item in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def list_permissions(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._transaction(workspace_id) as cursor:
            cursor.execute(
                """SELECT permission_id, workspace_id, agent_id, capability, effect,
                          scope_json, version, permission_fingerprint, created_at
                     FROM public.agent_capability_permissions
                    WHERE workspace_id = %s
                    ORDER BY permission_id""",
                (str(workspace_id),),
            )
            columns = [item.name for item in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def create_identity(self, identity: Any) -> None:
        """Insert a new identity only; never overwrite a previously registered agent."""
        if not identity.identity_fingerprint or identity.identity_fingerprint != identity.fingerprint():
            raise ValueError("identity fingerprint is missing or invalid")
        workspace = str(identity.workspace_id)
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.agent_identities
                       (workspace_id, agent_id, name, purpose, agent_class, version,
                        status, declared_capabilities, metadata, identity_fingerprint, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, now())
                   ON CONFLICT (workspace_id, agent_id) DO NOTHING""",
                (workspace, identity.agent_id, identity.name, identity.purpose,
                 identity.agent_class, identity.version, identity.status.value,
                 self._json(list(identity.declared_capabilities)),
                 self._json(dict(identity.metadata)), identity.identity_fingerprint),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict(
                    "agent identity already exists; a registration cannot overwrite it"
                )

    def update_identity(self, identity: Any, *, expected_fingerprint: str) -> None:
        """Update only the exact identity revision that was read by the caller."""
        if not identity.identity_fingerprint or identity.identity_fingerprint != identity.fingerprint():
            raise ValueError("identity fingerprint is missing or invalid")
        workspace = str(identity.workspace_id)
        expected = str(expected_fingerprint or "").strip()
        if not expected:
            raise ValueError("expected_fingerprint is required for identity updates")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """UPDATE public.agent_identities
                      SET name = %s, purpose = %s, agent_class = %s, version = %s,
                          status = %s, declared_capabilities = %s::jsonb,
                          metadata = %s::jsonb, identity_fingerprint = %s, updated_at = now()
                    WHERE workspace_id = %s AND agent_id = %s
                      AND identity_fingerprint = %s""",
                (identity.name, identity.purpose, identity.agent_class, identity.version,
                 identity.status.value, self._json(list(identity.declared_capabilities)),
                 self._json(dict(identity.metadata)), identity.identity_fingerprint,
                 workspace, identity.agent_id, expected),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict(
                    "agent identity changed or disappeared; refusing stale status update"
                )

    def save_permission(self, permission: Any) -> None:
        if not permission.permission_fingerprint or permission.permission_fingerprint != permission.fingerprint():
            raise ValueError("permission fingerprint is missing or invalid")
        workspace = str(permission.workspace_id)
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.agent_capability_permissions
                       (permission_id, workspace_id, agent_id, capability, effect,
                        scope_json, version, permission_fingerprint)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (permission_id) DO NOTHING""",
                (permission.permission_id, workspace, permission.agent_id,
                 permission.capability, permission.effect.value, self._json(dict(permission.scope)),
                 permission.version, permission.permission_fingerprint),
            )
            if cursor.rowcount != 1:
                raise RegistryPersistenceUnavailable(
                    "permission write conflicted or did not affect exactly one row; existing permission records are immutable"
                )
