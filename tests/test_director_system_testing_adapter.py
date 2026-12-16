import asyncio
import pytest

from services.director.orchestration.contracts import MissionTaskContext
from services.director.orchestration.registry_factory import build_default_adapter_registry
from services.director.orchestration.system_testing_adapter import KdoSystemTestingMissionAdapter
from services.kdo_system_testing_engine import (
    MODE_READ_ONLY,
    MUTATE_SCOPE,
    SUITE_WHOLE,
    SystemTestingError,
    TestingPrincipal,
)


def context(**overrides):
    values = {
        "task_id": "task-1",
        "mission_id": "mission-1",
        "workspace_id": "workspace-1",
        "capability": "system.verify.read_only",
        "objective": "Run the whole KDO read-only verification suite",
        "inputs": {},
        "correlation_id": "corr-1",
        "attempt_id": "attempt-1",
    }
    values.update(overrides)
    return MissionTaskContext(**values)


def principal_factory(ctx):
    return TestingPrincipal(
        tenant_id="tenant-1",
        workspace_id=ctx.workspace_id,
        actor_id="director-system-testing",
        role="operator",
        scopes=(MUTATE_SCOPE,),
    )


class FakeEngine:
    def __init__(self, *, initial_status="pending", result=None):
        self.initial_status = initial_status
        self.initial_result = result
        self.enqueue_args = None
        self.execute_args = None

    def enqueue_run(self, principal, **kwargs):
        self.enqueue_args = (principal, kwargs)
        return {
            "run": {
                "run_id": "run-1",
                "status": self.initial_status,
                "result": self.initial_result,
            }
        }

    def execute_run(self, principal, run_id, **kwargs):
        self.execute_args = (principal, run_id, kwargs)
        return {
            "run_id": run_id,
            "run_status": "failed",
            "total": 3,
            "failed": 1,
            "results": [
                {"test_id": "health.live", "status": "passed", "detail": "ok"},
                {"test_id": "director.auth", "status": "failed", "detail": "missing scoped grant"},
                {"test_id": "evidence.chain", "status": "passed", "detail": "ok"},
            ],
            "evidence_refs": [
                {"ref": "kdo.testing.evidence:ev-1"},
                {"ref": "kdo.testing.evidence:ev-2"},
            ],
        }


def test_adapter_runs_only_read_only_suite_and_returns_task_scoped_evidence():
    engine = FakeEngine()
    adapter = KdoSystemTestingMissionAdapter(
        engine=engine,
        principal_factory=principal_factory,
    )

    result = asyncio.run(adapter.invoke(context()))

    principal, enqueue = engine.enqueue_args
    assert principal.workspace_id == "workspace-1"
    assert principal.scopes == (MUTATE_SCOPE,)
    assert enqueue["mode"] == MODE_READ_ONLY
    assert enqueue["suite"] == SUITE_WHOLE
    assert enqueue["max_attempts"] == 1
    assert enqueue["mission_id"] == "mission-1"
    assert enqueue["task_id"] == "task-1"
    assert engine.execute_args[1] == "run-1"
    assert result.status == "completed"  # The suite ran; an assertion failed.
    assert result.authority == "none"
    assert result.side_effect_class == "internal_record"
    assert result.source_metadata["passed"] is False
    assert result.findings == ["director.auth: missing scoped grant"]
    assert [item["ref"] for item in result.evidence] == [
        "kdo.testing.evidence:ev-1",
        "kdo.testing.evidence:ev-2",
    ]


def test_adapter_reuses_persisted_terminal_result_without_reexecuting():
    persisted = {
        "run_id": "run-1",
        "run_status": "failed",
        "total": 1,
        "failed": 1,
        "results": [{"test_id": "x", "status": "failed", "detail": "failed"}],
        "evidence_refs": [{"ref": "kdo.testing.evidence:ev-replay"}],
    }
    engine = FakeEngine(initial_status="failed", result=persisted)
    adapter = KdoSystemTestingMissionAdapter(
        engine=engine,
        principal_factory=principal_factory,
    )

    result = asyncio.run(adapter.invoke(context()))

    assert engine.execute_args is None
    assert result.evidence == [{"ref": "kdo.testing.evidence:ev-replay"}]


