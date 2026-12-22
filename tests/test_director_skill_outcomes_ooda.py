"""Outcome ledger tests: advisory learning, no publish authority, isolation."""
from __future__ import annotations

import pytest

from services.director.skills.contracts import SkillContractError, SkillOutcome, SkillRequirement
from services.director.skills.outcomes import SkillOutcomeLedger
from services.director.skills.service import SkillService
from tests.skill_support import FakeAdapter, FakeAdapterRegistry


def _service(adapter: FakeAdapter) -> SkillService:
    return SkillService(adapter_registry=FakeAdapterRegistry([adapter]))


@pytest.mark.asyncio
async def test_outcomes_are_workspace_scoped_and_advisory():
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-1",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    outcomes = service.outcomes("ws-a")
    assert outcomes
    assert all(item.advisory_only is True for item in outcomes)
    assert all(item.verified is False for item in outcomes)
    assert all(item.grants_publish_authority is False for item in outcomes)
    assert service.outcomes("ws-b") == ()

    signals = service.signals("ws-a")
    assert signals
    payload = signals[0].to_dict()
    assert payload["advisory_only"] is True
    assert payload["verified"] is False
    assert payload["grants_publish_authority"] is False
    assert payload["admissible_for_ooda"] is False
    assert all(ref.startswith("sha256:") for ref in payload["evidence_ref_hashes"])


@pytest.mark.asyncio
async def test_selection_hint_is_advisory():
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-2",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    hint = service.selection_hint("ws-a", "knowledge.retrieve_brand_material")
    assert hint["samples"] == 1
    assert hint["mean_value"] == 1.0
    assert hint["advisory_only"] is True
    assert hint["verified"] is False
    assert hint["grants_publish_authority"] is False


@pytest.mark.asyncio
async def test_ooda_candidate_is_explicitly_inadmissible():
    adapter = FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material")
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-3",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    signal = service.signals("ws-a")[0]
    candidate = service.ledger.to_ooda_candidate(signal)
    assert candidate["ooda_candidate"] is True
    assert candidate["admissible_for_ooda"] is False
    assert candidate["requires"] == "independent signed verifier per WP-04"


@pytest.mark.asyncio
async def test_failed_execution_records_zero_value():
    adapter = FakeAdapter(
        "knowledge_base",
        "knowledge.retrieve_brand_material",
        raise_error=ValueError("boom"),
    )
    service = _service(adapter)
    plan = service.plan(
        mission_id="mission-4",
        workspace_id="ws-a",
        requirements=(SkillRequirement(capability="knowledge.retrieve_brand_material", task_id="t1", inputs={"brand_id": "b1"}),),
    )
    record = await service.execute(plan, actor_id="op-a", idempotency_key="k1", correlation_id="c1")
    assert record.status == "failed"
    outcomes = service.outcomes("ws-a")
    assert outcomes[0].value == 0.0
    assert outcomes[0].status == "failed"


def test_outcome_contract_rejects_verification_or_publish_authority():
    with pytest.raises(SkillContractError):
        SkillOutcome(
            outcome_id="outcome-1",
            workspace_id="ws-a",
            mission_id="mission-1",
            plan_id="plan-1",
            execution_id="exec-1",
            capability="knowledge.retrieve_brand_material",
            skill_id="kdo.skill.knowledge.brand_retrieval",
            skill_version="1.0.0",
            status="completed",
            value=1.0,
            evidence_refs=("e",),
            verified=True,
        )


def test_ledger_requires_workspace_scope():
    ledger = SkillOutcomeLedger()
    with pytest.raises(ValueError):
        ledger.outcomes("")
    with pytest.raises(ValueError):
        ledger.bounded_signals("")
    with pytest.raises(ValueError):
        ledger.selection_hint("ws-a", "")
