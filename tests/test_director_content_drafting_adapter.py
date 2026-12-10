import pytest

from services.director.orchestration.content_drafting_adapter import (
    ContentDraftingMissionAdapter,
)
from services.director.orchestration.contracts import MissionTaskContext


class FakeContentEngine:
    def __init__(self, text="A useful caption closes with a clear practical takeaway."):
        self.text = text
        self.calls = []

    def _llm_generate_text(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        return self.text, "full"

    async def generate_post(self, **kwargs):
        raise AssertionError("text-only adapter must not call generate_post")

    async def _render_image(self, *args, **kwargs):
        raise AssertionError("text-only adapter must not render images")


def context(*, scope_type="workspace", workspace_id="workspace-a", inputs=None):
    return MissionTaskContext(
        task_id="task-1",
        mission_id="mission-1",
        workspace_id=workspace_id,
        capability="content.draft",
        objective="Draft a caption about durable mission orchestration.",
        inputs=inputs or {},
        correlation_id="corr-1",
        scope_type=scope_type,
    )


@pytest.mark.asyncio
async def test_content_drafting_is_text_only_and_workspace_scoped():
    engine = FakeContentEngine()
    adapter = ContentDraftingMissionAdapter(engine)
    result = await adapter.invoke(context(inputs={
        "topic": "Durable mission orchestration",
        "brand_profile": {
            "name": "Ships & Shrugs",
            "tone": "direct and practical",
            "custom_style_guide": "Be specific.",
            "secret_token": "must-not-leak",
        },
        "research_context": "Persisted task state supports safe recovery.",
        "research_evidence": [{
            "verified": True,
            "source_id": "kb-source-17",
            "title": "Mission recovery",
            "snippet": "A durable journal records state transitions.",
        }, {
            "verified": False,
            "source_id": "unverified-1",
            "snippet": "Unverified material must not be cited.",
        }],
    }))

    assert result.status == "completed"
    assert result.summary == engine.text
    assert result.workspace_id == "workspace-a"
    assert result.authority == "none"
    assert result.side_effect_class == "read_only"
    assert result.source_metadata["text_only"] is True
    assert result.source_metadata["media_rendered"] is False
    assert result.source_metadata["published"] is False
    assert result.source_metadata["content_history_written"] is False
    assert [item["ref"] if "ref" in item else item["source_id"] for item in result.evidence] == ["kb-source-17"]

    prompt, kwargs = engine.calls[0]
    assert "must-not-leak" not in prompt
    assert "Do not end with a question" in prompt
    assert kwargs["workspace_id"] == "workspace-a"
    assert kwargs["max_tokens"] == 650


@pytest.mark.asyncio
async def test_content_drafting_rejects_question_ending():
    engine = FakeContentEngine("A caption that ends by asking the reader a question?")
    result = await ContentDraftingMissionAdapter(engine).invoke(context())
    assert result.status == "failed"
    assert "content_draft_question_ending_rejected" in result.limitations
    assert result.authority == "none"


@pytest.mark.asyncio
async def test_content_drafting_rejects_platform_scope():
    adapter = ContentDraftingMissionAdapter(FakeContentEngine())
    with pytest.raises(ValueError, match="workspace_scope"):
        await adapter.invoke(context(scope_type="platform", workspace_id=None))


@pytest.mark.asyncio
async def test_content_drafting_reports_gateway_unavailable():
    engine = FakeContentEngine(text=None)
    result = await ContentDraftingMissionAdapter(engine).invoke(context())
    assert result.status == "unavailable"
    assert "content_generation_unavailable" in result.limitations


def test_scheduled_drafting_task_receives_only_the_safe_brand_profile():
    from services.director.scheduled_mission_processor import _validate_plan

    brand = {
        "name": "Ships & Shrugs",
        "tone": "direct and practical",
        "audience_description": "Technical practitioners",
        "custom_style_guide": "Use precise examples.",
    }
    task = {
        "step_id": "draft",
        "title": "Draft caption",
        "objective": "Draft a caption about durable orchestration.",
        "engine_id": "content_drafting",
        "capability": "content.draft",
        "sector": "content",
        "depends_on": [],
        "acceptance_criteria": ["One text-only caption is returned."],
        "rationale": "The mission needs a draft contribution.",
        "estimated_tokens": 650,
    }
    data = {
        "summary": "Create a caption draft.",
        "rationale": "The draft is advisory only.",
        "success_criteria": ["The draft is returned without publishing."],
        "tasks": [task, {**task, "step_id": "draft-review", "title": "Review draft"}],
    }
    normalized, _ = _validate_plan(
        data,
        request={"workspace_id": "workspace-a", "brand_id": "brand-a", "request_id": "request-a"},
        brand=brand,
        workspace_adapters=[{"engine_id": "content_drafting", "capabilities": ["content.draft"]}],
    )
    assert normalized[0]["inputs_preview"]["brand_profile"] == brand
