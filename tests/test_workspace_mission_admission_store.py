"""Unit contracts for policy-driven workspace mission admission."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services.director.workspace_mission_admission_store import WorkspaceMissionAdmissionStore


def _policy():
    return {
        "schema_version": "kdo.director.mission-admission-policy.v1",
        "enabled": True,
        "auto_admit_actions": ["scheduled_content_research"],
        "approval_modes": {"scheduled_content_research": "none"},
        "max_estimated_tokens": 3000,
        "max_tasks": 4,
        "allowed_specialists": [
            {"engine_id": "content_intelligence", "capability": "research.analyze"}
        ],
    }


def _proposal():
    return {
        "schema_version": "kdo.director.scheduled-content-mission-proposal.v1",
        "proposal_id": "proposal-store-a",
        "request_id": "request-store-a",
        "workspace_id": "workspace-store-a",
        "brand_id": "brand-store-a",
        "status": "review_required",
        "authority": "none",
        "advisory_only": True,
        "mission_admitted": False,
        "execution_started": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "summary": "Research this brand",
        "tasks": [{
            "task_id": "task-proposal-a",
            "title": "Research",
            "description": "Collect evidence",
            "engine_id": "content_intelligence",
            "capability": "research.analyze",
            "depends_on": [],
            "acceptance_criteria": ["Evidence recorded"],
            "estimated_tokens": 900,
            "allowed_specialists": [
                {"engine_id": "content_intelligence", "capability": "research.analyze"}
            ],
        }],
    }


class _Query:
    def __init__(self, value):
        self.value = value

    def execute(self):
        return SimpleNamespace(data=self.value)


class _DB:
    def __init__(self, policy_result, persist_result=None):
        self.policy_result = policy_result
        self.persist_result = persist_result or {"persisted": True, "mission_id": "mission-a"}
        self.calls = []

    def rpc(self, name, args):
        self.calls.append((name, args))
        if name == "get_director_workspace_admission_policy":
            return _Query(self.policy_result)
        if name == "persist_director_workspace_mission_admission":
            return _Query(self.persist_result)
        raise AssertionError(name)


def test_missing_workspace_policy_fails_closed_without_persisting():
    db = _DB({"found": False})
    result = asyncio.run(WorkspaceMissionAdmissionStore(db).admit_if_pre_authorised(
        workspace_id="workspace-store-a", proposal=_proposal()
    ))
    assert result["decision"] == "blocked"
    assert result["reason"] == "workspace_admission_policy_missing"
    assert [name for name, _ in db.calls] == ["get_director_workspace_admission_policy"]


def test_policy_requiring_human_review_does_not_call_atomic_auto_admission():
    policy = _policy()
    policy["auto_admit_actions"] = []
    policy["approval_modes"]["scheduled_content_research"] = "single"
    db = _DB({"found": True, "policy": policy, "revision": 4})
    result = asyncio.run(WorkspaceMissionAdmissionStore(db).admit_if_pre_authorised(
        workspace_id="workspace-store-a", proposal=_proposal()
    ))
    assert result["decision"] == "approval_required"
    assert result["approval_mode"] == "single"
    assert [name for name, _ in db.calls] == ["get_director_workspace_admission_policy"]


def test_explicit_policy_invokes_atomic_rpc_with_revision_and_non_executable_plan():
    db = _DB(
        {"found": True, "policy": _policy(), "revision": 7},
        {"persisted": True, "mission_id": "mission-a", "task_ids": ["task-a"]},
    )
    result = asyncio.run(WorkspaceMissionAdmissionStore(db).admit_if_pre_authorised(
        workspace_id="workspace-store-a", proposal=_proposal()
    ))
    assert result["persisted"] is True
    assert result["decision"] == "auto_admit"
    assert result["execution_authority_granted"] is False
    assert result["external_action_authority_granted"] is False
    assert [name for name, _ in db.calls] == [
        "get_director_workspace_admission_policy",
        "persist_director_workspace_mission_admission",
    ]
    args = db.calls[1][1]
    assert args["p_workspace_id"] == "workspace-store-a"
    assert args["p_policy_revision"] == 7
    assert args["p_plan"]["status"] == "admitted_pending_runtime_authority"
    assert args["p_plan"]["execution_started"] is False
    assert args["p_plan"]["agents_spawned"] is False


def test_manual_content_research_auto_admits_only_when_explicitly_pre_authorised():
    policy = _policy()
    policy["auto_admit_actions"].append("manual_content_research")
    policy["approval_modes"]["manual_content_research"] = "none"
    proposal = _proposal()
    proposal.update({
        "trigger_source": "manual",
        "request_id": "8c6eaa9b-cf3a-4f17-8d2a-87e1cfa4fbc2",
        "idempotency_key": "manual-content:8c6eaa9b-cf3a-4f17-8d2a-87e1cfa4fbc2",
        "correlation_id": "5a37b7b8-63d4-5e1e-9a1a-6b7e1b8d1d12",
        "request_fingerprint": "a" * 64,
        "platform": "facebook",
    })
    db = _DB(
        {"found": True, "policy": policy, "revision": 8},
        {"persisted": True, "mission_id": "manual-mission", "task_ids": ["task-a"]},
    )

    result = asyncio.run(WorkspaceMissionAdmissionStore(db).admit_if_pre_authorised(
        workspace_id="workspace-store-a",
        proposal=proposal,
        action_type="manual_content_research",
    ))

    assert result["decision"] == "auto_admit"
    assert result["persisted"] is True
    assert result["execution_authority_granted"] is False
    assert result["external_action_authority_granted"] is False
    assert db.calls[1][1]["p_policy_revision"] == 8


def test_manual_content_research_stays_review_required_without_explicit_policy():
    policy = _policy()
    proposal = _proposal()
    proposal["trigger_source"] = "manual"
    db = _DB({"found": True, "policy": policy, "revision": 8})

    result = asyncio.run(WorkspaceMissionAdmissionStore(db).admit_if_pre_authorised(
        workspace_id="workspace-store-a",
        proposal=proposal,
        action_type="manual_content_research",
    ))

    assert result["decision"] == "approval_required"
    assert result["persisted"] is False
    assert [name for name, _ in db.calls] == ["get_director_workspace_admission_policy"]
