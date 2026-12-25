from types import SimpleNamespace

import pytest

from services.director.scheduled_mission_processor import ScheduledMissionProposalProcessor


class _FakeQuery:
    def __init__(self, rows):
        self.rows = rows
        self.filters = {}

    def select(self, *_args, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters[key] = value
        return self

    def limit(self, *_args, **_kwargs):
        return self

    def execute(self):
        return SimpleNamespace(data=[
            row for row in self.rows
            if all(row.get(key) == value for key, value in self.filters.items())
        ])


class _FakeSupabase:
    def __init__(self, brands):
        self.brands = brands

    def table(self, name):
        assert name == "brands"
        return _FakeQuery(self.brands)


@pytest.mark.parametrize(
    ("brand_id", "brands", "expected_dispatches"),
    [
        ("brand-a", [{"id": "brand-a", "workspace_id": "workspace-a", "status": "active"}], 1),
        ("brand-b", [{"id": "brand-b", "workspace_id": "workspace-b", "status": "active"}], 0),
        ("brand-a", [{"id": "brand-a", "workspace_id": "workspace-a", "status": "paused"}], 0),
    ],
)
@pytest.mark.asyncio
async def test_manual_content_dispatch_uses_workspace_scoped_active_brand(
    monkeypatch, brand_id, brands, expected_dispatches
):
    dispatch_calls = []

    class FakeClient:
        # The processor invokes the workload client through asyncio.to_thread,
        # so the real client boundary is synchronous.
        def dispatch_mission(self, **kwargs):
            dispatch_calls.append(kwargs)
            return {"status": "dispatched", "worker_waves": [{"status": "completed"}]}

    class FakeSessionManager:
        def __init__(self):
            self.client = FakeClient()

        def ensure_session(self):
            return None

    from services import director_workload_identity_client as client_module

    monkeypatch.setattr(
        client_module,
        "get_director_workload_session_manager",
        lambda *, workspace_id: FakeSessionManager(),
    )
    monkeypatch.setenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_ENABLED", "true")
    monkeypatch.delenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", raising=False)
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", raising=False)

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=_FakeSupabase(brands),
    )
    proposal = {
        "proposal_id": "manual-content-proposal",
        "request_id": "manual-content-request",
        "correlation_id": "manual-content-correlation",
        "trigger_source": "manual",
        "brand_id": brand_id,
        "tasks": [{"task_id": "proposal-task-a", "depends_on": []}],
        "swarm_preview": {
            "complexity_score": 0.4,
            "candidates": [{
                "agent_id": "agent-a",
                "task_id": "proposal-task-a",
                "engine_id": "content_intelligence",
                "capability": "research.analyze",
                "role": "Researcher",
                "priority": 10,
                "estimated_tokens": 500,
            }],
        },
    }

    result = await processor._dispatch_admitted_mission(
        workspace_id="workspace-a",
        mission_id="mission-generated-at-runtime",
        task_ids=["runtime-task-a"],
        proposal=proposal,
    )

    assert result is True
    assert len(dispatch_calls) == expected_dispatches
    if expected_dispatches:
        assert dispatch_calls[0]["mission_id"] == "mission-generated-at-runtime"
        assert dispatch_calls[0]["task_ids"] == ["runtime-task-a"]



def test_baseline_task_execution_roster_covers_unassigned_tasks_deterministically():
    from services.director.scheduled_mission_processor import (
        _build_baseline_task_execution_assignments,
    )

    tasks = [
        {
            "task_id": "runtime-kb",
            "title": "Retrieve Brand Material",
            "engine_id": "knowledge_base",
            "capability": "knowledge.retrieve_brand_material",
            "allowed_specialists": [{
                "engine_id": "knowledge_base",
                "capability": "knowledge.retrieve_brand_material",
            }],
            "estimated_tokens": 500,
        },
        {
            "task_id": "runtime-draft",
            "title": "Draft Text-Only Post",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "allowed_specialists": [{
                "engine_id": "content_drafting",
                "capability": "content.draft_text",
            }],
            "estimated_tokens": 1800,
        },
    ]
    mapping = {"runtime-kb": "runtime-kb", "runtime-draft": "runtime-draft"}
    first = _build_baseline_task_execution_assignments(
        mission_id="mission-a",
        tasks=tasks,
        proposal_to_runtime=mapping,
        existing_assignments=[],
    )
    second = _build_baseline_task_execution_assignments(
        mission_id="mission-a",
        tasks=tasks,
        proposal_to_runtime=mapping,
        existing_assignments=[],
    )

    assert first == second
    assert [item["task_id"] for item in first] == ["runtime-kb", "runtime-draft"]
    assert first[0]["engine_id"] == "knowledge_base"
    assert first[1]["engine_id"] == "content_drafting"
    assert first[0]["agent_id"] != first[1]["agent_id"]
    assert all(item["role"].endswith("specialist") for item in first)


def test_baseline_task_execution_roster_preserves_existing_coverage_and_scope():
    from services.director.scheduled_mission_processor import (
        ScheduledProposalValidationError,
        _build_baseline_task_execution_assignments,
    )

    task = {
        "task_id": "runtime-kb",
        "title": "Retrieve Brand Material",
        "engine_id": "knowledge_base",
        "capability": "knowledge.retrieve_brand_material",
        "allowed_specialists": [{
            "engine_id": "knowledge_base",
            "capability": "knowledge.retrieve_brand_material",
        }],
        "estimated_tokens": 500,
    }
    existing = [{
        "agent_id": "existing-agent",
        "task_id": "runtime-kb",
        "engine_id": "knowledge_base",
        "capability": "knowledge.retrieve_brand_material",
    }]
    result = _build_baseline_task_execution_assignments(
        mission_id="mission-a",
        tasks=[task],
        proposal_to_runtime={"runtime-kb": "runtime-kb"},
        existing_assignments=existing,
    )
    assert result == []

    task["allowed_specialists"] = [{
        "engine_id": "content_drafting",
        "capability": "content.draft_text",
    }]
    with pytest.raises(ScheduledProposalValidationError, match="baseline_task_specialist_scope_mismatch"):
        _build_baseline_task_execution_assignments(
            mission_id="mission-a",
            tasks=[task],
            proposal_to_runtime={"runtime-kb": "runtime-kb"},
            existing_assignments=[],
        )
