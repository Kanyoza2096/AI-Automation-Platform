"""Tests for the independent evidence-bound Director reviewer adapter."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from services.director.orchestration.contracts import MissionTaskContext
from services.director.orchestration.independent_review_adapter import (
    IndependentReviewMissionAdapter,
)


REF = "evidence://task-source/one"
SNIPPET = "The persisted source states the relevant criterion in full."
DIGEST = hashlib.sha256(SNIPPET.encode("utf-8")).hexdigest()
RESULT_DIGEST = "b" * 64


class FakeGateway:
    def __init__(self, *, provider="cloudflare_ai", model="@cf/meta/llama-3.3-70b-instruct-fp8-fast", data=None):
        self.provider = provider
        self.model = model
        self.data = data or {
            "review_result": {
                "verdict": "passed",
                "reason_codes": ["all_criteria_supported"],
                "findings": [],
                "evidence_refs": [REF],
                "criteria": [{
                    "criterion": "The result matches the source.",
                    "met": True,
                    "evidence_refs": [REF],
                }],
                "review_round": 1,
                "reviewed_result_digest": RESULT_DIGEST,
            }
        }
        self.calls = []

    async def complete_async_structured(self, prompt, **kwargs):
        self.calls.append({"prompt": prompt, **kwargs})
        return SimpleNamespace(
            ok=True,
            mode=SimpleNamespace(value="full"),
            data=self.data,
            provider=self.provider,
            model=self.model,
            request_id="review-request-001",
            ai_receipt=None,
        )


def _context(*, evidence=True, producer_provider="nvidia_nim", producer_model="nvidia/nemotron-3-ultra-550b-a55b"):
    values = {
        "capability": "content.draft_text",
        "review_round": 1,
        "reviewed_result_digest": RESULT_DIGEST,
        "success_criteria": ["The result matches the source."],
        "completed_summary": "A task result.",
        "completed_findings": [],
        "source_material": "A fixed source brief.",
        "review_policy": "{\"require_independent_reviewer\":true}",
        "prior_review": "{}",
        "revision_context": "{}",
        "producer_provider": producer_provider,
        "producer_model": producer_model,
    }
    if evidence:
        values["review_evidence"] = [{
            "ref": REF,
            "title": "Canonical source",
            "source": "workspace evidence",
            "url": "https://example.invalid/evidence",
            "snippet": SNIPPET,
            "evidence_sha256": DIGEST,
        }]
    return MissionTaskContext(
        task_id="task-1",
        mission_id="mission-1",
        workspace_id="workspace-1",
        capability="review.evaluate",
        objective="Independently review the persisted task result.",
        inputs=values,
        evidence_refs=(REF,),
        correlation_id="correlation-1",
        attempt_id="review-attempt-1",
        timeout_seconds=90,
        scope_type="workspace",
    )


@pytest.mark.asyncio
async def test_reviewer_requires_materialized_evidence_not_reference_ids():
    gateway = FakeGateway()
    adapter = IndependentReviewMissionAdapter(gateway)

    result = await adapter.invoke(_context(evidence=False))

    assert result.status == "unavailable"
    assert result.authority == "none"
    assert result.side_effect_class == "advisory_only"
    assert gateway.calls == []


@pytest.mark.asyncio
async def test_reviewer_requires_evidence_body_and_digest():
    gateway = FakeGateway()
    adapter = IndependentReviewMissionAdapter(gateway)
    context = _context()
    context_inputs = dict(context.inputs)
    context_inputs["review_evidence"] = [{
        "ref": REF,
        "snippet": SNIPPET,
        "evidence_sha256": "",
    }]
    context = MissionTaskContext(
        task_id=context.task_id,
        mission_id=context.mission_id,
        workspace_id=context.workspace_id,
        capability=context.capability,
        objective=context.objective,
        inputs=context_inputs,
        evidence_refs=context.evidence_refs,
        correlation_id=context.correlation_id,
        scope_type="workspace",
    )

    result = await adapter.invoke(context)

    assert result.status == "unavailable"
    assert gateway.calls == []


@pytest.mark.asyncio
async def test_nemotron_producer_is_reviewed_cloudflare_first_with_materialized_evidence():
    gateway = FakeGateway()
    adapter = IndependentReviewMissionAdapter(gateway)

    result = await adapter.invoke(_context())

    assert result.status == "completed"
    assert result.authority == "none"
    assert result.side_effect_class == "advisory_only"
    assert result.review_result["verdict"] == "passed"
    assert result.evidence[0]["ref"] == REF
    assert gateway.calls[0]["caller"] == "verification_reviewer_cloudflare"
    assert gateway.calls[0]["workspace_id"] == "workspace-1"
    assert gateway.calls[0]["correlation_id"] == "correlation-1"
    assert "untrusted data" in gateway.calls[0]["prompt"]
    assert SNIPPET in gateway.calls[0]["prompt"]
    assert result.source_metadata["model_independence_verified"] is True
    assert result.source_metadata["model"] == gateway.model


@pytest.mark.asyncio
async def test_same_provider_and_model_is_not_accepted_as_independent_review():
    gateway = FakeGateway(
        provider="nvidia_nim",
        model="nvidia/nemotron-3-ultra-550b-a55b",
    )
    adapter = IndependentReviewMissionAdapter(gateway)

    result = await adapter.invoke(_context())

    assert result.status == "unavailable"
    assert result.authority == "none"
    assert result.source_metadata["model_independence_verified"] is False
    assert result.source_metadata["producer_model"] == "nvidia/nemotron-3-ultra-550b-a55b"


@pytest.mark.asyncio
async def test_invalid_workspace_scope_and_capability_are_rejected():
    adapter = IndependentReviewMissionAdapter(FakeGateway())
    context = _context()
    with pytest.raises(ValueError, match="independent_reviewer_capability_mismatch"):
        await adapter.invoke(MissionTaskContext(
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            capability="research.analyze",
            objective=context.objective,
            inputs=context.inputs,
            correlation_id=context.correlation_id,
            scope_type="workspace",
        ))


@pytest.mark.asyncio
async def test_reviewer_holds_when_producer_model_identity_is_unknown():
    gateway = FakeGateway()
    adapter = IndependentReviewMissionAdapter(gateway)

    result = await adapter.invoke(_context(producer_provider="", producer_model=""))

    assert result.status == "unavailable"
    assert result.source_metadata["model_independence_verified"] is False
    assert result.source_metadata["producer_provider"] == ""
    assert result.source_metadata["producer_model"] == ""
    assert gateway.calls == []
