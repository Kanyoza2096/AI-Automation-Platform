import json

from services.director.orchestration.contracts import MissionTaskContext
from services.director.orchestration.content_drafting_adapter import (
    TextOnlyContentDraftingMissionAdapter,
)


class _Gateway:
    def __init__(self):
        self.calls = 0

    async def complete_async_structured(self, *_args, **_kwargs):
        self.calls += 1
        raise AssertionError("drafting must not run without KB dependency material")


import pytest


@pytest.mark.asyncio
async def test_drafting_is_held_without_completed_brand_knowledge_material():
    gateway = _Gateway()
    adapter = TextOnlyContentDraftingMissionAdapter(gateway=gateway)
    context = MissionTaskContext(
        task_id="task-draft",
        mission_id="mission-a",
        workspace_id="workspace-a",
        capability="content.draft_text",
        objective="Write a social caption.",
        inputs={
            "brand_id": "brand-a",
            "topic": "A generic topic",
            "brief": "Write a caption.",
            "source_material": "",
        },
        correlation_id="corr-a",
    )

    result = await adapter.invoke(context)
    assert result.status == "unavailable"
    assert result.source_metadata["knowledge_base_required"] is True
    assert gateway.calls == 0


@pytest.mark.asyncio
async def test_brand_drafting_accepts_a_completed_persisted_kb_dependency():
    class ValidGateway:
        def __init__(self):
            self.calls = 0

        async def complete_async_structured(self, *_args, **_kwargs):
            self.calls += 1
            return type("Result", (), {
                "ok": True,
                "mode": type("Mode", (), {"value": "full"})(),
                "data": {
                    "caption": "Make customer onboarding clear, consistent, and supportive.",
                    "rationale": "The caption follows the supplied Knowledge Base topic.",
                },
                "provider": "test",
                "model": "test-model",
                "request_id": "request-kb",
            })()

    dependency_context = [{
        "task_id": "task-kb",
        "status": "advisory_completed",
        "engine_id": "knowledge_base",
        "capability": "knowledge.retrieve_brand_material",
        "summary": (
            "KB_TOPIC: Customer onboarding\\n"
            "KB_CATEGORY: Customer Experience\\n"
            "KB_SOURCE_MATERIAL:\\nInternal source excerpt"
        ),
        "evidence": [
            {"ref": "kdo-kb:entry-1", "title": "Customer onboarding"},
            {"ref": "kdo-kb:entry-2", "title": "Onboarding checklist"},
            {"ref": "kdo-kb:entry-3", "title": "Customer setup"},
        ],
    }]
    gateway = ValidGateway()
    adapter = TextOnlyContentDraftingMissionAdapter(gateway=gateway)
    context = MissionTaskContext(
        task_id="task-draft",
        mission_id="mission-a",
        workspace_id="workspace-a",
        capability="content.draft_text",
        objective="Draft from the completed Knowledge Base dependency.",
        inputs={
            "brand_id": "brand-a",
            "topic": "Customer onboarding",
            "brief": "Create content about customer onboarding.",
            "source_material": (
                "KDO_ADVISORY_DEPENDENCY_CONTEXT_JSON:"
                + json.dumps(dependency_context, separators=(",", ":"))
            ),
        },
        correlation_id="corr-a",
    )

    result = await adapter.invoke(context)
    assert result.status == "completed"
    assert result.source_metadata["draft_only"] is True
    assert [item["ref"] for item in result.evidence] == [
        "kdo-kb:entry-1",
        "kdo-kb:entry-2",
        "kdo-kb:entry-3",
    ]
    assert result.source_metadata["source_evidence_refs"] == [
        "kdo-kb:entry-1",
        "kdo-kb:entry-2",
        "kdo-kb:entry-3",
    ]
    assert result.source_metadata["evidence_lineage"] == (
        "inherited_from_completed_kb_dependency"
    )
    assert gateway.calls == 1


