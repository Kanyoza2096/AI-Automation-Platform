from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from services import kdo_system_testing_scheduler as scheduler


class FakeWorker:
    def __init__(self) -> None:
        self.config = SimpleNamespace(
            worker_id="test-worker",
            workspace_id="ws-test",
            shutdown_grace_seconds=1,
        )
        self.started = threading.Event()
        self.stopped = threading.Event()

    def run(self):
        self.started.set()
        self.stopped.wait(timeout=2)
        return {"cycles": 1}

    def stop(self) -> None:
        self.stopped.set()

    def status(self):
        return {"cycles": 1}


@pytest.mark.asyncio
async def test_scheduler_stays_disabled_without_explicit_flag(monkeypatch):
    monkeypatch.delenv("KDO_SYSTEM_TESTING_SCHEDULER_ENABLED", raising=False)
    with patch.object(scheduler, "build_worker_from_environment") as build:
        await scheduler.start_system_testing_scheduler()
        build.assert_not_called()
    assert scheduler.system_testing_scheduler_status() == {
        "enabled": False,
        "running": False,
        "state": "stopped",
    }


@pytest.mark.asyncio
async def test_scheduler_runs_worker_inside_app_lifecycle_and_stops_cleanly(monkeypatch):
    monkeypatch.setenv("KDO_SYSTEM_TESTING_SCHEDULER_ENABLED", "true")
    worker = FakeWorker()
    with patch.object(scheduler, "build_worker_from_environment", return_value=worker) as build:
        await scheduler.start_system_testing_scheduler()
        build.assert_called_once_with(enabled_override=True)
        await asyncio.to_thread(worker.started.wait, 1)
        state = scheduler.system_testing_scheduler_status()
        assert state["enabled"] is True
        assert state["running"] is True
        assert state["worker_id"] == "test-worker"

        await scheduler.stop_system_testing_scheduler()

    assert worker.stopped.is_set()
    assert scheduler.system_testing_scheduler_status()["running"] is False


@pytest.mark.asyncio
async def test_scheduler_does_not_start_when_durable_worker_configuration_is_unavailable(monkeypatch):
    monkeypatch.setenv("KDO_SYSTEM_TESTING_SCHEDULER_ENABLED", "true")
    with patch.object(scheduler, "build_worker_from_environment", return_value=None) as build:
        await scheduler.start_system_testing_scheduler()
        build.assert_called_once_with(enabled_override=True)
    assert scheduler.system_testing_scheduler_status()["running"] is False


def test_worker_defaults_to_kdo_default_workspace_and_instance_scoped_identity(monkeypatch):
    from services.kdo_system_testing_worker import build_worker_from_environment

    class DurableEngine:
        def persistence_posture(self):
            return {"deployment_ready": True}

    monkeypatch.delenv("KDO_SYSTEM_TESTING_WORKER_WORKSPACE_ID", raising=False)
    monkeypatch.delenv("KDO_SYSTEM_TESTING_WORKER_TENANT_ID", raising=False)
    monkeypatch.delenv("KDO_SYSTEM_TESTING_WORKER_ID", raising=False)
    monkeypatch.setenv("DEFAULT_WORKSPACE_ID", "ws-kdo-default")
    worker = build_worker_from_environment(DurableEngine(), enabled_override=True)

    assert worker is not None
    assert worker.config.workspace_id == "ws-kdo-default"
    assert worker.config.tenant_id == "ws-kdo-default"
    assert worker.config.worker_id.startswith("kdo-system-testing-worker-")
