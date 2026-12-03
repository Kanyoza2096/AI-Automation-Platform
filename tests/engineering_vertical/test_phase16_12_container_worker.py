from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import os
import pytest
from services.kdo_engineering_phase16_12_container_worker import (
    ContainerWorkerError, DockerWorkspaceRunner, make_docker_workspace_test_runner,
    docker_cli_environment,
)

def test_container_command_has_isolation_and_resource_controls(tmp_path):
    root = tmp_path / "workspaces"; root.mkdir(); task = root / "task-1"; task.mkdir()
    seen = {}
    def fake(cmd, **kwargs):
        seen["cmd"] = cmd; seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")
    runner = DockerWorkspaceRunner(workspace_root=root, image="python:3.12-slim@sha256:" + "a" * 64, process_runner=fake)
    result = runner.run_tests(task)
    cmd = seen["cmd"]
    assert result["status"] == "passed" and result["authoritative"] is True
    assert "--network" in cmd and cmd[cmd.index("--network") + 1] == "none"
    assert "--read-only" in cmd and "--cap-drop" in cmd and "ALL" in cmd
    assert "--pids-limit" in cmd and "--memory" in cmd and "--cpus" in cmd
    assert cmd[cmd.index("--memory-swap") + 1] == cmd[cmd.index("--memory") + 1]
    assert cmd[cmd.index("--log-driver") + 1] == "local"
    assert cmd[cmd.index("--log-opt") + 1] == "max-size=10m"
    assert cmd[cmd.index("--ulimit") + 1] == "nofile=1024:1024"
    assert "--init" in cmd and "--ipc" in cmd and "--shm-size" in cmd
    assert "nodev" in cmd[cmd.index("--tmpfs") + 1]
    assert seen["kwargs"]["shell"] is False
    assert seen["kwargs"]["env"].keys() == {"PATH", "CI"}
    assert "--mount" in cmd and str(task.resolve()) in cmd[cmd.index("--mount") + 1]

def test_workspace_escape_and_root_mount_are_rejected(tmp_path):
    root = tmp_path / "workspaces"; root.mkdir(); task = root / "task"; task.mkdir()
    runner = DockerWorkspaceRunner(workspace_root=root, image="python:3.12-slim@sha256:" + "a" * 64, process_runner=lambda *a, **k: None)
    with pytest.raises(ContainerWorkerError, match="workspace_outside_managed_root"):
        runner.run_tests(tmp_path)
    with pytest.raises(ContainerWorkerError, match="workspace_must_be_task_scoped_child"):
        runner.run_tests(root)

def test_unknown_test_profile_is_rejected(tmp_path):
    root = tmp_path / "workspaces"; root.mkdir(); task = root / "task"; task.mkdir()
    runner = DockerWorkspaceRunner(workspace_root=root, image="python:3.12-slim@sha256:" + "a" * 64, process_runner=lambda *a, **k: None)
    with pytest.raises(ContainerWorkerError, match="test_profile_not_allowlisted"):
        runner.run_tests(task, "bash")

def test_quality_loop_adapter_preserves_iteration_and_evidence(tmp_path):
    root = tmp_path / "workspaces"; root.mkdir(); task = root / "task"; task.mkdir()
    runner = DockerWorkspaceRunner(workspace_root=root, image="python:3.12-slim@sha256:" + "a" * 64, process_runner=lambda *a, **k: SimpleNamespace(returncode=0, stdout="tests passed", stderr=""))
    callback = make_docker_workspace_test_runner(runner, str(task))
    result = callback(2)
    assert result["iteration"] == 2 and result["exit_code"] == 0 and result["sandbox"].startswith("docker_")


