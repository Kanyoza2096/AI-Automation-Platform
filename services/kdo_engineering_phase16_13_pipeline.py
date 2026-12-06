"""Phase 16.13: explicit composition of bounded QA with the isolated Docker runner.

This module is a composition seam, not a worker daemon. The existing approved-plan
workflow/queue remains responsible for admission, lease fencing and workspace creation.
Generated code is never run in the application process by this adapter. Initial
builder diffs and later repair diffs are applied by the digest-pinned Docker runner:
the task worktree is the only writable bind mount, the patch file is read-only,
network access is disabled, and container removal is independently checked.
"""
from __future__ import annotations
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
import threading

from services.kdo_engineering_phase16_7 import make_dynamic_quality_executor, DynamicQualityLoopError
from services.kdo_engineering_phase16_12_container_worker import DockerWorkspaceRunner, make_docker_workspace_test_runner
from services.kdo_engineering_remote_test_runner import make_remote_test_runner_factory

class EngineeringPipelineCompositionError(RuntimeError):
    pass


def make_containerized_dynamic_quality_executor(
    *, workspace_root: str | Path,
    pinned_worker_image: str | None,
    build_executor: Callable[..., Mapping[str, Any]],
    registry_factory: Callable[[Any, str, tuple[str, ...]], Any],
    repair_capabilities_factory: Callable[[Any, tuple[str, ...]], Iterable[str]],
    authorize: Callable[[str, Mapping[str, Any]], bool],
    test_profile: str = "pytest",
    max_repair_attempts: int = 2,
    test_timeout_seconds: int = 120,
    docker_binary: str = "docker",
    memory_limit: str = "1g",
    cpu_limit: str = "1.0",
    pids_limit: int = 128,
    test_execution_mode: str = "docker",
    remote_test_provider: Any = None,
) -> Callable[..., Mapping[str, Any]]:
    """Compose build + isolated Docker or remote test runs + dynamic diagnosis/repair/verification.

    The test profile is deployment configuration, not task/model input. Docker mode
    requires a digest-pinned image; remote mode requires an injected trusted provider.
    Both modes operate on a task-scoped workspace, and all dynamic loop actions still
    pass through the injected policy.
    """
    if test_profile not in {"pytest", "unittest", "compileall"}:
        raise EngineeringPipelineCompositionError("test_profile_not_allowlisted")
    if test_execution_mode not in {"docker", "remote"}:
        raise EngineeringPipelineCompositionError("test_execution_mode_invalid")
    # Both the initial builder patch and later repair patches must run inside
    # this digest-pinned container. Remote test execution does not relax the
    # patch-application isolation requirement.
    if not isinstance(pinned_worker_image, str) or "@sha256:" not in pinned_worker_image:
        raise EngineeringPipelineCompositionError("digest_pinned_patch_image_required")
    patch_runner = None
    remote_runner_factory = None
    if test_execution_mode == "docker":
        patch_runner = DockerWorkspaceRunner(
            workspace_root=workspace_root,
            image=pinned_worker_image,
            docker_binary=docker_binary,
            timeout_seconds=min(300, test_timeout_seconds),
            memory_limit=memory_limit,
            cpu_limit=cpu_limit,
            pids_limit=pids_limit,
        )
    else:
        if (
            remote_test_provider is None
            or not callable(getattr(remote_test_provider, "run_tests", None))
            or not callable(getattr(remote_test_provider, "apply_patch", None))
        ):
            raise EngineeringPipelineCompositionError("trusted_remote_workspace_provider_required")
        remote_runner_factory = make_remote_test_runner_factory(
            provider=remote_test_provider, workspace_root=workspace_root,
            test_profile=test_profile, timeout_seconds=test_timeout_seconds,
        )

    def sandboxed_runner_factory(workspace_path: str, task_contract: Any, steps: tuple[str, ...], cancellation_event: threading.Event | None = None):
        # Validate scope at composition and again inside run_tests for each iteration.
        root = Path(workspace_root).resolve()
        workspace = Path(workspace_path).resolve()
        try:
            workspace.relative_to(root)
        except ValueError as exc:
            raise EngineeringPipelineCompositionError("workspace_outside_managed_root") from exc
        if workspace == root or not workspace.is_dir():
            raise EngineeringPipelineCompositionError("task_scoped_workspace_required")
        if test_execution_mode == "remote":
            return remote_runner_factory(str(workspace), task_contract, steps, cancellation_event=cancellation_event)
        return make_docker_workspace_test_runner(patch_runner, str(workspace), test_profile=test_profile, cancellation_event=cancellation_event)

    def sandboxed_patch_applier_factory(
        workspace_path: str,
        task_contract: Any,
        steps: tuple[str, ...],
        cancellation_event: threading.Event | None = None,
    ):
        root = Path(workspace_root).resolve()
        workspace = Path(workspace_path).resolve()
        try:
            workspace.relative_to(root)
        except ValueError as exc:
            raise EngineeringPipelineCompositionError("workspace_outside_managed_root") from exc
        if workspace == root or not workspace.is_dir():
            raise EngineeringPipelineCompositionError("task_scoped_workspace_required")

        def apply(patch_text: str):
            if test_execution_mode == "remote":
                return remote_test_provider.apply_patch(
                    str(workspace), patch_text, cancellation_event=cancellation_event,
                )
            return patch_runner.apply_patch(
                str(workspace), patch_text, cancellation_event=cancellation_event,
            )
        return apply

    try:
        return make_dynamic_quality_executor(
            build_executor=build_executor,
            registry_factory=registry_factory,
            # This callback is intentionally not invoked in sandboxed mode.
            test_command_factory=lambda *_: (),
            repair_capabilities_factory=repair_capabilities_factory,
            authorize=authorize,
            max_repair_attempts=max_repair_attempts,
            test_timeout_seconds=test_timeout_seconds,
            test_runner_factory=sandboxed_runner_factory,
            patch_applier_factory=sandboxed_patch_applier_factory,
        )
    except DynamicQualityLoopError as exc:
        raise EngineeringPipelineCompositionError("dynamic_quality_executor_composition_failed") from exc
