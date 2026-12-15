"""PostgreSQL parity tests. Skipped unless KDO_ST_DSN points at a migrated DB."""
from __future__ import annotations

import os
import threading
import time
import uuid

import psycopg
import pytest

from services.kdo_system_testing_engine import (
    KdoSystemTestingEngine,
    SystemTestingConflict,
    SystemTestingNotFound,
    TestingPrincipal,
    create_engine_from_environment,
)
from services.kdo_system_testing_store import PostgresTestingStore, StoreUnavailable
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


def _schedule(store, *, schedule_id, tenant_id, workspace_id, interval=60, next_run_at=0):
    return store.upsert_schedule(
        schedule_id=schedule_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        suite="local_contract",
        mode="read_only",
        test_ids=["catalog.uniqueness"],
        interval_seconds=interval,
        enabled=True,
        next_run_at=next_run_at,
        created_by="pg-test",
    )


def test_schedule_lifecycle_create_update_claim_pause_resume_delete():
    store = _store()
    principal = _scope()
    schedule_id = f"sched-{uuid.uuid4().hex}"
    created = _schedule(
        store,
        schedule_id=schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
    )
    assert created["schedule_id"] == schedule_id
    assert [item["schedule_id"] for item in store.list_schedules(
        tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
    )] == [schedule_id]

    updated = _schedule(
        store,
        schedule_id=schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        interval=120,
    )
    assert updated["interval_seconds"] == 120

    store.set_schedule_enabled(
        schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        enabled=False,
    )
    assert store.claim_due_schedules(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        now=1000.0,
    ) == []

    store.set_schedule_enabled(
        schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        enabled=True,
    )
    claimed = store.claim_due_schedules(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        now=1000.0,
    )
    assert len(claimed) == 1
    assert claimed[0]["claimed_for"] == 0.0
    assert claimed[0]["next_run_at"] == 1120.0

    dispatched = store.mark_schedule_dispatched(
        schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        run_id="run-dispatch",
    )
    assert dispatched["last_run_id"] == "run-dispatch"

    deferred = store.defer_schedule(
        schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        next_run_at=2000.0,
    )
    assert deferred["next_run_at"] == 2000.0
    reclaimed = store.claim_due_schedules(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        now=3000.0,
    )
    assert reclaimed[0]["claimed_for"] == 2000.0

    assert store.delete_schedule(
        schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
    ) is True
    assert store.list_schedules(
        tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
    ) == []


def test_schedule_tenant_and_workspace_isolation_at_store_level():
    store = _store()
    tenant_a = "pg-tenant-a"
    tenant_b = "pg-tenant-b"
    workspace = f"shared-ws-{uuid.uuid4().hex[:8]}"
    schedule_id = f"sched-{uuid.uuid4().hex}"

    _schedule(store, schedule_id=schedule_id, tenant_id=tenant_a, workspace_id=workspace)
    with pytest.raises(StoreUnavailable, match="schedule_scope_mismatch"):
        _schedule(store, schedule_id=schedule_id, tenant_id=tenant_b, workspace_id=workspace)
    with pytest.raises(StoreUnavailable, match="schedule_not_found"):
        store.get_schedule(schedule_id, tenant_id=tenant_b, workspace_id=workspace)
    with pytest.raises(StoreUnavailable, match="schedule_not_found"):
        store.set_schedule_enabled(
            schedule_id, tenant_id=tenant_a, workspace_id=workspace + "-other", enabled=False
        )
    assert store.delete_schedule(
        schedule_id, tenant_id=tenant_b, workspace_id=workspace
    ) is False
    assert store.claim_due_schedules(
        tenant_id=tenant_b, workspace_id=workspace, now=1000.0
    ) == []


def test_schedule_concurrent_claim_uses_skip_locked():
    store = _store()
    principal = _scope()
    schedule_id = f"sched-{uuid.uuid4().hex}"
    _schedule(
        store,
        schedule_id=schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        interval=60,
    )
    barrier = threading.Barrier(2)
    results: list[list[dict]] = []
    errors: list[BaseException] = []

    def claim() -> None:
        try:
            barrier.wait(timeout=10)
            results.append(
                store.claim_due_schedules(
                    tenant_id=principal.tenant_id,
                    workspace_id=principal.workspace_id,
                    now=1000.0,
                )
            )
        except BaseException as exc:  # pragma: no cover - thread transport
            errors.append(exc)

    threads = [threading.Thread(target=claim) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)
    assert not errors
    assert sum(len(item) for item in results) == 1
    assert [row["schedule_id"] for item in results for row in item] == [schedule_id]


