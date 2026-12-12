"""Deterministic contract tests for the KDO System Testing Engine."""
from __future__ import annotations

import hashlib
import hmac
import time
import uuid

import pytest

from services.kdo_system_testing_engine import (
    MODE_READ_ONLY,
    MODE_STAGING_MUTATION,
    DURABLE_PERSISTENCE_ENV,
    KdoSystemTestingEngine,
    SystemTestingAuthorizationError,
    SystemTestingConflict,
    SystemTestingEnvironmentError,
    SystemTestingNotFound,
    SystemTestingSandboxError,
    SystemTestingUnavailableError,
    TestingPrincipal,
    create_engine_from_environment,
)
from services.kdo_system_testing_mcp_adapter import KdoSystemTestingMcpAdapter


@pytest.fixture
def engine(tmp_path):
    instance = KdoSystemTestingEngine(
        db_path=str(tmp_path / "engine.db"),
        environment="staging",
        allow_mutation=True,
        sandbox_root=str(tmp_path / "sandbox"),
        durable_persistence=True,
    )
    yield instance
    instance.close()


def operator(workspace_id="ws-1", tenant_id="tenant-1", role="operator"):
    return TestingPrincipal(
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        actor_id="operator@example.test",
        role=role,
    )


def mcp_headers(
    token,
    *,
    tenant="tenant-1",
    workspace="ws-1",
    actor="mcp@example.test",
    role="operator",
    scopes=None,
    signing_secret="unit-test-mcp-signing-secret-at-least-32-bytes",
):
    if scopes is None:
        scopes = {
            "viewer": ("kdo.testing.read",),
            "operator": ("kdo.testing.read", "kdo.testing.mutate", "kdo.testing.certify"),
            "admin": ("kdo.testing.read", "kdo.testing.mutate", "kdo.testing.certify"),
            "owner": ("kdo.testing.read", "kdo.testing.mutate", "kdo.testing.certify"),
        }.get(role, ())
    scopes_csv = ",".join(scopes)
    timestamp = str(int(time.time() * 1000))
    nonce = uuid.uuid4().hex
    canonical = "|".join((tenant, workspace, actor, role, scopes_csv, timestamp, nonce))
    signature = hmac.new(signing_secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {
        "authorization": f"Bearer {token}",
        "x-kdo-mcp-tenant-id": tenant,
        "x-kdo-mcp-workspace-id": workspace,
        "x-kdo-mcp-actor-id": actor,
        "x-kdo-mcp-role": role,
        "x-kdo-mcp-scopes": scopes_csv,
        "x-kdo-mcp-timestamp": timestamp,
        "x-kdo-mcp-nonce": nonce,
        "x-kdo-mcp-signature": signature,
    }


def test_catalog_is_complete_unique_and_partitioned(engine):
    catalog = engine.catalog()
    assert catalog["total"] == 31
    assert catalog["by_mode"] == {"read_only": 25, "staging_mutation": 6}
    identifiers = [test["test_id"] for test in catalog["tests"]]
    assert len(identifiers) == len(set(identifiers))
    for test in catalog["tests"]:
        assert test["name"]
        assert test["category"]
        assert test["mutating"] == (test["mode"] == MODE_STAGING_MUTATION)
    assert catalog["boundaries"]["production_mutations"] is False


def test_diagnostics_are_read_only_and_do_not_leak_secret_values(engine, monkeypatch):
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "sentinel-secret-value-123456")
    principal = operator()
    before = engine.evidence.head(tenant_id=principal.tenant_id, workspace_id=principal.workspace_id)
    report = engine.run_diagnostics(principal)
    after = engine.evidence.head(tenant_id=principal.tenant_id, workspace_id=principal.workspace_id)
    assert before == after
    assert report["read_only"] is True
    assert report["mutations_performed"] is False
    assert report["summary"]["failed"] == 0
    rendered = repr(report)
    assert "sentinel-secret-value-123456" not in rendered


