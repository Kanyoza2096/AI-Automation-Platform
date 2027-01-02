"""Colony-origin missions through Director-facing projections.

A colony mission has plan_id NULL and no collaboration provenance. These tests
pin how the read-only projections render it: not filtered, not misclassified as
a legacy Director plan, and never granted execution or publishing authority.
"""
from __future__ import annotations

import json

from services.director.orchestration.collaboration_summary import summarize_collaboration
from services.director.orchestration.mission_control_projection import (
    summarize_mission_admission,
)

COLONY_EVENT = {
    "event_type": "mission.admitted",
    "actor_type": "engine",
    "actor_id": "scheduler",
    "payload": {
        "origin_engine": "scheduler",
        "origin_kind": "colony",
        "intake_contract_version": "mission-intake.v1",
        "request_fingerprint": "a" * 64,
    },
}

PLAN_EVENT = {
    "event_type": "mission.admitted",
    "actor_type": "director",
    "payload": {"admission_decision": "operator_approved", "approval_mode": "dual_gate"},
}

POLICY_EVENT = {
    "event_type": "mission.admitted",
    "actor_type": "director",
    "payload": {"admission_decision": "auto_admit", "approval_mode": "none", "plan_id": "plan-1"},
}

COLONY_STATE = {
    "origin_kind": "colony",
    "origin_engine": "scheduler",
    "task_ids": ["t1", "t2"],
    "active_reasoning_round": 0,
    "unresolved_disagreements": [],
    "selected_engines": [],
}


def test_a_colony_mission_is_not_projected_as_legacy_or_unclassified():
    view = summarize_mission_admission([COLONY_EVENT])

    assert view["admission_type"] == "colony_intake"
    assert view["approval_mode"] == "not_applicable_colony_intake"
    assert view["workspace_plan_id"] is None
    assert view["origin_engine"] == "scheduler"


def test_a_colony_mission_still_requires_human_approval():
    """Truthful labelling must not become a shortcut past approval."""
    view = summarize_mission_admission([COLONY_EVENT])

    assert view["requires_human_approval"] is True
    assert view["mission_admission_approval_required"] is True
    assert view["check_endpoint"] == "/admission/check"


def test_a_colony_mission_grants_no_authority():
    view = summarize_mission_admission([COLONY_EVENT])

    assert view["execution_authority_granted"] is False
    assert view["external_action_authority_granted"] is False
    assert view["read_only"] is True


def test_a_colony_mission_is_not_treated_as_a_director_owned_plan():
    view = summarize_mission_admission([COLONY_EVENT], plan_id="plan-should-not-appear")

    assert view["strategic_plan_approval_required"] is False
    assert view["recommendation_to_strategic_plan"] == "not_applicable_colony_mission"
    assert view["workspace_plan_id"] is None


def test_legacy_plan_backed_admission_is_unchanged():
    view = summarize_mission_admission([PLAN_EVENT], plan_id="plan-1")

    assert view["admission_type"] == "legacy_or_unclassified"
    assert view["approval_mode"] == "legacy_dual_gate"
    assert view["requires_human_approval"] is True


def test_workspace_policy_admission_is_unchanged():
    view = summarize_mission_admission([POLICY_EVENT])

    assert view["admission_type"] == "workspace_policy"
    assert view["approval_mode"] == "none"
    assert view["workspace_plan_id"] == "plan-1"


def test_missing_events_still_project_without_error():
    view = summarize_mission_admission([])

    assert view["admission_type"] == "legacy_or_unclassified"
    assert view["approval_mode"] == "unknown"


def test_a_colony_state_without_collaboration_provenance_does_not_break_summaries():
    view = summarize_collaboration(COLONY_STATE)

    assert isinstance(view, dict)
    # the projection reports an empty collaboration history rather than raising
    assert view.get("questions", {}).get("pending_count") == 0
    assert view.get("handoffs", {}).get("pending_count") == 0
    assert json.dumps(view)  # serialisable for transport


def test_summaries_of_a_colony_mission_dispatch_and_authorise_nothing():
    """Projection is read-only: no plan, no agents, no authority."""
    view = summarize_mission_admission([COLONY_EVENT])
    text = str(view)

    for forbidden in ("assign", "dispatch", "strategy", "execution_authority_granted\": True"):
        assert forbidden not in text
    assert view["read_only"] is True
