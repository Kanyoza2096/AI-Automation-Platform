from services.director.legacy_collaboration_recovery import (
    assess_legacy_collaboration_run,
)


def _run(**overrides):
    row = {
        "id": "run-1",
        "workspace_id": "ws-a",
        "status": "running",
        "started_at": "2026-11-29T10:00:00Z",
        "consultations": [],
        "evidence_summary": {"phase": "consulting"},
    }
    row.update(overrides)
    return row


def test_running_run_is_held_without_replay():
    result = assess_legacy_collaboration_run(_run(), workspace_id="ws-a")
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"
    assert result["safe_to_replay"] is False


def test_legacy_failed_run_is_not_assumed_safe_to_retry():
    result = assess_legacy_collaboration_run(
        _run(status="failed"), workspace_id="ws-a"
    )
    assert result["classification"] == "outcome_unknown"
    assert result["safe_to_replay"] is False


def test_explicit_unknown_run_remains_held():
    result = assess_legacy_collaboration_run(
        _run(status="outcome_unknown"), workspace_id="ws-a"
    )
    assert result["classification"] == "outcome_unknown"


def test_workspace_mismatch_fails_closed():
    result = assess_legacy_collaboration_run(_run(), workspace_id="ws-b")
    assert result["classification"] == "scope_unverified"
    assert result["recovery_action"] == "hold"


def test_terminal_partial_result_is_retained_not_replayed():
    result = assess_legacy_collaboration_run(
        _run(status="partial", completed_at="2026-11-29T10:05:00Z",
             synthesis="partial synthesis"),
        workspace_id="ws-a",
    )
    assert result["classification"] == "terminal_partial"
    assert result["recovery_action"] == "retain_partial_result"
    assert result["safe_to_replay"] is False


def test_completed_status_with_missing_receipts_is_not_trusted():
    result = assess_legacy_collaboration_run(
        _run(status="completed", completed_at="2026-11-29T10:05:00Z",
             synthesis="synthesis", consultations=[]),
        workspace_id="ws-a",
    )
    assert result["classification"] == "evidence_inconsistent"
    assert result["recovery_action"] == "hold"


def test_empty_consultation_list_is_not_a_successful_completed_run():
    result = assess_legacy_collaboration_run(
        _run(status="completed", completed_at="2026-11-29T10:05:00Z",
             synthesis="synthesis",
             evidence_summary={
                 "comparison": {"status": "available"},
                 "recommendation": {"status": "available"},
             }),
        workspace_id="ws-a",
    )
    assert result["classification"] == "evidence_inconsistent"


