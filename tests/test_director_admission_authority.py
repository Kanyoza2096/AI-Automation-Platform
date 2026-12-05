from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from services.director.admission import (
    MAX_TTL_SECONDS,
    AdmissionAuthority,
    AdmissionDenied,
    AdmissionError,
)

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def approve(authority, **overrides):
    params = {
        "scope": "mission_admission",
        "workspace_id": "ws-1",
        "subject_id": "mission-1",
        "requested_by": "director",
        "approved_by": "operator-1",
        "reason": "bounded read-only mission",
        "ttl_seconds": 3600,
        "now": NOW,
    }
    params.update(overrides)
    return authority.approve(**params)


def check(authority, **overrides):
    params = {
        "scope": "mission_admission",
        "workspace_id": "ws-1",
        "subject_id": "mission-1",
        "now": NOW,
    }
    params.update(overrides)
    return authority.check(**params)


def test_approval_is_scoped_and_time_bounded():
    authority = AdmissionAuthority()
    record = approve(authority)

    assert str(UUID(record.approval_id)) == record.approval_id
    assert check(authority).allowed is True
    assert check(authority, now=NOW + timedelta(seconds=3599)).allowed is True

    expired = check(authority, now=NOW + timedelta(seconds=3600))
    assert expired.allowed is False
    assert expired.reason == "approval_expired"
    assert authority.active_approvals(now=NOW + timedelta(seconds=3600)) == ()


def test_self_approval_is_rejected():
    with pytest.raises(AdmissionDenied, match="distinct_approver"):
        approve(AdmissionAuthority(), approved_by="director")


def test_revocation_is_immediate_and_idempotent():
    authority = AdmissionAuthority()
    record = approve(authority)

    revoked = authority.revoke(
        approval_id=record.approval_id,
        revoked_by="operator-2",
        reason="scope changed",
        now=NOW + timedelta(minutes=5),
    )
    assert revoked.revoked_at is not None
    assert revoked.revoked_by == "operator-2"

    again = authority.revoke(
        approval_id=record.approval_id,
        revoked_by="operator-2",
        reason="scope changed",
        now=NOW + timedelta(minutes=6),
    )
    assert again.revoked_at == revoked.revoked_at

    decision = check(authority, now=NOW + timedelta(minutes=7))
    assert decision.allowed is False
    assert decision.reason == "approval_revoked"
    revocations = [
        event for event in authority.audit_events() if event["event"] == "approval.revoked"
    ]
    assert len(revocations) == 1


def test_cross_workspace_and_cross_subject_are_denied():
    authority = AdmissionAuthority()
    approve(authority)

    assert check(authority, workspace_id="ws-2").allowed is False
    assert check(authority, subject_id="mission-2").allowed is False
    assert check(authority).allowed is True


def test_unknown_scope_and_invalid_ttl_are_rejected():
    with pytest.raises(AdmissionError, match="scope_invalid"):
        approve(AdmissionAuthority(), scope="root")
    with pytest.raises(AdmissionError, match="ttl_seconds_out_of_range"):
        approve(AdmissionAuthority(), ttl_seconds=10)
    with pytest.raises(AdmissionError, match="ttl_seconds_out_of_range"):
        approve(AdmissionAuthority(), ttl_seconds=MAX_TTL_SECONDS + 1)
    with pytest.raises(AdmissionError, match="reason_invalid"):
        approve(AdmissionAuthority(), reason="   ")


def test_audit_trail_records_grant_and_revocation():
    authority = AdmissionAuthority()
    record = approve(authority)
    authority.revoke(
        approval_id=record.approval_id,
        revoked_by="operator-2",
        reason="scope changed",
        now=NOW + timedelta(minutes=5),
    )

    events = authority.audit_events()
    assert [event["event"] for event in events] == ["approval.granted", "approval.revoked"]
    assert events[0]["approval_id"] == record.approval_id
    assert events[0]["approved_by"] == "operator-1"
    assert events[1]["revoked_by"] == "operator-2"


def test_decision_never_grants_execution_authority():
    authority = AdmissionAuthority()
    approve(authority)

    payload = check(authority).to_dict()
    assert payload["allowed"] is True
    assert payload["audit_required"] is True
    assert payload["execution_authority_granted"] is False


def test_check_audit_records_the_decision():
    authority = AdmissionAuthority()
    record = approve(authority)

    decision = check(authority, audit=True)
    assert decision.allowed is True
    event = authority.audit_events()[-1]
    assert event["event"] == "admission.checked"
    assert event["scope"] == "mission_admission"
    assert event["workspace_id"] == "ws-1"
    assert event["subject_id"] == "mission-1"
    assert event["allowed"] is True
    assert event["approval_id"] == record.approval_id


def test_workspace_filter_applies_to_active_approvals_and_audit():
    authority = AdmissionAuthority()
    approve(authority, workspace_id="ws-1")
    approve(authority, workspace_id="ws-2", subject_id="mission-2")

    active = authority.active_approvals(workspace_id="ws-1", now=NOW)
    assert [record.workspace_id for record in active] == ["ws-1"]
    events = authority.audit_events(workspace_id="ws-2")
    assert [event["workspace_id"] for event in events] == ["ws-2"]


def test_revoke_subject_revokes_matching_active_approvals():
    authority = AdmissionAuthority()
    mission = approve(authority, subject_id="plan-1")
    plan = approve(authority, scope="strategic_plan_approval", subject_id="plan-1")
    other = approve(authority, subject_id="plan-2")

    revoked = authority.revoke_subject(
        scope="mission_admission",
        subject_id="plan-1",
        revoked_by="operator-2",
        reason="plan revised",
        now=NOW,
    )

    assert [record.approval_id for record in revoked] == [mission.approval_id]
    assert check(authority, subject_id="plan-1").allowed is False
    assert check(authority, subject_id="plan-2").allowed is True
    assert authority.get(mission.approval_id).revoked_at is not None
    assert authority.get(plan.approval_id).revoked_at is None
    assert authority.get(other.approval_id).revoked_at is None


def test_audit_history_is_bounded():
    from services.director.admission import MAX_AUDIT_EVENTS

    authority = AdmissionAuthority()
    for index in range(MAX_AUDIT_EVENTS + 5):
        authority.check(
            scope="mission_admission",
            workspace_id="ws-1",
            subject_id=f"subject-{index}",
            now=NOW,
            audit=True,
        )

    assert len(authority.audit_events()) == MAX_AUDIT_EVENTS