def test_evidence_chain_is_immutable_and_workspace_fenced(engine):
    principal = operator()
    record = engine.evidence.append(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        run_id="run-evidence",
        event_type="unit_test",
        payload={"value": 1},
    )
    chain = engine.evidence.verify_chain(
        tenant_id=principal.tenant_id, workspace_id=principal.workspace_id
    )
    assert chain["valid"] is True
    assert chain["head"] == record["record_hash"]
    assert engine.evidence.attempt_mutation(
        record["evidence_id"],
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
    ) is True
    with pytest.raises(SystemTestingNotFound):
        engine.evidence.get(
            record["evidence_id"],
            tenant_id=principal.tenant_id,
            workspace_id="ws-other",
        )
    with pytest.raises(SystemTestingConflict):
        engine.evidence.append(
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            run_id="run-evidence",
            event_type="unit_test",
            payload={"value": 2},
            evidence_id=record["evidence_id"],
        )


def test_queue_idempotency_lease_recovery_and_bounded_retry(engine):
    principal = operator()
    key = "idempotency-key-1"
    first = engine.queue.enqueue(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key=key,
        actor_id=principal.actor_id,
    )
    second = engine.queue.enqueue(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key=key,
        actor_id=principal.actor_id,
    )
    assert first["run_id"] == second["run_id"]
    assert second["idempotent_replay"] is True

    claimed = engine.queue.claim(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="worker-1",
        lease_seconds=1,
        run_id=first["run_id"],
    )
    assert claimed["status"] == "running"
    recovered = engine.queue.recover_expired(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        now=time.time() + 5,
    )
    assert [item["status"] for item in recovered] == ["retry_due"]

    run = engine.queue.enqueue(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        mode=MODE_READ_ONLY,
        test_ids=["catalog.uniqueness"],
        idempotency_key="retry-key",
        actor_id=principal.actor_id,
        max_attempts=2,
    )
    engine.queue.claim(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="worker-1",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    retry = engine.queue.fail(
        run["run_id"],
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="worker-1",
        error="probe",
        retryable=True,
        retry_delay_seconds=0,
    )
    assert retry["status"] == "retry_due"
    engine.queue.claim(
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="worker-1",
        lease_seconds=60,
        run_id=run["run_id"],
    )
    terminal = engine.queue.fail(
        run["run_id"],
        tenant_id=principal.tenant_id,
        workspace_id=principal.workspace_id,
        worker_id="worker-1",
        error="probe",
        retryable=True,
        retry_delay_seconds=0,
    )
    assert terminal["status"] == "failed"
    with pytest.raises(SystemTestingConflict):
        engine.queue.complete(
            run["run_id"],
            tenant_id=principal.tenant_id,
            workspace_id=principal.workspace_id,
            worker_id="worker-1",
            result={},
        )


def test_cross_workspace_run_access_is_denied(engine):
    principal = operator()
    run = engine.enqueue_run(principal, mode=MODE_READ_ONLY)["run"]
    with pytest.raises(SystemTestingNotFound):
        engine.queue.get(
            run["run_id"],
            tenant_id=principal.tenant_id,
            workspace_id="ws-other",
        )


def test_mutation_requires_staging_environment_and_explicit_flag(tmp_path):
    principal = operator()
    production = KdoSystemTestingEngine(
        db_path=str(tmp_path / "prod.db"),
        environment="production",
        allow_mutation=True,
        sandbox_root=str(tmp_path / "prod-sandbox"),
        durable_persistence=True,
    )
    try:
        with pytest.raises(SystemTestingEnvironmentError):
            production.enqueue_run(principal, mode=MODE_STAGING_MUTATION)
    finally:
        production.close()

    staging_without_flag = KdoSystemTestingEngine(
        db_path=str(tmp_path / "staging.db"),
        environment="staging",
        allow_mutation=False,
        sandbox_root=str(tmp_path / "staging-sandbox"),
        durable_persistence=True,
    )
    try:
        with pytest.raises(SystemTestingEnvironmentError, match="flag"):
            staging_without_flag.enqueue_run(principal, mode=MODE_STAGING_MUTATION)
    finally:
        staging_without_flag.close()


def test_viewer_cannot_enqueue_or_certify(engine):
    viewer = operator(role="viewer")
    with pytest.raises(SystemTestingAuthorizationError):
        engine.enqueue_run(viewer, mode=MODE_READ_ONLY)
    with pytest.raises(SystemTestingAuthorizationError):
        engine.certify(viewer)


def test_read_only_run_executes_only_read_only_catalog(engine):
    principal = operator()
    run = engine.enqueue_run(principal, mode=MODE_READ_ONLY)
    assert len(run["selected_tests"]) == 25
    result = engine.execute_run(principal, run["run"]["run_id"])
    assert result["run_status"] == "succeeded"
    assert result["passed"] is True
    assert result["total"] == 25
    assert result["failed"] == 0
    assert all(item["mode"] == MODE_READ_ONLY for item in result["results"])


def test_staging_mutation_run_uses_isolated_sandbox(engine):
    principal = operator()
    run = engine.enqueue_run(principal, mode=MODE_STAGING_MUTATION)
    assert len(run["selected_tests"]) == 31
    result = engine.execute_run(principal, run["run"]["run_id"])
    assert result["run_status"] == "succeeded"
    assert result["passed"] is True
    assert result["total"] == 31
    assert result["sandbox_cleaned"] is True
    assert result["production_mutations"] is False
    assert not (engine.sandbox_root / run["run"]["run_id"]).exists()


def test_sandbox_path_traversal_is_rejected(engine):
    sandbox = engine._prepare_sandbox("run-sandbox-probe")
    try:
        for candidate in ("../escape", "/etc/passwd", "a/../../escape", "..\\escape", "./relative", ""):
            with pytest.raises(SystemTestingSandboxError):
                engine._sandbox_path(sandbox, candidate)
        safe = engine._sandbox_path(sandbox, "nested/artifact.txt")
        assert sandbox in safe.parents
    finally:
        assert engine._cleanup_sandbox(sandbox) is True


def test_certification_is_deterministic_and_bounded(engine):
    principal = operator()
    read_only = engine.certify(principal)
    assert read_only["certified"] is True
    assert read_only["passed"] == 25
    assert read_only["failed"] == 0
    assert read_only["mode"] == MODE_READ_ONLY
    assert read_only["authority"] == "none"
    assert read_only["can_authorize"] is False
    assert read_only["can_execute"] is False
    assert read_only["can_call_provider"] is False
    assert read_only["live_integrations_verified"] is False
    assert len(read_only["certification_digest"]) == 64
    assert read_only["evidence"]["chain_valid"] is True

    staging = engine.certify(principal, include_staging_mutation=True)
    assert staging["certified"] is True
    assert staging["passed"] == 31
    assert staging["failed"] == 0
    assert staging["sandbox_cleaned"] is True
    assert staging["production_mutations"] is False


def test_mcp_rejects_unauthenticated_and_unknown_tools(engine):
    adapter = KdoSystemTestingMcpAdapter(
        engine=engine,
        token="token-0123456789abcdef",
        signing_secret="unit-test-mcp-signing-secret-at-least-32-bytes",
        actor_roles={
            "mcp@example.test": {
                "role": "operator",
                "tenant_id": "tenant-1",
                "workspace_id": "ws-1",
            }
        },
    )
    unauthenticated = adapter.handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "kdo_testing_health"}},
        headers={},
    )
    assert unauthenticated["error"]["code"] == -32001
    unknown = adapter.handle(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "kdo_testing_unknown", "arguments": {}},
        },
        headers=mcp_headers("token-0123456789abcdef"),
    )
    assert unknown["error"]["code"] == -32601