def test_timeout_removes_daemon_container_after_docker_cli_deadline(tmp_path):
    root = tmp_path / "workspaces"; root.mkdir()
    task = root / "task-timeout"; task.mkdir()
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(cmd, timeout=1, output="partial", stderr="deadline")
        return SimpleNamespace(returncode=0, stdout="removed", stderr="")

    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="python:3.12-slim@sha256:" + "a" * 64,
        timeout_seconds=1,
        process_runner=fake,
    )
    result = runner.run_tests(task)
    assert result["status"] == "timed_out"
    assert result["container_cleanup"] == "confirmed"
    assert "--name" in calls[0]
    container_name = calls[0][calls[0].index("--name") + 1]
    assert calls[1] == ["docker", "rm", "--force", container_name]


def test_timeout_fails_closed_when_daemon_container_cleanup_fails(tmp_path):
    root = tmp_path / "workspaces"; root.mkdir()
    task = root / "task-timeout"; task.mkdir()

    def fake(cmd, **kwargs):
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, timeout=1)
        return SimpleNamespace(returncode=1, stdout="", stderr="daemon unavailable")

    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="python:3.12-slim@sha256:" + "a" * 64,
        timeout_seconds=1,
        process_runner=fake,
    )
    with pytest.raises(ContainerWorkerError, match="container_timeout_cleanup_failed"):
        runner.run_tests(task)


def test_lease_or_shutdown_cancellation_removes_running_container(tmp_path):
    import threading

    root = tmp_path / "workspaces"; root.mkdir()
    task = root / "task-cancel"; task.mkdir()
    cancellation = threading.Event()
    cleanup_started = threading.Event()
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "run":
            assert cleanup_started.wait(2), "container cleanup was not requested"
            return SimpleNamespace(returncode=137, stdout="", stderr="container stopped")
        cleanup_started.set()
        return SimpleNamespace(returncode=0, stdout="removed", stderr="")

    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="python:3.12-slim@sha256:" + "a" * 64,
        timeout_seconds=5,
        process_runner=fake,
    )
    timer = threading.Timer(0.05, cancellation.set)
    timer.start()
    try:
        result = runner.run_tests(task, cancellation_event=cancellation)
    finally:
        timer.cancel()
    assert result["status"] == "cancelled"
    assert result["container_cleanup"] == "confirmed"
    assert calls[1][1:3] == ["rm", "--force"]


def test_cancellation_before_start_does_not_launch_container(tmp_path):
    import threading

    root = tmp_path / "workspaces"; root.mkdir()
    task = root / "task-cancel"; task.mkdir()
    cancellation = threading.Event()
    cancellation.set()
    calls = []
    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="python:3.12-slim@sha256:" + "a" * 64,
        process_runner=lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0),
    )
    result = runner.run_tests(task, cancellation_event=cancellation)
    assert result["status"] == "cancelled"
    assert not calls


def test_default_docker_cli_capture_is_bounded_in_memory(tmp_path):
    from services.kdo_engineering_phase16_12_container_worker import _bounded_subprocess_run

    result = _bounded_subprocess_run(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * 200000); sys.stderr.write('y' * 200000)"],
        output_limit=128,
        cwd=str(tmp_path),
        env={"PATH": os.environ.get("PATH", "")},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
        timeout=5,
        shell=False,
        close_fds=True,
    )
    assert len(result.stdout) <= 128
    assert len(result.stderr) <= 128
    assert result.stdout.endswith("x" * 128)
    assert result.stderr.endswith("y" * 128)


def test_docker_cli_environment_allows_only_explicit_runtime_configuration():
    env = docker_cli_environment({
        "PATH": "/usr/bin",
        "DOCKER_HOST": "tcp://docker.internal:2376",
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": "/run/secrets/docker-client",
        "DATABASE_URL": "postgresql://user:secret@example/db",
        "SUPABASE_SERVICE_ROLE_KEY": "must-not-be-forwarded",
        "OPENAI_API_KEY": "must-not-be-forwarded",
    })
    assert env == {
        "PATH": "/usr/bin", "CI": "1",
        "DOCKER_HOST": "tcp://docker.internal:2376",
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": "/run/secrets/docker-client",
    }



def _fake_inspect_removed(cmd, **kwargs):
    return SimpleNamespace(returncode=1, stdout="", stderr="Error: No such object: " + cmd[-1])


