import pytest

from services.director.orchestration.partial_result import (
    PartialResultPolicy,
    assess_partial_result,
)
from services.director.orchestration.state_machine import MissionRuntimeSnapshot


def snapshot(statuses, results=None, assignments=None, mission_status="running", state_updates=None):
    state = {
        "task_status": dict(statuses),
        "task_results": dict(results or {}),
        "task_assignments": dict(assignments or {}),
    }
    state.update(state_updates or {})
    return MissionRuntimeSnapshot(
        mission_id="mission-1",
        scope_type="workspace",
        workspace_id="workspace-1",
        version=7,
        status=mission_status,
        phase="execution",
        task_ids=tuple(statuses),
        state_snapshot=state,
    )


def verified_result(engine_id="research", capability="research.analyze", summary="done"):
    return {
        "summary": summary,
        "engine_id": engine_id,
        "capability": capability,
        "evidence_refs": ["evidence-1"],
    }


def test_verified_mission_is_complete_and_retains_results():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "verified"},
            results={
                "t1": verified_result(),
                "t2": verified_result("meta", "platform.health", "done t2"),
            },
        ),
        health_classification="HEALTHY",
    )

    assert assessment.classification == "complete"
    assert assessment.readiness_blocked is False
    assert assessment.verified_task_ids == ("t1", "t2")
    assert len(assessment.retained_results) == 2
    assert assessment.retained_results[0].evidence_refs == ("evidence-1",)
    assert assessment.completeness_ratio == 1.0
    assert assessment.confidence_limit == 1.0
    assert assessment.synthesis_permitted is True
    assert assessment.synthesis_limits == ()
    payload = assessment.to_dict()
    assert payload["read_only"] is True
    assert payload["automatic_retry_permitted"] is False
    assert payload["execution_authority_granted"] is False


def test_degraded_mission_is_blocked_by_default_and_preserves_successful_work():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={"t1": verified_result()},
        ),
        health_classification="DEGRADED",
    )

    assert assessment.classification == "blocked"
    assert assessment.readiness_blocked is True
    assert assessment.verified_task_ids == ("t1",)
    assert assessment.failed_task_ids == ("t2",)
    assert len(assessment.retained_results) == 1
    assert "failed_task_threshold_exceeded" in assessment.reason_codes
    assert "failed_task:t2" in assessment.gaps
    assert assessment.completeness_ratio == 0.5
    assert assessment.confidence_limit == 0.0
    assert assessment.synthesis_permitted is False
    assert assessment.synthesis_limits == ("synthesis_blocked",)


def test_partial_completion_requires_explicit_permission():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={"t1": verified_result()},
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(allow_partial_completion=False, max_failed_tasks=1),
    )

    assert assessment.classification == "blocked"
    assert "partial_completion_not_permitted" in assessment.reason_codes


def test_partial_completion_is_allowed_only_with_explicit_policy():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={"t1": verified_result()},
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(allow_partial_completion=True, max_failed_tasks=1),
    )

    assert assessment.classification == "partial"
    assert assessment.readiness_blocked is False
    assert assessment.failed_task_ids == ("t2",)
    assert assessment.retained_results[0].task_id == "t1"
    assert assessment.completeness_ratio == 0.5
    assert assessment.confidence_limit == 0.5
    assert assessment.synthesis_permitted is True
    assert "partial_evidence_only" in assessment.synthesis_limits


def test_partial_synthesis_is_blocked_when_no_verified_results_exist():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "failed", "t2": "blocked"},
            results={
                "t1": {"status": "failed", "reason": "permanent validation failure"},
                "t2": {"status": "blocked", "reason": "dependency failed"},
            },
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(
            allow_partial_completion=True,
            max_failed_tasks=2,
            max_blocked_tasks=2,
        ),
    )

    assert assessment.classification == "blocked"
    assert assessment.verified_task_ids == ()
    assert assessment.completeness_ratio == 0.0
    assert assessment.confidence_limit == 0.0
    assert assessment.synthesis_permitted is False
    assert "no_verified_results_available" in assessment.reason_codes


