"""Phase 1 exit proof.

These are integration proofs, not unit tests. They compose the real mission
runtime, state machine, health assessment, Action Kernel routing, swarm
execution and organism OODA coordinator on a hermetic in-memory durable store.

The three proofs map to the Phase 1 exit criteria:

1. A governed mission reaches verified completion without bypassing approval,
   health assessment or the Action Kernel boundary.
2. A swarm receives work, reports evidence and returns an advisory result
   without gaining execution authority.
3. An operational observation becomes OODA state and a later observation
   updates that state. Positive signed-health goal proposal derivation is
   covered by test_u2_signed_health_to_goal_integration.py; this proof also
   checks that an untrusted source label cannot manufacture a proposal.
"""
from datetime import datetime, timezone

import pytest

from core.organism import OrganismRegistry
from organism.coordinator import cycle_started_organisms
from organism.event_bridge import OrganismEventBridge
from services.director.evidence_verification import (
    EvidenceRegistry,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.orchestration import AdapterRegistry, MissionOrchestrationRuntime
from services.director.orchestration.state_machine import MissionTransitionRejected
from tests.verification_support import (
    issue_with_authority_key,
    register_evidence,
    trusted_authority,
)
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore


def _event_types(store):
    return [event["event_type"] for event in store.events]


def _independent_verification(
    store, *, verification_id, verifier_id="independent-reviewer", authority=None
):
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result.get("evidence_refs") or ())
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id=verifier_id,
        producer_id=str(task_result.get("engine_id") or ""),
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="independent review of task evidence",
    )
    if authority is not None:
        record = issue_with_authority_key(authority, record)
    return record


@pytest.mark.asyncio
async def test_phase1_governed_mission_lifecycle_reaches_verified_completion():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence", "Research completed with evidence."
    )
    reviewer = FakeNativeAdapter(
        "meta_engine",
        "Independent review supports the finding.",
        capability="review.analyze",
    )
    registry.register(researcher)
    registry.register(reviewer)
    state_changes = []
    runtime = MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda task_id, status, result, error: state_changes.append(status),
    )

    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        capability="research.analyze",
        idempotency_key="phase1-assign-1",
        correlation_id="phase1-corr-1",
    )
    assert store.task["status"] == "approval_required"
    assert researcher.calls == []
    assert "task.assigned" in _event_types(store)

    approved_at = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="phase1-corr-1",
    )
    assert store.task["status"] == "approved"
    assert store.task["payload"]["approved_by"] == "operator-1"
    assert researcher.calls == []

    result = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id="content_intelligence",
        objective="Research the approved task.",
        inputs={"topic": "workspace growth"},
        operator_id="operator-1",
        idempotency_prefix="phase1-execute-1",
        correlation_id="phase1-corr-1",
    )
    assert result.status == "completed"
    assert len(researcher.calls) == 1
    assert "engine.evidence.submitted" in _event_types(store)

    await runtime.ask_engine(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        actor_engine_id="content_intelligence",
        recipient_engine_id="meta_engine",
        question="Independently challenge the source quality.",
        message_id="phase1-question-1",
        idempotency_key="phase1-question-event-1",
        correlation_id="phase1-corr-1",
        round_number=1,
        context="Compare the cited evidence with the finding.",
        recipient_capability="review.analyze",
    )
    answer = await runtime.answer_engine_question(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        question_message_id="phase1-question-1",
        answer_message_id="phase1-answer-1",
        correlation_id="phase1-corr-1",
        idempotency_prefix="phase1-answer-event-1",
    )
    assert answer.engine_id == "meta_engine"
    evidence_refs = store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"]
    assert "source:content_intelligence" in evidence_refs
    assert "source:meta_engine" in evidence_refs

    authority, _, _ = trusted_authority("independent-reviewer")
    runtime.verification_authority = authority
    evidence_registry = EvidenceRegistry(verification_authority=authority)
    register_evidence(
        evidence_registry,
        evidence_refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    runtime.evidence_registry = evidence_registry

    with pytest.raises(MissionTransitionRejected, match="mission_health_not_healthy"):
        await runtime.complete_mission(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            idempotency_key="phase1-complete-before-verification",
            correlation_id="phase1-corr-1",
        )
    assert "mission.completed" not in _event_types(store)

    verification_record = _independent_verification(
        store,
        verification_id="phase1-verification-record-1",
        authority=authority,
    )
    evidence_registry.add_verification(verification_record)
    await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="phase1-verification-1",
        actor_id="operator-phase1",
        idempotency_key="phase1-verify-1",
        correlation_id="phase1-corr-1",
        verification=verification_record,
    )
    assert store.task["status"] == "verified"

    health = await runtime.assess_mission_health(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
    )
    assert health.classification == "HEALTHY"
    assert health.execution_authority_granted is False
    assert health.automatic_retry_permitted is False

    completed = await runtime.complete_mission(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        idempotency_key="phase1-complete-1",
        correlation_id="phase1-corr-1",
    )
    assert completed.status == "completed"

    event_types = _event_types(store)
    assert event_types[-1] == "mission.completed"
    assert event_types.index("task.approved") < event_types.index("task.started")
    assert event_types.index("task.verified") < event_types.index("mission.completed")
    assert state_changes == ["approved", "executing", "completed", "verified"]


