import io
import json
import tarfile

import pytest

from services.kdo_engineering_workspace_packager import (
    TaskWorkspacePackager,
    WorkspaceBundleError,
)


def _workspace(tmp_path):
    root = tmp_path / "managed"
    task = root / "tenant-a" / "task-a"
    task.mkdir(parents=True)
    return root, task


def test_package_contains_only_task_files_and_manifest(tmp_path):
    root, task = _workspace(tmp_path)
    (task / "src").mkdir()
    (task / "src" / "main.py").write_text("print('safe')", encoding="utf-8")
    (task / "README.md").write_text("hello", encoding="utf-8")
    (task / ".env").write_text("SECRET=do-not-ship", encoding="utf-8")
    (task / "id_rsa").write_text("private key", encoding="utf-8")
    (task / ".git").mkdir()
    (task / ".git" / "config").write_text("git credential helper", encoding="utf-8")

    bundle = TaskWorkspacePackager(managed_root=root).package(task)
    with tarfile.open(fileobj=io.BytesIO(bundle.archive), mode="r:gz") as archive:
        names = archive.getnames()
        assert names == ["README.md", "src/main.py", "KDO_WORKSPACE_MANIFEST.json"]
        manifest = json.load(archive.extractfile("KDO_WORKSPACE_MANIFEST.json"))

    assert bundle.file_count == 2
    assert bundle.total_uncompressed_bytes == len("hello") + len("print('safe')")
    assert bundle.sha256
    assert manifest["version"] == 1
    assert [item["path"] for item in manifest["files"]] == ["README.md", "src/main.py"]


def test_rejects_workspace_outside_managed_root(tmp_path):
    root, _task = _workspace(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(WorkspaceBundleError, match="workspace_outside_managed_root"):
        TaskWorkspacePackager(managed_root=root).package(outside)


def test_rejects_managed_root_as_task_workspace(tmp_path):
    root, _task = _workspace(tmp_path)
    with pytest.raises(WorkspaceBundleError, match="task_scoped_workspace_required"):
        TaskWorkspacePackager(managed_root=root).package(root)


def test_rejects_symlinked_workspace_file(tmp_path):
    root, task = _workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (task / "linked.txt").symlink_to(outside)
    with pytest.raises(WorkspaceBundleError, match="workspace_symlink_forbidden"):
        TaskWorkspacePackager(managed_root=root).package(task)


def test_rejects_per_file_size_limit(tmp_path):
    root, task = _workspace(tmp_path)
    (task / "large.bin").write_bytes(b"x" * 11)
    packager = TaskWorkspacePackager(managed_root=root, max_file_bytes=10, max_total_bytes=20)
    with pytest.raises(WorkspaceBundleError, match="workspace_file_size_limit_exceeded"):
        packager.package(task)


def test_rejects_total_size_limit(tmp_path):
    root, task = _workspace(tmp_path)
    (task / "a.txt").write_bytes(b"123456")
    (task / "b.txt").write_bytes(b"123456")
    packager = TaskWorkspacePackager(managed_root=root, max_file_bytes=10, max_total_bytes=10)
    with pytest.raises(WorkspaceBundleError, match="workspace_total_size_limit_exceeded"):
        packager.package(task)


def test_rejects_file_count_limit(tmp_path):
    root, task = _workspace(tmp_path)
    (task / "a.txt").write_text("a", encoding="utf-8")
    (task / "b.txt").write_text("b", encoding="utf-8")
    packager = TaskWorkspacePackager(managed_root=root, max_files=1)
    with pytest.raises(WorkspaceBundleError, match="workspace_file_count_limit_exceeded"):
        packager.package(task)


def test_rejects_special_files_when_supported(tmp_path):
    import os
    if not hasattr(os, "mkfifo"):
        pytest.skip("FIFO creation unavailable on this platform")
    root, task = _workspace(tmp_path)
    os.mkfifo(task / "pipe")
    with pytest.raises(WorkspaceBundleError, match="workspace_special_file_forbidden"):
        TaskWorkspacePackager(managed_root=root).package(task)


def test_rejects_symlinked_workspace_ancestor(tmp_path):
    root, task = _workspace(tmp_path)
    alias = root / "alias"
    alias.symlink_to(task.parent, target_is_directory=True)
    with pytest.raises(WorkspaceBundleError, match="task_workspace_symlink_forbidden"):
        TaskWorkspacePackager(managed_root=root).package(alias / task.name)


def test_rejects_reserved_manifest_filename(tmp_path):
    root, task = _workspace(tmp_path)
    (task / "KDO_WORKSPACE_MANIFEST.json").write_text("user content", encoding="utf-8")
    with pytest.raises(WorkspaceBundleError, match="workspace_reserved_manifest_path"):
        TaskWorkspacePackager(managed_root=root).package(task)