def test_partial_synthesis_is_blocked_while_any_task_is_unverified():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed", "t3": "executing"},
            results={
                "t1": verified_result(),
                "t2": {"status": "failed", "reason": "provider unavailable"},
            },
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(
            allow_partial_completion=True,
            max_failed_tasks=1,
        ),
    )

    assert assessment.classification == "blocked"
    assert assessment.unverified_task_ids == ("t3",)
    assert assessment.synthesis_permitted is False
    assert "unverified_task_remaining" in assessment.reason_codes


def test_partial_synthesis_is_blocked_while_collaboration_is_unresolved():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={
                "t1": verified_result(),
                "t2": {"status": "failed", "reason": "provider unavailable"},
            },
            state_updates={
                "pending_questions": {"question-1": {"task_id": "t2"}},
                "pending_handoffs": {},
                "unresolved_disagreements": ["disagreement-1"],
            },
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(
            allow_partial_completion=True,
            max_failed_tasks=1,
        ),
    )

    assert assessment.classification == "blocked"
    assert assessment.synthesis_permitted is False
    assert "mission_has_unresolved_collaboration" in assessment.reason_codes
    assert "pending_engine_questions" in assessment.gaps
    assert "unresolved_disagreements" in assessment.gaps


@pytest.mark.parametrize("mission_status", ["failed", "cancelled", "needs_reconciliation"])
def test_terminal_failed_or_unreconciled_mission_never_allows_synthesis(mission_status):
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={
                "t1": verified_result(),
                "t2": {"status": "failed", "reason": "provider unavailable"},
            },
            mission_status=mission_status,
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(
            allow_partial_completion=True,
            max_failed_tasks=1,
        ),
    )

    assert assessment.classification == "blocked"
    assert assessment.synthesis_permitted is False
    assert "mission_status_not_eligible_for_synthesis" in assessment.reason_codes


def test_failed_task_threshold_blocks_partial_completion():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={"t1": verified_result()},
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(allow_partial_completion=True, max_failed_tasks=0),
    )

    assert assessment.classification == "blocked"
    assert "failed_task_threshold_exceeded" in assessment.reason_codes


def test_required_task_gap_blocks_partial_completion():
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={"t1": verified_result()},
        ),
        health_classification="DEGRADED",
        policy=PartialResultPolicy(
            allow_partial_completion=True,
            max_failed_tasks=1,
            required_task_ids=frozenset({"t2"}),
        ),
    )

    assert assessment.classification == "blocked"
    assert "required_task_gap" in assessment.reason_codes
    assert "required_task_gap:t2" in assessment.gaps


@pytest.mark.parametrize("health", ["FAILED", "UNESTABLISHED"])
def test_failed_or_unestablished_health_blocks_partial_completion(health):
    assessment = assess_partial_result(
        snapshot(
            {"t1": "verified", "t2": "failed"},
            results={"t1": verified_result()},
        ),
        health_classification=health,
        policy=PartialResultPolicy(allow_partial_completion=True, max_failed_tasks=1),
    )

    assert assessment.classification == "blocked"
    assert assessment.readiness_blocked is True


def test_missing_verified_result_evidence_is_not_retained():
    assessment = assess_partial_result(
        snapshot({"t1": "verified"}, results={"t1": {"summary": ""}}),
        health_classification="HEALTHY",
    )

    assert assessment.classification == "blocked"
    assert assessment.verified_task_ids == ()
    assert assessment.unverified_task_ids == ("t1",)
    assert "verified_task_missing_result_evidence" in assessment.reason_codes


def test_invalid_policy_threshold_is_rejected():
    with pytest.raises(ValueError, match="max_failed_tasks_must_be_non_negative_integer"):
        PartialResultPolicy(max_failed_tasks=-1)