def test_isolated_patch_application_uses_only_restricted_container_and_readonly_patch_mount(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()
    patch = (
        "diff --git a/calculator.py b/calculator.py\n"
        "new file mode 100644\n"
        "--- /dev/null\n"
        "+++ b/calculator.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def add(a, b):\n"
        "+    return a + b\n"
    )
    seen = {}

    def fake(cmd, **kwargs):
        if cmd[1] == "run":
            seen["cmd"] = cmd
            mounts = [cmd[index + 1] for index, value in enumerate(cmd[:-1]) if value == "--mount"]
            patch_mount = next(value for value in mounts if "dst=/tmp/kdo-worker.patch" in value)
            assert patch_mount.endswith(",readonly")
            source = patch_mount.split("src=", 1)[1].split(",dst=", 1)[0]
            seen["source"] = source
            assert Path(source).read_text(encoding="utf-8") == patch
            return SimpleNamespace(returncode=0, stdout="applied", stderr="")
        if cmd[1] == "inspect":
            return _fake_inspect_removed(cmd, **kwargs)
        raise AssertionError(f"unexpected Docker command: {cmd}")

    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        process_runner=fake,
    )
    result = runner.apply_patch(task, patch)
    command = seen["cmd"]

    assert result["status"] == "passed"
    assert result["workspace_mutation"] == "applied"
    assert result["container_cleanup"] == "confirmed"
    assert result["authoritative"] is True
    assert command[command.index("--network") + 1] == "none"
    assert "--read-only" in command
    assert command[command.index("--cap-drop") + 1] == "ALL"
    assert command[command.index("--security-opt") + 1] == "no-new-privileges:true"
    assert command[command.index("--workdir") + 1] == "/workspace"
    assert "--memory" in command and "--cpus" in command and "--pids-limit" in command
    assert command[-3:] == [
        "-eu",
        "-c",
        "git apply --check --whitespace=error /tmp/kdo-worker.patch && git apply --whitespace=error /tmp/kdo-worker.patch",
    ]
    assert patch not in " ".join(command)
    assert not Path(seen["source"]).exists()  # Host tempfile removed after container exits.


def test_isolated_patch_application_rejects_workspace_escape_and_invalid_patch(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        process_runner=lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    with pytest.raises(ContainerWorkerError, match="workspace_outside_managed_root"):
        runner.apply_patch(outside, "diff --git a/a b/a\n")
    with pytest.raises(ContainerWorkerError, match="patch_text_nul_byte_rejected"):
        runner.apply_patch(task, "diff --git a/a b/a\n\x00")


def test_isolated_patch_timeout_is_unknown_and_cleanup_is_verified(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()
    calls = []
    container_exists = [True]

    def fake(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, timeout=1, output="partial", stderr="deadline")
        if cmd[1] == "inspect":
            if container_exists[0]:
                return SimpleNamespace(returncode=0, stdout="container-id", stderr="")
            return _fake_inspect_removed(cmd, **kwargs)
        if cmd[1] == "rm":
            container_exists[0] = False
            return SimpleNamespace(returncode=0, stdout="removed", stderr="")
        raise AssertionError(f"unexpected Docker command: {cmd}")

    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        timeout_seconds=1,
        process_runner=fake,
    )
    result = runner.apply_patch(task, "diff --git a/a b/a\n")
    assert result["status"] == "outcome_unknown"
    assert result["workspace_mutation"] == "unknown"
    assert result["authoritative"] is False
    assert result["container_cleanup"] == "confirmed"
    assert [call[1] for call in calls] == ["run", "inspect", "rm", "inspect"]


def test_isolated_patch_timeout_fails_closed_when_cleanup_cannot_be_verified(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()

    def fake(cmd, **kwargs):
        if cmd[1] == "run":
            raise subprocess.TimeoutExpired(cmd, timeout=1)
        if cmd[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="container-id", stderr="")
        if cmd[1] == "rm":
            return SimpleNamespace(returncode=1, stdout="", stderr="Docker daemon unavailable")
        raise AssertionError(f"unexpected Docker command: {cmd}")

    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        timeout_seconds=1,
        process_runner=fake,
    )
    with pytest.raises(ContainerWorkerError, match="container_timeout_cleanup_failed"):
        runner.apply_patch(task, "diff --git a/a b/a\n")


def test_isolated_patch_cancellation_after_start_is_reported_unknown(tmp_path):
    import threading

    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()
    cancellation = threading.Event()
    cleanup_started = threading.Event()
    calls = []

    def fake(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1] == "run":
            assert cleanup_started.wait(2), "Docker container cleanup was not requested"
            return SimpleNamespace(returncode=137, stdout="", stderr="container stopped")
        if cmd[1] == "inspect":
            if not cleanup_started.is_set():
                return SimpleNamespace(returncode=0, stdout="container-id", stderr="")
            return _fake_inspect_removed(cmd, **kwargs)
        if cmd[1] == "rm":
            cleanup_started.set()
            return SimpleNamespace(returncode=0, stdout="removed", stderr="")
        raise AssertionError(f"unexpected Docker command: {cmd}")

    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        timeout_seconds=5,
        process_runner=fake,
    )
    timer = threading.Timer(0.05, cancellation.set)
    timer.start()
    try:
        result = runner.apply_patch(
            task, "diff --git a/a b/a\n", cancellation_event=cancellation
        )
    finally:
        timer.cancel()
    assert result["status"] == "outcome_unknown"
    assert result["workspace_mutation"] == "unknown"
    assert result["container_cleanup"] == "confirmed"
    command_names = [call[1] for call in calls]
    assert command_names[0] == "run"
    assert "rm" in command_names
    assert command_names[-1] == "inspect"
    assert command_names.count("inspect") >= 2
    assert command_names.index("rm") > 0


