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


def _result_archive(members, manifest_entries=None):
    import hashlib
    import json
    import tarfile
    import io

    if manifest_entries is None:
        manifest_entries = [
            {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            for name, data in members if isinstance(data, bytes) and data != tarfile.SYMTYPE
        ]
    manifest = json.dumps({"version": 1, "files": manifest_entries}).encode()
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data == tarfile.SYMTYPE:
                info.type = tarfile.SYMTYPE
                info.linkname = "target"
                info.size = 0
                archive.addfile(info)
            else:
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        info = tarfile.TarInfo("KDO_WORKSPACE_MANIFEST.json")
        info.size = len(manifest)
        archive.addfile(info, io.BytesIO(manifest))
    return output.getvalue()


def test_result_validator_accepts_manifest_bound_regular_files():
    from services.kdo_engineering_workspace_packager import WorkspaceResultValidator

    payload = _result_archive([("src/main.py", b"print('ok')"), ("README.md", b"readme")])
    result = WorkspaceResultValidator().validate(payload)
    assert [item.path for item in result.files] == ["src/main.py", "README.md"]
    assert result.files[0].content == b"print('ok')"
    assert result.total_uncompressed_bytes == len(b"print('ok')readme")
    assert result.manifest_sha256


@pytest.mark.parametrize("name", ["../escape.txt", "/absolute.txt", "C:/drive.txt", "folder\\escape.txt"])
def test_result_validator_rejects_unsafe_paths(name):
    from services.kdo_engineering_workspace_packager import WorkspaceResultValidator

    payload = _result_archive([(name, b"bad")])
    with pytest.raises(WorkspaceBundleError, match="provider_result_path_invalid"):
        WorkspaceResultValidator().validate(payload)


def test_result_validator_rejects_symlink_members():
    import tarfile
    from services.kdo_engineering_workspace_packager import WorkspaceResultValidator

    payload = _result_archive([("link", tarfile.SYMTYPE)])
    with pytest.raises(WorkspaceBundleError, match="provider_result_non_regular_member"):
        WorkspaceResultValidator().validate(payload)


def test_result_validator_rejects_manifest_hash_mismatch():
    from services.kdo_engineering_workspace_packager import WorkspaceResultValidator

    entries = [{"path": "safe.txt", "size": 4, "sha256": "0" * 64}]
    payload = _result_archive([("safe.txt", b"data")], entries)
    with pytest.raises(WorkspaceBundleError, match="provider_result_manifest_integrity_mismatch"):
        WorkspaceResultValidator().validate(payload)


def test_result_validator_rejects_missing_manifest():
    import io
    import tarfile
    from services.kdo_engineering_workspace_packager import WorkspaceResultValidator

    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        info = tarfile.TarInfo("file.txt")
        info.size = 1
        archive.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(WorkspaceBundleError, match="provider_result_manifest_required"):
        WorkspaceResultValidator().validate(output.getvalue())


def test_result_validator_rejects_secret_paths_even_with_matching_manifest():
    from services.kdo_engineering_workspace_packager import WorkspaceResultValidator

    payload = _result_archive([(".env", b"SECRET=value")])
    with pytest.raises(WorkspaceBundleError, match="provider_result_path_forbidden"):
        WorkspaceResultValidator().validate(payload)
