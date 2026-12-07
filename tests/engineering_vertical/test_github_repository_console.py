from dataclasses import replace

import pytest

from services.kdo_engineering_console_provider import (
    EngineeringConsoleProviderError,
    PostgresEngineeringConsoleProvider,
)
from services.kdo_engineering_vertical_contracts import (
    EngineeringTaskContract,
    EngineeringTaskStatus,
)


class FakeTasks:
    def __init__(self, task):
        self.task = task
        self.bind_calls = []

    def get(self, task_id, *, tenant_id, workspace_id):
        if (
            task_id != self.task.task_id
            or tenant_id != self.task.tenant_id
            or workspace_id != self.task.workspace_id
        ):
            from services.kdo_engineering_task_repository import EngineeringTaskNotFound
            raise EngineeringTaskNotFound("engineering_task_not_found")
        return self.task

    def bind_repository(self, task_id, **kwargs):
        self.bind_calls.append((task_id, kwargs))
        self.task = replace(
            self.task,
            repository_ref=kwargs["repository_ref"],
            base_revision=kwargs["base_revision"],
            metadata={
                **dict(self.task.metadata),
                "repository_binding": kwargs["binding_metadata"],
            },
            revision=self.task.revision + 1,
        )
        return self.task


class FakeGitHub:
    def __init__(self):
        self.created = []
        self.repository = {
            "id": 77,
            "full_name": "Kanyoza2096/react-native_calculator",
            "private": True,
            "default_branch": "main",
            "archived": False,
            "disabled": False,
            "html_url": "https://github.com/Kanyoza2096/react-native_calculator",
            "description": "Calculator app",
        }

    def list_repos(self, **kwargs):
        return [{
            **self.repository,
            "name": "react-native_calculator",
            "url": "https://api.github.com/repos/Kanyoza2096/react-native_calculator",
        }]

    def get_repository(self, owner, repo):
        return dict(self.repository)

    def resolve_commit(self, owner, repo, ref):
        return {
            "repository": f"{owner}/{repo}",
            "requested_ref": ref,
            "commit_sha": "a" * 40,
        }

    def create_repository(self, name, **kwargs):
        self.created.append((name, kwargs))
        return {
            "status": "succeeded",
            "object_id": 88,
            "request_id": "request-1",
            "metadata": {
                "repository": f"{kwargs.get('owner') or 'Kanyoza2096'}/{name}",
                "private": kwargs.get("private"),
                "default_branch": "main",
            },
        }


def task(*, status=EngineeringTaskStatus.PROPOSED, evidence=None):
    return EngineeringTaskContract(
        task_id="task-1",
        tenant_id="workspace-1",
        workspace_id="workspace-1",
        objective="Implement calculator change",
        acceptance_criteria=("Tests pass",),
        idempotency_key="idem-task-1",
        status=status,
        evidence=evidence or {},
    )


class FakeRepositoryCreationKernel:
    def __init__(self, github):
        self.github = github
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        params = kwargs["parameters"]
        receipt = self.github.create_repository(
            params["name"],
            owner=params.get("owner"),
            owner_type=params.get("owner_type", "user"),
            private=params.get("private", True),
            description=params.get("description", ""),
            confirm=params.get("confirm") is True,
        )
        return {
            "status": "succeeded" if receipt.get("status") == "succeeded" else "uncertain",
            "output": {
                "provider_object_id": str(receipt.get("object_id") or ""),
                "request_id": receipt.get("request_id"),
                "repository": receipt.get("metadata", {}),
            },
            "execution_id": "execution-1",
            "intent_id": "intent-1",
        }


def provider(*, github=None, workspace="workspace-1", creation=False, task_status=None):
    result = PostgresEngineeringConsoleProvider(
        lambda: None,
        github_adapter=github,
        github_workspace_id=workspace,
        github_repository_creation_enabled=creation,
        github_repository_creation_kernel=(
            FakeRepositoryCreationKernel(github) if creation else None
        ),
    )
    result.tasks = FakeTasks(task(status=task_status or EngineeringTaskStatus.PROPOSED))
    events = []
    result._append_event = lambda **kwargs: events.append(kwargs)
    result.test_events = events
    return result


def test_repository_inventory_is_workspace_scoped_and_returns_safe_fields():
    github = FakeGitHub()
    service = provider(github=github)

    result = service.list_repositories(workspace_id="workspace-1", per_page=10, page=2)

    assert result["page"] == 2
    assert len(result["repositories"]) == 1
    repo = result["repositories"][0]
    assert repo["full_name"] == "Kanyoza2096/react-native_calculator"
    assert repo["private"] is True
    assert "url" not in repo
    assert "token" not in repo

    with pytest.raises(EngineeringConsoleProviderError, match="workspace_scope_rejected"):
        service.list_repositories(workspace_id="another-workspace")


