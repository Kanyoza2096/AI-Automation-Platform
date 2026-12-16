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
                    "topic": "Customer onboarding",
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
