"""Explicitly allowlisted production host composition for the KDO worker.

This module does not enable the worker or grant execution authority. The process
enable flag, this separate opt-in, canonical Governance/Action Kernel admission,
verified receipts, and host isolation gates remain independent requirements.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any

from services.kdo_engineering_worker_bootstrap import ProductionWorkerConfig
from services.kdo_engineering_staging_host import (
    StagingWorkerHostConfigurationError,
    _build_host_arguments,
)

PRODUCTION_SUPABASE_PROJECT_REF = "kfgutijhrywnxpsjjacd"


def _assert_production_worker_opt_in(env: Mapping[str, str]) -> None:
    if str(env.get("KDO_ENGINEERING_ALLOW_PRODUCTION_WORKER", "")).strip().lower() != "true":
        raise StagingWorkerHostConfigurationError("production_worker_opt_in_required")
    expected_ref = str(env.get("KDO_ENGINEERING_EXPECTED_SUPABASE_PROJECT_REF", "")).strip()
    if expected_ref != PRODUCTION_SUPABASE_PROJECT_REF:
        raise StagingWorkerHostConfigurationError("production_worker_project_ref_not_allowlisted")


def build_host_arguments(
    *, config: ProductionWorkerConfig, connection_factory: Any,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Compose the worker against KDO production only after explicit opt-in."""
    env = os.environ if environ is None else environ
    _assert_production_worker_opt_in(env)
    if config.enabled is not True:
        raise StagingWorkerHostConfigurationError("production_worker_process_enable_flag_required")
    return _build_host_arguments(
        config=config,
        connection_factory=connection_factory,
        environ=env,
        expected_environment="production",
        expected_project_ref=PRODUCTION_SUPABASE_PROJECT_REF,
    )



def build_worker_dependencies(
    *,
    config: ProductionWorkerConfig,
    connection_factory: Any,
) -> dict[str, Any]:
    """Build the exact trusted dependency mapping required by the worker entrypoint.

    This factory only validates and composes dependencies. Queue polling starts
    later, and only if the dedicated worker process is explicitly enabled.
    """
    host_args = build_host_arguments(
        config=config,
        connection_factory=connection_factory,
    )
    try:
        from services.kdo_engineering_trusted_worker_host import (
            build_trusted_gateway_worker_host,
        )
        from services.kdo_engineering_phase16_4 import PostgresEngineeringBuildQueue

        dependencies = build_trusted_gateway_worker_host(
            config=config,
            connection_factory=connection_factory,
            **host_args,
        )
    except StagingWorkerHostConfigurationError:
        raise
    except Exception as exc:
        raise StagingWorkerHostConfigurationError(
            "production_worker_trusted_composition_failed_closed"
        ) from exc

    if not isinstance(dependencies, Mapping):
        raise StagingWorkerHostConfigurationError(
            "production_worker_dependencies_mapping_required"
        )
    if not isinstance(dependencies.get("queue"), PostgresEngineeringBuildQueue):
        raise StagingWorkerHostConfigurationError(
            "production_worker_postgres_queue_required"
        )
    if dependencies.get("workflow") is None:
        raise StagingWorkerHostConfigurationError(
            "production_worker_governed_workflow_required"
        )
    if not callable(dependencies.get("executor")):
        raise StagingWorkerHostConfigurationError(
            "production_worker_executor_required"
        )
    if not callable(dependencies.get("admission_receipt_verifier")):
        raise StagingWorkerHostConfigurationError(
            "production_worker_authoritative_receipt_verifier_required"
        )
    return dict(dependencies)