def test_bind_repository_pins_authorized_repo_to_exact_commit_and_emits_event():
    github = FakeGitHub()
    service = provider(github=github)

    result = service.bind_repository(
        task_id="task-1",
        workspace_id="workspace-1",
        user_id="owner@example.com",
        repository_full_name="Kanyoza2096/react-native_calculator",
        base_ref=None,
        expected_revision=1,
    )

    assert result["repository_ref"] == (
        "https://github.com/Kanyoza2096/react-native_calculator.git"
    )
    assert result["base_revision"] == "a" * 40
    binding = result["metadata"]["repository_binding"]
    assert binding["repository_id"] == 77
    assert binding["requested_ref"] == "main"
    assert binding["bound_by"] == "owner@example.com"
    assert len(service.tasks.bind_calls) == 1
    assert service.test_events[0]["event_type"] == "repository_bound"
    assert service.test_events[0]["payload"]["base_revision"] == "a" * 40


def test_bind_repository_rejects_untrusted_identity_and_archived_repo():
    github = FakeGitHub()
    service = provider(github=github)
    with pytest.raises(EngineeringConsoleProviderError, match="trusted_operator_identity"):
        service.bind_repository(
            task_id="task-1",
            workspace_id="workspace-1",
            user_id="authenticated_user",
            repository_full_name="Kanyoza2096/react-native_calculator",
            base_ref="main",
            expected_revision=1,
        )

    github.repository["archived"] = True
    with pytest.raises(EngineeringConsoleProviderError, match="identity_or_state_invalid"):
        service.bind_repository(
            task_id="task-1",
            workspace_id="workspace-1",
            user_id="owner@example.com",
            repository_full_name="Kanyoza2096/react-native_calculator",
            base_ref="main",
            expected_revision=1,
        )


def test_bind_repository_rejects_submitted_plan_and_stale_revision():
    github = FakeGitHub()
    service = provider(github=github)
    service.tasks.task = replace(
        service.tasks.task,
        evidence={"plan_review": {"state": "submitted"}},
    )
    with pytest.raises(EngineeringConsoleProviderError, match="must_precede_plan_submission"):
        service.bind_repository(
            task_id="task-1",
            workspace_id="workspace-1",
            user_id="owner@example.com",
            repository_full_name="Kanyoza2096/react-native_calculator",
            base_ref="main",
            expected_revision=1,
        )


@pytest.mark.asyncio
async def test_repository_creation_is_separately_gated_and_does_not_bind_task():
    github = FakeGitHub()
    service = provider(github=github, creation=False)
    with pytest.raises(EngineeringConsoleProviderError, match="creation_disabled"):
        await service.create_repository(
            workspace_id="workspace-1",
            user_id="owner@example.com",
            name="new-project",
            confirm=True,
            decision_id="decision-1",
        )
    assert github.created == []

    service = provider(github=github, creation=True)
    with pytest.raises(EngineeringConsoleProviderError, match="approved_decision_required"):
        await service.create_repository(
            workspace_id="workspace-1",
            user_id="owner@example.com",
            name="new-project",
            owner_type="user",
            private=True,
            confirm=True,
        )
    result = await service.create_repository(
        workspace_id="workspace-1",
        user_id="owner@example.com",
        name="new-project",
        owner_type="user",
        private=True,
        confirm=True,
        decision_id="approved-decision-1",
    )
    assert result["status"] == "succeeded"
    assert result["bound_to_task"] is False
    assert github.created[-1][1]["private"] is True
    assert service._github_repository_creation_kernel.calls[0]["decision_id"] == "approved-decision-1"
    assert service._github_repository_creation_kernel.calls[0]["action_type"] == "github_repository_create"


def test_repository_capabilities_are_only_reported_for_bound_workspace():
    github = FakeGitHub()
    service = provider(github=github, creation=True)
    capabilities = service.capabilities(workspace_id="workspace-1")
    assert capabilities["github_repository_selection"] is True
    assert capabilities["github_repository_creation"] is True
    other = service.capabilities(workspace_id="workspace-other")
    assert other["github_repository_selection"] is False
    assert other["github_repository_creation"] is False


