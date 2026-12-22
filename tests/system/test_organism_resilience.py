"""Phase 5 — organism resilience matrix.

Each test pins one failure mode from the Phase 5 mission and asserts the
truthful, fail-closed outcome. All doubles are in-process and deterministic.
No provider, database, queue or production system is contacted.

Covered matrix
--------------
- expired lease recovery and stale-owner fencing
- worker crash after a side effect, recovered without a duplicate side effect
- duplicate concurrent delivery executes exactly once
- outbox receipt missing vs outbox lookup unavailable
- conflicting terminal publication receipts never report success
- budget exhaustion bounds the colony without blocking the governed action
- concurrency exhaustion (oversized roster, duplicate ids, overlapping wave)
- tenant isolation denies a task outside the admitted mission/workspace
- denied workspace authorization fails before the adapter boundary
- partial success and outcome_unknown stay truthful
"""
from __future__ import annotations

import asyncio

import pytest

from core.publish_outbox import publish_outbox
from services.director.api import _publication_projection
from services.director.models import Status
from services.director.orchestration.publication_receipts import (
    build_publication_receipt,
    summarize_publication_receipts,
)
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.swarm_planning import SwarmLimits
from services.director.orchestration.worker_loop import MAX_AGENTS_PER_RUN

from tests.system.organism_harness import (
    ORGANISM_ACTION,
    ColonyRuntime,
    FakeClock,
    LeaseOutboxDB,
    RpcOutboxDB,
    build_governed_mission,
    build_mission_task,
    build_strategic_plan,
    execute_governed_task,
    make_worker,
    outbox_row,
    run_colony,
)


# ---------------------------------------------------------------------------
# Durable action-outbox lease safety
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_expired_lease_is_recovered_and_stale_owner_is_fenced():
    clock = FakeClock()
    lease = LeaseOutboxDB([outbox_row("act-lease")], clock=clock, lease_seconds=30)
    db = RpcOutboxDB(lease)
    crashed = make_worker(db, lease_seconds=30)
    recovered = make_worker(db, lease_seconds=30)

    stale = await crashed.claim()
    assert len(stale) == 1
    stale_token = stale[0]["lease_token"]

    # A live lease is not stealable by a second owner.
    assert await recovered.claim() == []

    clock.advance(31)
    fresh = await recovered.claim()
    assert len(fresh) == 1
    assert fresh[0]["lease_token"] != stale_token
    assert lease.row("act-lease")["attempts"] == 2

    # The crashed owner's late finalize is refused by the ownership fence.
    assert db.rpc(
        "finalize_action_outbox",
        {
            "p_intent_id": "act-lease",
            "p_workspace_id": "ws-organism",
            "p_lease_token": stale_token,
            "p_status": "succeeded",
        },
    ).execute().data is False

    assert db.rpc(
        "finalize_action_outbox",
        {
            "p_intent_id": "act-lease",
            "p_workspace_id": "ws-organism",
            "p_lease_token": fresh[0]["lease_token"],
            "p_status": "succeeded",
        },
    ).execute().data is True
    assert lease.row("act-lease")["status"] == "succeeded"


