"""Fail-closed posture tests for ephemeral deployment storage."""
from __future__ import annotations

import pytest

from services.kdo_system_testing_engine import (
    KdoSystemTestingEngine,
    SystemTestingEnvironmentError,
    TestingPrincipal,
    create_engine_from_environment,
)


def _operator() -> TestingPrincipal:
    return TestingPrincipal(
        tenant_id="tenant-storage",
        workspace_id="workspace-storage",
        actor_id="operator-storage",
        role="operator",
    )


def test_environment_factory_marks_default_temp_store_ephemeral(monkeypatch, tmp_path):
    monkeypatch.delenv("KDO_SYSTEM_TESTING_DB_PATH", raising=False)
    monkeypatch.delenv("KDO_SYSTEM_TESTING_STORAGE_DURABLE", raising=False)
    monkeypatch.setenv("KDO_SYSTEM_TESTING_ENABLED", "true")
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    engine = create_engine_from_environment()
    assert engine is not None
    try:
        assert engine.durable_storage is False
        health = engine.health(_operator())
        assert health["status"] == "degraded"
        assert health["storage"] == {
            "durable": False,
            "queue_execution_enabled": False,
            "certification_enabled": False,
            "adapter": "sqlite_local",
            "mode": "ephemeral_read_only",
        }
        diagnostics = engine.run_diagnostics(_operator())
        storage_check = next(
            check for check in diagnostics["checks"] if check["check"] == "storage_posture"
        )
        assert storage_check["status"] == "blocked"
        assert diagnostics["summary"]["blocked"] == 1
    finally:
        engine.close()


def test_explicit_durable_store_acknowledgement_enables_queue(monkeypatch, tmp_path):
    db_path = tmp_path / "durable.db"
    monkeypatch.setenv("KDO_SYSTEM_TESTING_DB_PATH", str(db_path))
    monkeypatch.setenv("KDO_SYSTEM_TESTING_STORAGE_DURABLE", "true")
    monkeypatch.setenv("KDO_SYSTEM_TESTING_ENABLED", "true")

    engine = create_engine_from_environment()
    assert engine is not None
    try:
        assert engine.durable_storage is True
        queued = engine.enqueue_run(
            _operator(),
            test_ids=["catalog.uniqueness"],
            idempotency_key="durable-storage-test",
        )
        assert queued["run"]["run_id"]
    finally:
        engine.close()


@pytest.mark.parametrize("operation", ["enqueue", "certify", "recover"])
def test_ephemeral_store_blocks_unattended_operations(operation):
    engine = KdoSystemTestingEngine(
        db_path=":memory:",
        environment="production",
        durable_storage=False,
    )
    try:
        with pytest.raises(SystemTestingEnvironmentError, match="ephemeral_storage"):
            if operation == "enqueue":
                engine.enqueue_run(
                    _operator(),
                    test_ids=["catalog.uniqueness"],
                    idempotency_key="ephemeral-storage-test",
                )
            elif operation == "certify":
                engine.certify(_operator())
            else:
                engine.recover(_operator())
    finally:
        engine.close()


def test_explicit_durable_storage_defaults_on_for_direct_test_engines(tmp_path):
    engine = KdoSystemTestingEngine(
        db_path=str(tmp_path / "engine.db"),
        environment="staging",
        allow_mutation=False,
    )
    try:
        assert engine.durable_storage is True
        assert engine.health(_operator())["storage"]["mode"] == "operator_configured_durable"
    finally:
        engine.close()
