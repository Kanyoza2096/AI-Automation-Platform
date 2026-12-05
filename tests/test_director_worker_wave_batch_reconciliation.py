from types import SimpleNamespace

import pytest

from services.director.orchestration import AdapterRegistry
from services.director.orchestration.runtime import MissionOrchestrationRuntime


class BatchStore:
    def __init__(self, stale, outcomes=None, failing=()):
        self.stale = list(stale)
        self.outcomes = dict(outcomes or {})
        self.failing = set(failing)
        self.version = 0
        self.assess_calls = []
        self.rpc_calls = []

    async def assess_stale_worker_waves(self, **kwargs):
        self.assess_calls.append(kwargs)
        return self.stale[: kwargs["limit"]]

    async def load_snapshot(self, **_kwargs):
        return SimpleNamespace(version=self.version, state_snapshot={})

    async def reconcile_worker_wave_audited(self, **kwargs):
        self.rpc_calls.append(kwargs)
        wave_id = kwargs["wave_id"]
        if wave_id in self.failing:
            raise RuntimeError("rpc unavailable")
        self.version += 1
        recovery = self.outcomes.get(wave_id, "outcome_unknown")
        return {
            "wave_id": wave_id,
            "status": "failed" if recovery == "not_dispatched_closed" else "needs_reconciliation",
            "recovery": recovery,
            "event_id": f"event-{wave_id}",
            "mission_version": self.version,
            "replayed": False,
            "automatic_retry_permitted": False,
        }


def _runtime(store):
    runtime = MissionOrchestrationRuntime(store=store, adapters=AdapterRegistry())

    async def load_snapshot(**_kwargs):
        return SimpleNamespace(version=store.version, state_snapshot={})

    runtime.load_snapshot = load_snapshot
    return runtime


@pytest.mark.asyncio
async def test_batch_reconciles_stale_waves_with_distinct_idempotency_keys():
    store = BatchStore(
        [
            {"wave_id": "wave-closed"},
            {"wave_id": "wave-held"},
        ],
        outcomes={
            "wave-closed": "not_dispatched_closed",
            "wave-held": "outcome_unknown",
        },
    )

    result = await _runtime(store).reconcile_stale_worker_waves(
        mission_id="mission-1",
        workspace_id="workspace-1",
        operator_id="operator-1",
        reason="Review all expired waves",
        idempotency_key="batch-request-123",
        correlation_id="correlation-123",
        max_waves=5,
    )

    assert store.assess_calls == [{
        "workspace_id": "workspace-1",
        "mission_id": "mission-1",
        "limit": 5,
    }]
    assert result["scanned"] == 2
    assert result["attempted"] == 2
    assert result["closed"] == 1
    assert result["held"] == 1
    assert result["failed"] == 0
    assert result["automatic_retry_permitted"] is False
    assert result["execution_authority_changed"] is False
    assert [item["wave_id"] for item in result["waves"]] == ["wave-closed", "wave-held"]
    assert result["waves"][0]["operator_review_required"] is False
    assert result["waves"][1]["operator_review_required"] is True
    assert [call["expected_version"] for call in store.rpc_calls] == [0, 1]
    keys = [call["idempotency_key"] for call in store.rpc_calls]
    assert len(set(keys)) == 2
    assert all(key.startswith("worker-wave-reconciliation:batch-request-123:") for key in keys)
    assert all(len(call["request_fingerprint"]) == 64 for call in store.rpc_calls)
    assert {call["actor_id"] for call in store.rpc_calls} == {"operator-1"}
    assert {call["correlation_id"] for call in store.rpc_calls} == {"correlation-123"}


@pytest.mark.asyncio
async def test_batch_is_noop_when_no_stale_waves_exist():
    store = BatchStore([])

    result = await _runtime(store).reconcile_stale_worker_waves(
        mission_id="mission-1",
        workspace_id="workspace-1",
        operator_id="operator-1",
        reason="No stale waves",
        idempotency_key="batch-request-123",
        correlation_id="correlation-123",
    )

    assert result["scanned"] == 0
    assert result["attempted"] == 0
    assert result["waves"] == []
    assert store.rpc_calls == []


@pytest.mark.asyncio
async def test_batch_continues_after_one_wave_fails():
    store = BatchStore(
        [{"wave_id": "wave-fails"}, {"wave_id": "wave-closed"}],
        outcomes={"wave-closed": "not_dispatched_closed"},
        failing={"wave-fails"},
    )

    result = await _runtime(store).reconcile_stale_worker_waves(
        mission_id="mission-1",
        workspace_id="workspace-1",
        operator_id="operator-1",
        reason="Review all expired waves",
        idempotency_key="batch-request-123",
        correlation_id="correlation-123",
    )

    assert result["failed"] == 1
    assert result["closed"] == 1
    assert result["waves"][0]["recovery"] == "not_reconciled"
    assert result["waves"][0]["error"] == "RuntimeError"
    assert result["waves"][0]["operator_review_required"] is True
    assert result["waves"][1]["recovery"] == "not_dispatched_closed"
    assert result["automatic_retry_permitted"] is False


@pytest.mark.asyncio
async def test_batch_counts_unexpired_lease_as_skipped_not_closed():
    store = BatchStore(
        [{"wave_id": "wave-live"}],
        outcomes={"wave-live": "lease_not_expired"},
    )

    result = await _runtime(store).reconcile_stale_worker_waves(
        mission_id="mission-1",
        workspace_id="workspace-1",
        operator_id="operator-1",
        reason="Review all expired waves",
        idempotency_key="batch-request-123",
        correlation_id="correlation-123",
    )

    assert result["closed"] == 0
    assert result["skipped"] == 1
    assert result["held"] == 0
    assert result["failed"] == 0
    assert result["waves"][0]["recovery"] == "lease_not_expired"


@pytest.mark.asyncio
async def test_batch_rejects_invalid_limit_before_reading_stale_waves():
    store = BatchStore([])

    with pytest.raises(ValueError, match="worker_wave_batch_limit_invalid"):
        await _runtime(store).reconcile_stale_worker_waves(
            mission_id="mission-1",
            workspace_id="workspace-1",
            operator_id="operator-1",
            reason="Review all expired waves",
            idempotency_key="batch-request-123",
            correlation_id="correlation-123",
            max_waves=True,
        )

    assert store.assess_calls == []
