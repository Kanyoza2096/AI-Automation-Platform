"""Durable, bounded source and review snapshots for ephemeral engineering workers.

The lifecycle stores task source and final worktree archives in the private artifact
repository. It does not resume work, approve patches, merge branches, or release code.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any

from services.kdo_engineering_workspace_packager import (
    TaskWorkspacePackager,
    WorkspaceBundleError,
)


class EngineeringWorkspaceArtifactLifecycleError(RuntimeError):
    """A task workspace snapshot could not be made durable."""


def _task_key(task: Any) -> str:
    values = (
        getattr(task, "tenant_id", None),
        getattr(task, "workspace_id", None),
        getattr(task, "task_id", None),
    )
    if any(not isinstance(value, str) or not value.strip() for value in values):
        raise EngineeringWorkspaceArtifactLifecycleError("task_scope_required")
    return hashlib.sha256("\\0".join(values).encode("utf-8")).hexdigest()


def _safe_directory(root: Path, key: str) -> Path:
    resolved_root = root.resolve()
    if not resolved_root.is_dir() or resolved_root.is_symlink():
        raise EngineeringWorkspaceArtifactLifecycleError("workspace_artifact_root_invalid")
    destination = resolved_root / key
    try:
        destination.resolve(strict=False).relative_to(resolved_root)
    except ValueError as exc:
        raise EngineeringWorkspaceArtifactLifecycleError("workspace_artifact_path_escape") from exc
    if destination.exists() or destination.is_symlink():
        raise EngineeringWorkspaceArtifactLifecycleError("task_source_workspace_already_exists")
    return destination


class EngineeringWorkspaceArtifactLifecycle:
    """Persist source and final snapshots in scope-keyed immutable Storage objects."""

    def __init__(
        self,
        *,
        artifact_repository: Any,
        source_root: str | Path,
        managed_root: str | Path,
    ) -> None:
        if artifact_repository is None or not callable(getattr(artifact_repository, "put", None)):
            raise EngineeringWorkspaceArtifactLifecycleError("durable_artifact_repository_required")
        self.artifacts = artifact_repository
        self.source_root = Path(source_root).resolve()
        self.managed_root = Path(managed_root).resolve()
        if (
            self.source_root == self.managed_root
            or self.source_root in self.managed_root.parents
            or self.managed_root in self.source_root.parents
        ):
            raise EngineeringWorkspaceArtifactLifecycleError("source_and_managed_roots_must_be_disjoint")
        self.source_root.mkdir(parents=True, exist_ok=True)
        self.managed_root.mkdir(parents=True, exist_ok=True)
        if self.source_root.is_symlink() or self.managed_root.is_symlink():
            raise EngineeringWorkspaceArtifactLifecycleError("workspace_artifact_root_symlink_forbidden")

    def prepare_repository(self, *, task: Any, repository_source: Any):
        """Hydrate the pinned repository commit and persist a clean source snapshot."""
        repository_ref = getattr(task, "repository_ref", None)
        base_revision = getattr(task, "base_revision", None)
        if not isinstance(repository_ref, str) or not repository_ref.strip():
            raise EngineeringWorkspaceArtifactLifecycleError("task_repository_binding_required")
        if (
            not isinstance(base_revision, str)
            or len(base_revision) not in {40, 64}
            or any(char not in "0123456789abcdef" for char in base_revision)
        ):
            raise EngineeringWorkspaceArtifactLifecycleError("task_upstream_commit_sha_invalid")
        destination = _safe_directory(self.source_root, _task_key(task))
        try:
            source = repository_source.prepare_workspace(repository_ref, base_revision, destination)
            bundle = TaskWorkspacePackager(managed_root=self.source_root).package(source.path)
            self.artifacts.put(
                tenant_id=task.tenant_id,
                workspace_id=task.workspace_id,
                task_id=task.task_id,
                kind="repository_snapshot",
                filename="source-snapshot.tar.gz",
                content=bundle.archive,
                base_revision=base_revision,
                metadata={
                    "snapshot_role": "base",
                    "provider": "github",
                    "repository_ref": repository_ref,
                    "repository_full_name": source.repository_full_name,
                    "repository_id": source.repository_id,
                    "upstream_base_revision": base_revision,
                    "synthetic_revision": source.synthetic_revision,
                    "bundle_sha256": bundle.sha256,
                    "file_count": bundle.file_count,
                    "total_uncompressed_bytes": bundle.total_uncompressed_bytes,
                },
            )
            return source
        except Exception as exc:
            # Clean only this newly-created, task-hashed source directory.
            try:
                if destination.exists() and not destination.is_symlink():
                    shutil.rmtree(destination)
            except OSError:
                pass
            if isinstance(exc, EngineeringWorkspaceArtifactLifecycleError):
                raise
            raise EngineeringWorkspaceArtifactLifecycleError("source_snapshot_persistence_failed") from exc

    def persist_workspace(
        self,
        *,
        task: Any,
        workspace_path: str | Path,
        snapshot_role: str,
        upstream_base_revision: str,
        synthetic_revision: str,
        status: str,
    ) -> dict[str, Any]:
        """Persist a final or blocked task workspace before its status is committed."""
        if snapshot_role not in {"final", "quality_blocked", "interrupted"}:
            raise EngineeringWorkspaceArtifactLifecycleError("snapshot_role_invalid")
        workspace = Path(workspace_path).resolve()
        try:
            workspace.relative_to(self.managed_root)
        except ValueError as exc:
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_outside_managed_root") from exc
        if workspace == self.managed_root or not workspace.is_dir() or workspace.is_symlink():
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_missing_or_unsafe")
        try:
            bundle = TaskWorkspacePackager(managed_root=self.managed_root).package(workspace)
            item = self.artifacts.put(
                tenant_id=task.tenant_id,
                workspace_id=task.workspace_id,
                task_id=task.task_id,
                kind="repository_snapshot",
                filename=f"{snapshot_role}-workspace.tar.gz",
                content=bundle.archive,
                base_revision=upstream_base_revision,
                metadata={
                    "snapshot_role": snapshot_role,
                    "provider": "daytona",
                    "repository_ref": task.repository_ref,
                    "upstream_base_revision": upstream_base_revision,
                    "synthetic_revision": synthetic_revision,
                    "status": status,
                    "bundle_sha256": bundle.sha256,
                    "file_count": bundle.file_count,
                    "total_uncompressed_bytes": bundle.total_uncompressed_bytes,
                },
            )
        except Exception as exc:
            if isinstance(exc, EngineeringWorkspaceArtifactLifecycleError):
                raise
            if isinstance(exc, WorkspaceBundleError):
                raise EngineeringWorkspaceArtifactLifecycleError("workspace_snapshot_packaging_failed") from exc
            raise EngineeringWorkspaceArtifactLifecycleError("workspace_snapshot_persistence_failed") from exc
        return {
            "artifact_id": item.artifact_id,
            "sha256": item.sha256,
            "size_bytes": item.size_bytes,
            "bundle_sha256": bundle.sha256,
            "file_count": bundle.file_count,
            "snapshot_role": snapshot_role,
        }