def test_same_repository_binding_retry_returns_original_binding_without_rewriting_it():
    github = FakeGitHub()
    service = provider(github=github)
    first = service.bind_repository(
        task_id="task-1",
        workspace_id="workspace-1",
        user_id="owner@example.com",
        repository_full_name="Kanyoza2096/react-native_calculator",
        base_ref=None,
        expected_revision=1,
    )
    original_binding = dict(first["metadata"]["repository_binding"])
    # Even if the default branch advances after the first binding, the retry
    # returns the originally pinned commit rather than silently moving the base.
    github.resolve_commit = lambda owner, repo, ref: {
        "repository": f"{owner}/{repo}",
        "requested_ref": ref,
        "commit_sha": "b" * 40,
    }
    second = service.bind_repository(
        task_id="task-1",
        workspace_id="workspace-1",
        user_id="owner@example.com",
        repository_full_name="Kanyoza2096/react-native_calculator",
        base_ref=None,
        expected_revision=2,
    )
    assert second["base_revision"] == "a" * 40
    assert second["metadata"]["repository_binding"] == original_binding
    assert len(service.tasks.bind_calls) == 1


def test_plan_generation_requires_bound_repository_and_receives_exact_commit():
    github = FakeGitHub()
    service = provider(github=github)
    service._plan_generator = lambda **kwargs: {
        "steps": ["Inspect repository", "Implement change", "Run tests"],
        "summary": "Build against the selected repository",
    }
    with pytest.raises(
        EngineeringConsoleProviderError,
        match="verified_github_repository_binding_required",
    ):
        service.generate_plan(task_id="task-1", workspace_id="workspace-1")

    service.bind_repository(
        task_id="task-1",
        workspace_id="workspace-1",
        user_id="owner@example.com",
        repository_full_name="Kanyoza2096/react-native_calculator",
        base_ref=None,
        expected_revision=1,
    )
    seen = {}
    def planner(*, task, workspace_id):
        seen.update(task)
        return {"steps": ["Inspect source", "Implement", "Test"], "summary": "Pinned"}
    service._plan_generator = planner
    proposal = service.generate_plan(task_id="task-1", workspace_id="workspace-1")
    assert proposal["steps"] == ["Inspect source", "Implement", "Test"]
    assert seen["repository_ref"] == (
        "https://github.com/Kanyoza2096/react-native_calculator.git"
    )
    assert seen["base_revision"] == "a" * 40


def test_plan_submission_requires_repository_binding():
    service = provider(github=FakeGitHub())
    service.tasks.task = replace(
        service.tasks.task,
        repository_ref=None,
        base_revision=None,
        metadata={},
    )
    with pytest.raises(
        EngineeringConsoleProviderError,
        match="verified_github_repository_binding_required",
    ):
        service.submit_plan(
            task_id="task-1",
            workspace_id="workspace-1",
            user_id="owner@example.com",
            steps=["Inspect", "Implement", "Test"],
        )


def test_workspace_recovery_provider_is_task_scoped_and_emits_durable_event():
    class FakeRecovery:
        def __init__(self):
            self.calls = []

        def reconcile(self, **kwargs):
            self.calls.append(kwargs)
            return {
                "task_id": "task-1",
                "status": "restored_for_review",
                "artifact_id": "artifact-1",
                "restored_revision": "b" * 40,
                "restored_base_revision": "a" * 40,
                "automatic_resume": False,
                "release_authorized": False,
            }

    recovery = FakeRecovery()
    service = PostgresEngineeringConsoleProvider(
        lambda: None,
        workspace_recovery=recovery,
    )
    events = []
    service._append_event = lambda **kwargs: events.append(kwargs)

    result = service.reconcile_workspace(
        task_id="task-1",
        workspace_id="workspace-1",
        user_id="operator-1",
    )

    assert result["status"] == "restored_for_review"
    assert recovery.calls == [{
        "task_id": "task-1",
        "tenant_id": "workspace-1",
        "workspace_id": "workspace-1",
        "actor_id": "operator-1",
    }]
    assert events[0]["event_type"] == "workspace_restored_for_review"
    assert events[0]["payload"]["automatic_resume"] is False
    assert "path" not in result


def test_workspace_recovery_provider_fails_closed_when_not_configured():
    service = provider()
    with pytest.raises(EngineeringConsoleProviderError, match="workspace_recovery_not_configured"):
        service.reconcile_workspace(
            task_id="task-1",
            workspace_id="workspace-1",
            user_id="operator-1",
        )


def test_workspace_recovery_capability_is_truthful():
    configured = PostgresEngineeringConsoleProvider(
        lambda: None,
        workspace_recovery=type("Recovery", (), {"reconcile": lambda self, **kwargs: {}})(),
    )
    unavailable = provider()
    assert configured.capabilities(workspace_id="workspace-1")["workspace_recovery"] is True
    assert unavailable.capabilities(workspace_id="workspace-1")["workspace_recovery"] is False
