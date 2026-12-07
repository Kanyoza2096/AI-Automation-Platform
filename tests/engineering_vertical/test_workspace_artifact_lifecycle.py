from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import shutil
import subprocess

import pytest

from services.kdo_engineering_artifacts import SQLiteEngineeringArtifactRepository
from services.kdo_engineering_workspace_artifact_lifecycle import (
    EngineeringWorkspaceArtifactLifecycle,
    EngineeringWorkspaceArtifactLifecycleError,
)


def _task():
    return SimpleNamespace(
        tenant_id="tenant-a",
        workspace_id="workspace-a",
        task_id="task-a",
        repository_ref="https://github.com/acme/widget.git",
        base_revision="a" * 40,
        status="awaiting_review",
    )


class FakeRepositorySource:
    def prepare_workspace(self, repository_ref, base_ref, destination):
        root = Path(destination)
        root.mkdir(parents=True)
        (root / "app.py").write_text("print('original')\n", encoding="utf-8")
        return SimpleNamespace(
            repository_ref=repository_ref,
            repository_full_name="acme/widget",
            repository_id=42,
            base_revision=base_ref,
            synthetic_revision="b" * 40,
            path=str(root),
            file_count=1,
            total_bytes=20,
        )


def test_source_and_final_workspace_snapshots_restore_clean_review_checkout(tmp_path):
    source_root = tmp_path / "sources"
    managed_root = tmp_path / "workspaces"
    artifacts = SQLiteEngineeringArtifactRepository()
    lifecycle = EngineeringWorkspaceArtifactLifecycle(
        artifact_repository=artifacts,
        source_root=source_root,
        managed_root=managed_root,
    )
    task = _task()

    source = lifecycle.prepare_repository(
        task=task,
        repository_source=FakeRepositorySource(),
    )
    base_artifacts = artifacts.list_task(
        task.task_id, tenant_id=task.tenant_id, workspace_id=task.workspace_id,
    )
    assert any(item.metadata["snapshot_role"] == "base" for item in base_artifacts)
    assert source.base_revision == task.base_revision

    workspace = managed_root / "task-worktree"
    workspace.mkdir()
    (workspace / "app.py").write_text("print('changed')\n", encoding="utf-8")
    (workspace / "README.md").write_text("# Review snapshot\n", encoding="utf-8")

    saved = lifecycle.persist_workspace(
        task=task,
        workspace_path=workspace,
        snapshot_role="final",
        upstream_base_revision=task.base_revision,
        synthetic_revision=source.synthetic_revision,
        status="awaiting_review",
    )
    assert saved["snapshot_role"] == "final"

    # A stale interrupted snapshot can be newer by timestamp, but an
    # AWAITING_REVIEW task must restore only its final review artifact.
    stale_workspace = managed_root / "late-stale-workspace"
    stale_workspace.mkdir()
    (stale_workspace / "app.py").write_text("print('stale-interrupted')\\n", encoding="utf-8")
    lifecycle.persist_workspace(
        task=task,
        workspace_path=stale_workspace,
        snapshot_role="interrupted",
        upstream_base_revision=task.base_revision,
        synthetic_revision=source.synthetic_revision,
        status="interrupted_or_failed",
    )
    shutil.rmtree(workspace)
    shutil.rmtree(stale_workspace)

    restored = lifecycle.restore_workspace(
        task=task,
        workspace_path=workspace,
        branch="kdo/task-a",
    )

    assert restored["automatic_resume"] is False
    assert restored["release_authorized"] is False
    assert restored["artifact_id"] == saved["artifact_id"]
    assert (workspace / "app.py").read_text(encoding="utf-8") == "print('changed')\n"
    assert (workspace / "README.md").exists()
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
    )
    assert status.stdout == ""

    patch = subprocess.run(
        ["git", "diff", "HEAD^", "HEAD", "--", "app.py"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "-print('original')" in patch.stdout
    assert "+print('changed')" in patch.stdout
    origin = subprocess.run(
        ["git", "config", "--local", "--get", "remote.origin.url"],
        cwd=workspace,
        check=True,
        capture_output=True,
        text=True,
    )
    assert origin.stdout.strip() == "https://github.com/acme/widget.git"


def test_restore_chooses_latest_review_snapshot_not_base_snapshot(tmp_path):
    source_root = tmp_path / "sources"
    managed_root = tmp_path / "workspaces"
    artifacts = SQLiteEngineeringArtifactRepository()
    lifecycle = EngineeringWorkspaceArtifactLifecycle(
        artifact_repository=artifacts,
        source_root=source_root,
        managed_root=managed_root,
    )
    task = _task()
    lifecycle.prepare_repository(task=task, repository_source=FakeRepositorySource())

    workspace = managed_root / "task-worktree"
    workspace.mkdir()
    (workspace / "app.py").write_text("print('review-ready')\n", encoding="utf-8")
    lifecycle.persist_workspace(
        task=task,
        workspace_path=workspace,
        snapshot_role="final",
        upstream_base_revision=task.base_revision,
        synthetic_revision="b" * 40,
        status="awaiting_review",
    )
    shutil.rmtree(workspace)

    restored = lifecycle.restore_workspace(
        task=task,
        workspace_path=workspace,
        branch="kdo/task-a",
    )
    assert restored["snapshot_role"] == "final"
    assert "review-ready" in (workspace / "app.py").read_text(encoding="utf-8")


def test_persist_workspace_rejects_symlinked_task_workspace_path(tmp_path):
    source_root = tmp_path / "sources"
    managed_root = tmp_path / "workspaces"
    artifacts = SQLiteEngineeringArtifactRepository()
    lifecycle = EngineeringWorkspaceArtifactLifecycle(
        artifact_repository=artifacts,
        source_root=source_root,
        managed_root=managed_root,
    )
    task = _task()
    lifecycle.prepare_repository(task=task, repository_source=FakeRepositorySource())

    real_workspace = managed_root / "real-task"
    real_workspace.mkdir()
    (real_workspace / "app.py").write_text("print('another task')\\n", encoding="utf-8")
    linked_workspace = managed_root / "task-worktree"
    linked_workspace.symlink_to(real_workspace, target_is_directory=True)

    with pytest.raises(
        EngineeringWorkspaceArtifactLifecycleError,
        match="task_workspace_symlink_forbidden",
    ):
        lifecycle.persist_workspace(
            task=task,
            workspace_path=linked_workspace,
            snapshot_role="final",
            upstream_base_revision=task.base_revision,
            synthetic_revision="b" * 40,
            status="awaiting_review",
        )

    assert artifacts.list_task(task.task_id, tenant_id=task.tenant_id, workspace_id=task.workspace_id)
