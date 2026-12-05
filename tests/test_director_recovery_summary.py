from services.director.orchestration.failure_policy import RetryPolicy
from services.director.orchestration.partial_result import PartialResultPolicy
from services.director.orchestration.recovery_summary import summarize_recovery
from services.director.orchestration.state_machine import MissionRuntimeSnapshot


def _snapshot(statuses, results=None, assignments=None):
    return MissionRuntimeSnapshot(
        mission_id="mission-recovery",
        scope_type="workspace",
        workspace_id="workspace-recovery",
        version=11,
        status="running",
        phase="recovery",
        task_ids=tuple(statuses),
        state_snapshot={
            "task_status": dict(statuses),
            "task_results": dict(results or {}),
            "task_assignments": dict(assignments or {}),
        },
    )


def _verified_result(summary="done"):
    return {
        "summary": summary,
        "engine_id": "research",
        "capability": "research.analyze",
        "evidence_refs": ["evidence-1"],
    }


def test_recovery_summary_classifies_failures_and_exposes_synthesis_limits():
    summary = summarize_recovery(
        _snapshot(
            {"t1": "verified", "t2": "failed", "t3": "blocked", "t4": "cancelled"},
            results={
                "t1": _verified_result(),
                "t2": {"status": "failed", "reason": "provider timeout"},
                "t3": {"status": "blocked", "reason": "dependency unavailable"},
            },
        ),
        health_classification="DEGRADED",
        partial_policy=PartialResultPolicy(
            allow_partial_completion=True,
            max_failed_tasks=1,
            max_blocked_tasks=2,
        ),
        retry_policy=RetryPolicy(max_attempts=4, base_backoff_seconds=2.0),
    )

    assert summary["authority"] == "none"
    assert summary["side_effect_class"] == "advisory_only"
    assert summary["read_only"] is True
    assert summary["automatic_retry_permitted"] is False
    assert summary["execution_authority_granted"] is False

    partial = summary["partial_result"]
    assert partial["classification"] == "partial"
    assert partial["readiness_blocked"] is False
    assert partial["verified_task_ids"] == ["t1"]
    assert partial["failed_task_ids"] == ["t2"]
    assert partial["blocked_task_ids"] == ["t3", "t4"]
    assert partial["unverified_task_ids"] == []
    assert partial["completeness_ratio"] == 0.25
    assert partial["confidence_limit"] == 0.25

    assert summary["synthesis"]["permitted"] is True
    assert summary["synthesis"]["confidence_limit"] == 0.25
    assert summary["synthesis"]["completeness_ratio"] == 0.25
    assert "partial_evidence_only" in summary["synthesis"]["limits"]

    tasks = {item["task_id"]: item for item in summary["tasks"]}
    assert tasks["t2"]["failure_category"] == "timeout"
    assert tasks["t2"]["requires_reconciliation"] is True
    assert tasks["t3"]["failure_category"] == "dependency"
    assert tasks["t4"]["failure_category"] == "policy"
    assert summary["failure_categories"]["timeout"] == 1
    assert summary["failure_categories"]["dependency"] == 1
    assert summary["failure_categories"]["policy"] == 1

    assert summary["retry_policy"]["max_attempts"] == 4
    assert summary["retry_policy"]["base_backoff_seconds"] == 2.0
    assert summary["retry_policy"]["automatic_retry_permitted"] is False
    assert "timeout" in summary["retry_policy"]["retryable_categories"]


def test_recovery_summary_separates_active_tasks_from_failure_categories():
    summary = summarize_recovery(
        _snapshot(
            {"t1": "verified", "t2": "failed", "t3": "executing"},
            results={
                "t1": _verified_result(),
                "t2": {"status": "failed", "reason": "provider unavailable"},
            },
        ),
        health_classification="DEGRADED",
        partial_policy=PartialResultPolicy(
            allow_partial_completion=True,
            max_failed_tasks=1,
        ),
    )

    assert summary["partial_result"]["classification"] == "blocked"
    assert summary["synthesis"]["permitted"] is False
    assert summary["tasks"][0]["task_id"] == "t2"
    assert summary["tasks"][0]["failure_category"] == "provider"
    assert summary["failure_categories"] == {"provider": 1}
    assert summary["unverified_tasks"][0]["task_id"] == "t3"
    assert summary["unverified_tasks"][0]["reason_code"] == "task_not_terminal_or_verified"


def test_recovery_summary_blocks_synthesis_for_failed_health():
    summary = summarize_recovery(
        _snapshot(
            {"t1": "verified", "t2": "failed"},
            results={
                "t1": _verified_result(),
                "t2": {"status": "failed", "reason": "permanent validation failure"},
            },
        ),
        health_classification="FAILED",
    )

    assert summary["partial_result"]["classification"] == "blocked"
    assert summary["partial_result"]["readiness_blocked"] is True
    assert summary["synthesis"]["permitted"] is False
    assert summary["synthesis"]["confidence_limit"] == 0.0
    assert summary["synthesis"]["limits"] == ["synthesis_blocked"]
    tasks = {item["task_id"]: item for item in summary["tasks"]}
    assert tasks["t2"]["failure_category"] == "permanent"
    assert tasks["t2"]["retryable"] is False


def test_recovery_summary_blocks_invalid_snapshot_without_authority():
    summary = summarize_recovery(
        _snapshot({}, results={}),
        health_classification="UNESTABLISHED",
    )

    assert summary["partial_result"]["classification"] == "blocked"
    assert summary["partial_result"]["readiness_blocked"] is True
    assert "canonical_snapshot_identity_or_task_status_invalid" in (
        summary["partial_result"]["reason_codes"]
    )
    assert summary["tasks"] == []
    assert summary["automatic_retry_permitted"] is False
