"""Read-only, workspace-bound Agent Registry access for the verifier.

This repository is intentionally separate from the registry writer repository.
Its LOGIN is bound to exactly one workspace in
kdo_verification_workspace_bindings and has SELECT-only table privileges.
RLS derives the permitted workspace from session_user, not app.workspace_id.
"""
from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Iterator


class VerificationRegistryReadUnavailable(RuntimeError):
    """The restricted read-only Agent Registry connection is unavailable."""


class PostgresVerificationRegistryReader:
    """Resolve live Director grant records without any registry write surface."""

    def __init__(self, connection_factory):
        if connection_factory is None:
            raise ValueError("read-only registry connection factory is required")
        self._connection_factory = connection_factory

    @contextmanager
    def _transaction(self, workspace_id: str) -> Iterator[Any]:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise ValueError("workspace_id is required")
        connection = self._connection_factory()
        try:
            with connection:
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
                    cursor.execute(
                        """SELECT (
                                  r.rolsuper OR r.rolbypassrls OR NOT r.rolinherit
                                  OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
                              ),
                              pg_has_role(session_user, 'kdo_agent_registry_reader', 'member'),
                              pg_has_role(session_user, 'service_role', 'member'),
                              NOT EXISTS (
                                  SELECT 1 FROM pg_auth_members m
                                  JOIN pg_roles granted ON granted.oid = m.roleid
                                  WHERE m.member = r.oid
                                    AND granted.rolname <> 'kdo_agent_registry_reader'
                              ),
                              NOT EXISTS (
                                  SELECT 1 FROM pg_auth_members m
                                  WHERE m.member = (
                                      SELECT oid FROM pg_roles
                                      WHERE rolname = 'kdo_agent_registry_reader'
                                  )
                              )
                           FROM pg_roles r
                          WHERE r.rolname = session_user::text"""
                    )
                    state = cursor.fetchone()
                    if (
                        not state or state[0] or not state[1] or state[2]
                        or not state[3] or not state[4]
                    ):
                        raise VerificationRegistryReadUnavailable(
                            "registry login must inherit only kdo_agent_registry_reader"
                        )
                    cursor.execute(
                        """SELECT workspace_id, enabled
                             FROM public.kdo_verification_workspace_bindings
                            WHERE database_role_name = session_user::text"""
                    )
                    bindings = cursor.fetchall()
                    if (
                        len(bindings) != 1
                        or str(bindings[0][0]) != workspace
                        or bindings[0][1] is not True
                    ):
                        raise VerificationRegistryReadUnavailable(
                            "registry login is not bound to the requested workspace"
                        )
                    yield cursor
        finally:
            connection.close()

    @staticmethod
    def _rows(cursor) -> list[dict[str, Any]]:
        columns = [item.name for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def get_workload_grant_records(
        self, *, workspace_id: str, agent_id: str, key_thumbprint: str
    ) -> dict[str, Any]:
        workspace = str(workspace_id or "").strip()
        agent = str(agent_id or "").strip()
        thumbprint = str(key_thumbprint or "").strip()
        if not workspace or not agent or not thumbprint:
            raise ValueError("workspace_id, agent_id and key_thumbprint are required")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """SELECT workspace_id, agent_id, name, purpose, agent_class, version,
                          status, declared_capabilities, metadata, identity_fingerprint
                     FROM public.agent_identities
                    WHERE workspace_id = %s AND agent_id = %s""",
                (workspace, agent),
            )
            identities = self._rows(cursor)
            cursor.execute(
                """SELECT workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                          status, valid_from, expires_at, revoked_at
                     FROM public.agent_workload_key_bindings
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s""",
                (workspace, agent, thumbprint),
            )
            keys = self._rows(cursor)
            cursor.execute(
                """SELECT workspace_id, agent_id, session_id, key_thumbprint,
                          environment, status, valid_from, expires_at, revoked_at
                     FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s
                      AND key_thumbprint = %s AND status = 'active'""",
                (workspace, agent, thumbprint),
            )
            sessions = self._rows(cursor)
            cursor.execute(
                """SELECT permission_id, workspace_id, agent_id, capability, effect,
                          scope_json, version, permission_fingerprint
                     FROM public.agent_capability_permissions
                    WHERE workspace_id = %s AND agent_id = %s
                    ORDER BY permission_id""",
                (workspace, agent),
            )
            permissions = self._rows(cursor)
            return {
                "identity": identities[0] if len(identities) == 1 else None,
                "key": keys[0] if len(keys) == 1 else None,
                "sessions": sessions,
                "permissions": permissions,
            }


__all__ = [
    "PostgresVerificationRegistryReader",
    "VerificationRegistryReadUnavailable",
]
