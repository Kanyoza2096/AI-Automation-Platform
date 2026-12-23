"""Adapter-timeout containment for the bounded worker wave.

The wave passes its effective timeout to ``runtime.execute_agent``. This suite
proves the executor also bounds the *await* itself, and that a timeout or
cancellation is persisted as uncertainty: never success, never an automatic
retry, and never cleared by a lease expiry.
"""
import asyncio
from types import SimpleNamespace

import pytest

from services.director.orchestration import worker_loop
from services.director.orchestration.worker_loop import run_spawned_wave


class FakeStore:
    def __init__(self):
        self.replay = False
        self.wave_detail = None
        self.admissions = []
        self.finishes = []
        self.finalized_summary = None

    async def admit_worker_wave(self, **kwargs):
        self.admissions.append(kwargs)
        return {
            "wave_id": "wave-1",
            "status": "completed" if self.replay else "admitted",
            "replayed": self.replay,
        }

    async def find_worker_wave_by_idempotency_key(self, **kwargs):
        return {"wave_id": "wave-1"} if self.replay else None

    async def get_worker_wave(self, **kwargs):
        return self.wave_detail

    async def claim_worker_wave_agent(self, **kwargs):
        return {"claimed": True, "status": "dispatching"}

    async def finish_worker_wave_agent(self, *, agent_id, status, result_summary=None,
                                       stop_reason=None, **kwargs):
        already = any(item["agent_id"] == agent_id for item in self.finishes)
        self.finishes.append({
            "agent_id": agent_id,
            "status": status,
            "result_summary": dict(result_summary or {}),
            "stop_reason": stop_reason,
        })
        # Mirrors the SQL guard: only a still-dispatching row is updated. A
        # lease-expiry reconciliation that already moved the row returns False.
        return {"updated": not already, "status": status}

    async def finalize_worker_wave(self, *, result_summary=None, **kwargs):
        self.finalized_summary = dict(result_summary or {})
        statuses = [item["status"] for item in self.finishes]
        if "outcome_unknown" in statuses:
            status = "needs_reconciliation"
        elif statuses and all(item == "completed" for item in statuses):
            status = "completed"
        else:
            status = "partial"
        return {"status": status}


class FakeRuntime:
    def __init__(self, agent_ids=("a",)):
        self.statuses = {agent_id: "spawned" for agent_id in agent_ids}
        self.task_ids = [f"task-{agent_id}" for agent_id in agent_ids]
        self.version = 1
        self.invocations = []
        self.agent_status_calls = []
        self.store = FakeStore()

    @staticmethod
    def _bounded_input_mapping(values):
        return dict(values or {})

    async def ensure_task_dependencies_ready(self, *, mission_id, workspace_id, task_id):
        return None

    async def load_snapshot(self, *, mission_id, workspace_id):
        return SimpleNamespace(
            state_snapshot={"agents": {
                agent_id: {
                    "status": status,
                    "task_id": f"task-{agent_id}",
                    "engine_id": "content_drafting",
                    "capability": "content.draft_text",
                    "estimated_tokens": 1500,
                }
                for agent_id, status in self.statuses.items()
            }},
            task_ids=self.task_ids,
            version=self.version,
        )

    async def update_agent_status(self, *, mission_id, workspace_id, agent_id, status,
                                  idempotency_key, correlation_id, reason=None,
                                  director_id="director", claim=False):
        self.agent_status_calls.append({
            "agent_id": agent_id,
            "status": status,
            "idempotency_key": idempotency_key,
            "reason": reason,
        })
        self.statuses[agent_id] = status
        return await self.load_snapshot(mission_id=mission_id, workspace_id=workspace_id)

    async def execute_agent(self, **kwargs):  # pragma: no cover - replaced in tests
        raise AssertionError("test must install an execute_agent handler")


def _install(runtime, handler):
    async def wrapped(**kwargs):
        runtime.invocations.append(kwargs)
        runtime.statuses[kwargs["agent_id"]] = "running"
        return await handler(**kwargs)

    runtime.execute_agent = wrapped


