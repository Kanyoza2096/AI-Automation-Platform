from types import SimpleNamespace

import pytest

from services.director.scheduled_mission_processor import ScheduledMissionProposalProcessor


@pytest.mark.parametrize(
    ("brand_id", "expected_dispatches"),
    [("brand-a", 1), ("brand-b", 0)],
)
@pytest.mark.asyncio
async def test_manual_content_dispatch_uses_exact_brand_rollout_allowlist(
    monkeypatch, brand_id, expected_dispatches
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
    monkeypatch.setenv("KDO_SCHEDULER_DIRECTOR_MISSION_DELEGATION_BRAND_IDS", "brand-a")
    monkeypatch.delenv("KDO_DIRECTOR_WORKLOAD_DISPATCH_MISSION_ALLOWLIST", raising=False)

    processor = ScheduledMissionProposalProcessor(
        director_store=SimpleNamespace(),
        supabase_client=object(),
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
