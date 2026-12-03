from datetime import datetime, timedelta, timezone

import pytest

from services.director.supervision.contracts import (
    AssessmentStatus,
    CycleTransition,
    CycleStatus,
    ObservationReceipt,
    ReceiptDisposition,
    ScopeType,
    SupervisoryAssessment,
    SupervisoryCheckpoint,
    SupervisoryCycle,
    SupervisorIdentity,
    SupervisorScope,
    SupervisorState,
    evidence_set_digest,
)


NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
FINGERPRINT = "a" * 64


def identity(scope_type=ScopeType.WORKSPACE, scope_id="ws-test"):
    return SupervisorIdentity(
        scope=SupervisorScope(scope_type, scope_id),
        supervisor_id="director-ambient",
        policy_version="supervision/v1",
    )


def test_platform_and_workspace_scope_are_disjoint():
    assert SupervisorScope(ScopeType.PLATFORM, "platform").workspace_id is None
    assert SupervisorScope(ScopeType.WORKSPACE, "ws-test").workspace_id == "ws-test"
    with pytest.raises(ValueError, match="platform_scope_id"):
        SupervisorScope(ScopeType.PLATFORM, "ws-test")
    with pytest.raises(ValueError, match="workspace_scope_id"):
        SupervisorScope(ScopeType.WORKSPACE, "platform")


def test_cycle_requires_terminal_timestamp_only_for_terminal_states():
    pending = SupervisoryCycle(
        "cycle-1", identity(), "idem-1", FINGERPRINT,
        CycleStatus.RUNNING, 0, NOW,
    )
    assert pending.finished_at is None
    with pytest.raises(ValueError, match="cycle_terminal_timestamp_mismatch"):
        SupervisoryCycle(
            "cycle-2", identity(), "idem-2", FINGERPRINT,
            CycleStatus.COMMITTED, 0, NOW,
        )
    terminal = SupervisoryCycle(
        "cycle-3", identity(), "idem-3", FINGERPRINT,
        CycleStatus.OUTCOME_UNKNOWN, 0, NOW, NOW + timedelta(seconds=1),
        "process_interrupted",
    )
    assert terminal.status is CycleStatus.OUTCOME_UNKNOWN


def test_cycle_rejects_naive_timestamps_and_invalid_fingerprints():
    with pytest.raises(ValueError, match="timezone_aware"):
        SupervisoryCycle(
            "cycle-1", identity(), "idem-1", FINGERPRINT,
            CycleStatus.RUNNING, 0, datetime(2026, 12, 1),
        )
    with pytest.raises(ValueError, match="sha256"):
        SupervisoryCycle(
            "cycle-1", identity(), "idem-1", "not-a-digest",
            CycleStatus.RUNNING, 0, NOW,
        )


def test_observation_receipt_requires_explicit_provenance_and_scope():
    receipt = ObservationReceipt(
        "obs-1", "cycle-1", SupervisorScope(ScopeType.WORKSPACE, "ws-test"),
        SupervisorScope(ScopeType.PLATFORM, "platform"), "health-monitor", "platform.snapshot/v1", "rev:4", NOW,
        ReceiptDisposition.ACCEPTED, evidence_ref="snapshot:platform:4",
    )
    assert receipt.disposition is ReceiptDisposition.ACCEPTED
    with pytest.raises(ValueError, match="producer_id_required"):
        ObservationReceipt(
            "obs-2", "cycle-1", SupervisorScope(ScopeType.WORKSPACE, "ws-test"),
            SupervisorScope(ScopeType.WORKSPACE, "ws-test"), "", "platform.snapshot/v1", "rev:4", NOW, ReceiptDisposition.REJECTED,
        )


def test_checkpoint_digest_is_order_independent_and_bound_to_receipt_set():
    ids = ("obs-2", "obs-1")
    digest = evidence_set_digest(ids)
    checkpoint = SupervisoryCheckpoint(
        "checkpoint-1", identity(), "cycle-1", 1, ids, digest, NOW,
    )
    assert checkpoint.receipt_ids == ("obs-1", "obs-2")
    assert checkpoint.evidence_digest == digest
    with pytest.raises(ValueError, match="digest_mismatch"):
        SupervisoryCheckpoint(
            "checkpoint-2", identity(), "cycle-1", 1, ids, "b" * 64, NOW,
        )


