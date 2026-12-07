import hashlib
import json
import shlex
import subprocess
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.kdo_engineering_daytona_test_provider import (
    DaytonaRemoteTestProvider,
    DaytonaRemoteTestProviderError,
)
from services.kdo_engineering_test_execution_provider import EngineeringTestRequest
from services.kdo_engineering_workspace_packager import TaskWorkspacePackager


class _NotFound(Exception):
    status_code = 404


class _FakeFileSystem:
    def __init__(self):
        self.uploaded = None
        self.uploads = []

    def upload_file_stream(self, source, remote_path, *, timeout, cancel_event):
        assert isinstance(source, bytes)
        assert timeout > 0
        assert not cancel_event.is_set()
        self.uploads.append((source, remote_path))
        if remote_path.endswith(".kdo-worker-workspace.tar.gz"):
            self.uploaded = (source, remote_path)


class _FakeProcess:
    def __init__(self, sandbox, *, test_exit_code=0, cancel_on_test=False, slow_test=False):
        self.sandbox = sandbox
        self.test_exit_code = test_exit_code
        self.cancel_on_test = cancel_on_test
        self.slow_test = slow_test
        self.commands = []

    def exec(self, command, *, cwd, env, timeout):
        self.commands.append((command, cwd, env, timeout))
        assert timeout > 0
        if "KDO_WORKSPACE_ARCHIVE_VERIFIED" in command:
            return SimpleNamespace(exit_code=0, result="KDO_WORKSPACE_ARCHIVE_VERIFIED 1")
        if "KDO_DAYTONA_TEST_RUNNER_V1" in command:
            if self.cancel_on_test:
                self.sandbox.cancel_event.set()
            payload = {
                "marker": "KDO_DAYTONA_TEST_RUNNER_V1",
                "status": "timed_out" if self.slow_test else "completed",
                "exit_code": None if self.slow_test else self.test_exit_code,
                "stdout": "synthetic bounded pytest output",
                "stderr": "",
            }
            return SimpleNamespace(exit_code=0, result=json.dumps(payload))
        raise AssertionError("provider dispatched a non-allowlisted command")


class _FakeSandbox:
    def __init__(
        self,
        *,
        public=False,
        network_block_all=True,
        cpu=1,
        memory=2,
        disk=5,
        test_exit_code=0,
        cancel_on_test=False,
        slow_test=False,
        cancellation_event=None,
    ):
        self.id = "sandbox-synthetic-1"
        self.state = "started"
        self.public = public
        self.network_block_all = network_block_all
        self.network_allow_list = None
        self.domain_allow_list = None
        self.refresh_calls = 0
        self.cpu = cpu
        self.memory = memory
        self.disk = disk
        self.fs = _FakeFileSystem()
        self.cancel_event = cancellation_event or threading.Event()
        self.stop_event = threading.Event()
        self.process = _FakeProcess(
            self,
            test_exit_code=test_exit_code,
            cancel_on_test=cancel_on_test,
            slow_test=slow_test,
        )
        self.stop_calls = 0
        self.stop_force_values = []

    def get_work_dir(self):
        return "/home/daytona"

    def refresh_data(self):
        self.refresh_calls += 1

    def stop(self, *, timeout, force=False):
        self.stop_calls += 1
        self.stop_force_values.append(force)
        self.state = "stopped"
        self.stop_event.set()


class _FakeDaytonaV0:
    def __init__(self, owner):
        self.owner = owner

    def create(self, params, *, timeout):
        self.owner.created_with = (params, timeout)
        return self.owner.sandbox

    def delete(self, sandbox, *, timeout):
        self.owner.delete_calls += 1
        self.owner.deleted = True
        sandbox.state = "destroyed"

    def get(self, sandbox_id):
        self.owner.get_calls += 1
        if self.owner.get_after_delete == "not_found" and self.owner.deleted:
            raise _NotFound("sandbox was deleted")
        if self.owner.get_after_delete == "none" and self.owner.deleted:
            return None
        return self.owner.sandbox

    def list(self, request_timeout=None):
        self.owner.list_calls += 1
        self.owner.list_timeout = request_timeout
        return []


