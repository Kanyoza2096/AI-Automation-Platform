import asyncio
from types import SimpleNamespace

import pytest

from core.errors import AIValidationError
from workflows.post_workflow import (
    PostPreviewWorkflow,
    PreviewGenerateContentStep,
    PreviewPostStep,
    ValidateContentStep,
)


def _brand():
    return SimpleNamespace(
        id="brand-preview",
        name="Preview Brand",
        workspace_id="workspace-preview",
        platform="facebook",
        audience_description="Readers interested in practical engineering",
    )


def _approved_policy():
    return SimpleNamespace(
        is_approved=True,
        status=SimpleNamespace(value="approved"),
        to_dict=lambda: {"approved": True, "status": "approved"},
    )


def _approved_review():
    return {
        "approved": True,
        "status": "approved",
        "reason": "caption is specific and supported",
        "claims": [],
        "supporting_source_ids": [],
        "scores": {},
        "rationale": "Useful and relevant.",
        "improvements": [],
    }


def test_preview_workflow_has_no_publish_media_analytics_or_event_steps():
    workflow = PostPreviewWorkflow(
        content_engine=object(),
        brand=_brand(),
        ai_profile=object(),
        content_validator=object(),
        knowledge_repo=object(),
        prompt_builder=object(),
        semantic_reviewer=object(),
    )
    names = [step.name for step in workflow._steps]
    assert names == [
        "select_topic",
        "knowledge_context",
        "generate_preview_content",
        "validate_content",
        "preview_post",
    ]
    assert not any(name in names for name in ("render_image", "publish", "record_analytics", "emit_event"))


def test_preview_generation_uses_text_gateway_without_full_publish_engine(monkeypatch):
    calls = {}

    class Engine:
        @staticmethod
        def _prefers_free_form(_brand, _profile):
            return True

        def _llm_generate_text(self, prompt, **kwargs):
            calls["llm"] = {"prompt": prompt, **kwargs}
            return (
                "Kruskal's algorithm adds the lightest edge that joins two components. "
                "A disjoint-set structure helps reject cycle-forming edges. "
                "Which invariant should the implementation check first?",
                "full",
            )

        async def _generate_structured_content(self, **kwargs):
            raise AssertionError("free-form preview must not use structured generation")

        async def generate_post(self, **kwargs):
            raise AssertionError("preview must not call the image/persistence-capable generate_post path")

    class PromptBuilder:
        def build_post_prompt(self, **kwargs):
            calls["prompt_builder"] = kwargs
            return "Grounded text-only preview prompt"

    brand = _brand()
    step = PreviewGenerateContentStep(
        Engine(), brand, object(), PromptBuilder(),
    )
    context = {
        "brand": brand,
        "workspace_id": brand.workspace_id,
        "topic": "Kruskal's algorithm",
        "platform": "facebook",
        "knowledge_context": "Verified conceptual context",
    }
    output = asyncio.run(step.async_run(context))

    assert output["caption_chars"] > 0
    assert context["preview_mode"] is True
    assert context["content_result"]["caption"] == context["caption"]
    assert context["generation_mode"] == "full"
    assert calls["prompt_builder"]["structured"] is False
    assert calls["llm"]["workspace_id"] == brand.workspace_id
    assert "image_bytes" not in context
    assert "publish_result" not in context


def test_preview_policy_validation_does_not_require_media():
    calls = {}

    class Validator:
        async def validate(self, **kwargs):
            calls.update(kwargs)
            return _approved_policy()

    class Reviewer:
        async def review(self, **kwargs):
            return _approved_review()

    caption = (
        "Kruskal's algorithm adds the lightest edge joining two components, "
        "while a disjoint-set structure prevents cycles. Which invariant should "
        "a graph implementation check before accepting the edge?"
    )
    context = {
        "brand": _brand(),
        "topic": "Kruskal's algorithm",
        "caption": caption,
        "content_result": {"title": "Kruskal's algorithm", "hashtags": []},
        "knowledge_evidence": [],
        "recent_posts": [],
        "platform": "facebook",
        "preview_mode": True,
    }
    result = asyncio.run(ValidateContentStep(
        validator=Validator(),
        semantic_reviewer=Reviewer(),
        require_media=False,
    ).async_run(context))

    assert result["approved"] is True
    assert calls["require_media"] is False
    assert calls["content"]["media_required"] is False


def test_preview_semantic_rejection_does_not_trigger_repair():
    calls = []

    class Validator:
        async def validate(self, **kwargs):
            return _approved_policy()

    class Reviewer:
        async def review(self, **kwargs):
            return {
                "approved": False,
                "status": "reject",
                "reason": "unsupported claims",
                "claims": [],
                "supporting_source_ids": [],
                "scores": {},
                "rationale": "Rejected.",
                "improvements": [],
            }

    class Engine:
        async def generate_post(self, **kwargs):
            calls.append(kwargs)
            raise AssertionError("preview repair must not call generate_post")

    caption = (
        "Kruskal's algorithm adds the lightest edge joining two components, "
        "while a disjoint-set structure prevents cycles. Which invariant should "
        "a graph implementation check before accepting the edge?"
    )
    context = {
        "brand": _brand(),
        "topic": "Kruskal's algorithm",
        "caption": caption,
        "content_result": {"title": "Kruskal's algorithm", "hashtags": []},
        "knowledge_evidence": [],
        "recent_posts": [],
        "platform": "facebook",
        "preview_mode": True,
        "base_prompt": "original prompt",
    }
    with pytest.raises(AIValidationError, match="preview is blocked without repair"):
        asyncio.run(ValidateContentStep(
            validator=Validator(),
            semantic_reviewer=Reviewer(),
            content_engine=Engine(),
            require_media=False,
        ).async_run(context))
    assert calls == []


def test_preview_artifact_is_explicitly_non_publishable():
    context = {
        "content_review_status": "approved",
        "topic": "Kruskal's algorithm",
        "category": "Algorithms",
        "platform": "facebook",
        "caption": "A specific reviewed caption.",
        "validation_result": _approved_policy(),
        "evidence_validation": {"ok": True, "supporting_source_ids": []},
        "semantic_review": _approved_review(),
        "knowledge_evidence": [
            {"source_id": "kb-1", "metadata": {"title": "Kruskal's algorithm", "verified": True}},
        ],
    }
    preview = asyncio.run(PreviewPostStep().async_run(context))
    assert preview["mode"] == "preview_only"
    assert preview["publishable"] is False
    assert preview["publish_attempted"] is False
    assert preview["evidence_sources"] == [{"source_id": "kb-1", "title": "Kruskal's algorithm"}]
    assert "image_bytes" not in preview
