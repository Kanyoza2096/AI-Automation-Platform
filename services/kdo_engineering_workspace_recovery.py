"""Operator-triggered, task-scoped recovery for durable engineering workspaces.

This service only restores review workspaces. It never claims jobs, resumes a
build, changes repository bindings, approves a plan, or releases code.
"""
from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from services.kdo_engineering_phase16_2 import (
    KDOPhase162Workflow,
    Phase162Error,
)
from services.kdo_engineering_phase16_5 import (
    PostgresEngineeringTaskRepository,
    PostgresEngineeringWorkspaceRepository,
)
from services.kdo_engineering_task_repository import (
    EngineeringTaskNotFound,
)
from services.kdo_engineering_vertical_contracts import EngineeringTaskStatus
from services.kdo_engineering_workspace_artifact_lifecycle import (
    EngineeringWorkspaceArtifactLifecycle,
    EngineeringWorkspaceArtifactLifecycleError,
)


class EngineeringWorkspaceRecoveryError(RuntimeError):
    """A task-scoped review workspace could not safely be restored."""


class EngineeringWorkspaceRecoveryService:
    def __init__(
        self,
        *,
        connection_factory: Callable[[], Any],
        artifact_lifecycle: EngineeringWorkspaceArtifactLifecycle,
    ) -> None:
        if not callable(connection_factory):
            raise EngineeringWorkspaceRecoveryError("postgres_connection_factory_required")
        if not isinstance(artifact_lifecycle, EngineeringWorkspaceArtifactLifecycle):
            raise EngineeringWorkspaceRecoveryError("durable_artifact_lifecycle_required")
        self._connect = connection_factory
        self.artifacts = artifact_lifecycle
        self.tasks = PostgresEngineeringTaskRepository(connection_factory)
        self.workspaces = PostgresEngineeringWorkspaceRepository(connection_factory)

    def reconcile(
        self,
        *,
        task_id: str,
        tenant_id: str,
        workspace_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        if not all(
            isinstance(value, str) and value.strip()
            for value in (task_id, tenant_id, workspace_id, actor_id)
        ):
            raise EngineeringWorkspaceRecoveryError("task_and_operator_scope_required")
        if len(task_id) > 256:
            raise EngineeringWorkspaceRecoveryError("invalid_engineering_task_id")
        try:
            task = self.tasks.get(
                task_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
            )
        except EngineeringTaskNotFound:
            raise

        allowed = {
            EngineeringTaskStatus.AWAITING_REVIEW,
            EngineeringTaskStatus.BLOCKED,
            EngineeringTaskStatus.RUNNING,
        }
        if task.status not in allowed:
            raise EngineeringWorkspaceRecoveryError("workspace_recovery_task_status_not_eligible")

        def authorize(
            requested_actor: str,
            action: str,
            requested_tenant: str,
            requested_workspace: str,
        ) -> bool:
            # The HTTP route independently requires a workspace operator.
            # This callback additionally binds the workflow operation to the
            # actor and exact scope resolved by that route.
            return (
                requested_actor == actor_id
                and action == "reconcile_workspaces"
                and requested_tenant == tenant_id
                and requested_workspace == workspace_id
            )

        workflow = KDOPhase162Workflow(
            task_repository=self.tasks,
            workspace_repository=self.workspaces,
            source_repository_path=self.artifacts.source_root,
            managed_root=self.artifacts.managed_root,
            authorize=authorize,
            artifact_lifecycle=self.artifacts,
        )
        try:
            results = workflow.reconcile_workspaces(
                task_id=task_id,
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                worker_is_alive=None,
            )
        except (Phase162Error, EngineeringWorkspaceArtifactLifecycleError):
            raise
        except Exception as exc:
            raise EngineeringWorkspaceRecoveryError("workspace_recovery_failed") from exc

        if len(results) != 1:
            raise EngineeringWorkspaceRecoveryError("workspace_recovery_result_invalid")
        row = results[0]
        # Never disclose the host-local path in a Console response.
        return {
            key: row[key]
            for key in (
                "task_id",
                "status",
                "snapshot_role",
                "artifact_id",
                "restored_revision",
                "restored_base_revision",
                "task_status",
                "automatic_resume",
                "automatic_cleanup",
                "release_authorized",
                "workspace_mutated",
                "review_snapshot_restored",
            )
            if key in row
        }


def build_workspace_recovery_service(
    *,
    connection_factory: Callable[[], Any],
    storage_client: Any,
    environ: dict[str, str] | None = None,
) -> EngineeringWorkspaceRecoveryService | None:
    """Build recovery only when the complete private Storage schema exists."""
    env = os.environ if environ is None else environ
    if storage_client is None:
        return None
    connection = cursor = None
    try:
        connection = connection_factory()
        cursor = connection.cursor()
        cursor.execute(
            "SELECT to_regclass('public.kdo_engineering_artifacts'), "
            "EXISTS (SELECT 1 FROM storage.buckets WHERE id=%s)",
            ("kdo-engineering-artifacts",),
        )
        row = cursor.fetchone()
        if not row or row[0] is None or row[1] is not True:
            return None

        from services.kdo_engineering_supabase_artifacts import (
            SupabaseEngineeringArtifactRepository,
        )
        from services.kdo_engineering_staging_host import (
            _require_ephemeral_task_workspace_roots,
        )

        source_root, managed_root = _require_ephemeral_task_workspace_roots({
            "KDO_ENGINEERING_EPHEMERAL_WORKSPACE_ROOT": str(
                env.get("KDO_ENGINEERING_EPHEMERAL_WORKSPACE_ROOT", "/tmp/kdo-engineering")
            ),
        })
        repository = SupabaseEngineeringArtifactRepository(
            connection_factory=connection_factory,
            storage_client=storage_client,
        )
        lifecycle = EngineeringWorkspaceArtifactLifecycle(
            artifact_repository=repository,
            source_root=source_root,
            managed_root=managed_root,
        )
        return EngineeringWorkspaceRecoveryService(
            connection_factory=connection_factory,
            artifact_lifecycle=lifecycle,
        )
    except Exception:
        # Recovery is optional at web boot and fails closed until migrations,
        # Storage, database connectivity and private service credentials exist.
        return None
    finally:
        if cursor is not None:
            try:
                cursor.close()
            except Exception:
                pass
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
