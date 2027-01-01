from types import SimpleNamespace

import pytest

from services.director.orchestration.preinvoke_agent_sync import (
    synchronize_preinvoke_failed_agents,
)


class FakeStore:
    def __init__(self, waves):
        self.receipts = [
            {"wave_id": wave["wave_id"], **agent}
            for wave in waves
            for agent in wave.get("agents", [])
        ]
        self.query_args = None

    async def list_preinvoke_failed_worker_wave_agents(
        self, *, workspace_id, mission_id, limit_waves, limit_agents
    ):
        self.query_args = {
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "limit_waves": limit_waves,
            "limit_agents": limit_agents,
        }
        return [
            item for item in self.receipts
            if item.get("status") == "failed"
        ]


class FakeRuntime:
    def __init__(self, agents, waves):
        self.agents = agents
        self.store = FakeStore(waves)
        self.updates = []

    async def load_snapshot(self, *, mission_id, workspace_id):
        return SimpleNamespace(
            state_snapshot={"agents": self.agents},
        )

    async def update_agent_status(self, **kwargs):
        self.updates.append(kwargs)
        agent = self.agents[kwargs["agent_id"]]
        agent["status"] = kwargs["status"]
        agent["reason"] = kwargs["reason"]
        return SimpleNamespace(version=len(self.updates) + 1)


@pytest.mark.asyncio
async def test_sync_terminalizes_only_proven_preinvoke_skips():
    runtime = FakeRuntime(
        {
            "agent-deadline": {"status": "spawned"},
            "agent-dependency": {"status": "spawned"},
            "agent-unknown": {"status": "outcome_unknown"},
            "agent-postinvoke": {"status": "spawned"},
            "agent-completed": {"status": "completed"},
        },
        [
            {
                "wave_id": "wave-a",
                "status": "partial",
                "agents": [
                    {
                        "agent_id": "agent-deadline",
                        "status": "failed",
                        "stop_reason": "wave_deadline_exhausted",
                    },
                    {
                        "agent_id": "agent-dependency",
                        "status": "failed",
                        "stop_reason": "skill_dependency_not_completed:step-kb",
                    },
                    {
                        "agent_id": "agent-unknown",
                        "status": "outcome_unknown",
                        "stop_reason": "adapter_timeout_outcome_requires_reconciliation",
                    },
                    {
                        "agent_id": "agent-postinvoke",
                        "status": "failed",
                        "stop_reason": "advisory_contribution_not_completed",
                    },
                    {
                        "agent_id": "agent-completed",
                        "status": "failed",
                        "stop_reason": "wave_deadline_exhausted",
                    },
                ],
            },
        ],
    )

    synced = await synchronize_preinvoke_failed_agents(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        director_id="director-agent-a",
    )

    assert synced == ["agent-deadline", "agent-dependency"]
    assert runtime.agents["agent-deadline"]["status"] == "failed"
    assert runtime.agents["agent-dependency"]["status"] == "failed"
    assert runtime.agents["agent-unknown"]["status"] == "outcome_unknown"
    assert runtime.agents["agent-postinvoke"]["status"] == "spawned"
    assert runtime.agents["agent-completed"]["status"] == "completed"
    assert all(item["status"] == "failed" for item in runtime.updates)
    assert all(item["director_id"] == "director-agent-a" for item in runtime.updates)
    assert all(item["correlation_id"].startswith("worker-wave-sync:") for item in runtime.updates)
    assert runtime.store.query_args == {
        "workspace_id": "workspace-a",
        "mission_id": "mission-a",
        "limit_waves": 30,
        "limit_agents": 100,
    }


@pytest.mark.asyncio
async def test_sync_is_idempotent_and_does_not_rewrite_failed_agents():
    runtime = FakeRuntime(
        {"agent-a": {"status": "spawned"}},
        [{
            "wave_id": "wave-a",
            "status": "failed",
            "agents": [{
                "agent_id": "agent-a",
                "status": "failed",
                "stop_reason": "wave_deadline_exhausted",
            }],
        }],
    )

    first = await synchronize_preinvoke_failed_agents(
        runtime, mission_id="mission-a", workspace_id="workspace-a",
        director_id="director-agent-a",
    )
    second = await synchronize_preinvoke_failed_agents(
        runtime, mission_id="mission-a", workspace_id="workspace-a",
        director_id="director-agent-a",
    )

    assert first == ["agent-a"]
    assert second == []
    assert len(runtime.updates) == 1


@pytest.mark.asyncio
async def test_sync_fails_closed_when_durable_wave_store_is_unavailable():
    runtime = FakeRuntime({"agent-a": {"status": "spawned"}}, [])
    runtime.store.list_preinvoke_failed_worker_wave_agents = None

    with pytest.raises(RuntimeError, match="preinvoke_worker_wave_sync_store_contract_unavailable"):
        await synchronize_preinvoke_failed_agents(
            runtime, mission_id="mission-a", workspace_id="workspace-a",
            director_id="director-agent-a",
        )
