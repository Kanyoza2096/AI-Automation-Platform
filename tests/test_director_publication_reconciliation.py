"""Terminal publication receipt reconciliation against the durable outbox.

A publication outcome is authoritative in the durable publish outbox. This
suite pins the reconciliation contract: a terminal outbox status already linked
to a mission is appended to the mission journal exactly once, while a missing
row, cross-workspace row, contradictory terminal state or stale observation
fails closed and never becomes a success or a task/authority mutation.
"""
from __future__ import annotations

import asyncio

import pytest

from services.director.orchestration import (
    MissionOrchestrationRuntime,
)
from services.director.orchestration.publication_receipts import (
    PublicationReceiptError,
    plan_terminal_publication_receipts,
    summarize_publication_receipts,
)
from tests.test_director_publication_receipts import (
    PLAN_FINGERPRINT,
    PublicationMissionStore,
    _partial_store,
    _receipt,
)

WORKSPACE_ID = "workspace-runtime-test"
MISSION_ID = "mission-runtime-test"
OUTBOX_ID = "obx_director_1"
TASK_ID = "task-runtime-test"
PLAN_ID = "plan-runtime-test"
KB_TASK_ID = "kb-task-runtime-test"


def _outbox_record(
    *,
    status="published",
    workspace_id=WORKSPACE_ID,
    mission_id=MISSION_ID,
    platform_post_reference_present=True,
    updated_at="2026-12-19T10:05:00+00:00",
    published_at=None,
    handoff=None,
):
    handoff_record = {
        "mission_id": mission_id,
        "workspace_plan_id": PLAN_ID,
        "draft_task_id": TASK_ID,
        "knowledge_task_id": KB_TASK_ID,
        "plan_fingerprint": PLAN_FINGERPRINT,
        "trigger_source": "scheduled",
    }
    if handoff is not None:
        handoff_record.update(handoff)
    return {
        "outbox_id": OUTBOX_ID,
        "workspace_id": workspace_id,
        "status": status,
        "platform": "facebook",
        "automation_job_id": None,
        "correlation_id": "corr-publication",
        "platform_post_reference_present": platform_post_reference_present,
        "updated_at": updated_at,
        "published_at": published_at,
        "handoff": handoff_record,
    }


def _plan(recorded, record, *, outbox_id=None):
    return plan_terminal_publication_receipts(
        recorded,
        {} if record is None else {OUTBOX_ID: record},
        mission_id=MISSION_ID,
        workspace_id=WORKSPACE_ID,
        outbox_id=outbox_id,
    )


# --------------------------------------------------------------------------
# Planner: every terminal status, linkage, and fail-closed cases
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "terminal",
    ["published", "uncertain", "failed", "dead"],
)
def test_planner_appends_every_terminal_status(terminal):
    record = _outbox_record(
        status=terminal,
        published_at="2026-12-19T10:04:00+00:00" if terminal == "published" else None,
    )
    plan = _plan([_receipt(status="queued")], record)

    assert plan["has_blocked"] is False
    assert len(plan["to_append"]) == 1
    receipt = plan["to_append"][0]
    assert receipt["status"] == terminal
    assert receipt["outbox_id"] == OUTBOX_ID
    assert receipt["mission_id"] == MISSION_ID
    assert receipt["workspace_id"] == WORKSPACE_ID
    assert receipt["authority"] == "none"
    assert receipt["advisory_only"] is True
    assert receipt["execution_authority_granted"] is False
    assert receipt["publish_authority_changed"] is False
    assert receipt["verification_status"] == "not_verified"
    assert plan["outcomes"][0]["outcome"] == "append"


def test_planner_blocks_a_cross_workspace_outbox_row():
    record = _outbox_record(workspace_id="workspace-other")
    plan = _plan([_receipt(status="queued")], record)

    assert plan["to_append"] == []
    assert plan["has_blocked"] is True
    assert plan["blocked"][0]["outcome"] == "linkage_mismatch"
    assert plan["blocked"][0]["reason"] == "workspace_mismatch"


def test_planner_blocks_a_mission_linkage_mismatch():
    record = _outbox_record(handoff={"mission_id": "mission-other"})
    plan = _plan([_receipt(status="queued")], record)

    assert plan["to_append"] == []
    assert plan["blocked"][0]["reason"] == "mission_linkage_mismatch"