def test_schedule_and_queue_survive_store_restart():
    principal = _scope()
    schedule_id = f"sched-{uuid.uuid4().hex}"
    first = _store()
    _schedule(
        first,
        schedule_id=schedule_id,
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
    )
    first.close()

    second = _store()
    schedules = second.list_schedules(
        tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
    )
    assert [item["schedule_id"] for item in schedules] == [schedule_id]
    claimed = second.claim_due_schedules(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        now=1000.0,
    )
    assert [item["schedule_id"] for item in claimed] == [schedule_id]


def test_migration_230_schedule_table_index_and_rls():
    store = _store()
    probe = store.probe()
    assert probe["reachable"] is True
    assert probe["migrations_applied"] is True
    assert probe["missing_schema"] == []
    assert probe["missing_triggers"] == []
    assert probe["missing_indexes"] == []
    assert probe["rls_disabled"] == []
    with psycopg.connect(DSN, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT to_regclass('public.kdo_system_testing_schedules')"
            )
            assert cur.fetchone()[0] is not None
            cur.execute(
                """SELECT column_name FROM information_schema.columns
                   WHERE table_schema='public'
                     AND table_name='kdo_system_testing_schedules'"""
            )
            columns = {row[0] for row in cur.fetchall()}
            assert {
                "schedule_id", "tenant_id", "workspace_id", "suite", "mode",
                "test_ids", "interval_seconds", "enabled", "next_run_at",
                "last_run_at", "last_run_id", "created_by",
            } <= columns
            cur.execute(
                """SELECT indexname FROM pg_indexes
                   WHERE schemaname='public'
                     AND tablename='kdo_system_testing_schedules'"""
            )
            assert "idx_kdo_st_schedules_due" in {row[0] for row in cur.fetchall()}
            cur.execute(
                """SELECT relname, relrowsecurity FROM pg_class
                   WHERE relname = ANY(%s)""",
                ([
                    "kdo_system_testing_evidence",
                    "kdo_system_testing_runs",
                    "kdo_system_testing_worker_control",
                    "kdo_system_testing_notifications",
                    "kdo_system_testing_schedules",
                ],),
            )
            assert all(row[1] is True for row in cur.fetchall())


def test_supabase_role_grants_are_least_privilege_when_roles_exist():
    _store()
    with psycopg.connect(DSN, connect_timeout=5) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('anon','authenticated','service_role')")
            roles = {row[0] for row in cur.fetchall()}
            if not roles:
                pytest.skip("supabase_roles_not_present")
            cur.execute(
                """SELECT grantee, table_name, privilege_type
                   FROM information_schema.role_table_grants
                   WHERE table_schema='public'
                     AND table_name LIKE 'kdo_system_testing_%%'
                     AND grantee IN ('anon','authenticated','service_role')"""
            )
            grants = {(row[0], row[1], row[2]) for row in cur.fetchall()}
            assert not any(grantee in {"anon", "authenticated"} for grantee, _, _ in grants)
            if "service_role" in roles:
                assert ("service_role", "kdo_system_testing_evidence", "SELECT") in grants
                assert ("service_role", "kdo_system_testing_evidence", "INSERT") in grants
                assert ("service_role", "kdo_system_testing_evidence", "UPDATE") not in grants
                assert ("service_role", "kdo_system_testing_evidence", "DELETE") not in grants


def test_worker_control_is_scoped_and_audited_on_postgres():
    engine = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    principal = _scope()
    other = TestingPrincipal(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id + "-other",
        actor_id="other-operator",
        role="operator",
    )
    try:
        paused = engine.pause_worker(principal, reason="maintenance")
        assert paused["paused"] is True
        assert paused["paused_by"] == principal.actor_id
        assert engine.worker_state(principal)["paused"] is True
        assert engine.worker_state(other)["paused"] is False

        resumed = engine.resume_worker(principal)
        assert resumed["paused"] is False
        assert engine.worker_state(principal)["paused"] is False
        events = [
            item["event_type"]
            for item in engine.list_evidence(principal, run_id="worker-control")
        ]
        assert events.count("worker_paused") == 1
        assert events.count("worker_resumed") == 1
    finally:
        engine.close()


def test_schedule_dispatch_pause_and_resume_on_postgres():
    engine = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    principal = _scope()
    schedule = engine.upsert_schedule(principal, interval_seconds=60, start_at=0)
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
        engine.pause_worker(principal, reason="maintenance")
        worker.tick()
        assert worker.status()["stats"]["schedules_dispatched"] == 0
        assert engine.worker_state(principal)["paused"] is True

        engine.resume_worker(principal)
        worker.tick()
        deadline = time.time() + 20
        while time.time() < deadline and worker.status()["active_runs"]:
            time.sleep(0.02)
        assert worker.status()["stats"]["schedules_dispatched"] == 1
        schedule_row = engine.store.get_schedule(
            schedule["schedule_id"],
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
        )
        assert schedule_row["last_run_id"]
        assert engine.get_run(principal, schedule_row["last_run_id"])["status"] == "succeeded"
    finally:
        engine.close()


