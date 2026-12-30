"""Workspace-scoped Governance + Action Kernel admission for engineering build jobs.

This module only admits an already approved plan into the durable PostgreSQL
queue. It never claims a job or executes a build. The console API feature gate
must be explicitly enabled before this adapter is constructed.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from services.kdo_engineering_phase16_3 import admit_approved_build
from services.kdo_engineering_phase16_4 import (
    PostgresEngineeringBuildQueue,
    register_postgres_build_enqueue_contract,
)
from services.kdo_engineering_phase16_6 import create_postgres_engineering_workflow
from services.kdo_engineering_governed_actions import GovernedEngineeringActionError
from services.kdo_engineering_postgres_event_store import PostgresEngineeringEventStore
from services.kdo_engineering_receipts import build_durable_action_receipt_verifier


class EngineeringBuildAdmissionConfigurationError(RuntimeError):
    """Raised when durable admission dependencies are incomplete."""


class PostgresEngineeringBuildAdmission:
    """Compose the one-shot governed admission path over canonical durable stores.

    The caller must come from an authenticated workspace-operator route. Actor and
    scope are rebound here to the route-provided identity; none are accepted from
    request-body fields. The Action Kernel contract remains high-risk and requires
    a fresh governance decision plus canonical durable receipt read-back.
    """

    def __init__(
        self,
        *,
        connection_factory: Callable[[], Any],
        action_kernel: Any,
        agent_id: str = "kdo-engineering-console",
    ) -> None:
        if not callable(connection_factory):
            raise EngineeringBuildAdmissionConfigurationError(
                "engineering_postgres_connection_factory_required"
            )
        if (
            action_kernel is None
            or not callable(getattr(action_kernel, "execute", None))
            or not callable(getattr(action_kernel, "register", None))
            or not callable(getattr(action_kernel, "registered_action_types", None))
        ):
            raise EngineeringBuildAdmissionConfigurationError(
                "durable_action_kernel_required"
            )
        db = getattr(action_kernel, "db", None)
        if db is None or not callable(getattr(db, "table", None)):
            raise EngineeringBuildAdmissionConfigurationError(
                "canonical_action_kernel_database_required"
            )
        if getattr(action_kernel, "allow_in_memory", False) is True:
            raise EngineeringBuildAdmissionConfigurationError(
                "in_memory_action_kernel_forbidden"
            )
        if not isinstance(agent_id, str) or not agent_id.strip() or len(agent_id) > 128:
            raise EngineeringBuildAdmissionConfigurationError(
                "engineering_admission_agent_identity_required"
            )

        self._connect = connection_factory
        self._kernel = action_kernel
        self._agent_id = agent_id.strip()
        try:
            self._queue = PostgresEngineeringBuildQueue(connection_factory)
            register_postgres_build_enqueue_contract(self._kernel, self._queue)
            self._event_store = PostgresEngineeringEventStore(connection_factory)
            self._receipt_verifier = build_durable_action_receipt_verifier(db)
        except Exception as exc:
            raise EngineeringBuildAdmissionConfigurationError(
                "governed_build_admission_composition_failed"
            ) from exc

    async def admit(
        self,
        *,
        task_id: str,
        workspace_id: str,
        actor_id: str,
    ) -> dict[str, Any]:
        """Run exactly one governance-governed, idempotent admission attempt."""
        values = (task_id, workspace_id, actor_id)
        if any(
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 256
            or value.strip() == "authenticated_user"
            for value in values
        ):
            raise EngineeringBuildAdmissionConfigurationError(
                "trusted_task_workspace_and_actor_identity_required"
            )

        task_id = task_id.strip()
        workspace_id = workspace_id.strip()
        actor_id = actor_id.strip()

        # This console's persisted tenant model currently maps tenant_id to the
        # authenticated workspace_id. Never accept a tenant override from caller.
        def authorize(
            requested_actor: str,
            action: str,
            tenant_id: str,
            requested_workspace_id: str,
        ) -> bool:
            return (
                requested_actor == actor_id
                and action == "enqueue_build"
                and tenant_id == workspace_id
                and requested_workspace_id == workspace_id
            )

        workflow = create_postgres_engineering_workflow(
            connection_factory=self._connect,
            source_repository_path=Path.cwd(),
            managed_root=Path.cwd(),
            authorize=authorize,
        )
        try:
            result = await admit_approved_build(
                workflow=workflow,
                action_kernel=self._kernel,
                task_id=task_id,
                tenant_id=workspace_id,
                workspace_id=workspace_id,
                actor_id=actor_id,
                agent_id=self._agent_id,
                tool_name="kdo-engineering-console-build-admission",
                event_store=self._event_store,
                receipt_verifier=self._receipt_verifier,
            )
        except Exception:
            # The Action Kernel / receipt boundary is authoritative. Do not retry
            # an uncertain governance or execution result at this layer.
            raise

        if (
            not isinstance(result, dict)
            or result.get("status") != "succeeded"
            or result.get("ok") is not True
            or result.get("receipt_verified") is not True
        ):
            raise GovernedEngineeringActionError(
                "engineering_build_admission_not_authoritatively_verified"
            )

        kernel_result = result.get("kernel_result")
        job_id = (
            kernel_result.get("provider_object_id")
            if isinstance(kernel_result, dict)
            else None
        )
        if not isinstance(job_id, str) or not job_id.strip():
            # A verified action without its exact queue object is not presented as
            # a successful admission; reconciliation must inspect the durable ledger.
            raise GovernedEngineeringActionError(
                "engineering_build_admission_job_identity_missing"
            )

        return {
            "status": "admitted",
            "task_id": task_id,
            "workspace_id": workspace_id,
            "job_id": job_id,
            "decision_id": result.get("decision_id"),
            "receipt": result.get("receipt"),
            "admission_receipt_verified": True,
            "execution_started": False,
        }
