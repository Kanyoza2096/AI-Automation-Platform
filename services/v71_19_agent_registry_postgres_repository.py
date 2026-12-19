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


def _coerce_utc_datetime(value: Any):
    """Normalize psycopg/PostgREST timestamp values to an aware UTC datetime."""
    from datetime import datetime, timezone

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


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

    def create_engineering_worker_identity(
        self, *, identity: Any, actor_id: str, worker_id: str, reason: str,
    ) -> None:
        """Atomically register a proposed Engineering Worker identity and audit it.

        This operation intentionally creates no capability grants, workload keys,
        sessions, or execution authority. Activation is a separate governed step.
        """
        from services.v71_1_agent_identity import AgentStatus

        workspace = str(getattr(identity, "workspace_id", "") or "").strip()
        agent = str(getattr(identity, "agent_id", "") or "").strip()
        actor = str(actor_id or "").strip()
        worker = str(worker_id or "").strip()
        why = str(reason or "").strip()
        if not all((workspace, agent, actor, worker)) or len(why) < 8:
            raise ValueError("workspace, agent, actor, worker and a meaningful reason are required")
        if (
            identity.status != AgentStatus.PROPOSED
            or identity.agent_class != "engineering_worker"
            or identity.declared_capabilities
            or identity.identity_fingerprint != identity.fingerprint()
            or str(dict(identity.metadata).get("worker_id", "")).strip() != worker
        ):
            raise ValueError("Engineering Worker identity must be proposed, fingerprint-valid, and authority-free")

        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.agent_identities
                       (workspace_id, agent_id, name, purpose, agent_class, version, status,
                        declared_capabilities, metadata, identity_fingerprint, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, now())
                   ON CONFLICT (workspace_id, agent_id) DO NOTHING""",
                (workspace, agent, identity.name, identity.purpose, identity.agent_class,
                 identity.version, identity.status.value, self._json([]),
                 self._json(dict(identity.metadata)), identity.identity_fingerprint),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict(
                    "Engineering Worker identity already exists; refusing replacement"
                )
            cursor.execute(
                """INSERT INTO public.agent_workload_identity_audit
                       (workspace_id, agent_id, actor_id, event_type, reason, details)
                   VALUES (%s, %s, %s, 'engineering_worker_identity_proposed', %s, %s::jsonb)""",
                (workspace, agent, actor, why, self._json({
                    "worker_id": worker,
                    "identity_status": "proposed",
                    "declared_capabilities": [],
                    "permission_grants_created": 0,
                    "workload_keys_created": 0,
                    "workload_sessions_created": 0,
                    "execution_authority": False,
                    "publishing_authority": False,
                    "director_authority": False,
                })),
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
                      SET status = %s, identity_fingerprint = %s, updated_at = now()
                    WHERE workspace_id = %s AND agent_id = %s
                      AND identity_fingerprint = %s""",
                (identity.status.value, identity.identity_fingerprint,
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

    def get_agent_identity(self, *, workspace_id: str, agent_id: str) -> dict[str, Any] | None:
        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
        if not workspace or not agent:
            raise ValueError("workspace_id and agent_id are required")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """SELECT workspace_id, agent_id, name, purpose, agent_class, version,
                          status, declared_capabilities, metadata, identity_fingerprint
                     FROM public.agent_identities
                    WHERE workspace_id = %s AND agent_id = %s""",
                (workspace, agent),
            )
            rows = self._rows(cursor)
            return rows[0] if len(rows) == 1 else None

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
                      SET status = %s, identity_fingerprint = %s, updated_at = now()
                    WHERE workspace_id = %s AND agent_id = %s
                      AND identity_fingerprint = %s""",
                (identity.status.value, identity.identity_fingerprint,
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


    def create_director_workload_identity(
        self, *, identity: Any, permissions: list[Any], actor_id: str,
        reason: str, environment: str,
    ) -> None:
        """Atomically create the fixed Director identity, least-privilege grants and audit row."""
        from services.v71_1_agent_identity import AgentStatus
        from services.v71_2_agent_capability_permissions import PermissionEffect
        workspace = str(getattr(identity, "workspace_id", "") or "").strip()
        agent = str(getattr(identity, "agent_id", "") or "").strip()
        actor, reason, env = str(actor_id or "").strip(), str(reason or "").strip(), str(environment or "").strip()
        expected = {"director:read", "director:dispatch"}
        if not all((workspace, agent, actor, reason, env)):
            raise ValueError("workspace, agent, actor, reason and environment are required")
        if identity.status != AgentStatus.ACTIVE or identity.identity_fingerprint != identity.fingerprint():
            raise ValueError("Director identity must be active and fingerprint-valid")
        if set(identity.declared_capabilities) != expected or len(identity.declared_capabilities) != 2:
            raise ValueError("Director identity capability declaration is outside the provisioning contract")
        if not isinstance(permissions, list) or len(permissions) != 2:
            raise ValueError("exactly two Director scope grants are required")
        seen = set()
        for permission in permissions:
            if (permission.workspace_id != workspace or permission.agent_id != agent
                or permission.effect != PermissionEffect.ALLOW or permission.scope != {"environment": env}
                or permission.capability not in expected or permission.capability in seen
                or permission.permission_fingerprint != permission.fingerprint()):
                raise ValueError("Director permission grant is outside the provisioning contract")
            seen.add(permission.capability)
        if seen != expected:
            raise ValueError("Director read and dispatch grants are both required")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.agent_identities
                       (workspace_id, agent_id, name, purpose, agent_class, version, status,
                        declared_capabilities, metadata, identity_fingerprint, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, now())
                   ON CONFLICT (workspace_id, agent_id) DO NOTHING""",
                (workspace, agent, identity.name, identity.purpose, identity.agent_class,
                 identity.version, identity.status.value, self._json(list(identity.declared_capabilities)),
                 self._json(dict(identity.metadata)), identity.identity_fingerprint),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Director identity already exists; refusing replacement")
            for permission in permissions:
                cursor.execute(
                    """INSERT INTO public.agent_capability_permissions
                           (permission_id, workspace_id, agent_id, capability, effect,
                            scope_json, version, permission_fingerprint)
                       VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                       ON CONFLICT DO NOTHING""",
                    (permission.permission_id, workspace, agent, permission.capability,
                     permission.effect.value, self._json(dict(permission.scope)),
                     permission.version, permission.permission_fingerprint),
                )
                if cursor.rowcount != 1:
                    raise RegistryRecordConflict("Director permission insert conflicted; transaction rolled back")
            cursor.execute(
                """INSERT INTO public.agent_workload_identity_audit
                       (workspace_id, agent_id, actor_id, event_type, reason, details)
                   VALUES (%s, %s, %s, 'director_identity_provisioned', %s, %s::jsonb)""",
                (workspace, agent, actor, reason, self._json({
                    "environment": env, "identity_status": "active",
                    "granted_scopes": ["director:read", "director:dispatch"],
                    "swarm_scope_granted": False, "execution_authority": False,
                    "publishing_authority": False,
                })),
            )


    def grant_director_verification_authority(self, *, identity: Any, expected_fingerprint: str,
                                              permissions: Any, actor_id: str, reason: str,
                                              environment: str) -> None:
        """Atomically add only the two native-verifier scopes and audit the grant."""
        from services.v71_1_agent_identity import AgentStatus
        from services.v71_2_agent_capability_permissions import PermissionEffect

        workspace = str(identity.workspace_id).strip()
        agent = str(identity.agent_id).strip()
        actor = str(actor_id or "").strip()
        why = str(reason or "").strip()
        env = str(environment or "").strip()
        expected = str(expected_fingerprint or "").strip()
        verification_scopes = {"verification:request", "verification:read"}
        base = {"director:read", "director:dispatch"}
        previous = set(identity.declared_capabilities) - verification_scopes
        allowed_previous = {
            frozenset(base),
            frozenset(base | {"director:swarm"}),
            frozenset(base | {"director:swarm", "director:publish_handoff"}),
        }
        items = tuple(permissions or ())
        if not all((workspace, agent, actor, why, env, expected)):
            raise ValueError("workspace, agent, actor, reason, environment and fingerprint are required")
        if (
            identity.agent_class != "director"
            or identity.status != AgentStatus.ACTIVE
            or frozenset(previous) not in allowed_previous
            or set(identity.declared_capabilities) != previous | verification_scopes
            or len(identity.declared_capabilities) != len(previous | verification_scopes)
            or identity.identity_fingerprint != identity.fingerprint()
            or len(items) != 2
            or {item.capability for item in items} != verification_scopes
            or any(
                item.workspace_id != workspace
                or item.agent_id != agent
                or item.effect != PermissionEffect.ALLOW
                or dict(item.scope) != {"environment": env}
                or item.permission_fingerprint != item.fingerprint()
                for item in items
            )
        ):
            raise ValueError("Director verification grant is outside the narrow authority contract")

        with self._transaction(workspace) as cursor:
            # Lock and validate the existing permission set before extending
            # it. A malformed or partially granted Director identity must not
            # be reported as successfully upgraded.
            cursor.execute(
                """SELECT capability, effect, scope_json
                     FROM public.agent_capability_permissions
                    WHERE workspace_id = %s AND agent_id = %s
                    ORDER BY capability FOR UPDATE""",
                (workspace, agent),
            )
            existing_rows = cursor.fetchall()
            existing_grants = set()
            for capability, effect, scope in existing_rows:
                if isinstance(scope, str):
                    scope = json.loads(scope)
                existing_grants.add((
                    capability, effect, json.dumps(scope, sort_keys=True),
                ))
            expected_existing_grants = {
                (capability, "allow", json.dumps({"environment": env}, sort_keys=True))
                for capability in previous
            }
            if (
                len(existing_rows) != len(expected_existing_grants)
                or existing_grants != expected_existing_grants
            ):
                raise RegistryRecordConflict(
                    "Director existing permissions do not match the expected pre-verification grant set"
                )

            cursor.execute(
                "UPDATE public.agent_identities SET declared_capabilities = %s::jsonb, metadata = %s::jsonb, identity_fingerprint = %s, updated_at = now() WHERE workspace_id = %s AND agent_id = %s AND agent_class = 'director' AND status = 'active' AND declared_capabilities = %s::jsonb AND identity_fingerprint = %s",
                (
                    self._json(list(identity.declared_capabilities)),
                    self._json(dict(identity.metadata)),
                    identity.identity_fingerprint,
                    workspace,
                    agent,
                    self._json(sorted(previous)),
                    expected,
                ),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Director identity changed or is not at the expected pre-verification revision")

            for permission in items:
                cursor.execute(
                    "INSERT INTO public.agent_capability_permissions (permission_id, workspace_id, agent_id, capability, effect, scope_json, version, permission_fingerprint) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s) ON CONFLICT DO NOTHING",
                    (
                        permission.permission_id,
                        workspace,
                        agent,
                        permission.capability,
                        permission.effect.value,
                        self._json(dict(permission.scope)),
                        permission.version,
                        permission.permission_fingerprint,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RegistryRecordConflict("Director verification permission insert conflicted; transaction rolled back")

            cursor.execute(
                "INSERT INTO public.agent_workload_identity_audit (workspace_id, agent_id, actor_id, event_type, reason, details) VALUES (%s, %s, %s, 'director_verification_authority_granted', %s, %s::jsonb)",
                (
                    workspace,
                    agent,
                    actor,
                    why,
                    self._json({
                        "environment": env,
                        "previous_scopes": sorted(previous),
                        "granted_scopes": sorted(previous | verification_scopes),
                        "new_scopes": sorted(verification_scopes),
                        "allowed_routes": [
                            "POST /internal/verification/workspaces/{workspace_id}/missions/{mission_id}/tasks/{task_id}",
                            "GET /internal/verification/workspaces/{workspace_id}/missions/{mission_id}/tasks/{task_id}/{verification_id}",
                        ],
                        "execution_authority": False,
                        "publishing_authority": False,
                        "mission_admission_authority": False,
                    }),
                ),
            )


    def grant_director_publish_handoff_authority(self, *, identity: Any, expected_fingerprint: str,
                                               permission: Any, actor_id: str, reason: str,
                                               environment: str) -> None:
        """Atomically add only director:publish_handoff and record its dedicated audit event."""
        from services.v71_1_agent_identity import AgentStatus
        from services.v71_2_agent_capability_permissions import PermissionEffect
        workspace = str(identity.workspace_id).strip()
        agent = str(identity.agent_id).strip()
        actor, why, env = str(actor_id or "").strip(), str(reason or "").strip(), str(environment or "").strip()
        expected = str(expected_fingerprint or "").strip()
        base = {"director:read", "director:dispatch"}
        target = set(identity.declared_capabilities)
        if not all((workspace, agent, actor, why, env, expected)):
            raise ValueError("workspace, agent, actor, reason, environment and fingerprint are required")
        if (identity.agent_class != "director" or identity.status != AgentStatus.ACTIVE
            or target != base | {"director:swarm", "director:publish_handoff"}
            or identity.identity_fingerprint != identity.fingerprint()
            or permission.workspace_id != workspace or permission.agent_id != agent
            or permission.capability != "director:publish_handoff"
            or permission.effect != PermissionEffect.ALLOW
            or dict(permission.scope) != {"environment": env}
            or permission.permission_fingerprint != permission.fingerprint()):
            raise ValueError("Director publish-handoff grant is outside the bounded authority contract")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                "UPDATE public.agent_identities SET declared_capabilities = %s::jsonb, metadata = %s::jsonb, identity_fingerprint = %s, updated_at = now() WHERE workspace_id = %s AND agent_id = %s AND agent_class = 'director' AND status = 'active' AND declared_capabilities = %s::jsonb AND identity_fingerprint = %s",
                (self._json(list(identity.declared_capabilities)), self._json(dict(identity.metadata)),
                 identity.identity_fingerprint, workspace, agent, self._json(sorted(target - {"director:publish_handoff"})), expected),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Director identity changed or is not at the expected pre-handoff revision")
            cursor.execute(
                """INSERT INTO public.agent_capability_permissions
                       (permission_id, workspace_id, agent_id, capability, effect, scope_json, version, permission_fingerprint)
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (permission.permission_id, workspace, agent, permission.capability, permission.effect.value,
                 self._json(dict(permission.scope)), permission.version, permission.permission_fingerprint),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Director publish-handoff permission insert conflicted; transaction rolled back")
            cursor.execute(
                "INSERT INTO public.agent_workload_identity_audit (workspace_id, agent_id, actor_id, event_type, reason, details) VALUES (%s, %s, %s, 'director_publish_handoff_authority_granted', %s, %s::jsonb)",
                (workspace, agent, actor, why, self._json({
                    "environment": env, "previous_scopes": sorted(target - {"director:publish_handoff"}),
                    "granted_scopes": sorted(target), "new_scope": "director:publish_handoff",
                    "allowed_routes": ["POST /missions/{mission_id}/orchestration/publish/handoff"],
                    "swarm_scope_is_not_publish_authority": True,
                    "unrestricted_execution_authority": False,
                })),
            )

    def upgrade_director_swarm_authority(self, *, identity: Any, expected_fingerprint: str,
                                         permission: Any, actor_id: str, reason: str,
                                         environment: str) -> None:
        """Atomically add director:swarm to the existing Director identity and audit it."""
        from services.v71_1_agent_identity import AgentStatus
        from services.v71_2_agent_capability_permissions import PermissionEffect
        workspace = str(identity.workspace_id).strip()
        agent = str(identity.agent_id).strip()
        actor, why, env = str(actor_id or "").strip(), str(reason or "").strip(), str(environment or "").strip()
        expected = str(expected_fingerprint or "").strip()
        base = {"director:read", "director:dispatch"}
        expanded = base | {"director:swarm"}
        if not all((workspace, agent, actor, why, env, expected)):
            raise ValueError("workspace, agent, actor, reason, environment and fingerprint are required")
        if (identity.agent_class != "director" or identity.status != AgentStatus.ACTIVE
            or set(identity.declared_capabilities) != expanded
            or identity.identity_fingerprint != identity.fingerprint()
            or permission.workspace_id != workspace or permission.agent_id != agent
            or permission.capability != "director:swarm" or permission.effect != PermissionEffect.ALLOW
            or dict(permission.scope) != {"environment": env}
            or permission.permission_fingerprint != permission.fingerprint()):
            raise ValueError("Director Swarm upgrade is outside the bounded authority contract")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                "UPDATE public.agent_identities SET declared_capabilities = %s::jsonb, metadata = %s::jsonb, identity_fingerprint = %s, updated_at = now() WHERE workspace_id = %s AND agent_id = %s AND agent_class = 'director' AND status = 'active' AND declared_capabilities = %s::jsonb AND identity_fingerprint = %s",
                (self._json(list(identity.declared_capabilities)), self._json(dict(identity.metadata)),
                 identity.identity_fingerprint, workspace, agent, self._json(sorted(base)), expected),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Director identity changed or is not at the expected two-scope revision")
            cursor.execute(
                "INSERT INTO public.agent_capability_permissions (permission_id, workspace_id, agent_id, capability, effect, scope_json, version, permission_fingerprint) VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s) ON CONFLICT DO NOTHING",
                (permission.permission_id, workspace, agent, permission.capability, permission.effect.value,
                 self._json(dict(permission.scope)), permission.version, permission.permission_fingerprint),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Director Swarm permission insert conflicted; transaction rolled back")
            cursor.execute(
                "INSERT INTO public.agent_workload_identity_audit (workspace_id, agent_id, actor_id, event_type, reason, details) VALUES (%s, %s, %s, 'director_swarm_authority_granted', %s, %s::jsonb)",
                (workspace, agent, actor, why, self._json({"environment": env, "previous_scopes": sorted(base),
                 "granted_scopes": sorted(expanded), "new_scope": "director:swarm",
                 "allowed_routes": ["POST /missions/{mission_id}/orchestration/swarm/assess",
                                    "POST /missions/{mission_id}/orchestration/worker-wave",
                                    "POST /missions/{mission_id}/orchestration/advisory/finalize"],
                 "publishing_authority": False, "unrestricted_execution_authority": False})),
            )

    def activate_engineering_worker_identity(
        self, *, identity: Any, expected_fingerprint: str, permission: Any,
        key_id: str, key_thumbprint: str, public_jwk: Mapping[str, Any],
        key_expires_at: Any, session_id: str, environment: str,
        session_expires_at: Any, actor_id: str, reason: str,
    ) -> None:
        """Atomically activate one proposed worker with its sole build grant and key/session."""
        from core.director_workload_identity import public_jwk_thumbprint
        from services.v71_1_agent_identity import AgentStatus
        from services.v71_2_agent_capability_permissions import PermissionEffect

        workspace = str(getattr(identity, "workspace_id", "") or "").strip()
        agent = str(getattr(identity, "agent_id", "") or "").strip()
        actor, why = str(actor_id or "").strip(), str(reason or "").strip()
        env, kid = str(environment or "").strip(), str(key_id or "").strip()
        thumbprint, sid = str(key_thumbprint or "").strip(), str(session_id or "").strip()
        expected = str(expected_fingerprint or "").strip()
        capability = "engineering:execute_build"
        if not all((workspace, agent, actor, why, env, kid, thumbprint, sid, expected)):
            raise ValueError("workspace, agent, actor, reason, environment, key, session and fingerprint are required")
        if (
            identity.status != AgentStatus.ACTIVE
            or identity.agent_class != "engineering_worker"
            or tuple(identity.declared_capabilities) != (capability,)
            or identity.identity_fingerprint != identity.fingerprint()
            or permission.workspace_id != workspace
            or permission.agent_id != agent
            or permission.capability != capability
            or permission.effect != PermissionEffect.ALLOW
            or dict(permission.scope) != {"environment": env}
            or permission.permission_fingerprint != permission.fingerprint()
            or public_jwk_thumbprint(public_jwk) != thumbprint
        ):
            raise ValueError("Engineering Worker activation is outside the least-privilege contract")

        with self._transaction(workspace) as cursor:
            cursor.execute(
                """UPDATE public.agent_identities
                      SET status = 'active', declared_capabilities = %s::jsonb,
                          identity_fingerprint = %s, updated_at = now()
                    WHERE workspace_id = %s AND agent_id = %s
                      AND status = 'proposed' AND identity_fingerprint = %s
                      AND agent_class = 'engineering_worker'
                      AND declared_capabilities = '[]'::jsonb""",
                (self._json([capability]), identity.identity_fingerprint,
                 workspace, agent, expected),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Engineering Worker identity is not the expected proposed revision")
            cursor.execute(
                """INSERT INTO public.agent_capability_permissions
                       (permission_id, workspace_id, agent_id, capability, effect,
                        scope_json, version, permission_fingerprint)
                   VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (permission.permission_id, workspace, agent, permission.capability,
                 permission.effect.value, self._json(dict(permission.scope)),
                 permission.version, permission.permission_fingerprint),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Engineering Worker grant conflicted; activation rolled back")
            cursor.execute(
                """INSERT INTO public.agent_workload_key_bindings
                       (workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                        expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (workspace, agent, kid, thumbprint, self._json(dict(public_jwk)),
                 key_expires_at, actor, why),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Engineering Worker key conflicts; activation rolled back")
            cursor.execute(
                """INSERT INTO public.agent_workload_sessions
                       (workspace_id, agent_id, session_id, key_thumbprint, environment,
                        expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (workspace, agent, sid, thumbprint, env, session_expires_at, actor, why),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Engineering Worker session conflicts; activation rolled back")
            cursor.execute(
                """INSERT INTO public.agent_workload_identity_audit
                       (workspace_id, agent_id, actor_id, event_type, reason, details)
                   VALUES (%s, %s, %s, 'engineering_worker_identity_activated', %s, %s::jsonb)""",
                (workspace, agent, actor, why, self._json({
                    "identity_status": "active",
                    "worker_id": dict(identity.metadata).get("worker_id"),
                    "granted_capabilities": [capability],
                    "environment": env,
                    "key_id": kid,
                    "session_id": sid,
                    "execution_authority": "engineering_build_only_after_admission",
                    "publishing_authority": False,
                    "director_authority": False,
                })),
            )

    def register_workload_key(
        self, *, workspace_id: str, agent_id: str, key_id: str,
        key_thumbprint: str, public_jwk: Mapping[str, Any],
        expires_at: Any, created_by: str, creation_reason: str,
    ) -> None:
        """Register public-key material only; private keys are never accepted or stored."""
        from core.director_workload_identity import public_jwk_thumbprint
        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
        kid, thumbprint = str(key_id or "").strip(), str(key_thumbprint or "").strip()
        actor, reason = str(created_by or "").strip(), str(creation_reason or "").strip()
        if not all((workspace, agent, kid, thumbprint, actor, reason)):
            raise ValueError("workspace, agent, key, actor and reason are required")
        if public_jwk_thumbprint(public_jwk) != thumbprint:
            raise ValueError("public JWK thumbprint mismatch")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.agent_workload_key_bindings
                       (workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                        expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (workspace, agent, kid, thumbprint, self._json(dict(public_jwk)),
                 expires_at, actor, reason),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("workload key already exists or conflicts with a registered key")

    def revoke_workload_key(self, *, workspace_id: str, key_thumbprint: str,
                            revoked_by: str, reason: str) -> None:
        workspace = str(workspace_id or "").strip()
        actor, reason = str(revoked_by or "").strip(), str(reason or "").strip()
        if not actor or not reason:
            raise ValueError("revoked_by and reason are required")
        with self._transaction(workspace) as cursor:
            cursor.execute("SELECT set_config('app.actor_id', %s, true), set_config('app.revocation_reason', %s, true)", (actor, reason))
            cursor.execute(
                """UPDATE public.agent_workload_key_bindings
                      SET revoked_at = now()
                    WHERE workspace_id = %s AND key_thumbprint = %s AND status = 'active'""",
                (workspace, str(key_thumbprint)),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("active workload key not found; refusing ambiguous revocation")
            # Revoke every session bound to this key in the same transaction.
            # The key row is now revoked; the workspace-unique thumbprint keeps
            # the subquery unambiguous without trusting a caller-supplied agent id.
            cursor.execute(
                """UPDATE public.agent_workload_sessions AS s
                      SET revoked_at = now()
                    WHERE s.workspace_id = %s AND s.status = 'active'
                      AND EXISTS (
                          SELECT 1
                            FROM public.agent_workload_key_bindings AS k
                           WHERE k.workspace_id = s.workspace_id
                             AND k.agent_id = s.agent_id
                             AND k.key_thumbprint = s.key_thumbprint
                             AND k.workspace_id = %s
                             AND k.key_thumbprint = %s
                             AND k.status = 'revoked'
                      )""",
                (workspace, workspace, str(key_thumbprint)),
            )

    def register_workload_binding(
        self, *, workspace_id: str, agent_id: str, key_id: str,
        key_thumbprint: str, public_jwk: Mapping[str, Any],
        key_expires_at: Any, session_id: str, environment: str,
        session_expires_at: Any, created_by: str, creation_reason: str,
    ) -> None:
        """Atomically enroll one public key and its first bounded session."""
        from core.director_workload_identity import public_jwk_thumbprint
        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
        kid, thumbprint = str(key_id or "").strip(), str(key_thumbprint or "").strip()
        sid, env = str(session_id or "").strip(), str(environment or "").strip()
        actor, reason = str(created_by or "").strip(), str(creation_reason or "").strip()
        if not all((workspace, agent, kid, thumbprint, sid, env, actor, reason)):
            raise ValueError("workspace, agent, key, session, environment, actor and reason are required")
        if public_jwk_thumbprint(public_jwk) != thumbprint:
            raise ValueError("public JWK thumbprint mismatch")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.agent_workload_key_bindings
                       (workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                        expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (workspace, agent, kid, thumbprint, self._json(dict(public_jwk)),
                 key_expires_at, actor, reason),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("workload key already exists or conflicts with a registered key")
            cursor.execute(
                """INSERT INTO public.agent_workload_sessions
                       (workspace_id, agent_id, session_id, key_thumbprint, environment,
                        expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (workspace, agent, sid, thumbprint, env, session_expires_at, actor, reason),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("workload session conflicts; entire enrollment rolled back")

    def renew_workload_session(
        self, *, workspace_id: str, agent_id: str, key_thumbprint: str,
        public_jwk: Mapping[str, Any], environment: str, session_id: str,
        session_ttl_seconds: int, created_by: str, creation_reason: str,
    ) -> dict[str, Any]:
        """Renew a session only for an existing, active, unexpired public key."""
        from datetime import datetime, timedelta, timezone
        from core.director_workload_identity import public_jwk_thumbprint

        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
        thumbprint, env = str(key_thumbprint or "").strip(), str(environment or "").strip()
        sid = str(session_id or "").strip()
        actor, reason = str(created_by or "").strip(), str(creation_reason or "").strip()
        ttl = int(session_ttl_seconds)
        if not all((workspace, agent, thumbprint, env, sid, actor, reason)):
            raise ValueError("workspace, agent, key, environment, session, actor and reason are required")
        if ttl < 60 or ttl > 43200:
            raise ValueError("session TTL must be between 60 and 43200 seconds")
        if public_jwk_thumbprint(public_jwk) != thumbprint:
            raise ValueError("public JWK thumbprint mismatch")

        with self._transaction(workspace) as cursor:
            # Serialize against identity status/fingerprint changes as well as
            # key revocation. Both rows remain locked through session creation.
            cursor.execute(
                """SELECT workspace_id, agent_id, name, purpose, agent_class, version,
                          status, declared_capabilities, metadata, identity_fingerprint
                     FROM public.agent_identities
                    WHERE workspace_id = %s AND agent_id = %s
                    FOR UPDATE""",
                (workspace, agent),
            )
            identity_row = cursor.fetchone()
            if identity_row is None:
                raise RegistryRecordConflict("active Director identity is missing")
            from services.v71_1_agent_identity import AgentIdentity, AgentStatus
            (identity_workspace, identity_agent, identity_name, identity_purpose,
             identity_class, identity_version, identity_status, declared, metadata,
             identity_fingerprint) = identity_row
            if isinstance(declared, str):
                declared = json.loads(declared)
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            identity = AgentIdentity(
                agent_id=str(identity_agent),
                workspace_id=str(identity_workspace),
                name=str(identity_name),
                purpose=str(identity_purpose),
                agent_class=str(identity_class),
                version=str(identity_version),
                status=AgentStatus(str(identity_status)),
                declared_capabilities=tuple(declared or ()),
                metadata=metadata or {},
                identity_fingerprint=str(identity_fingerprint),
            )
            if (
                identity.workspace_id != workspace
                or identity.agent_id != agent
                or identity.status != AgentStatus.ACTIVE
                or identity.identity_fingerprint != identity.fingerprint()
                or set(identity.declared_capabilities) not in (
                    {"director:read", "director:dispatch"},
                    {"director:read", "director:dispatch", "director:swarm"},
                    {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"},
                    {"director:read", "director:dispatch", "verification:request", "verification:read"},
                    {"director:read", "director:dispatch", "director:swarm", "verification:request", "verification:read"},
                    {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff", "verification:request", "verification:read"},
                )
                or len(identity.declared_capabilities) not in (2, 3, 4, 5, 6)
            ):
                raise RegistryRecordConflict("Director identity is inactive or outside the least-privilege contract")

            # Lock the key row so concurrent renewal requests serialize on the
            # same registered key, including the active-session check below.
            cursor.execute(
                """SELECT key_id, key_thumbprint, public_jwk, status, expires_at, revoked_at
                     FROM public.agent_workload_key_bindings
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            keys = cursor.fetchall()
            if len(keys) != 1:
                raise RegistryRecordConflict("registered workload key is missing or ambiguous")
            key_id, stored_thumbprint, stored_jwk, key_status, key_expiry, key_revoked_at = keys[0]
            if isinstance(stored_jwk, str):
                stored_jwk = json.loads(stored_jwk)
            now = datetime.now(timezone.utc)
            if (
                key_status != "active" or key_revoked_at is not None
                or (key_expiry is not None and key_expiry <= now)
                or stored_thumbprint != thumbprint
                or public_jwk_thumbprint(stored_jwk) != thumbprint
                or dict(stored_jwk) != dict(public_jwk)
            ):
                raise RegistryRecordConflict("registered workload key is revoked, expired or mismatched")

            # Promote this exact existing browser key to non-expiring. The
            # database trigger permits only finite -> NULL with transaction-
            # local actor/reason; audit and session creation share this tx.
            if key_expiry is not None:
                promotion_reason = "Promote existing Director browser key to non-expiring until explicit revocation"
                cursor.execute(
                    "SELECT set_config('app.actor_id', %s, true), set_config('app.key_lifetime_extension_reason', %s, true)",
                    (actor, promotion_reason),
                )
                cursor.execute(
                    """UPDATE public.agent_workload_key_bindings
                          SET expires_at = NULL
                        WHERE workspace_id = %s AND agent_id = %s
                          AND key_thumbprint = %s AND status = 'active'
                          AND revoked_at IS NULL AND expires_at = %s""",
                    (workspace, agent, thumbprint, key_expiry),
                )
                if cursor.rowcount != 1:
                    raise RegistryRecordConflict("existing workload key could not be safely promoted")
                cursor.execute(
                    """INSERT INTO public.agent_workload_identity_audit
                           (workspace_id, agent_id, actor_id, event_type, reason, details)
                       VALUES (%s, %s, %s, 'director_workload_key_made_non_expiring', %s, %s::jsonb)""",
                    (workspace, agent, actor, promotion_reason, self._json({
                        "key_id": key_id, "key_thumbprint": thumbprint,
                        "previous_expires_at": key_expiry.isoformat(),
                        "expires_at": None, "authority_added": False,
                    })),
                )
                key_expiry = None

            # The identity's grants are deliberately checked again here rather
            # than creating a session that cannot be used by the token resolver.
            cursor.execute(
                """SELECT capability, effect, scope_json
                     FROM public.agent_capability_permissions
                    WHERE workspace_id = %s AND agent_id = %s
                    ORDER BY capability""",
                (workspace, agent),
            )
            grants = cursor.fetchall()
            normalized = []
            for capability, effect, scope in grants:
                if isinstance(scope, str):
                    scope = json.loads(scope)
                normalized.append((capability, effect, scope))
            expected = {
                (capability, "allow", json.dumps({"environment": env}, sort_keys=True))
                for capability in identity.declared_capabilities
            }
            actual = {
                (capability, effect, json.dumps(scope, sort_keys=True))
                for capability, effect, scope in normalized
            }
            if len(normalized) != len(expected) or actual != expected:
                raise RegistryRecordConflict("Director workload permissions do not match the least-privilege contract")

            # Retire expired rows before inserting: the partial unique index
            # is status-based, so an expired row still marked active blocks the
            # replacement until its one-way audited revocation is committed.
            cursor.execute(
                """SELECT session_id
                     FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s
                      AND key_thumbprint = %s AND status = 'active'
                      AND revoked_at IS NULL AND expires_at <= now()
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            expired_sessions = cursor.fetchall()
            for (expired_session_id,) in expired_sessions:
                expiry_reason = "Expired workload session retired during owner-authorized renewal"
                cursor.execute(
                    "SELECT set_config('app.actor_id', %s, true), set_config('app.revocation_reason', %s, true)",
                    (actor, expiry_reason),
                )
                cursor.execute(
                    """UPDATE public.agent_workload_sessions
                          SET revoked_at = now()
                        WHERE workspace_id = %s AND agent_id = %s
                          AND session_id = %s AND status = 'active'
                          AND revoked_at IS NULL AND expires_at <= now()""",
                    (workspace, agent, expired_session_id),
                )
                if cursor.rowcount != 1:
                    raise RegistryRecordConflict("expired workload session could not be safely retired")
                cursor.execute(
                    """INSERT INTO public.agent_workload_identity_audit
                           (workspace_id, agent_id, actor_id, event_type, reason, details)
                       VALUES (%s, %s, %s, 'director_workload_session_expired_on_renewal', %s, %s::jsonb)""",
                    (workspace, agent, actor, expiry_reason, self._json({
                        "key_id": key_id, "key_thumbprint": thumbprint,
                        "session_id": expired_session_id,
                        "replacement_session_id": sid, "authority_added": False,
                    })),
                )

            cursor.execute(
                """SELECT session_id, expires_at, environment
                     FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s
                      AND key_thumbprint = %s AND status = 'active'
                      AND revoked_at IS NULL AND expires_at > now()
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            live_session = cursor.fetchone()
            if live_session is not None:
                # Preserve a live session, but commit any key promotion made
                # above. Never create a duplicate active session.
                live_session_id, live_expires_at, live_environment = live_session
                return {
                    "session_id": live_session_id,
                    "key_id": key_id,
                    "expires_at": live_expires_at,
                    "environment": live_environment,
                }

            expires_at = datetime.now(timezone.utc) + timedelta(seconds=ttl)
            cursor.execute(
                """INSERT INTO public.agent_workload_sessions
                       (workspace_id, agent_id, session_id, key_thumbprint, environment,
                        expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (workspace, agent, sid, thumbprint, env, expires_at, actor, reason),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("workload session creation conflicted")
            cursor.execute(
                """INSERT INTO public.agent_workload_identity_audit
                       (workspace_id, agent_id, actor_id, event_type, reason, details)
                   VALUES (%s, %s, %s, 'director_workload_session_renewed', %s, %s::jsonb)""",
                (workspace, agent, actor, reason, self._json({
                    "key_id": key_id, "key_thumbprint": thumbprint,
                    "session_id": sid, "environment": env,
                    "expires_at": expires_at.isoformat(),
                    "session_ttl_seconds_requested": ttl,
                    "authority_added": False,
                })),
            )
            return {
                "session_id": sid,
                "key_id": key_id,
                "expires_at": expires_at,
                "environment": env,
            }

    def renew_director_workload_session(
        self, *, workspace_id: str, agent_id: str, key_thumbprint: str,
        public_jwk: Mapping[str, Any], environment: str, session_id: str,
        session_ttl_seconds: int = 28800,
    ) -> dict[str, Any]:
        """Renew only the bounded Director session after registered-key proof.

        The caller has already proven possession of the exact registered
        Director Ed25519 key. This method revalidates the active identity,
        non-expiring key, exact least-privilege grants and tenant binding in one
        workspace-scoped transaction. It never promotes a key, expands a scope,
        or records a human actor.
        """
        from datetime import datetime, timedelta, timezone
        from core.director_workload_identity import public_jwk_thumbprint
        from services.v71_1_agent_identity import AgentIdentity, AgentStatus

        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
        thumbprint, env = str(key_thumbprint or "").strip(), str(environment or "").strip()
        sid = str(session_id or "").strip()
        ttl = int(session_ttl_seconds)
        if not all((workspace, agent, thumbprint, env, sid)):
            raise ValueError(
                "Director self-renewal workspace, agent, key, environment and session are required"
            )
        if ttl < 60 or ttl > 43200:
            raise ValueError("Director self-renewal session TTL must be between 60 and 43200 seconds")
        if public_jwk_thumbprint(public_jwk) != thumbprint:
            raise ValueError("Director self-renewal public JWK thumbprint mismatch")

        actor = "machine:" + agent
        creation_reason = "Director workload self-renewal after registered-key possession proof"
        required_capabilities = None  # Set from the fingerprint-verified identity below.

        with self._transaction(workspace) as cursor:
            cursor.execute(
                """SELECT workspace_id, agent_id, name, purpose, agent_class, version,
                          status, declared_capabilities, metadata, identity_fingerprint
                     FROM public.agent_identities
                    WHERE workspace_id = %s AND agent_id = %s FOR UPDATE""",
                (workspace, agent),
            )
            row = cursor.fetchone()
            if row is None:
                raise RegistryRecordConflict("active Director identity is missing")
            (identity_workspace, identity_agent, name, purpose, agent_class, version,
             status, declared, metadata, fingerprint) = row
            if isinstance(declared, str):
                declared = json.loads(declared)
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            identity = AgentIdentity(
                agent_id=str(identity_agent), workspace_id=str(identity_workspace),
                name=str(name), purpose=str(purpose), agent_class=str(agent_class),
                version=str(version), status=AgentStatus(str(status)),
                declared_capabilities=tuple(declared or ()), metadata=metadata or {},
                identity_fingerprint=str(fingerprint),
            )
            if (
                identity.workspace_id != workspace
                or identity.agent_id != agent
                or identity.status != AgentStatus.ACTIVE
                or identity.agent_class != "director"
                or identity.identity_fingerprint != identity.fingerprint()
                or set(identity.declared_capabilities) not in (
                    {"director:read", "director:dispatch", "director:swarm"},
                    {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff"},
                    {"director:read", "director:dispatch", "verification:request", "verification:read"},
                    {"director:read", "director:dispatch", "director:swarm", "verification:request", "verification:read"},
                    {"director:read", "director:dispatch", "director:swarm", "director:publish_handoff", "verification:request", "verification:read"},
                )
                or len(identity.declared_capabilities) not in (3, 4, 5, 6)
            ):
                raise RegistryRecordConflict(
                    "Director identity is inactive or outside the swarm workload contract"
                )

            cursor.execute(
                """SELECT key_id, key_thumbprint, public_jwk, status, valid_from,
                          expires_at, revoked_at
                     FROM public.agent_workload_key_bindings
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            keys = cursor.fetchall()
            if len(keys) != 1:
                raise RegistryRecordConflict("registered Director workload key is missing or ambiguous")
            (key_id, stored_thumbprint, stored_jwk, key_status, key_valid_from,
             key_expiry, key_revoked) = keys[0]
            if isinstance(stored_jwk, str):
                stored_jwk = json.loads(stored_jwk)
            key_valid_from = _coerce_utc_datetime(key_valid_from)
            now = datetime.now(timezone.utc)
            if (
                key_status != "active" or key_revoked is not None
                or key_valid_from is None
                or key_valid_from > now
                or key_expiry is not None
                or stored_thumbprint != thumbprint
                or public_jwk_thumbprint(stored_jwk) != thumbprint
                or dict(stored_jwk) != dict(public_jwk)
            ):
                raise RegistryRecordConflict(
                    "registered Director key is not yet valid, revoked, expiring or mismatched"
                )

            # Share-lock the exact grant rows so a concurrent revocation or
            # change cannot commit between revalidation and session rotation.
            cursor.execute(
                """SELECT capability, effect, scope_json
                     FROM public.agent_capability_permissions
                    WHERE workspace_id = %s AND agent_id = %s
                    ORDER BY capability FOR SHARE""",
                (workspace, agent),
            )
            required_capabilities = set(identity.declared_capabilities)
            grants = cursor.fetchall()
            normalized = []
            for capability, effect, scope in grants:
                if isinstance(scope, str):
                    scope = json.loads(scope)
                normalized.append((capability, effect, scope))
            expected = {
                (capability, "allow", json.dumps({"environment": env}, sort_keys=True))
                for capability in required_capabilities
            }
            actual = {
                (capability, effect, json.dumps(scope, sort_keys=True))
                for capability, effect, scope in normalized
            }
            if len(normalized) != len(expected) or actual != expected:
                raise RegistryRecordConflict(
                    "Director workload permissions do not match the exact swarm contract"
                )

            # Concurrent renewals serialize on the locked identity/key rows.
            # If another renewal already committed a live session, reuse it
            # instead of creating a duplicate active session.
            cursor.execute(
                """SELECT session_id, expires_at, environment
                     FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s
                      AND status = 'active' AND revoked_at IS NULL AND expires_at > now()
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            live = cursor.fetchall()
            if live:
                if len(live) != 1 or live[0][2] != env:
                    raise RegistryRecordConflict(
                        "active Director session is ambiguous or environment-mismatched"
                    )
                live_session_id = str(live[0][0])
                live_expiry = _coerce_utc_datetime(live[0][1])
                if not live_session_id or live_expiry is None:
                    raise RegistryRecordConflict(
                        "active Director session has an invalid expiry or identifier"
                    )
                target_expiry = now + timedelta(seconds=ttl)
                # Reuse a session that is already at least as long as this
                # renewal would make it. This keeps concurrent renewals from
                # extending the same row repeatedly while preserving the
                # session id bound into issued tokens.
                reuse_grace = timedelta(seconds=min(300, max(1, ttl // 4)))
                if live_expiry >= target_expiry - reuse_grace:
                    return {
                        "session_id": live_session_id, "key_id": key_id,
                        "expires_at": live_expiry, "environment": env,
                        "key_expires_at": None, "reused": True, "granted_scopes": sorted(required_capabilities),
                    }

                extension_reason = (
                    "Director workload session expiry extended after registered-key proof"
                )
                cursor.execute(
                    "SELECT set_config('app.actor_id', %s, true), "
                    "set_config('app.session_renewal_reason', %s, true)",
                    (actor, extension_reason),
                )
                cursor.execute(
                    """UPDATE public.agent_workload_sessions SET expires_at = %s
                        WHERE workspace_id = %s AND agent_id = %s AND session_id = %s
                          AND key_thumbprint = %s AND environment = %s
                          AND status = 'active' AND revoked_at IS NULL AND expires_at > now()""",
                    (target_expiry, workspace, agent, live_session_id, thumbprint, env),
                )
                if cursor.rowcount != 1:
                    raise RegistryRecordConflict(
                        "active Director session expiry could not be extended"
                    )
                cursor.execute(
                    """INSERT INTO public.agent_workload_identity_audit
                       (workspace_id, agent_id, actor_id, event_type, reason, details)
                       VALUES (%s, %s, %s, 'director_workload_session_renewed', %s, %s::jsonb)""",
                    (workspace, agent, actor, extension_reason,
                     self._json({"session_id": live_session_id, "key_id": key_id,
                                 "key_thumbprint": thumbprint, "environment": env,
                                 "previous_expires_at": live_expiry.isoformat(),
                                 "expires_at": target_expiry.isoformat(),
                                 "session_ttl_seconds": ttl,
                                 "granted_scopes": sorted(required_capabilities),
                                 "renewal_source": "director_workload_self_renewal",
                                 "actor_type": "workload",
                                 "authority_added": False,
                                 "key_expiry_unchanged": True,
                                 "session_rotated": False,
                                 "session_id_preserved": True})),
                )
                return {
                    "session_id": live_session_id, "key_id": key_id,
                    "expires_at": target_expiry, "environment": env,
                    "key_expires_at": None, "reused": False, "granted_scopes": sorted(required_capabilities),
                }

            cursor.execute(
                """SELECT session_id FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s
                      AND status = 'active' AND revoked_at IS NULL AND expires_at <= now()
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            expired = [r[0] for r in cursor.fetchall()]
            if expired:
                retirement_reason = "Expired Director workload session retired after registered-key proof"
                cursor.execute(
                    "SELECT set_config('app.actor_id', %s, true), set_config('app.revocation_reason', %s, true)",
                    (actor, retirement_reason),
                )
                for old_sid in expired:
                    cursor.execute(
                        """UPDATE public.agent_workload_sessions SET revoked_at = now()
                            WHERE workspace_id = %s AND agent_id = %s AND session_id = %s
                              AND status = 'active' AND revoked_at IS NULL AND expires_at <= now()""",
                        (workspace, agent, old_sid),
                    )
                    if cursor.rowcount != 1:
                        raise RegistryRecordConflict("expired Director session could not be retired")
                    cursor.execute(
                        """INSERT INTO public.agent_workload_identity_audit
                           (workspace_id, agent_id, actor_id, event_type, reason, details)
                           VALUES (%s, %s, %s, 'director_workload_session_expired_on_renewal', %s, %s::jsonb)""",
                        (workspace, agent, actor, retirement_reason,
                         self._json({"session_id": old_sid, "key_id": key_id,
                                     "key_thumbprint": thumbprint,
                                     "replacement_session_id": sid,
                                     "renewal_source": "director_workload_self_renewal",
                                     "authority_added": False})),
                    )

            expires_at = now + timedelta(seconds=ttl)
            cursor.execute(
                """INSERT INTO public.agent_workload_sessions
                   (workspace_id, agent_id, session_id, key_thumbprint, environment,
                    expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (workspace, agent, sid, thumbprint, env, expires_at, actor, creation_reason),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Director session creation conflicted")
            cursor.execute(
                """INSERT INTO public.agent_workload_identity_audit
                   (workspace_id, agent_id, actor_id, event_type, reason, details)
                   VALUES (%s, %s, %s, 'director_workload_session_renewed', %s, %s::jsonb)""",
                (workspace, agent, actor, creation_reason,
                 self._json({"session_id": sid, "key_id": key_id,
                             "key_thumbprint": thumbprint, "environment": env,
                             "expires_at": expires_at.isoformat(),
                             "session_ttl_seconds": ttl,
                             "granted_scopes": sorted(required_capabilities),
                             "renewal_source": "director_workload_self_renewal",
                             "actor_type": "workload",
                             "authority_added": False,
                             "key_expiry_unchanged": True})),
            )
            return {
                "session_id": sid, "key_id": key_id, "expires_at": expires_at,
                "environment": env, "key_expires_at": None, "reused": False, "granted_scopes": sorted(required_capabilities),
            }

    def create_workload_session(
        self, *, workspace_id: str, agent_id: str, session_id: str,
        key_thumbprint: str, environment: str, expires_at: Any,
        created_by: str, creation_reason: str,
    ) -> None:
        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
        sid, thumbprint = str(session_id or "").strip(), str(key_thumbprint or "").strip()
        env, actor, reason = str(environment or "").strip(), str(created_by or "").strip(), str(creation_reason or "").strip()
        if not all((workspace, agent, sid, thumbprint, env, actor, reason)):
            raise ValueError("workspace, agent, session, key, environment, actor and reason are required")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                """INSERT INTO public.agent_workload_sessions
                       (workspace_id, agent_id, session_id, key_thumbprint, environment,
                        expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                (workspace, agent, sid, thumbprint, env, expires_at, actor, reason),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("workload session already exists or conflicts with a registered session")

    def revoke_workload_session(self, *, workspace_id: str, agent_id: str, session_id: str,
                                revoked_by: str, reason: str) -> None:
        workspace = str(workspace_id or "").strip()
        actor, reason = str(revoked_by or "").strip(), str(reason or "").strip()
        if not actor or not reason:
            raise ValueError("revoked_by and reason are required")
        with self._transaction(workspace) as cursor:
            cursor.execute("SELECT set_config('app.actor_id', %s, true), set_config('app.revocation_reason', %s, true)", (actor, reason))
            cursor.execute(
                """UPDATE public.agent_workload_sessions
                      SET revoked_at = now()
                    WHERE workspace_id = %s AND agent_id = %s
                      AND session_id = %s AND status = 'active'""",
                (workspace, str(agent_id), str(session_id)),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("active workload session not found; refusing ambiguous revocation")

    def revoke_workload_session_by_id(
        self, *, workspace_id: str, session_id: str, revoked_by: str, reason: str
    ) -> None:
        """Revoke one workspace-unique session with actor attribution atomically."""
        workspace = str(workspace_id or "").strip()
        sid = str(session_id or "").strip()
        actor, reason = str(revoked_by or "").strip(), str(reason or "").strip()
        if not all((workspace, sid, actor, reason)):
            raise ValueError("workspace_id, session_id, revoked_by and reason are required")
        with self._transaction(workspace) as cursor:
            cursor.execute(
                "SELECT set_config('app.actor_id', %s, true), set_config('app.revocation_reason', %s, true)",
                (actor, reason),
            )
            cursor.execute(
                """UPDATE public.agent_workload_sessions
                      SET revoked_at = now()
                    WHERE workspace_id = %s AND session_id = %s AND status = 'active'""",
                (workspace, sid),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("active workload session not found; refusing ambiguous revocation")

    @staticmethod
    def _rows(cursor) -> list[dict[str, Any]]:
        columns = [item.name for item in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]


    def renew_engineering_worker_session(
        self, *, workspace_id: str, agent_id: str, worker_id: str,
        key_thumbprint: str, public_jwk: Mapping[str, Any], environment: str,
        session_id: str, session_ttl_seconds: int = 28800,
    ) -> dict[str, Any]:
        """Rotate only the bounded session for a key-proven Engineering Worker."""
        from datetime import datetime, timedelta, timezone
        from core.director_workload_identity import public_jwk_thumbprint
        from services.v71_1_agent_identity import AgentIdentity, AgentStatus

        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
        worker, env = str(worker_id or "").strip(), str(environment or "").strip()
        thumbprint, sid = str(key_thumbprint or "").strip(), str(session_id or "").strip()
        ttl = int(session_ttl_seconds)
        if not all((workspace, agent, worker, env, thumbprint, sid)):
            raise ValueError("Engineering Worker renewal identity, key, environment and session are required")
        if ttl < 60 or ttl > 43200 or public_jwk_thumbprint(public_jwk) != thumbprint:
            raise ValueError("Engineering Worker renewal TTL or key proof is invalid")

        with self._transaction(workspace) as cursor:
            cursor.execute(
                """SELECT workspace_id, agent_id, name, purpose, agent_class, version,
                          status, declared_capabilities, metadata, identity_fingerprint
                     FROM public.agent_identities
                    WHERE workspace_id = %s AND agent_id = %s FOR UPDATE""",
                (workspace, agent),
            )
            row = cursor.fetchone()
            if row is None:
                raise RegistryRecordConflict("Engineering Worker identity is missing")
            (identity_workspace, identity_agent, name, purpose, agent_class, version,
             status, declared, metadata, fingerprint) = row
            if isinstance(declared, str):
                declared = json.loads(declared)
            if isinstance(metadata, str):
                metadata = json.loads(metadata)
            identity = AgentIdentity(
                agent_id=str(identity_agent), workspace_id=str(identity_workspace),
                name=str(name), purpose=str(purpose), agent_class=str(agent_class),
                version=str(version), status=AgentStatus(str(status)),
                declared_capabilities=tuple(declared or ()), metadata=metadata or {},
                identity_fingerprint=str(fingerprint),
            )
            if (
                identity.status != AgentStatus.ACTIVE
                or identity.agent_class != "engineering_worker"
                or identity.identity_fingerprint != identity.fingerprint()
                or tuple(identity.declared_capabilities) != ("engineering:execute_build",)
                or str((metadata or {}).get("worker_id", "")) != worker
            ):
                raise RegistryRecordConflict("Engineering Worker identity is inactive or outside its build-only contract")

            cursor.execute(
                """SELECT key_id, key_thumbprint, public_jwk, status, expires_at, revoked_at
                     FROM public.agent_workload_key_bindings
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            keys = cursor.fetchall()
            if len(keys) != 1:
                raise RegistryRecordConflict("registered Engineering Worker key is missing or ambiguous")
            key_id, stored_thumbprint, stored_jwk, key_status, key_expiry, key_revoked = keys[0]
            if isinstance(stored_jwk, str):
                stored_jwk = json.loads(stored_jwk)
            now = datetime.now(timezone.utc)
            if (
                key_status != "active" or key_revoked is not None
                or (key_expiry is not None and key_expiry <= now)
                or stored_thumbprint != thumbprint
                or public_jwk_thumbprint(stored_jwk) != thumbprint
                or dict(stored_jwk) != dict(public_jwk)
            ):
                raise RegistryRecordConflict("registered Engineering Worker key is revoked, expired or mismatched")

            cursor.execute(
                """SELECT capability, effect, scope_json
                     FROM public.agent_capability_permissions
                    WHERE workspace_id = %s AND agent_id = %s ORDER BY permission_id""",
                (workspace, agent),
            )
            grants = cursor.fetchall()
            normalized = []
            for capability, effect, scope in grants:
                if isinstance(scope, str):
                    scope = json.loads(scope)
                normalized.append((capability, effect, scope))
            if normalized != [("engineering:execute_build", "allow", {"environment": env})]:
                raise RegistryRecordConflict("Engineering Worker grants do not match the single build-only permission")

            cursor.execute(
                """SELECT session_id, expires_at, environment
                     FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s
                      AND status = 'active' AND revoked_at IS NULL AND expires_at > now()
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            live = cursor.fetchall()
            if live:
                if len(live) != 1 or live[0][2] != env:
                    raise RegistryRecordConflict("active Engineering Worker session is ambiguous or environment-mismatched")
                return {"session_id": live[0][0], "key_id": key_id,
                        "expires_at": live[0][1], "environment": env,
                        "key_expires_at": key_expiry, "reused": True}

            cursor.execute(
                """SELECT session_id FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s
                      AND status = 'active' AND revoked_at IS NULL AND expires_at <= now()
                    FOR UPDATE""",
                (workspace, agent, thumbprint),
            )
            expired = [r[0] for r in cursor.fetchall()]
            if expired:
                reason = "Expired Engineering Worker session retired after registered-key proof"
                cursor.execute(
                    "SELECT set_config('app.actor_id', %s, true), set_config('app.revocation_reason', %s, true)",
                    ("machine:" + agent, reason),
                )
                for old_sid in expired:
                    cursor.execute(
                        """UPDATE public.agent_workload_sessions SET revoked_at = now()
                            WHERE workspace_id = %s AND agent_id = %s AND session_id = %s
                              AND status = 'active' AND revoked_at IS NULL AND expires_at <= now()""",
                        (workspace, agent, old_sid),
                    )
                    if cursor.rowcount != 1:
                        raise RegistryRecordConflict("expired Engineering Worker session could not be retired")
                    cursor.execute(
                        """INSERT INTO public.agent_workload_identity_audit
                           (workspace_id, agent_id, actor_id, event_type, reason, details)
                           VALUES (%s, %s, %s, 'engineering_worker_workload_session_expired', %s, %s::jsonb)""",
                        (workspace, agent, "machine:" + agent, reason,
                         self._json({"session_id": old_sid, "key_id": key_id,
                                     "key_thumbprint": thumbprint, "authority_added": False})),
                    )

            expires_at = now + timedelta(seconds=ttl)
            cursor.execute(
                """INSERT INTO public.agent_workload_sessions
                   (workspace_id, agent_id, session_id, key_thumbprint, environment,
                    expires_at, created_by, creation_reason)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING""",
                (workspace, agent, sid, thumbprint, env, expires_at,
                 "machine:" + agent, "Registered-key proof-of-possession session renewal"),
            )
            if cursor.rowcount != 1:
                raise RegistryRecordConflict("Engineering Worker session creation conflicted")
            cursor.execute(
                """INSERT INTO public.agent_workload_identity_audit
                   (workspace_id, agent_id, actor_id, event_type, reason, details)
                   VALUES (%s, %s, %s, 'engineering_worker_workload_session_renewed', %s, %s::jsonb)""",
                (workspace, agent, "machine:" + agent,
                 "Registered-key proof-of-possession session renewal",
                 self._json({"session_id": sid, "key_id": key_id,
                             "key_thumbprint": thumbprint, "environment": env,
                             "expires_at": expires_at.isoformat(),
                             "session_ttl_seconds": ttl, "authority_added": False,
                             "key_expiry_unchanged": True})),
            )
            return {"session_id": sid, "key_id": key_id, "expires_at": expires_at,
                    "environment": env, "key_expires_at": key_expiry, "reused": False}

    def get_workload_grant_records(
        self, *, workspace_id: str, agent_id: str, key_thumbprint: str
    ) -> dict[str, Any]:
        """Read live identity, key, sessions and V71.2 permissions in one transaction."""
        workspace, agent = str(workspace_id or "").strip(), str(agent_id or "").strip()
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
            identity_rows = self._rows(cursor)
            cursor.execute(
                """SELECT workspace_id, agent_id, key_id, key_thumbprint, public_jwk,
                          status, valid_from, expires_at, revoked_at
                     FROM public.agent_workload_key_bindings
                    WHERE workspace_id = %s AND agent_id = %s AND key_thumbprint = %s""",
                (workspace, agent, thumbprint),
            )
            key_rows = self._rows(cursor)
            cursor.execute(
                """SELECT workspace_id, agent_id, session_id, key_thumbprint,
                          environment, status, valid_from, expires_at, revoked_at
                     FROM public.agent_workload_sessions
                    WHERE workspace_id = %s AND agent_id = %s
                      AND key_thumbprint = %s AND status = 'active'""",
                (workspace, agent, thumbprint),
            )
            session_rows = self._rows(cursor)
            cursor.execute(
                """SELECT permission_id, workspace_id, agent_id, capability, effect,
                          scope_json, version, permission_fingerprint
                     FROM public.agent_capability_permissions
                    WHERE workspace_id = %s AND agent_id = %s
                    ORDER BY permission_id""",
                (workspace, agent),
            )
            permission_rows = self._rows(cursor)
            return {
                "identity": identity_rows[0] if len(identity_rows) == 1 else None,
                "key": key_rows[0] if len(key_rows) == 1 else None,
                "sessions": session_rows,
                "permissions": permission_rows,
            }
