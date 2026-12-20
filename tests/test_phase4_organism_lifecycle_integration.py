"""Phase 4: end-to-end organism mission lifecycle on the real runtime.

These are integration tests, not isolated unit tests. They drive the real
``MissionOrchestrationRuntime`` with the real state machine, the real adapter
registry, the real bounded wave runner (``run_spawned_wave``) and the real
signed-verification trust boundary. Only the durable store, the provider
adapters and the workspace policy substrate are local in-memory fixtures.

The lifecycle proven here is:

    admission policy -> bounded swarm spawn -> colony wave (real adapters)
    -> independently verified evidence -> OODA learning signal

Invariants under test: advisory colony work is never canonical execution,
approval or publication; a verification PASS requires an independent signed
record over task-scoped evidence and only then produces an OODA signal;
denials and partial failures fail closed and never fabricate success; mission
context assembly is joined to the live mission and never grants publish
authority.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from services.director.evidence_verification import (
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.ooda_learning import OODALearner
from services.director.orchestration import (
    AdapterRegistry,
    MissionOrchestrationRuntime,
)
from services.director.orchestration.context_assembly import ReviewerVeto
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.swarm_planning import SwarmCandidate
from tests.test_director_mission_runtime import FakeNativeAdapter, MemoryMissionStore
from tests.verification_support import (
    attach_trusted_verification,
    issue_with_authority_key,
)

ENGINE = "content_intelligence"
CAPABILITY = "research.analyze"
ADAPTER_TIMEOUT = FakeNativeAdapter.timeout_seconds  # 5.0s


class RaisingAdapter(FakeNativeAdapter):
    """A provider adapter that fails mid-invocation (outcome unknown)."""

    async def invoke(self, context):
        self.calls.append(context)
        raise RuntimeError("simulated_provider_transport_failure")


class WaveMissionStore(MemoryMissionStore):
    """``MemoryMissionStore`` plus the durable worker-wave surface."""

    def __init__(self, *, workspace_id: str, mission_id: str, task_id: str):
        super().__init__()
        self.workspace_id = workspace_id
        self.mission_id = mission_id
        self.task_id = task_id
        self.row["mission_id"] = mission_id
        self.row["workspace_id"] = workspace_id
        self.row["task_ids"] = [task_id]
        self.task["id"] = task_id
        self.task["workspace_id"] = workspace_id
        self.task["payload"]["id"] = task_id
        self.task["payload"]["workspace_id"] = workspace_id
        self.task["payload"]["mission_id"] = mission_id
        self.waves: dict[str, dict] = {}
        self.wave_agents: dict[str, str] = {}
        self.wave_seq = 0

    async def find_worker_wave_by_idempotency_key(self, *, workspace_id, mission_id, idempotency_key):
        for wave in self.waves.values():
            if wave["idempotency_key"] == idempotency_key:
                return dict(wave)
        return None

    async def admit_worker_wave(self, *, workspace_id, mission_id, idempotency_key,
                                request_fingerprint, correlation_id, agents):
        for wave in self.waves.values():
            if wave["idempotency_key"] == idempotency_key:
                return {"wave_id": wave["wave_id"], "status": wave["status"], "replayed": True}
        self.wave_seq += 1
        wave_id = f"wave-{self.wave_seq}"
        self.waves[wave_id] = {
            "wave_id": wave_id,
            "idempotency_key": idempotency_key,
            "request_fingerprint": request_fingerprint,
            "status": "admitted",
            "result_summary": None,
            "agents": [dict(item) for item in agents],
        }
        return {"wave_id": wave_id, "status": "admitted", "replayed": False}

    async def get_worker_wave(self, *, workspace_id, mission_id, wave_id):
        wave = self.waves.get(wave_id)
        return dict(wave) if wave else None

    async def claim_worker_wave_agent(self, *, workspace_id, mission_id, wave_id, agent_id):
        key = f"{wave_id}:{agent_id}"
        if key in self.wave_agents:
            return {"claimed": False, "status": self.wave_agents[key]}
        self.wave_agents[key] = "dispatching"
        return {"claimed": True, "status": "dispatching"}

    async def finish_worker_wave_agent(self, *, workspace_id, mission_id, wave_id,
                                       agent_id, status, result_summary=None, stop_reason=None):
        self.wave_agents[f"{wave_id}:{agent_id}"] = status
        return {"updated": True, "status": status}

    async def finalize_worker_wave(self, *, workspace_id, mission_id, wave_id, result_summary):
        statuses = [value for key, value in self.wave_agents.items() if key.startswith(wave_id + ":")]
        if "outcome_unknown" in statuses:
            status = "needs_reconciliation"
        elif any(value != "completed" for value in statuses):
            status = "partial"
        else:
            status = "completed"
        self.waves[wave_id]["status"] = status
        self.waves[wave_id]["result_summary"] = result_summary
        return {"status": status}


def _store(workspace_id="ws-phase4", mission_id="mission-phase4", task_id="task-phase4"):
    return WaveMissionStore(workspace_id=workspace_id, mission_id=mission_id, task_id=task_id)


def _runtime(store, *, adapter=None, ooda_learner=None):
    registry = AdapterRegistry()
    registry.register(adapter or FakeNativeAdapter(ENGINE, "Evidence-backed findings."))
    return MissionOrchestrationRuntime(
        store=store,
        adapters=registry,
        task_state_callback=lambda *args: None,
        advisory_capability_resolver=lambda capability: "read_only",
        ooda_learner=ooda_learner,
    )


async def _spawn(store, runtime, *, agent_id="researcher-1"):
    plan, snapshot = await runtime.spawn_swarm(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_ids=[store.task_id],
        candidates=[
            SwarmCandidate(
                agent_id=agent_id,
                task_id=store.task_id,
                engine_id=ENGINE,
                capability=CAPABILITY,
                role="Evidence researcher",
                priority=1,
                estimated_tokens=500,
            )
        ],
        complexity_score=0.6,
        idempotency_prefix="p4-spawn",
        correlation_id="corr-p4",
    )
    assert [item.agent_id for item in plan.selected] == [agent_id]
    return snapshot


def _independent_record(store, runtime, *, verification_id="verify-1", independent=True,
                        workspace_id=None, producer=ENGINE, result="PASS"):
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    collected: list[str] = []
    for contribution in task_result.get("agent_contributions") or ():
        if contribution.get("status") == "completed":
            collected.extend(str(ref) for ref in (contribution.get("evidence_refs") or ()))
    evidence_refs = tuple(dict.fromkeys(collected))
    record = build_verification_record(
        verification_id=verification_id,
        workspace_id=workspace_id or store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id="independent-reviewer",
        producer_id=producer,
        method="independent_review",
        independent=independent,
        evidence_refs=evidence_refs,
        checked_evidence_hashes=evidence_hashes_for_refs(evidence_refs),
        result=result,
        reason="independent review of task evidence",
    )
    if independent:
        return issue_with_authority_key(runtime.verification_authority, record)
    # A self-attested record is never issued; the authority refuses it.
    return record


async def _run_wave(store, runtime, *, agent_id="researcher-1", timeout=120.0):
    from services.director.orchestration.worker_loop import run_spawned_wave

    return await run_spawned_wave(
        runtime,
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        agent_ids=[agent_id],
        objectives={agent_id: "Research the admitted mission topic."},
        inputs_by_agent={agent_id: {"topic": "Malawi SME digital adoption"}},
        idempotency_prefix="p4-wave",
        correlation_id="corr-p4",
        timeout_seconds=timeout,
    )


@pytest.mark.asyncio
async def test_full_lifecycle_wave_to_verified_outcome_to_ooda_signal():
    store = _store()
    runtime = _runtime(store)
    await _spawn(store, runtime)

    # The colony wave runs the real adapter through the real execute_agent path.
    wave = await _run_wave(store, runtime)
    assert wave["status"] == "completed"
    assert wave["authority"] == "advisory_only"
    assert wave["external_actions_permitted"] is False
    assert wave["results"][0]["status"] == "completed"

    # Advisory work never becomes canonical execution or approval.
    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    assert task_result["agent_contributions"][0]["status"] == "completed"
    assert "summary" not in task_result
    assert store.task["status"] == "approval_required"

    # An operator approves the task, then an independent signed review verifies
    # the advisory contribution. Attach the trust boundary first.
    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=ENGINE,
        capability=CAPABILITY,
        idempotency_key="p4-assign-1",
        correlation_id="corr-p4",
    )
    approved_at = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-p4",
    )
    contribution_refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["agent_contributions"][0]["evidence_refs"]
    )
    authority, _private_key, registry = attach_trusted_verification(
        runtime,
        contribution_refs,
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
    )
    runtime.ooda_learner = OODALearner(
        verification_authority=authority, evidence_registry=registry
    )

    record = _independent_record(store, runtime)
    registry.add_verification(record)
    snapshot = await runtime.promote_advisory_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        agent_id="researcher-1",
        verification_ref="verify-ref-1",
        actor_id="operator-1",
        idempotency_key="p4-promote-1",
        correlation_id="corr-p4",
        verification=record,
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "verified"

    # The independently verified outcome feeds OODA learning as a success signal.
    signals = runtime.ooda_learner.signals_for(store.workspace_id)
    assert len(signals) == 1
    assert signals[0].value == 1.0
    assert signals[0].task_id == store.task_id
    assert signals[0].to_dict()["execution_authority_granted"] is False

    # Learning may propose a policy change, but it never activates itself.
    proposal = runtime.ooda_learner.propose(
        signal_id=signals[0].signal_id, change="Prefer evidence-dense research prompts."
    )
    assert proposal.status == "PROPOSED"
    with pytest.raises(Exception):
        runtime.ooda_learner.activate(proposal_id=proposal.proposal_id, activated_by="director")


@pytest.mark.asyncio
async def test_wave_denial_after_policy_change_fails_closed_without_signal():
    store = _store(mission_id="mission-phase4-denied")
    runtime = _runtime(store)
    await _spawn(store, runtime)

    # The workspace policy is authoritative at the execution boundary. Removing
    # the specialist after spawn must deny execution inside the real runtime.
    store.workspace_admission_policy["allowed_specialists"] = []

    wave = await _run_wave(store, runtime)
    assert wave["status"] != "completed"
    assert wave["results"][0]["status"] == "failed"

    task_result = store.row["state_snapshot"]["task_results"].get(store.task_id, {})
    assert not task_result.get("agent_contributions")
    assert "summary" not in task_result
    assert store.task["status"] == "approval_required"


@pytest.mark.asyncio
async def test_provider_failure_preserves_outcome_unknown_and_never_fabricates_success():
    store = _store(mission_id="mission-phase4-unknown")
    runtime = _runtime(store, adapter=RaisingAdapter(ENGINE, "unused"))
    await _spawn(store, runtime)

    wave = await _run_wave(store, runtime)
    assert wave["status"] == "needs_reconciliation"
    assert wave["results"][0]["status"] == "outcome_unknown"

    agent = store.row["state_snapshot"]["agents"]["researcher-1"]
    assert agent["status"] == "outcome_unknown"
    task_result = store.row["state_snapshot"]["task_results"].get(store.task_id, {})
    assert not task_result.get("agent_contributions")
    assert store.task["status"] == "approval_required"


@pytest.mark.asyncio
async def test_self_attested_verification_is_rejected_and_produces_no_signal():
    store = _store(mission_id="mission-phase4-self")
    runtime = _runtime(store)
    await _spawn(store, runtime)
    await _run_wave(store, runtime)

    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=ENGINE,
        capability=CAPABILITY,
        idempotency_key="p4-assign-1",
        correlation_id="corr-p4",
    )
    approved_at = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-p4",
    )
    refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["agent_contributions"][0]["evidence_refs"]
    )
    authority, _pk, registry = attach_trusted_verification(
        runtime, refs, workspace_id=store.workspace_id,
        mission_id=store.mission_id, task_id=store.task_id,
    )
    runtime.ooda_learner = OODALearner(verification_authority=authority, evidence_registry=registry)

    self_attested = _independent_record(store, runtime, verification_id="self-1", independent=False)
    with pytest.raises(MissionTransitionRejected):
        await runtime.promote_advisory_task(
            mission_id=store.mission_id,
            workspace_id=store.workspace_id,
            task_id=store.task_id,
            agent_id="researcher-1",
            verification_ref="self-ref",
            actor_id="operator-1",
            idempotency_key="p4-self-1",
            correlation_id="corr-p4",
            verification=self_attested,
        )
    assert runtime.ooda_learner.signals_for(store.workspace_id) == ()
    assert store.row["state_snapshot"]["task_status"][store.task_id] != "verified"
    # OODA itself refuses an unverified cycle rather than learning from it.
    from services.director.ooda_learning import OODACycle
    refused = runtime.ooda_learner.ingest(
        OODACycle(
            cycle_id="manual-unverified",
            workspace_id=store.workspace_id,
            mission_id=store.mission_id,
            task_id=store.task_id,
            capability=CAPABILITY,
            observation="Unverified claim.",
            orientation="none",
            decision="none",
            action="none",
            outcome="success",
            verified=False,
            independent=False,
            evidence_refs=(),
        )
    )
    assert refused is None
    assert runtime.ooda_learner.quarantine


@pytest.mark.asyncio
async def test_cross_workspace_verification_is_rejected():
    store = _store(mission_id="mission-phase4-xws")
    runtime = _runtime(store)
    await _spawn(store, runtime)
    await _run_wave(store, runtime)

    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=ENGINE,
        capability=CAPABILITY,
        idempotency_key="p4-assign-1",
        correlation_id="corr-p4",
    )
    approved_at = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id, workspace_id=store.workspace_id,
        task_id=store.task_id, operator_id="operator-1", approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-p4",
    )
    refs = tuple(
        store.row["state_snapshot"]["task_results"][store.task_id]["agent_contributions"][0]["evidence_refs"]
    )
    attach_trusted_verification(
        runtime, refs, workspace_id=store.workspace_id,
        mission_id=store.mission_id, task_id=store.task_id,
    )
    foreign = _independent_record(store, runtime, verification_id="xws-1", workspace_id="ws-other")
    with pytest.raises(MissionTransitionRejected):
        await runtime.promote_advisory_task(
            mission_id=store.mission_id, workspace_id=store.workspace_id,
            task_id=store.task_id, agent_id="researcher-1",
            verification_ref="xws-ref", actor_id="operator-1",
            idempotency_key="p4-xws-1", correlation_id="corr-p4",
            verification=foreign,
        )


@pytest.mark.asyncio
async def test_mission_context_is_joined_and_never_permits_publish():
    store = _store(mission_id="mission-phase4-context")
    runtime = _runtime(store)
    await _spawn(store, runtime)

    context = await runtime.mission_context(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        wave_budget_seconds=120.0,
        brief="Research the Malawi SME digital adoption landscape.",
    )
    assert context is not None
    assert context.dispatch_permitted is True
    assert context.publish_permitted is False
    assert context.publish_blockers
    view = context.to_operator_view()
    assert view["authority"] == "advisory_only"
    assert view["publish_permitted"] is False

    # A wave budget below the slowest adapter route is a dispatch blocker.
    tight = await runtime.mission_context(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        wave_budget_seconds=ADAPTER_TIMEOUT / 2,
    )
    assert tight is not None
    assert tight.dispatch_permitted is False
    assert "route_chain_exceeds_budget" in tight.dispatch_blockers

    # An unresolved reviewer veto blocks publication only, never dispatch.
    veto = ReviewerVeto(
        veto_id="veto-1",
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        issued_by_role_id="theologian-reviewer",
    )
    vetoed = await runtime.mission_context(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        wave_budget_seconds=120.0,
        vetoes=(veto,),
    )
    assert vetoed.dispatch_permitted is True
    assert vetoed.publish_permitted is False
    assert "reviewer_veto_unresolved" in vetoed.publish_blockers
    assert vetoed.unresolved_veto_ids == ("veto-1",)


@pytest.mark.asyncio
async def test_mission_context_returns_none_without_agent_route():
    store = _store(mission_id="mission-phase4-empty")
    runtime = _runtime(store)
    # No agents spawned yet: no route can be derived, so no context is invented.
    context = await runtime.mission_context(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        wave_budget_seconds=120.0,
    )
    assert context is None


@pytest.mark.asyncio
async def test_canonical_verified_task_feeds_ooda_signal_via_verify_task():
    """The canonical execute+verify path (not only advisory) feeds OODA."""
    store = _store(mission_id="mission-phase4-canonical")
    runtime = _runtime(store)

    await runtime.assign_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=ENGINE,
        capability=CAPABILITY,
        idempotency_key="p4c-assign",
        correlation_id="corr-p4c",
    )
    approved_at = datetime(2026, 12, 20, 9, 0, tzinfo=timezone.utc)
    await runtime.approve_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        operator_id="operator-1",
        approved_at=approved_at,
        idempotency_key=f"director-task-approval:{store.task_id}:{approved_at.isoformat()}",
        correlation_id="corr-p4c",
    )
    await runtime.execute_approved_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        engine_id=ENGINE,
        objective="Research the approved task.",
        inputs={"topic": "journal bounds"},
        operator_id="operator-1",
        idempotency_prefix="p4c-execute",
        correlation_id="corr-p4c",
    )

    refs = tuple(store.row["state_snapshot"]["task_results"][store.task_id]["evidence_refs"])
    authority, _pk, registry = attach_trusted_verification(
        runtime, refs, workspace_id=store.workspace_id,
        mission_id=store.mission_id, task_id=store.task_id,
    )
    runtime.ooda_learner = OODALearner(verification_authority=authority, evidence_registry=registry)

    task_result = store.row["state_snapshot"]["task_results"][store.task_id]
    record = build_verification_record(
        verification_id="canonical-1",
        workspace_id=store.workspace_id,
        mission_id=store.mission_id,
        task_id=store.task_id,
        verifier_id="independent-reviewer",
        producer_id=str(task_result.get("engine_id") or ENGINE),
        method="independent_review",
        independent=True,
        evidence_refs=refs,
        checked_evidence_hashes=evidence_hashes_for_refs(refs),
        result="PASS",
        reason="independent review of canonical task evidence",
    )
    record = issue_with_authority_key(authority, record)
    registry.add_verification(record)

    snapshot = await runtime.verify_task(
        mission_id=store.mission_id,
        workspace_id=store.workspace_id,
        task_id=store.task_id,
        verification_ref="canonical-ref",
        actor_id="operator-1",
        idempotency_key="p4c-verify",
        correlation_id="corr-p4c",
        verification=record,
    )
    assert snapshot.state_snapshot["task_status"][store.task_id] == "verified"
    signals = runtime.ooda_learner.signals_for(store.workspace_id)
    assert len(signals) == 1
    assert signals[0].value == 1.0
    assert signals[0].capability == CAPABILITY