def test_two_workers_claim_each_run_once_on_postgres():
    principal = _scope()
    engines = [
        KdoSystemTestingEngine(
            store=_store(),
            environment="staging",
            sandbox_root=f"/tmp/kdo-pg-test-sandbox-{index}",
        )
        for index in range(2)
    ]
    workers = [
        KdoSystemTestingWorker(
            engine,
            WorkerConfig(
                tenant_id=principal.tenant_id,
                workspace_id=principal.workspace_id,
                worker_id=f"pg-worker-{index}",
                concurrency=1,
                poll_interval_seconds=0.02,
            ),
        )
        for index, engine in enumerate(engines)
    ]
    try:
        run_ids = [
            engines[0].enqueue_run(
                principal,
                test_ids=["catalog.uniqueness"],
                idempotency_key=f"multi-{uuid.uuid4().hex}",
            )["run"]["run_id"]
            for _ in range(2)
        ]
        barrier = threading.Barrier(2)

        def tick(worker):
            barrier.wait(timeout=10)
            worker.tick()

        threads = [threading.Thread(target=tick, args=(worker,)) for worker in workers]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        deadline = time.time() + 20
        while time.time() < deadline and any(worker.status()["active_runs"] for worker in workers):
            time.sleep(0.02)
        assert sum(worker.status()["stats"]["succeeded"] for worker in workers) == 2
        for run_id in run_ids:
            assert engines[0].get_run(principal, run_id)["status"] == "succeeded"
            assert engines[0].get_run(principal, run_id)["attempts"] == 1
    finally:
        for engine in engines:
            engine.close()


def test_live_postgres_registry_adapter_uses_configured_database(monkeypatch):
    from services.kdo_system_testing_registry import run_adapter

    monkeypatch.setenv("KDO_SYSTEM_TESTING_LIVE_PROBES", "true")
    monkeypatch.setenv("KDO_ENVIRONMENT", "staging")
    monkeypatch.setenv("KDO_SYSTEM_TESTING_LIVE_DATABASE_URL", DSN)
    monkeypatch.delenv("KDO_SYSTEM_TESTING_ALLOW_PRODUCTION_READONLY", raising=False)
    result = run_adapter("database.postgres_live")
    assert result["status"] == "passed"
    assert result["evidence"]["reachable"] is True
    assert result["evidence"]["migrations_applied"] is True
    assert result["evidence"]["evidence_chain_valid"] is True
    assert DSN not in str(result)


def test_live_registry_adapter_blocks_production_without_explicit_readonly_opt_in(monkeypatch):
    from services.kdo_system_testing_registry import run_adapter

    monkeypatch.setenv("KDO_SYSTEM_TESTING_LIVE_PROBES", "true")
    monkeypatch.setenv("KDO_ENVIRONMENT", "production")
    monkeypatch.setenv("KDO_SYSTEM_TESTING_LIVE_DATABASE_URL", DSN)
    monkeypatch.delenv("KDO_SYSTEM_TESTING_ALLOW_PRODUCTION_READONLY", raising=False)
    result = run_adapter("database.postgres_live")
    assert result["status"] == "blocked"
    assert result["detail"] == "live_probe_blocked_in_production"


def test_engine_factory_selects_postgres_from_kdo_st_dsn(monkeypatch):
    monkeypatch.setenv("KDO_SYSTEM_TESTING_ENABLED", "true")
    monkeypatch.setenv("KDO_SYSTEM_TESTING_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("KDO_ST_DSN", DSN)
    for key in ("KDO_SYSTEM_TESTING_DATABASE_URL", "DATABASE_URL", "SUPABASE_DB_URL"):
        monkeypatch.delenv(key, raising=False)
    engine = create_engine_from_environment()
    assert engine is not None
    try:
        assert engine.persistence_posture()["adapter"] == "postgres"
        assert engine.persistence_posture()["deployment_ready"] is True
        assert engine.persistence_readiness()["ready"] is True
    finally:
        engine.close()


def test_queue_idempotency_survives_engine_restart():
    principal = _scope()
    key = f"restart-{uuid.uuid4().hex}"
    first = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    try:
        run = first.enqueue_run(
            principal,
            test_ids=["catalog.uniqueness"],
            idempotency_key=key,
        )["run"]
        run_id = run["run_id"]
    finally:
        first.close()

    second = KdoSystemTestingEngine(
        store=_store(), environment="staging", sandbox_root="/tmp/kdo-pg-test-sandbox"
    )
    try:
        replay = second.enqueue_run(
            principal,
            test_ids=["catalog.uniqueness"],
            idempotency_key=key,
        )["run"]
        assert replay["run_id"] == run_id
        assert second.queue.counts(
            tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
        )["pending"] == 1
    finally:
        second.close()