def test_planner_blocks_a_missing_outbox_row():
    plan = _plan([_receipt(status="queued")], None)

    assert plan["to_append"] == []
    assert plan["has_blocked"] is True
    assert plan["blocked"][0]["outcome"] == "outbox_missing"
    assert plan["blocked"][0]["reason"] == "durable_outbox_row_not_found"


def test_planner_blocks_an_outbox_id_mismatch():
    record = _outbox_record()
    record["outbox_id"] = "obx-different"
    plan = _plan([_receipt(status="queued")], record)

    assert plan["to_append"] == []
    assert plan["blocked"][0]["outcome"] == "linkage_mismatch"
    assert plan["blocked"][0]["reason"] == "outbox_id_mismatch"


def test_planner_blocks_a_missing_durable_timestamp():
    record = _outbox_record(status="failed", updated_at=None)
    plan = _plan([_receipt(status="queued")], record)

    assert plan["to_append"] == []
    assert plan["blocked"][0]["outcome"] == "outbox_timestamp_missing"


def test_planner_duplicate_terminal_status_is_already_reconciled():
    plan = _plan([_receipt(status="published")], _outbox_record(status="published"))

    assert plan["to_append"] == []
    assert plan["has_blocked"] is False
    assert plan["outcomes"][0]["outcome"] == "already_reconciled"


def test_planner_out_of_order_stale_observation_does_not_regress_published():
    # The journal already recorded published; a stale uncertain observation
    # arrives afterwards. It must not overwrite the published outcome.
    plan = _plan([_receipt(status="published")], _outbox_record(status="uncertain"))

    assert plan["to_append"] == []
    assert plan["has_blocked"] is True
    assert plan["blocked"][0]["outcome"] == "conflicting_terminal_state"


def test_planner_conflicting_terminal_state_fails_closed():
    plan = _plan([_receipt(status="published")], _outbox_record(status="failed"))

    assert plan["to_append"] == []
    assert plan["blocked"][0]["outcome"] == "conflicting_terminal_state"


def test_planner_allows_uncertain_to_resolve_to_published():
    plan = _plan([_receipt(status="uncertain")], _outbox_record(status="published"))

    assert plan["has_blocked"] is False
    assert plan["to_append"][0]["status"] == "published"


def test_planner_allows_failed_to_escalate_to_dead():
    plan = _plan([_receipt(status="failed")], _outbox_record(status="dead"))

    assert plan["has_blocked"] is False
    assert plan["to_append"][0]["status"] == "dead"


def test_planner_rejects_a_requested_outbox_not_linked_to_the_mission():
    plan = _plan(
        [_receipt(status="queued")], _outbox_record(), outbox_id="obx-unlinked"
    )

    assert plan["to_append"] == []
    assert plan["blocked"][0]["outcome"] == "outbox_not_linked"


def test_planner_records_published_without_reference_without_claiming_success():
    plan = _plan(
        [_receipt(status="queued")],
        _outbox_record(status="published", platform_post_reference_present=False),
    )

    assert plan["to_append"][0]["status"] == "published"
    assert plan["to_append"][0]["platform_post_reference_present"] is False
    summary = summarize_publication_receipts(
        plan["to_append"],
        outbox_states={
            OUTBOX_ID: {"status": "published", "platform_post_reference_present": False}
        },
        task_statuses={TASK_ID: "planned"},
    )
    assert summary["classification"] == "published_without_reference"
    assert summary["canonical_tasks_executed"] is False
    assert summary["canonical_tasks_verified"] is False


def test_terminal_receipt_build_rejects_a_non_terminal_status():
    from services.director.orchestration.publication_receipts import (
        build_terminal_publication_receipt,
    )

    with pytest.raises(PublicationReceiptError, match="status_invalid"):
        build_terminal_publication_receipt(
            _receipt(status="queued"),
            status="queued",
            observed_at="2026-12-19T10:05:00+00:00",
        )


# --------------------------------------------------------------------------
# Runtime: append, idempotency, retry, and no task/authority mutation
# --------------------------------------------------------------------------


def _configure_partial(store):
    store.row["status"] = "partial"
    store.row["phase"] = "review"
    store.row["state_snapshot"]["task_status"][store.task_id] = "planned"
    store.task["status"] = "planned"
    store.task["payload"]["status"] = "planned"
    return store


