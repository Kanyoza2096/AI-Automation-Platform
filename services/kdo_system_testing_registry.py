"""Whole-KDO component registry and test-adapter contract.

The registry is deliberately declarative. It records what the platform
believes exists, which capabilities each component claims, and which
dependencies must be present before a test adapter may report a result.

An adapter never returns PASS merely because it ran. A missing module,
unavailable dependency or partial contract is ``NOT_TESTED``,
``INSUFFICIENT_EVIDENCE`` or ``BLOCKED``. Only a probe that exercises the
contract and observes the expected invariant returns ``PASSED``.
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable

PASSED = "passed"
FAILED = "failed"
UNCERTAIN = "uncertain"
NOT_TESTED = "not_tested"
INSUFFICIENT_EVIDENCE = "insufficient_evidence"
BLOCKED = "blocked"
VALID_OUTCOMES = (PASSED, FAILED, UNCERTAIN, NOT_TESTED, INSUFFICIENT_EVIDENCE, BLOCKED)
NON_PASS_OUTCOMES = frozenset(VALID_OUTCOMES) - {PASSED}

RISK_LEVELS = ("none", "low", "medium", "high", "critical")


@dataclass(frozen=True)
class ComponentDefinition:
    component_id: str
    name: str
    kind: str
    owner: str
    capabilities: tuple[str, ...]
    dependencies: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "component_id": self.component_id,
            "name": self.name,
            "kind": self.kind,
            "owner": self.owner,
            "capabilities": list(self.capabilities),
            "dependencies": list(self.dependencies),
        }


@dataclass(frozen=True)
class TestAdapterContract:
    """Everything a runner needs before it may execute a test.

    ``probe`` is a pure read-only callable. It must not write, mutate production
    state, contact a provider or require user presence.
    """

    adapter_id: str
    component_id: str
    name: str
    prerequisites: tuple[str, ...]
    environment: str
    risk: str
    permissions: tuple[str, ...]
    timeout_seconds: int
    cleanup: str
    evidence: tuple[str, ...]
    probe: Callable[[], dict[str, Any]] = field(repr=False, compare=False)
    scope: str = "contract"

    def validate(self) -> None:
        if not self.adapter_id or not self.component_id or not self.name:
            raise ValueError("adapter_identity_required")
        if self.environment not in {"any", "non_production", "staging", "sandbox"}:
            raise ValueError(f"adapter_environment_invalid:{self.adapter_id}")
        if self.risk not in RISK_LEVELS:
            raise ValueError(f"adapter_risk_invalid:{self.adapter_id}")
        if not isinstance(self.timeout_seconds, int) or self.timeout_seconds < 1:
            raise ValueError(f"adapter_timeout_invalid:{self.adapter_id}")
        if not self.cleanup:
            raise ValueError(f"adapter_cleanup_required:{self.adapter_id}")
        if not self.evidence:
            raise ValueError(f"adapter_evidence_required:{self.adapter_id}")
        if self.scope not in {"contract", "integration"}:
            raise ValueError(f"adapter_scope_invalid:{self.adapter_id}")
        if not callable(self.probe):
            raise ValueError(f"adapter_probe_required:{self.adapter_id}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "component_id": self.component_id,
            "name": self.name,
            "prerequisites": list(self.prerequisites),
            "environment": self.environment,
            "risk": self.risk,
            "permissions": list(self.permissions),
            "timeout_seconds": self.timeout_seconds,
            "cleanup": self.cleanup,
            "evidence": list(self.evidence),
            "scope": self.scope,
        }


COMPONENTS: tuple[ComponentDefinition, ...] = (
    ComponentDefinition(
        "director",
        "Director mission admission",
        "orchestration",
        "director",
        ("mission_admission_policy", "scheduled_mission_evaluation", "workspace_mission_plan"),
        ("platform_database",),
    ),
    ComponentDefinition(
        "workload_identity",
        "Workload identity and Agent Registry",
        "identity",
        "platform",
        ("agent_registry_persistence", "capability_permissions", "identity_fencing"),
        ("platform_database",),
    ),
    ComponentDefinition(
        "swarm_runtime",
        "Swarm Runtime and worker lifecycle",
        "orchestration",
        "director",
        ("bounded_swarm_planning", "worker_candidate_validation"),
        ("workload_identity",),
    ),
    ComponentDefinition(
        "action_kernel",
        "Action Kernel execution boundaries",
        "execution",
        "platform",
        ("governed_action_boundary", "approval_required_for_high_risk", "durable_decisions"),
        ("platform_database",),
    ),
    ComponentDefinition(
        "gateway",
        "KCPG Gateway and backend APIs",
        "edge",
        "platform",
        ("authenticated_read_only_proxy", "gateway_agent_workflow"),
        ("workload_identity",),
    ),
    ComponentDefinition(
        "platform_database",
        "Platform database persistence and recovery",
        "storage",
        "platform",
        ("migration_ledger", "immutable_evidence", "leased_queue"),
        (),
    ),
    ComponentDefinition(
        "native_engines",
        "Native engines and integrations",
        "integration",
        "platform",
        ("read_only_subsystem_probes", "not_configured_is_not_pass"),
        ("gateway",),
    ),
    ComponentDefinition(
        "system_testing_engine",
        "KDO System Testing Engine",
        "testing",
        "platform",
        ("catalog", "evidence", "queue", "certification", "independent_verification"),
        ("platform_database",),
    ),
)


def _module_available(name: str) -> bool:
    if not name:
        return False
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _load(name: str) -> Any:
    return importlib.import_module(name)


def _require_symbols(module: Any, names: Iterable[str]) -> list[str]:
    return [name for name in names if not hasattr(module, name)]


def _outcome(status: str, detail: str, **evidence: Any) -> dict[str, Any]:
    if status not in VALID_OUTCOMES:
        raise ValueError(f"invalid_outcome:{status}")
    return {"status": status, "detail": detail, "evidence": evidence}


def _contract_probe(
    module_name: str,
    required_symbols: Iterable[str],
    *,
    extra: Callable[[Any], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if not _module_available(module_name):
        return _outcome(NOT_TESTED, "module_absent", module=module_name)
    try:
        module = _load(module_name)
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "module_import_failed",
            module=module_name,
            error=type(exc).__name__,
        )
    missing = _require_symbols(module, required_symbols)
    if missing:
        return _outcome(
            FAILED,
            "required_contract_symbol_missing",
            module=module_name,
            missing=missing,
        )
    if extra is None:
        return _outcome(PASSED, "contract_symbols_present", module=module_name)
    try:
        result = extra(module)
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "contract_probe_error",
            module=module_name,
            error=type(exc).__name__,
        )
    return result


def probe_director_mission_admission() -> dict[str, Any]:
    def extra(module: Any) -> dict[str, Any]:
        error_type = getattr(module, "MissionAdmissionPolicyError")
        try:
            module.validate_workspace_admission_policy({})
        except error_type:
            pass
        else:
            return _outcome(FAILED, "empty_policy_was_not_rejected")
        evaluate = getattr(module, "evaluate_scheduled_mission_admission")
        signature = inspect.signature(evaluate)
        if "policy" not in signature.parameters:
            return _outcome(FAILED, "scheduled_evaluation_missing_policy_parameter")
        policy = {
            "schema_version": "kdo.director.workspace-admission-policy.v1",
            "enabled": False,
            "auto_admit_actions": [],
            "approval_modes": {},
            "max_estimated_tokens": 100,
            "max_tasks": 1,
            "allowed_specialists": [],
        }
        try:
            normalized = module.validate_workspace_admission_policy(policy)
        except Exception as exc:
            return _outcome(
                FAILED,
                "valid_policy_rejected",
                error=type(exc).__name__,
            )
        if normalized.get("enabled") is not False:
            return _outcome(FAILED, "policy_normalization_changed_enabled_state")
        proposal = {
            "workspace_id": "probe-workspace",
            "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
            "status": "review_required",
            "advisory_only": True,
            "authority": "none",
            "mission_admitted": False,
            "execution_started": False,
            "agents_spawned": False,
            "external_actions_authorized": False,
            "tasks": [],
        }
        decision = evaluate(
            workspace_id="probe-workspace",
            proposal=proposal,
            policy=normalized,
        )
        if decision.get("decision") != "blocked":
            return _outcome(FAILED, "disabled_policy_did_not_block_admission")
        if decision.get("execution_authority_granted") is not False:
            return _outcome(FAILED, "disabled_policy_granted_execution_authority")
        try:
            module.build_workspace_mission_plan(
                workspace_id="probe-workspace",
                proposal=proposal,
                admission_decision=decision,
            )
        except error_type:
            pass
        else:
            return _outcome(FAILED, "plan_built_without_auto_admission")
        return _outcome(
            PASSED,
            "empty_policy_rejected_disabled_policy_blocks_and_plan_requires_auto_admission",
        )

    result = _contract_probe(
        "services.director.scheduled_mission_admission",
        (
            "validate_workspace_admission_policy",
            "evaluate_scheduled_mission_admission",
            "build_workspace_mission_plan",
            "MissionAdmissionPolicyError",
        ),
        extra=extra,
    )
    if result["status"] != PASSED:
        return result
    store = _contract_probe(
        "services.director.workspace_mission_admission_store",
        ("WorkspaceMissionAdmissionStore",),
    )
    if store["status"] != PASSED:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "mission_admission_store_contract_incomplete",
            detail=store["detail"],
        )
    return result


def probe_workload_identity_agent_registry() -> dict[str, Any]:
    result = _contract_probe(
        "services.v71_19_agent_registry_postgres_repository",
        (
            "PostgresAgentRegistryRepository",
            "RegistryPersistenceUnavailable",
            "RegistryRecordConflict",
        ),
    )
    if result["status"] != PASSED:
        return result
    module = _load("services.v71_19_agent_registry_postgres_repository")
    repository = getattr(module, "PostgresAgentRegistryRepository")
    error_type = getattr(module, "RegistryPersistenceUnavailable")
    required_methods = ("list_identities", "list_permissions", "create_identity", "verify")
    missing = [name for name in required_methods if not hasattr(repository, name)]
    if missing:
        return _outcome(FAILED, "registry_method_missing", missing=missing)
    try:
        repository(database_url="")
    except error_type:
        pass
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "registry_constructor_probe_error",
            error=type(exc).__name__,
        )
    else:
        return _outcome(FAILED, "registry_allowed_privileged_or_empty_dsn_fallback")
    permissions = _contract_probe(
        "services.v71_2_agent_capability_permissions",
        (),
    )
    if permissions["status"] != PASSED:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "capability_permission_module_absent",
            detail=permissions["detail"],
        )
    return _outcome(PASSED, "registry_refuses_empty_dsn_without_fallback")


def probe_swarm_runtime_worker_lifecycle() -> dict[str, Any]:
    result = _contract_probe(
        "services.director.orchestration.swarm_planning",
        ("SwarmLimits", "SwarmCandidate", "SwarmPlan", "plan_swarm"),
    )
    if result["status"] != PASSED:
        return result
    module = _load("services.director.orchestration.swarm_planning")
    limits_type = getattr(module, "SwarmLimits")
    plan_swarm = getattr(module, "plan_swarm")

    class _EmptyRegistry:
        def get(self, engine_id: str) -> Any:  # pragma: no cover - empty registry
            raise KeyError(engine_id)

    try:
        limits_type(max_parallel_agents=99, max_agents=2)
    except ValueError:
        pass
    else:
        return _outcome(FAILED, "swarm_limits_accepted_parallel_greater_than_total")
    try:
        plan_swarm(
            complexity_score=0.5,
            task_ids=(),
            candidates=(),
            registry=_EmptyRegistry(),
        )
    except ValueError:
        pass
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "swarm_planning_probe_error",
            error=type(exc).__name__,
        )
    else:
        return _outcome(FAILED, "swarm_planning_accepted_empty_task_scope")
    try:
        plan = plan_swarm(
            complexity_score=0.5,
            task_ids=("task-1",),
            candidates=(),
            registry=_EmptyRegistry(),
        )
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "swarm_planning_probe_error",
            error=type(exc).__name__,
        )
    if plan.selected:
        return _outcome(FAILED, "swarm_selected_agents_without_candidates")
    if plan.max_parallel_agents > limits_type().max_agents:
        return _outcome(FAILED, "swarm_parallel_bound_exceeded")
    assessment = _contract_probe(
        "services.director.orchestration.director_swarm",
        ("SwarmAssessment", "SwarmAssessmentUnavailable"),
    )
    if assessment["status"] != PASSED:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "swarm_assessment_contract_incomplete",
            detail=assessment["detail"],
        )
    return _outcome(PASSED, "swarm_bounds_enforced_and_empty_roster_rejected")


def probe_action_kernel_execution_boundary() -> dict[str, Any]:
    result = _contract_probe(
        "services.action_kernel",
        ("ActionKernel", "ActionContract", "ActionIntent", "ActionResult"),
    )
    if result["status"] != PASSED:
        return result
    module = _load("services.action_kernel")
    kernel = getattr(module, "ActionKernel")
    governed = getattr(kernel, "_is_governed", None)
    if not callable(governed):
        return _outcome(FAILED, "action_kernel_governance_predicate_missing")
    high_risk = SimpleNamespace(requires_approval=False, irreversible=False)
    low_risk = SimpleNamespace(requires_approval=False, irreversible=False)
    if not governed(high_risk, "critical"):
        return _outcome(FAILED, "critical_risk_not_governed")
    if governed(low_risk, "low"):
        return _outcome(FAILED, "low_risk_unexpectedly_governed")
    irreversible = SimpleNamespace(requires_approval=False, irreversible=True)
    if not governed(irreversible, "low"):
        return _outcome(FAILED, "irreversible_action_not_governed")
    for method in ("enqueue", "execute", "approve"):
        if not hasattr(kernel, method):
            return _outcome(FAILED, "action_kernel_boundary_method_missing", method=method)
    return _outcome(PASSED, "high_risk_and_irreversible_actions_require_governance")


def probe_gateway_apis() -> dict[str, Any]:
    workflow = _contract_probe(
        "services.kdo_engineering_gateway_workflow",
        ("run_gateway_team", "GatewayWorkflowError"),
    )
    if workflow["status"] != PASSED:
        return workflow
    agents = _contract_probe(
        "services.kdo_engineering_gateway_agents",
        ("make_gateway_agent", "GatewayAgentError"),
    )
    if agents["status"] != PASSED:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "gateway_agent_contract_incomplete",
            detail=agents["detail"],
        )
    routes = _contract_probe(
        "routes.kdo_system_testing_routes",
        ("router", "require_auth_context", "require_workspace_operator"),
    )
    if routes["status"] != PASSED:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "gateway_route_module_unavailable",
            detail=routes["detail"],
        )
    route_module = _load("routes.kdo_system_testing_routes")
    router = getattr(route_module, "router")
    prefix = getattr(router, "prefix", "") or ""
    route_map = {
        getattr(route, "path", ""): route for route in getattr(router, "routes", ())
    }
    required_paths = {f"{prefix}{suffix}" for suffix in ("/catalog", "/certify", "/runs", "/evidence")}
    missing = sorted(path for path in required_paths if path not in route_map)
    if missing:
        return _outcome(FAILED, "gateway_route_missing", missing=missing)
    unauthenticated = sorted(
        path for path in required_paths
        if not getattr(route_map[path], "dependant", None)
        or not route_map[path].dependant.dependencies
    )
    if unauthenticated:
        return _outcome(FAILED, "gateway_route_missing_auth_dependency", paths=unauthenticated)
    return _outcome(
        PASSED,
        "gateway_workflow_and_authenticated_routes_present",
        authenticated_paths=sorted(required_paths),
    )


def probe_database_persistence_recovery() -> dict[str, Any]:
    from services.kdo_system_testing_contracts import (
        GENESIS_HASH,
        canonical_json,
        evidence_record_hash,
        sha256_text,
        verify_evidence_rows,
    )

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations"
        / "229_kdo_system_testing_durable_engine.sql"
    )
    if not migration.exists():
        return _outcome(NOT_TESTED, "durable_migration_absent", path=migration.name)
    sql = migration.read_text(encoding="utf-8")
    required_fragments = (
        "kdo_system_testing_evidence_immutable",
        "trg_kdo_st_evidence_no_update",
        "trg_kdo_st_evidence_no_delete",
        "kdo_system_testing_runs",
        "kdo_system_testing_worker_control",
    )
    missing = [fragment for fragment in required_fragments if fragment not in sql]
    if missing:
        return _outcome(FAILED, "durable_migration_contract_incomplete", missing=missing)

    # Build a two-record chain and prove the independent verifier accepts it,
    # then rejects a tampered payload. This exercises the same code path used
    # against persisted rows without touching a database.
    created_at = "2026-12-13T00:00:00+00:00"
    payload_one = canonical_json({"n": 1})
    digest_one = sha256_text(payload_one)
    hash_one = evidence_record_hash(
        tenant_id="t",
        workspace_id="w",
        run_id="r",
        scope_seq=1,
        event_type="x",
        payload_sha256=digest_one,
        previous_hash=GENESIS_HASH,
        created_at=created_at,
    )
    payload_two = canonical_json({"n": 2})
    digest_two = sha256_text(payload_two)
    hash_two = evidence_record_hash(
        tenant_id="t",
        workspace_id="w",
        run_id="r",
        scope_seq=2,
        event_type="y",
        payload_sha256=digest_two,
        previous_hash=hash_one,
        created_at=created_at,
    )
    rows = [
        {
            "tenant_id": "t",
            "workspace_id": "w",
            "run_id": "r",
            "scope_seq": 1,
            "event_type": "x",
            "payload_json": payload_one,
            "payload_sha256": digest_one,
            "previous_hash": GENESIS_HASH,
            "record_hash": hash_one,
            "created_at": created_at,
        },
        {
            "tenant_id": "t",
            "workspace_id": "w",
            "run_id": "r",
            "scope_seq": 2,
            "event_type": "y",
            "payload_json": payload_two,
            "payload_sha256": digest_two,
            "previous_hash": hash_one,
            "record_hash": hash_two,
            "created_at": created_at,
        },
    ]
    if not verify_evidence_rows(rows)["valid"]:
        return _outcome(FAILED, "valid_chain_rejected_by_verifier")
    rows[1]["payload_json"] = canonical_json({"n": 3})
    if verify_evidence_rows(rows)["valid"]:
        return _outcome(FAILED, "tampered_chain_accepted_by_verifier")

    store = _contract_probe(
        "services.kdo_system_testing_store",
        ("PostgresTestingStore", "LocalTestingStore", "StoreUnavailable"),
    )
    if store["status"] != PASSED:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "durable_store_module_incomplete",
            detail=store["detail"],
        )
    return _outcome(PASSED, "migration_contract_present_and_verifier_detects_tamper")


def probe_system_testing_engine_contract() -> dict[str, Any]:
    result = _contract_probe(
        "services.kdo_system_testing_engine",
        (
            "KdoSystemTestingEngine",
            "ImmutableEvidenceLedger",
            "DurableRunQueue",
            "TEST_CATALOG",
            "_build_runners",
        ),
    )
    if result["status"] != PASSED:
        return result
    module = _load("services.kdo_system_testing_engine")
    catalog = tuple(getattr(module, "TEST_CATALOG"))
    runners = getattr(module, "_build_runners")()
    catalog_ids = [definition.test_id for definition in catalog]
    if len(set(catalog_ids)) != len(catalog_ids):
        return _outcome(FAILED, "catalog_duplicate_test_id")
    missing = sorted(set(catalog_ids) - set(runners))
    orphan = sorted(set(runners) - set(catalog_ids))
    if missing:
        return _outcome(FAILED, "catalog_runner_missing", missing=missing)
    if orphan:
        return _outcome(FAILED, "catalog_runner_orphaned", orphan=orphan)
    for definition in catalog:
        if definition.mutating != (definition.mode == "staging_mutation"):
            return _outcome(FAILED, "catalog_mutation_partition_violation", test_id=definition.test_id)
    engine_type = getattr(module, "KdoSystemTestingEngine")
    for method in (
        "enqueue_run",
        "execute_run",
        "certify",
        "readiness",
        "persistence_readiness",
        "certification_readiness",
        "run_diagnostics",
    ):
        if not hasattr(engine_type, method):
            return _outcome(FAILED, "engine_method_missing", method=method)
    return _outcome(
        PASSED,
        "catalog_and_runner_contract_complete",
        catalog_total=len(catalog),
        runner_total=len(runners),
    )


def probe_native_engines_integrations() -> dict[str, Any]:
    result = _contract_probe(
        "services.kdo_system_testing_integrations",
        ("SubsystemIntegrationAdapter",),
    )
    if result["status"] != PASSED:
        return result
    module = _load("services.kdo_system_testing_integrations")
    adapter_type = getattr(module, "SubsystemIntegrationAdapter")
    try:
        adapter = adapter_type.from_environment(environment="staging", environ={})
        summary = adapter.configuration_summary()
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "integration_adapter_probe_error",
            error=type(exc).__name__,
        )
    if summary.get("network_probe_performed"):
        return _outcome(FAILED, "configuration_summary_performed_network_probe")
    if not summary.get("not_configured"):
        return _outcome(FAILED, "unconfigured_targets_not_reported")
    if any(
        target in summary.get("configured", ())
        for target in summary.get("not_configured", ())
    ):
        return _outcome(FAILED, "target_reported_both_configured_and_not_configured")
    return _outcome(
        PASSED,
        "unconfigured_integrations_are_not_treated_as_passing",
        targets_total=summary.get("targets_total"),
        not_configured=len(summary.get("not_configured", ())),
    )


PRODUCTION_ENVIRONMENTS = {"production", "prod", "live"}


def _truthy(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _live_probes_enabled() -> bool:
    return _truthy(os.getenv("KDO_SYSTEM_TESTING_LIVE_PROBES"))


def _live_probe_environment_allowed() -> bool:
    environment = (
        os.getenv("KDO_ENVIRONMENT")
        or os.getenv("APP_ENV")
        or os.getenv("ENVIRONMENT")
        or "production"
    ).strip().lower()
    if environment in PRODUCTION_ENVIRONMENTS:
        return _truthy(os.getenv("KDO_SYSTEM_TESTING_ALLOW_PRODUCTION_READONLY"))
    return True


def _live_gate() -> dict[str, Any] | None:
    if not _live_probes_enabled():
        return _outcome(NOT_TESTED, "live_probes_disabled")
    if not _live_probe_environment_allowed():
        return _outcome(BLOCKED, "live_probe_blocked_in_production")
    return None


def _live_dsn() -> str:
    return (
        os.getenv("KDO_SYSTEM_TESTING_LIVE_DATABASE_URL", "").strip()
        or os.getenv("KDO_ST_DSN", "").strip()
    )


def probe_postgres_live() -> dict[str, Any]:
    """Read-only connectivity/schema/chain probe against a configured database.

    This proves the configured PostgreSQL target is reachable, migrated and
    readable. It does not prove recovery or schedule dispatch; those are covered
    by integration tests and are not inferred from this probe.
    """
    gate = _live_gate()
    if gate is not None:
        return gate
    dsn = _live_dsn()
    if not dsn:
        return _outcome(NOT_TESTED, "live_database_not_configured")
    from services.kdo_system_testing_store import PostgresTestingStore

    try:
        store = PostgresTestingStore(dsn)
        probe = store.probe()
        chain = store.evidence.verify_chain(
            tenant_id="__kdo_live_probe__", workspace_id="__kdo_live_probe__"
        )
        queue = store.queue.counts(
            tenant_id="__kdo_live_probe__", workspace_id="__kdo_live_probe__"
        )
    except Exception as exc:
        return _outcome(
            BLOCKED,
            "live_database_probe_unavailable",
            error=type(exc).__name__,
        )
    if not probe.get("reachable") or not probe.get("migrations_applied"):
        return _outcome(
            BLOCKED,
            "live_database_unreachable_or_unmigrated",
            reachable=bool(probe.get("reachable")),
            migrations_applied=bool(probe.get("migrations_applied")),
            missing_tables=list(probe.get("missing_tables") or ()),
        )
    if not chain.get("valid"):
        return _outcome(
            FAILED,
            "live_database_evidence_chain_invalid",
            reason=chain.get("reason"),
        )
    return _outcome(
        PASSED,
        "live_postgres_readonly_probe_passed",
        reachable=True,
        migrations_applied=True,
        missing_tables=[],
        evidence_chain_valid=True,
        queue_pending=int(queue.get("pending", 0)),
    )


def probe_workload_identity_live() -> dict[str, Any]:
    """Read-only agent-registry role/RLS probe against a configured database."""
    gate = _live_gate()
    if gate is not None:
        return gate
    dsn = (
        os.getenv("KDO_SYSTEM_TESTING_LIVE_DATABASE_URL", "").strip()
        or os.getenv("KDO_AGENT_REGISTRY_DATABASE_URL", "").strip()
    )
    workspace_id = (
        os.getenv("KDO_SYSTEM_TESTING_LIVE_WORKSPACE_ID", "").strip()
        or os.getenv("KDO_AGENT_REGISTRY_WORKSPACE_ID", "").strip()
    )
    if not dsn:
        return _outcome(NOT_TESTED, "live_agent_registry_database_not_configured")
    if not workspace_id:
        return _outcome(NOT_TESTED, "live_agent_registry_workspace_not_configured")
    from services.v71_19_agent_registry_postgres_repository import (
        PostgresAgentRegistryRepository,
        RegistryPersistenceUnavailable,
    )

    try:
        repository = PostgresAgentRegistryRepository(database_url=dsn)
        repository.verify(workspace_id)
        identities = repository.list_identities(workspace_id)
        permissions = repository.list_permissions(workspace_id)
    except RegistryPersistenceUnavailable as exc:
        return _outcome(
            BLOCKED,
            "live_agent_registry_least_privilege_check_failed",
            reason=str(exc)[:160],
        )
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "live_agent_registry_probe_error",
            error=type(exc).__name__,
        )
    return _outcome(
        PASSED,
        "live_agent_registry_readonly_probe_passed",
        identity_count=len(identities),
        permission_count=len(permissions),
    )


def probe_gateway_live() -> dict[str, Any]:
    """Bounded read-only HTTP probe against explicitly configured targets."""
    gate = _live_gate()
    if gate is not None:
        return gate
    from services.kdo_system_testing_integrations import SubsystemIntegrationAdapter

    environment = (
        os.getenv("KDO_ENVIRONMENT")
        or os.getenv("APP_ENV")
        or os.getenv("ENVIRONMENT")
        or "staging"
    )
    try:
        adapter = SubsystemIntegrationAdapter.from_environment(environment=environment)
        summary = adapter.configuration_summary()
    except Exception as exc:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "live_gateway_configuration_error",
            error=type(exc).__name__,
        )
    if not summary.get("configured"):
        return _outcome(NOT_TESTED, "no_live_gateway_targets_configured")
    report = adapter.probe_all()
    not_configured = list(summary.get("not_configured") or ())
    statuses = {
        str(item.get("target_id")): {
            "status": item.get("status"),
            "reason": item.get("reason"),
        }
        for item in report.get("targets", ())
        if item.get("configured")
    }
    values = [item["status"] for item in statuses.values()]
    if "FAIL" in values:
        return _outcome(
            FAILED,
            "live_gateway_target_failed",
            targets=statuses,
            not_configured=not_configured,
        )
    if "BLOCKED" in values:
        return _outcome(
            BLOCKED,
            "live_gateway_target_blocked",
            targets=statuses,
            not_configured=not_configured,
        )
    if any(value in {"INCONCLUSIVE", "NOT_TESTED"} for value in values):
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "live_gateway_target_inconclusive",
            targets=statuses,
            not_configured=not_configured,
        )
    if values and all(value == "PASS" for value in values):
        return _outcome(
            PASSED,
            "live_gateway_readonly_probe_passed",
            target_count=len(values),
            targets=statuses,
            not_configured=not_configured,
        )
    return _outcome(
        INSUFFICIENT_EVIDENCE,
        "live_gateway_no_configured_result",
        not_configured=not_configured,
    )


ADAPTERS: tuple[TestAdapterContract, ...] = (
    TestAdapterContract(
        "director.mission_admission",
        "director",
        "Director mission admission policy and evaluation",
        prerequisites=("director module importable",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "contract_symbols", "invariant_detail"),
        probe=probe_director_mission_admission,
    ),
    TestAdapterContract(
        "identity.agent_registry",
        "workload_identity",
        "Agent Registry persistence and workload identity fencing",
        prerequisites=("agent registry module importable",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "no_privileged_fallback"),
        probe=probe_workload_identity_agent_registry,
    ),
    TestAdapterContract(
        "swarm.worker_lifecycle",
        "swarm_runtime",
        "Swarm planning bounds and worker candidate validation",
        prerequisites=("swarm planning module importable",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "bound_invariants"),
        probe=probe_swarm_runtime_worker_lifecycle,
    ),
    TestAdapterContract(
        "kernel.execution_boundary",
        "action_kernel",
        "Action Kernel governed execution boundary",
        prerequisites=("action kernel importable",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "governance_predicate"),
        probe=probe_action_kernel_execution_boundary,
    ),
    TestAdapterContract(
        "gateway.api_contract",
        "gateway",
        "KCPG Gateway workflow and authenticated route contract",
        prerequisites=("gateway modules and testing routes importable",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "route_paths"),
        probe=probe_gateway_apis,
    ),
    TestAdapterContract(
        "database.persistence_recovery",
        "platform_database",
        "Durable schema, immutability triggers and evidence verification",
        prerequisites=("migration 229 present",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "migration_fragments", "tamper_detection"),
        probe=probe_database_persistence_recovery,
    ),
    TestAdapterContract(
        "integrations.native_engines",
        "native_engines",
        "Native engine integration discovery without false passes",
        prerequisites=("integration adapter importable",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "not_configured_targets"),
        probe=probe_native_engines_integrations,
    ),
    TestAdapterContract(
        "engine.contract_integrity",
        "system_testing_engine",
        "Catalog, runner coverage and engine capability contract",
        prerequisites=("system testing engine importable",),
        environment="any",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "catalog_total", "runner_total"),
        probe=probe_system_testing_engine_contract,
    ),
    TestAdapterContract(
        "database.postgres_live",
        "platform_database",
        "Configured PostgreSQL reachability, migration and chain probe",
        prerequisites=(
            "KDO_SYSTEM_TESTING_LIVE_PROBES=true",
            "KDO_SYSTEM_TESTING_LIVE_DATABASE_URL configured",
        ),
        environment="non_production",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "reachable", "migrations_applied", "chain_valid"),
        scope="integration",
        probe=probe_postgres_live,
    ),
    TestAdapterContract(
        "identity.agent_registry_live",
        "workload_identity",
        "Configured Agent Registry least-privilege and workspace read probe",
        prerequisites=(
            "KDO_SYSTEM_TESTING_LIVE_PROBES=true",
            "live registry database and workspace configured",
        ),
        environment="non_production",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "identity_count", "permission_count"),
        scope="integration",
        probe=probe_workload_identity_live,
    ),
    TestAdapterContract(
        "gateway.live_read_only",
        "gateway",
        "Configured gateway/backend bounded read-only HTTP probes",
        prerequisites=(
            "KDO_SYSTEM_TESTING_LIVE_PROBES=true",
            "KDO_SYSTEM_TESTING_TARGET_*_URL configured",
        ),
        environment="non_production",
        risk="low",
        permissions=("read_only",),
        timeout_seconds=30,
        cleanup="none",
        evidence=("adapter_outcome", "target_count", "targets"),
        scope="integration",
        probe=probe_gateway_live,
    ),
)

CONTRACT_ADAPTERS = tuple(adapter for adapter in ADAPTERS if adapter.scope == "contract")
LIVE_ADAPTERS = tuple(adapter for adapter in ADAPTERS if adapter.scope == "integration")
ADAPTER_BY_ID = {adapter.adapter_id: adapter for adapter in ADAPTERS}
COMPONENT_BY_ID = {component.component_id: component for component in COMPONENTS}

_DEPENDENCY_MODULE = {
    "director": "services.director.scheduled_mission_admission",
    "workload_identity": "services.v71_19_agent_registry_postgres_repository",
    "platform_database": "services.kdo_system_testing_store",
    "gateway": "services.kdo_engineering_gateway_workflow",
}


def validate_registry() -> dict[str, Any]:
    problems: list[str] = []
    if len(COMPONENT_BY_ID) != len(COMPONENTS):
        problems.append("duplicate_component_id")
    if len(ADAPTER_BY_ID) != len(ADAPTERS):
        problems.append("duplicate_adapter_id")
    for adapter in ADAPTERS:
        try:
            adapter.validate()
        except ValueError as exc:
            problems.append(str(exc))
        if adapter.component_id not in COMPONENT_BY_ID:
            problems.append(f"adapter_component_unknown:{adapter.adapter_id}")
    for component in COMPONENTS:
        if not any(
            adapter.component_id == component.component_id for adapter in ADAPTERS
        ):
            problems.append(f"component_without_adapter:{component.component_id}")
        for dependency in component.dependencies:
            if dependency not in COMPONENT_BY_ID:
                problems.append(
                    f"component_dependency_unknown:{component.component_id}:{dependency}"
                )
    return {
        "valid": not problems,
        "problems": problems,
        "components": len(COMPONENTS),
        "adapters": len(ADAPTERS),
    }


def discover() -> dict[str, Any]:
    validation = validate_registry()
    components = []
    for component in COMPONENTS:
        entry = component.to_dict()
        entry["adapters"] = [
            adapter.adapter_id
            for adapter in ADAPTERS
            if adapter.component_id == component.component_id
        ]
        entry["dependencies_available"] = {
            dependency: _module_available(_DEPENDENCY_MODULE.get(dependency, ""))
            for dependency in component.dependencies
        }
        components.append(entry)
    return {
        "scope": "whole_kdo_contract_registry",
        "live_integration_scope": "not_verified_by_registry_discovery",
        "live_probe_adapter_ids": [adapter.adapter_id for adapter in LIVE_ADAPTERS],
        "whole_kdo_live_verified": False,
        "validation": validation,
        "components": components,
        "adapters": [adapter.to_dict() for adapter in ADAPTERS],
        "outcome_semantics": {
            "missing_adapter_or_dependency": NOT_TESTED,
            "partial_contract": INSUFFICIENT_EVIDENCE,
            "only_observed_invariant": PASSED,
        },
    }


def run_adapter(adapter_id: str) -> dict[str, Any]:
    adapter = ADAPTER_BY_ID.get(adapter_id)
    if adapter is None:
        return _outcome(NOT_TESTED, "adapter_absent", adapter_id=adapter_id)
    try:
        result = adapter.probe()
    except Exception as exc:
        return _outcome(
            UNCERTAIN,
            "adapter_raised",
            adapter_id=adapter_id,
            error=type(exc).__name__,
        )
    if result.get("status") not in VALID_OUTCOMES:
        return _outcome(
            INSUFFICIENT_EVIDENCE,
            "adapter_returned_invalid_outcome",
            adapter_id=adapter_id,
        )
    result["adapter_id"] = adapter_id
    result["component_id"] = adapter.component_id
    result["scope"] = adapter.scope
    result["contract"] = adapter.to_dict()
    return result


def run_all_adapters(*, include_live: bool = False) -> dict[str, Any]:
    selected = ADAPTERS if include_live else CONTRACT_ADAPTERS
    results = [run_adapter(adapter.adapter_id) for adapter in selected]
    summary = {outcome: 0 for outcome in VALID_OUTCOMES}
    for result in results:
        summary[result["status"]] = summary.get(result["status"], 0) + 1
    return {
        "scope": (
            "whole_kdo_contract_and_live_adapters"
            if include_live
            else "whole_kdo_contract_adapters"
        ),
        "live_integration_included": include_live,
        "live_probe_adapter_ids": [adapter.adapter_id for adapter in LIVE_ADAPTERS],
        "whole_kdo_live_verified": False,
        "read_only": True,
        "mutation_performed": False,
        "results": results,
        "summary": summary,
        "components": len(COMPONENTS),
        "adapters": len(selected),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
