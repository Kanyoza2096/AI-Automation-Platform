"""Bounded workspace runtime cache regression tests."""
from __future__ import annotations

import threading

import pytest

from services.v71_13_production_runtime_convergence import ProductionRuntimeConvergence


class _Runtime:
    def __init__(self):
        self.active_run_ids = set()


class _Harness(ProductionRuntimeConvergence):
    def __init__(self, **kwargs):
        super().__init__(container=object(), **kwargs)

    def _create_workspace_runtime(self, ws):
        return {"workspace_id": ws, "durable_runtime": _Runtime()}


def test_workspace_cache_evicts_idle_lru():
    runtime = _Harness(max_workspaces=2, workspace_ttl_seconds=0)
    runtime.workspace_runtime("ws-1")
    runtime.workspace_runtime("ws-2")
    runtime.workspace_runtime("ws-3")
    assert set(runtime._workspaces) == {"ws-2", "ws-3"}


def test_workspace_cache_fails_closed_when_all_workspaces_are_active():
    runtime = _Harness(max_workspaces=2, workspace_ttl_seconds=0)
    first = runtime.workspace_runtime("ws-1")
    second = runtime.workspace_runtime("ws-2")
    first["durable_runtime"].active_run_ids.add("run-1")
    second["durable_runtime"].active_run_ids.add("run-2")
    with pytest.raises(RuntimeError, match="workspace_runtime_capacity_exceeded"):
        runtime.workspace_runtime("ws-3")


def test_workspace_cache_is_concurrency_safe():
    runtime = _Harness(max_workspaces=4, workspace_ttl_seconds=0)
    errors = []

    def create(index):
        try:
            runtime.workspace_runtime(f"ws-{index}")
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=create, args=(i,)) for i in range(40)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(runtime._workspaces) <= 4
