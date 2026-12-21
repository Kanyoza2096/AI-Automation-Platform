"""Regression tests for non-authoritative Director publication receipts.

A finalized advisory mission can hand a governed publish to the durable
outbox. The outbox is the authority for the side effect; the mission journal
must link to it without approving tasks, granting execution authority, or
claiming verification.
"""
from __future__ import annotations

import copy

import pytest

from services.director.orchestration import (
    MissionOrchestrationRuntime,
    MissionRuntimeSnapshot,
    MissionStateMachine,
)
from services.director.orchestration.publication_receipts import (
    PublicationReceiptError,
    build_publication_receipt,
    merge_publication_receipts,
    summarize_publication_receipts,
    validate_publication_receipt,
)
from services.director.orchestration.state_machine import (
    MissionEventCommand,
    MissionTransitionRejected,
)

PLAN_FINGERPRINT = "a" * 64


class PublicationMissionStore:
    """Minimal durable store: mission row, one canonical task, event journal."""

    def __init__(self):
        self.workspace_id = "workspace-runtime-test"
        self.mission_id = "mission-runtime-test"
        self.task_id = "task-runtime-test"
        self.row = {
            "mission_id": self.mission_id,
            "scope_type": "workspace",
            "workspace_id": self.workspace_id,
            "version": 0,
            "status": "admitted",
            "phase": "admission",
            "task_ids": [self.task_id],
            "state_snapshot": MissionStateMachine.initial_state([self.task_id]),
        }
        self.task = {
            "id": self.task_id,
            "scope_type": "workspace",
            "workspace_id": self.workspace_id,
            "status": "approval_required",
            "payload": {
                "id": self.task_id,
                "scope_type": "workspace",
                "workspace_id": self.workspace_id,
                "mission_id": self.mission_id,
                "status": "approval_required",
            },
        }
        self.events = []
        self.idempotency = {}

    async def get_mission(self, *, mission_id, scope_type, workspace_id=None):
        if (
            mission_id != self.mission_id
            or scope_type != "workspace"
            or workspace_id != self.workspace_id
        ):
            return None
        return copy.deepcopy(self.row)

    async def append_event(self, event):
        existing = self.idempotency.get(event.idempotency_key)
        if existing:
            if existing["fingerprint"] != event.request_fingerprint:
                return {"error": "director_mission_event_idempotency_conflict"}
            return {"replayed": True, "version": self.row["version"]}
        if event.expected_version != self.row["version"]:
            return {"error": "director_mission_version_conflict"}
        if event.task_sync:
            raise AssertionError("publication receipt must not carry a task sync")
        version = self.row["version"] + 1
        self.row.update(
            {
                "version": version,
                "status": event.status,
                "phase": event.phase,
                "state_snapshot": copy.deepcopy(dict(event.state_snapshot)),
            }
        )
        self.idempotency[event.idempotency_key] = {
            "fingerprint": event.request_fingerprint
        }
        self.events.append(
            {
                "event_id": f"event-{version}",
                "mission_id": self.mission_id,
                "scope_type": "workspace",
                "workspace_id": self.workspace_id,
                "sequence_number": version,
                "event_type": event.event_type,
                "idempotency_key": event.idempotency_key,
                "actor_type": event.actor_type,
                "actor_id": event.actor_id,
                "request_fingerprint": event.request_fingerprint,
                "task_id": event.task_id,
                "correlation_id": event.correlation_id,
                "payload": copy.deepcopy(dict(event.payload)),
                "status": event.status,
                "phase": event.phase,
            }
        )
        return {"version": version, "event_id": f"event-{version}"}