def test_isolated_patch_cancelled_before_start_does_not_launch_container(tmp_path):
    import threading

    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()
    cancellation = threading.Event()
    cancellation.set()
    calls = []
    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        process_runner=lambda *a, **k: calls.append(a) or SimpleNamespace(returncode=0),
    )
    result = runner.apply_patch(
        task, "diff --git a/a b/a\n", cancellation_event=cancellation
    )
    assert result["status"] == "cancelled"
    assert result["execution_started"] is False
    assert not calls



@pytest.mark.parametrize("patch_text,error_code", [
    ("diff --git a/../escape.py b/../escape.py\n", "patch_path_not_allowed"),
    ("diff --git a/.github/workflows/ship.yml b/.github/workflows/ship.yml\n", "patch_path_not_allowed"),
    ("diff --git a/secrets/token.txt b/secrets/token.txt\n", "patch_path_not_allowed"),
    ("diff --git a/Procfile b/Procfile\n", "patch_path_not_allowed"),
    ("diff --git a/link b/link\nnew file mode 120000\n", "patch_symlink_creation_not_allowed"),
    ("diff --git a/file.bin b/file.bin\nGIT binary patch\n", "binary_patch_not_allowed"),
])
def test_patch_runner_rejects_protected_paths_binary_and_symlink_patches_before_docker(
    tmp_path, patch_text, error_code
):
    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()
    calls = []
    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        process_runner=lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0),
    )
    with pytest.raises(ContainerWorkerError, match=error_code):
        runner.apply_patch(task, patch_text)
    assert calls == []


def test_patch_runner_rejects_symlink_target_traversal_before_docker(tmp_path):
    root = tmp_path / "managed"
    root.mkdir()
    task = root / "task-1"
    task.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (task / "link").symlink_to(outside, target_is_directory=True)
    calls = []
    runner = DockerWorkspaceRunner(
        workspace_root=root,
        image="registry.example/engineering-worker@sha256:" + "a" * 64,
        process_runner=lambda *args, **kwargs: calls.append(args) or SimpleNamespace(returncode=0),
    )
    with pytest.raises(ContainerWorkerError, match="patch_symlink_path_not_allowed"):
        runner.apply_patch(task, "diff --git a/link/escaped.py b/link/escaped.py\n")
    assert calls == []
