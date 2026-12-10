"""WP5 — first deterministic end-to-end mission proof.

Exercises the canonical lifecycle on local fakes only:

    organisational request
      -> planning / decomposition
      -> mission admission
      -> DecisionGate approval
      -> Director orchestration
      -> Mission Runtime / agent task execution
      -> governed Action Kernel execution
      -> durable evidence / receipt
      -> OODA outcome / feedback

Security invariants under test:
- canonical mission authority is required before any handler or adapter;
- a denied admission blocks execution before the side effect;
- a forged/revoked/expired/wrong-action/wrong-workspace decision never reaches
  the handler;
- a valid decision executes the handler exactly once, and replay never repeats
  the side effect;
- receipts and mission events link mission, task, intent and workspace;
- Execution receipts and workforce transport remain telemetry; OODA learns only separately verified business outcomes.
"""
from __future__ import annotations

import pytest
from datetime import datetime, timezone

from core.autonomous_loop import AutonomousLoop
from core.decision_gate import DecisionSource, decision_gate
from core.outcome_feedback import record_action_outcome
from services.director import Director
from services.director.execution_authority import (
    InMemoryMissionAuthorityStore,
    MissionAuthorityDenied,
    MissionExecutionAuthority,
)
from services.director.models import Status
from services.director.planning import build_strategic_plan
from tests.reliability.wp5_mission_proof_harness import (
    DurableOutboxSubstrate,
    MemoryMissionRuntimeStore,
    RecordingNativeAdapter,
    assemble_mission_receipt,
    build_governed_kernel,
    build_mission_capability,
    build_mission_runtime,
    build_mission_task,
    deliver_verified_outcome,
    register_v2_mission,
    seed_ooda_decision,
    stable_id,
    verified_outcome_from_contribution,
    verified_outcome_from_kernel_result,
)

ACTION = "mission_action"


# ---------------------------------------------------------------------------
# Organisational request -> planning / decomposition
# ---------------------------------------------------------------------------


def _strategic_plan() -> dict:
    context = {
        "schema_version": "kdo.director.strategic-context.v1",
        "generated_at": "2026-12-07T00:00:00+00:00",
        "authority": "none",
        "capabilities": {
            "items": [
                {
                    "name": ACTION,
                    "sector": "health",
                    "enabled": True,
                    "handler_bound": True,
                    "authority": "auto",
                    "risk": "low",
                }
            ]
        },
        "health_summary": {},
        "evidence": {},
        "objectives": {},
        "missions": {},
        "learning": {},
        "runtime_readiness": {},
    }

    def generator(*, objective, context):  # deterministic fake planner
        return {
            "summary": "Assess the request, then execute the governed mission action.",
            "steps": [
                {
                    "step_id": "assess",
                    "capability": ACTION,
                    "sector": "health",
                    "objective": "Assess the organisational request.",
                    "target": "request",
                    "verification_method": "evidence receipt",
                    "depends_on": [],
                    "acceptance_criteria": ["assessment recorded"],
                    "deliverables": ["assessment"],
                    "rationale": "Understand before acting.",
                },
                {
                    "step_id": "execute",
                    "capability": ACTION,
                    "sector": "health",
                    "objective": "Execute the governed mission action.",
                    "target": "action",
                    "verification_method": "canonical action kernel receipt",
                    "depends_on": ["assess"],
                    "acceptance_criteria": ["receipt persisted"],
                    "deliverables": ["action receipt"],
                    "rationale": "Act only through the governed boundary.",
                },
            ],
        }

    return build_strategic_plan(
        objective={
            "title": "Resolve organisational request",
            "description": "Prove the governed mission lifecycle end to end.",
            "success_criteria": ["verified outcome"],
        },
        context=context,
        generator=generator,
    )


def _admitted_authority(*, workspace_id: str, mission_id: str, task_id: str):
    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission(
        {
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "task_ids": [task_id],
        }
    )
    return store, MissionExecutionAuthority(store)


