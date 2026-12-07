"""One-shot, operator-triggered hosted Daytona acceptance smoke test.

This diagnostic path is registered only when a one-time acceptance token is
present. It runs synthetic workspaces only and never enables or polls the
Engineering Worker, claims KDO jobs, or touches tenant/source repositories.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.metadata
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import uuid
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("kdo.daytona.acceptance")
_TOKEN_ENV = "KDO_ENGINEERING_DAYTONA_ACCEPTANCE_TOKEN"


def _required(name: str) -> str:
    value = str(os.environ.get(name, "") or "").strip()
    if not value:
        raise RuntimeError("required_setting_missing:" + name)
    return value


def _validate_sdk(expected: str) -> None:
    installed = importlib.metadata.version("daytona")
    if installed != expected:
        raise RuntimeError("daytona_sdk_version_mismatch")
    from daytona import Daytona, DaytonaConfig
    from daytona.v0 import CreateSandboxFromImageParams, Resources
    _ = (Daytona, DaytonaConfig, CreateSandboxFromImageParams, Resources)


def _make_provider(*, cancellation_event: threading.Event | None = None):
    from services.kdo_engineering_daytona_test_provider import DaytonaRemoteTestProvider

    api_key = _required("KDO_ENGINEERING_DAYTONA_API_KEY")
    image_name = _required("KDO_ENGINEERING_DAYTONA_WORKER_IMAGE")
    sdk_version = _required("KDO_ENGINEERING_DAYTONA_SDK_VERSION")
    _validate_sdk(sdk_version)
    kwargs: dict[str, Any] = {
        "api_key": api_key,
        "image_name": image_name,
        "expected_sdk_version": sdk_version,
        "cpu_cores": 1,
        "memory_gib": 2,
        "disk_gib": 5,
        "create_timeout_seconds": 180,
        "upload_timeout_seconds": 60,
        "stop_timeout_seconds": 45,
        "delete_timeout_seconds": 45,
    }
    if cancellation_event is not None:
        kwargs["client_factory"] = lambda: _CancellationClient(api_key, cancellation_event)
    provider = DaytonaRemoteTestProvider(**kwargs)
    provider.validate_runtime_dependency()
    return provider


class _CancellationProcess:
    def __init__(self, process: Any, cancellation_event: threading.Event):
        self._process = process
        self._cancellation_event = cancellation_event

    def exec(self, command: str, **kwargs: Any):
        # The fixed host-side runner command contains this marker. Start the
        # cancellation timer only after sandbox creation, policy refresh,
        # workspace upload and extraction have completed.
        if "KDO_DAYTONA_TEST_RUNNER_V1" in command:
            timer = threading.Timer(5.0, self._cancellation_event.set)
            timer.daemon = True
            timer.start()
        return self._process.exec(command, **kwargs)


class _CancellationSandbox:
    def __init__(self, sandbox: Any, cancellation_event: threading.Event):
        self._sandbox = sandbox
        self._cancellation_event = cancellation_event

    @property
    def process(self):
        return _CancellationProcess(self._sandbox.process, self._cancellation_event)

    def __getattr__(self, name: str):
        return getattr(self._sandbox, name)


class _CancellationV0:
    def __init__(self, api: Any, cancellation_event: threading.Event):
        self._api = api
        self._cancellation_event = cancellation_event

    def create(self, params: Any, timeout: int = 60):
        sandbox = self._api.create(params, timeout=timeout)
        return _CancellationSandbox(sandbox, self._cancellation_event)

    def get(self, sandbox_id: str):
        return self._api.get(sandbox_id)

    def delete(self, sandbox: Any, timeout: int = 60):
        original = getattr(sandbox, "_sandbox", sandbox)
        return self._api.delete(original, timeout=timeout)


class _CancellationClient:
    """SDK proxy that cancels only once the allowlisted test process is running."""

    def __init__(self, api_key: str, cancellation_event: threading.Event):
        from daytona import Daytona, DaytonaConfig

        raw = Daytona(DaytonaConfig(api_key=api_key))
        self.v0 = _CancellationV0(raw.v0, cancellation_event)


def _git_run(workspace: Path, args: list[str]) -> None:
    result = subprocess.run(
        ["git", *args],
        cwd=str(workspace),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=15,
        shell=False,
        check=False,
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(workspace),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "LC_ALL": "C",
        },
    )
    if result.returncode != 0:
        raise RuntimeError("synthetic_git_setup_failed:" + " ".join(args[:2]))


def _patch_acceptance(provider: Any, workspace: Path) -> dict[str, Any]:
    if not shutil.which("git"):
        raise RuntimeError("acceptance_host_git_unavailable")
    workspace.mkdir(parents=True, exist_ok=True)
    baseline = 'SMOKE_VALUE = "before"\n'
    patched = 'SMOKE_VALUE = "after"\n'
    target = workspace / "smoke.py"
    target.write_text(baseline, encoding="utf-8")
    _git_run(workspace, ["init", "-q"])
    _git_run(workspace, ["config", "user.name", "KDO Acceptance"])
    _git_run(workspace, ["config", "user.email", "kdo-acceptance@invalid"])
    _git_run(workspace, ["add", "smoke.py"])
    _git_run(workspace, ["commit", "-qm", "synthetic baseline"])
    target.write_text(patched, encoding="utf-8")
    diff = subprocess.run(
        ["git", "diff", "--no-ext-diff", "--no-textconv", "--no-color"],
        cwd=str(workspace),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=15,
        shell=False,
        check=False,
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(workspace),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "LC_ALL": "C",
        },
    )
    if diff.returncode != 0 or not diff.stdout.strip():
        raise RuntimeError("synthetic_patch_generation_failed")
    patch_text = diff.stdout
    target.write_text(baseline, encoding="utf-8")
    result = provider.apply_patch(str(workspace), patch_text)
    passed = (
        result.get("status") == "passed"
        and result.get("exit_code") == 0
        and result.get("container_cleanup") == "confirmed"
        and result.get("sandbox_cleanup") == "confirmed"
        and result.get("workspace_mirror") == "confirmed"
        and target.read_text(encoding="utf-8") == patched
    )
    summary = {
        "status": "passed" if passed else str(result.get("status", "unknown")),
        "execution_id": result.get("execution_id"),
        "sandbox_cleanup": result.get("sandbox_cleanup") == "confirmed",
        "workspace_mirror": result.get("workspace_mirror") == "confirmed",
        "patch_sha256": result.get("patch_sha256"),
    }
    if not passed:
        raise RuntimeError("daytona_patch_acceptance_failed:" + str(summary["status"]))
    return summary


def _test_acceptance(provider: Any, workspace: Path) -> dict[str, Any]:
    from services.kdo_engineering_test_execution_provider import EngineeringTestRequest
    from services.kdo_engineering_workspace_packager import TaskWorkspacePackager

    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "smoke.py").write_text(
        'SMOKE_VALUE = "after"\n', encoding="utf-8",
    )
    (workspace / "test_daytona_smoke.py").write_text(
        "import sys\n"
        "import urllib.request\n"
        "import pytest\n"
        "from smoke import SMOKE_VALUE\n\n"
        "def test_synthetic_patch_is_present():\n"
        "    assert SMOKE_VALUE == 'after'\n\n"
        "def test_pinned_python_runtime():\n"
        "    assert sys.version_info[:2] == (3, 12)\n\n"
        "def test_outbound_network_is_blocked():\n"
        "    try:\n"
        "        urllib.request.urlopen('https://example.com', timeout=4)\n"
        "    except Exception:\n"
        "        return\n"
        "    pytest.fail('outbound network unexpectedly reachable')\n",
        encoding="utf-8",
    )
    bundle = TaskWorkspacePackager(managed_root=workspace.parent).package(workspace)
    request = EngineeringTestRequest(
        workspace_archive=bundle.archive,
        workspace_sha256=bundle.sha256,
        test_profile="pytest",
        timeout_seconds=45,
        cancellation_event=threading.Event(),
    )
    result = provider.run_tests(request)
    passed = (
        result.get("status") == "passed"
        and result.get("exit_code") == 0
        and result.get("cleanup_confirmed") is True
        and bool(result.get("execution_id"))
        and result.get("workspace_sha256") == bundle.sha256
    )
    summary = {
        "status": "passed" if passed else str(result.get("status", "unknown")),
        "exit_code": result.get("exit_code"),
        "execution_id": result.get("execution_id"),
        "cleanup_confirmed": result.get("cleanup_confirmed") is True,
        "workspace_sha256": bundle.sha256,
        "file_count": bundle.file_count,
    }
    if not passed:
        raise RuntimeError("daytona_test_acceptance_failed:" + str(summary["status"]))
    return summary


def _cancellation_acceptance(root: Path) -> dict[str, Any]:
    from services.kdo_engineering_daytona_test_provider import DaytonaRemoteTestProvider
    from services.kdo_engineering_test_execution_provider import EngineeringTestRequest
    from services.kdo_engineering_workspace_packager import TaskWorkspacePackager

    cancellation_event = threading.Event()
    provider = _make_provider(cancellation_event=cancellation_event)
    workspace = root / "cancel-workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    (workspace / "test_wait_for_cancellation.py").write_text(
        "import time\n\n"
        "def test_waits_for_kdo_cancellation():\n"
        "    time.sleep(120)\n",
        encoding="utf-8",
    )
    bundle = TaskWorkspacePackager(managed_root=root).package(workspace)
    request = EngineeringTestRequest(
        workspace_archive=bundle.archive,
        workspace_sha256=bundle.sha256,
        test_profile="pytest",
        timeout_seconds=150,
        cancellation_event=cancellation_event,
    )
    result = provider.run_tests(request)
    passed = (
        result.get("status") == "cancelled"
        and result.get("cleanup_confirmed") is True
        and bool(result.get("execution_id"))
    )
    summary = {
        "status": "passed" if passed else str(result.get("status", "unknown")),
        "execution_id": result.get("execution_id"),
        "cleanup_confirmed": result.get("cleanup_confirmed") is True,
    }
    if not passed:
        raise RuntimeError("daytona_cancellation_acceptance_failed:" + str(summary["status"]))
    return summary


def _run_acceptance(run_id: str, state: Any) -> None:
    root = Path(tempfile.mkdtemp(prefix="kdo-daytona-acceptance-"))
    try:
        if os.getenv("KDO_ENGINEERING_WORKER_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
            raise RuntimeError("engineering_worker_must_remain_disabled_for_acceptance")
        provider = _make_provider()
        logger.info("daytona_hosted_acceptance_phase_started", extra={"event": "daytona_hosted_acceptance_phase_started", "run_id": run_id, "phase": "remote_patch_verification"})
        patch = _patch_acceptance(provider, root / "patch-workspace")
        logger.info("daytona_hosted_acceptance_phase_completed", extra={"event": "daytona_hosted_acceptance_phase_completed", "run_id": run_id, "phase": "remote_patch_verification", "status": patch["status"], "sandbox_cleanup": patch["sandbox_cleanup"], "workspace_mirror": patch["workspace_mirror"]})

        logger.info("daytona_hosted_acceptance_phase_started", extra={"event": "daytona_hosted_acceptance_phase_started", "run_id": run_id, "phase": "remote_test_execution"})
        tests = _test_acceptance(provider, root / "test-workspace")
        logger.info("daytona_hosted_acceptance_phase_completed", extra={"event": "daytona_hosted_acceptance_phase_completed", "run_id": run_id, "phase": "remote_test_execution", "status": tests["status"], "exit_code": tests["exit_code"], "cleanup_confirmed": tests["cleanup_confirmed"], "file_count": tests["file_count"]})

        logger.info("daytona_hosted_acceptance_phase_started", extra={"event": "daytona_hosted_acceptance_phase_started", "run_id": run_id, "phase": "cancellation_and_cleanup"})
        cancellation = _cancellation_acceptance(root)
        logger.info("daytona_hosted_acceptance_phase_completed", extra={"event": "daytona_hosted_acceptance_phase_completed", "run_id": run_id, "phase": "cancellation_and_cleanup", "status": cancellation["status"], "cleanup_confirmed": cancellation["cleanup_confirmed"]})

        result = {
            "run_id": run_id,
            "status": "passed",
            "checks": {
                "sdk_version": "passed",
                "image_pull_and_sandbox_create": "passed",
                "private_sandbox_and_network_block": "passed",
                "remote_patch_and_local_mirror": "passed",
                "allowlisted_pytest_execution": "passed",
                "independent_sandbox_deletion": "passed",
                "running_test_cancellation": "passed",
                "post_cancel_sandbox_deletion": "passed",
            },
            "patch": patch,
            "tests": tests,
            "cancellation": cancellation,
        }
        state.daytona_acceptance_result = result
        logger.info("daytona_hosted_acceptance_completed", extra={"event": "daytona_hosted_acceptance_completed", **result})
    except Exception as error:
        state.daytona_acceptance_result = {"run_id": run_id, "status": "failed", "error_code": type(error).__name__, "detail": str(error)[:240]}
        logger.exception("daytona_hosted_acceptance_failed", extra={"event": "daytona_hosted_acceptance_failed", "run_id": run_id, "error_code": type(error).__name__})
    finally:
        shutil.rmtree(root, ignore_errors=True)


def register_daytona_acceptance_route(app: FastAPI) -> None:
    """Register a single-use endpoint only for a short-lived operator token."""

    @app.get("/_internal/daytona-acceptance")
    async def trigger_daytona_acceptance(request: Request):
        expected = str(os.environ.get(_TOKEN_ENV, "") or "").strip()
        supplied = str(request.query_params.get("token", "") or "").strip()
        if not expected or not supplied or not hmac.compare_digest(supplied, expected):
            raise HTTPException(status_code=404, detail="not_found")
        if not getattr(app.state, "boot_completed", False):
            raise HTTPException(status_code=503, detail="application_not_ready")
        if os.environ.get("KDO_ENGINEERING_WORKER_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}:
            raise HTTPException(status_code=409, detail="engineering_worker_must_remain_disabled")
        if getattr(app.state, "daytona_acceptance_trigger_used", False):
            raise HTTPException(status_code=409, detail="acceptance_already_started")

        app.state.daytona_acceptance_trigger_used = True
        os.environ.pop(_TOKEN_ENV, None)
        run_id = uuid.uuid4().hex
        app.state.daytona_acceptance_result = {"run_id": run_id, "status": "running"}
        logger.info("daytona_hosted_acceptance_started", extra={"event": "daytona_hosted_acceptance_started", "run_id": run_id})
        # Keep this one-shot diagnostic attached to the operator request so its
        # final PASS/FAIL receipt is returned directly instead of being lost in
        # process-local background-task state after a Render restart.
        await asyncio.to_thread(_run_acceptance, run_id, app.state)
        result = getattr(app.state, "daytona_acceptance_result", None)
        if not isinstance(result, dict) or result.get("run_id") != run_id:
            result = {"run_id": run_id, "status": "unknown", "error_code": "acceptance_result_unavailable"}
        return JSONResponse(status_code=200, content=result)
