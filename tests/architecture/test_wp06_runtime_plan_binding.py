from __future__ import annotations

import hashlib
import pytest

from services.director.orchestration.runtime import (
    MissionOrchestrationRuntime,
    MissionTaskNotReady,
)


class PlanStore:
    def __init__(self, plan_id="plan-1", plan=None):
        self.plan_id = plan_id
        self.plan = plan

    async def get_mission(self, *, mission_id, scope_type, workspace_id):
        return {
            "mission_id": mission_id,
            "scope_type": scope_type,
            "workspace_id": workspace_id,
            "workspace_plan_id": self.plan_id,
            "workspace_admission_idempotency_key": "admit-1",
        }

    async def get_workspace_mission_plan(self, *, workspace_id, plan_id):
        if plan_id != self.plan_id or self.plan is None:
            return None
        return {
            "workspace_id": workspace_id,
            "plan_id": plan_id,
            "plan_fingerprint": self.plan["plan_fingerprint"],
            "plan_payload": self.plan,
        }


def _runtime(store):
    runtime = object.__new__(MissionOrchestrationRuntime)
    runtime.store = store
    return runtime


def _plan(workspace_id="ws-1", mission_id="mission-1", task_id="original-1"):
    canonical_id = "task_" + hashlib.md5(
        f"{workspace_id}|{mission_id}|{task_id}".encode("utf-8")
    ).hexdigest()
    return {
        "workspace_id": workspace_id,
        "mission_id": mission_id,
        "plan_fingerprint": "a" * 64,
        "execution_started": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "tasks": [{
            "task_id": task_id,
            "engine_id": "meta_engine",
            "capability": "research.analyze",
        }],
        "canonical_task_ids": [canonical_id],
    }, canonical_id


@pytest.mark.asyncio
async def test_workspace_plan_binding_accepts_exact_persisted_task_contract():
    plan, canonical_id = _plan()
    runtime = _runtime(PlanStore(plan=plan))

    await runtime._validate_workspace_plan_binding(
        mission_id="mission-1",
        workspace_id="ws-1",
        task_id=canonical_id,
        engine_id="meta_engine",
        capability="research.analyze",
        task_payload={"engine_id": "meta_engine", "capability": "research.analyze"},
    )


@pytest.mark.asyncio
async def test_workspace_plan_binding_rejects_task_engine_or_capability_drift():
    plan, canonical_id = _plan()
    runtime = _runtime(PlanStore(plan=plan))

    with pytest.raises(MissionTaskNotReady, match="workspace_mission_task_plan_binding_mismatch"):
        await runtime._validate_workspace_plan_binding(
            mission_id="mission-1",
            workspace_id="ws-1",
            task_id=canonical_id,
            engine_id="content_drafting",
            capability="content.draft_text",
            task_payload={"engine_id": "content_drafting", "capability": "content.draft_text"},
        )


@pytest.mark.asyncio
async def test_workspace_plan_binding_fails_closed_when_admitted_plan_is_missing():
    runtime = _runtime(PlanStore(plan=None))

    with pytest.raises(MissionTaskNotReady, match="workspace_mission_plan_not_found"):
        await runtime._validate_workspace_plan_binding(
            mission_id="mission-1",
            workspace_id="ws-1",
            task_id="task-any",
            engine_id="meta_engine",
            capability="research.analyze",
            task_payload={"engine_id": "meta_engine", "capability": "research.analyze"},
        )