async def _seed_queued(runtime, store):
    await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(status="queued"),
        correlation_id="corr-publication",
    )


@pytest.mark.asyncio
async def test_runtime_appends_terminal_receipt_without_mutating_tasks_or_authority():
    store = _partial_store()
    store.row["state_snapshot"]["authority"] = "none"
    store.row["state_snapshot"]["advisory_only"] = True
    store.row["state_snapshot"]["execution_authority_granted"] = False
    store.row["state_snapshot"]["external_actions_authorized"] = False
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await _seed_queued(runtime, store)

    result = await runtime.reconcile_publication_receipts(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        outbox_records={OUTBOX_ID: _outbox_record(status="published")},
        correlation_id="corr-publication",
    )

    assert result["has_blocked"] is False
    assert result["appended_outbox_ids"] == [OUTBOX_ID]
    assert result["status"] == "partial"
    assert result["phase"] == "review"

    # Mission status/phase, canonical task state, and authority are untouched.
    assert store.row["status"] == "partial"
    assert store.row["phase"] == "review"
    assert store.row["state_snapshot"]["task_status"][TASK_ID] == "planned"
    assert store.task["status"] == "planned"
    assert store.row["state_snapshot"]["authority"] == "none"
    assert store.row["state_snapshot"]["advisory_only"] is True
    assert store.row["state_snapshot"]["execution_authority_granted"] is False
    assert store.row["state_snapshot"]["external_actions_authorized"] is False

    receipts = store.row["state_snapshot"]["publication_receipts"]
    assert len(receipts) == 1
    assert receipts[0]["status"] == "published"
    assert receipts[0]["verification_status"] == "not_verified"

    # Every event is metadata-only: no task scope, no task sync.
    assert all(event["task_id"] is None for event in store.events)
    assert [event["event_type"] for event in store.events] == [
        "mission.publication.recorded",
        "mission.publication.recorded",
    ]


@pytest.mark.asyncio
async def test_runtime_duplicate_callback_is_idempotent():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await _seed_queued(runtime, store)
    record = _outbox_record(status="published")

    first = await runtime.reconcile_publication_receipts(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        outbox_records={OUTBOX_ID: record},
        correlation_id="corr-publication",
    )
    second = await runtime.reconcile_publication_receipts(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        outbox_records={OUTBOX_ID: record},
        correlation_id="corr-publication",
    )

    assert first["appended_outbox_ids"] == [OUTBOX_ID]
    assert second["appended_outbox_ids"] == []
    assert second["outcomes"][0]["outcome"] == "already_reconciled"
    # queued admission + one published transition, never a duplicate.
    assert len(store.events) == 2


@pytest.mark.asyncio
async def test_runtime_blocks_a_missing_outbox_and_appends_nothing():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await _seed_queued(runtime, store)
    before = len(store.events)

    result = await runtime.reconcile_publication_receipts(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        outbox_records={},
        correlation_id="corr-publication",
    )

    assert result["has_blocked"] is True
    assert result["blocked"][0]["outcome"] == "outbox_missing"
    assert result["appended_outbox_ids"] == []
    assert len(store.events) == before


@pytest.mark.asyncio
async def test_runtime_blocks_a_conflicting_terminal_state():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await _seed_queued(runtime, store)

    failed = await runtime.reconcile_publication_receipts(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        outbox_records={OUTBOX_ID: _outbox_record(status="failed")},
        correlation_id="corr-publication",
    )
    assert failed["appended_outbox_ids"] == [OUTBOX_ID]
    events_after_failed = len(store.events)

    conflicting = await runtime.reconcile_publication_receipts(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        outbox_records={OUTBOX_ID: _outbox_record(status="published")},
        correlation_id="corr-publication",
    )

    assert conflicting["has_blocked"] is True
    assert conflicting["blocked"][0]["outcome"] == "conflicting_terminal_state"
    assert len(store.events) == events_after_failed
    assert store.row["state_snapshot"]["publication_receipts"][0]["status"] == "failed"