def test_mcp_tool_call_is_audited_and_scoped(engine):
    token = "token-0123456789abcdef"
    adapter = KdoSystemTestingMcpAdapter(
        engine=engine,
        token=token,
        signing_secret="unit-test-mcp-signing-secret-at-least-32-bytes",
        actor_roles={
            "mcp@example.test": {
                "role": "operator",
                "tenant_id": "tenant-1",
                "workspace_id": "ws-1",
            }
        },
    )
    response = adapter.handle(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "kdo_testing_health", "arguments": {}},
        },
        headers=mcp_headers(token),
    )
    assert response["result"]["isError"] is False
    records = engine.evidence.list(
        tenant_id="tenant-1", workspace_id="ws-1", limit=1000
    )
    assert any(
        record["event_type"] == "mcp_tool_call"
        and record["payload"]["tool"] == "kdo_testing_health"
        for record in records
    )

    viewer_response = adapter.handle(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "kdo_testing_enqueue_run", "arguments": {"mode": MODE_READ_ONLY}},
        },
        headers=mcp_headers(token, role="viewer"),
    )
    assert viewer_response["result"]["isError"] is True
    assert viewer_response["result"]["structuredContent"]["error"]["code"] == -32002


def test_mcp_signed_identity_envelope(engine):
    token = "token-0123456789abcdef"
    secret = "signing-secret-0123456789abcdef-01"
    adapter = KdoSystemTestingMcpAdapter(
        engine=engine,
        token=token,
        signing_secret=secret,
        actor_roles={
            "mcp@example.test": {
                "role": "operator",
                "tenant_id": "tenant-1",
                "workspace_id": "ws-1",
            }
        },
    )
    headers = mcp_headers(token, signing_secret=secret)
    response = adapter.handle(
        {"jsonrpc": "2.0", "id": 5, "method": "tools/list"},
        headers=headers,
    )
    assert "result" in response
    headers["x-kdo-mcp-signature"] = "0" * 64
    rejected = adapter.handle(
        {"jsonrpc": "2.0", "id": 6, "method": "tools/list"},
        headers=headers,
    )
    assert rejected["error"]["code"] == -32001


