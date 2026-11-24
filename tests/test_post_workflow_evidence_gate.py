import asyncio
from types import SimpleNamespace

import pytest

from services.content_evidence import (
    validate_caption_evidence,
    validate_editorial_specificity,
)
from workflows.base import StepFailure
from workflows.post_workflow import KnowledgeContextStep, PublishStep, ValidateContentStep


def _brand():
    return SimpleNamespace(
        id="brand-test",
        name="Test Brand",
        workspace_id="workspace-test",
        audience_description="People interested in practical technology",
        custom_style_guide="Address the selected topic directly.",
    )


def _approved_policy():
    return SimpleNamespace(
        is_approved=True,
        status=SimpleNamespace(value="approved"),
        error_messages=[],
        to_dict=lambda: {"status": "approved", "approved": True},
    )


def _approved_semantic():
    return {
        "approved": True,
        "status": "approved",
        "reason": "topic and brand aligned; claims supported",
        "claims": [],
        "supporting_source_ids": [],
        "scores": {
            "claim_coverage": 1.0,
            "brand_relevance": 0.9,
            "originality": 0.9,
            "audience_value": 0.9,
            "genericity": 0.1,
        },
        "rationale": "The post directly addresses its selected topic.",
        "improvements": [],
    }


def test_editorial_specificity_rejects_template_heavy_copy():
    caption = (
        "In today's digital world, it is important to understand the topic. "
        "Let's dive deep into the details. In conclusion, this is a game-changer."
    )
    assert validate_editorial_specificity(caption)[0] is False


def test_specific_editorial_caption_passes_style_lint():
    caption = (
        "A cache stampede happens when many requests miss the same expired key "
        "and all hit the origin together. A short per-key refresh lock can "
        "coalesce that work. Which failure mode is hardest to observe in your stack?"
    )
    assert validate_editorial_specificity(caption)[0] is True


def test_quantified_claim_without_verified_evidence_is_rejected():
    ok, reason, sources = validate_caption_evidence(
        "The rollout reduced latency by 95%.", [],
    )
    assert ok is False
    assert "verified KB source" in reason
    assert sources == []


def test_quantified_claim_requires_matching_verified_source():
    evidence = [{
        "source_id": "kb-rollout-1",
        "text": "The rollout reduced latency by 95%.",
        "metadata": {"verified": True},
    }]
    ok, _, sources = validate_caption_evidence(
        "The rollout reduced latency by 95%.", evidence,
    )
    assert ok is True
    assert sources == ["kb-rollout-1"]


def test_unverified_source_cannot_support_quantified_claim():
    evidence = [{
        "source_id": "kb-rollout-unverified",
        "text": "The rollout reduced latency by 95%.",
        "metadata": {"verified": False},
    }]
    assert validate_caption_evidence(
        "The rollout reduced latency by 95%.", evidence,
    )[0] is False


def test_non_empirical_reflection_does_not_need_metric_evidence():
    ok, reason, sources = validate_caption_evidence(
        "Take a moment to encourage someone today. A little kindness matters.",
        [],
    )
    assert ok is True
    assert reason == "no empirical performance claim detected"
    assert sources == []


def test_knowledge_context_fails_closed_without_repository():
    step = KnowledgeContextStep(_brand(), knowledge_repo=None)
    with pytest.raises(StepFailure, match="Knowledge repository is unavailable"):
        asyncio.run(step.async_run({"topic": "Caching"}))


def test_knowledge_context_accepts_empty_verified_result(monkeypatch):
    import services.knowledge_base as knowledge_base

    class EmptyKnowledgeBase:
        def __init__(self, **kwargs):
            pass

        async def initialize(self):
            return None

        async def search(self, topic, top_k=3):
            return []

    monkeypatch.setattr(knowledge_base, "KnowledgeBase", EmptyKnowledgeBase)
    context = {"topic": "Caching"}
    result = asyncio.run(KnowledgeContextStep(_brand(), object()).async_run(context))
    assert result == []
    assert context["knowledge_evidence"] == []
    assert context["knowledge_context"] == ""


def test_validate_content_step_requires_policy_and_semantic_approval():
    class Validator:
        async def validate(self, **kwargs):
            return _approved_policy()

    class Reviewer:
        async def review(self, **kwargs):
            assert kwargs["topic"] == "Caching"
            return _approved_semantic()

    context = {
        "caption": "A cache stampede sends concurrent misses to the origin. "
                   "A per-key refresh lock can coalesce requests.",
        "topic": "Cache stampede prevention",
        "content_result": {},
        "brand": _brand(),
        "knowledge_evidence": [],
    }
    result = asyncio.run(ValidateContentStep(
        validator=Validator(), semantic_reviewer=Reviewer(),
    ).async_run(context))
    assert result["status"] == "approved"
    assert context["content_review_status"] == "approved"
    assert context["evidence_validation"]["ok"] is True
    assert context["semantic_review"]["approved"] is True


def test_validate_content_step_fails_closed_when_reviewer_unavailable():
    class Validator:
        async def validate(self, **kwargs):
            return _approved_policy()

    step = ValidateContentStep(validator=Validator(), semantic_reviewer=None)
    with pytest.raises(Exception, match="semantic reviewer is unavailable"):
        asyncio.run(step.async_run({
            "caption": "A useful caption about the selected topic.",
            "topic": "Caching",
            "content_result": {},
            "brand": _brand(),
        }))


def test_publish_step_rejects_missing_review_receipts():
    step = PublishStep(registry=object(), brand=_brand())
    with pytest.raises(StepFailure, match="content review did not approve") as exc:
        asyncio.run(step.async_run({"caption": "A caption"}))
    assert exc.value.code == "publish_validation_not_approved"
