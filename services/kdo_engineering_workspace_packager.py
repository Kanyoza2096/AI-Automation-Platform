"""Build bounded, secret-conscious archives for isolated execution providers.

This module only packages a task-scoped workspace. It does not upload files,
create provider resources, execute code, or grant worker authority.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tarfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any


class WorkspaceBundleError(RuntimeError):
    """Workspace cannot be packaged within the configured safety boundary."""


_DEFAULT_EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".tox", ".idea", ".vscode", ".aws", ".ssh", ".kube", ".docker",
    ".azure", ".gcloud", ".terraform", ".pulumi", ".vault", ".secrets",
})
_DEFAULT_EXCLUDED_NAMES = frozenset({
    ".env", ".envrc", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    ".dockercfg", "credentials", "credentials.json", "secrets.json",
    "service-account.json", "azureauth.json", "gcloud.json",
    "terraform.tfstate", "terraform.tfstate.backup", "id_rsa", "id_ed25519",
})
_DEFAULT_EXCLUDED_SUFFIXES = (
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".tfstate", ".tfstate.backup",
)


@dataclass(frozen=True)
class WorkspaceBundle:
    archive: bytes
    sha256: str
    file_count: int
    total_uncompressed_bytes: int
    manifest: tuple[dict[str, Any], ...]

    def metadata(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "file_count": self.file_count,
            "total_uncompressed_bytes": self.total_uncompressed_bytes,
            "archive_bytes": len(self.archive),
            "manifest": [dict(item) for item in self.manifest],
        }


class TaskWorkspacePackager:
    """Create a bounded tar.gz of regular files beneath one managed task folder.

    Symlinks and special files fail closed. Known credential/config paths are
    excluded, but this denylist is not a content-based secret scanner: callers
    must still use a clean, task-scoped workspace with no credentials present.
    """

    def __init__(
        self,
        *,
        managed_root: str | Path,
        max_files: int = 2000,
        max_file_bytes: int = 2_000_000,
        max_total_bytes: int = 10_000_000,
    ) -> None:
        self.managed_root = Path(managed_root).resolve()
        if not self.managed_root.is_dir():
            raise WorkspaceBundleError("managed_workspace_root_required")
        for name, value, minimum in (
            ("max_files", max_files, 1),
            ("max_file_bytes", max_file_bytes, 1),
            ("max_total_bytes", max_total_bytes, 1),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
                raise WorkspaceBundleError(f"{name}_invalid")
        if max_file_bytes > max_total_bytes:
            raise WorkspaceBundleError("per_file_limit_exceeds_total_limit")
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes

    @staticmethod
    def _excluded(relative: PurePosixPath) -> bool:
        parts = relative.parts
        lowered = tuple(part.lower() for part in parts)
        if any(part.lower() in _DEFAULT_EXCLUDED_DIRS for part in parts):
            return True
        name = lowered[-1]
        if name in _DEFAULT_EXCLUDED_NAMES or name.startswith(".env."):
            return True
        if name.endswith(_DEFAULT_EXCLUDED_SUFFIXES):
            return True
        return False

    def _task_root(self, workspace: str | Path) -> Path:
        candidate_raw = Path(os.path.abspath(Path(workspace)))
        try:
            relative = candidate_raw.relative_to(self.managed_root)
        except ValueError as exc:
            raise WorkspaceBundleError("workspace_outside_managed_root") from exc
        cursor = self.managed_root
        for part in relative.parts:
            cursor = cursor / part
            if cursor.is_symlink():
                raise WorkspaceBundleError("task_workspace_symlink_forbidden")
        candidate = candidate_raw.resolve()
        try:
            candidate.relative_to(self.managed_root)
        except ValueError as exc:
            raise WorkspaceBundleError("workspace_outside_managed_root") from exc
        if candidate == self.managed_root or not candidate.is_dir():
            raise WorkspaceBundleError("task_scoped_workspace_required")
        return candidate

    def package(self, workspace: str | Path) -> WorkspaceBundle:
        root = self._task_root(workspace)
        collected: list[tuple[str, bytes, str]] = []
        total = 0

        def walk(directory: Path) -> None:
            nonlocal total
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
            except OSError as exc:
                raise WorkspaceBundleError("workspace_scan_failed") from exc
            with_entries = entries
            for entry in with_entries:
                relative = PurePosixPath(Path(entry.path).relative_to(root).as_posix())
                if relative.as_posix() == "KDO_WORKSPACE_MANIFEST.json":
                    raise WorkspaceBundleError("workspace_reserved_manifest_path")
                if self._excluded(relative):
                    continue
                if entry.is_symlink():
                    raise WorkspaceBundleError("workspace_symlink_forbidden")
                if entry.is_dir(follow_symlinks=False):
                    walk(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    raise WorkspaceBundleError("workspace_special_file_forbidden")
                if len(collected) >= self.max_files:
                    raise WorkspaceBundleError("workspace_file_count_limit_exceeded")
                try:
                    size = entry.stat(follow_symlinks=False).st_size
                    if size > self.max_file_bytes:
                        raise WorkspaceBundleError("workspace_file_size_limit_exceeded")
                    if total + size > self.max_total_bytes:
                        raise WorkspaceBundleError("workspace_total_size_limit_exceeded")
                    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                    descriptor = os.open(entry.path, flags)
                    try:
                        opened = os.fstat(descriptor)
                        if not stat.S_ISREG(opened.st_mode):
                            raise WorkspaceBundleError("workspace_special_file_forbidden")
                        if opened.st_size != size:
                            raise WorkspaceBundleError("workspace_file_changed_during_packaging")
                        with os.fdopen(descriptor, "rb", closefd=False) as stream:
                            data = stream.read(self.max_file_bytes + 1)
                    finally:
                        os.close(descriptor)
                except WorkspaceBundleError:
                    raise
                except OSError as exc:
                    raise WorkspaceBundleError("workspace_file_read_failed") from exc
                if len(data) > self.max_file_bytes or len(data) != size:
                    raise WorkspaceBundleError("workspace_file_changed_during_packaging")
                total += len(data)
                collected.append((relative.as_posix(), data, hashlib.sha256(data).hexdigest()))

        walk(root)
        manifest = tuple(
            {"path": name, "size": len(data), "sha256": digest}
            for name, data, digest in collected
        )
        manifest_bytes = json.dumps(
            {"version": 1, "files": manifest},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")

        output = io.BytesIO()
        try:
            with tarfile.open(fileobj=output, mode="w:gz") as archive:
                for name, data, _digest in collected:
                    info = tarfile.TarInfo(name=name)
                    info.size = len(data)
                    info.mode = 0o600
                    info.mtime = 0
                    info.uid = info.gid = 0
                    info.uname = info.gname = ""
                    archive.addfile(info, io.BytesIO(data))
                info = tarfile.TarInfo(name="KDO_WORKSPACE_MANIFEST.json")
                info.size = len(manifest_bytes)
                info.mode = 0o600
                info.mtime = 0
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                archive.addfile(info, io.BytesIO(manifest_bytes))
        except (OSError, tarfile.TarError) as exc:
            raise WorkspaceBundleError("workspace_archive_creation_failed") from exc

        payload = output.getvalue()
        return WorkspaceBundle(
            archive=payload,
            sha256=hashlib.sha256(payload).hexdigest(),
            file_count=len(collected),
            total_uncompressed_bytes=total,
            manifest=manifest,
        )


@dataclass(frozen=True)
class ValidatedWorkspaceFile:
    path: str
    content: bytes
    sha256: str


@dataclass(frozen=True)
class ValidatedWorkspaceResult:
    files: tuple[ValidatedWorkspaceFile, ...]
    manifest_sha256: str
    total_uncompressed_bytes: int


class WorkspaceResultValidator:
    """Validate provider-returned archives without extracting or applying them.

    Every member must be a unique regular file with a safe relative POSIX path.
    A version-1 manifest must match every member's exact size and SHA-256.
    This returns in-memory evidence only; a separate governed patch/apply step
    must decide whether any returned content may enter the task worktree.
    """

    MANIFEST_NAME = "KDO_WORKSPACE_MANIFEST.json"

    def __init__(
        self,
        *,
        max_files: int = 2000,
        max_file_bytes: int = 2_000_000,
        max_total_bytes: int = 10_000_000,
        max_archive_bytes: int = 12_000_000,
    ) -> None:
        for name, value in (
            ("max_files", max_files),
            ("max_file_bytes", max_file_bytes),
            ("max_total_bytes", max_total_bytes),
            ("max_archive_bytes", max_archive_bytes),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise WorkspaceBundleError(f"{name}_invalid")
        if max_file_bytes > max_total_bytes:
            raise WorkspaceBundleError("per_file_limit_exceeds_total_limit")
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes
        self.max_archive_bytes = max_archive_bytes

    @staticmethod
    def _safe_member_path(name: str) -> str:
        if (not isinstance(name, str) or not name or "\\" in name or ":" in name):
            raise WorkspaceBundleError("provider_result_path_invalid")
        path = PurePosixPath(name)
        if (len(name) > 1024 or any(len(part) > 255 for part in path.parts)
                or any(ord(char) < 32 or ord(char) == 127 for char in name)
                or path.is_absolute() or str(path) != name
                or any(part in {"", ".", ".."} for part in path.parts)):
            raise WorkspaceBundleError("provider_result_path_invalid")
        if name.startswith("/") or name.endswith("/"):
            raise WorkspaceBundleError("provider_result_path_invalid")
        return path.as_posix()

    def validate(self, archive_bytes: bytes) -> ValidatedWorkspaceResult:
        if not isinstance(archive_bytes, bytes) or not archive_bytes:
            raise WorkspaceBundleError("provider_result_archive_required")
        if len(archive_bytes) > self.max_archive_bytes:
            raise WorkspaceBundleError("provider_result_archive_size_limit_exceeded")

        files: list[ValidatedWorkspaceFile] = []
        seen: set[str] = set()
        total = 0
        manifest_bytes: bytes | None = None

        try:
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
                for member in archive:
                    if len(seen) > self.max_files:
                        raise WorkspaceBundleError("provider_result_file_count_limit_exceeded")
                    path = self._safe_member_path(member.name)
                    if path in seen:
                        raise WorkspaceBundleError("provider_result_duplicate_path")
                    seen.add(path)
                    if not member.isreg() or getattr(member, "sparse", None):
                        raise WorkspaceBundleError("provider_result_non_regular_member")
                    if member.size < 0:
                        raise WorkspaceBundleError("provider_result_member_size_invalid")
                    if path == self.MANIFEST_NAME:
                        if member.size > 2_000_000:
                            raise WorkspaceBundleError("provider_result_manifest_size_limit_exceeded")
                    else:
                        if len(files) >= self.max_files:
                            raise WorkspaceBundleError("provider_result_file_count_limit_exceeded")
                        if member.size > self.max_file_bytes:
                            raise WorkspaceBundleError("provider_result_file_size_limit_exceeded")
                        if total + member.size > self.max_total_bytes:
                            raise WorkspaceBundleError("provider_result_total_size_limit_exceeded")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise WorkspaceBundleError("provider_result_member_read_failed")
                    data = stream.read(member.size + 1)
                    if len(data) != member.size:
                        raise WorkspaceBundleError("provider_result_member_size_mismatch")
                    if path == self.MANIFEST_NAME:
                        manifest_bytes = data
                    else:
                        digest = hashlib.sha256(data).hexdigest()
                        files.append(ValidatedWorkspaceFile(path, data, digest))
                        total += len(data)
        except WorkspaceBundleError:
            raise
        except (OSError, EOFError, tarfile.TarError) as exc:
            raise WorkspaceBundleError("provider_result_archive_invalid") from exc

        if manifest_bytes is None:
            raise WorkspaceBundleError("provider_result_manifest_required")
        try:
            manifest = json.loads(manifest_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise WorkspaceBundleError("provider_result_manifest_invalid") from exc
        if (not isinstance(manifest, dict) or isinstance(manifest.get("version"), bool)
                or manifest.get("version") != 1):
            raise WorkspaceBundleError("provider_result_manifest_version_unsupported")
        entries = manifest.get("files")
        if not isinstance(entries, list) or len(entries) != len(files):
            raise WorkspaceBundleError("provider_result_manifest_file_set_mismatch")

        expected: dict[str, tuple[int, str]] = {}
        for item in entries:
            if not isinstance(item, dict):
                raise WorkspaceBundleError("provider_result_manifest_entry_invalid")
            path = self._safe_member_path(item.get("path"))
            if path == self.MANIFEST_NAME or TaskWorkspacePackager._excluded(PurePosixPath(path)):
                raise WorkspaceBundleError("provider_result_path_forbidden")
            size = item.get("size")
            digest = item.get("sha256")
            if (path == self.MANIFEST_NAME or path in expected
                    or isinstance(size, bool) or not isinstance(size, int) or size < 0
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                raise WorkspaceBundleError("provider_result_manifest_entry_invalid")
            expected[path] = (size, digest)

        actual = {item.path: (len(item.content), item.sha256) for item in files}
        if expected != actual:
            raise WorkspaceBundleError("provider_result_manifest_integrity_mismatch")

        return ValidatedWorkspaceResult(
            files=tuple(files),
            manifest_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
            total_uncompressed_bytes=total,
        )