def test_assessment_is_advisory_and_keeps_unknowns_and_disagreements():
    assessment = SupervisoryAssessment(
        "assessment-1", identity(), "cycle-1", AssessmentStatus.PARTIAL,
        evidence_set_digest(("obs-1",)),
        unknowns=("facebook_connector_unavailable",),
        disagreements=("health_monitor_vs_connector",),
        recommendation_refs=("recommendation-1",),
    )
    assert assessment.authority == "advisory"
    assert assessment.grants_execution_authority is False
    assert assessment.unknowns == ("facebook_connector_unavailable",)


def test_state_version_and_source_cursors_are_validated():
    state = SupervisorState(
        identity(), version=2, latest_checkpoint_id="checkpoint-2",
        last_cycle_id="cycle-2", source_cursors=(("platform_state", "rev:9"),),
    )
    assert state.version == 2
    assert state.source_cursors == (("platform_state", "rev:9"),)
    with pytest.raises(ValueError, match="duplicate_source_cursor"):
        SupervisorState(identity(), source_cursors=(("source", "1"), ("source", "2")))


def test_duplicate_receipt_ids_are_rejected():
    with pytest.raises(ValueError, match="duplicate_receipt_id"):
        evidence_set_digest(("obs-1", "obs-1"))



def test_cycle_transition_journal_rejects_terminal_rewrites():
    transition = CycleTransition(
        "transition-1", "cycle-1",
        SupervisorScope(ScopeType.WORKSPACE, "ws-test"), 1,
        None, CycleStatus.RESERVED, "system", "director", NOW,
    )
    assert transition.to_status is CycleStatus.RESERVED
    with pytest.raises(ValueError, match="cycle_transition_not_allowed"):
        CycleTransition(
            "transition-2", "cycle-1",
            SupervisorScope(ScopeType.WORKSPACE, "ws-test"), 2,
            CycleStatus.COMMITTED, CycleStatus.RUNNING, "system", "director", NOW,
        )


def test_unknown_cycle_can_only_commit_with_reconciliation_evidence():
    with pytest.raises(ValueError, match="requires_reconciliation_evidence"):
        CycleTransition(
            "transition-1", "cycle-1",
            SupervisorScope(ScopeType.WORKSPACE, "ws-test"), 3,
            CycleStatus.OUTCOME_UNKNOWN, CycleStatus.COMMITTED, "operator", "owner", NOW,
        )
    transition = CycleTransition(
        "transition-2", "cycle-1",
        SupervisorScope(ScopeType.WORKSPACE, "ws-test"), 3,
        CycleStatus.OUTCOME_UNKNOWN, CycleStatus.COMMITTED, "operator", "owner", NOW,
        reconciliation_evidence_refs=("provider-receipt:abc",),
    )
    assert transition.reconciliation_evidence_refs == ("provider-receipt:abc",)


def test_evidence_digest_rejects_ambiguous_line_break_ids():
    with pytest.raises(ValueError, match="line_break"):
        evidence_set_digest(("receipt-a\\nreceipt-b",))
    with pytest.raises(ValueError, match="line_break"):
        evidence_set_digest(("receipt-a\\rreceipt-b",))
    with pytest.raises(ValueError, match="line_break"):
        evidence_set_digest(("receipt-a\nreceipt-b",))
    with pytest.raises(ValueError, match="line_break"):
        evidence_set_digest(("receipt-a\rreceipt-b",))

def test_supervisor_cannot_ingest_another_workspaces_source():
    workspace_a = identity(ScopeType.WORKSPACE, "ws-a")
    with pytest.raises(ValueError, match="supervisor_source_workspace_scope_mismatch"):
        ObservationReceipt(
            "obs-cross-workspace", "cycle-1", workspace_a.scope,
            SupervisorScope(ScopeType.WORKSPACE, "ws-b"),
            "workspace-reader", "workspace.snapshot/v1", "rev:1", NOW,
            ReceiptDisposition.ACCEPTED,
        )

    platform_identity = identity(ScopeType.PLATFORM, "platform")
    with pytest.raises(ValueError, match="platform_supervisor_cannot_ingest_workspace_source"):
        ObservationReceipt(
            "obs-platform-tenant", "cycle-1", platform_identity.scope,
            SupervisorScope(ScopeType.WORKSPACE, "ws-a"),
            "workspace-reader", "workspace.snapshot/v1", "rev:1", NOW,
            ReceiptDisposition.ACCEPTED,
        )