@pytest.mark.asyncio
async def test_runtime_retries_a_version_conflict_without_duplicating():
    class FlakyStore(PublicationMissionStore):
        def __init__(self):
            super().__init__()
            self.fail_next_append = False

        async def append_event(self, event):
            if self.fail_next_append:
                self.fail_next_append = False
                return {"error": "director_mission_version_conflict"}
            return await super().append_event(event)

    store = _configure_partial(FlakyStore())
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await _seed_queued(runtime, store)

    store.fail_next_append = True
    result = await runtime.reconcile_publication_receipts(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        outbox_records={OUTBOX_ID: _outbox_record(status="published")},
        correlation_id="corr-publication",
    )

    assert result["concurrency_conflict"] is False
    assert result["appended_outbox_ids"] == [OUTBOX_ID]
    assert len(store.events) == 2


@pytest.mark.asyncio
async def test_runtime_concurrent_reconciliation_appends_once():
    class InterleavingStore(PublicationMissionStore):
        async def append_event(self, event):
            await asyncio.sleep(0)
            return await super().append_event(event)

    store = _configure_partial(InterleavingStore())
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await _seed_queued(runtime, store)

    record = _outbox_record(status="published")
    results = await asyncio.gather(
        runtime.reconcile_publication_receipts(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            outbox_records={OUTBOX_ID: record},
            correlation_id="corr-publication",
        ),
        runtime.reconcile_publication_receipts(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            outbox_records={OUTBOX_ID: record},
            correlation_id="corr-publication",
        ),
    )

    published_events = [
        event for event in store.events
        if event["payload"].get("status") == "published"
    ]
    assert len(published_events) == 1
    assert len(store.events) == 2
    assert all(result["has_blocked"] is False for result in results)
    assert store.row["state_snapshot"]["publication_receipts"][0]["status"] == "published"


# --------------------------------------------------------------------------
# API projection helper: outbox record loading is tenant-scoped and bounded
# --------------------------------------------------------------------------


def test_outbox_record_loader_is_tenant_scoped(monkeypatch):
    from services.director import api
    import core.publish_outbox as outbox_module

    class FakeItem:
        id = OUTBOX_ID
        workspace_id = WORKSPACE_ID
        status = "published"
        platform = "facebook"
        automation_job_id = None
        correlation_id = "corr-publication"
        platform_post_id = "fb-post-123"
        updated_at = None
        published_at = None
        payload = {
            "director_handoff": {
                "mission_id": MISSION_ID,
                "workspace_plan_id": PLAN_ID,
                "draft_task_id": TASK_ID,
                "knowledge_task_id": KB_TASK_ID,
                "plan_fingerprint": PLAN_FINGERPRINT,
                "trigger_source": "scheduled",
            }
        }

    def fake_get(item_id, workspace_id=None):
        # Mirror the real tenant isolation: a foreign workspace gets nothing.
        if item_id != OUTBOX_ID or workspace_id != WORKSPACE_ID:
            return None
        return FakeItem()

    monkeypatch.setattr(outbox_module.publish_outbox, "get", fake_get)

    records = api._load_publication_outbox_records(
        [{"outbox_id": OUTBOX_ID}], workspace_id=WORKSPACE_ID
    )
    assert records[OUTBOX_ID]["status"] == "published"
    assert records[OUTBOX_ID]["handoff"]["mission_id"] == MISSION_ID
    assert records[OUTBOX_ID]["platform_post_reference_present"] is True

    cross_tenant = api._load_publication_outbox_records(
        [{"outbox_id": OUTBOX_ID}], workspace_id="workspace-other"
    )
    assert cross_tenant == {}


def test_outbox_record_loader_preserves_lookup_failure_as_unavailable(monkeypatch):
    from services.director import api
    import core.publish_outbox as outbox_module

    def unavailable(item_id, workspace_id=None):
        raise RuntimeError("temporary database read failure")

    monkeypatch.setattr(outbox_module.publish_outbox, "get", unavailable)

    with pytest.raises(api.PublicationOutboxLookupUnavailable, match="outbox_lookup_unavailable"):
        api._load_publication_outbox_records(
            [{"outbox_id": OUTBOX_ID}], workspace_id=WORKSPACE_ID
        )


def test_outbox_record_loader_keeps_confirmed_absence_distinct(monkeypatch):
    from services.director import api
    import core.publish_outbox as outbox_module

    monkeypatch.setattr(
        outbox_module.publish_outbox, "get", lambda item_id, workspace_id=None: None
    )

    records = api._load_publication_outbox_records(
        [{"outbox_id": OUTBOX_ID}], workspace_id=WORKSPACE_ID
    )
    assert records == {}