def _receipt(**overrides):
    values = {
        "outbox_id": "obx_director_1",
        "mission_id": "mission-runtime-test",
        "workspace_id": "workspace-runtime-test",
        "workspace_plan_id": "plan-runtime-test",
        "plan_fingerprint": PLAN_FINGERPRINT,
        "trigger_source": "scheduled",
        "platform": "facebook",
        "draft_task_id": "task-runtime-test",
        "knowledge_task_id": "kb-task-runtime-test",
        "status": "queued",
        "observed_at": "2026-12-19T10:00:00+00:00",
    }
    values.update(overrides)
    return build_publication_receipt(**values)


def _partial_store():
    store = PublicationMissionStore()
    store.row["status"] = "partial"
    store.row["phase"] = "review"
    store.row["state_snapshot"]["task_status"][store.task_id] = "planned"
    store.task["status"] = "planned"
    store.task["payload"]["status"] = "planned"
    return store


def test_receipt_contract_never_carries_authority_or_verification():
    receipt = _receipt()
    assert receipt["authority"] == "none"
    assert receipt["advisory_only"] is True
    assert receipt["execution_authority_granted"] is False
    assert receipt["publish_authority_changed"] is False
    assert receipt["verification_status"] == "not_verified"
    assert validate_publication_receipt(
        receipt,
        mission_id="mission-runtime-test",
        workspace_id="workspace-runtime-test",
    ) == receipt


@pytest.mark.parametrize(
    "override, message",
    [
        ({"plan_fingerprint": "not-a-digest"}, "plan_fingerprint_invalid"),
        ({"status": "success"}, "status_invalid"),
        ({"trigger_source": "manual_replay"}, "trigger_source_invalid"),
    ],
)
def test_receipt_rejects_invalid_status_or_identity_shape(override, message):
    with pytest.raises(PublicationReceiptError, match=message):
        _receipt(**override)


def test_validate_binds_the_receipt_to_its_mission_and_workspace():
    with pytest.raises(PublicationReceiptError, match="mission_mismatch"):
        validate_publication_receipt(
            _receipt(),
            mission_id="mission-other",
            workspace_id="workspace-runtime-test",
        )
    with pytest.raises(PublicationReceiptError, match="workspace_mismatch"):
        validate_publication_receipt(
            _receipt(),
            mission_id="mission-runtime-test",
            workspace_id="workspace-other",
        )


def test_validate_rejects_smuggled_task_state():
    receipt = _receipt()
    receipt["task_status"] = {receipt["draft_task_id"]: "completed"}
    with pytest.raises(PublicationReceiptError, match="keys_invalid"):
        validate_publication_receipt(
            receipt,
            mission_id="mission-runtime-test",
            workspace_id="workspace-runtime-test",
        )


@pytest.mark.asyncio
async def test_terminal_advisory_mission_records_publication_without_executing_tasks():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())

    result = await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(),
        correlation_id="corr-publication",
    )

    assert result.status == "partial"
    assert result.phase == "review"
    # Advisory tasks are still not execution-completed and not verified.
    assert result.state_snapshot["task_status"][store.task_id] == "planned"
    assert store.task["status"] == "planned"
    receipts = result.state_snapshot["publication_receipts"]
    assert len(receipts) == 1
    assert receipts[0]["outbox_id"] == "obx_director_1"
    assert receipts[0]["status"] == "queued"
    assert [event["event_type"] for event in store.events] == ["mission.publication.recorded"]
    assert store.events[0]["task_id"] is None


@pytest.mark.asyncio
async def test_publication_receipt_is_idempotent_per_outbox_status():
    store = _partial_store()
    runtime = MissionOrchestrationRuntime(store=store, adapters=object())

    await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(),
        correlation_id="corr-publication",
    )
    replay = await runtime.record_publication_receipt(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        receipt=_receipt(),
        correlation_id="corr-publication",
    )

    assert len(store.events) == 1
    assert len(replay.state_snapshot["publication_receipts"]) == 1