def _director_with_capability(*, authority, kernel, mission_id, task_id, workspace_id):
    director = Director(supabase_client=None)
    director.set_execution_authority(authority)
    director.capabilities[ACTION] = build_mission_capability(
        kernel=kernel, mission_id=mission_id, task_id=task_id, action_type=ACTION
    )
    task = build_mission_task(
        task_id=task_id,
        mission_id=mission_id,
        workspace_id=workspace_id,
        decision_id="dec_pending",
        idempotency_key=f"idem-{task_id}",
        action_type=ACTION,
        correlation_id=f"corr-{task_id}",
    )
    director.tasks[task.id] = task
    return director, task


def _valid_decision(*, workspace_id: str, mission_id: str, task_id: str, db):
    """Mint the exact Director-bound approval in the isolated WP5 decision store."""
    import hashlib
    decision_gate.set_supabase(db)
    from services.governed_decision_binding import resolve_or_mint_director_decision

    idempotency_key = f"idem-{task_id}"
    consumption_key = "act_" + hashlib.sha256(
        f"{workspace_id}|{idempotency_key}".encode()
    ).hexdigest()[:24]
    action_parameters = {"mission_id": mission_id, "task_id": task_id}
    return resolve_or_mint_director_decision(
        decision_gate,
        director_approval_id=f"wp5-persisted-approval:{mission_id}:{task_id}",
        workspace_id=workspace_id,
        action_name=ACTION,
        approved=True,
        approved_by="operator-wp5",
        source=DecisionSource.DIRECTOR_AUTO,
        risk_level="high",
        reason="persisted_wp5_mission_task_approval",
        parameter_digest=decision_gate.canonical_parameter_digest(action_parameters),
        consumption_key=consumption_key,
        correlation_id=f"director-wp5:{mission_id}:{task_id}",
        metadata={
            "mission_id": mission_id,
            "task_id": task_id,
            "tenant_id": f"tenant:{workspace_id}",
            "approval_record_source": "wp5_test_operator_mission_approval",
        },
    )


