from types import SimpleNamespace

import pytest

from services.director.orchestration.preinvoke_agent_sync import (
    synchronize_preinvoke_failed_agents,
)


class FakeStore:
    def __init__(self, waves):
        self.waves = waves
        self.details = {
            item["wave_id"]: item for item in waves
        }

    async def list_worker_waves(self, *, workspace_id, mission_id, limit):
        assert workspace_id == "workspace-a"
        assert mission_id == "mission-a"
        assert limit == 100
        return [
            {key: value for key, value in row.items() if key != "agents"}
            for row in self.waves
        ]

    async def get_worker_wave(self, *, workspace_id, mission_id, wave_id):
        assert workspace_id == "workspace-a"
        assert mission_id == "mission-a"
        return self.details[wave_id]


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
    runtime.store.list_worker_waves = None

    with pytest.raises(RuntimeError, match="preinvoke_worker_wave_sync_store_contract_unavailable"):
        await synchronize_preinvoke_failed_agents(
            runtime, mission_id="mission-a", workspace_id="workspace-a",
            director_id="director-agent-a",
        )