def test_ephemeral_mode_disables_queued_execution_and_certification(tmp_path):
    engine = KdoSystemTestingEngine(
        db_path=str(tmp_path / "ephemeral.db"),
        environment="staging",
        allow_mutation=True,
        sandbox_root=str(tmp_path / "ephemeral-sandbox"),
        durable_persistence=False,
    )
    principal = operator()
    try:
        readiness = engine.readiness(principal)
        assert readiness["persistence"]["mode"] == "ephemeral"
        assert readiness["persistence"]["durable"] is False
        assert readiness["persistence"]["shared_across_processes"] is False
        assert readiness["queued_execution_enabled"] is False
        assert readiness["certification_enabled"] is False
        assert readiness["deployment_ready"] is False
        assert readiness["reasons"] == ["ephemeral_persistence"]
        assert engine.health(principal)["status"] == "degraded"

        with pytest.raises(SystemTestingUnavailableError, match="durable_persistence_required"):
            engine.enqueue_run(principal, mode=MODE_READ_ONLY)
        with pytest.raises(SystemTestingUnavailableError, match="durable_persistence_required"):
            engine.execute_run(principal, "kdorun-missing")
        with pytest.raises(SystemTestingUnavailableError, match="durable_persistence_required"):
            engine.cancel_run(principal, "kdorun-missing")
        with pytest.raises(SystemTestingUnavailableError, match="durable_persistence_required"):
            engine.recover(principal)
        with pytest.raises(SystemTestingUnavailableError, match="durable_persistence_required"):
            engine.certify(principal)

        diagnostics = engine.run_diagnostics(principal)
        assert diagnostics["read_only"] is True
        assert diagnostics["mutations_performed"] is False
        persistence_check = next(
            check for check in diagnostics["checks"] if check["check"] == "persistence"
        )
        assert persistence_check["queued_execution_enabled"] is False
    finally:
        engine.close()


def test_durable_local_readiness_is_enabled_for_single_instance(engine):
    principal = operator()
    readiness = engine.readiness(principal)
    assert readiness["status"] == "ready"
    assert readiness["deployment_ready"] is True
    assert readiness["persistence"]["mode"] == "durable_local"
    assert readiness["persistence"]["adapter"] == "sqlite_local"
    assert readiness["persistence"]["shared_across_processes"] is False
    assert readiness["persistence"]["shared_db_adapter_available"] is False
    assert readiness["persistence"]["multi_instance_safe"] is True
    assert readiness["queued_execution_enabled"] is True
    assert readiness["certification_enabled"] is True
    assert readiness["reasons"] == []
    assert engine.health(principal)["status"] == "ok"


