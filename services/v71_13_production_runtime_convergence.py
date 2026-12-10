"""V71.13 — Production Runtime Convergence.

Composition root for the Business Operating System + Governed AI Workforce.
This module does not create a second execution engine. It resolves the existing
BusinessAutomationEngine/Action Kernel path and composes the V70/V71 control
planes per workspace.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional
import hashlib
import json
import logging
import os
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone

logger = logging.getLogger("kanyoza.v71.13")


@dataclass(frozen=True)
class RuntimeLayerStatus:
    """One layer in the canonical runtime pipeline.

    Fields:
        name        — human-readable layer name (also used by the UI as a key)
        version     — version identifier for this layer
        present     — whether the layer's components are bound in this process
        canonical   — whether this layer is the canonical path (vs. legacy)
        notes       — optional operator-facing note
        status      — operational status: "wired" | "unwired" | "degraded" | "unknown"
        observed_at — ISO timestamp of when this status was computed
        components  — the underlying modules/services that compose this layer
        authority   — "none" | "advisory" | "kernel" | "fenced-legacy"
    """
    name: str
    version: str
    present: bool
    canonical: bool = True
    notes: str = ""
    status: str = "unknown"
    observed_at: str = ""
    components: tuple[str, ...] = ()
    authority: str = "none"


class ProductionRuntimeConvergence:
    VERSION = "v71.13"

    def __init__(
        self,
        *,
        container: Any,
        db: Any = None,
        max_workspaces: int | None = None,
        workspace_ttl_seconds: float | None = None,
    ):
        if container is None:
            raise ValueError("service container is required")
        self.container = container
        self.db = db
        self._workspaces: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._workspace_last_access: dict[str, float] = {}
        self._workspace_lock = threading.RLock()
        configured_max = (
            int(os.getenv("KDO_MAX_WORKSPACE_RUNTIMES", "64"))
            if max_workspaces is None else int(max_workspaces)
        )
        self._max_workspaces = max(1, configured_max)
        configured_ttl = (
            float(os.getenv("KDO_WORKSPACE_RUNTIME_TTL_SECONDS", "3600"))
            if workspace_ttl_seconds is None else float(workspace_ttl_seconds)
        )
        self._workspace_ttl_seconds = max(0.0, configured_ttl)
        self._boot_verified = False
        self._legacy_runtime_observed = False
        self._layer_checks: dict[str, bool] = {}

    def _resolve_business_engine(self):
        # BusinessAutomationEngine is intentionally imported lazily so startup
        # remains compatible with service modes that omit business services.
        from services.business_automation import BusinessAutomationEngine
        engine = self.container.try_resolve(BusinessAutomationEngine)
        if engine is None:
            engine = BusinessAutomationEngine(supabase_client=self.db)
        return engine

    def _db_client(self):
        if self.db is not None:
            return self.db
        try:
            from services.supabase import supabase_service
            return supabase_service.service_client or supabase_service.client
        except Exception:
            return None

    def verify_boot(self) -> dict[str, Any]:
        """Verify that the canonical V70/V71 composition is importable.

        This is a wiring assertion, not live-provider certification.
        """
        engine = self._resolve_business_engine()
        checks: dict[str, bool] = {}
        modules = {
            "business_operating_layer": "services.v70_business_operating_layer",
            "canonical_runtime": "services.v70_4_canonical_runtime",
            "customer_sales": "services.v70_2_customer_sales_operating_loop",
            "content_marketing": "services.v70_6_content_marketing_operating_loop",
            "sales_pipeline": "services.v70_7_sales_pipeline_opportunity_operating_system",
            "customer_lifecycle": "services.v70_8_customer_lifecycle_retention",
            "internal_operations": "services.v70_9_internal_business_operations",
            "business_command": "services.v70_10_business_command_planning",
            "cross_domain": "services.v70_11_cross_domain_business_orchestration",
            "agent_identity": "services.v71_1_agent_identity",
            "agent_permissions": "services.v71_2_agent_capability_permissions",
            "agent_memory": "services.v71_3_agent_memory",
            "agent_planning": "services.v71_4_agent_planning",
            "agent_evaluation": "services.v71_5_agent_evaluation",
            "agent_budgets": "services.v71_6_agent_budgets",
            "human_takeover": "services.v71_7_human_takeover",
            "multi_agent": "services.v71_8_multi_agent_coordination",
            "bounded_autonomy": "services.v71_9_bounded_autonomous_operations",
            "durable_runtime": "services.v71_10_durable_workforce_runtime",
            "observability_control": "services.v71_11_workforce_observability_control",
        }
        for key, module in modules.items():
            try:
                __import__(module)
                checks[key] = True
            except Exception as exc:
                logger.error("V71.13 layer import failed [%s]: %s", key, exc)
                checks[key] = False

        canonical = all(checks.values()) and callable(getattr(engine, "run_event", None))
        self._boot_verified = canonical
        self._layer_checks = checks
        status = {
            "version": self.VERSION,
            "boot_verified": canonical,
            "business_engine": type(engine).__name__,
            "checks": checks,
            "execution_law": "BusinessAutomation -> Action Kernel -> durable outbox -> connector/provider",
            "parallel_execution_plane": False,
            "live_provider_certification": False,
        }
        logger.info("V71.13 production runtime convergence verified=%s", canonical)
        return status

    @staticmethod
    def _workspace_is_idle(value: dict[str, Any], *, idle_for: float, ttl: float) -> bool:
        if idle_for < ttl:
            return False
        runtime = value.get("durable_runtime")
        active = getattr(runtime, "active_run_ids", None)
        if active is None:
            active = getattr(runtime, "_active_runs", None)
        return active is not None and not active

    def _evict_one_idle_workspace(self) -> bool:
        now = time.monotonic()
        for ws in list(self._workspaces.keys()):
            value = self._workspaces[ws]
            idle_for = now - self._workspace_last_access.get(ws, now)
            if self._workspace_is_idle(
                value, idle_for=idle_for, ttl=self._workspace_ttl_seconds
            ):
                self._workspaces.pop(ws, None)
                self._workspace_last_access.pop(ws, None)
                return True
        return False

    def workspace_runtime(self, workspace_id: str) -> dict[str, Any]:
        ws = str(workspace_id or "").strip()
        if not ws:
            raise ValueError("workspace_id is required")
        with self._workspace_lock:
            existing = self._workspaces.get(ws)
            if existing:
                self._workspaces.move_to_end(ws)
                self._workspace_last_access[ws] = time.monotonic()
                return existing
            while len(self._workspaces) >= self._max_workspaces:
                if not self._evict_one_idle_workspace():
                    raise RuntimeError("workspace_runtime_capacity_exceeded")
            value = self._create_workspace_runtime(ws)
            self._workspaces[ws] = value
            self._workspace_last_access[ws] = time.monotonic()
            return value

    def _create_workspace_runtime(self, ws: str) -> dict[str, Any]:
        from services.v70_business_operating_layer import BusinessOperatingLayer
        from services.v71_1_agent_identity import AgentIdentityRegistry
        from services.v71_2_agent_capability_permissions import AgentCapabilityPermissionRegistry
        from services.v71_3_agent_memory import AgentMemoryRegistry
        from services.v71_4_agent_planning import AgentPlanningRegistry
        from services.v71_5_agent_evaluation import AgentEvaluationRegistry
        from services.v71_6_agent_budgets import AgentBudgetRegistry
        from services.v71_7_human_takeover import HumanTakeoverRegistry
        from services.v71_8_multi_agent_coordination import MultiAgentCoordinationRegistry
        from services.v71_9_bounded_autonomous_operations import BoundedAutonomousOperationsRegistry
        from services.v71_10_durable_workforce_runtime import DurableAutonomousWorkforceRuntime
        from services.v71_11_workforce_observability_control import WorkforceObservabilityControlPlane

        engine = self._resolve_business_engine()
        operating = BusinessOperatingLayer(ws, engine=engine)

        # V71.19: registry writes use a separate restricted PostgreSQL login.
        # Never fall back to the Supabase service-role client or the Engineering
        # Worker DSN. Full workforce autonomy remains separately gated by V71.18.
        registry_store = None
        registry_dsn_configured = bool(os.getenv("KDO_AGENT_REGISTRY_DATABASE_URL", "").strip())
        if registry_dsn_configured:
            from services.v71_19_agent_registry_postgres_repository import PostgresAgentRegistryRepository
            registry_store = PostgresAgentRegistryRepository()
            registry_store.verify(ws)

        identity = AgentIdentityRegistry(ws, persistence=registry_store)
        permissions = AgentCapabilityPermissionRegistry(ws, identity, persistence=registry_store)
        memory = AgentMemoryRegistry(ws, identity)
        planning = AgentPlanningRegistry(ws, identity, permissions, memory)
        evaluation = AgentEvaluationRegistry(ws, identity, planning)
        budgets = AgentBudgetRegistry(ws, identity)
        takeover = HumanTakeoverRegistry(ws, identity)
        coordination = MultiAgentCoordinationRegistry(
            ws, identity, permissions, planning, memory, evaluation, budgets, takeover
        )
        operations = BoundedAutonomousOperationsRegistry(
            ws, identity, permissions, planning, evaluation, budgets, takeover, coordination,
            db=self._db_client(), require_control_plane_persistence=True,
        )
        runtime = DurableAutonomousWorkforceRuntime(
            ws, operations, db=self._db_client(), allow_in_memory=False
        )
        control = WorkforceObservabilityControlPlane(ws, operations, db=self._db_client(), allow_in_memory=False)

        value = {
            "workspace_id": ws,
            "business_operating_layer": operating,
            "agent_identity": identity,
            "agent_permissions": permissions,
            "agent_memory": memory,
            "agent_planning": planning,
            "agent_evaluation": evaluation,
            "agent_budgets": budgets,
            "human_takeover": takeover,
            "multi_agent_coordination": coordination,
            "bounded_autonomy": operations,
            "durable_runtime": runtime,
            "observability_control": control,
            "registry_persistence": {
                "durable": registry_store is not None,
                "mode": "postgres_restricted_role_transactional" if registry_store is not None else "process_memory_non_durable",
                "autonomy_effect": "registry_writes_durable_but_full_workforce_autonomy_still_requires_v71_18_write_through" if registry_store is not None else "blocked_until_durable_registry_persistence",
            },
            "agent_registry_store": registry_store,
        }
        # V71.18: rehydrate the existing control plane from authoritative durable tables
        # before a recovered autonomous run can pass governance. This is restore-only;
        # no authority or provider execution is created here.
        try:
            from services.v71_18_workforce_control_plane_persistence import WorkforceControlPlanePersistence
            durable_db = self._db_client()
            # Some isolated composition tests provide a sentinel DB object. Do not
            # pretend that it is durable; production execution remains fail-closed
            # in V71.10 when a real durable store is unavailable.
            if durable_db is None or not callable(getattr(durable_db, "table", None)):
                value["control_plane_persistence"] = None
                value["control_plane_persistence_report"] = None
            else:
                persistence = WorkforceControlPlanePersistence(
                    workspace_id=ws,
                    db=durable_db,
                    registry_repository=registry_store,
                )
                report = persistence.hydrate(value)
                value["control_plane_persistence"] = persistence
                value["control_plane_persistence_report"] = report
                operations.control_plane_persistence = persistence
                operations.control_plane_persistence_report = report
                if not report.restart_safe:
                    raise RuntimeError("workforce control-plane integrity failure after hydration")
        except Exception:
            # Production must fail closed: a workspace with durable runs cannot
            # silently fall back to empty in-memory control-plane registries.
            raise
        return value

    def _layer_status(self, name: str, checks: dict[str, bool], *, canonical: bool = True) -> str:
        """Derive a per-layer status from the boot verification results.

        Rules:
          - If the layer's underlying modules are all importable, it is "wired".
          - If the layer is present but the runtime is degraded, it is "degraded".
          - If the layer is missing but must be present, it is "unwired".
          - Otherwise, "unknown".
        """
        if not checks:
            return "wired" if self._boot_verified else "unknown"
        if all(checks.values()):
            return "wired" if canonical else "fenced-legacy"
        if any(checks.values()):
            return "degraded"
        return "unwired"

    def _layer_components(self, name: str) -> tuple[str, ...]:
        """Map layer name to the modules that compose it."""
        mapping: dict[str, tuple[str, ...]] = {
            "Business Operating Layer": (
                "services.v70_business_operating_layer",
                "services.v70_2_customer_sales_operating_loop",
                "services.v70_6_content_marketing_operating_loop",
            ),
            "Canonical Runtime": (
                "services.v70_4_canonical_runtime",
            ),
            "Governed AI Workforce": (
                "services.v71_1_agent_identity",
                "services.v71_2_agent_capability_permissions",
                "services.v71_4_agent_planning",
                "services.v71_5_agent_evaluation",
                "services.v71_6_agent_budgets",
                "services.v71_8_multi_agent_coordination",
                "services.v71_9_bounded_autonomous_operations",
                "services.v71_10_durable_workforce_runtime",
            ),
            "Action Kernel": (
                "services.action_kernel",
            ),
            "Durable Outbox": (
                "services.v71_18_workforce_control_plane_persistence",
            ),
            "Legacy AutonomousLoop": (
                "core.autonomous_loop",
            ),
        }
        return mapping.get(name, ())

    def _layer_authority(self, name: str) -> str:
        """Authority classification for a layer."""
        if name == "Legacy AutonomousLoop":
            return "fenced-legacy"
        if name == "Action Kernel":
            return "kernel"
        return "advisory"

    def status(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        checks = self._layer_checks or {}

        # Each layer maps to a subset of the boot-verified module checks.
        layer_check_map: dict[str, dict[str, bool]] = {
            "Business Operating Layer": {
                k: checks.get(k, False)
                for k in ("business_operating_layer", "customer_sales", "content_marketing")
            },
            "Canonical Runtime": {"canonical_runtime": checks.get("canonical_runtime", False)},
            "Governed AI Workforce": {
                k: checks.get(k, False)
                for k in (
                    "agent_identity",
                    "agent_permissions",
                    "agent_memory",
                    "agent_planning",
                    "agent_evaluation",
                    "agent_budgets",
                    "human_takeover",
                    "multi_agent",
                    "bounded_autonomy",
                    "durable_runtime",
                    "observability_control",
                )
            },
            "Action Kernel": {"business_engine": checks.get("business_operating_layer", False)},
            "Durable Outbox": {"durable_runtime": checks.get("durable_runtime", False)},
            "Legacy AutonomousLoop": {"legacy_runtime": self._legacy_runtime_observed},
        }

        def make_layer(name: str, version: str, canonical: bool, notes: str = "") -> RuntimeLayerStatus:
            layer_checks = layer_check_map.get(name, {})
            return RuntimeLayerStatus(
                name=name,
                version=version,
                present=True,
                canonical=canonical,
                notes=notes,
                status=self._layer_status(name, layer_checks, canonical=canonical),
                observed_at=now,
                components=self._layer_components(name),
                authority=self._layer_authority(name),
            )

        layers = [
            make_layer("Business Operating Layer", "v70.1-v70.12", True),
            make_layer("Canonical Runtime", "v70.4", True),
            make_layer("Governed AI Workforce", "v71.1-v71.12", True),
            make_layer("Action Kernel", "existing", True),
            make_layer("Durable Outbox", "existing", True),
            make_layer(
                "Legacy AutonomousLoop",
                "legacy",
                False,
                "must not become a parallel authority/executor",
            ),
        ]

        layer_dicts = [x.__dict__ for x in layers]

        return {
            "version": self.VERSION,
            "boot_verified": self._boot_verified,
            "workspaces_composed": len(self._workspaces),
            "layers": layer_dicts,
            "canonical_path": (
                "business objective -> operating layer -> workforce -> "
                "governance -> Action Kernel -> durable outbox -> connector "
                "-> provider -> reconciliation -> outcome"
            ),
            "legacy_runtime": (
                "preserved infrastructure; convergence adapter/fence required "
                "before it may initiate governed business execution"
            ),
            "certification": "NOT_PROVEN",
            "observed_at": now,
            # Rollup of the whole pipeline:
            "status": (
                "wired"
                if self._boot_verified
                and all(layer["status"] in ("wired", "fenced-legacy") for layer in layer_dicts)
                else "degraded" if self._boot_verified else "unknown"
            ),
            "canonical": self._boot_verified,
            "parallel_execution_plane": False,
        }


def install_production_runtime(app: Any, container: Any) -> ProductionRuntimeConvergence:
    runtime = ProductionRuntimeConvergence(container=container)
    app.state.production_runtime = runtime
    runtime.verify_boot()
    return runtime
