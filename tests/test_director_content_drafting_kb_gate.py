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
