"""WP-12 human intervention tests."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.director.admission import AdmissionAuthority
from services.director.intervention import (
    InterventionController,
    InterventionError,
    InterventionRequest,
)


NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def _request(**overrides):
    values = {
        "request_id": "request-1",
        "idempotency_key": "idem-1",
        "workspace_id": "ws-1",
        "mission_id": "mission-1",
        "actor_id": "operator-1",
        "action": "pause",
        "reason": "operator review required",
        "expected_state": "running",
        "evidence_refs": ("source:alert",),
    }
    values.update(overrides)
    return InterventionRequest(**values)


def test_request_requires_identity_action_and_reason():
    with pytest.raises(InterventionError, match="intervention_actor_id_required"):
        _request(actor_id="")
    with pytest.raises(InterventionError, match="intervention_action_invalid"):
        _request(action="delete")
    with pytest.raises(InterventionError, match="intervention_reason_required"):
        _request(reason="")


def test_pause_and_resume_are_allowed():
    controller = InterventionController()
    paused = controller.apply(_request(), current_state="running", workspace_id="ws-1")
    resumed = controller.apply(
        _request(
            request_id="request-2",
            idempotency_key="idem-2",
            action="resume",
        ),
        current_state="paused",
        workspace_id="ws-1",
    )

    assert paused.allowed is True
    assert paused.resulting_state == "paused"
    assert resumed.allowed is True
    assert resumed.resulting_state == "running"
    assert paused.to_dict()["execution_authority_granted"] is False


def test_invalid_transition_is_denied():
    controller = InterventionController()

    decision = controller.apply(_request(), current_state="completed", workspace_id="ws-1")

    assert decision.allowed is False
    assert decision.reason == "intervention_transition_invalid"


def test_cross_workspace_intervention_is_denied():
    controller = InterventionController()

    decision = controller.apply(_request(), current_state="running", workspace_id="ws-2")

    assert decision.allowed is False
    assert decision.reason == "intervention_workspace_mismatch"


def test_cancel_and_reassign_require_approval():
    authority = AdmissionAuthority()
    controller = InterventionController(approval_authority=authority)
    request = _request(action="cancel")

    denied = controller.apply(
        request, current_state="running", workspace_id="ws-1", now=NOW
    )
    approval = authority.approve(
        scope="sensitive_action",
        workspace_id="ws-1",
        subject_id="mission-1",
        requested_by="operator-1",
        approved_by="approver-1",
        reason="cancel reviewed",
        now=NOW,
    )
    allowed = controller.apply(
        _request(idempotency_key="idem-2", action="cancel"),
        current_state="running",
        workspace_id="ws-1",
        approvals=(approval.approval_id,),
        now=NOW,
    )

    assert denied.allowed is False
    assert denied.requires_approval is True
    assert allowed.allowed is True
    assert allowed.resulting_state == "cancelled"


def test_approval_required_action_fails_closed_without_authority():
    controller = InterventionController()

    decision = controller.apply(
        _request(action="cancel"),
        current_state="running",
        workspace_id="ws-1",
        approvals=("caller-supplied",),
        now=NOW,
    )

    assert decision.allowed is False
    assert decision.reason == "intervention_approval_authority_unavailable"


def test_forged_or_revoked_approval_is_rejected():
    authority = AdmissionAuthority()
    controller = InterventionController(approval_authority=authority)

    forged = controller.apply(
        _request(action="cancel"),
        current_state="running",
        workspace_id="ws-1",
        approvals=("forged-approval",),
        now=NOW,
    )
    approval = authority.approve(
        scope="sensitive_action",
        workspace_id="ws-1",
        subject_id="mission-1",
        requested_by="operator-1",
        approved_by="approver-1",
        reason="cancel reviewed",
        now=NOW,
    )
    authority.revoke(
        approval_id=approval.approval_id,
        revoked_by="security",
        reason="policy change",
        now=NOW,
    )
    revoked = controller.apply(
        _request(idempotency_key="idem-2", action="cancel"),
        current_state="running",
        workspace_id="ws-1",
        approvals=(approval.approval_id,),
        now=NOW,
    )

    assert forged.allowed is False
    assert forged.reason == "intervention_requires_approval"
    assert revoked.allowed is False
    assert revoked.reason == "intervention_requires_approval"


def test_expired_approval_is_rejected():
    authority = AdmissionAuthority()
    controller = InterventionController(approval_authority=authority)
    approval = authority.approve(
        scope="sensitive_action",
        workspace_id="ws-1",
        subject_id="mission-1",
        requested_by="operator-1",
        approved_by="approver-1",
        reason="cancel reviewed",
        ttl_seconds=60,
        now=NOW,
    )

    decision = controller.apply(
        _request(action="cancel"),
        current_state="running",
        workspace_id="ws-1",
        approvals=(approval.approval_id,),
        now=datetime(2026, 12, 13, 12, 2, tzinfo=timezone.utc),
    )

    assert decision.allowed is False
    assert decision.reason == "intervention_requires_approval"


def test_idempotent_replay_returns_first_decision():
    controller = InterventionController()
    first = controller.apply(_request(), current_state="running", workspace_id="ws-1")
    second = controller.apply(_request(), current_state="paused", workspace_id="ws-1")

    assert first == second
    assert first.resulting_state == "paused"


def test_escalation_is_allowed_and_audited():
    controller = InterventionController()
    decision = controller.apply(
        _request(action="escalate"),
        current_state="running",
        workspace_id="ws-1",
    )

    assert decision.allowed is True
    assert decision.resulting_state == "escalated"
    assert controller.audit[-1]["decision"]["resulting_state"] == "escalated"
    assert controller.audit[-1]["decision"]["execution_authority_granted"] is False


def test_cancel_rejects_approval_with_wrong_scope():
    authority = AdmissionAuthority()
    controller = InterventionController(approval_authority=authority)
    request = _request(action="cancel")
    approval = authority.approve(
        scope="mission_admission",
        workspace_id="ws-1",
        subject_id="mission-1",
        requested_by="operator-1",
        approved_by="approver-1",
        reason="admission approval",
        now=NOW,
    )

    decision = controller.apply(
        request,
        current_state="running",
        workspace_id="ws-1",
        approvals=(approval.approval_id,),
        now=NOW,
    )

    assert decision.allowed is False
    assert decision.reason == "intervention_requires_approval"