async def _run(runtime, mission_id, *, timeout_seconds):
    return await run_spawned_wave(
        runtime,
        mission_id=mission_id,
        workspace_id="workspace-timeout",
        agent_ids=["a"],
        objectives={"a": "draft a post"},
        idempotency_prefix=f"worker-{mission_id}",
        correlation_id=f"correlation-{mission_id}",
        timeout_seconds=timeout_seconds,
    )


def _fast_guard(monkeypatch, seconds=0.05):
    monkeypatch.setattr(worker_loop, "EXECUTION_GUARD_GRACE_SECONDS", seconds)


async def test_never_resolving_adapter_is_bounded_and_recorded_unknown(monkeypatch):
    _fast_guard(monkeypatch)
    runtime = FakeRuntime()
    never = asyncio.Event()

    async def handler(**kwargs):
        await never.wait()

    _install(runtime, handler)

    result = await asyncio.wait_for(_run(runtime, "m-never", timeout_seconds=0.05), timeout=3)

    assert result["status"] == "needs_reconciliation"
    assert result["results"][0]["status"] == "timeout"
    assert len(runtime.invocations) == 1
    assert runtime.store.finishes[0]["status"] == "outcome_unknown"
    assert runtime.store.finishes[0]["stop_reason"] == (
        "adapter_timeout_outcome_requires_reconciliation"
    )
    assert runtime.statuses["a"] == "outcome_unknown"


async def test_timeout_receipt_is_explicit_and_never_success(monkeypatch):
    _fast_guard(monkeypatch)
    runtime = FakeRuntime()

    async def handler(**kwargs):
        await asyncio.Event().wait()

    _install(runtime, handler)

    result = await _run(runtime, "m-receipt", timeout_seconds=0.05)

    summary = runtime.store.finishes[0]["result_summary"]
    assert summary["status"] == "timeout"
    assert summary["reason"] == "worker_run_timeout"
    assert summary["reconciliation_required"] is True
    assert summary["automatic_retry_permitted"] is False
    assert summary["timeout_seconds"] == pytest.approx(0.05)
    assert result["results"][0]["reconciliation_required"] is True
    assert result["results"][0]["automatic_retry_permitted"] is False
    assert "completed" not in {item["status"] for item in runtime.store.finishes}


async def test_slow_provider_is_not_relabelled_success(monkeypatch):
    _fast_guard(monkeypatch)
    runtime = FakeRuntime()

    async def handler(**kwargs):
        await asyncio.sleep(1.0)
        return SimpleNamespace(status="completed", summary="too late", confidence=0.9,
                               evidence=[], limitations=[])

    _install(runtime, handler)

    result = await _run(runtime, "m-slow", timeout_seconds=0.05)

    assert result["results"][0]["status"] == "timeout"
    assert runtime.store.finishes[0]["status"] == "outcome_unknown"
    assert len(runtime.invocations) == 1


async def test_outer_cancellation_persists_uncertainty_and_propagates(monkeypatch):
    _fast_guard(monkeypatch, 10.0)
    runtime = FakeRuntime()
    started = asyncio.Event()
    never = asyncio.Event()

    async def handler(**kwargs):
        started.set()
        await never.wait()

    _install(runtime, handler)

    task = asyncio.create_task(_run(runtime, "m-cancel", timeout_seconds=10))
    await started.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()
    assert len(runtime.invocations) == 1
    cancelled = [item for item in runtime.store.finishes if item["status"] == "outcome_unknown"]
    assert cancelled and cancelled[0]["stop_reason"] == (
        "worker_run_cancelled_outcome_requires_reconciliation"
    )
    assert cancelled[0]["result_summary"]["status"] == "cancelled"
    assert runtime.statuses["a"] == "outcome_unknown"
    assert not any(item["status"] == "completed" for item in runtime.store.finishes)