@pytest.mark.asyncio
async def test_publication_receipt_cannot_be_attached_to_a_task():
    store = _partial_store()
    snapshot = MissionRuntimeSnapshot.from_row(store.row)
    state_machine = MissionStateMachine()

    with pytest.raises(MissionTransitionRejected, match="publication_receipt_task_scope_invalid"):
        state_machine.prepare(
            snapshot,
            MissionEventCommand(
                event_type="mission.publication.recorded",
                idempotency_key="publication:obx_director_1:queued",
                actor_type="director",
                actor_id="director",
                correlation_id="corr-publication",
                task_id=store.task_id,
                payload=_receipt(),
            ),
        )


@pytest.mark.asyncio
async def test_terminal_guard_still_rejects_other_events():
    store = _partial_store()
    snapshot = MissionRuntimeSnapshot.from_row(store.row)
    state_machine = MissionStateMachine()

    with pytest.raises(MissionTransitionRejected, match="mission_is_terminal"):
        state_machine.prepare(
            snapshot,
            MissionEventCommand(
                event_type="mission.completed",
                idempotency_key="mission-completed-after-partial",
                actor_type="director",
                actor_id="director",
                correlation_id="corr-publication",
            ),
        )


def test_merge_keeps_latest_status_per_outbox_and_is_bounded():
    records = []
    for index in range(30):
        records = merge_publication_receipts(
            records,
            _receipt(outbox_id=f"obx_{index}", status="queued"),
        )
    assert len(records) == 20
    assert records[-1]["outbox_id"] == "obx_29"

    records = merge_publication_receipts(records, _receipt(outbox_id="obx_29", status="published"))
    assert records[-1]["status"] == "published"
    assert [item["outbox_id"] for item in records].count("obx_29") == 1


def test_summary_reports_published_side_effect_next_to_unexecuted_tasks():
    summary = summarize_publication_receipts(
        [_receipt(status="queued")],
        outbox_states={
            "obx_director_1": {
                "status": "published",
                "platform_post_reference_present": True,
            }
        },
        task_statuses={"task-runtime-test": "planned"},
    )

    assert summary["classification"] == "published"
    assert summary["platform_post_reference_present"] is True
    assert summary["canonical_tasks_executed"] is False
    assert summary["canonical_tasks_verified"] is False
    assert summary["execution_authority_granted"] is False
    assert summary["verification_status"] == "not_verified"


def test_summary_does_not_turn_a_terminal_claim_into_proof_without_outbox():
    summary = summarize_publication_receipts(
        [_receipt(status="published", platform_post_reference_present=True)],
        outbox_states={},
        task_statuses={"task-runtime-test": "planned"},
    )

    assert summary["classification"] == "receipt_recorded_outbox_missing"
    assert summary["outbox_record_found"] is False


def test_summary_flags_conflicting_terminal_outbox_state():
    summary = summarize_publication_receipts(
        [_receipt(status="published", platform_post_reference_present=True)],
        outbox_states={
            "obx_director_1": {
                "status": "failed",
                "platform_post_reference_present": False,
            }
        },
        task_statuses={"task-runtime-test": "planned"},
    )

    assert summary["classification"] == "inconsistent"
    assert summary["inconsistent"] is True


def test_summary_downgrades_published_without_a_post_reference():
    summary = summarize_publication_receipts(
        [_receipt(status="queued")],
        outbox_states={
            "obx_director_1": {
                "status": "published",
                "platform_post_reference_present": False,
            }
        },
        task_statuses={"task-runtime-test": "planned"},
    )

    assert summary["classification"] == "published_without_reference"
    assert summary["provider_outcome_uncertain"] is True


def test_summary_without_receipts_is_not_started():
    summary = summarize_publication_receipts(
        [], outbox_states={}, task_statuses={"task-runtime-test": "planned"}
    )
    assert summary["classification"] == "not_started"
    assert summary["receipt_count"] == 0


