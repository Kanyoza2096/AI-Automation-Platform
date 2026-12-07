"""Durable, bounded source and review snapshots for ephemeral engineering workers.

The lifecycle stores task source and final worktree archives in the private artifact
repository. It does not resume work, approve patches, merge branches, or release code.
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
from typing import Any

from services.kdo_engineering_workspace_packager import (
    TaskWorkspacePackager,
    WorkspaceBundleError,
    WorkspaceResultValidator,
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
        raw_source_root = Path(source_root).expanduser()
        raw_managed_root = Path(managed_root).expanduser()
        if raw_source_root.is_symlink() or raw_managed_root.is_symlink():
            raise EngineeringWorkspaceArtifactLifecycleError("workspace_artifact_root_symlink_forbidden")
        self.source_root = raw_source_root.resolve()
        self.managed_root = raw_managed_root.resolve()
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
            if Path(source.path).resolve() != destination.resolve():
                raise EngineeringWorkspaceArtifactLifecycleError("repository_source_workspace_path_mismatch")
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

    def restore_workspace(
        self,
        *,
        task: Any,
        workspace_path: str | Path,
        branch: str,
    ) -> dict[str, Any]:
        """Restore a review workspace on its saved base source; never resume execution."""
        if not isinstance(branch, str) or not branch.strip() or "\\x00" in branch:
            raise EngineeringWorkspaceArtifactLifecycleError("workspace_branch_invalid")
        destination_raw = Path(os.path.abspath(Path(workspace_path)))
        try:
            relative = destination_raw.relative_to(self.managed_root)
        except ValueError as exc:
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_outside_managed_root") from exc
        if not relative.parts:
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_path_invalid")
        cursor = self.managed_root
        for part in relative.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_symlink_forbidden")
        if destination_raw.exists():
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_already_exists")
        resolved = destination_raw.resolve(strict=False)
        try:
            resolved.relative_to(self.managed_root)
        except ValueError as exc:
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_path_escape") from exc

        try:
            artifacts = self.artifacts.list_task(
                task.task_id,
                tenant_id=task.tenant_id,
                workspace_id=task.workspace_id,
                limit=100,
            )
        except Exception as exc:
            raise EngineeringWorkspaceArtifactLifecycleError("task_artifact_inventory_unavailable") from exc
        task_status = getattr(getattr(task, "status", None), "value", getattr(task, "status", None))
        if task_status == "awaiting_review":
            allowed_roles = {"final"}
        elif task_status == "blocked":
            allowed_roles = {"quality_blocked", "interrupted"}
        else:
            allowed_roles = set()
        candidates = [
            item for item in artifacts
            if item.kind == "repository_snapshot"
            and isinstance(item.metadata, dict)
            and item.metadata.get("snapshot_role") in allowed_roles
        ]
        if not candidates:
            raise EngineeringWorkspaceArtifactLifecycleError("review_workspace_snapshot_not_found")
        artifact = sorted(candidates, key=lambda item: (item.created_at, item.artifact_id), reverse=True)[0]

        def scoped_artifact(item: Any):
            manifest, content = self.artifacts.get(
                item.artifact_id,
                tenant_id=task.tenant_id,
                workspace_id=task.workspace_id,
                task_id=task.task_id,
            )
            if (
                manifest.tenant_id != task.tenant_id
                or manifest.workspace_id != task.workspace_id
                or manifest.task_id != task.task_id
                or manifest.kind != "repository_snapshot"
            ):
                raise EngineeringWorkspaceArtifactLifecycleError("review_snapshot_scope_mismatch")
            if getattr(task, "repository_ref", None) and item.metadata.get("repository_ref") != task.repository_ref:
                raise EngineeringWorkspaceArtifactLifecycleError("review_snapshot_repository_binding_mismatch")
            if getattr(task, "base_revision", None) and manifest.base_revision != task.base_revision:
                raise EngineeringWorkspaceArtifactLifecycleError("review_snapshot_base_revision_mismatch")
            validated = WorkspaceResultValidator().validate(content)
            return manifest, validated

        base_candidates = [
            item for item in artifacts
            if item.kind == "repository_snapshot"
            and isinstance(item.metadata, dict)
            and item.metadata.get("snapshot_role") == "base"
        ]
        if not base_candidates:
            raise EngineeringWorkspaceArtifactLifecycleError("repository_base_snapshot_not_found")
        base_artifact = sorted(
            base_candidates,
            key=lambda item: (item.created_at, item.artifact_id),
            reverse=True,
        )[0]
        try:
            base_manifest, base_bundle = scoped_artifact(base_artifact)
            review_manifest, review_bundle = scoped_artifact(artifact)
            if (
                base_manifest.base_revision != review_manifest.base_revision
                or base_artifact.metadata.get("repository_ref") != artifact.metadata.get("repository_ref")
                or base_artifact.metadata.get("upstream_base_revision") != artifact.metadata.get("upstream_base_revision")
                or base_artifact.metadata.get("synthetic_revision") != artifact.metadata.get("synthetic_revision")
            ):
                raise EngineeringWorkspaceArtifactLifecycleError("review_snapshot_base_binding_mismatch")
            canonical = str(artifact.metadata.get("repository_ref") or "")
            if not canonical:
                canonical = str(getattr(task, "repository_ref", "") or "")
            from services.kdo_engineering_workspaces import canonical_github_repository_ref
            canonical = canonical_github_repository_ref(canonical)
        except Exception as exc:
            if isinstance(exc, EngineeringWorkspaceArtifactLifecycleError):
                raise
            raise EngineeringWorkspaceArtifactLifecycleError("review_workspace_snapshot_integrity_failed") from exc

        try:
            destination_raw.mkdir(mode=0o700, parents=True, exist_ok=False)
            root = destination_raw.resolve()

            def safe_output_path(relative_path: str) -> Path:
                relative_file = PurePosixPath(relative_path)
                if (
                    not relative_file.parts
                    or relative_file.is_absolute()
                    or any(part in {"", ".", ".."} for part in relative_file.parts)
                ):
                    raise EngineeringWorkspaceArtifactLifecycleError("snapshot_restore_path_invalid")
                output_path = root.joinpath(*relative_file.parts)
                output_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                real_parent = output_path.parent.resolve()
                if os.path.commonpath((str(root), str(real_parent))) != str(root):
                    raise EngineeringWorkspaceArtifactLifecycleError("snapshot_restore_path_escape")
                parent = root
                for part in relative_file.parts[:-1]:
                    parent = parent / part
                    if parent.is_symlink() or not parent.is_dir():
                        raise EngineeringWorkspaceArtifactLifecycleError("snapshot_restore_parent_invalid")
                if output_path.is_symlink():
                    raise EngineeringWorkspaceArtifactLifecycleError("snapshot_restore_symlink_forbidden")
                return output_path

            def write_file(item: Any, *, overwrite: bool) -> None:
                output_path = safe_output_path(item.path)
                flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
                flags |= os.O_TRUNC if overwrite else os.O_EXCL
                descriptor = os.open(output_path, flags, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(item.content)

            for item in base_bundle.files:
                write_file(item, overwrite=False)

            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": str(root),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0",
                "GIT_PAGER": "cat",
                "LC_ALL": "C",
            }

            def git(args: list[str]) -> str:
                result = subprocess.run(
                    ["git", *args],
                    cwd=str(root),
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    errors="replace",
                    timeout=30,
                    shell=False,
                    check=False,
                )
                if result.returncode != 0:
                    raise EngineeringWorkspaceArtifactLifecycleError("snapshot_restore_git_initialization_failed")
                return result.stdout.strip()

            git(["check-ref-format", "--branch", branch])
            git(["init", "--quiet"])
            git(["config", "core.hooksPath", os.devnull])
            git(["config", "user.name", "KDO Engineering"])
            git(["config", "user.email", "kdo-engineering@invalid"])
            git(["add", "--all"])
            git(["commit", "--quiet", "-m", "KDO source snapshot baseline"])
            baseline_revision = git(["rev-parse", "--verify", "HEAD"])

            review_paths = {item.path for item in review_bundle.files}
            for item in base_bundle.files:
                if item.path not in review_paths:
                    stale = safe_output_path(item.path)
                    if stale.exists() and not stale.is_dir():
                        stale.unlink()
                        parent = stale.parent
                        while parent != root:
                            try:
                                parent.rmdir()
                            except OSError:
                                break
                            parent = parent.parent
            for item in review_bundle.files:
                write_file(item, overwrite=True)

            git(["remote", "add", "origin", f"https://{canonical}.git"])
            git(["checkout", "-b", branch])
            git(["add", "--all"])
            git(["commit", "--allow-empty", "--quiet", "-m", "Restore KDO review snapshot"])
            revision = git(["rev-parse", "--verify", "HEAD"])
            if (
                len(baseline_revision) != 40
                or len(revision) != 40
                or any(char not in "0123456789abcdef" for char in baseline_revision + revision)
            ):
                raise EngineeringWorkspaceArtifactLifecycleError("snapshot_restore_revision_invalid")
        except Exception as exc:
            try:
                if destination_raw.exists() and not destination_raw.is_symlink():
                    shutil.rmtree(destination_raw)
            except OSError:
                pass
            if isinstance(exc, EngineeringWorkspaceArtifactLifecycleError):
                raise
            raise EngineeringWorkspaceArtifactLifecycleError("review_workspace_restore_failed") from exc

        return {
            "artifact_id": review_manifest.artifact_id,
            "snapshot_role": artifact.metadata["snapshot_role"],
            "restored_path": str(root),
            "restored_revision": revision,
            "restored_base_revision": baseline_revision,
            "upstream_base_revision": review_manifest.base_revision,
            "source_synthetic_revision": base_artifact.metadata.get("synthetic_revision"),
            "restore_is_advisory": True,
            "automatic_resume": False,
            "release_authorized": False,
        }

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
        raw_workspace = Path(os.path.abspath(Path(workspace_path)))
        try:
            relative_workspace = raw_workspace.relative_to(self.managed_root)
        except ValueError as exc:
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_outside_managed_root") from exc
        if not relative_workspace.parts:
            raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_missing_or_unsafe")
        cursor = self.managed_root
        for part in relative_workspace.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise EngineeringWorkspaceArtifactLifecycleError("task_workspace_symlink_forbidden")
        workspace = raw_workspace.resolve()
        if (
            workspace != raw_workspace
            or workspace == self.managed_root
            or not workspace.is_dir()
        ):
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