class _FakeDaytona:
    def __init__(self, sandbox, *, get_after_delete="not_found"):
        self.sandbox = sandbox
        self.get_after_delete = get_after_delete
        self.created_with = None
        self.deleted = False
        self.stop_calls = 0
        self.delete_calls = 0
        self.get_calls = 0
        self.list_calls = 0
        self.list_timeout = None
        self.v0 = _FakeDaytonaV0(self)


def _request(tmp_path, *, timeout_seconds=30, profile="pytest", cancel_event=None, archive=None):
    root = tmp_path / "managed"
    task = root / "tenant-a" / "task-a"
    task.mkdir(parents=True)
    (task / "test_sample.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    if archive is None:
        bundle = TaskWorkspacePackager(managed_root=root).package(task)
        archive = bundle.archive
    return EngineeringTestRequest(
        workspace_archive=archive,
        workspace_sha256=hashlib.sha256(archive).hexdigest(),
        test_profile=profile,
        timeout_seconds=timeout_seconds,
        cancellation_event=cancel_event or threading.Event(),
    )


def _provider(client, *, create_params=None):
    params = create_params or SimpleNamespace(
        public=False,
        network_block_all=True,
        network_allow_list=None,
        domain_allow_list=None,
        ephemeral=True,
        resources=SimpleNamespace(cpu=1, memory=2, disk=5),
    )
    return DaytonaRemoteTestProvider(
        api_key="synthetic-placeholder",
        image_name="registry.example/kdo-worker@sha256:" + "a" * 64,
        expected_sdk_version="2.8.0",
        client_factory=lambda: client,
        create_params_factory=lambda: params,
    )


def test_sdk_v2_uses_v0_types_and_passes_target_to_create_params(monkeypatch):
    captured = {}

    class _Config:
        def __init__(self, **kwargs):
            captured["config"] = kwargs

    class _Resources:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _CreateParams:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    class _Client:
        def __init__(self, config):
            captured["client_config"] = config
            self.v0 = SimpleNamespace()

    root_module = types.ModuleType("daytona")
    root_module.__path__ = []
    root_module.Daytona = _Client
    root_module.DaytonaConfig = _Config
    v0_module = types.ModuleType("daytona.v0")
    v0_module.CreateSandboxFromImageParams = _CreateParams
    v0_module.Resources = _Resources
    monkeypatch.setitem(sys.modules, "daytona", root_module)
    monkeypatch.setitem(sys.modules, "daytona.v0", v0_module)
    monkeypatch.setattr("importlib.metadata.version", lambda name: "2.8.0")

    provider = DaytonaRemoteTestProvider(
        api_key="synthetic-placeholder",
        image_name="registry.example/kdo-worker@sha256:" + "a" * 64,
        expected_sdk_version="2.8.0",
        target="us",
    )
    provider.validate_runtime_dependency()
    provider._client()
    params = provider._create_params()

    assert captured["config"] == {"api_key": "synthetic-placeholder"}
    assert params.target == "us"
    assert params.resources.cpu == 1
    assert params.resources.memory == 2
    assert params.resources.disk == 5
    assert not hasattr(params, "api_url")


def test_daytona_patch_provider_verifies_remote_apply_then_mirrors_into_git_worktree(tmp_path, monkeypatch):
    root = tmp_path / "managed"
    task = root / "tenant-a" / "task-a"
    task.mkdir(parents=True)
    target = task / "sample.py"
    target.write_text("VALUE = 1\\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=task, check=True)
    subprocess.run(["git", "config", "user.name", "KDO Test"], cwd=task, check=True)
    subprocess.run(["git", "config", "user.email", "kdo-test@example.invalid"], cwd=task, check=True)
    subprocess.run(["git", "add", "sample.py"], cwd=task, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=task, check=True)

    target.write_text("VALUE = 2\\n", encoding="utf-8")
    patch = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--", "sample.py"],
        cwd=task, capture_output=True, text=True, check=True,
    ).stdout
    target.write_text("VALUE = 1\\n", encoding="utf-8")

    sandbox = _FakeSandbox()
    client = _FakeDaytona(sandbox)
    provider = _provider(client)
    remote_commands = []

    def execute_controlled(**kwargs):
        remote_commands.append(kwargs["command"])
        return "completed", SimpleNamespace(exit_code=0, result="verified")

    monkeypatch.setattr(provider, "_execute_controlled", execute_controlled)
    result = provider.apply_patch(str(task), patch)

    assert result["status"] == "passed"
    assert result["remote_status"] == "passed"
    assert result["container_cleanup"] == "confirmed"
    assert result["workspace_mirror"] == "confirmed"
    assert result["authoritative"] is True
    assert target.read_text(encoding="utf-8") == "VALUE = 2\\n"
    assert len(sandbox.fs.uploads) == 2
    assert sandbox.fs.uploads[0][1].endswith(".kdo-worker-workspace.tar.gz")
    assert sandbox.fs.uploads[1][1].endswith(".kdo-worker.patch")
    assert any("KDO_WORKSPACE_ARCHIVE_VERIFIED" in command for command in remote_commands)
    assert any("git apply --check" in command and "git apply --whitespace=error" in command for command in remote_commands)
    assert client.delete_calls == 1
    assert client.get_calls == 1


def test_daytona_patch_provider_does_not_mirror_when_cleanup_is_unconfirmed(tmp_path, monkeypatch):
    root = tmp_path / "managed"
    task = root / "tenant-a" / "task-a"
    task.mkdir(parents=True)
    target = task / "sample.py"
    target.write_text("VALUE = 1\\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=task, check=True)
    subprocess.run(["git", "config", "user.name", "KDO Test"], cwd=task, check=True)
    subprocess.run(["git", "config", "user.email", "kdo-test@example.invalid"], cwd=task, check=True)
    subprocess.run(["git", "add", "sample.py"], cwd=task, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=task, check=True)
    target.write_text("VALUE = 2\\n", encoding="utf-8")
    patch = subprocess.run(["git", "diff", "--no-ext-diff", "--", "sample.py"], cwd=task, capture_output=True, text=True, check=True).stdout
    target.write_text("VALUE = 1\\n", encoding="utf-8")

    sandbox = _FakeSandbox()
    client = _FakeDaytona(sandbox, get_after_delete="still_exists")
    provider = _provider(client)
    monkeypatch.setattr(provider, "_execute_controlled", lambda **kwargs: ("completed", SimpleNamespace(exit_code=0, result="verified")))

    result = provider.apply_patch(str(task), patch)

    assert result["status"] == "outcome_unknown"
    assert result["container_cleanup"] == "unconfirmed"
    assert target.read_text(encoding="utf-8") == "VALUE = 1\\n"


def test_provider_uploads_task_archive_runs_only_allowlisted_profile_and_verifies_cleanup(tmp_path):
    sandbox = _FakeSandbox()
    client = _FakeDaytona(sandbox)
    provider = _provider(client)
    request = _request(tmp_path)

    result = provider.run_tests(request)

    assert result["status"] == "passed"
    assert result["exit_code"] == 0
    assert result["workspace_sha256"] == request.workspace_sha256
    assert result["execution_id"] == sandbox.id
    assert result["cleanup_confirmed"] is True
    assert result["authoritative"] is False
    assert sandbox.refresh_calls == 1
    assert sandbox.fs.uploaded[0] == request.workspace_archive
    assert "KDO_DAYTONA_TEST_RUNNER_V1" in sandbox.process.commands[1][0]
    assert '"pytest"' in sandbox.process.commands[1][0]
    assert "synthetic-placeholder" not in str(sandbox.process.commands)
    params, create_timeout = client.created_with
    assert params.network_block_all is True
    assert params.public is False
    assert params.resources.cpu == 1
    assert params.resources.memory == 2
    assert params.resources.disk == 5
    assert create_timeout == 180
    assert client.delete_calls == 1
    assert client.get_calls == 1


def test_provider_fails_closed_when_sandbox_policy_is_not_confirmed(tmp_path):
    sandbox = _FakeSandbox(network_block_all=False)
    client = _FakeDaytona(sandbox)
    result = _provider(client).run_tests(_request(tmp_path))

    assert result["status"] == "unknown"
    assert result["cleanup_confirmed"] is True
    assert sandbox.fs.uploaded is None
    assert sandbox.process.commands == []
    assert client.delete_calls == 1


def test_provider_preserves_failed_test_exit_and_still_cleans_up(tmp_path):
    sandbox = _FakeSandbox(test_exit_code=2)
    client = _FakeDaytona(sandbox)
    result = _provider(client).run_tests(_request(tmp_path))

    assert result["status"] == "failed"
    assert result["exit_code"] == 2
    assert result["cleanup_confirmed"] is True
    assert client.deleted is True


def test_provider_preserves_cancellation_and_cleans_up(tmp_path):
    cancellation_event = threading.Event()
    sandbox = _FakeSandbox(cancel_on_test=True, cancellation_event=cancellation_event)
    client = _FakeDaytona(sandbox)
    result = _provider(client).run_tests(_request(tmp_path, cancel_event=cancellation_event))

    assert result["status"] == "cancelled"
    assert result["exit_code"] is None
    assert result["cleanup_confirmed"] is True
    assert sandbox.stop_calls == 1
    assert sandbox.stop_force_values == [True]
    assert client.delete_calls == 1


def test_provider_enforces_deadline_by_stopping_remote_sandbox(tmp_path):
    sandbox = _FakeSandbox(slow_test=True)
    client = _FakeDaytona(sandbox)
    result = _provider(client).run_tests(_request(tmp_path, timeout_seconds=1))

    assert result["status"] == "timed_out"
    assert result["exit_code"] is None
    assert result["cleanup_confirmed"] is True
    assert sandbox.stop_calls == 1
    assert sandbox.stop_force_values == [True]
    assert client.delete_calls == 1


def test_provider_never_reports_success_when_deletion_cannot_be_confirmed(tmp_path):
    sandbox = _FakeSandbox()
    client = _FakeDaytona(sandbox, get_after_delete="still_exists")
    result = _provider(client).run_tests(_request(tmp_path))

    assert result["status"] == "unknown"
    assert result["exit_code"] == 0
    assert result["cleanup_confirmed"] is False


def test_invalid_archive_is_rejected_before_sandbox_allocation(tmp_path):
    sandbox = _FakeSandbox()
    client = _FakeDaytona(sandbox)
    request = _request(tmp_path, archive=b"not a gzip tar archive")

    result = _provider(client).run_tests(request)

    assert result["status"] == "unknown"
    assert result["cleanup_confirmed"] is True
    assert client.created_with is None
    assert client.delete_calls == 0


def test_provider_constructor_requires_digest_pinned_runtime_image():
    with pytest.raises(DaytonaRemoteTestProviderError, match="digest_required"):
        DaytonaRemoteTestProvider(
            api_key="synthetic-placeholder",
            image_name="python:3.12",
            expected_sdk_version="2.8.0",
            client_factory=lambda: object(),
        )


def test_provider_requires_exact_expected_sdk_version(monkeypatch):
    sandbox = _FakeSandbox()
    client = _FakeDaytona(sandbox)
    provider = DaytonaRemoteTestProvider(
        api_key="synthetic-placeholder",
        image_name="registry.example/kdo-worker@sha256:" + "a" * 64,
        expected_sdk_version="0.190.0",
    )
    monkeypatch.setattr(
        "services.kdo_engineering_daytona_test_provider.importlib.metadata.version",
        lambda _name: "2.1.1",
    )
    with pytest.raises(DaytonaRemoteTestProviderError, match="sdk_version_mismatch"):
        provider._client()
    assert client.created_with is None


def test_remote_extractor_script_runs_and_restores_manifest_verified_workspace(tmp_path):
    sandbox_home = tmp_path / "sandbox-home"
    sandbox_home.mkdir()
    request = _request(tmp_path / "workspace-source")
    provider = _provider(_FakeDaytona(_FakeSandbox()))

    command, archive_path, workspace_path = provider._extractor_command(str(sandbox_home))
    archive_file = Path(archive_path)
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_bytes(request.workspace_archive)

    argv = shlex.split(command)
    assert argv[:2] == ["python", "-c"]
    result = subprocess.run(
        [sys.executable, "-c", argv[2]],
        cwd=sandbox_home,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    restored_file = sandbox_home / "kdo-workspace" / "test_sample.py"
    assert restored_file.is_file()
    assert "KDO_WORKSPACE_ARCHIVE_VERIFIED" in result.stdout


def test_remote_extractor_rejects_credential_paths_before_writing_workspace(tmp_path):
    import io
    import json
    import tarfile

    sandbox_home = tmp_path / "sandbox-home"
    sandbox_home.mkdir()
    provider = _provider(_FakeDaytona(_FakeSandbox()))
    script_command, archive_path, _workspace_path = provider._extractor_command(str(sandbox_home))

    secret = b"DO_NOT_UPLOAD=secret"
    manifest = {
        "version": 1,
        "files": [{
            "path": ".env",
            "size": len(secret),
            "sha256": hashlib.sha256(secret).hexdigest(),
        }],
    }
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        secret_info = tarfile.TarInfo(".env")
        secret_info.size = len(secret)
        archive.addfile(secret_info, io.BytesIO(secret))
        manifest_bytes = json.dumps(manifest).encode("utf-8")
        manifest_info = tarfile.TarInfo("KDO_WORKSPACE_MANIFEST.json")
        manifest_info.size = len(manifest_bytes)
        archive.addfile(manifest_info, io.BytesIO(manifest_bytes))

    archive_file = Path(archive_path)
    archive_file.parent.mkdir(parents=True, exist_ok=True)
    archive_file.write_bytes(buffer.getvalue())
    argv = shlex.split(script_command)
    result = subprocess.run(
        [sys.executable, "-c", argv[2]],
        cwd=sandbox_home,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    assert result.returncode != 0
    assert "workspace_archive_credential_path_forbidden" in result.stderr
    assert not (sandbox_home / "kdo-workspace").exists()


def test_sdk_reads_without_timeout_parameters_are_bounded():
    sandbox = _FakeSandbox()
    provider = _provider(_FakeDaytona(sandbox))
    release = threading.Event()

    with pytest.raises(DaytonaRemoteTestProviderError, match="synthetic-read_timed_out"):
        provider._call_bounded("synthetic-read", release.wait, 1)

    release.set()


def test_remote_test_wrapper_caps_stdout_and_stderr(monkeypatch):
    import services.kdo_engineering_daytona_test_provider as provider_module

    monkeypatch.setitem(
        provider_module._ALLOWED_TEST_COMMANDS,
        "pytest",
        [sys.executable, "-c", "import sys; print('x' * 100000); print('y' * 100000, file=sys.stderr)"],
    )
    provider = _provider(_FakeDaytona(_FakeSandbox()))
    provider._output_limit = 512
    command = provider._test_runner_command("pytest", 5)
    argv = shlex.split(command)
    result = subprocess.run(
        [sys.executable, "-c", argv[2]],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "completed"
    assert len(payload["stdout"]) <= 512
    assert len(payload["stderr"]) <= 512


def test_remote_test_wrapper_kills_timed_out_process_group(monkeypatch):
    import services.kdo_engineering_daytona_test_provider as provider_module

    monkeypatch.setitem(
        provider_module._ALLOWED_TEST_COMMANDS,
        "pytest",
        [sys.executable, "-c", "import time; time.sleep(10)"],
    )
    provider = _provider(_FakeDaytona(_FakeSandbox()))
    command = provider._test_runner_command("pytest", 1)
    argv = shlex.split(command)
    result = subprocess.run(
        [sys.executable, "-c", argv[2]],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )

    assert result.returncode == 0
    payload = json.loads(result.stdout)
    assert payload["status"] == "timed_out"
    assert payload["exit_code"] is None

def test_daytona_readiness_probe_calls_inventory_api_without_creating_a_sandbox():
    client = _FakeDaytona(_FakeSandbox())
    provider = _provider(client)

    result = provider.probe_connection()

    assert result == {
        "provider": "daytona",
        "status": "ready",
        "sdk_version": "2.8.0",
        "inventory_api": "responding",
        "sandbox_created": False,
    }
    assert client.list_calls == 1
    assert client.list_timeout == 8.0
    assert client.created_with is None
    assert client.delete_calls == 0