@pytest.mark.asyncio
async def test_worker_crash_after_side_effect_recovers_without_duplicate_side_effect():
    clock = FakeClock()
    lease = LeaseOutboxDB([outbox_row("act-crash")], clock=clock, lease_seconds=30)
    db = RpcOutboxDB(lease)
    side_effects: list[str] = []
    ledger: dict[str, str] = {}

    async def crashing_process(row):
        intent_id = row["intent_id"]
        if intent_id in ledger:
            raise AssertionError("crashed owner must not be called twice")
        side_effects.append(intent_id)
        ledger[intent_id] = "exe-crash"
        raise RuntimeError("worker process died after the side effect")

    async def recovery_process(row):
        intent_id = row["intent_id"]
        if intent_id in ledger:
            # The execution ledger is authoritative: replay, do not re-execute.
            db.rpc(
                "finalize_action_outbox",
                {
                    "p_intent_id": intent_id,
                    "p_workspace_id": row["workspace_id"],
                    "p_lease_token": row["lease_token"],
                    "p_status": "succeeded",
                },
            ).execute()
            return {"status": "succeeded", "replayed": True, "execution_id": ledger[intent_id]}
        side_effects.append(intent_id)
        ledger[intent_id] = "exe-recovered"
        db.rpc(
            "finalize_action_outbox",
            {
                "p_intent_id": intent_id,
                "p_workspace_id": row["workspace_id"],
                "p_lease_token": row["lease_token"],
                "p_status": "succeeded",
            },
        ).execute()
        return {"status": "succeeded", "execution_id": ledger[intent_id]}

    crashed = make_worker(db, lease_seconds=30, process_row=crashing_process)
    with pytest.raises(RuntimeError, match="worker process died"):
        await crashed.drain_once()

    # The crash left the row leased, not failed or succeeded.
    assert lease.row("act-crash")["status"] == "processing"

    recovery = make_worker(db, lease_seconds=30, process_row=recovery_process)
    assert (await recovery.drain_once())["claimed"] == 0, "a live lease must not be stolen"

    clock.advance(31)
    result = await recovery.drain_once()
    assert result["claimed"] == 1
    assert result["published"] == 1
    assert result["results"][0]["replayed"] is True
    assert side_effects == ["act-crash"], "recovery must not repeat the side effect"
    assert lease.row("act-crash")["status"] == "succeeded"


@pytest.mark.asyncio
async def test_duplicate_concurrent_delivery_executes_exactly_once():
    lease = LeaseOutboxDB([outbox_row("act-dup")], lease_seconds=30)
    db = RpcOutboxDB(lease)
    side_effects: list[str] = []

    def processor(worker):
        async def process(row):
            side_effects.append(f"{worker.worker_id}:{row['intent_id']}")
            db.rpc(
                "finalize_action_outbox",
                {
                    "p_intent_id": row["intent_id"],
                    "p_workspace_id": row["workspace_id"],
                    "p_lease_token": row["lease_token"],
                    "p_status": "succeeded",
                },
            ).execute()
            return {"status": "succeeded"}

        return process

    first = make_worker(db, lease_seconds=30)
    second = make_worker(db, lease_seconds=30)
    first.process_row = processor(first)
    second.process_row = processor(second)

    first_result, second_result = await asyncio.gather(
        first.drain_once(), second.drain_once()
    )
    assert first_result["claimed"] + second_result["claimed"] == 1
    assert len(side_effects) == 1
    assert lease.row("act-dup")["status"] == "succeeded"

    # A third delivery of the same terminal intent claims nothing.
    third = make_worker(db, lease_seconds=30, process_row=processor(first))
    assert (await third.drain_once())["claimed"] == 0
    assert len(side_effects) == 1


# ---------------------------------------------------------------------------
# Publication receipt reconciliation: missing vs unavailable vs conflicting
# ---------------------------------------------------------------------------


def _receipt(*, status: str, reference: bool = True) -> dict:
    return build_publication_receipt(
        outbox_id="obx-organism-1",
        mission_id="mission-organism-resilience",
        workspace_id="ws-organism-resilience",
        workspace_plan_id="plan-organism-1",
        plan_fingerprint="a" * 64,
        trigger_source="scheduled",
        platform="facebook",
        draft_task_id="task-draft",
        knowledge_task_id="task-knowledge",
        status=status,
        platform_post_reference_present=reference,
    )


def test_missing_outbox_receipt_is_not_publication_proof():
    summary = summarize_publication_receipts(
        [_receipt(status="published")],
        outbox_states={},
        task_statuses={"task-draft": "planned"},
    )
    assert summary["classification"] == "receipt_recorded_outbox_missing"
    assert summary["outbox_record_found"] is False
    assert summary["canonical_tasks_executed"] is False
    assert summary["canonical_tasks_verified"] is False
    assert summary["execution_authority_granted"] is False
    assert summary["verification_status"] == "not_verified"