# ---------------------------------------------------------------------------
# WP5-A: full canonical lifecycle through the legacy Director task path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_canonical_lifecycle_yields_verified_receipt_and_ooda_success():
    # 1. Organisational request -> planning / decomposition.
    plan = _strategic_plan()
    assert plan["status"] == "proposed"
    assert plan["advisory_only"] is True
    assert plan["authority"] == "none"
    assert plan["execution_started"] is False
    assert plan["tasks_created"] is False
    assert [step["step_id"] for step in plan["steps"]] == ["assess", "execute"]

    workspace_id = "ws-e2e"
    mission_id = "mission-e2e"
    task_id = "task-e2e"

    # 2. Mission admission.
    authority_store, authority = _admitted_authority(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
    )

    calls: list[int] = []
    db = DurableOutboxSubstrate()
    # 3. DecisionGate approval in the same isolated durable substrate.
    decision = _valid_decision(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id, db=db
    )
    kernel = build_governed_kernel(
        gate=decision_gate, calls=calls, db=db, action_type=ACTION
    )
    director, task = _director_with_capability(
        authority=authority,
        kernel=kernel,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
    )
    task.params["decision_id"] = decision.decision_id

    # 4. Canonical authority check before orchestration.
    admission = await authority.require_task(
        task=task, capability=director.capabilities[ACTION]
    )
    assert admission.allowed is True
    assert admission.owner == "legacy_director"
    assert admission.mission_id == mission_id
    assert admission.task_id == task_id
    assert admission.admission_source == "director_mission_admissions"

    # 5/6/7. Director orchestration -> governed Action Kernel execution.
    executed = await director._execute_async(task.id)

    assert executed.status is Status.COMPLETED
    assert executed.error is None
    assert calls == [1], "handler side effect must occur exactly once"

    kernel_result = executed.result
    assert kernel_result["status"] == "succeeded"
    assert kernel_result["replayed"] is False
    assert kernel_result["intent_id"].startswith("act_")
    assert kernel_result["execution_id"].startswith("exe_")

    # 8. Durable evidence / receipt links mission, task, intent and workspace.
    outbox_row = db.get_outbox(kernel_result["intent_id"])
    ledger_record = kernel.executor.ledger._memory[f"idem-{task_id}"]
    receipt = assemble_mission_receipt(
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
        decision_id=decision.decision_id,
        kernel_result=kernel_result,
        outbox_row=outbox_row,
        ledger_record=ledger_record,
    )

    assert receipt["mission_id"] == mission_id
    assert receipt["task_id"] == task_id
    assert receipt["workspace_id"] == workspace_id
    assert receipt["decision_id"] == decision.decision_id
    assert receipt["intent_id"] == kernel_result["intent_id"] == receipt["outbox_intent_id"]
    assert receipt["execution_id"] == kernel_result["execution_id"]
    assert receipt["execution_id"] == receipt["outbox_execution_id"] == receipt["ledger_execution_id"]
    assert receipt["outbox_workspace_id"] == workspace_id == receipt["ledger_workspace_id"]
    assert receipt["outbox_decision_id"] == decision.decision_id
    assert receipt["outbox_mission_id"] == mission_id
    assert receipt["outbox_task_id"] == task_id
    assert receipt["outbox_status"] == "succeeded"
    assert receipt["ledger_action"] == "action.mission_action"
    assert receipt["ledger_idempotency_key"] == f"idem-{task_id}"
    assert receipt["provider_object_id"] == "obj-wp5"

    # 9. Replay never repeats the side effect.
    direct_replay = await kernel.execute(
        workspace_id=workspace_id,
        action_type=ACTION,
        parameters={
            "mission_id": mission_id,
            "task_id": task_id,
            "decision_id": decision.decision_id,
        },
        risk_level="high",
        decision_id=decision.decision_id,
        idempotency_key=f"idem-{task_id}",
        source="wp5-replay",
    )
    assert direct_replay["status"] == "succeeded"
    assert direct_replay["replayed"] is True
    assert calls == [1]

    # Force the Director task back to a runnable state to prove the durable
    # ledger still prevents a second side effect through orchestration.
    task.status = Status.APPROVED
    orchestrated_replay = await director._execute_async(task.id)
    assert orchestrated_replay.status is Status.COMPLETED
    assert orchestrated_replay.result["replayed"] is True
    assert calls == [1], "replay must not repeat the handler side effect"

    # Simulate a Director process restart: hydrate the completed workspace task
    # from its durable task row, then prove the Action Kernel receipt still
    # prevents a second side effect when orchestration is resumed.
    restarted = Director(supabase_client=None)
    restarted.store = director.store
    restarted.set_execution_authority(authority)
    restarted.capabilities[ACTION] = director.capabilities[ACTION]
    recovered = await restarted.hydrate_task(
        task_id, workspace_id=workspace_id, mission_id=mission_id,
    )
    assert recovered is not None
    assert recovered.status is Status.COMPLETED
    assert recovered.result["execution_id"] == kernel_result["execution_id"]

    recovered.status = Status.APPROVED
    restart_replay = await restarted._execute_async(task_id, task=recovered)
    assert restart_replay.status is Status.COMPLETED
    assert restart_replay.result["replayed"] is True
    assert calls == [1], "restart recovery must not repeat the Action Kernel side effect"

    # 10. OODA outcome / feedback only for the verified receipt.
    verified = verified_outcome_from_kernel_result(kernel_result)
    assert verified.verified is True
    assert verified.outcome == "success"

    loop = AutonomousLoop(workspace_id=workspace_id)
    seed_ooda_decision(
        loop, decision.decision_id, action=ACTION, workspace_id=workspace_id
    )

    feedback = await record_action_outcome(
        outcome="success",
        decision_id=decision.decision_id,
        workspace_id=workspace_id,
        score=None,
        source="server_execution_receipt_verifier",
        verified=True,
        outcome_kind="execution_receipt",
        evidence_refs=(f"action_kernel:{kernel_result['execution_id']}",),
        provenance={
            "verified_by": "server_execution_receipt_verifier",
            "mission_id": mission_id,
            "task_id": task_id,
            "intent_id": kernel_result["intent_id"],
            "execution_id": kernel_result["execution_id"],
        },
        metadata={
            "mission_id": mission_id,
            "task_id": task_id,
            "intent_id": kernel_result["intent_id"],
            "execution_id": kernel_result["execution_id"],
        },
    )
    assert feedback["ok"] is True
    persisted_decision = decision_gate.get(decision.decision_id)
    assert persisted_decision.outcome == "success"
    assert persisted_decision.metadata["verified_execution"] is True
    assert persisted_decision.metadata["business_outcome_verified"] is False

    # Execution receipts must not be promoted to business outcomes in OODA.
    learned = await deliver_verified_outcome(
        loop,
        decision_id=decision.decision_id,
        verified=verified,
        correlation_id=f"corr-{task_id}",
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0


# ---------------------------------------------------------------------------
# WP5-A: denied admission blocks execution before the handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_denied_admission_blocks_execution_before_handler():
    workspace_id = "ws-denied"
    mission_id = "mission-denied"
    task_id = "task-denied"
    calls: list[int] = []
    db = DurableOutboxSubstrate()
    decision = _valid_decision(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id, db=db
    )
    kernel = build_governed_kernel(gate=decision_gate, calls=calls, db=db)

    # No mission admission is registered.
    director = Director(supabase_client=None)
    director.set_execution_authority(
        MissionExecutionAuthority(InMemoryMissionAuthorityStore())
    )
    director.capabilities[ACTION] = build_mission_capability(
        kernel=kernel, mission_id=mission_id, task_id=task_id
    )
    task = build_mission_task(
        task_id=task_id,
        mission_id=mission_id,
        workspace_id=workspace_id,
        decision_id=decision.decision_id,
        idempotency_key="idem-denied",
    )
    director.tasks[task.id] = task

    result = await director._execute_async(task.id)

    assert result.status is Status.FLAGGED
    assert result.error == "mission_authority_denied:mission_admission_required"
    assert calls == [], "handler must not run without mission admission"
    assert db.outbox == {}, "no durable intent may be persisted before admission"


@pytest.mark.asyncio
async def test_admitted_mission_but_task_outside_admission_is_denied():
    workspace_id = "ws-scope"
    mission_id = "mission-scope"
    task_id = "task-outside"
    calls: list[int] = []
    db = DurableOutboxSubstrate()
    decision = _valid_decision(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id, db=db
    )
    kernel = build_governed_kernel(gate=decision_gate, calls=calls, db=db)

    store = InMemoryMissionAuthorityStore()
    store.register_legacy_admission(
        {"workspace_id": workspace_id, "mission_id": mission_id, "task_ids": ["other-task"]}
    )
    director = Director(supabase_client=None)
    director.set_execution_authority(MissionExecutionAuthority(store))
    director.capabilities[ACTION] = build_mission_capability(
        kernel=kernel, mission_id=mission_id, task_id="task-outside"
    )
    task = build_mission_task(
        task_id="task-outside",
        mission_id=mission_id,
        workspace_id=workspace_id,
        decision_id=decision.decision_id,
        idempotency_key="idem-outside",
    )
    director.tasks[task.id] = task

    result = await director._execute_async(task.id)

    assert result.status is Status.FLAGGED
    assert result.error == "mission_authority_denied:task_not_in_mission_admission"
    assert calls == []


# ---------------------------------------------------------------------------
# WP5-A: DecisionGate remains the independent authorization authority
# ---------------------------------------------------------------------------


def _invalid_decision(case: str, *, workspace_id: str) -> str:
    if case == "forged":
        return "dec_forged_wp5"
    if case == "revoked":
        return decision_gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id=workspace_id,
            action_name=ACTION,
            approved=True,
            metadata={"revoked": True},
        ).decision_id
    if case == "expired":
        return decision_gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id=workspace_id,
            action_name=ACTION,
            approved=True,
            metadata={"expires_at": "2000-01-01T00:00:00+00:00"},
        ).decision_id
    if case == "wrong_action":
        return decision_gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id=workspace_id,
            action_name="different_action",
            approved=True,
        ).decision_id
    if case == "wrong_workspace":
        return decision_gate.issue(
            source=DecisionSource.DIRECTOR_AUTO,
            workspace_id="ws-other-workspace",
            action_name=ACTION,
            approved=True,
        ).decision_id
    raise AssertionError(f"unknown case: {case}")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["forged", "revoked", "expired", "wrong_action", "wrong_workspace"])
