from types import SimpleNamespace

import pytest

from services.director.orchestration.store import (
    MissionRuntimeStore,
    MissionRuntimeStoreError,
)


class FakeRpc:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def rpc(self, name, params):
        self.calls.append((name, params))
        return self

    async def execute(self):
        return self.response


class FakeDirectorStore:
    def __init__(self, response):
        self.supabase = FakeRpc(response)

    async def _execute_with_retry(self, operation, fn):
        return await fn()


@pytest.mark.asyncio
async def test_reconcile_worker_wave_calls_scoped_durable_rpc():
    director_store = FakeDirectorStore(SimpleNamespace(data={
        "wave_id": "wave-123",
        "status": "partial",
        "recovery": "not_dispatched_closed",
        "automatic_retry_permitted": False,
    }))
    store = MissionRuntimeStore(director_store)

    result = await store.reconcile_worker_wave(
        workspace_id="workspace-1",
        mission_id="mission-1",
        wave_id="wave-123",
    )

    assert result["status"] == "partial"
    assert result["automatic_retry_permitted"] is False
    assert director_store.supabase.calls == [(
        "reconcile_director_worker_wave",
        {
            "p_workspace_id": "workspace-1",
            "p_mission_id": "mission-1",
            "p_wave_id": "wave-123",
        },
    )]


@pytest.mark.asyncio
async def test_reconcile_worker_wave_rejects_missing_scope_identity():
    store = MissionRuntimeStore(FakeDirectorStore(SimpleNamespace(data={})))

    with pytest.raises(ValueError, match="worker_wave_reconciliation_identity_required"):
        await store.reconcile_worker_wave(
            workspace_id="",
            mission_id="mission-1",
            wave_id="wave-123",
        )


@pytest.mark.asyncio
async def test_reconcile_worker_wave_fails_closed_without_rpc_acknowledgement():
    store = MissionRuntimeStore(FakeDirectorStore(SimpleNamespace(data=None)))

    with pytest.raises(MissionRuntimeStoreError, match="worker_wave_reconciliation_unacknowledged"):
        await store.reconcile_worker_wave(
            workspace_id="workspace-1",
            mission_id="mission-1",
            wave_id="wave-123",
        )


@pytest.mark.asyncio
async def test_finish_worker_wave_agent_rejects_not_started_transition():
    store = MissionRuntimeStore(FakeDirectorStore(SimpleNamespace(data={})))

    with pytest.raises(ValueError, match="worker_wave_agent_terminal_status_invalid"):
        await store.finish_worker_wave_agent(
            workspace_id="workspace-1",
            mission_id="mission-1",
            wave_id="wave-123",
            agent_id="agent-1",
            status="not_started",
        )



@pytest.mark.asyncio
async def test_audited_reconcile_calls_scoped_rpc_with_operator_provenance():
    director_store = FakeDirectorStore(SimpleNamespace(data={
        "wave_id": "wave-123",
        "status": "needs_reconciliation",
        "recovery": "outcome_unknown",
        "automatic_retry_permitted": False,
    }))
    store = MissionRuntimeStore(director_store)

    result = await store.reconcile_worker_wave_audited(
        workspace_id="workspace-1",
        mission_id="mission-1",
        wave_id="wave-123",
        expected_version=7,
        idempotency_key="worker-wave-reconciliation:key-1",
        request_fingerprint="a" * 64,
        actor_id="operator-1",
        correlation_id="corr-1",
        reason="Adapter outcome is uncertain",
    )

    assert result["recovery"] == "outcome_unknown"
    assert result["automatic_retry_permitted"] is False
    assert director_store.supabase.calls == [(
        "reconcile_director_worker_wave_audited",
        {
            "p_workspace_id": "workspace-1",
            "p_mission_id": "mission-1",
            "p_wave_id": "wave-123",
            "p_expected_version": 7,
            "p_idempotency_key": "worker-wave-reconciliation:key-1",
            "p_request_fingerprint": "a" * 64,
            "p_actor_id": "operator-1",
            "p_correlation_id": "corr-1",
            "p_reason": "Adapter outcome is uncertain",
        },
    )]


@pytest.mark.asyncio
async def test_audited_reconcile_rejects_missing_scope_or_identity():
    store = MissionRuntimeStore(FakeDirectorStore(SimpleNamespace(data={})))
    with pytest.raises(ValueError, match="worker_wave_audited_reconciliation_identity_required"):
        await store.reconcile_worker_wave_audited(
            workspace_id="",
            mission_id="mission-1",
            wave_id="wave-1",
            expected_version=0,
            idempotency_key="key-123456",
            request_fingerprint="a" * 64,
            actor_id="operator-1",
            correlation_id="corr-1",
            reason="review",
        )


@pytest.mark.asyncio
async def test_audited_reconcile_rejects_invalid_version_and_fingerprint():
    store = MissionRuntimeStore(FakeDirectorStore(SimpleNamespace(data={})))
    arguments = {
        "workspace_id": "workspace-1",
        "mission_id": "mission-1",
        "wave_id": "wave-1",
        "expected_version": True,
        "idempotency_key": "key-123456",
        "request_fingerprint": "a" * 64,
        "actor_id": "operator-1",
        "correlation_id": "corr-1",
        "reason": "review",
    }
    with pytest.raises(ValueError, match="worker_wave_audited_reconciliation_version_invalid"):
        await store.reconcile_worker_wave_audited(**arguments)
    arguments["expected_version"] = 0
    arguments["request_fingerprint"] = "not-a-hash"
    with pytest.raises(ValueError, match="worker_wave_audited_reconciliation_fingerprint_invalid"):
        await store.reconcile_worker_wave_audited(**arguments)


@pytest.mark.asyncio
async def test_audited_reconcile_fails_closed_without_rpc_acknowledgement():
    store = MissionRuntimeStore(FakeDirectorStore(SimpleNamespace(data=None)))
    with pytest.raises(MissionRuntimeStoreError, match="worker_wave_audited_reconciliation_unacknowledged"):
        await store.reconcile_worker_wave_audited(
            workspace_id="workspace-1",
            mission_id="mission-1",
            wave_id="wave-1",
            expected_version=0,
            idempotency_key="key-123456",
            request_fingerprint="a" * 64,
            actor_id="operator-1",
            correlation_id="corr-1",
            reason="review",
        )
