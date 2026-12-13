"""WP-12 human intervention tests."""
from __future__ import annotations

import pytest

from services.director.intervention import (
    InterventionController,
    InterventionError,
    InterventionRequest,
)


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
    controller = InterventionController()
    request = _request(action="cancel")

    denied = controller.apply(request, current_state="running", workspace_id="ws-1")
    allowed = controller.apply(
        _request(idempotency_key="idem-2", action="cancel"),
        current_state="running",
        workspace_id="ws-1",
        approvals=("approver-1",),
    )

    assert denied.allowed is False
    assert denied.requires_approval is True
    assert allowed.allowed is True
    assert allowed.resulting_state == "cancelled"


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
