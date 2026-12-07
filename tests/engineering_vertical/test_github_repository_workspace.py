import io
import tarfile

import pytest

from services.kdo_engineering_repository_source import (
    GitHubRepositorySource,
    GitHubRepositorySourceError,
)
from services.kdo_engineering_workspaces import validate_task_repository


def archive(entries):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for name, data, kind in entries:
            info = tarfile.TarInfo(name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.size = 0
                tar.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = "../../outside"
                info.size = 0
                tar.addfile(info)
            else:
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


class FakeGitHub:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get_repository(self, owner, repo):
        self.calls.append(("repository", owner, repo))
        return {
            "id": 123,
            "full_name": f"{owner}/{repo}",
            "archived": False,
            "disabled": False,
            "private": True,
        }

    def resolve_commit(self, owner, repo, ref):
        self.calls.append(("commit", owner, repo, ref))
        return {
            "repository": f"{owner}/{repo}",
            "requested_ref": ref,
            "commit_sha": "a" * 40,
        }

    def download_repository_archive(self, owner, repo, commit_sha, *, max_bytes):
        self.calls.append(("archive", owner, repo, commit_sha, max_bytes))
        return self.payload


def source(payload, **kwargs):
    return GitHubRepositorySource(github=FakeGitHub(payload), **kwargs)


def test_prepare_workspace_binds_repository_to_exact_upstream_commit(tmp_path):
    payload = archive([
        ("repo-abc/", b"", "dir"),
        ("repo-abc/src/", b"", "dir"),
        ("repo-abc/src/app.py", b"VALUE = 1\n", "file"),
        ("repo-abc/test_app.py", b"def test_ok(): assert True\n", "file"),
        ("repo-abc/.env", b"SECRET=not-for-workspace\n", "file"),
        ("repo-abc/.ssh/id_rsa", b"private-key", "file"),
    ])
    github = FakeGitHub(payload)
    service = GitHubRepositorySource(github=github)
    result = service.prepare_workspace(
        "https://github.com/Example/Calculator.git",
        "main",
        tmp_path / "task-a",
    )

    workspace = __import__("pathlib").Path(result.path)
    assert result.repository_full_name == "example/calculator"
    assert result.base_revision == "a" * 40
    assert result.synthetic_revision != result.base_revision
    assert result.file_count == 2
    assert (workspace / "src/app.py").read_text() == "VALUE = 1\n"
    assert not (workspace / ".env").exists()
    assert not (workspace / ".ssh").exists()
    assert (workspace / ".git").is_dir()
    assert validate_task_repository(
        workspace,
        repository_ref="https://github.com/Example/Calculator.git",
        base_ref=result.synthetic_revision,
    ) == workspace
    assert [call[0] for call in github.calls] == ["repository", "commit", "archive"]


@pytest.mark.parametrize("bad_name", [
    "/etc/passwd",
    "../outside.py",
    "repo/../../outside.py",
    "repo/src/../outside.py",
    "repo\\src\\app.py",
])
def test_archive_path_traversal_is_rejected(tmp_path, bad_name):
    payload = archive([("repo/", b"", "dir"), (bad_name, b"unsafe", "file")])
    with pytest.raises(GitHubRepositorySourceError, match="archive_member_path_invalid"):
        source(payload).extract_archive(payload, tmp_path / "task")


def test_archive_symlink_is_rejected(tmp_path):
    payload = archive([
        ("repo/", b"", "dir"),
        ("repo/src/", b"", "dir"),
        ("repo/src/link", b"", "symlink"),
    ])
    with pytest.raises(GitHubRepositorySourceError, match="non_regular_member"):
        source(payload).extract_archive(payload, tmp_path / "task")


def test_archive_rejects_multiple_top_level_directories(tmp_path):
    payload = archive([
        ("first/", b"", "dir"),
        ("first/a.py", b"a", "file"),
        ("second/", b"", "dir"),
        ("second/b.py", b"b", "file"),
    ])
    with pytest.raises(GitHubRepositorySourceError, match="multiple_roots"):
        source(payload).extract_archive(payload, tmp_path / "task")


def test_archive_file_and_total_size_limits_are_enforced(tmp_path):
    payload = archive([
        ("repo/", b"", "dir"),
        ("repo/a.py", b"123456", "file"),
    ])
    with pytest.raises(GitHubRepositorySourceError, match="file_size_limit"):
        source(payload, max_file_bytes=5, max_total_bytes=10).extract_archive(payload, tmp_path / "task")


def test_archive_member_count_limit_is_enforced(tmp_path):
    payload = archive([
        ("repo/", b"", "dir"),
        ("repo/a.py", b"a", "file"),
        ("repo/b.py", b"b", "file"),
    ])
    with pytest.raises(GitHubRepositorySourceError, match="file_count_limit"):
        source(payload, max_files=1).extract_archive(payload, tmp_path / "task")


def test_existing_workspace_destination_is_not_overwritten(tmp_path):
    destination = tmp_path / "task"
    destination.mkdir()
    payload = archive([("repo/", b"", "dir"), ("repo/a.py", b"a", "file")])
    with pytest.raises(GitHubRepositorySourceError, match="must_not_exist"):
        source(payload).extract_archive(payload, destination)


def test_repository_identity_mismatch_fails_before_archive_download(tmp_path):
    class WrongRepository(FakeGitHub):
        def get_repository(self, owner, repo):
            self.calls.append(("repository", owner, repo))
            return {"id": 42, "full_name": "another-owner/other-repo", "archived": False}

    github = WrongRepository(archive([("repo/", b"", "dir"), ("repo/a.py", b"a", "file")]))
    service = GitHubRepositorySource(github=github)
    with pytest.raises(GitHubRepositorySourceError, match="identity_or_state_invalid"):
        service.prepare_workspace("https://github.com/owner/repo", "main", tmp_path / "task")
    assert [call[0] for call in github.calls] == ["repository"]


def test_invalid_repository_hosts_are_rejected_before_github_call(tmp_path):
    github = FakeGitHub(b"unused")
    service = GitHubRepositorySource(github=github)
    with pytest.raises(GitHubRepositorySourceError, match="task_repository_ref_unsupported"):
        service.prepare_workspace("https://attacker.example/owner/repo", "main", tmp_path / "task")
    assert github.calls == []
