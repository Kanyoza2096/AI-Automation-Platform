"""Journal-layer guard against publication-receipt status regression.

The durable publish outbox is authoritative for a publication outcome. These
tests pin the journal invariant that a terminal observation, once recorded on a
mission, cannot be overwritten by a staler admission (for example a retried
handoff that recomputes a deterministic outbox id after the durable row was
archived). Before this guard a ``queued`` record silently erased a recorded
``published`` observation, so the mission under-reported a real publication.
"""
from __future__ import annotations

import pytest

from services.director.orchestration import MissionOrchestrationRuntime
from services.director.orchestration.publication_receipt_journal import (
    PublicationReceiptTransitionError,
    guard_publication_receipt_transition,
    latest_status_for_outbox,
)
from services.director.orchestration.publication_receipts import (
    summarize_publication_receipts,
)
from services.director.orchestration.state_machine import (
    MissionEventCommand,
    MissionStateMachine,
    MissionTransitionRejected,
)
from tests.test_director_publication_receipts import (
    _partial_store,
    _receipt,
)

OUTBOX = "obx_director_1"


def _records(*statuses):
    return [_receipt(status=status) for status in statuses]


# --------------------------------------------------------------------------
# Pure guard: transition matrix
# --------------------------------------------------------------------------


def test_first_record_has_no_prior_and_is_allowed():
    guard_publication_receipt_transition([], _receipt(status="queued"))


@pytest.mark.parametrize("status", ["queued", "published", "uncertain", "failed", "held", "dead"])
def test_same_status_repeat_is_allowed(status):
    guard_publication_receipt_transition(
        _records(status), _receipt(status=status)
    )


@pytest.mark.parametrize(
    "prior,incoming",
    [
        ("published", "queued"),
        ("published", "held"),
        ("published", "uncertain"),
        ("published", "failed"),
        ("published", "dead"),
        ("dead", "published"),
        ("dead", "queued"),
        ("dead", "failed"),
    ],
)
def test_immutable_terminal_never_changes(prior, incoming):
    with pytest.raises(PublicationReceiptTransitionError, match="terminal_regression"):
        guard_publication_receipt_transition(
            _records(prior), _receipt(status=incoming)
        )


@pytest.mark.parametrize("incoming", ["queued", "published", "uncertain", "held"])
def test_failed_may_not_become_anything_but_dead(incoming):
    with pytest.raises(PublicationReceiptTransitionError, match="terminal_regression"):
        guard_publication_receipt_transition(
            _records("failed"), _receipt(status=incoming)
        )


def test_failed_escalates_to_dead():
    guard_publication_receipt_transition(_records("failed"), _receipt(status="dead"))


@pytest.mark.parametrize(
    "prior,incoming",
    [
        ("queued", "published"),
        ("queued", "uncertain"),
        ("queued", "failed"),
        ("queued", "held"),
        ("held", "published"),
        ("uncertain", "published"),
        ("uncertain", "failed"),
        ("uncertain", "dead"),
    ],
)
def test_non_final_status_may_progress(prior, incoming):
    guard_publication_receipt_transition(
        _records(prior), _receipt(status=incoming)
    )


def test_latest_status_is_scoped_per_outbox():
    records = [
        _receipt(outbox_id="obx_a", status="published"),
        _receipt(outbox_id="obx_b", status="queued"),
    ]
    assert latest_status_for_outbox(records, "obx_a") == "published"
    assert latest_status_for_outbox(records, "obx_b") == "queued"
    assert latest_status_for_outbox(records, "obx_missing") is None


def test_guard_ignores_a_different_outbox():
    # A published record for another outbox must not block this outbox.
    guard_publication_receipt_transition(
        [_receipt(outbox_id="obx_other", status="published")],
        _receipt(outbox_id=OUTBOX, status="queued"),
    )


# --------------------------------------------------------------------------
# Runtime: the durable journal cannot regress a terminal receipt
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_queued_after_published_is_rejected_and_preserved():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())

    await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(status="published", platform_post_reference_present=True),
        correlation_id="corr-publication",
    )
    events_after_publish = len(store.events)

    with pytest.raises(MissionTransitionRejected, match="terminal_regression"):
        await runtime.record_publication_receipt(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            receipt=_receipt(status="queued"),
            correlation_id="corr-publication",
        )

    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    statuses = [item["status"] for item in snapshot.state_snapshot["publication_receipts"]]
    assert statuses == ["published"]
    # The rejected transition appended no durable event.
    assert len(store.events) == events_after_publish


@pytest.mark.asyncio
async def test_stale_failed_after_published_is_rejected():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(status="published", platform_post_reference_present=True),
        correlation_id="corr-publication",
    )
    with pytest.raises(MissionTransitionRejected, match="terminal_regression"):
        await runtime.record_publication_receipt(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            receipt=_receipt(status="failed"),
            correlation_id="corr-publication",
        )


@pytest.mark.asyncio
async def test_queued_then_published_is_recorded():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(status="queued"),
        correlation_id="corr-publication",
    )
    snapshot = await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(status="published", platform_post_reference_present=True),
        correlation_id="corr-publication",
    )
    statuses = [item["status"] for item in snapshot.state_snapshot["publication_receipts"]]
    assert statuses == ["published"]


@pytest.mark.asyncio
async def test_summary_after_rejected_regression_still_reports_published():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())
    await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(status="published", platform_post_reference_present=True),
        correlation_id="corr-publication",
    )
    with pytest.raises(MissionTransitionRejected):
        await runtime.record_publication_receipt(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            receipt=_receipt(status="queued"),
            correlation_id="corr-publication",
        )
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    summary = summarize_publication_receipts(
        snapshot.state_snapshot["publication_receipts"],
        outbox_states={},
        task_statuses=snapshot.state_snapshot["task_status"],
    )
    # A published receipt whose live row is absent is "missing", never queued.
    assert summary["classification"] == "receipt_recorded_outbox_missing"


def test_state_machine_prepare_rejects_regression_directly():
    store = _partial_store()
    store.row["state_snapshot"]["publication_receipts"] = [
        _receipt(status="published", platform_post_reference_present=True)
    ]
    from services.director.orchestration import MissionRuntimeSnapshot

    snapshot = MissionRuntimeSnapshot.from_row(store.row)
    machine = MissionStateMachine()
    with pytest.raises(MissionTransitionRejected, match="terminal_regression"):
        machine.prepare(
            snapshot,
            MissionEventCommand(
                event_type="mission.publication.recorded",
                idempotency_key="publication:obx_director_1:queued",
                actor_type="director",
                actor_id="director",
                correlation_id="corr-publication",
                payload=_receipt(status="queued"),
            ),
        )