def test_multi_instance_disables_durable_queue_and_certification(engine, monkeypatch):
    monkeypatch.setenv("KDO_SYSTEM_TESTING_INSTANCE_COUNT", "2")
    principal = operator()
    readiness = engine.readiness(principal)
    assert readiness["deployment_ready"] is False
    assert readiness["persistence"]["instance_count"] == 2
    assert readiness["persistence"]["multi_instance_safe"] is False
    assert readiness["queued_execution_enabled"] is False
    assert readiness["certification_enabled"] is False
    assert readiness["reasons"] == ["shared_durable_adapter_required_for_multi_instance"]
    with pytest.raises(SystemTestingUnavailableError, match="shared_durable_adapter"):
        engine.enqueue_run(principal, mode=MODE_READ_ONLY)
    with pytest.raises(SystemTestingUnavailableError, match="shared_durable_adapter"):
        engine.certify(principal)


def test_factory_defaults_to_ephemeral_without_explicit_path(monkeypatch):
    for key in (
        "KDO_SYSTEM_TESTING_ENABLED",
        "KDO_SYSTEM_TESTING_DB_PATH",
        "KDO_SYSTEM_TESTING_DURABLE_PERSISTENCE",
        "KDO_SYSTEM_TESTING_INSTANCE_COUNT",
    ):
        monkeypatch.delenv(key, raising=False)
    engine = create_engine_from_environment()
    assert engine is not None
    try:
        posture = engine.readiness()["persistence"]
        assert posture["mode"] == "ephemeral"
        assert posture["db_path_configured"] is False
        assert posture["db_path_kind"] == "temporary"
        assert posture["queued_execution_enabled"] is False
        assert posture["reason"] == "ephemeral_persistence"
    finally:
        engine.close()


def test_factory_durable_requires_flag_and_explicit_path(tmp_path, monkeypatch):
    db_path = str(tmp_path / "configured-engine.db")
    for key in (
        "KDO_SYSTEM_TESTING_ENABLED",
        "KDO_SYSTEM_TESTING_DB_PATH",
        "KDO_SYSTEM_TESTING_DURABLE_PERSISTENCE",
        "KDO_SYSTEM_TESTING_INSTANCE_COUNT",
    ):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("KDO_SYSTEM_TESTING_DB_PATH", db_path)
    without_flag = create_engine_from_environment()
    assert without_flag is not None
    try:
        posture = without_flag.readiness()["persistence"]
        assert posture["mode"] == "ephemeral"
        assert posture["db_path_configured"] is True
        assert posture["queued_execution_enabled"] is False
    finally:
        without_flag.close()

    monkeypatch.setenv(DURABLE_PERSISTENCE_ENV, "true")
    durable = create_engine_from_environment()
    assert durable is not None
    try:
        readiness = durable.readiness()
        assert readiness["deployment_ready"] is True
        assert readiness["persistence"]["mode"] == "durable_local"
        assert readiness["queued_execution_enabled"] is True
        assert readiness["persistence"]["db_filename"] == "configured-engine.db"
    finally:
        durable.close()


def test_factory_durable_flag_without_path_stays_ephemeral(monkeypatch):
    for key in (
        "KDO_SYSTEM_TESTING_ENABLED",
        "KDO_SYSTEM_TESTING_DB_PATH",
        "KDO_SYSTEM_TESTING_DURABLE_PERSISTENCE",
        "KDO_SYSTEM_TESTING_INSTANCE_COUNT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(DURABLE_PERSISTENCE_ENV, "true")
    engine = create_engine_from_environment()
    assert engine is not None
    try:
        posture = engine.readiness()["persistence"]
        assert posture["mode"] == "ephemeral"
        assert posture["reason"] == "durable_persistence_requires_explicit_db_path"
        assert posture["queued_execution_enabled"] is False
    finally:
        engine.close()