def test_unavailable_outbox_lookup_never_reports_publication(monkeypatch):
    def unavailable(*_args, **_kwargs):
        raise ConnectionError("publish_outbox storage unavailable")

    monkeypatch.setattr(publish_outbox, "get", unavailable)
    projection = _publication_projection(
        {"publication_receipts": [_receipt(status="published")]},
        workspace_id="ws-organism-resilience",
        task_statuses={"task-draft": "planned"},
    )
    # Missing and unavailable must never be promoted to a published side effect.
    assert projection["classification"] != "published"
    assert projection["canonical_tasks_executed"] is False
    assert projection["canonical_tasks_verified"] is False
    assert projection["execution_authority_granted"] is False
    assert projection["verification_status"] == "not_verified"


def test_conflicting_terminal_receipts_never_report_success():
    summary = summarize_publication_receipts(
        [_receipt(status="published")],
        outbox_states={
            "obx-organism-1": {
                "status": "failed",
                "platform_post_reference_present": False,
            }
        },
        task_statuses={"task-draft": "planned"},
    )
    assert summary["classification"] == "inconsistent"
    assert summary["inconsistent"] is True
    assert summary["canonical_tasks_executed"] is False
    assert summary["verification_status"] == "not_verified"


# ---------------------------------------------------------------------------
# Budget and concurrency exhaustion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_budget_exhaustion_bounds_colony_and_governed_action_still_runs():
    plan = build_strategic_plan()
    colony = await run_colony(
        plan=plan,
        limits=SwarmLimits(
            max_agents=4,
            max_parallel_agents=1,
            max_agents_per_task=1,
            max_total_estimated_tokens=12000,
        ),
        mission_id="mission-budget",
        workspace_id="ws-budget",
    )
    assert colony.plan is not None
    assert len(colony.plan.selected) == 1
    assert len(colony.plan.deferred) == 1
    assert "cap_hit:max_parallel_agents" in colony.plan.rationale
    assert colony.wave is not None
    assert len(colony.wave["results"]) == 1

    # A bounded advisory colony never blocks the separately governed action.
    governed = build_governed_mission(
        workspace_id="ws-budget",
        mission_id="mission-budget",
        task_id="task-budget",
    )
    executed = await execute_governed_task(governed)
    assert executed.status is Status.COMPLETED
    assert governed.calls == [1]


@pytest.mark.asyncio
async def test_oversized_or_duplicate_roster_is_rejected_before_dispatch():
    plan = build_strategic_plan()
    colony = await run_colony(
        plan=plan,
        limits=SwarmLimits(
            max_agents=2,
            max_parallel_agents=2,
            max_agents_per_task=1,
            max_total_estimated_tokens=4000,
        ),
        mission_id="mission-roster",
        workspace_id="ws-roster",
    )
    assert colony.runtime is not None
    agent_ids = [candidate.agent_id for candidate in colony.plan.selected]
    assert len(agent_ids) == 2

    oversized = agent_ids + ["swarm-extra-1", "swarm-extra-2", "swarm-extra-3"]
    assert len(oversized) > MAX_AGENTS_PER_RUN
    with pytest.raises(MissionTransitionRejected, match="worker_run_agent_count_out_of_range"):
        await _wave(colony.runtime, "mission-roster", oversized, workspace_id="ws-roster")

    with pytest.raises(MissionTransitionRejected, match="worker_run_duplicate_agent_ids"):
        await _wave(
            colony.runtime,
            "mission-roster",
            [agent_ids[0], agent_ids[0]],
            workspace_id="ws-roster",
        )


