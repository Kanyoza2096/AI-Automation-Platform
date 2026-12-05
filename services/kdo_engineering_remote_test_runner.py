"""Bridge the governed dynamic-quality test-runner seam to a provider-neutral remote runner.

This bridge packages only the task worktree and delegates sandbox lifecycle to an
injected provider. Provider evidence remains advisory; it cannot authorize repairs
or release. No provider SDK or network behavior is assumed here.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from services.kdo_engineering_test_execution_provider import (
    EngineeringTestRequest,
    normalize_test_provider_result,
)
from services.kdo_engineering_workspace_packager import TaskWorkspacePackager


class RemoteTestRunnerBridgeError(RuntimeError):
    pass


def make_remote_test_runner_factory(
    *,
    provider: Any,
    workspace_root: str | Path,
    test_profile: str,
    timeout_seconds: int = 120,
    packager: TaskWorkspacePackager | None = None,
):
    """Return the callback shape consumed by make_dynamic_quality_executor.

    The provider must implement run_tests(request) and internally own sandbox
    creation, archive upload, execution, cancellation, result collection and
    cleanup. A missing or inconsistent provider receipt is normalized to unknown.
    The host never executes provider output or applies returned files.
    """
    if not callable(getattr(provider, "run_tests", None)):
        raise RemoteTestRunnerBridgeError("remote_test_provider_required")
    if not isinstance(test_profile, str) or test_profile not in {"pytest", "unittest", "compileall"}:
        raise RemoteTestRunnerBridgeError("test_profile_not_allowlisted")
    if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, int)
            or not 1 <= timeout_seconds <= 300):
        raise RemoteTestRunnerBridgeError("test_timeout_out_of_range")
    workspace_packager = packager or TaskWorkspacePackager(managed_root=workspace_root)

    def factory(
        workspace_path: str,
        task_contract: Any,
        steps: tuple[str, ...],
        *,
        cancellation_event: threading.Event | None = None,
    ):
        event = cancellation_event if cancellation_event is not None else threading.Event()

        def run(iteration: int):
            if event.is_set():
                return {
                    "status": "cancelled", "exit_code": None, "stdout": "",
                    "stderr": "cancelled_before_remote_dispatch", "authoritative": False,
                    "iteration": iteration,
                }
            bundle = None
            try:
                bundle = workspace_packager.package(workspace_path)
                request = EngineeringTestRequest(
                    workspace_archive=bundle.archive,
                    workspace_sha256=bundle.sha256,
                    test_profile=test_profile,
                    timeout_seconds=timeout_seconds,
                    cancellation_event=event,
                )
                raw = provider.run_tests(request)
                result = normalize_test_provider_result(
                    raw, expected_workspace_sha256=bundle.sha256,
                )
                normalized = result.to_dict()
                if event.is_set() and normalized["status"] != "cancelled":
                    normalized["status"] = "unknown"
                    normalized["exit_code"] = None
                return {**normalized, "iteration": iteration}
            except Exception as exc:
                # Provider exceptions may occur after allocation. Without a receipt
                # proving cleanup, never initiate automated repair from this result.
                return {
                    "status": "unknown", "exit_code": None, "stdout": "",
                    "stderr": "", "workspace_sha256": bundle.sha256 if bundle else "",
                    "execution_id": None, "cleanup_confirmed": False,
                    "error_type": type(exc).__name__, "authoritative": False,
                    "iteration": iteration,
                }

        return run

    return factory
