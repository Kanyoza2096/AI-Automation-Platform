from pathlib import Path
from types import SimpleNamespace
import pytest

from services.kdo_engineering_agent_registry import AgentRegistry
from services.kdo_engineering_phase16_13_pipeline import (
    EngineeringPipelineCompositionError, make_containerized_dynamic_quality_executor,
)


def _registry():
    registry = AgentRegistry()
    registry.register_adapter("debugging_engineer", lambda a: {"agent_id":"debug-1", "status":"succeeded", "summary":"diagnosis", "evidence":{}})
    registry.register_adapter("backend_engineer", lambda a: {"agent_id":"repair-1", "status":"succeeded", "summary":"repair", "evidence":{"patch_text":"diff --git a/a b/a\n"}})
    registry.register_adapter("independent_reviewer", lambda a: {"agent_id":"verify-1", "status":"succeeded", "summary":"verified", "evidence":{"verification_status":"approved", "verification_id":"v-1"}})
    return registry


def test_pipeline_composition_uses_sandbox_runner_and_never_host_command_factory(tmp_path, monkeypatch):
    root = tmp_path / "managed"; root.mkdir()
    task_dir = root / "task-1"; task_dir.mkdir()
    calls = []
    class FakeDockerRunner:
        ALLOWED_TESTS = {"pytest", "unittest", "compileall"}
        def __init__(self, **kwargs): calls.append(("runner_init", kwargs))
        def run_tests(self, workspace, test_profile="pytest", cancellation_event=None):
            calls.append(("sandbox_test", str(workspace), test_profile, cancellation_event))
            return {"status":"passed", "exit_code":0, "stdout":"ok", "stderr":"", "authoritative":True}
    monkeypatch.setattr("services.kdo_engineering_phase16_13_pipeline.DockerWorkspaceRunner", FakeDockerRunner)
    monkeypatch.setattr("services.kdo_engineering_phase16_13_pipeline.make_docker_workspace_test_runner",
        lambda runner, path, test_profile="pytest", cancellation_event=None: lambda i: runner.run_tests(path, test_profile, cancellation_event))
    task = SimpleNamespace(task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
        objective="validate change", acceptance_criteria=("tests pass",))
    executor = make_containerized_dynamic_quality_executor(
        workspace_root=root, pinned_worker_image="python:3.12@sha256:" + "a"*64,
        build_executor=lambda path, contract, steps: {"build_status":"completed"},
        registry_factory=lambda *args: _registry(),
        repair_capabilities_factory=lambda *args: {"backend"}, authorize=lambda action, task: True)
    result = executor(str(task_dir), task, ("inspect", "implement", "test"))
    assert result["quality_loop"]["status"] == "awaiting_authorization"
    assert result["quality_loop"]["release_authorized"] is False
    assert any(x[0] == "sandbox_test" for x in calls)


def test_pipeline_rejects_unallowlisted_test_profile(tmp_path):
    root = tmp_path / "managed"; root.mkdir()
    with pytest.raises(EngineeringPipelineCompositionError, match="test_profile_not_allowlisted"):
        make_containerized_dynamic_quality_executor(
            workspace_root=root, pinned_worker_image="python:3.12@sha256:" + "a"*64,
            build_executor=lambda *a: {}, registry_factory=lambda *a: _registry(),
            repair_capabilities_factory=lambda *a: {"backend"}, authorize=lambda *a: True,
            test_profile="bash")


def test_pipeline_rejects_workspace_outside_managed_root(tmp_path, monkeypatch):
    root = tmp_path / "managed"; root.mkdir()
    outside = tmp_path / "outside"; outside.mkdir()
    class FakeDockerRunner:
        ALLOWED_TESTS = {"pytest", "unittest", "compileall"}
        def __init__(self, **kwargs): pass
    monkeypatch.setattr("services.kdo_engineering_phase16_13_pipeline.DockerWorkspaceRunner", FakeDockerRunner)
    task = SimpleNamespace(task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
        objective="validate change", acceptance_criteria=("tests pass",))
    executor = make_containerized_dynamic_quality_executor(
        workspace_root=root, pinned_worker_image="python:3.12@sha256:" + "a"*64,
        build_executor=lambda *a: {}, registry_factory=lambda *a: _registry(),
        repair_capabilities_factory=lambda *a: {"backend"}, authorize=lambda *a: True)
    with pytest.raises(EngineeringPipelineCompositionError, match="workspace_outside_managed_root"):
        executor(str(outside), task, ("inspect",))


def test_containerized_executor_forwards_cancellation_to_test_runner(tmp_path, monkeypatch):
    import threading
    root = tmp_path / "managed"; root.mkdir()
    task_dir = root / "task-cancel"; task_dir.mkdir()
    captured = {}

    class FakeDockerRunner:
        ALLOWED_TESTS = {"pytest", "unittest", "compileall"}
        def __init__(self, **kwargs): pass
        def run_tests(self, workspace, test_profile="pytest", cancellation_event=None):
            captured["event"] = cancellation_event
            return {"status": "passed", "exit_code": 0, "authoritative": True}

    monkeypatch.setattr("services.kdo_engineering_phase16_13_pipeline.DockerWorkspaceRunner", FakeDockerRunner)
    monkeypatch.setattr(
        "services.kdo_engineering_phase16_13_pipeline.make_docker_workspace_test_runner",
        lambda runner, path, test_profile="pytest", cancellation_event=None:
            lambda i: runner.run_tests(path, test_profile, cancellation_event),
    )
    task = SimpleNamespace(task_id="task-1", tenant_id="tenant-1", workspace_id="workspace-1",
        objective="validate change", acceptance_criteria=("tests pass",))
    executor = make_containerized_dynamic_quality_executor(
        workspace_root=root, pinned_worker_image="python:3.12@sha256:" + "a"*64,
        build_executor=lambda *a: {"build_status": "completed"},
        registry_factory=lambda *a: _registry(),
        repair_capabilities_factory=lambda *a: {"backend"}, authorize=lambda *a: True)
    cancellation = threading.Event()
    executor(str(task_dir), task, ("inspect",), cancellation_event=cancellation)
    assert captured["event"] is cancellation