async def test_invalid_decision_never_reaches_handler(case: str):
    workspace_id = f"ws-decision-{case}"
    mission_id = f"mission-decision-{case}"
    task_id = f"task-decision-{case}"
    decision_id = _invalid_decision(case, workspace_id=workspace_id)

    calls: list[int] = []
    db = DurableOutboxSubstrate()
    kernel = build_governed_kernel(gate=decision_gate, calls=calls, db=db)
    _, authority = _admitted_authority(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
    )
    director, task = _director_with_capability(
        authority=authority,
        kernel=kernel,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
    )
    task.params["decision_id"] = decision_id

    # Mission admission alone is not authorization; the decision is denied at
    # the kernel boundary.
    admission = await authority.require_task(
        task=task, capability=director.capabilities[ACTION]
    )
    assert admission.allowed is True

    result = await director._execute_async(task.id)

    assert result.status is not Status.COMPLETED
    assert result.status is Status.FAILED
    assert calls == [], "invalid decision must never reach the handler"
    assert db.outbox == {}, "invalid decision must not persist an executable intent"


# ---------------------------------------------------------------------------
# WP5-A: an uncertain outcome is truthful and never learned as success
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_uncertain_outcome_is_not_verified_as_success():
    workspace_id = "ws-uncertain"
    mission_id = "mission-uncertain"
    task_id = "task-uncertain"
    calls: list[int] = []
    db = DurableOutboxSubstrate()
    decision = _valid_decision(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id, db=db
    )
    # Provider "success" without a concrete object ID is uncertain, not success.
    kernel = build_governed_kernel(
        gate=decision_gate, calls=calls, db=db, handler_result={"ok": True}
    )
    _, authority = _admitted_authority(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
    )
    director, task = _director_with_capability(
        authority=authority,
        kernel=kernel,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
    )
    task.params["decision_id"] = decision.decision_id

    executed = await director._execute_async(task.id)

    assert executed.status is Status.FAILED
    assert executed.error == "uncertain"
    assert calls == [1]
    kernel_result = executed.result
    assert kernel_result["status"] == "uncertain"
    assert kernel_result["reconciliation_required"] is True
    # The intent is persisted as reconciliation-required, never as success.
    outbox_row = db.get_outbox(kernel_result["intent_id"])
    assert outbox_row["status"] == "reconciliation_required"

    verified = verified_outcome_from_kernel_result(kernel_result)
    assert verified.verified is False
    assert verified.outcome is None

    loop = AutonomousLoop()
    seed_ooda_decision(loop, decision.decision_id, action=ACTION)
    learned = await deliver_verified_outcome(
        loop,
        decision_id=decision.decision_id,
        verified=verified,
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0
    assert decision_gate.get(decision.decision_id).outcome is None


@pytest.mark.asyncio
async def test_terminal_failure_is_truthfully_reported_and_learned_as_failure():
    workspace_id = "ws-failure"
    mission_id = "mission-failure"
    task_id = "task-failure"
    calls: list[int] = []
    db = DurableOutboxSubstrate()
    decision = _valid_decision(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id, db=db
    )
    kernel = build_governed_kernel(
        gate=decision_gate,
        calls=calls,
        db=db,
        handler_result={"ok": False, "error": "provider rejected the action"},
    )
    _, authority = _admitted_authority(
        workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
    )
    director, task = _director_with_capability(
        authority=authority,
        kernel=kernel,
        mission_id=mission_id,
        task_id=task_id,
        workspace_id=workspace_id,
    )
    task.params["decision_id"] = decision.decision_id

    executed = await director._execute_async(task.id)

    assert executed.status is Status.FAILED
    assert executed.error == "failed"
    assert calls == [1]
    kernel_result = executed.result
    assert kernel_result["status"] == "failed"
    assert kernel_result["reconciliation_required"] is False
    assert kernel_result["output"]["error"] == "provider rejected the action"

    verified = verified_outcome_from_kernel_result(kernel_result)
    assert verified.verified is True
    assert verified.outcome == "failure"

    loop = AutonomousLoop(workspace_id=workspace_id)
    seed_ooda_decision(
        loop, decision.decision_id, action=ACTION, workspace_id=workspace_id
    )
    observation = await record_action_outcome(
        outcome="failure",
        decision_id=decision.decision_id,
        workspace_id=workspace_id,
        score=0.0,
        source="action_kernel_terminal_failure",
        verified=False,
        outcome_kind="decision_outcome",
        metadata={
            "execution_id": kernel_result["execution_id"],
            "task_id": task_id,
            "mission_id": mission_id,
        },
    )
    assert observation["verified"] is False
    assert decision_gate.get(decision.decision_id).outcome is None

    # A terminal provider failure is execution telemetry, not measured business failure.
    learned = await deliver_verified_outcome(
        loop, decision_id=decision.decision_id, verified=verified
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0


# ---------------------------------------------------------------------------
# WP5-B: Mission Runtime / agent task execution with evidence provenance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mission_runtime_executes_agent_task_once_with_evidence_and_replay():
    store = MemoryMissionRuntimeStore()
    adapter = RecordingNativeAdapter(engine_id=store.engine_id)
    authority_store = InMemoryMissionAuthorityStore()
    register_v2_mission(authority_store, store)
    runtime = build_mission_runtime(
        store=store, adapter=adapter, authority=authority_store
    )

    contribution = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=store.engine_id,
        objective="Assess the organisational request.",
        inputs={"request": "resolve"},
        idempotency_prefix="attempt-wp5",
        correlation_id="corr-runtime",
        operator_id="operator-wp5",
    )

    assert contribution.status == "completed"
    assert len(adapter.calls) == 1
    assert store.event_types() == [
        "task.started",
        "engine.evidence.submitted",
        "task.completed",
    ]
    evidence_event = next(
        event for event in store.events if event["event_type"] == "engine.evidence.submitted"
    )
    assert evidence_event["mission_id"] == store.mission_id
    assert evidence_event["task_id"] == store.task_id
    assert evidence_event["workspace_id"] == store.workspace_id
    assert evidence_event["correlation_id"] == "corr-runtime"
    assert [ref["ref"] for ref in evidence_event["evidence_refs"]] == [
        f"source:{store.engine_id}"
    ]

    completed_event = next(
        event for event in store.events if event["event_type"] == "task.completed"
    )
    assert completed_event["payload"]["summary"]
    assert completed_event["payload"]["confidence"] == pytest.approx(0.82)

    # Replay returns the persisted contribution without invoking the adapter.
    events_before = len(store.events)
    replayed = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=store.engine_id,
        objective="Assess the organisational request.",
        inputs={"request": "resolve"},
        idempotency_prefix="attempt-wp5",
        correlation_id="corr-runtime-retry",
        operator_id="operator-wp5",
    )
    assert replayed.status == "completed"
    assert replayed.source_metadata["replayed"] is True
    assert len(adapter.calls) == 1
    assert len(store.events) == events_before

    # OODA receives the verified advisory outcome.
    verified = verified_outcome_from_contribution(contribution)
    assert verified.verified is True
    assert verified.outcome == "success"
    decision_id = stable_id("dec", "runtime", store.mission_id)
    loop = AutonomousLoop(workspace_id=store.workspace_id)
    seed_ooda_decision(
        loop, decision_id, action=store.capability, workspace_id=store.workspace_id
    )
    learned = await deliver_verified_outcome(
        loop,
        decision_id=decision_id,
        verified=verified,
        correlation_id="corr-runtime",
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0


@pytest.mark.asyncio
async def test_mission_runtime_partial_outcome_is_truthful_not_success():
    store = MemoryMissionRuntimeStore(mission_id="mission-partial", task_id="task-partial")
    adapter = RecordingNativeAdapter(
        engine_id=store.engine_id, status="partial", confidence=0.4
    )
    authority_store = InMemoryMissionAuthorityStore()
    register_v2_mission(authority_store, store)
    runtime = build_mission_runtime(
        store=store, adapter=adapter, authority=authority_store
    )

    contribution = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=store.engine_id,
        objective="Partially assess the request.",
        inputs={},
        idempotency_prefix="attempt-partial",
        correlation_id="corr-partial",
        operator_id="operator-wp5",
    )

    assert contribution.status == "partial"
    assert len(adapter.calls) == 1
    assert store.event_types() == ["task.started", "task.blocked"]
    assert store.task["status"] == "blocked"
    blocked_event = store.events[-1]
    assert blocked_event["payload"]["reason"]

    verified = verified_outcome_from_contribution(contribution)
    assert verified.verified is True
    assert verified.outcome == "partial"
    assert verified.outcome != "success"

    decision_id = stable_id("dec", "runtime", store.mission_id)
    loop = AutonomousLoop(workspace_id=store.workspace_id)
    seed_ooda_decision(
        loop, decision_id, action=store.capability, workspace_id=store.workspace_id
    )
    learned = await deliver_verified_outcome(
        loop, decision_id=decision_id, verified=verified
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0
    assert loop.intelligence._decision_history[-1].get("outcome") is None


@pytest.mark.asyncio
async def test_mission_runtime_unavailable_outcome_is_withheld_from_ooda():
    store = MemoryMissionRuntimeStore(
        mission_id="mission-unavailable", task_id="task-unavailable"
    )
    adapter = RecordingNativeAdapter(engine_id=store.engine_id, status="unavailable")
    authority_store = InMemoryMissionAuthorityStore()
    register_v2_mission(authority_store, store)
    runtime = build_mission_runtime(
        store=store, adapter=adapter, authority=authority_store
    )

    contribution = await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=store.engine_id,
        objective="Unavailable advisory task.",
        inputs={},
        idempotency_prefix="attempt-unavailable",
        correlation_id="corr-unavailable",
    )

    assert contribution.status == "unavailable"
    assert len(adapter.calls) == 1
    assert store.event_types() == ["task.started", "task.blocked"]
    assert store.task["status"] == "blocked"

    verified = verified_outcome_from_contribution(contribution)
    assert verified.verified is False
    assert verified.outcome is None

    decision_id = stable_id("dec", "runtime", store.mission_id)
    loop = AutonomousLoop()
    seed_ooda_decision(loop, decision_id, action=store.capability)
    learned = await deliver_verified_outcome(
        loop, decision_id=decision_id, verified=verified
    )
    assert learned is False
    assert loop._metrics.verified_outcomes_learned == 0


