import asyncio

from core.decision_gate import DecisionGate, DecisionSource
from services.action_kernel import ActionKernel
from services.sector_github_repository_creation_execution import (
    GITHUB_REPOSITORY_CREATE_ACTION,
    register_github_repository_creation_action,
)


class FakeGitHub:
    def __init__(self, receipt=None):
        self.receipt = receipt or {
            "status": "succeeded",
            "object_id": 991,
            "request_id": "gh-request-1",
            "metadata": {
                "repository": "account/new-project",
                "private": True,
                "default_branch": "main",
            },
        }
        self.calls = []

    def create_repository(self, name, **kwargs):
        self.calls.append((name, kwargs))
        return self.receipt


def repository_parameters(decision_id, *, name="new-project", confirm=True):
    return {
        "name": name,
        "owner_type": "user",
        "owner": None,
        "private": True,
        "description": "",
        "confirm": confirm,
        "decision_id": decision_id,
    }


def decision(gate, *, workspace="ws-1", approved=True, action=GITHUB_REPOSITORY_CREATE_ACTION):
    return gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=workspace,
        action_name=action,
        approved=approved,
        risk_level="high",
        reason="Repository creation approved by Director",
        parameter_digest=gate.canonical_parameter_digest(
            repository_parameters("pending")
        ),
    )


def setup_kernel(github, workspace="ws-1"):
    gate = DecisionGate()
    kernel = ActionKernel(None, allow_in_memory=True, decision_gate=gate)
    register_github_repository_creation_action(kernel, github, workspace_id=workspace)
    return kernel, gate


def execute(kernel, decision_id, *, workspace="ws-1", name="new-project", confirm=True):
    return asyncio.run(kernel.execute(
        workspace_id=workspace,
        action_type=GITHUB_REPOSITORY_CREATE_ACTION,
        parameters=repository_parameters(decision_id, name=name, confirm=confirm),
        risk_level="high",
        decision_id=decision_id,
        idempotency_key=f"repository-create:{workspace}:{decision_id}",
        source="kdo_engineering_console",
    ))


def test_repository_creation_requires_action_and_workspace_bound_approved_decision():
    github = FakeGitHub()
    kernel, gate = setup_kernel(github)
    approved = decision(gate)
    result = execute(kernel, approved.decision_id)

    assert result["status"] == "succeeded"
    assert result["output"]["repository"]["repository"] == "account/new-project"
    assert result["output"]["provider_object_id"] == "991"
    assert len(github.calls) == 1
    assert github.calls[0][1]["private"] is True


def test_repository_creation_rejects_missing_or_unapproved_decision_without_provider_call():
    github = FakeGitHub()
    kernel, gate = setup_kernel(github)
    denied = decision(gate, approved=False)

    unknown = execute(kernel, "unknown-decision")
    rejected = execute(kernel, denied.decision_id)

    assert unknown["status"] == "approval_required"
    assert rejected["status"] == "approval_required"
    assert github.calls == []


def test_repository_creation_rejects_wrong_action_or_workspace_decision():
    github = FakeGitHub()
    kernel, gate = setup_kernel(github)
    wrong_action = decision(gate, action="github_workflow_dispatch")
    wrong_workspace = decision(gate, workspace="another-workspace")

    assert execute(kernel, wrong_action.decision_id)["status"] == "approval_required"
    assert execute(kernel, wrong_workspace.decision_id)["status"] == "approval_required"
    assert github.calls == []


def test_repository_creation_rejects_workspace_mismatch_even_with_valid_decision():
    github = FakeGitHub()
    kernel, gate = setup_kernel(github, workspace="ws-1")
    approved = decision(gate, workspace="ws-2")
    result = execute(kernel, approved.decision_id, workspace="ws-2")
    assert result["status"] == "failed"
    assert github.calls == []


def test_repository_creation_uncertain_receipt_requires_reconciliation_not_retry():
    github = FakeGitHub(receipt={
        "status": "uncertain",
        "request_id": "gh-request-uncertain",
        "metadata": {"name": "new-project", "reconciliation_required": True},
    })
    kernel, gate = setup_kernel(github)
    approved = decision(gate)
    result = execute(kernel, approved.decision_id)
    assert result["status"] == "uncertain"
    assert result["reconciliation_required"] is True
    assert github.calls == [github.calls[0]]