async def test_lease_expiry_does_not_clear_uncertainty(monkeypatch):
    _fast_guard(monkeypatch)
    runtime = FakeRuntime()

    async def handler(**kwargs):
        await asyncio.Event().wait()

    _install(runtime, handler)

    # A prior reconciliation already moved the durable row, so the finish RPC
    # cannot update it. The executor must still report uncertainty, not success.
    runtime.store.finishes.append({
        "agent_id": "a", "status": "not_started",
        "result_summary": {}, "stop_reason": "lease_expired_before_durable_dispatch_claim",
    })

    result = await _run(runtime, "m-expired", timeout_seconds=0.05)

    assert result["results"][0]["status"] == "timeout"
    assert result["status"] == "needs_reconciliation"
    last = runtime.store.finishes[-1]
    assert last["status"] == "outcome_unknown"
    assert last["result_summary"]["reconciliation_required"] is True
    assert runtime.statuses["a"] == "outcome_unknown"


async def test_replay_after_timeout_does_not_invoke_adapter_again(monkeypatch):
    _fast_guard(monkeypatch)
    runtime = FakeRuntime()

    async def handler(**kwargs):
        await asyncio.Event().wait()

    _install(runtime, handler)

    first = await _run(runtime, "m-replay", timeout_seconds=0.05)
    assert len(runtime.invocations) == 1
    persisted = runtime.store.finalized_summary

    runtime.store.replay = True
    runtime.store.wave_detail = {
        "status": "needs_reconciliation",
        "selected_agent_ids": ["a"],
        "result_summary": persisted,
    }

    second = await _run(runtime, "m-replay", timeout_seconds=0.05)

    assert second["replayed"] is True
    assert second["status"] == "needs_reconciliation"
    assert second["results"] == first["results"]
    assert len(runtime.invocations) == 1
    # No second finish call: a replay reads the durable receipt.
    assert len(runtime.store.finishes) == 1


async def test_repeated_uncertainty_persistence_is_idempotent():
    runtime = FakeRuntime()
    runtime.statuses["a"] = "running"

    kwargs = dict(
        mission_id="m-idempotent",
        workspace_id="workspace-timeout",
        wave_id="wave-1",
        agent_id="a",
        agent_idempotency_prefix="wave:wave-1:abc",
        correlation_id="correlation-idempotent",
        director_id="director",
        stop_reason="adapter_timeout_outcome_requires_reconciliation",
        result_summary={"status": "timeout", "reconciliation_required": True},
    )

    await worker_loop._record_agent_outcome_unknown(runtime, **kwargs)
    await worker_loop._record_agent_outcome_unknown(runtime, **kwargs)

    assert [item["status"] for item in runtime.store.finishes] == [
        "outcome_unknown", "outcome_unknown",
    ]
    # The second pass sees the agent is no longer running and does not append a
    # second lifecycle event.
    assert len(runtime.agent_status_calls) == 1
    assert runtime.agent_status_calls[0]["status"] == "outcome_unknown"
    assert runtime.statuses["a"] == "outcome_unknown"


async def test_spawned_agent_is_not_advanced_by_uncertainty_helper():
    runtime = FakeRuntime()
    runtime.statuses["a"] = "spawned"

    await worker_loop._record_agent_outcome_unknown(
        runtime,
        mission_id="m-spawned",
        workspace_id="workspace-timeout",
        wave_id="wave-1",
        agent_id="a",
        agent_idempotency_prefix="wave:wave-1:def",
        correlation_id="correlation-spawned",
        director_id="director",
        stop_reason="adapter_timeout_outcome_requires_reconciliation",
        result_summary={"status": "timeout"},
    )

    # A spawned agent proves no adapter was invoked; the wave receipt is still
    # uncertain but the mission lifecycle is not falsely advanced.
    assert runtime.store.finishes[0]["status"] == "outcome_unknown"
    assert runtime.agent_status_calls == []
    assert runtime.statuses["a"] == "spawned"


async def test_completed_adapter_still_records_success(monkeypatch):
    _fast_guard(monkeypatch)
    runtime = FakeRuntime()

    async def handler(**kwargs):
        runtime.statuses[kwargs["agent_id"]] = "completed"
        return SimpleNamespace(status="completed", summary="draft", confidence=0.8,
                               evidence=[{"ref": "e"}], limitations=[])

    _install(runtime, handler)

    result = await _run(runtime, "m-success", timeout_seconds=1.0)

    assert result["status"] == "completed"
    assert result["results"][0]["status"] == "completed"
    assert runtime.store.finishes[0]["status"] == "completed"
    assert runtime.statuses["a"] == "completed"