@pytest.mark.asyncio
async def test_mission_runtime_denied_admission_blocks_before_adapter():
    store = MemoryMissionRuntimeStore(
        mission_id="mission-inactive", task_id="task-inactive", mission_status="completed"
    )
    adapter = RecordingNativeAdapter(engine_id=store.engine_id)
    authority_store = InMemoryMissionAuthorityStore()
    register_v2_mission(authority_store, store, status="completed")
    runtime = build_mission_runtime(
        store=store, adapter=adapter, authority=authority_store
    )

    with pytest.raises(MissionAuthorityDenied) as denied:
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id=store.engine_id,
            objective="Must not run.",
            inputs={},
            idempotency_prefix="attempt-inactive",
            correlation_id="corr-inactive",
        )

    assert denied.value.reason == "mission_not_active"
    assert adapter.calls == []
    assert store.events == []


@pytest.mark.asyncio
async def test_mission_runtime_missing_admission_blocks_before_adapter():
    store = MemoryMissionRuntimeStore(
        mission_id="mission-unadmitted", task_id="task-unadmitted"
    )
    adapter = RecordingNativeAdapter(engine_id=store.engine_id)
    runtime = build_mission_runtime(
        store=store,
        adapter=adapter,
        authority=InMemoryMissionAuthorityStore(),  # nothing admitted
    )

    with pytest.raises(MissionAuthorityDenied) as denied:
        await runtime.execute_approved_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            engine_id=store.engine_id,
            objective="Must not run.",
            inputs={},
            idempotency_prefix="attempt-unadmitted",
            correlation_id="corr-unadmitted",
        )

    assert denied.value.reason == "mission_runtime_admission_required"
    assert adapter.calls == []
    assert store.events == []


