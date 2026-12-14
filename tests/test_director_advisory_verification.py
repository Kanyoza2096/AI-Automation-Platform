"""Operator-gated promotion of advisory swarm evidence into task verification."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from services.director.evidence_verification import (
    EvidenceRegistry,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionTransitionRejected
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.verification_support import (
    issue_with_authority_key,
    register_evidence,
    sign_with_authority_key,
    trusted_authority,
)


def _runtime(store, *, resolver, callback=True):
    registry = AdapterRegistry()
    adapter = FakeNativeAdapter("content_intelligence", "Advisory research summary.")
    registry.register(adapter)
    authority, _, _ = trusted_authority("independent-reviewer")
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=(lambda *args: None) if callback else None,
        advisory_capability_resolver=resolver,
        verification_authority=authority,
    )
    return runtime, adapter


async def _assign_and_approve(runtime, store):
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="advisory-assign-1",
        correlation_id="advisory-corr-1",
    )
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc),
        idempotency_key=f"director-task-approval:{store.task_id}:2026-12-05T12:00:00+00:00",
        correlation_id="advisory-corr-1",
    )


async def _record_contribution(runtime, store):
    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-1",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="advisory-spawn-1",
        correlation_id="advisory-corr-1",
    )
    return await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-1",
        objective="Research the approved task.",
        inputs={},
        idempotency_prefix="advisory-run-1",
        correlation_id="advisory-corr-1",
    )


def _advisory_verification(
    runtime,
    store,
    *,
    verification_id="advisory-independent-verification-1",
    issue=True,
):
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    contributions = [
        item
        for item in (task_result.get("agent_contributions") or [])
        if item.get("status") == "completed" and item.get("evidence_refs")
    ]
    contribution = contributions[-1]
    evidence_refs = tuple(contribution.get("evidence_refs") or ())
    producer_id = str(
        contribution.get("engine_id") or contribution.get("agent_id") or ""
    )
    registry = EvidenceRegistry(
        verification_authority=runtime.verification_authority
    )
    register_evidence(
        registry,
        evidence_refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    runtime.evidence_registry = registry
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id="independent-reviewer",
        producer_id=producer_id,
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="independent review of advisory evidence",
    )
    if issue:
        record = issue_with_authority_key(runtime.verification_authority, record)
        registry.add_verification(record)
    else:
        record = sign_with_authority_key(runtime.verification_authority, record)
    return record


async def _promote(runtime, store, **overrides):
    kwargs = dict(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-1",
        verification_ref="advisory-verification-1",
        actor_id="operator-1",
        idempotency_key="advisory-promote-1",
        correlation_id="advisory-corr-1",
    )
    if "verification" not in overrides:
        kwargs["verification"] = _advisory_verification(runtime, store)
    kwargs.update(overrides)
    return await runtime.promote_advisory_task(**kwargs)


@pytest.mark.asyncio
async def test_promote_advisory_task_verifies_without_execution():
    store = MemoryMissionStore()
    runtime, adapter = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)
    calls_before = len(adapter.calls)

    snapshot = await _promote(runtime, store)

    result = snapshot.state_snapshot["task_results"][store.task_id]
    assert snapshot.state_snapshot["task_status"][store.task_id] == "verified"
    assert result["advisory"] is True
    assert result["authority"] == "none"
    assert result["verification_provenance"] == "independent_verifier_advisory"
    assert result["verification_independent"] is True
    assert result["verification_verifier_id"] == "independent-reviewer"
    assert result["summary"] == "Advisory research summary."
    assert len(adapter.calls) == calls_before
    assert store.task["status"] == "verified"

    health = await runtime.assess_mission_health(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert health.classification == "HEALTHY"


@pytest.mark.asyncio
async def test_promote_advisory_task_rejects_action_capability():
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "action_kernel")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)

    with pytest.raises(
        MissionTransitionRejected,
        match="advisory_promotion_requires_read_only_capability",
    ):
        await _promote(runtime, store)


@pytest.mark.asyncio
async def test_promote_advisory_task_requires_independent_verification():
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)

    with pytest.raises(
        MissionTransitionRejected,
        match="advisory_verification_requires_independent_verifier",
    ):
        await _promote(runtime, store, verification=None)


@pytest.mark.asyncio
async def test_promote_advisory_task_rejects_unissued_verification():
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)
    record = _advisory_verification(runtime, store)
    forged = type(record)(**{**record.__dict__, "reason": "forged"})

    with pytest.raises(
        MissionTransitionRejected,
        match="advisory_verification_not_independently_issued",
    ):
        await _promote(runtime, store, verification=forged)


@pytest.mark.asyncio
async def test_promote_advisory_task_fails_closed_without_resolver():
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=None)
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)

    with pytest.raises(
        MissionTransitionRejected,
        match="advisory_capability_resolver_unavailable",
    ):
        await _promote(runtime, store)


def _build_app(monkeypatch, runtime):
    monkeypatch.setenv("MASTER_API_TOKEN", "master-test-token")
    monkeypatch.setenv("PYTHON_SERVICE_TOKEN", "service-test-token")
    monkeypatch.setenv("KDO_DIRECTOR_MISSION_RUNTIME_ENABLED", "true")
    from services.director import Director, create_app

    app = create_app(Director(supabase_client=None))

    @app.middleware("http")
    async def canonical_context(request, call_next):
        request.state.request_context = SimpleNamespace(
            workspace_id=runtime.store.workspace_id,
            principal_id=request.headers.get("x-test-operator", "operator-1"),
            role="owner",
            species_privileges=False,
            principal_type="human",
            auth_method="supabase_jwt",
        )
        request.state.auth_identity = SimpleNamespace(valid=True)
        return await call_next(request)

    app.state.director_mission_runtime = runtime
    return app


@pytest.mark.asyncio
async def test_promote_advisory_task_endpoint(monkeypatch):
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)
    app = _build_app(monkeypatch, runtime)

    response = TestClient(app).post(
        f"/missions/{store.mission_id}/orchestration/tasks/{store.task_id}/promote-advisory",
        headers={"Authorization": "Bearer valid-user-session"},
        json={
            "verification_ref": "advisory-verification-1",
            "verification": _advisory_verification(runtime, store).to_dict(),
            "agent_id": "swarm-researcher-1",
            "idempotency_key": "advisory-promote-1",
            "correlation_id": "advisory-corr-1",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["task_status"] == "verified"
    assert payload["verification_provenance"] == "independent_verifier_advisory"
    assert payload["verification_status"] == "validated"
    assert payload["verification_reference_independently_validated"] is True
    assert payload["advisory"] is True
    assert payload["authority"] == "none"
    assert payload["execution_authority_changed"] is False
    assert payload["adapter_invoked"] is False
    assert payload["task_result"]["summary"] == "Advisory research summary."
    assert payload["verification_actor_id"] == "operator-1"
    assert payload["task_result"]["verification_attested_by"] == "operator-1"

    retry = TestClient(app).post(
        f"/missions/{store.mission_id}/orchestration/tasks/{store.task_id}/promote-advisory",
        headers={
            "Authorization": "Bearer valid-user-session",
            "X-Test-Operator": "operator-2",
        },
        json={
            "verification_ref": "different-retry-reference",
            "verification": _advisory_verification(
                runtime, store, verification_id="advisory-independent-verification-2"
            ).to_dict(),
            "agent_id": "swarm-researcher-1",
            "idempotency_key": "advisory-promote-retry-2",
            "correlation_id": "advisory-corr-1",
        },
    )

    assert retry.status_code == 200, retry.text
    retry_payload = retry.json()
    assert retry_payload["verification_actor_id"] == "operator-1"
    assert retry_payload["task_result"]["verification_attested_by"] == "operator-1"
    assert retry_payload["task_result"]["verification_ref"] == "advisory-verification-1"


@pytest.mark.asyncio
async def test_promote_advisory_task_auto_complete_derives_mission_completion():
    store = MemoryMissionStore()
    runtime, adapter = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)
    calls_before = len(adapter.calls)

    snapshot = await _promote(runtime, store, auto_complete=True)

    assert snapshot.status == "completed"
    assert store.task["status"] == "verified"
    assert len(adapter.calls) == calls_before
    event_types = [event["event_type"] for event in store.events]
    assert event_types.count("mission.completed") == 1
    assert event_types.index("task.advisory.verified") < event_types.index("mission.completed")


@pytest.mark.asyncio
async def test_advisory_producer_cannot_verify_own_output():
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)

    with pytest.raises(
        MissionTransitionRejected,
        match="advisory_verification_producer_cannot_verify_own_output",
    ):
        await _promote(runtime, store, actor_id="content_intelligence")


@pytest.mark.asyncio
async def test_advisory_operator_is_attester_not_verifier():
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)

    snapshot = await _promote(runtime, store, actor_id="operator-1")

    result = snapshot.state_snapshot["task_results"][store.task_id]
    assert result["verification_attested_by"] == "operator-1"
    assert result["verification_verifier_id"] == "independent-reviewer"
    assert result["verification_attested_by"] != result["verification_verifier_id"]
    assert result["verification_provenance"] == "independent_verifier_advisory"


@pytest.mark.asyncio
async def test_verification_configuration_endpoint_reports_blocked_boundary(monkeypatch):
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "read_only")
    app = _build_app(monkeypatch, runtime)

    response = TestClient(app).get(
        f"/missions/{store.mission_id}/orchestration/verification-configuration",
        headers={"Authorization": "Bearer valid-user-session"},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["verification_blocked"] is True
    assert payload["verification_status"] == "blocked"
    assert payload["verification_ready"] is False
    assert payload["trusted_verifier_keys_configured"] is True
    assert payload["trusted_verifier_ids"] == ["independent-reviewer"]
    assert payload["evidence_registry_attached"] is False
    assert payload["trusted_evidence_source_configured"] is False
    assert payload["blocked_reason"] == "trusted_evidence_source_unavailable"
    assert payload["operator_role"] == "attester"
    assert payload["independent_verification_required"] is True
    assert "public_key" not in response.text.lower()


@pytest.mark.asyncio
async def test_advisory_unissued_or_untrusted_verification_is_rejected():
    store = MemoryMissionStore()
    runtime, _ = _runtime(store, resolver=lambda name: "read_only")
    await _assign_and_approve(runtime, store)
    await _record_contribution(runtime, store)
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    contribution = next(
        item
        for item in task_result["agent_contributions"]
        if item.get("status") == "completed" and item.get("evidence_refs")
    )
    evidence_refs = tuple(contribution["evidence_refs"])
    registry = EvidenceRegistry(
        verification_authority=runtime.verification_authority
    )
    register_evidence(
        registry,
        evidence_refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    runtime.evidence_registry = registry
    unissued = build_verification_record(
        verification_id="advisory-unissued-verification",
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id="independent-reviewer",
        producer_id=contribution["engine_id"],
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="not issued by the runtime authority",
    )

    with pytest.raises(
        MissionTransitionRejected,
        match="advisory_verification_not_independently_issued",
    ):
        await _promote(
            runtime,
            store,
            verification=unissued,
            idempotency_key="advisory-unissued-1",
        )
