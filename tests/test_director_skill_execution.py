"""Execution tests: typed contracts, idempotency, deadlines, cancellation, handoff."""
from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest

from services.director.skills.contracts import (
    PLAN_UNSUPPORTED,
    SIDE_EFFECT_ADVISORY,
    SIDE_EFFECT_EXTERNAL_ACTION,
    SIDE_EFFECT_EXTERNAL_READ_ONLY,
    SIDE_EFFECT_READ_ONLY,
    SkillConstraints,
    SkillField,
    SkillIOSchema,
    SkillRequirement,
)
from services.director.skills.execution import SkillExecutionBlocked
from services.director.skills.service import SkillService
from tests.skill_support import FakeAdapter, FakeAdapterRegistry, tenant_manifest


def _service(*adapters: FakeAdapter) -> SkillService:
    return SkillService(adapter_registry=FakeAdapterRegistry(list(adapters)))


def _activate(service: SkillService, manifest) -> None:
    service.register_tenant_skill(manifest, workspace_id="ws-a", actor_id="op-a")
    service.transition_skill(
        manifest.skill_id,
        manifest.version,
        "ACTIVE",
        workspace_id="ws-a",
        actor_id="op-a",
        reason="contract test passed",
    )


@pytest.mark.asyncio
async def test_executes_real_in_process_output_eval():
    service = _service()
    plan = service.plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="quality.evaluate_output", task_id="t1", inputs={"content": "A complete sentence."}),),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "completed"
    result = record.step_results[0]
    assert result.status == "completed"
    assert result.output["grants_publish_authority"] is False
    assert record.publish_permitted is False


@pytest.mark.asyncio
async def test_native_execution_records_evidence_lineage():
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-2",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "completed"
    assert any(ref.startswith("fake:knowledge_base") for ref in record.evidence_refs)
    assert any(ref.startswith("skill-step:") for ref in record.evidence_refs)


@pytest.mark.asyncio
async def test_idempotent_replay_does_not_reinvoke():
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-3",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    first = await service.execute(plan, actor_id="op-a", idempotency_key="same", correlation_id="c1")
    second = await service.execute(plan, actor_id="op-a", idempotency_key="same", correlation_id="c1")
    assert first.execution_id == second.execution_id
    assert adapter.calls == 1


@pytest.mark.asyncio
async def test_input_schema_invalid_fails_without_invocation():
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-4",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    step = replace(plan.steps[0], inputs={})
    broken = replace(plan, steps=(step,))
    record = await service.execute(broken, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "failed"
    assert record.step_results[0].status == "failed"
    assert any("input_schema_invalid" in code for code in record.step_results[0].reason_codes)
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_output_schema_invalid_fails():
    manifest = tenant_manifest(
        skill_id="tenant.skill.output",
        capability="tenant.output",
        engine_id="fake_engine",
        outputs=SkillIOSchema(fields=(SkillField("score", "number", required=True),)),
    )
    adapter = FakeAdapter("fake_engine", "tenant.output")
    service = _service(adapter)
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-5",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.output", task_id="t1"),),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "failed"
    assert any("output_schema_invalid" in code for code in record.step_results[0].reason_codes)


@pytest.mark.asyncio
async def test_adapter_error_is_bounded_failure():
    manifest = tenant_manifest(skill_id="tenant.skill.error", capability="tenant.error", engine_id="fake_engine")
    adapter = FakeAdapter("fake_engine", "tenant.error", raise_error=ValueError("boom"))
    service = _service(adapter)
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-6",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.error", task_id="t1"),),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "failed"
    assert record.step_results[0].status == "failed"


@pytest.mark.asyncio
async def test_adapter_timeout_is_outcome_unknown_and_not_retried():
    manifest = tenant_manifest(
        skill_id="tenant.skill.timeout",
        capability="tenant.timeout",
        engine_id="fake_engine",
        timeout_seconds=0.01,
    )
    adapter = FakeAdapter("fake_engine", "tenant.timeout", delay_seconds=0.2)
    service = _service(adapter)
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-7",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.timeout", task_id="t1"),),
        budget_seconds=60,
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "outcome_unknown"
    assert record.step_results[0].status == "outcome_unknown"
    assert adapter.calls == 1


@pytest.mark.asyncio
async def test_cancellation_before_execution_marks_all_cancelled():
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-8",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    event = asyncio.Event()
    event.set()
    record = await service.execute(
        plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1", cancellation_event=event
    )
    assert record.status == "cancelled"
    assert all(result.status == "cancelled" for result in record.step_results)
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_governed_handoff_is_never_executed():
    service = _service()
    plan = service.plan(
        mission_id="mission-9",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(
                capability="publish.handoff",
                task_id="t1",
                inputs={"brand_id": "b1", "draft_ref": "draft:1"},
            ),
        ),
        constraints=SkillConstraints(
            allowed_side_effect_classes=(
                SIDE_EFFECT_ADVISORY,
                SIDE_EFFECT_READ_ONLY,
                SIDE_EFFECT_EXTERNAL_READ_ONLY,
                SIDE_EFFECT_EXTERNAL_ACTION,
            )
        ),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "blocked"
    assert record.step_results[0].status == "handoff_required"
    assert record.publish_permitted is False


