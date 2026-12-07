"""Real PostgreSQL integration coverage for shared task/workspace repositories."""
from __future__ import annotations

import hashlib
import json
import os
import uuid

import pytest

DSN = os.getenv("KDO_ENGINEERING_TEST_POSTGRES_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="requires disposable PostgreSQL integration database")
psycopg = pytest.importorskip("psycopg")

from services.kdo_engineering_postgres_repositories import (
    PostgresEngineeringTaskRepository, PostgresEngineeringWorkspaceRepository,
    PostgresEngineeringRepositoryError,
)
from services.kdo_engineering_task_repository import EngineeringTaskConflict, EngineeringTaskNotFound
from services.kdo_engineering_phase16_2_postgres import create_postgres_phase162_workflow
from services.kdo_engineering_vertical_contracts import EngineeringTaskContract, EngineeringTaskStatus


@pytest.fixture
def repositories():
    suffix = uuid.uuid4().hex
    tenant, workspace = f"it-tenant-{suffix}", f"it-workspace-{suffix}"
    def connect():
        return psycopg.connect(DSN)
    tasks = PostgresEngineeringTaskRepository(connect)
    workspaces = PostgresEngineeringWorkspaceRepository(connect)
    yield tasks, workspaces, tenant, workspace
    with connect() as conn:
        conn.execute("DELETE FROM public.kdo_engineering_plan_reviews WHERE tenant_id=%s AND workspace_id=%s", (tenant, workspace))
        conn.execute("DELETE FROM public.kdo_engineering_workspaces WHERE tenant_id=%s AND workspace_id=%s", (tenant, workspace))
        conn.execute("DELETE FROM public.kdo_engineering_tasks WHERE tenant_id=%s AND workspace_id=%s", (tenant, workspace))


def make_task(tenant: str, workspace: str, task_id: str = "task-a") -> EngineeringTaskContract:
    return EngineeringTaskContract(
        task_id=task_id, tenant_id=tenant, workspace_id=workspace,
        objective="integration task", acceptance_criteria=("tests pass",),
        idempotency_key="idem-" + task_id,
        metadata={"source": "integration"}, evidence={"initial": True},
    )


def test_postgres_task_repository_roundtrip_idempotency_scope_and_revision_cas(repositories):
    tasks, _workspaces, tenant, workspace = repositories
    task = make_task(tenant, workspace)
    assert tasks.create(task) == task
    assert tasks.create(task) == task
    assert tasks.get(task.task_id, tenant_id=tenant, workspace_id=workspace) == task
    assert tasks.list_scope(tenant_id=tenant, workspace_id=workspace) == [task]

    planned = tasks.transition(task.task_id, EngineeringTaskStatus.PLANNED,
        tenant_id=tenant, workspace_id=workspace, expected_revision=1,
        evidence={"plan_digest": "a" * 64})
    assert planned.status == EngineeringTaskStatus.PLANNED
    assert planned.revision == 2
    with pytest.raises(EngineeringTaskConflict, match="stale_revision"):
        tasks.transition(task.task_id, EngineeringTaskStatus.QUEUED,
            tenant_id=tenant, workspace_id=workspace, expected_revision=1)
    with pytest.raises(EngineeringTaskNotFound):
        tasks.get(task.task_id, tenant_id=tenant + "-other", workspace_id=workspace)


def test_postgres_workspace_and_plan_review_are_scope_bound_and_first_write_wins(repositories):
    tasks, workspaces, tenant, workspace = repositories
    task = tasks.create(make_task(tenant, workspace))
    record = workspaces.put(tenant_id=tenant, workspace_id=workspace, task_id=task.task_id,
        path="/managed/task-a", branch="kdo/task-a", base_revision="a" * 40,
        head_revision="a" * 40)
    assert workspaces.get(task.task_id, tenant_id=tenant, workspace_id=workspace) == record
    assert workspaces.list_scope(tenant_id=tenant, workspace_id=workspace) == [record]
    updated = workspaces.mark_status(task.task_id, tenant_id=tenant, workspace_id=workspace,
        status="awaiting_review", head_revision="b" * 40)
    assert updated.status == "awaiting_review"
    assert updated.head_revision == "b" * 40

    workspaces.record_plan_review(tenant_id=tenant, workspace_id=workspace, task_id=task.task_id,
        plan_digest="c" * 64, reviewer_id="reviewer-1", decision="approved", reason="checked")
    review = workspaces.get_plan_review(task.task_id, tenant_id=tenant, workspace_id=workspace)
    assert review["decision"] == "approved"
    assert review["reviewer_id"] == "reviewer-1"
    with pytest.raises(Exception, match="plan_review_already_recorded"):
        workspaces.record_plan_review(tenant_id=tenant, workspace_id=workspace, task_id=task.task_id,
            plan_digest="d" * 64, reviewer_id="reviewer-2", decision="rejected")
    with pytest.raises(EngineeringTaskNotFound):
        workspaces.get(task.task_id, tenant_id=tenant + "-other", workspace_id=workspace)


def test_postgres_plan_approval_is_atomic_and_precedes_workspace_creation(repositories):
    tasks, workspaces, tenant, workspace = repositories
    task = tasks.create(make_task(tenant, workspace))
    plan_steps = ["inspect", "implement", "test"]
    plan_digest = hashlib.sha256(
        json.dumps(plan_steps, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    submitted = tasks.update_evidence(
        task.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        expected_revision=task.revision,
        evidence={
            "plan_review": {
                "state": "submitted",
                "steps": plan_steps,
                "digest": plan_digest,
                "submitted_by": "author-1",
            }
        },
    )

    approved = tasks.review_plan_atomically(
        task.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        expected_revision=submitted.revision,
        reviewer_id="author-1",
        approve=True,
        reason="submitter reviewed the plan",
    )

    assert approved.status == EngineeringTaskStatus.PLANNED
    assert approved.evidence["plan_review"]["approved_digest"] == plan_digest
    assert approved.evidence["plan_review"]["reviewed_by"] == "author-1"
    # Approval must persist before execution creates its worktree.
    assert workspaces.list_scope(tenant_id=tenant, workspace_id=workspace) == []
    ledger = workspaces.get_plan_review(
        task.task_id, tenant_id=tenant, workspace_id=workspace
    )
    assert ledger["decision"] == "approved"
    assert ledger["plan_digest"] == plan_digest
    assert ledger["reviewer_id"] == "author-1"
    with pytest.raises(EngineeringTaskConflict, match="stale_revision"):
        tasks.review_plan_atomically(
            task.task_id,
            tenant_id=tenant,
            workspace_id=workspace,
            expected_revision=submitted.revision,
            reviewer_id="reviewer-3",
            approve=False,
        )


def test_postgres_plan_approval_rejects_tampered_specialist_assignments(repositories):
    tasks, _workspaces, tenant, workspace = repositories
    task = tasks.create(make_task(tenant, workspace))
    steps = ["inspect", "implement", "test"]
    assignments = [{"task_id": "backend", "role": "backend_engineer"}]
    step_digest = hashlib.sha256(
        json.dumps(steps, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()
    assignments_digest = hashlib.sha256(
        json.dumps(assignments, sort_keys=True, ensure_ascii=False,
                   separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    submitted = tasks.update_evidence(
        task.task_id, tenant_id=tenant, workspace_id=workspace,
        expected_revision=task.revision,
        evidence={"plan_review": {
            "state": "submitted", "steps": steps, "digest": step_digest,
            "submitted_by": "author-1", "assignments": assignments,
            "assignments_digest": assignments_digest,
        }},
    )
    tampered_review = dict(submitted.evidence["plan_review"])
    tampered_review["assignments"] = [{"task_id": "backend", "role": "security_engineer"}]
    tampered = tasks.update_evidence(
        task.task_id, tenant_id=tenant, workspace_id=workspace,
        expected_revision=submitted.revision,
        evidence={"plan_review": tampered_review},
    )
    with pytest.raises(Exception, match="assignment_digest_mismatch"):
        tasks.review_plan_atomically(
            task.task_id, tenant_id=tenant, workspace_id=workspace,
            expected_revision=tampered.revision, reviewer_id="author-1",
            approve=True, reason="must reject altered assignment evidence",
        )


def test_postgres_plan_approval_rolls_back_task_when_ledger_insert_fails(repositories):
    tasks, workspaces, tenant, workspace = repositories
    task = tasks.create(make_task(tenant, workspace))
    plan_steps = ["inspect", "test"]
    plan_digest = hashlib.sha256(
        json.dumps(plan_steps, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    submitted = tasks.update_evidence(
        task.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        expected_revision=task.revision,
        evidence={
            "plan_review": {
                "state": "submitted",
                "steps": plan_steps,
                "digest": plan_digest,
                "submitted_by": "author-1",
            }
        },
    )
    # Simulate a pre-existing ledger collision. The task update in the atomic
    # method must roll back when the immutable ledger insert cannot succeed.
    with psycopg.connect(DSN) as conn:
        conn.execute(
            """INSERT INTO public.kdo_engineering_plan_reviews
               (tenant_id, workspace_id, task_id, plan_digest, reviewer_id, decision, reason)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            (tenant, workspace, task.task_id, plan_digest, "reviewer-existing", "rejected", "fixture"),
        )

    with pytest.raises(PostgresEngineeringRepositoryError):
        tasks.review_plan_atomically(
            task.task_id,
            tenant_id=tenant,
            workspace_id=workspace,
            expected_revision=submitted.revision,
            reviewer_id="reviewer-new",
            approve=True,
        )

    current = tasks.get(task.task_id, tenant_id=tenant, workspace_id=workspace)
    assert current.status == EngineeringTaskStatus.PROPOSED
    assert current.revision == submitted.revision
    assert current.evidence["plan_review"]["state"] == "submitted"
    ledger = workspaces.get_plan_review(
        task.task_id, tenant_id=tenant, workspace_id=workspace
    )
    assert ledger["reviewer_id"] == "reviewer-existing"
    assert ledger["decision"] == "rejected"


def test_phase162_workflow_uses_atomic_postgres_plan_approval(repositories, tmp_path):
    tasks, workspaces, tenant, workspace = repositories
    workflow = create_postgres_phase162_workflow(
        connection_factory=lambda: psycopg.connect(DSN),
        source_repository_path=tmp_path,
        managed_root=tmp_path / "managed",
        authorize=lambda actor, action, tenant_id, workspace_id: True,
    )
    task = make_task(tenant, workspace, task_id="workflow-task")
    created = workflow.create_task(task, actor_id="author-1")
    submitted = workflow.submit_plan(
        created.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        actor_id="author-1",
        plan=["inspect repository", "implement change", "run tests"],
    )
    assert submitted.evidence["plan_review"]["state"] == "submitted"

    approved = workflow.review_plan(
        submitted.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        reviewer_id="reviewer-2",
        approve=True,
        reason="independent review passed",
    )

    assert approved.status == EngineeringTaskStatus.PLANNED
    assert approved.evidence["plan_review"]["state"] == "approved"
    ledger = workspaces.get_plan_review(
        approved.task_id, tenant_id=tenant, workspace_id=workspace
    )
    assert ledger["decision"] == "approved"
    assert ledger["reviewer_id"] == "reviewer-2"
    assert workspaces.list_scope(tenant_id=tenant, workspace_id=workspace) == []


def test_postgres_repository_binding_is_scope_bound_and_immutable(repositories):
    tasks, _workspaces, tenant, workspace = repositories
    task = tasks.create(make_task(tenant, workspace))
    repository_ref = "https://github.com/Kanyoza2096/react-native_calculator.git"
    base_revision = "a" * 40
    binding = {
        "provider": "github",
        "repository_id": 123,
        "repository_full_name": "Kanyoza2096/react-native_calculator",
        "bound_by": "user-1",
        "requested_ref": "main",
        "commit_sha": base_revision,
    }

    bound = tasks.bind_repository(
        task.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        expected_revision=task.revision,
        repository_ref=repository_ref,
        base_revision=base_revision,
        binding_metadata=binding,
    )

    assert bound.revision == task.revision + 1
    assert bound.repository_ref == repository_ref
    assert bound.base_revision == base_revision
    assert bound.metadata["repository_binding"] == binding
    assert tasks.get(
        task.task_id, tenant_id=tenant, workspace_id=workspace
    ) == bound

    # Exact retries are idempotent and do not advance the revision.
    retried = tasks.bind_repository(
        task.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        expected_revision=bound.revision,
        repository_ref=repository_ref,
        base_revision=base_revision,
        binding_metadata=binding,
    )
    assert retried == bound

    with pytest.raises(Exception, match="repository_binding_already_exists"):
        tasks.bind_repository(
            task.task_id,
            tenant_id=tenant,
            workspace_id=workspace,
            expected_revision=bound.revision,
            repository_ref="https://github.com/Kanyoza2096/another_repo.git",
            base_revision="b" * 40,
            binding_metadata={
                **binding,
                "repository_full_name": "Kanyoza2096/another_repo",
                "commit_sha": "b" * 40,
            },
        )

    with pytest.raises(EngineeringTaskNotFound):
        tasks.bind_repository(
            task.task_id,
            tenant_id=tenant + "-other",
            workspace_id=workspace,
            expected_revision=bound.revision,
            repository_ref=repository_ref,
            base_revision=base_revision,
            binding_metadata=binding,
        )


@pytest.mark.parametrize(
    ("repository_ref", "base_revision", "expected_error"),
    [
        ("https://github.com.example/owner/repo.git", "a" * 40, "canonical_github_https"),
        ("https://github.com/owner/repo", "a" * 40, "canonical_github_https"),
        ("https://github.com/owner/repo.git", "main", "full_commit_sha"),
        ("https://github.com/owner/repo.git", "A" * 40, "full_commit_sha"),
    ],
)
def test_postgres_repository_binding_rejects_noncanonical_inputs(
    repositories, repository_ref, base_revision, expected_error
):
    tasks, _workspaces, tenant, workspace = repositories
    task = tasks.create(make_task(tenant, workspace))
    with pytest.raises(Exception, match=expected_error):
        tasks.bind_repository(
            task.task_id,
            tenant_id=tenant,
            workspace_id=workspace,
            expected_revision=task.revision,
            repository_ref=repository_ref,
            base_revision=base_revision,
            binding_metadata={},
        )


def test_postgres_repository_binding_must_precede_plan_submission(repositories):
    tasks, _workspaces, tenant, workspace = repositories
    task = tasks.create(make_task(tenant, workspace))
    steps = ["inspect repository", "implement", "test"]
    digest = hashlib.sha256(
        json.dumps(steps, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    submitted = tasks.update_evidence(
        task.task_id,
        tenant_id=tenant,
        workspace_id=workspace,
        expected_revision=task.revision,
        evidence={"plan_review": {"state": "submitted", "steps": steps, "digest": digest}},
    )
    with pytest.raises(Exception, match="repository_binding_must_precede_plan_submission"):
        tasks.bind_repository(
            task.task_id,
            tenant_id=tenant,
            workspace_id=workspace,
            expected_revision=submitted.revision,
            repository_ref="https://github.com/Kanyoza2096/react-native_calculator.git",
            base_revision="a" * 40,
            binding_metadata={
                "provider": "github",
                "repository_id": 123,
                "repository_full_name": "Kanyoza2096/react-native_calculator",
                "bound_by": "user-1",
                "requested_ref": "main",
                "commit_sha": "a" * 40,
            },
        )
