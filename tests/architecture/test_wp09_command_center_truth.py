"""WP-09 command-center truth tests."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from services.director.command_center_truth import (
    CommandCenterReadModel,
    CommandCenterTruthError,
)
from services.director.orchestration.mission_control_projection import (
    summarize_workspace_objective,
)


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def model(now=NOW):
    return CommandCenterReadModel(now=lambda: now)


def test_fresh_section_is_available_with_source_and_evidence():
    section = model().publish(
        workspace_id="ws-a",
        section="mission_progress",
        source="director.mission_runtime",
        payload={"completed": 3, "total": 5},
        observed_at=NOW - timedelta(seconds=10),
        evidence_refs=("evidence:mission:1",),
    )

    assert section.state == "AVAILABLE"
    assert section.freshness_seconds == 10
    assert section.source == "director.mission_runtime"
    assert section.to_dict()["read_only"] is True
    assert section.to_dict()["execution_authority_granted"] is False


def test_missing_source_is_unavailable_not_fabricated():
    section = model().publish(
        workspace_id="ws-a",
        section="revenue",
        source=None,
        payload={"revenue": 100},
        observed_at=NOW,
    )

    assert section.state == "UNAVAILABLE"
    assert section.payload is None
    assert section.reason == "source_missing"


def test_missing_payload_is_unavailable():
    section = model().publish(
        workspace_id="ws-a",
        section="revenue",
        source="finance.read_model",
        payload=None,
        observed_at=NOW,
    )

    assert section.state == "UNAVAILABLE"
    assert section.reason == "payload_missing"


def test_missing_observation_time_is_unknown():
    section = model().publish(
        workspace_id="ws-a",
        section="revenue",
        source="finance.read_model",
        payload={"revenue": 100},
        observed_at=None,
    )

    assert section.state == "UNKNOWN"
    assert section.reason == "observed_at_missing"


def test_stale_section_is_visible():
    section = model().publish(
        workspace_id="ws-a",
        section="worker_health",
        source="worker.heartbeat",
        payload={"alive": True},
        observed_at=NOW - timedelta(minutes=10),
        max_age_seconds=60,
    )

    assert section.state == "STALE"
    assert section.freshness_seconds == 600
    assert section.reason == "source_stale"


def test_snapshot_is_read_only_and_cannot_execute():
    subject = model()
    subject.publish(
        workspace_id="ws-a",
        section="mission_progress",
        source="director.mission_runtime",
        payload={"completed": 1},
        observed_at=NOW,
    )

    snapshot = subject.snapshot("ws-a")

    assert snapshot.to_dict()["read_only"] is True
    assert snapshot.to_dict()["can_execute"] is False
    assert not hasattr(subject, "execute")
    assert not hasattr(subject, "dispatch")


def test_invalid_truth_state_cannot_be_constructed():
    with pytest.raises(CommandCenterTruthError, match="section_state_invalid"):
        from services.director.command_center_truth import SectionTruth

        SectionTruth(
            workspace_id="ws-a",
            section="x",
            state="PROBABLY_FINE",
            source="s",
            observed_at=None,
            freshness_seconds=None,
            evidence_refs=(),
            payload=None,
            reason="test",
        )

def test_snapshot_and_section_reads_are_workspace_scoped():
    subject = model()
    subject.publish(
        workspace_id="ws-a",
        section="mission_progress",
        source="director.ws-a",
        payload={"completed": 1},
        observed_at=NOW,
    )
    subject.publish(
        workspace_id="ws-b",
        section="mission_progress",
        source="director.ws-b",
        payload={"completed": 9},
        observed_at=NOW,
    )

    snapshot_a = subject.snapshot("ws-a")
    snapshot_b = subject.snapshot("ws-b")

    assert [item.payload["completed"] for item in snapshot_a.sections] == [1]
    assert [item.payload["completed"] for item in snapshot_b.sections] == [9]
    assert subject.section("ws-a", "mission_progress").payload["completed"] == 1
    assert subject.section("ws-b", "mission_progress").payload["completed"] == 9




def test_workspace_objective_projection_preserves_expected_outcome_and_task_count():
    projection = summarize_workspace_objective(
        {
            "objective": "Coordinate the approved work",
            "expected_outcome": "A verified, evidence-backed result",
            "tasks": [
                {"id": "task-a", "acceptance_criteria": ["Evidence attached"]},
                {"id": "task-b", "acceptance_criteria": ["Independent review"]},
            ],
        },
        plan_id="plan-a",
    )

    assert projection["summary"] == "Coordinate the approved work"
    assert projection["expected_outcome"] == "A verified, evidence-backed result"
    assert projection["task_count"] == 2
    assert projection["advisory_only"] is True
    assert projection["execution_authority_granted"] is False


def test_workspace_objective_uses_expected_outcome_when_objective_is_missing():
    projection = summarize_workspace_objective(
        {"expected_outcome": "A verified result", "tasks": []},
        plan_id="plan-b",
    )

    assert projection["summary"] == "A verified result"
    assert projection["expected_outcome"] == "A verified result"
    assert projection["task_count"] == 0
