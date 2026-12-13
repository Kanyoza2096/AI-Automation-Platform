"""Adaptive collaborative execution lifecycle tests.

The Hebrew text in this file is deterministic test evidence only. It does not
assert theological correctness, authorise publishing, or expand any trust
boundary.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.director.orchestration import (
    AdapterRegistry,
    EngineContribution,
    MissionOrchestrationRuntime,
    MissionRuntimeNotFound,
    MissionTransitionRejected,
)
from services.director.orchestration.review_policy import (
    REVIEW_DEPTH_INDEPENDENT,
    REVIEW_DEPTH_NONE,
    derive_review_policy,
)
from services.director.orchestration.mission_control_projection import (
    summarize_review_lifecycle,
)
from tests.test_director_mission_runtime import MemoryMissionStore


class ScriptedAdapter:
    """Registered advisory adapter with deterministic, per-call scripted output."""

    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(self, engine_id: str, capability: str, script: list[dict]):
        self.engine_id = engine_id
        self.capabilities = frozenset({capability})
        self.script = list(script)
        self.calls = []

    async def invoke(self, context):
        self.calls.append(context)
        step = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        return EngineContribution(
            engine_id=self.engine_id,
            capability=context.capability,
            task_id=context.task_id,
            mission_id=context.mission_id,
            workspace_id=context.workspace_id,
            status="completed",
            summary=step["summary"],
            findings=tuple(step.get("findings") or ()),
            recommendations=tuple(step.get("recommendations") or ()),
            evidence=tuple(step.get("evidence") or ()),
            confidence=step.get("confidence", 0.8),
            source_metadata={"providers": ["test-provider"], "usage_tokens": 120},
            correlation_id=context.correlation_id,
        )


WRITER_ENGINE = "content_intelligence"
WRITER_CAPABILITY = "draft.write"
REVIEWER_ENGINE = "meta_engine"
REVIEWER_CAPABILITY = "review.analyze"
REVIEW_REF = "witness:hebrew-text:proverbs-3-5-6"
CORRECT_EXPRESSION = "אֶל־בִּינָתְךָ אַל־תִּשָּׁעֵן"
INCORRECT_EXPRESSION = "עַל־בִּינָתְךָ אַל־תִּשָּׁעֵן"
ACCEPTANCE_CRITERION = "The supplied Hebrew expression matches the reviewer witness."


def _build_runtime(store: MemoryMissionStore, writer: ScriptedAdapter, reviewer: ScriptedAdapter):
    registry = AdapterRegistry()
    registry.register(writer)
    registry.register(reviewer)
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
    )


async def _complete_task(runtime, store, *, prefix: str):
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        capability=WRITER_CAPABILITY,
        idempotency_key=f"assign:{prefix}",
        correlation_id=f"corr:{prefix}",
    )
    approved_at = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}:{prefix}",
        correlation_id=f"corr:{prefix}",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        objective="Draft the requested proverb explanation.",
        inputs={"reference": "Proverbs 3:5-6"},
        idempotency_prefix=f"execute:{prefix}",
        correlation_id=f"corr:{prefix}",
    )


def _seed_task_payload(
    store: MemoryMissionStore, *, complexity: float, with_criteria: bool = True
):
    store.task["payload"]["complexity_score"] = complexity
    if with_criteria:
        store.task["payload"]["success_criteria"] = [ACCEPTANCE_CRITERION]


@pytest.mark.asyncio
async def test_simple_task_selects_minimal_workforce_and_skips_review():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.1, with_criteria=False)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Simple draft completed."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY, [{"summary": "Review not required."}]
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="simple")

    snapshot = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-simple",
        correlation_id="corr:simple",
    )

    state = snapshot.state_snapshot
    assert state["task_status"][store.task_id] == "completed"
    assert state.get("task_reviews", {}) == {}
    assert not any(
        str(agent.get("role") or "").lower() == "reviewer"
        for agent in state["agents"].values()
    )
    assert reviewer.calls == []

    verified = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="verification:simple",
        actor_id="operator-1",
        idempotency_key="verify-simple",
        correlation_id="corr:simple",
        auto_complete=True,
    )
    assert verified.state_snapshot["task_status"][store.task_id] == "verified"
    assert verified.status == "completed"


@pytest.mark.asyncio
async def test_complex_task_adds_independent_specialist_review():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Complex draft completed."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Independent review supports the draft.", "evidence": ({"ref": REVIEW_REF},)}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="complex")

    snapshot = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-complex",
        correlation_id="corr:complex",
    )

    state = snapshot.state_snapshot
    assert state["task_status"][store.task_id] == "review_required"
    review = state["task_reviews"][store.task_id][-1]
    assert review["status"] == "pending"
    assert review["policy"]["depth"] == REVIEW_DEPTH_INDEPENDENT
    assert review["policy"]["require_independent_reviewer"] is True
    reviewer_agent_id = review["reviewer_agent_ids"][0]
    reviewer_agent = state["agents"][reviewer_agent_id]
    assert reviewer_agent["role"] == "reviewer"
    assert reviewer_agent["engine_id"] == REVIEWER_ENGINE
    assert reviewer_agent["engine_id"] != state["task_assignments"][store.task_id]["engine_id"]
    assert reviewer_agent["status"] == "completed"
    assert len(reviewer.calls) == 1
    contribution = reviewer_agent["contribution"]
    assert contribution["execution_provenance"] == "advisory_adapter_invocation"
    assert contribution["adapter_invoked"] is True
    assert contribution["execution_attempt_id"]
    assert contribution["evidence"] == [{"ref": REVIEW_REF, "title": "", "url": ""}]
    assert review["authority"] == "none"
    assert review["side_effect_class"] == "advisory_only"
    lifecycle = summarize_review_lifecycle(state)
    assert lifecycle["items"][0]["persisted_adapter_execution_count"] == 1
    assert lifecycle["items"][0]["reviewer_executions"][0]["adapter_invoked"] is True
    assert lifecycle["items"][0]["reviewer_executions"][0]["evidence_refs"] == [REVIEW_REF]


@pytest.mark.asyncio
async def test_reviewer_challenge_causes_bounded_revision_and_re_review():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE,
        WRITER_CAPABILITY,
        [
            {
                "summary": f"The draft cites the incorrect expression {INCORRECT_EXPRESSION}.",
                "evidence": ({"ref": "draft:proverbs-3-5-6:v1"},),
            },
            {
                "summary": f"The revised draft cites the correct expression {CORRECT_EXPRESSION}.",
                "evidence": ({"ref": "draft:proverbs-3-5-6:v2"},),
            },
        ],
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [
            {
                "summary": (
                    "The draft uses the preposition עַל; the supplied witness reads אֶל "
                    f"in {CORRECT_EXPRESSION}."
                ),
                "findings": (
                    "Hebrew expression mismatch: expected אֶל before בִּינָתְךָ, found עַל.",
                ),
                "evidence": ({"ref": REVIEW_REF},),
            },
            {
                "summary": "The revised expression matches the supplied witness.",
                "evidence": ({"ref": REVIEW_REF},),
            },
        ],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="fixture")

    first = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-fixture-1",
        correlation_id="corr:fixture",
    )
    first_review = first.state_snapshot["task_reviews"][store.task_id][-1]
    first_reviewer = first_review["reviewer_agent_ids"][0]
    assert len(reviewer.calls) == 1
    first_contribution = first.state_snapshot["agents"][first_reviewer]["contribution"]
    assert first_contribution["execution_provenance"] == "advisory_adapter_invocation"
    assert first_contribution["adapter_invoked"] is True
    assert first_contribution["evidence"][0]["ref"] == REVIEW_REF

    challenge_id = "challenge-hebrew-expression-1"
    await runtime.raise_challenge(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        actor_type="engine",
        actor_engine_id=REVIEWER_ENGINE,
        reviewer_agent_id=first_reviewer,
        challenge_id=challenge_id,
        claim_id="claim-proverbs-3-5-hebrew",
        challenge=(
            "The drafted expression uses עַל; the supplied witness reads אֶל. "
            "The draft must be corrected before acceptance."
        ),
        evidence_refs=[REVIEW_REF],
        idempotency_key="challenge-event-hebrew-1",
        correlation_id="corr:fixture",
        round_number=1,
    )
    challenged = await runtime.record_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        reviewer_agent_id=first_reviewer,
        verdict="challenged",
        reason_codes=["hebrew_expression_mismatch"],
        findings=[
            "Hebrew expression mismatch: expected אֶל before בִּינָתְךָ, found עַל.",
        ],
        evidence_refs=[REVIEW_REF],
        challenge_id=challenge_id,
        idempotency_key="review-record-fixture-1",
        correlation_id="corr:fixture",
        actor_type="operator",
        actor_id="operator-1",
    )
    challenged_review = challenged.state_snapshot["task_reviews"][store.task_id][-1]
    assert challenged_review["status"] == "challenged"
    assert challenged_review["reviewer_engine"] == REVIEWER_ENGINE
    assert challenged_review["evidence_refs"] == [REVIEW_REF]
    assert any(
        str(item).startswith(f"review:{store.task_id}:")
        for item in challenged.state_snapshot["unresolved_disagreements"]
    )

    revised = await runtime.request_task_revision(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="revision-request-fixture-1",
        correlation_id="corr:fixture",
        actor_id="operator-1",
        actor_type="operator",
    )
    assert revised.state_snapshot["task_status"][store.task_id] == "revision_requested"
    assert revised.state_snapshot["task_revision_rounds"][store.task_id] == 1
    assert revised.state_snapshot["task_revisions"][store.task_id][-1]["findings"]

    await runtime.reassign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        capability=WRITER_CAPABILITY,
        idempotency_key="reassign-fixture-1",
        correlation_id="corr:fixture",
    )
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc),
        idempotency_key="director-task-approval:fixture:revision-1",
        correlation_id="corr:fixture",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        objective="Revise the draft using the reviewer's persisted finding.",
        inputs={"finding": "replace עַל with אֶל", "witness_ref": REVIEW_REF},
        idempotency_prefix="execute:fixture:revision-1",
        correlation_id="corr:fixture",
    )
    assert CORRECT_EXPRESSION in store.task["payload"]["result"]["summary"]
    assert len(writer.calls) == 2

    second = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-fixture-2",
        correlation_id="corr:fixture",
    )
    second_review = second.state_snapshot["task_reviews"][store.task_id][-1]
    assert second_review["round"] == 2
    second_reviewer = second_review["reviewer_agent_ids"][0]
    assert second_reviewer != first_reviewer
    assert len(reviewer.calls) == 2
    passed = await runtime.record_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        reviewer_agent_id=second_reviewer,
        verdict="passed",
        reason_codes=["hebrew_expression_verified"],
        findings=["Revised expression matches the supplied witness."],
        evidence_refs=[REVIEW_REF],
        idempotency_key="review-record-fixture-2",
        correlation_id="corr:fixture",
        actor_type="operator",
        actor_id="operator-1",
    )
    assert passed.state_snapshot["task_reviews"][store.task_id][-1]["status"] == "passed"
    assert passed.state_snapshot["unresolved_disagreements"] == []
    assert all(
        item.get("status") == "resolved"
        for item in passed.state_snapshot["collaboration_disagreements"]
    )

    verified = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="verification:fixture",
        actor_id="operator-1",
        idempotency_key="verify-fixture",
        correlation_id="corr:fixture",
        acceptance_evidence=[
            {
                "criterion": ACCEPTANCE_CRITERION,
                "met": True,
                "evidence_refs": [REVIEW_REF],
            }
        ],
        auto_complete=True,
    )
    assert verified.state_snapshot["task_status"][store.task_id] == "verified"
    assert verified.status == "completed"
    assert verified.state_snapshot["task_results"][store.task_id]["acceptance"]["criteria"]


@pytest.mark.asyncio
async def test_complex_task_cannot_be_verified_without_independent_review():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Complex draft completed."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY, [{"summary": "Review."}]
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="no-review")

    with pytest.raises(MissionTransitionRejected, match="task_independent_review_required"):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="verification:no-review",
            actor_id="operator-1",
            idempotency_key="verify-no-review",
            correlation_id="corr:no-review",
            auto_complete=True,
        )
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "completed"
    assert snapshot.status != "completed"


@pytest.mark.asyncio
async def test_unresolved_challenge_prevents_acceptance_and_completion():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE,
        WRITER_CAPABILITY,
        [{"summary": f"Incorrect expression {INCORRECT_EXPRESSION}."}],
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Challenge.", "evidence": ({"ref": REVIEW_REF},)}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="unresolved")
    requested = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-unresolved",
        correlation_id="corr:unresolved",
    )
    reviewer_id = requested.state_snapshot["task_reviews"][store.task_id][-1]["reviewer_agent_ids"][0]
    await runtime.raise_challenge(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        actor_type="engine",
        actor_engine_id=REVIEWER_ENGINE,
        reviewer_agent_id=reviewer_id,
        challenge_id="challenge-unresolved",
        claim_id="claim-unresolved",
        challenge="The expression is not supported by the supplied witness.",
        evidence_refs=[REVIEW_REF],
        idempotency_key="challenge-event-unresolved",
        correlation_id="corr:unresolved",
        round_number=1,
    )
    await runtime.record_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        reviewer_agent_id=reviewer_id,
        verdict="challenged",
        reason_codes=["unsupported_expression"],
        findings=["The expression is not supported by the supplied witness."],
        evidence_refs=[REVIEW_REF],
        challenge_id="challenge-unresolved",
        idempotency_key="review-record-unresolved",
        correlation_id="corr:unresolved",
        actor_type="operator",
        actor_id="operator-1",
    )

    with pytest.raises(
        MissionTransitionRejected,
        match="task_(independent_)?review_not_passed",
    ):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="verification:unresolved",
            actor_id="operator-1",
            idempotency_key="verify-unresolved",
            correlation_id="corr:unresolved",
            auto_complete=True,
        )
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.status != "completed"
    assert snapshot.state_snapshot["task_status"][store.task_id] == "review_required"
    assert snapshot.state_snapshot["unresolved_disagreements"]


@pytest.mark.asyncio
async def test_revision_limit_exhaustion_terminates_safely():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": INCORRECT_EXPRESSION}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [
            {"summary": "Still incorrect.", "evidence": ({"ref": REVIEW_REF},)},
            {"summary": "Still incorrect after revision.", "evidence": ({"ref": REVIEW_REF},)},
        ],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="limit")

    for round_number in (1, 2):
        requested = await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key=f"review-request-limit-{round_number}",
            correlation_id="corr:limit",
        )
        review = requested.state_snapshot["task_reviews"][store.task_id][-1]
        reviewer_id = review["reviewer_agent_ids"][0]
        assert review["policy"]["max_revision_rounds"] == 1
        challenge_id = f"challenge-limit-{round_number}"
        await runtime.raise_challenge(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            actor_type="engine",
            actor_engine_id=REVIEWER_ENGINE,
            reviewer_agent_id=reviewer_id,
            challenge_id=challenge_id,
            claim_id=f"claim-limit-{round_number}",
            challenge="Still not supported by the witness.",
            evidence_refs=[REVIEW_REF],
            idempotency_key=f"challenge-event-limit-{round_number}",
            correlation_id="corr:limit",
            round_number=round_number,
        )
        await runtime.record_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            reviewer_agent_id=reviewer_id,
            verdict="challenged",
            reason_codes=["unsupported_expression"],
            findings=["Still not supported by the witness."],
            evidence_refs=[REVIEW_REF],
            challenge_id=challenge_id,
            idempotency_key=f"review-record-limit-{round_number}",
            correlation_id="corr:limit",
            actor_type="operator",
            actor_id="operator-1",
        )
        if round_number == 1:
            await runtime.request_task_revision(
                mission_id=store.mission_id,
                workspace_id=store.workspace_id,
                task_id=store.task_id,
                idempotency_key="revision-request-limit-1",
                correlation_id="corr:limit",
                actor_id="operator-1",
                actor_type="operator",
            )
            await runtime.reassign_task(
                mission_id=store.mission_id,
                workspace_id=store.workspace_id,
                task_id=store.task_id,
                engine_id=WRITER_ENGINE,
                capability=WRITER_CAPABILITY,
                idempotency_key="reassign-limit-1",
                correlation_id="corr:limit",
            )
            await runtime.approve_task(
                mission_id=store.mission_id,
                workspace_id=store.workspace_id,
                task_id=store.task_id,
                operator_id="operator-1",
                approved_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
                idempotency_key="director-task-approval:limit:revision-1",
                correlation_id="corr:limit",
            )
            await runtime.execute_approved_task(
                mission_id=store.mission_id,
                workspace_id=store.workspace_id,
                task_id=store.task_id,
                engine_id=WRITER_ENGINE,
                objective="Revise.",
                inputs={},
                idempotency_prefix="execute:limit:revision-1",
                correlation_id="corr:limit",
            )

    with pytest.raises(MissionTransitionRejected, match="task_revision_limit_exceeded"):
        await runtime.request_task_revision(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="revision-request-limit-2",
            correlation_id="corr:limit",
            actor_id="operator-1",
            actor_type="operator",
        )
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.status == "running"
    assert snapshot.state_snapshot["task_status"][store.task_id] == "review_required"
    assert snapshot.state_snapshot["task_revision_rounds"][store.task_id] == 1


@pytest.mark.asyncio
async def test_review_budget_exhaustion_fails_closed():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.9)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY, [{"summary": "Review."}]
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="budget")
    store.row["state_snapshot"]["budget"]["max_tokens"] = 100
    store.row["state_snapshot"]["budget"]["tokens_used"] = 0

    with pytest.raises(MissionTransitionRejected, match="review_budget_insufficient"):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="review-request-budget",
            correlation_id="corr:budget",
            reviewer_estimated_tokens=1500,
        )


@pytest.mark.asyncio
async def test_cross_workspace_review_access_is_denied():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY, [{"summary": "Review."}]
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="cross-workspace")

    with pytest.raises(MissionRuntimeNotFound):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id="workspace-other",
            task_id=store.task_id,
            idempotency_key="review-request-cross-workspace",
            correlation_id="corr:cross-workspace",
        )
    assert not any(
        str(agent.get("role") or "").lower() == "reviewer"
        for agent in store.row["state_snapshot"]["agents"].values()
    )


@pytest.mark.asyncio
async def test_duplicate_review_request_is_idempotent():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY, [{"summary": "Review."}]
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="idempotent")

    first = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-idempotent",
        correlation_id="corr:idempotent",
    )
    second = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-idempotent",
        correlation_id="corr:idempotent",
    )
    assert first.version == second.version
    reviews = second.state_snapshot["task_reviews"][store.task_id]
    assert len(reviews) == 1
    reviewer_agents = [
        agent for agent in second.state_snapshot["agents"].values()
        if str(agent.get("role") or "").lower() == "reviewer"
    ]
    assert len(reviewer_agents) == 1
    assert len(reviewer.calls) == 1


@pytest.mark.asyncio
async def test_review_verdict_requires_persisted_adapter_execution():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Review.", "evidence": ({"ref": REVIEW_REF},)}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="no-adapter-proof")
    requested = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-no-adapter-proof",
        correlation_id="corr:no-adapter-proof",
    )
    reviewer_id = requested.state_snapshot["task_reviews"][store.task_id][-1][
        "reviewer_agent_ids"
    ][0]
    contribution = store.row["state_snapshot"]["agents"][reviewer_id]["contribution"]
    contribution["execution_provenance"] = "operator_attested"
    contribution["adapter_invoked"] = False

    with pytest.raises(
        MissionTransitionRejected,
        match="task_review_requires_persisted_adapter_execution",
    ):
        await runtime.record_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            reviewer_agent_id=reviewer_id,
            verdict="passed",
            reason_codes=["reviewed"],
            findings=[],
            evidence_refs=[REVIEW_REF],
            idempotency_key="review-record-no-adapter-proof",
            correlation_id="corr:no-adapter-proof",
            actor_type="operator",
            actor_id="operator-1",
        )


@pytest.mark.asyncio
async def test_review_path_grants_no_external_authority():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Review.", "evidence": ({"ref": REVIEW_REF},)}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="authority")
    requested = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-authority",
        correlation_id="corr:authority",
    )
    reviewer_id = requested.state_snapshot["task_reviews"][store.task_id][-1]["reviewer_agent_ids"][0]
    await runtime.record_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        reviewer_agent_id=reviewer_id,
        verdict="passed",
        reason_codes=["verified"],
        findings=[],
        evidence_refs=[REVIEW_REF],
        idempotency_key="review-record-authority",
        correlation_id="corr:authority",
        actor_type="operator",
        actor_id="operator-1",
    )
    state = (
        await runtime.load_snapshot(mission_id=store.mission_id, workspace_id=store.workspace_id)
    ).state_snapshot
    review = state["task_reviews"][store.task_id][-1]
    agent = state["agents"][reviewer_id]
    assert review["authority"] == "none"
    assert review["side_effect_class"] == "advisory_only"
    assert agent["contribution"]["authority"] == "none"
    assert agent["contribution"]["side_effect_class"] == "advisory_only"
    assert store.task["status"] == "completed"
    assert not any(event["event_type"] == "external.publish" for event in store.events)


def test_review_policy_derivation_is_bounded_and_deterministic():
    simple = derive_review_policy(complexity_score=0.1, risk_level="low")
    complex_ = derive_review_policy(complexity_score=0.7, risk_level="low")
    high_risk = derive_review_policy(complexity_score=0.2, risk_level="high")
    blocked = derive_review_policy(
        complexity_score=0.9, risk_level="high", budget_exhausted=True
    )
    assert simple.depth == REVIEW_DEPTH_NONE
    assert simple.require_independent_reviewer is False
    assert complex_.depth == REVIEW_DEPTH_INDEPENDENT
    assert complex_.max_revision_rounds == 1
    assert high_risk.require_independent_reviewer is True
    assert blocked.depth == "blocked"
    assert blocked.max_revision_rounds == 0


def test_review_projection_reports_only_persisted_reviewer_evidence():
    state = {
        "agents": {},
        "task_reviews": {
            "task-1": [
                {
                    "round": 1,
                    "status": "challenged",
                    "policy": {
                        "depth": "independent",
                        "require_independent_reviewer": True,
                        "max_revision_rounds": 1,
                    },
                    "reviewer_agent_ids": ["review-agent-1"],
                    "reviewer_engine": "engine-b",
                    "verdict": "challenged",
                    "reason_codes": ["seeded_mismatch"],
                    "evidence_refs": ["witness:seeded"],
                }
            ]
        },
        "task_revisions": {"task-1": [{"revision_round": 1, "findings": ["Seeded."]}]},
        "task_revision_rounds": {"task-1": 1},
    }
    summary = summarize_review_lifecycle(state)
    assert summary["status"] == "available"
    assert summary["challenged_count"] == 1
    assert summary["revision_count"] == 1
    assert summary["items"][0]["persisted_reviewer_count"] == 0
    assert summary["items"][0]["reviewer_agent_ids"] == ["review-agent-1"]
    assert summary["authority"] == "none"
    assert summary["execution_authority_granted"] is False
