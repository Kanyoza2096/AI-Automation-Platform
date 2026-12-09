"""WP13 — organisational intelligence proof.

Persistent workspace-scoped context, goals, knowledge, operational state, memory
provenance and measurable outcomes. Local deterministic tests only.
"""
from __future__ import annotations

from types import SimpleNamespace
import uuid
from datetime import datetime, timezone

import pytest

from core.decision_gate import DecisionSource, decision_gate
from core.outcome_feedback import record_action_outcome
from services.business_objective_context import (
    bind_objective_context,
    resolve_active_objective_context,
    validate_objective_context,
)
from services.director.orchestration.mission_control_projection import summarize_objective
from services.v71_1_agent_identity import AgentIdentityRegistry, AgentStatus
from services.v71_3_agent_memory import (
    AgentMemoryRegistry,
    MemoryBlock,
    MemoryKind,
    MemoryStatus,
)

WORKSPACE = "ws-org"
AGENT = "agent-org"


class _Query:
    def __init__(self, rows):
        self._rows = [dict(r) for r in rows]

    def select(self, *_args):
        return self

    def eq(self, column, value):
        self._rows = [r for r in self._rows if r.get(column) == value]
        return self

    def order(self, column, desc=False):
        self._rows.sort(key=lambda r: r.get(column), reverse=desc)
        return self

    def limit(self, count):
        self._rows = self._rows[:count]
        return self

    def execute(self):
        return SimpleNamespace(data=list(self._rows))


class _DB:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "business_operating_objectives"
        return _Query(self.rows)


def _objective_rows():
    return [
        {
            "objective_id": "objective-org",
            "workspace_id": WORKSPACE,
            "objective": "Grow qualified pipeline without bypassing governance",
            "state": "active",
            "envelope_id": "env-org",
            "updated_at": "2026-12-07T10:00:00+00:00",
        },
        {
            "objective_id": "objective-old",
            "workspace_id": WORKSPACE,
            "objective": "Archived objective",
            "state": "archived",
            "envelope_id": None,
            "updated_at": "2026-12-06T10:00:00+00:00",
        },
    ]


def _identity():
    registry = AgentIdentityRegistry(WORKSPACE)
    registry.register(
        agent_id=AGENT,
        name="WP13 knowledge agent",
        purpose="prove workspace-scoped organisational knowledge",
    )
    registry.transition(agent_id=AGENT, status=AgentStatus.ACTIVE)
    return registry


def test_active_objective_context_is_workspace_scoped_and_durable():
    context = resolve_active_objective_context(WORKSPACE, _DB(_objective_rows()))

    assert context is not None
    assert context["objective_id"] == "objective-org"
    assert context["workspace_id"] == WORKSPACE
    assert context["state"] == "active"
    assert context["authority"] == "none"
    assert context["context_fingerprint"]

    validate_objective_context(context, workspace_id=WORKSPACE)


def test_missing_or_cross_workspace_objective_fails_closed():
    assert resolve_active_objective_context(WORKSPACE, _DB([])) is None

    context = resolve_active_objective_context(WORKSPACE, _DB(_objective_rows()))
    with pytest.raises(ValueError, match="objective context workspace mismatch"):
        validate_objective_context(context, workspace_id="ws-other")

    unbound = bind_objective_context(
        {"workspace_id": WORKSPACE, "status": "proposed"},
        None,
    )
    assert unbound["objective_binding_status"] == "missing"
    assert unbound["objective_context"] is None
    assert unbound["status"] == "review_required"
    assert "active_business_objective_required" in unbound["constraints"]


def test_objective_context_binds_to_candidate_without_authority():
    context = resolve_active_objective_context(WORKSPACE, _DB(_objective_rows()))

    bound = bind_objective_context({"workspace_id": WORKSPACE, "status": "proposed"}, context)

    assert bound["objective_binding_status"] == "bound"
    assert bound["objective_id"] == "objective-org"
    assert bound["objective_context"]["authority"] == "none"


def test_memory_is_provenance_aware_advisory_and_workspace_scoped():
    identity = _identity()
    memories = AgentMemoryRegistry(WORKSPACE, identity)

    memory = memories.remember(
        memory_id="memory-org",
        agent_id=AGENT,
        kind=MemoryKind.LESSON,
        subject="pipeline",
        content="Qualified pipeline improves when evidence is attached.",
        source="mission:mission-org/task:task-org/intent:act-org",
        confidence=0.9,
        metadata={"mission_id": "mission-org", "task_id": "task-org", "intent_id": "act-org"},
    )

    assert memory.workspace_id == WORKSPACE
    assert memory.source.startswith("mission:mission-org")
    assert memory.metadata["mission_id"] == "mission-org"
    assert memory.memory_fingerprint == memory.fingerprint()

    recalled = memories.recall(agent_id=AGENT, subject="pipeline")
    assert len(recalled) == 1
    assert recalled[0].advisory is True
    assert recalled[0].memory.memory_id == "memory-org"

    context = memories.usable_context(agent_id=AGENT, subject="pipeline")
    assert context[0]["advisory"] is True
    assert context[0]["source"].startswith("mission:mission-org")
    assert "authority" not in context[0]
    assert "execution_effect" not in context[0]