def test_adapter_rejects_wrong_workspace_principal_before_queue_access():
    engine = FakeEngine()
    adapter = KdoSystemTestingMissionAdapter(
        engine=engine,
        principal_factory=lambda ctx: TestingPrincipal(
            tenant_id="tenant-1",
            workspace_id="workspace-other",
            actor_id="director-system-testing",
            role="operator",
            scopes=(MUTATE_SCOPE,),
        ),
    )

    with pytest.raises(ValueError, match="principal_workspace_mismatch"):
        asyncio.run(adapter.invoke(context()))

    assert engine.enqueue_args is None


def test_adapter_rejects_incomplete_tenant_identity_before_queue_access():
    engine = FakeEngine()
    adapter = KdoSystemTestingMissionAdapter(
        engine=engine,
        principal_factory=lambda ctx: TestingPrincipal(
            tenant_id="",
            workspace_id=ctx.workspace_id,
            actor_id="director-system-testing",
            role="operator",
            scopes=(MUTATE_SCOPE,),
        ),
    )

    with pytest.raises(ValueError, match="principal_identity_incomplete"):
        asyncio.run(adapter.invoke(context()))

    assert engine.enqueue_args is None


def test_adapter_rejects_certification_or_extra_scopes():
    engine = FakeEngine()
    adapter = KdoSystemTestingMissionAdapter(
        engine=engine,
        principal_factory=lambda ctx: TestingPrincipal(
            tenant_id="tenant-1",
            workspace_id=ctx.workspace_id,
            actor_id="director-system-testing",
            role="operator",
            scopes=(MUTATE_SCOPE, "kdo.testing.certify"),
        ),
    )

    with pytest.raises(ValueError, match="internal_queue_scope_required"):
        asyncio.run(adapter.invoke(context()))

    assert engine.enqueue_args is None


def test_adapter_requires_attempt_identity_and_rejects_platform_scope():
    engine = FakeEngine()
    adapter = KdoSystemTestingMissionAdapter(
        engine=engine,
        principal_factory=principal_factory,
    )

    with pytest.raises(ValueError, match="attempt_identity_required"):
        asyncio.run(adapter.invoke(context(attempt_id="")))

    with pytest.raises(ValueError, match="workspace_scope"):
        asyncio.run(adapter.invoke(context(scope_type="platform", workspace_id=None)))

    assert engine.enqueue_args is None


def test_adapter_rejects_untrusted_evidence_reference_scheme():
    class InvalidEvidenceEngine(FakeEngine):
        def execute_run(self, principal, run_id, **kwargs):
            return {
                "run_id": run_id,
                "run_status": "succeeded",
                "total": 1,
                "failed": 0,
                "results": [{"test_id": "x", "status": "passed"}],
                "evidence_refs": [{"ref": "https://attacker.invalid/evidence"}],
            }

    adapter = KdoSystemTestingMissionAdapter(
        engine=InvalidEvidenceEngine(),
        principal_factory=principal_factory,
    )

    with pytest.raises(SystemTestingError, match="evidence_ref_invalid"):
        asyncio.run(adapter.invoke(context()))


def test_registry_registers_system_testing_only_when_both_trust_adapters_are_injected():
    class Store:
        def brand_belongs_to_workspace(self, brand_id, workspace_id):
            return True

    engine = FakeEngine()
    default_registry = build_default_adapter_registry(director_store=Store())
    assert "kdo_system_testing" not in {
        item["engine_id"] for item in default_registry.describe()
    }

    enabled_registry = build_default_adapter_registry(
        director_store=Store(),
        system_testing_engine=engine,
        system_testing_principal_factory=principal_factory,
    )
    assert "kdo_system_testing" in {
        item["engine_id"] for item in enabled_registry.describe()
    }
    assert enabled_registry.manifest_for("kdo_system_testing").side_effect_class == "internal_write"

    with pytest.raises(ValueError, match="must_be_configured_together"):
        build_default_adapter_registry(
            director_store=Store(),
            system_testing_engine=engine,
        )