def _draft_context(topic="Customer onboarding"):
    dependency_context = [{
        "task_id": "task-kb",
        "status": "advisory_completed",
        "engine_id": "knowledge_base",
        "capability": "knowledge.retrieve_brand_material",
        "summary": (
            f"KB_TOPIC: {topic}\\n"
            "KB_CATEGORY: Customer Experience\\n"
            "KB_SOURCE_MATERIAL:\\nInternal source excerpt"
        ),
        "evidence": [{"ref": "kdo-kb:entry-1", "title": topic}],
    }]
    return MissionTaskContext(
        task_id="task-draft",
        mission_id="mission-a",
        workspace_id="workspace-a",
        capability="content.draft_text",
        objective="Draft from the completed Knowledge Base dependency.",
        inputs={
            "brand_id": "brand-a",
            "topic": topic,
            "brief": f"Create content about {topic}.",
            "source_material": (
                "KDO_ADVISORY_DEPENDENCY_CONTEXT_JSON:"
                + json.dumps(dependency_context, separators=(",", ":"))
            ),
        },
        correlation_id="corr-a",
    )


@pytest.mark.asyncio
async def test_kb_selected_topic_is_canonical_metadata_not_model_generated_output():
    class TopicFreeGateway:
        async def complete_async_structured(self, _prompt, **kwargs):
            assert "topic" not in kwargs.get("required_keys", [])
            schema = json.loads(kwargs["schema_hint"])
            assert "topic" not in schema["properties"]
            return type("Result", (), {
                "ok": True,
                "mode": type("Mode", (), {"value": "full"})(),
                "data": {
                    "caption": "A useful explanation of customer onboarding.",
                    "rationale": "The caption uses the supplied Knowledge Base material.",
                },
            })()

    adapter = TextOnlyContentDraftingMissionAdapter(gateway=TopicFreeGateway())
    result = await adapter.invoke(_draft_context())

    assert result.status == "completed"
    assert result.source_metadata["topic"] == "Customer onboarding"
    assert result.source_metadata["draft_only"] is True
    assert result.source_metadata["publish_invoked"] is False


@pytest.mark.asyncio
async def test_question_ending_draft_is_recorded_as_known_failed_not_outcome_unknown():
    class QuestionEndingGateway:
        async def complete_async_structured(self, *_args, **_kwargs):
            return type("Result", (), {
                "ok": True,
                "mode": type("Mode", (), {"value": "full"})(),
                "data": {
                    "caption": "How will your team handle onboarding?",
                    "rationale": "An engagement hook.",
                },
            })()

    adapter = TextOnlyContentDraftingMissionAdapter(gateway=QuestionEndingGateway())
    result = await adapter.invoke(_draft_context())

    assert result.status == "failed"
    assert result.source_metadata["validation_error"] == "content_draft_must_not_end_with_question"
    assert result.source_metadata["publish_invoked"] is False


@pytest.mark.asyncio
async def test_overlong_internal_rationale_is_bounded_without_discarding_valid_caption():
    class VerboseRationaleGateway:
        async def complete_async_structured(self, *_args, **_kwargs):
            return type("Result", (), {
                "ok": True,
                "mode": type("Mode", (), {"value": "full"})(),
                "data": {
                    "caption": "Consistency is a set of guarantees, not one universal switch.",
                    "rationale": (
                        "This caption explains the selected Knowledge Base topic clearly "
                        "and keeps its factual claims within the supplied source material. "
                    ) * 12,
                },
            })()

    adapter = TextOnlyContentDraftingMissionAdapter(gateway=VerboseRationaleGateway())
    result = await adapter.invoke(_draft_context())

    assert result.status == "completed"
    assert result.summary == "Consistency is a set of guarantees, not one universal switch."
    assert len(result.findings[0]) <= 500
    assert result.findings[0].endswith("…")
    assert result.source_metadata["rationale_truncated"] is True
    assert result.source_metadata["rationale_original_length"] > 500
    assert result.source_metadata["publish_invoked"] is False