def test_publication_projection_reconciles_live_outbox_without_claiming_execution(monkeypatch):
    from services.director import api
    import core.publish_outbox as outbox_module

    class FakeOutboxItem:
        status = "published"
        platform_post_id = "fb-post-123"

    monkeypatch.setattr(
        outbox_module.publish_outbox,
        "get",
        lambda item_id, workspace_id=None: FakeOutboxItem(),
    )

    projection = api._publication_projection(
        {
            "publication_receipts": [_receipt(status="queued")],
            "task_status": {"task-runtime-test": "planned"},
        },
        workspace_id="workspace-runtime-test",
    )

    assert projection["classification"] == "published"
    assert projection["platform_post_reference_present"] is True
    assert projection["canonical_tasks_executed"] is False
    assert projection["canonical_tasks_verified"] is False
    assert projection["execution_authority_granted"] is False


def test_publication_projection_does_not_invent_a_success_when_outbox_is_missing(monkeypatch):
    from services.director import api
    import core.publish_outbox as outbox_module

    monkeypatch.setattr(
        outbox_module.publish_outbox,
        "get",
        lambda item_id, workspace_id=None: None,
    )

    projection = api._publication_projection(
        {
            "publication_receipts": [
                _receipt(status="published", platform_post_reference_present=True)
            ],
            "task_status": {"task-runtime-test": "planned"},
        },
        workspace_id="workspace-runtime-test",
    )

    assert projection["classification"] == "receipt_recorded_outbox_missing"
    assert projection["outbox_record_found"] is False
    assert projection["canonical_tasks_executed"] is False


def test_summary_distinguishes_outbox_lookup_failure_from_missing_row():
    receipt = _receipt(status="published", platform_post_reference_present=True)
    summary = summarize_publication_receipts(
        [receipt],
        outbox_states={"obx_director_1": {"lookup_error": True}},
        task_statuses={"task-runtime-test": "planned"},
    )

    assert summary["classification"] == "outbox_lookup_unavailable"
    assert summary["outbox_record_found"] is False
    assert summary["provider_outcome_uncertain"] is True
    assert summary["canonical_tasks_executed"] is False
    assert summary["canonical_tasks_verified"] is False


def test_projection_preserves_outbox_lookup_error_as_uncertain(monkeypatch):
    from services.director import api
    import core.publish_outbox as outbox_module

    def unavailable(item_id, workspace_id=None):
        raise RuntimeError("temporary storage read failure")

    monkeypatch.setattr(outbox_module.publish_outbox, "get", unavailable)
    projection = api._publication_projection(
        {
            "publication_receipts": [
                _receipt(status="queued")
            ],
            "task_status": {"task-runtime-test": "planned"},
        },
        workspace_id="workspace-runtime-test",
    )

    assert projection["classification"] == "outbox_lookup_unavailable"
    assert projection["provider_outcome_uncertain"] is True
    assert projection["outbox_record_found"] is False


def test_summary_reports_missing_outbox_for_queued_receipt_after_successful_lookup():
    summary = summarize_publication_receipts(
        [_receipt(status="queued")],
        outbox_states={},
        task_statuses={"task-runtime-test": "planned"},
    )

    assert summary["classification"] == "receipt_recorded_outbox_missing"
    assert summary["outbox_record_found"] is False
    assert summary["canonical_tasks_executed"] is False
    assert summary["canonical_tasks_verified"] is False
    assert summary["execution_authority_granted"] is False


def test_projection_reports_missing_outbox_for_queued_receipt(monkeypatch):
    from services.director import api
    import core.publish_outbox as outbox_module

    monkeypatch.setattr(
        outbox_module.publish_outbox,
        "get",
        lambda item_id, workspace_id=None: None,
    )

    projection = api._publication_projection(
        {
            "publication_receipts": [_receipt(status="queued")],
            "task_status": {"task-runtime-test": "planned"},
        },
        workspace_id="workspace-runtime-test",
    )

    assert projection["classification"] == "receipt_recorded_outbox_missing"
    assert projection["outbox_record_found"] is False
    assert projection["canonical_tasks_executed"] is False
    assert projection["canonical_tasks_verified"] is False