# ---------------------------------------------------------------------------
# WP5: OODA verification gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ooda_withholds_workforce_receipts_and_learns_only_server_verified_business_outcomes():
    workspace_id = "ws-ooda"
    loop = AutonomousLoop(workspace_id=workspace_id)
    decision_id = "dec_ooda_gate"
    seed_ooda_decision(
        loop, decision_id, action=ACTION, workspace_id=workspace_id
    )

    # An unverified or forged verified-looking worker result is telemetry only.
    await loop._handle_workforce_execution_result(
        {
            "verified_outcome": False,
            "workspace_id": workspace_id,
            "decision_id": decision_id,
            "outcome_evidence": {
                "outcome": "success",
                "score": 1.0,
                "decision_id": decision_id,
            },
        }
    )
    await loop._handle_workforce_execution_result(
        {
            "verified_outcome": True,
            "workspace_id": workspace_id,
            "decision_id": decision_id,
            "outcome_evidence": {
                "outcome": "success",
                "score": 1.0,
                "decision_id": decision_id,
                "workspace_id": workspace_id,
                "outcome_kind": "business_outcome",
                "business_outcome_verified": True,
                "verified_by": "server_business_outcome_verifier",
                "evidence_refs": ["analytics:forged-worker-claim"],
            },
        }
    )
    assert loop._metrics.verified_outcomes_learned == 0
    assert loop.intelligence._decision_history[-1].get("outcome") is None

    # A complete-looking provenance dictionary is still caller data.
    await loop._handle_outcome_recorded({
        "workspace_id": workspace_id,
        "decision_id": decision_id,
        "outcome": "success",
        "score": 0.9,
        "outcome_kind": "business_outcome",
        "verified_outcome": True,
        "business_outcome_verified": True,
        "evidence_refs": ["analytics:verified-business-outcome"],
        "provenance": {
            "verified_by": "server_business_outcome_verifier",
            "verifier": "business_outcome_verification_service",
            "objective_id": "objective-wp5",
            "metric": "qualified_engagement",
            "measurement_id": "obs-wp5-business-outcome",
            "provider": "test-authoritative-provider",
            "measured_at": datetime.now(timezone.utc).isoformat(),
        },
    })
    assert loop._metrics.verified_outcomes_learned == 0

    # Only an event backed by a process-issued verification capability
    # enters OODA learning, with matching tenant/workspace lineage.
    from core.business_outcome_capability import _issue_business_outcome_verification
    capability = _issue_business_outcome_verification(
        workspace_id=workspace_id,
        decision_id=decision_id,
        objective_id="objective-wp5",
        metric="qualified_engagement",
        measured_value=0.9,
        target_value=1.0,
        measurement_id="obs-wp5-business-outcome",
        provider="test-authoritative-provider",
        measured_at=datetime.now(timezone.utc).isoformat(),
        outcome="success",
        score=0.9,
        evidence_ref="analytics:verified-business-outcome",
    )
    await loop._handle_outcome_recorded(
        {
            "workspace_id": workspace_id,
            "decision_id": decision_id,
            "outcome": "success",
            "score": 0.9,
            "outcome_kind": "business_outcome",
            "verified_outcome": True,
            "business_outcome_verified": True,
            "evidence_refs": ["analytics:verified-business-outcome"],
            "provenance": capability.provenance(),
        }
    )
    assert loop._metrics.verified_outcomes_learned == 1
    assert loop.intelligence._decision_history[-1]["outcome"] == "success"