def test_revoked_and_expired_memory_are_not_recalled():
    identity = _identity()
    memories = AgentMemoryRegistry(WORKSPACE, identity)
    memories.remember(
        memory_id="memory-revoked",
        agent_id=AGENT,
        kind=MemoryKind.FACT,
        subject="pipeline",
        content="Revoked fact",
        source="test",
    )
    memories.revoke("memory-revoked")
    assert memories.get("memory-revoked").status == MemoryStatus.REVOKED
    assert memories.recall(agent_id=AGENT, subject="pipeline") == ()

    memories.remember(
        memory_id="memory-expired",
        agent_id=AGENT,
        kind=MemoryKind.FACT,
        subject="pipeline",
        content="Expired fact",
        source="test",
        expires_at="2020-01-01T00:00:00+00:00",
    )
    assert memories.recall(agent_id=AGENT, subject="pipeline") == ()


def test_conflicting_memory_is_withheld_unless_conflicts_are_requested():
    identity = _identity()
    memories = AgentMemoryRegistry(WORKSPACE, identity)
    memories.remember(
        memory_id="memory-a",
        agent_id=AGENT,
        kind=MemoryKind.FACT,
        subject="pipeline",
        content="Pipeline is healthy.",
        source="test",
    )
    memories.remember(
        memory_id="memory-b",
        agent_id=AGENT,
        kind=MemoryKind.FACT,
        subject="pipeline",
        content="Pipeline is degraded.",
        source="test",
    )

    assert memories.recall(agent_id=AGENT, subject="pipeline") == ()

    with_conflicts = memories.recall(agent_id=AGENT, subject="pipeline", include_conflicts=True)
    assert len(with_conflicts) == 2
    assert all(recall.conflict_ids for recall in with_conflicts)


def test_memory_registry_rejects_cross_workspace_tenant():
    identity = _identity()
    with pytest.raises(ValueError, match=MemoryBlock.TENANT_MISMATCH.value):
        AgentMemoryRegistry("ws-other", identity)


def test_operational_objective_projection_is_advisory():
    plan = {
        "plan_id": "plan-org",
        "summary": "Grow pipeline",
        "objective": {
            "description": "Grow qualified pipeline",
            "success_criteria": ["pipeline growth measured"],
            "constraints": ["governance required"],
        },
        "revision_version": 2,
    }

    projected = summarize_objective(plan)

    assert projected["status"] == "available"
    assert projected["plan_id"] == "plan-org"
    assert projected["description"] == "Grow qualified pipeline"
    assert projected["advisory_only"] is True
    assert projected["execution_authority_granted"] is False

    unavailable = summarize_objective(None)
    assert unavailable["status"] == "unavailable"
    assert unavailable["advisory_only"] is True
    assert unavailable["execution_authority_granted"] is False


@pytest.mark.asyncio
async def test_measurable_outcome_links_to_objective_and_workspace():
    decision = decision_gate.issue(
        source=DecisionSource.DIRECTOR_AUTO,
        workspace_id=WORKSPACE,
        action_name="wp13_measure_outcome",
        approved=True,
        correlation_id=f"corr-{uuid.uuid4().hex[:12]}",
        reason="wp13 measurable outcome",
    )

    from core.business_outcome_capability import _issue_business_outcome_verification
    capability = _issue_business_outcome_verification(
        workspace_id=WORKSPACE,
        decision_id=decision.decision_id,
        objective_id="objective-org",
        metric="qualified_pipeline_growth",
        measured_value=0.87,
        target_value=1.0,
        measurement_id="pipeline-growth-wp13",
        provider="test-authoritative-provider",
        measured_at=datetime.now(timezone.utc).isoformat(),
        outcome="success",
        score=0.87,
        evidence_ref="analytics:objective-org:measured-pipeline-growth",
    )
    feedback = await record_action_outcome(
        outcome="success",
        decision_id=decision.decision_id,
        workspace_id=WORKSPACE,
        score=0.87,
        source="trusted_business_outcome_verifier",
        outcome_kind="business_outcome",
        verified=True,
        evidence_refs=("analytics:objective-org:measured-pipeline-growth",),
        business_verification=capability,
        metadata={
            "objective_id": "objective-org",
            "mission_id": "mission-org",
            "task_id": "task-org",
            "intent_id": "act-org",
        },
    )

    assert feedback["learning_eligible"] is True
    assert feedback["business_outcome_verified"] is True
    persisted = decision_gate.get(decision.decision_id)
    assert persisted.outcome == "success"
    assert persisted.outcome_score == 0.87
    assert persisted.metadata["outcome_kind"] == "business_outcome"
    assert persisted.metadata["objective_id"] == "objective-org"
    assert persisted.metadata["mission_id"] == "mission-org"
    assert persisted.workspace_id == WORKSPACE
