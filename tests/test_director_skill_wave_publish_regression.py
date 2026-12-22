"""Regression: the skill-wave rollout never adds per-post publishing approval.

Scheduled content publishing is pre-authorised by the existing admission policy
(``approval_modes`` may be ``none``). Director admission and skill planning are
not publish authorization. The only publish path remains the governed workload
handoff, which the scheduled processor already requests with
``publish_handoff=True``.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services.director.scheduled_mission_processor import ScheduledMissionProposalProcessor


@pytest.mark.asyncio
async def test_scheduled_publishing_remains_autonomous_with_skill_wave_flag_on(monkeypatch):
    from services.director import workspace_mission_admission_store as admission_module
    from services import director_workload_identity_client as client_module

    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    dispatch_calls = []

    class FakeAdmissionStore:
        def __init__(self, _supabase):
            pass

        async def admit_if_pre_authorised(self, **_kwargs):
            return {
                "decision": "auto_admit",
                "persisted": True,
                "mission_id": "mission-scheduled",
                "task_ids": ["task-kb", "task-draft"],
            }

    class BrandQuery:
        def select(self, _fields):
            return self

        def eq(self, _key, _value):
            return self

        def limit(self, _count):
            return self

        def execute(self):
            return SimpleNamespace(
                data=[
                    {
                        "id": "brand-a",
                        "workspace_id": "workspace-a",
                        "name": "Brand A",
                        "slug": "brand-a",
                        "status": "active",
                    }
                ]
            )

    class FakeSupabase:
        def table(self, name):
            assert name == "brands"
            return BrandQuery()

    class FakeClient:
        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    class FakeSessionManager:
        def __init__(self):
            self.client = FakeClient()

        def ensure_session(self):
            return None

    monkeypatch.setattr(admission_module, "WorkspaceMissionAdmissionStore", FakeAdmissionStore)
    monkeypatch.setattr(
        client_module,
        "get_director_workload_session_manager",
        lambda *, workspace_id: FakeSessionManager(),
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=FakeSupabase(),
    )
    proposal = {
        "proposal_id": "proposal-scheduled",
        "request_id": "request-scheduled",
        "correlation_id": "correlation-scheduled",
        "trigger_source": "scheduled",
        "brand_id": "brand-a",
        "tasks": [
            {
                "task_id": "task-kb",
                "depends_on": [],
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
            },
            {
                "task_id": "task-draft",
                "depends_on": ["task-kb"],
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
            },
        ],
        "swarm_preview": {
            "complexity_score": 0.4,
            "candidates": [
                {
                    "agent_id": "agent-kb",
                    "task_id": "task-kb",
                    "engine_id": "knowledge_base",
                    "capability": "knowledge.retrieve_brand_material",
                    "role": "Researcher",
                    "priority": 10,
                    "estimated_tokens": 500,
                },
                {
                    "agent_id": "agent-draft",
                    "task_id": "task-draft",
                    "engine_id": "content_drafting",
                    "capability": "content.draft_text",
                    "role": "Drafter",
                    "priority": 8,
                    "estimated_tokens": 500,
                },
            ],
        },
    }

    admitted = await processor._try_auto_admit_proposal(
        workspace_id="workspace-a",
        proposal=proposal,
        action_type="scheduled_content_research",
    )

    assert admitted is True
    assert len(dispatch_calls) == 1
    call = dispatch_calls[0]
    assert call["mission_id"] == "mission-scheduled"
    assert call["publish_handoff"] is True
    assert not any("approval" in key for key in call)
    assert "skill_service" not in call
    assert "skill_plan" not in call