@pytest.mark.asyncio
async def test_phase1_swarm_round_trip_is_advisory_and_evidence_bound():
    store = MemoryMissionStore()
    registry = AdapterRegistry()
    researcher = FakeNativeAdapter(
        "content_intelligence",
        "Three evidence-backed findings were collected.",
    )
    registry.register(researcher)
    runtime = MissionOrchestrationRuntime(store=store, adapters=registry)

    await runtime.spawn_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="swarm-researcher-1",
        engine_id="content_intelligence",
        capability="research.analyze",
        role="Evidence researcher",
        estimated_tokens=500,
        idempotency_key="phase1-swarm-spawn-1",
        correlation_id="phase1-swarm-corr-1",
    )
    contribution = await runtime.execute_agent(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_id="swarm-researcher-1",
        objective="Research the admitted mission topic.",
        inputs={"topic": "Malawi SME digital adoption"},
        idempotency_prefix="phase1-swarm-run-1",
        correlation_id="phase1-swarm-corr-1",
    )

    agent = store.row["state_snapshot"]["agents"]["swarm-researcher-1"]
    assert len(researcher.calls) == 1
    assert contribution.authority == "none"
    assert contribution.evidence[0]["ref"] == "source:content_intelligence"
    assert agent["status"] == "completed"
    assert agent["contribution"]["status"] == "completed"
    assert agent["contribution"]["side_effect_class"] == "advisory_only"
    assert agent["contribution"]["authority"] == "none"
    # The swarm returns evidence, but the canonical task still needs operator
    # approval before any Action Kernel execution can happen.
    assert store.task["status"] == "approval_required"
    assert _event_types(store) == [
        "agent.spawned",
        "agent.status.changed",
        "agent.contribution.recorded",
        "agent.status.changed",
    ]


class _RecordingPersistence:
    def __init__(self):
        self.persisted = []

    async def persist(self, runtime):
        self.persisted.append(
            {
                "workspace_id": runtime.workspace_id,
                "state": runtime.state,
                "observations": runtime.perception.recent(runtime.workspace_id),
            }
        )
        return 1


class _ProposalStore:
    def __init__(self):
        self.persisted = []

    async def persist(self, proposal):
        self.persisted.append(proposal)
        return 1

    async def list_pending(self, workspace_id):
        return ()


class _Bus:
    def __init__(self):
        self.handlers = []

    async def subscribe_all(self, handler):
        self.handlers.append(handler)

        def unsubscribe():
            self.handlers[:] = [item for item in self.handlers if item is not handler]

        return unsubscribe

    async def emit(self, event):
        for handler in tuple(self.handlers):
            await handler(event)


@pytest.mark.asyncio
async def test_phase1_ooda_feedback_uses_operational_observations():
    registry = OrganismRegistry()
    workspace = await registry.ensure_started("workspace-phase1")
    persistence = _RecordingPersistence()
    proposals = _ProposalStore()
    workspace.runtime.persistence_store = persistence
    workspace.runtime.goal_proposal_store = proposals
    bridge = OrganismEventBridge(registry)
    bus = _Bus()
    await bridge.start(bus)

    try:
        await bus.emit(
            {
                "event_name": "service_heartbeat",
                "event_id": "phase1-ooda-degraded-1",
                "workspace_id": "workspace-phase1",
                "source": "phase1-acceptance",
                "correlation_id": "phase1-ooda-corr-1",
                "payload": {
                    "service": "synthetic-api",
                    "status": "degraded",
                    "health": 0.25,
                    "api_key": "must-never-enter-perception",
                    "error": "must-never-enter-perception",
                },
            }
        )
        first_cycle = await cycle_started_organisms(registry)
        assert first_cycle.attempted == 1
        assert first_cycle.completed == 1
        assert first_cycle.failed == 0
        assert workspace.runtime.state.health == 0.25
        assert workspace.runtime.state.authority == "suggest"
        assert len(persistence.persisted) == 1
        assert persistence.persisted[0]["state"].health == 0.25
        # A descriptive source label is not proof of provenance. It must not
        # manufacture a remediation goal.
        assert proposals.persisted == []

        await bus.emit(
            {
                "event_name": "service_heartbeat",
                "event_id": "phase1-ooda-recovered-1",
                "workspace_id": "workspace-phase1",
                "source": "phase1-acceptance",
                "correlation_id": "phase1-ooda-corr-2",
                "payload": {
                    "service": "synthetic-api",
                    "status": "healthy",
                    "health": 0.9,
                },
            }
        )
        second_cycle = await cycle_started_organisms(registry)
        assert second_cycle.attempted == 1
        assert second_cycle.completed == 1
        assert second_cycle.failed == 0
        assert workspace.runtime.state.health == 0.9
        assert len(persistence.persisted) == 2
        # A healthy observation must not manufacture a remediation goal either.
        assert proposals.persisted == []
    finally:
        await bridge.stop()
