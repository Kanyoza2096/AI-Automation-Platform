"""PostgreSQL parity tests. Skipped unless KDO_ST_DSN points at a migrated DB."""
from __future__ import annotations

import os
import time
import uuid

import pytest

from services.kdo_system_testing_engine import (
    KdoSystemTestingEngine,
    SystemTestingConflict,
    SystemTestingNotFound,
    TestingPrincipal,
)
from services.kdo_system_testing_store import PostgresTestingStore
from services.kdo_system_testing_worker import KdoSystemTestingWorker, WorkerConfig

DSN = os.getenv("KDO_ST_DSN", "").strip()


def _store() -> PostgresTestingStore:
    store = PostgresTestingStore(DSN)
    probe = store.probe()
    if not (probe.get("reachable") and probe.get("migrations_applied")):
        pytest.skip(f"postgres_store_not_ready: {probe}")
    return store


def _scope() -> TestingPrincipal:
    return TestingPrincipal(
        tenant_id="pg-tenant",
        workspace_id=f"pg-ws-{uuid.uuid4().hex[:12]}",
        actor_id="pg-operator",
        role="operator",
    )


pytestmark = pytest.mark.skipif(not DSN, reason="KDO_ST_DSN not configured")


def test_probe_reports_migrated_tables():
    store = _store()
    probe = store.probe()
    assert probe["reachable"] is True
    assert probe["migrations_applied"] is True
    assert probe["missing_tables"] == []


def test_evidence_chain_and_cross_workspace_hidden():
    engine = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    principal = _scope()
    record = engine.evidence.append(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        run_id="run-pg",
        event_type="probe",
        payload={"ok": True},
    )
    chain = engine.evidence.verify_chain(
        tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
    )
    assert chain["valid"] is True
    with pytest.raises(SystemTestingNotFound):
        engine.evidence.get(
            record["evidence_id"],
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id + "-other",
        )
    engine.close()


def test_queue_idempotency_lease_recovery_and_terminal_conflict():
    engine = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    principal = _scope()
    key = f"pg-idem-{uuid.uuid4().hex}"
    first = engine.queue.enqueue(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        mode="read_only",
        test_ids=["catalog.uniqueness"],
        idempotency_key=key,
        actor_id=principal.actor_id,
    )
    second = engine.queue.enqueue(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        mode="read_only",
        test_ids=["catalog.uniqueness"],
        idempotency_key=key,
        actor_id=principal.actor_id,
    )
    assert first["run_id"] == second["run_id"]
    assert second["idempotent_replay"] is True

    claimed = engine.queue.claim(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="pg-worker",
        lease_seconds=0,
        run_id=first["run_id"],
    )
    assert claimed["status"] == "running"
    recovered = engine.queue.recover_expired(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        now=time.time() + 0.01,
    )
    assert recovered[0]["status"] == "retry_due"
    time.sleep(0.02)

    engine.queue.claim(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="pg-worker",
        lease_seconds=60,
        run_id=first["run_id"],
    )
    engine.queue.complete(
        first["run_id"],
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="pg-worker",
        result={"ok": True},
    )
    with pytest.raises(SystemTestingConflict):
        engine.queue.complete(
            first["run_id"],
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            worker_id="pg-worker",
            result={"ok": True},
        )
    engine.close()


def test_schedule_roundtrip_is_workspace_scoped():
    engine = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    principal = _scope()
    other = TestingPrincipal(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id + "-other",
        actor_id="other",
        role="operator",
    )
    schedule = engine.upsert_schedule(principal, interval_seconds=60, start_at=0)
    assert engine.list_schedules(other) == []
    due = engine.claim_due_schedules(principal)
    assert due and due[0]["schedule_id"] == schedule["schedule_id"]
    updated = engine.list_schedules(principal)[0]
    assert updated["next_run_at"] > due[0]["claimed_for"]
    engine.close()


def test_worker_executes_queued_run_on_postgres():
    engine = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    principal = _scope()
    run = engine.enqueue_run(principal, test_ids=["catalog.uniqueness"])["run"]
    worker = KdoSystemTestingWorker(
        engine,
        WorkerConfig(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            concurrency=1,
            poll_interval_seconds=0.02,
        ),
    )
    try:
        worker.tick()
        deadline = time.time() + 20
        while time.time() < deadline and worker.status()["active_runs"]:
            time.sleep(0.02)
        assert worker.status()["stats"]["succeeded"] == 1
        assert engine.get_run(principal, run["run_id"])["status"] == "succeeded"
        assert engine.list_notifications(principal)
    finally:
        engine.close()
