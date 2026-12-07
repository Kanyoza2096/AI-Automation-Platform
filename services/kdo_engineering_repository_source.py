"""Trusted GitHub source acquisition and safe task-workspace hydration.

GitHub credentials stay in the application host. The archive is downloaded from
GitHub's codeload host without forwarding the bearer token, then extracted into
a caller-provided disposable directory. Repository contents are untrusted data.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path, PurePosixPath
import subprocess
import tarfile
import io
from typing import Any

from services.kdo_engineering_workspaces import (
    EngineeringWorkspaceError,
    canonical_github_repository_ref,
)


class GitHubRepositorySourceError(RuntimeError):
    """A repository could not be resolved or safely hydrated."""


@dataclass(frozen=True)
class GitHubSourceWorkspace:
    repository_ref: str
    repository_full_name: str
    repository_id: int
    base_revision: str
    synthetic_revision: str
    path: str
    file_count: int
    total_bytes: int


_EXCLUDED_DIRS = frozenset({
    ".git", ".hg", ".svn", ".venv", "venv", "node_modules",
    "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    ".aws", ".ssh", ".kube", ".docker", ".azure", ".gcloud", ".terraform",
    ".pulumi", ".vault", ".secrets",
})
_EXCLUDED_NAMES = frozenset({
    ".env", ".envrc", ".netrc", ".npmrc", ".pypirc", ".git-credentials",
    ".dockercfg", "credentials", "credentials.json", "secrets.json",
    "service-account.json", "azureauth.json", "gcloud.json",
    "terraform.tfstate", "terraform.tfstate.backup", "id_rsa", "id_ed25519",
})
_EXCLUDED_SUFFIXES = (
    ".pem", ".key", ".p12", ".pfx", ".keystore", ".tfstate", ".tfstate.backup",
)


class GitHubRepositorySource:
    """Create a read-only-sourced synthetic Git checkout for one engineering task.

    The Git commit created locally is only a working baseline. The authoritative
    upstream base revision is always the immutable SHA returned by GitHub and is
    stored separately in the result.
    """

    def __init__(
        self,
        *,
        github: Any,
        max_archive_bytes: int = 15_000_000,
        max_files: int = 2000,
        max_file_bytes: int = 2_000_000,
        max_total_bytes: int = 10_000_000,
    ) -> None:
        for name, value, maximum in (
            ("max_archive_bytes", max_archive_bytes, 50_000_000),
            ("max_files", max_files, 100_000),
            ("max_file_bytes", max_file_bytes, 10_000_000),
            ("max_total_bytes", max_total_bytes, 50_000_000),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= maximum:
                raise GitHubRepositorySourceError(f"{name}_invalid")
        if max_file_bytes > max_total_bytes:
            raise GitHubRepositorySourceError("file_limit_exceeds_total_limit")
        if not all(callable(getattr(github, name, None)) for name in (
            "get_repository", "resolve_commit", "download_repository_archive",
        )):
            raise GitHubRepositorySourceError("github_repository_read_adapter_required")
        self.github = github
        self.max_archive_bytes = max_archive_bytes
        self.max_files = max_files
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes

    @staticmethod
    def _excluded(relative: PurePosixPath) -> bool:
        parts = tuple(part.lower() for part in relative.parts)
        name = parts[-1]
        return (
            any(part in _EXCLUDED_DIRS for part in parts)
            or name in _EXCLUDED_NAMES
            or name.startswith(".env.")
            or name.endswith(_EXCLUDED_SUFFIXES)
        )

    @staticmethod
    def _relative_member(name: str, root_name: str) -> str | None:
        if (
            not isinstance(name, str)
            or not name
            or "\\" in name
            or ":" in name
            or "\x00" in name
            or name.startswith("/")
            or any(ord(char) < 32 or ord(char) == 127 for char in name)
        ):
            raise GitHubRepositorySourceError("archive_member_path_invalid")
        normalized = name.rstrip("/")
        path = PurePosixPath(normalized)
        if (
            path.is_absolute()
            or str(path) != normalized
            or not path.parts
            or path.parts[0] != root_name
            or any(part in {"", ".", ".."} or len(part) > 255 for part in path.parts)
        ):
            raise GitHubRepositorySourceError("archive_member_path_invalid")
        if len(path.parts) == 1:
            return None
        return PurePosixPath(*path.parts[1:]).as_posix()

    def extract_archive(self, archive_bytes: bytes, destination: str | os.PathLike[str]) -> dict[str, Any]:
        """Extract a GitHub tar.gz without following links or trusting archive paths."""
        if not isinstance(archive_bytes, bytes) or not archive_bytes:
            raise GitHubRepositorySourceError("repository_archive_required")
        if len(archive_bytes) > self.max_archive_bytes:
            raise GitHubRepositorySourceError("repository_archive_size_limit_exceeded")
        target = Path(destination).expanduser()
        if target.exists() or target.is_symlink():
            raise GitHubRepositorySourceError("workspace_destination_must_not_exist")
        parent = target.parent.resolve()
        target = parent / target.name
        try:
            target.relative_to(parent)
        except ValueError as exc:
            raise GitHubRepositorySourceError("workspace_destination_invalid") from exc

        root_name: str | None = None
        seen: set[str] = set()
        collected: list[tuple[str, bytes]] = []
        total = 0
        try:
            with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
                members = archive.getmembers()
                if not members or len(members) > self.max_files * 2 + 100:
                    raise GitHubRepositorySourceError("archive_member_count_invalid")
                for member in members:
                    raw_name = member.name
                    if (
                        not isinstance(raw_name, str)
                        or raw_name.startswith("/")
                        or "\\" in raw_name
                        or ":" in raw_name
                        or "\x00" in raw_name
                    ):
                        raise GitHubRepositorySourceError("archive_member_path_invalid")
                    stripped = raw_name.rstrip("/")
                    raw_parts = stripped.split("/")
                    if (
                        not raw_parts
                        or raw_parts[0] in {"", ".", ".."}
                        or any(part in {"", ".", ".."} or len(part) > 255 for part in raw_parts)
                    ):
                        raise GitHubRepositorySourceError("archive_member_path_invalid")
                    if root_name is None:
                        root_name = raw_parts[0]
                    if raw_parts[0] != root_name:
                        raise GitHubRepositorySourceError("archive_multiple_roots_rejected")
                    relative = self._relative_member(raw_name, root_name)
                    if relative is None:
                        if not member.isdir():
                            raise GitHubRepositorySourceError("archive_root_not_directory")
                        continue
                    rel_path = PurePosixPath(relative)
                    if self._excluded(rel_path):
                        continue
                    if relative in seen:
                        raise GitHubRepositorySourceError("archive_duplicate_path_rejected")
                    seen.add(relative)
                    if member.isdir():
                        continue
                    if not member.isfile() or member.issym() or member.islnk():
                        raise GitHubRepositorySourceError("archive_non_regular_member_rejected")
                    if len(collected) >= self.max_files:
                        raise GitHubRepositorySourceError("archive_file_count_limit_exceeded")
                    if member.size < 0 or member.size > self.max_file_bytes:
                        raise GitHubRepositorySourceError("archive_file_size_limit_exceeded")
                    if total + member.size > self.max_total_bytes:
                        raise GitHubRepositorySourceError("archive_total_size_limit_exceeded")
                    stream = archive.extractfile(member)
                    if stream is None:
                        raise GitHubRepositorySourceError("archive_member_unreadable")
                    content = stream.read(member.size + 1)
                    if len(content) != member.size:
                        raise GitHubRepositorySourceError("archive_member_size_mismatch")
                    total += len(content)
                    collected.append((relative, content))
        except GitHubRepositorySourceError:
            raise
        except (tarfile.TarError, OSError, EOFError, ValueError) as exc:
            raise GitHubRepositorySourceError("repository_archive_invalid") from exc

        if root_name is None or not collected:
            raise GitHubRepositorySourceError("repository_archive_has_no_eligible_files")

        try:
            target.mkdir(mode=0o700, parents=False, exist_ok=False)
            root = target.resolve()
            for relative, content in collected:
                destination_file = root.joinpath(*PurePosixPath(relative).parts)
                destination_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                real_parent = destination_file.parent.resolve()
                if os.path.commonpath((str(root), str(real_parent))) != str(root):
                    raise GitHubRepositorySourceError("archive_extraction_escape")
                descriptor = os.open(
                    destination_file,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                )
                with os.fdopen(descriptor, "wb") as output:
                    output.write(content)
        except GitHubRepositorySourceError:
            raise
        except OSError as exc:
            raise GitHubRepositorySourceError("repository_archive_extraction_failed") from exc

        return {
            "path": str(target),
            "file_count": len(collected),
            "total_bytes": total,
            "archive_root": root_name,
        }

    @staticmethod
    def _initialize_local_baseline(path: Path) -> str:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(path),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_PAGER": "cat",
            "LC_ALL": "C",
        }

        def run(args: list[str]) -> str:
            try:
                result = subprocess.run(
                    ["git", *args],
                    cwd=str(path),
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
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise GitHubRepositorySourceError("local_git_baseline_failed") from exc
            if result.returncode != 0:
                raise GitHubRepositorySourceError("local_git_baseline_failed")
            return result.stdout.strip()

        run(["init", "--quiet"])
        run(["config", "user.name", "KDO Engineering"])
        run(["config", "user.email", "kdo-engineering@invalid"])
        run(["add", "--all"])
        run(["commit", "--quiet", "-m", "KDO source snapshot baseline"])
        revision = run(["rev-parse", "--verify", "HEAD"])
        if not len(revision) == 40 or any(char not in "0123456789abcdef" for char in revision):
            raise GitHubRepositorySourceError("local_git_baseline_revision_invalid")
        return revision

    def prepare_workspace(
        self,
        repository_ref: str,
        base_ref: str,
        destination: str | os.PathLike[str],
    ) -> GitHubSourceWorkspace:
        """Resolve an authorized GitHub repo/ref and hydrate a disposable checkout."""
        try:
            canonical = canonical_github_repository_ref(repository_ref)
        except EngineeringWorkspaceError as exc:
            raise GitHubRepositorySourceError("task_repository_ref_unsupported") from exc
        _, owner, repository = canonical.split("/", 2)
        try:
            metadata = self.github.get_repository(owner, repository)
            if not isinstance(metadata, dict):
                raise GitHubRepositorySourceError("github_repository_metadata_invalid")
            full_name = metadata.get("full_name")
            repository_id = metadata.get("id")
            if (
                not isinstance(full_name, str)
                or full_name.lower() != f"{owner}/{repository}".lower()
                or isinstance(repository_id, bool)
                or not isinstance(repository_id, int)
                or repository_id <= 0
                or metadata.get("disabled") is True
                or metadata.get("archived") is True
            ):
                raise GitHubRepositorySourceError("github_repository_identity_or_state_invalid")
            resolved = self.github.resolve_commit(owner, repository, base_ref)
            if not isinstance(resolved, dict) or resolved.get("repository", "").lower() != full_name.lower():
                raise GitHubRepositorySourceError("github_commit_repository_mismatch")
            commit_sha = resolved.get("commit_sha")
            if not isinstance(commit_sha, str) or len(commit_sha) not in {40, 64} or any(
                char not in "0123456789abcdef" for char in commit_sha
            ):
                raise GitHubRepositorySourceError("github_commit_sha_invalid")
            archive_bytes = self.github.download_repository_archive(
                owner, repository, commit_sha, max_bytes=self.max_archive_bytes,
            )
            extracted = self.extract_archive(archive_bytes, destination)
            local_root = Path(extracted["path"])
            local_revision = self._initialize_local_baseline(local_root)
            remote_url = f"https://github.com/{owner}/{repository}.git"
            remote = subprocess.run(
                ["git", "remote", "add", "origin", remote_url],
                cwd=str(local_root),
                env={
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": str(local_root),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_TERMINAL_PROMPT": "0",
                    "GIT_PAGER": "cat",
                    "LC_ALL": "C",
                },
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                errors="replace",
                timeout=15,
                shell=False,
                check=False,
            )
            if remote.returncode != 0:
                raise GitHubRepositorySourceError("local_git_origin_binding_failed")
        except GitHubRepositorySourceError:
            raise
        except Exception as exc:
            raise GitHubRepositorySourceError("github_repository_source_unavailable") from exc
        return GitHubSourceWorkspace(
            repository_ref=canonical,
            repository_full_name=full_name,
            repository_id=repository_id,
            base_revision=commit_sha,
            synthetic_revision=local_revision,
            path=extracted["path"],
            file_count=extracted["file_count"],
            total_bytes=extracted["total_bytes"],
        )
