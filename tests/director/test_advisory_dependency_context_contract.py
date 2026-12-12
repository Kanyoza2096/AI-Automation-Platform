from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.orchestration.runtime import MissionOrchestrationRuntime


class _DependencyStore:
    async def get_workspace_task(self, *, task_id, workspace_id, mission_id):
        assert task_id == "task-parent"
        assert workspace_id == "workspace-a"
        assert mission_id == "mission-a"
        return {
            "id": "task-parent",
            "status": "planned",
            "payload": {
                "allowed_specialists": [{
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                }]
            },
        }


@pytest.mark.asyncio
async def test_research_specialist_can_consume_completed_advisory_research_dependency():
    runtime = object.__new__(MissionOrchestrationRuntime)
    runtime.store = _DependencyStore()
    snapshot = SimpleNamespace(state_snapshot={
        "task_results": {
            "task-parent": {
                "agent_contributions": [{
                    "agent_id": "agent-parent",
                    "engine_id": "content_intelligence",
                    "capability": "research.analyze",
                    "status": "completed",
                    "authority": "none",
                    "side_effect_class": "advisory_only",
                    "summary": "The selected topic has credible supporting material.",
                }]
            }
        },
        "agents": {
            "agent-parent": {
                "status": "completed",
                "task_id": "task-parent",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "contribution": {
                    "status": "completed",
                    "authority": "none",
                    "side_effect_class": "advisory_only",
                    "summary": "The selected topic has credible supporting material.",
                    "findings": ["Several relevant sources were identified."],
                    "recommendations": [],
                    "limitations": ["Coverage is not exhaustive."],
                    "evidence": [{"ref": "https://example.test/source"}],
                },
            }
        },
    })
    context = await runtime._advisory_dependency_context(
        snapshot=snapshot,
        mission_id="mission-a",
        workspace_id="workspace-a",
        task_id="task-child",
        task_payload={
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "depends_on": ["task-parent"],
            "allowed_specialists": [{
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
            }],
        },
    )
    assert len(context) == 1
    assert context[0]["task_id"] == "task-parent"
    assert context[0]["status"] == "advisory_completed"
    assert context[0]["summary"].startswith("The selected topic")


@pytest.mark.asyncio
async def test_unregistered_specialist_cannot_consume_advisory_dependency_context():
    runtime = object.__new__(MissionOrchestrationRuntime)
    runtime.store = _DependencyStore()
    context = await runtime._advisory_dependency_context(
        snapshot=SimpleNamespace(state_snapshot={}),
        mission_id="mission-a",
        workspace_id="workspace-a",
        task_id="task-child",
        task_payload={
            "engine_id": "unregistered_engine",
            "capability": "arbitrary.execute",
            "depends_on": ["task-parent"],
            "allowed_specialists": [],
        },
    )
    assert context == []