def test_completed_requires_agreeing_durable_stage_artifacts():
    result = assess_legacy_collaboration_run(
        _run(
            status="completed",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="synthesis",
            consultations=[{"engine": "meta", "status": "completed"}],
            evidence_summary={
                "comparison": {"status": "available"},
                "recommendation": {"status": "available"},
            },
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "terminal_completed"
    assert result["recovery_action"] == "retain_completed_result"


def test_partial_run_with_unknown_consultation_is_held_not_terminal():
    result = assess_legacy_collaboration_run(
        _run(
            status="partial",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="partial synthesis",
            consultations=[
                {"engine": "meta", "status": "completed"},
                {"engine": "ooda", "status": "outcome_unknown",
                 "attempt_status": "outcome_unknown"},
            ],
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"
    assert result["safe_to_replay"] is False



def test_partial_run_with_dispatching_followup_answer_is_held():
    result = assess_legacy_collaboration_run(
        _run(
            status="partial",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="partial synthesis",
            consultations=[{
                "engine": "meta",
                "status": "completed",
                "follow_up_responses": [{
                    "status": "awaiting_response",
                    "answer_attempt_status": "dispatching",
                }],
            }],
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"


def test_completed_run_with_unknown_comparison_attempt_is_held():
    result = assess_legacy_collaboration_run(
        _run(
            status="completed",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="synthesis",
            consultations=[{"engine": "meta", "status": "completed"}],
            evidence_summary={
                "comparison_attempt": {"attempt_id": "run-1:comparison", "status": "dispatching"},
                "comparison": {"status": "available"},
                "recommendation": {"status": "available"},
            },
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "evidence_inconsistent"
    assert result["recovery_action"] == "hold"
    assert result["safe_to_replay"] is False



def test_completed_run_with_dispatching_final_synthesis_is_held():
    result = assess_legacy_collaboration_run(
        _run(
            status="completed",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="synthesis",
            consultations=[{"engine": "meta", "status": "completed"}],
            evidence_summary={
                "comparison": {"status": "available"},
                "recommendation": {"status": "available"},
                "synthesis_attempt": {"attempt_id": "run-1:final-synthesis", "status": "dispatching"},
            },
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "evidence_inconsistent"
    assert result["recovery_action"] == "hold"
    assert result["safe_to_replay"] is False



def test_partial_run_with_malformed_nonstring_attempt_marker_is_held():
    result = assess_legacy_collaboration_run(
        _run(
            status="partial",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="partial synthesis",
            consultations=[{
                "engine": "meta",
                "status": "completed",
                "attempt_status": ["dispatching"],
            }],
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"
    assert result["safe_to_replay"] is False


def test_partial_run_with_malformed_followup_marker_is_held():
    result = assess_legacy_collaboration_run(
        _run(
            status="partial",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="partial synthesis",
            consultations=[{
                "engine": "meta",
                "status": "completed",
                "follow_up_responses": [{
                    "status": "answered",
                    "answer_attempt_status": {"invalid": "marker"},
                }],
            }],
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"


def test_completed_run_with_malformed_structured_attempt_marker_is_held():
    result = assess_legacy_collaboration_run(
        _run(
            status="completed",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="synthesis",
            consultations=[{"engine": "meta", "status": "completed"}],
            evidence_summary={
                "comparison_attempt": {"attempt_id": "run-1:comparison", "status": ["dispatching"]},
                "comparison": {"status": "available"},
                "recommendation": {"status": "available"},
            },
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "evidence_inconsistent"
    assert result["recovery_action"] == "hold"
    assert result["safe_to_replay"] is False


def test_partial_run_with_running_consultation_is_held():
    result = assess_legacy_collaboration_run(
        _run(
            status="partial",
            completed_at="2026-11-29T10:05:00Z",
            synthesis="partial synthesis",
            consultations=[{
                "engine": "meta",
                "status": "running",
                "attempt_status": "result_persisted",
            }],
        ),
        workspace_id="ws-a",
    )
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"
    assert result["safe_to_replay"] is False


def _recoverable_run(*, comparison_status="available", recommendation_status="available"):
    run_id = "run-1"
    consultation_rows = []
    for engine in ("meta", "ooda"):
        attempt_id = f"{run_id}:consultation:{engine}"
        consultation_rows.append({
            "engine": engine,
            "status": "completed",
            "attempt_id": attempt_id,
            "attempt_status": "result_persisted",
            "gateway_correlation_id": attempt_id,
            "sources": {"partial": False},
            "follow_up_questions": [],
            "follow_up_responses": [],
        })
    comparison_id = f"{run_id}:comparison"
    recommendation_id = f"{run_id}:recommendation"
    synthesis_id = f"{run_id}:final-synthesis"
    return _run(
        requested_engines=["meta", "ooda"],
        consultations=consultation_rows,
        evidence_summary={
            "phase": "interrupted_unknown",
            "comparison_attempt": {"attempt_id": comparison_id, "status": "result_persisted"},
            "comparison": {
                "status": comparison_status,
                "gateway_correlation_id": comparison_id,
                "recovery_attempt_status": "not_attempted",
            },
            "recommendation_attempt": {"attempt_id": recommendation_id, "status": "result_persisted"},
            "recommendation": {
                "status": recommendation_status,
                "gateway_correlation_id": recommendation_id,
                "recovery_attempt_status": "not_attempted",
            },
            "synthesis_attempt": {"attempt_id": synthesis_id, "status": "result_persisted"},
            "final_synthesis": {
                "text": "Persisted advisory synthesis.",
                "provider": "openrouter",
                "model": "openrouter/free",
                "gateway_correlation_id": synthesis_id,
            },
        },
    )


def test_running_run_with_all_persisted_attempts_is_recoverable_completed():
    result = assess_legacy_collaboration_run(_recoverable_run(), workspace_id="ws-a")
    assert result["classification"] == "recoverable_completed"
    assert result["recovery_action"] == "finalize_persisted_result"
    assert result["terminal_status"] == "completed"
    assert result["safe_to_replay"] is False


def test_running_run_with_persisted_unavailable_structured_stage_is_recoverable_partial():
    result = assess_legacy_collaboration_run(
        _recoverable_run(comparison_status="unavailable"),
        workspace_id="ws-a",
    )
    assert result["classification"] == "recoverable_partial"
    assert result["recovery_action"] == "finalize_persisted_result"
    assert result["terminal_status"] == "partial"
    assert result["safe_to_replay"] is False


def test_running_run_with_correlation_mismatch_is_not_recoverable():
    row = _recoverable_run()
    row["consultations"][0]["gateway_correlation_id"] = "different-attempt"
    result = assess_legacy_collaboration_run(row, workspace_id="ws-a")
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"


def test_running_run_without_persisted_final_synthesis_is_not_recoverable():
    row = _recoverable_run()
    row["evidence_summary"].pop("final_synthesis")
    result = assess_legacy_collaboration_run(row, workspace_id="ws-a")
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"


def test_running_run_with_unanswered_peer_exchange_is_not_recoverable():
    row = _recoverable_run()
    row["consultations"][0]["follow_up_questions"] = [{
        "status": "awaiting_response",
        "question_attempt_id": "run-1:followup-question:meta:ooda",
        "question_attempt_status": "result_persisted",
        "question_correlation_id": "run-1:followup-question:meta:ooda",
    }]
    result = assess_legacy_collaboration_run(row, workspace_id="ws-a")
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"


def test_running_run_with_unknown_structured_recovery_dispatch_is_held():
    row = _recoverable_run()
    row["evidence_summary"]["comparison"]["recovery_attempt_status"] = "outcome_unknown"
    result = assess_legacy_collaboration_run(row, workspace_id="ws-a")
    assert result["classification"] == "outcome_unknown"
    assert result["recovery_action"] == "hold_for_authoritative_reconciliation"
    assert result["safe_to_replay"] is False