@pytest.mark.asyncio
async def test_overlapping_wave_for_same_mission_is_rejected():
    plan = build_strategic_plan()
    started = asyncio.Event()
    release = asyncio.Event()

    running = asyncio.create_task(
        run_colony(
            plan=plan,
            limits=SwarmLimits(
                max_agents=2,
                max_parallel_agents=2,
                max_agents_per_task=1,
                max_total_estimated_tokens=4000,
            ),
            mission_id="mission-overlap",
            workspace_id="ws-overlap",
            started=started,
            release=release,
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2)

    try:
        with pytest.raises(
            MissionTransitionRejected, match="worker_wave_already_running_for_mission"
        ):
            await _wave(ColonyRuntime([]), "mission-overlap", ["swarm-any"])
    finally:
        release.set()

    colony = await asyncio.wait_for(running, timeout=2)
    assert colony.wave is not None
    assert colony.wave["status"] == "completed"


async def _wave(runtime, mission_id: str, agent_ids, *, workspace_id: str = "ws-overlap"):
    from services.director.orchestration.worker_loop import run_spawned_wave

    return await run_spawned_wave(
        runtime,
        mission_id=mission_id,
        workspace_id=workspace_id,
        agent_ids=agent_ids,
        objectives={agent_id: "objective" for agent_id in agent_ids},
        idempotency_prefix=f"wave-{mission_id}",
        correlation_id=f"corr-{mission_id}",
    )


# ---------------------------------------------------------------------------
# Tenant isolation and denied permissions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_outside_admitted_workspace_is_denied_before_side_effect():
    governed = build_governed_mission(
        workspace_id="ws-tenant-a",
        mission_id="mission-tenant-shared",
        task_id="task-tenant-a",
    )
    outside = build_mission_task(
        task_id="task-tenant-b",
        mission_id="mission-tenant-shared",
        workspace_id="ws-tenant-b",
        decision_id=governed.decision.decision_id,
        idempotency_key="idem-tenant-b",
        action_type=ORGANISM_ACTION,
    )
    governed.director.tasks[outside.id] = outside

    result = await governed.director._execute_async(outside.id)

    assert result.status is Status.FLAGGED
    assert result.error == "mission_authority_denied:mission_admission_required"
    assert governed.calls == [], "a cross-tenant task must not reach the handler"


@pytest.mark.asyncio
async def test_denied_workspace_authorization_fails_before_adapter():
    plan = build_strategic_plan()
    colony = await run_colony(
        plan=plan,
        limits=SwarmLimits(
            max_agents=1,
            max_parallel_agents=1,
            max_agents_per_task=1,
            max_total_estimated_tokens=4000,
        ),
        mission_id="mission-denied",
        workspace_id="ws-denied",
        deny_agents={"*"},
    )
    assert colony.runtime is not None
    assert colony.runtime.calls == [], "the adapter must not run after a policy denial"
    assert colony.wave is not None
    assert colony.wave["status"] == "failed"
    assert [item["status"] for item in colony.wave["results"]] == ["failed"]
    assert colony.wave["results"][0]["reason"] == "workspace_policy_denied"


# ---------------------------------------------------------------------------
# Partial success and uncertainty
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_partial_colony_success_is_truthful():
    plan = build_strategic_plan()
    colony = await run_colony(
        plan=plan,
        limits=SwarmLimits(
            max_agents=2,
            max_parallel_agents=2,
            max_agents_per_task=1,
            max_total_estimated_tokens=4000,
        ),
        mission_id="mission-partial",
        workspace_id="ws-partial",
        fail_first=True,
    )
    assert colony.wave is not None
    statuses = sorted(item["status"] for item in colony.wave["results"])
    assert statuses == ["completed", "failed"]
    assert colony.wave["status"] == "partial"
    assert all(item["status"] != "completed" for item in colony.wave["results"] if item.get("reason"))


@pytest.mark.asyncio
async def test_adapter_crash_is_preserved_as_outcome_unknown():
    plan = build_strategic_plan()
    colony = await run_colony(
        plan=plan,
        limits=SwarmLimits(
            max_agents=2,
            max_parallel_agents=2,
            max_agents_per_task=1,
            max_total_estimated_tokens=4000,
        ),
        mission_id="mission-unknown",
        workspace_id="ws-unknown",
        crash_agents={"*"},
    )
    assert colony.wave is not None
    assert [item["status"] for item in colony.wave["results"]] == ["outcome_unknown", "outcome_unknown"]
    assert colony.wave["status"] == "needs_reconciliation"
    assert all(
        item["status"] != "completed" and item["status"] != "failed"
        for item in colony.wave["results"]
    ), "an uncertain outcome must never be relabelled success or confirmed failure"