def test_remote_pipeline_mode_uses_injected_provider_and_keeps_result_advisory(tmp_path):
    root = tmp_path / "managed"; root.mkdir()
    task_dir = root / "task-remote"; task_dir.mkdir()
    (task_dir / "sample.py").write_text("value = 1\n", encoding="utf-8")
    captured = {}
    class Provider:
        def apply_patch(self, workspace_path, patch_text, *, cancellation_event=None):
            return {
                "status": "passed", "exit_code": 0, "authoritative": True,
                "container_cleanup": "confirmed", "evidence_authority": "daytona_remote_patch_verified",
            }

        def run_tests(self, request):
            captured["request"] = request
            return {
                "status": "passed", "exit_code": 0, "stdout": "1 passed", "stderr": "",
                "workspace_sha256": request.workspace_sha256,
                "execution_id": "remote-test-1", "cleanup_confirmed": True,
            }
    task = SimpleNamespace(task_id="task-remote", tenant_id="tenant-1", workspace_id="workspace-1",
        objective="validate change", acceptance_criteria=("tests pass",))
    executor = make_containerized_dynamic_quality_executor(
        workspace_root=root, pinned_worker_image="registry.example/worker@sha256:" + "a"*64,
        build_executor=lambda *a, **kw: {"build_status": "completed"},
        registry_factory=lambda *args: _registry(),
        repair_capabilities_factory=lambda *args: {"backend"}, authorize=lambda *args: True,
        test_execution_mode="remote", remote_test_provider=Provider(), test_profile="pytest",
    )
    result = executor(str(task_dir), task, ("inspect", "implement", "test"))
    assert captured["request"].workspace_archive
    assert result["quality_loop"]["status"] == "execution_unknown"
    assert result["quality_loop"]["test_runs"][0]["authoritative"] is False
    assert result["quality_loop"]["release_authorized"] is False
    assert result["quality_loop"]["repairs"] == []


def test_remote_pipeline_mode_fails_closed_without_trusted_provider(tmp_path):
    root = tmp_path / "managed"; root.mkdir()
    with pytest.raises(EngineeringPipelineCompositionError, match="trusted_remote_workspace_provider_required"):
        make_containerized_dynamic_quality_executor(
            workspace_root=root, pinned_worker_image="registry.example/worker@sha256:" + "a"*64,
            build_executor=lambda *a, **kw: {}, registry_factory=lambda *args: _registry(),
            repair_capabilities_factory=lambda *args: {"backend"}, authorize=lambda *args: True,
            test_execution_mode="remote",
        )



def test_quality_repair_patch_is_applied_only_through_isolated_container(tmp_path, monkeypatch):
    root = tmp_path / "managed"
    root.mkdir()
    task_dir = root / "task-repair"
    task_dir.mkdir()
    calls = []

    class FakeDockerRunner:
        ALLOWED_TESTS = {"pytest", "unittest", "compileall"}

        def __init__(self, **kwargs):
            calls.append(("runner_init", kwargs))

        def run_tests(self, workspace, test_profile="pytest", cancellation_event=None):
            iteration = sum(1 for item in calls if item[0] == "sandbox_test")
            calls.append(("sandbox_test", str(workspace), iteration))
            if iteration == 0:
                return {
                    "status": "failed", "exit_code": 1,
                    "stdout": "test failed", "stderr": "", "authoritative": True,
                }
            return {
                "status": "passed", "exit_code": 0,
                "stdout": "tests passed", "stderr": "", "authoritative": True,
            }

        def apply_patch(self, workspace, patch_text, *, cancellation_event=None):
            calls.append(("sandbox_patch", str(workspace), patch_text, cancellation_event))
            return {
                "status": "passed", "exit_code": 0, "authoritative": True,
                "container_cleanup": "confirmed",
                "sandbox": "docker_network_none_readonly_rootfs",
            }

    monkeypatch.setattr(
        "services.kdo_engineering_phase16_13_pipeline.DockerWorkspaceRunner",
        FakeDockerRunner,
    )
    monkeypatch.setattr(
        "services.kdo_engineering_phase16_13_pipeline.make_docker_workspace_test_runner",
        lambda runner, path, test_profile="pytest", cancellation_event=None:
            lambda i: runner.run_tests(path, test_profile, cancellation_event),
    )
    task = SimpleNamespace(
        task_id="task-repair",
        tenant_id="tenant-1",
        workspace_id="workspace-1",
        objective="repair a failing test",
        acceptance_criteria=("tests pass",),
    )
    executor = make_containerized_dynamic_quality_executor(
        workspace_root=root,
        pinned_worker_image="registry.example/worker@sha256:" + "a" * 64,
        build_executor=lambda *args, **kwargs: {"build_status": "completed"},
        registry_factory=lambda *args: _registry(),
        repair_capabilities_factory=lambda *args: {"backend"},
        authorize=lambda action, task: True,
    )
    result = executor(str(task_dir), task, ("inspect", "repair", "test"))

    assert result["quality_loop"]["status"] == "awaiting_authorization"
    assert any(call[0] == "sandbox_patch" for call in calls)
    patch_call = next(call for call in calls if call[0] == "sandbox_patch")
    assert patch_call[1] == str(task_dir)
    assert patch_call[2].startswith("diff --git ")
    assert not (task_dir / "a").exists()
