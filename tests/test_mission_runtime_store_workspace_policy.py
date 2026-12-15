import asyncio
from types import SimpleNamespace

import pytest

from services.director.orchestration.store import MissionRuntimeStore


class FakeRpc:
    def __init__(self, response):
        self.response = response

    def execute(self):
        return SimpleNamespace(data=self.response)


class FakeSupabase:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return FakeRpc(self.response)


class FakeDirectorStore:
    def __init__(self, supabase):
        self.supabase = supabase

    async def _execute_with_retry(self, operation, fn):
        return await asyncio.to_thread(fn)


@pytest.mark.asyncio
async def test_workspace_policy_provider_uses_underlying_supabase_client():
    policy = {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["manual_content_research"],
        "approval_modes": {"manual_content_research": "none"},
        "max_estimated_tokens": 12000,
        "max_tasks": 5,
        "allowed_specialists": [
            {"engine_id": "content_intelligence", "capability": "research.analyze"}
        ],
    }
    supabase = FakeSupabase({
        "found": True,
        "workspace_id": "workspace-policy-test",
        "policy": policy,
        "revision": 3,
        "updated_at": "2026-12-15T00:00:00+00:00",
    })
    director_store = FakeDirectorStore(supabase)

    record = await MissionRuntimeStore(
        director_store
    ).get_workspace_admission_policy_record("workspace-policy-test")

    assert record == {
        "workspace_id": "workspace-policy-test",
        "policy": policy,
        "revision": 3,
        "updated_at": "2026-12-15T00:00:00+00:00",
    }
    assert supabase.calls == [
        (
            "get_director_workspace_admission_policy",
            {"p_workspace_id": "workspace-policy-test"},
        )
    ]


@pytest.mark.asyncio
async def test_workspace_policy_provider_does_not_synthesize_missing_policy():
    supabase = FakeSupabase({"found": False})
    director_store = FakeDirectorStore(supabase)

    record = await MissionRuntimeStore(
        director_store
    ).get_workspace_admission_policy_record("workspace-without-policy")

    assert record is None
    assert supabase.calls == [
        (
            "get_director_workspace_admission_policy",
            {"p_workspace_id": "workspace-without-policy"},
        )
    ]