@pytest.mark.asyncio
async def test_authority_escalation_is_blocked():
    manifest = tenant_manifest(skill_id="tenant.skill.authority", capability="tenant.authority", engine_id="fake_engine")
    adapter = FakeAdapter("fake_engine", "tenant.authority", authority="granted")
    service = _service(adapter)
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-10",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.authority", task_id="t1"),),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "failed"
    assert record.publish_permitted is False


@pytest.mark.asyncio
async def test_workspace_isolation_prevents_execution():
    manifest = tenant_manifest(skill_id="tenant.skill.iso", capability="tenant.iso", engine_id="fake_engine")
    adapter = FakeAdapter("fake_engine", "tenant.iso")
    service = _service(adapter)
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-11",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.iso", task_id="t1"),),
    )
    foreign = replace(plan, workspace_id="ws-b")
    record = await service.execute(foreign, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "failed"
    assert record.step_results[0].status == "failed"
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_native_invocation_is_bound_to_the_mission_task():
    seen: list[str] = []

    class TaskRecordingAdapter(FakeAdapter):
        async def invoke(self, context):
            seen.append(context.task_id)
            return await super().invoke(context)

    manifest = tenant_manifest(skill_id="tenant.skill.bound", capability="tenant.bound", engine_id="fake_engine")
    service = _service(TaskRecordingAdapter("fake_engine", "tenant.bound"))
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-bound",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.bound", task_id="mission-task-7"),),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "completed"
    assert seen == ["mission-task-7"]


@pytest.mark.asyncio
async def test_skill_disabled_after_planning_is_not_invoked():
    manifest = tenant_manifest(skill_id="tenant.skill.stale", capability="tenant.stale", engine_id="fake_engine")
    adapter = FakeAdapter("fake_engine", "tenant.stale")
    service = _service(adapter)
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-stale",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.stale", task_id="t1"),),
    )
    service.transition_skill(
        manifest.skill_id,
        manifest.version,
        "DISABLED",
        workspace_id="ws-a",
        actor_id="op-a",
        reason="operator disabled after planning",
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "failed"
    assert record.step_results[0].reason_codes == ("skill_not_active:DISABLED",)
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_unreadable_adapter_catalogue_blocks_native_planning():
    class BrokenCatalogue(FakeAdapterRegistry):
        def describe(self):
            raise RuntimeError("catalogue_unavailable")

    manifest = tenant_manifest(skill_id="tenant.skill.catalogue", capability="tenant.catalogue", engine_id="fake_engine")
    service = SkillService(
        adapter_registry=BrokenCatalogue([FakeAdapter("fake_engine", "tenant.catalogue")])
    )
    _activate(service, manifest)
    plan = service.plan(
        mission_id="mission-catalogue",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="tenant.catalogue", task_id="t1"),),
    )
    assert plan.status in ("BLOCKED", "UNSUPPORTED")
    assert plan.steps == ()
    assert any(gap.kind == "skill_binding_unavailable" for gap in plan.gaps)


@pytest.mark.asyncio
async def test_blocked_plan_cannot_execute():
    service = _service()
    plan = service.plan(
        mission_id="mission-12",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="missing.capability", task_id="t1"),),
    )
    assert plan.status == PLAN_UNSUPPORTED
    with pytest.raises(SkillExecutionBlocked):
        await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")


@pytest.mark.asyncio
async def test_independent_steps_run_in_one_parallel_group():
    adapter_a = FakeAdapter("parallel_a", "parallel.a")
    adapter_b = FakeAdapter("parallel_b", "parallel.b")
    service = _service(adapter_a, adapter_b)
    _activate(
        service,
        tenant_manifest(skill_id="tenant.parallel.a", capability="parallel.a", engine_id="parallel_a"),
    )
    _activate(
        service,
        tenant_manifest(skill_id="tenant.parallel.b", capability="parallel.b", engine_id="parallel_b"),
    )
    plan = service.plan(
        mission_id="mission-parallel",
        workspace_id="ws-a",
        requirements=(
            SkillRequirement(capability="parallel.a", task_id="t1"),
            SkillRequirement(capability="parallel.b", task_id="t2"),
        ),
    )
    assert len(plan.order) == 1
    assert len(plan.order[0]) == 2
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "completed"
    assert {result.capability for result in record.step_results} == {"parallel.a", "parallel.b"}
