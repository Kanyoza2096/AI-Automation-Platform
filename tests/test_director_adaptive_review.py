"""Adaptive collaborative execution lifecycle tests.

The Hebrew text in this file is deterministic test evidence only. It does not
assert theological correctness, authorise publishing, or expand any trust
boundary.
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from services.director.orchestration import (
    AdapterRegistry,
    EngineContribution,
    MissionOrchestrationRuntime,
    MissionRuntimeNotFound,
    MissionTransitionRejected,
    build_default_adapter_registry,
)
from services.director.orchestration.workspace_authorization import WorkspaceAuthorizationDenied
from services.director.orchestration.mission_control_projection import (
    summarize_review_lifecycle,
)
from services.director.orchestration.review_policy import (
    REVIEW_DEPTH_INDEPENDENT,
    REVIEW_DEPTH_NONE,
    derive_review_policy,
)
from services.director.evidence_verification import (
    build_verification_record,
    evidence_hashes_for_refs,
)
from tests.test_director_mission_runtime import MemoryMissionStore
from tests.verification_support import (
    attach_trusted_verification,
    issue_with_authority_key,
)


class ScriptedAdapter:
    """Registered advisory adapter with deterministic, per-call scripted output."""

    scope_type = "workspace"
    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(
        self,
        engine_id: str,
        capability: str,
        script: list[dict],
        *,
        review_capabilities: frozenset[str] | None = None,
    ):
        self.engine_id = engine_id
        self.capabilities = frozenset({capability})
        self.review_capabilities = frozenset(
            review_capabilities
            if review_capabilities is not None
            else ({capability} if capability.startswith("review.") else ())
        )
        self.script = list(script)
        self.calls = []

    async def invoke(self, context):
        self.calls.append(context)
        step = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        review_result = {}
        review_evidence = []
        if self.review_capabilities and step.get("review") is not False:
            explicit = step.get("review")
            review_result = dict(explicit) if isinstance(explicit, dict) else {}
            review_evidence = [
                dict(item)
                for item in (context.inputs.get("review_evidence") or ())
                if isinstance(item, dict) and item.get("ref")
            ]
            evidence_refs = [
                str(item.get("ref"))
                for item in (review_evidence or (step.get("evidence") or ()))
                if isinstance(item, dict) and item.get("ref")
            ]
            if not review_result:
                findings = list(step.get("findings") or ())
                review_result = {
                    "verdict": "challenged" if findings else "passed",
                    "reason_codes": list(step.get("reason_codes") or (
                        ["review_challenged"] if findings else ["review_passed"]
                    )),
                    "findings": findings,
                    "evidence_refs": evidence_refs,
                }
            review_result.setdefault(
                "reviewed_result_digest", context.inputs.get("reviewed_result_digest")
            )
            review_result.setdefault("review_round", context.inputs.get("review_round"))
            if review_result.get("verdict") == "passed":
                refs = list(review_result.get("evidence_refs") or [])
                review_result.setdefault("criteria", [
                    {
                        "criterion": str(criterion),
                        "met": True,
                        "evidence_refs": refs,
                    }
                    for criterion in (context.inputs.get("success_criteria") or [])
                ])
        contribution_evidence = [dict(item) for item in (step.get("evidence") or ()) if isinstance(item, dict)]
        if self.engine_id == WRITER_ENGINE:
            # Persist source text in the writer's exact task evidence event so
            # the production materializer can test real scoped evidence reads.
            source = next((item for item in contribution_evidence if item.get("ref") == REVIEW_REF), None)
            if source is None:
                source = {"ref": REVIEW_REF}
                contribution_evidence.append(source)
            source.setdefault(
                "snippet",
                f"Canonical witness for the task: {CORRECT_EXPRESSION}",
            )
        if self.review_capabilities and review_evidence:
            contribution_evidence = review_evidence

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
            evidence=tuple(contribution_evidence),
            confidence=step.get("confidence", 0.8),
            source_metadata={
                "providers": ["nvidia_nim" if not self.review_capabilities else "cloudflare_ai"],
                "provider": "cloudflare_ai" if self.review_capabilities else "nvidia_nim",
                "model": (
                    "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
                    if self.review_capabilities
                    else "poolside/laguna-xs-2.1"
                ),
                "model_independence_verified": bool(self.review_capabilities),
                "usage_tokens": 120,
            },
            review_result=review_result,
            correlation_id=context.correlation_id,
        )


class FailingReviewerAdapter:
    """Review-capable adapter whose invocation outcome is unknown."""

    scope_type = "workspace"
    max_concurrency = 1
    timeout_seconds = 5.0

    def __init__(self):
        self.engine_id = "independent_reviewer"
        self.capabilities = frozenset({"review.evaluate"})
        self.review_capabilities = frozenset({"review.evaluate"})
        self.calls = []

    async def invoke(self, context):
        self.calls.append(context)
        raise RuntimeError("seeded_reviewer_outcome_unknown")


WRITER_ENGINE = "content_drafting"
WRITER_CAPABILITY = "content.draft_text"
REVIEWER_ENGINE = "independent_reviewer"
REVIEWER_CAPABILITY = "review.evaluate"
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


async def _complete_task_with_review(runtime, store, *, prefix: str):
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
    snapshot, _, review_error = await runtime.execute_approved_task_with_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        objective="Draft the requested proverb explanation.",
        inputs={"reference": "Proverbs 3:5-6"},
        idempotency_prefix=f"execute:{prefix}",
        correlation_id=f"corr:{prefix}",
        operator_id="operator-1",
    )
    assert review_error is None
    return snapshot


def _seed_task_payload(
    store: MemoryMissionStore, *, complexity: float, risk: str = "low", with_criteria: bool = True
):
    store.task["payload"]["complexity_score"] = complexity
    store.task["payload"]["risk"] = risk
    store.task["payload"]["allowed_specialists"] = [
        {"engine_id": WRITER_ENGINE, "capability": WRITER_CAPABILITY},
        {"engine_id": REVIEWER_ENGINE, "capability": REVIEWER_CAPABILITY},
    ]
    if with_criteria:
        store.task["payload"]["success_criteria"] = [ACCEPTANCE_CRITERION]


def _independent_verification_record(store: MemoryMissionStore, runtime, *, verification_id: str):
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    evidence_refs = tuple(task_result.get("evidence_refs") or ())
    authority, _, registry = attach_trusted_verification(
        runtime,
        evidence_refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id="independent-reviewer",
        producer_id=str(task_result.get("engine_id") or ""),
        method="independent_review",
        independent=True,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result="PASS",
        reason="independent review of persisted task evidence",
    )
    issued = issue_with_authority_key(authority, record)
    registry.add_verification(issued)
    return issued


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
        verification=_independent_verification_record(
            store, runtime, verification_id="verification-simple"
        ),
    )
    assert verified.state_snapshot["task_status"][store.task_id] == "verified"
    assert verified.status == "completed"


@pytest.mark.asyncio
async def test_complex_task_completion_automatically_dispatches_required_review():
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
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        capability=WRITER_CAPABILITY,
        idempotency_key="assign:auto-review",
        correlation_id="corr:auto-review",
    )
    approved_at = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}:auto-review",
        correlation_id="corr:auto-review",
    )

    snapshot, contribution, review_error = await runtime.execute_approved_task_with_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        objective="Draft the requested proverb explanation.",
        inputs={"reference": "Proverbs 3:5-6"},
        idempotency_prefix="execute:auto-review",
        correlation_id="corr:auto-review",
        operator_id="operator-1",
    )

    assert contribution.status == "completed"
    assert review_error is None
    assert len(reviewer.calls) == 1
    state = snapshot.state_snapshot
    assert state["task_status"][store.task_id] == "review_required"
    latest = state["task_reviews"][store.task_id][-1]
    assert latest["status"] == "passed"
    assert latest["reviewer_wave_id"]
    assert latest["reviewer_agent_ids"]


@pytest.mark.asyncio
async def test_simple_task_completion_auto_review_skips_without_reviewer():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.1, with_criteria=False)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Simple draft completed."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY, [{"summary": "Review not required."}]
    )
    runtime = _build_runtime(store, writer, reviewer)
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        capability=WRITER_CAPABILITY,
        idempotency_key="assign:auto-skip",
        correlation_id="corr:auto-skip",
    )
    approved_at = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}:auto-skip",
        correlation_id="corr:auto-skip",
    )

    snapshot, contribution, review_error = await runtime.execute_approved_task_with_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        objective="Draft a simple note.",
        inputs={},
        idempotency_prefix="execute:auto-skip",
        correlation_id="corr:auto-skip",
        operator_id="operator-1",
    )

    assert contribution.status == "completed"
    assert review_error is None
    assert reviewer.calls == []
    state = snapshot.state_snapshot
    assert state["task_status"][store.task_id] == "completed"
    assert state.get("task_reviews", {}) == {}


@pytest.mark.asyncio
async def test_auto_review_malformed_reviewer_output_fails_closed():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Complex draft completed."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "I reviewed it.", "review": False}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        capability=WRITER_CAPABILITY,
        idempotency_key="assign:malformed",
        correlation_id="corr:malformed",
    )
    approved_at = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}:malformed",
        correlation_id="corr:malformed",
    )

    snapshot, _, review_error = await runtime.execute_approved_task_with_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        objective="Draft the requested proverb explanation.",
        inputs={},
        idempotency_prefix="execute:malformed",
        correlation_id="corr:malformed",
        operator_id="operator-1",
    )

    assert review_error == "review_result_missing"
    assert len(reviewer.calls) == 1
    state = snapshot.state_snapshot
    assert state["task_status"][store.task_id] == "completed"
    assert state.get("task_reviews", {}) == {}
    with pytest.raises(MissionTransitionRejected):
        await runtime.verify_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            verification_ref="verification:malformed",
            actor_id="operator-1",
            idempotency_key="verify-malformed",
            correlation_id="corr:malformed",
        )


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
    assert review["status"] == "passed"
    assert review["review_result"]["verdict"] == "passed"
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
    assert contribution["evidence"][0]["ref"] == REVIEW_REF
    assert len(contribution["evidence"][0]["snippet_sha256"]) == 64
    assert reviewer.calls[0].inputs["review_evidence"][0]["snippet"] == (
        f"Canonical witness for the task: {CORRECT_EXPRESSION}"
    )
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
    first = await _complete_task_with_review(runtime, store, prefix="fixture")

    first_review = first.state_snapshot["task_reviews"][store.task_id][-1]
    first_reviewer = first_review["reviewer_agent_ids"][0]
    assert first_review["status"] == "challenged"
    assert first_review["review_result"]["verdict"] == "challenged"
    assert first_review["reviewer_wave_id"]
    assert INCORRECT_EXPRESSION in reviewer.calls[0].inputs["completed_summary"]
    assert reviewer.calls[0].inputs["reviewed_result_digest"]
    assert len(reviewer.calls) == 1
    first_contribution = first.state_snapshot["agents"][first_reviewer]["contribution"]
    assert first_contribution["execution_provenance"] == "advisory_adapter_invocation"
    assert first_contribution["adapter_invoked"] is True
    assert first_contribution["evidence"][0]["ref"] == REVIEW_REF
    assert any(
        str(item).startswith(f"review:{store.task_id}:")
        for item in first.state_snapshot["unresolved_disagreements"]
    )

    revised, revision_contribution = await runtime.execute_task_revision(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="revision-execute-fixture-1",
        correlation_id="corr:fixture",
        operator_id="operator-1",
        approved_at=datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc),
    )
    assert revision_contribution is not None
    assert revision_contribution.status == "completed"
    assert revised.state_snapshot["task_status"][store.task_id] == "review_required"
    assert revised.state_snapshot["task_revision_rounds"][store.task_id] == 1
    assert revised.state_snapshot["task_revisions"][store.task_id][-1]["findings"]
    assert CORRECT_EXPRESSION in store.task["payload"]["result"]["summary"]
    assert len(writer.calls) == 2

    second_review = revised.state_snapshot["task_reviews"][store.task_id][-1]
    assert second_review["round"] == 2
    assert second_review["status"] == "passed"
    assert second_review["review_result"]["verdict"] == "passed"
    second_reviewer = second_review["reviewer_agent_ids"][0]
    assert second_reviewer != first_reviewer
    assert len(reviewer.calls) == 2
    assert revised.state_snapshot["unresolved_disagreements"] == []
    assert all(
        item.get("status") == "resolved"
        for item in revised.state_snapshot["collaboration_disagreements"]
    )

    replayed_snapshot, replayed_contribution = await runtime.execute_task_revision(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="revision-execute-fixture-1",
        correlation_id="corr:fixture",
        operator_id="operator-1",
        approved_at=datetime(2026, 12, 13, 13, 0, tzinfo=timezone.utc),
    )
    assert replayed_contribution is None
    assert replayed_snapshot.version == revised.version
    assert len(writer.calls) == 2
    assert len(reviewer.calls) == 2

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
        verification=_independent_verification_record(
            store, runtime, verification_id="verification-fixture"
        ),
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
        [{
            "summary": "Challenge.",
            "findings": ("The expression is not supported by the supplied witness.",),
            "evidence": ({"ref": REVIEW_REF},),
        }],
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
    assert requested.state_snapshot["task_reviews"][store.task_id][-1]["status"] == "challenged"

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
            {
                "summary": "Still incorrect.",
                "findings": ("Still not supported by the witness.",),
                "evidence": ({"ref": REVIEW_REF},),
            },
            {
                "summary": "Still incorrect after revision.",
                "findings": ("Still not supported by the witness after revision.",),
                "evidence": ({"ref": REVIEW_REF},),
            },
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
        assert review["status"] == "challenged"
        assert review["policy"]["max_revision_rounds"] == 1
        if round_number == 1:
            _, revision_contribution = await runtime.execute_task_revision(
                mission_id=store.mission_id,
                workspace_id=store.workspace_id,
                task_id=store.task_id,
                idempotency_key="revision-execute-limit-1",
                correlation_id="corr:limit",
                operator_id="operator-1",
                approved_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
            )
            assert revision_contribution is not None

    with pytest.raises(MissionTransitionRejected, match="task_revision_limit_exceeded"):
        await runtime.execute_task_revision(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="revision-execute-limit-2",
            correlation_id="corr:limit",
            operator_id="operator-1",
            approved_at=datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc),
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
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Review.", "evidence": ({"ref": REVIEW_REF},)}],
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
async def test_review_verdict_requires_structured_reviewer_result():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{
            "summary": "Review.",
            "evidence": ({"ref": REVIEW_REF},),
            "review": False,
        }],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="no-adapter-proof")
    with pytest.raises(MissionTransitionRejected, match="review_result_missing"):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="review-request-no-adapter-proof",
            correlation_id="corr:no-adapter-proof",
        )
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "completed"
    assert snapshot.state_snapshot.get("task_reviews", {}) == {}




@pytest.mark.asyncio
async def test_review_depth_cannot_be_downgraded_by_caller_overrides():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.85, risk="critical")
    writer = ScriptedAdapter(
        WRITER_ENGINE,
        WRITER_CAPABILITY,
        [{
            "summary": "High-risk task completed.",
            "evidence": ({
                "ref": "witness:critical-second-source",
                "snippet": "Second persisted source for the critical review.",
            },),
        }],
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY,
        [{"summary": "Independent review completed.", "evidence": ({"ref": REVIEW_REF},)}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="canonical-review-policy")

    # The runtime API has no caller-supplied complexity/risk parameters at all.
    with pytest.raises(TypeError):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="review-canonical-policy-override",
            correlation_id="corr:canonical-policy-override",
            complexity_score=0.0,
            risk_level="low",
        )

    snapshot = await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-canonical-policy",
        correlation_id="corr:canonical-policy",
        reviewer_estimated_tokens=100,
    )
    review = snapshot.state_snapshot["task_reviews"][store.task_id][-1]
    assert review["policy"]["depth"] == REVIEW_DEPTH_INDEPENDENT
    assert review["policy"]["require_independent_reviewer"] is True
    assert review["policy"]["complexity_score"] == 1.0
    assert review["policy"]["risk_level"] == "critical"
    reviewer_id = review["reviewer_agent_ids"][0]
    assert snapshot.state_snapshot["agents"][reviewer_id]["estimated_tokens"] == 1500
    assert len(reviewer.calls) == 1


@pytest.mark.asyncio
async def test_malformed_canonical_complexity_fails_closed():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE, REVIEWER_CAPABILITY, [{"summary": "Review."}]
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="malformed-review-policy")
    store.task["payload"]["complexity_score"] = "0.1"

    with pytest.raises(ValueError, match="review_complexity_score_invalid"):
        await runtime.request_task_review(
            mission_id=store.mission_id, workspace_id=store.workspace_id,
            task_id=store.task_id, idempotency_key="review-malformed-policy",
            correlation_id="corr:malformed-policy",
        )
    assert reviewer.calls == []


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
    state = (
        await runtime.load_snapshot(mission_id=store.mission_id, workspace_id=store.workspace_id)
    ).state_snapshot
    review = state["task_reviews"][store.task_id][-1]
    agent = state["agents"][reviewer_id]
    assert review["status"] == "passed"
    assert review["authority"] == "none"
    assert review["side_effect_class"] == "advisory_only"
    assert agent["contribution"]["authority"] == "none"
    assert agent["contribution"]["side_effect_class"] == "advisory_only"
    assert store.task["status"] == "completed"
    assert not any(event["event_type"] == "external.publish" for event in store.events)


def test_production_registry_registers_only_the_dedicated_independent_reviewer():
    registry = build_default_adapter_registry(
        director_store=SimpleNamespace(
            brand_belongs_to_workspace=lambda brand_id, workspace_id: True
        )
    )
    described = registry.describe()
    reviewers = [item for item in described if item["review_capabilities"]]
    assert len(reviewers) == 1
    assert reviewers[0]["engine_id"] == "independent_reviewer"
    assert reviewers[0]["scope_type"] == "workspace"
    assert reviewers[0]["authority"] == "none"
    assert reviewers[0]["review_capabilities"] == ["review.evaluate"]


@pytest.mark.asyncio
async def test_review_fails_closed_without_a_registered_review_specialist():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.9)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "High-complexity draft."}]
    )
    registry = AdapterRegistry()
    registry.register(writer)
    runtime = MissionOrchestrationRuntime(
        store=store, adapters=registry, task_state_callback=lambda *args: None
    )
    await runtime.assign_task(
        mission_id=store.mission_id, workspace_id=store.workspace_id,
        task_id=store.task_id, engine_id=WRITER_ENGINE, capability=WRITER_CAPABILITY,
        idempotency_key="assign:prod-no-review", correlation_id="corr:prod-no-review",
    )
    approved_at = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id, workspace_id=store.workspace_id,
        task_id=store.task_id, operator_id="operator-1", approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}:prod-no-review",
        correlation_id="corr:prod-no-review",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id, workspace_id=store.workspace_id,
        task_id=store.task_id, engine_id=WRITER_ENGINE,
        objective="Draft the requested task.", inputs={},
        idempotency_prefix="execute:prod-no-review",
        correlation_id="corr:prod-no-review", operator_id="operator-1",
    )

    with pytest.raises(
        MissionTransitionRejected, match="review_blocked_no_authorized_reviewer"
    ):
        await runtime.request_task_review(
            mission_id=store.mission_id, workspace_id=store.workspace_id,
            task_id=store.task_id, idempotency_key="review-request-prod-no-review",
            correlation_id="corr:prod-no-review",
        )


@pytest.mark.asyncio
async def test_generic_non_review_adapter_is_not_selected_as_reviewer():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    store.task["payload"]["allowed_specialists"] = [
        {"engine_id": WRITER_ENGINE, "capability": WRITER_CAPABILITY},
        {"engine_id": "condition_engine", "capability": "calculate_brand_health"},
    ]
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    generic = ScriptedAdapter(
        "condition_engine", "calculate_brand_health", [{"summary": "Health snapshot."}]
    )
    runtime = _build_runtime(store, writer, generic)
    await _complete_task(runtime, store, prefix="generic")

    with pytest.raises(
        MissionTransitionRejected, match="review_blocked_no_authorized_reviewer"
    ):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="review-request-generic",
            correlation_id="corr:generic",
        )
    assert generic.calls == []
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "completed"
    assert snapshot.state_snapshot.get("task_reviews", {}) == {}


@pytest.mark.asyncio
async def test_unauthorized_reviewer_is_not_selected():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    store.task["payload"]["allowed_specialists"] = [
        {"engine_id": WRITER_ENGINE, "capability": WRITER_CAPABILITY},
    ]
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Review.", "evidence": ({"ref": REVIEW_REF},)}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="unauthorized")

    # Registration and review capability do not grant workspace permission.
    store.workspace_admission_policy["allowed_specialists"] = [
        pair for pair in store.workspace_admission_policy["allowed_specialists"]
        if pair != {"engine_id": REVIEWER_ENGINE, "capability": REVIEWER_CAPABILITY}
    ]
    with pytest.raises(WorkspaceAuthorizationDenied, match="specialist_not_authorized"):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="review-request-unauthorized",
            correlation_id="corr:unauthorized",
        )
    assert reviewer.calls == []


@pytest.mark.asyncio
async def test_review_missing_evidence_fails_closed():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{
            "summary": "Review without evidence.",
            "review": {
                "verdict": "passed",
                "reason_codes": ["review_passed"],
                "findings": [],
                "evidence_refs": [],
            },
        }],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="missing-evidence")

    with pytest.raises(
        MissionTransitionRejected, match="review_result_evidence_missing"
    ):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="review-request-missing-evidence",
            correlation_id="corr:missing-evidence",
        )
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "completed"
    assert snapshot.state_snapshot.get("task_reviews", {}) == {}


@pytest.mark.asyncio
async def test_reviewer_unknown_outcome_blocks_acceptance():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    store.task["payload"]["allowed_specialists"] = [
        {"engine_id": WRITER_ENGINE, "capability": WRITER_CAPABILITY},
        {"engine_id": REVIEWER_ENGINE, "capability": REVIEWER_CAPABILITY},
    ]
    writer = ScriptedAdapter(
        WRITER_ENGINE, WRITER_CAPABILITY, [{"summary": "Draft."}]
    )
    reviewer = FailingReviewerAdapter()
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="unknown")

    with pytest.raises(
        MissionTransitionRejected, match="reviewer_wave_not_completed"
    ):
        await runtime.request_task_review(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            idempotency_key="review-request-unknown",
            correlation_id="corr:unknown",
        )
    snapshot = await runtime.load_snapshot(
        mission_id=store.mission_id, workspace_id=store.workspace_id
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "completed"
    assert snapshot.state_snapshot.get("task_reviews", {}) == {}
    assert len(reviewer.calls) == 1
    assert any(
        wave["status"] == "needs_reconciliation"
        for wave in store.worker_waves.values()
    )
    assert any(
        agent.get("status") == "outcome_unknown"
        for agent in snapshot.state_snapshot["agents"].values()
    )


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


@pytest.mark.asyncio
async def test_review_materialization_preserves_long_evidence_reference_ids():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.7)
    long_ref = "evidence://workspace/task/" + ("x" * 128)
    writer = ScriptedAdapter(
        WRITER_ENGINE,
        WRITER_CAPABILITY,
        [{
            "summary": "Draft with long evidence reference.",
            "evidence": ({
                "ref": long_ref,
                "snippet": "Long reference source content used for independent review.",
            },),
        }],
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Independent review used all persisted sources."}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="long-evidence-ref")

    await runtime.request_task_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        idempotency_key="review-request-long-evidence-ref",
        correlation_id="corr:long-evidence-ref",
    )

    materialized_refs = {
        item["ref"] for item in reviewer.calls[0].inputs["review_evidence"]
    }
    assert long_ref in materialized_refs
    assert REVIEW_REF in materialized_refs
    assert store.task["status"] == "completed"


@pytest.mark.asyncio
async def test_auto_review_permission_hold_preserves_completed_task_result():
    store = MemoryMissionStore()
    _seed_task_payload(store, complexity=0.9)
    writer = ScriptedAdapter(
        WRITER_ENGINE,
        WRITER_CAPABILITY,
        [{"summary": "The writer completed its task with persisted evidence."}],
    )
    reviewer = ScriptedAdapter(
        REVIEWER_ENGINE,
        REVIEWER_CAPABILITY,
        [{"summary": "Independent review must remain held without workspace permission."}],
    )
    runtime = _build_runtime(store, writer, reviewer)
    await _complete_task(runtime, store, prefix="auto-review-permission-hold")

    store.workspace_admission_policy["allowed_specialists"] = [
        pair for pair in store.workspace_admission_policy["allowed_specialists"]
        if pair != {"engine_id": REVIEWER_ENGINE, "capability": REVIEWER_CAPABILITY}
    ]

    snapshot, contribution, review_error = await runtime.execute_approved_task_with_review(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=WRITER_ENGINE,
        objective="Draft the requested task.",
        inputs={"reference": "Proverbs 3:5-6"},
        idempotency_prefix="execute:auto-review-permission-hold",
        correlation_id="corr:auto-review-permission-hold",
        operator_id="operator-1",
    )

    assert contribution.status == "completed"
    assert review_error == "specialist_not_authorized"
    assert snapshot.state_snapshot["task_status"][store.task_id] == "completed"
    assert not snapshot.state_snapshot.get("task_reviews", {}).get(store.task_id)
    assert len(writer.calls) == 1
    assert reviewer.calls == []
