"""Deterministic support for the Phase 5 organism system-proof suite.

The suite deliberately composes **real** KDO code paths on top of in-process,
deterministic doubles. It never contacts a provider, database, queue or
production system. The doubles model durable *shape* (rows, leases, events)
only; they do not replace the governance logic under test.

Reused real boundaries
----------------------
- Director strategic decomposition (``Director.plan_objective``).
- Director swarm assessment, deterministic swarm planner and bounded wave
  runner (``assess_swarm_roster``, ``plan_swarm``, ``run_spawned_wave``).
- Director mission execution authority (``MissionExecutionAuthority``).
- Canonical DecisionGate and governed Action Kernel.
- WP-04 evidence registry and signed independent-verification authority.
- The real Action Outbox drainer lease protocol (``ActionOutboxWorker``).
- Publication receipt reconciliation (``summarize_publication_receipts``).
"""
from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from core.decision_gate import DecisionSource, decision_gate
from services.action_outbox_worker import ActionOutboxWorker
from services.director import Director
from services.director.evidence_verification import (
    EvidenceRegistry,
    VerificationAuthority,
    build_evidence_record,
    build_verification_record,
    evidence_hashes_for_refs,
)
from services.director.execution_authority import (
    InMemoryMissionAuthorityStore,
    MissionExecutionAuthority,
)
from services.director.orchestration.director_swarm import assess_swarm_roster
from services.director.orchestration.state_machine import MissionTransitionRejected
from services.director.orchestration.swarm_planning import (
    SwarmCandidate,
    SwarmLimits,
    plan_swarm,
)
from services.director.orchestration.worker_loop import (
    MAX_AGENTS_PER_RUN,
    run_spawned_wave,
)
from services.director.orchestration.workspace_authorization import (
    WorkspaceAuthorizationDenied,
)
from tests.reliability.wp5_mission_proof_harness import (
    DurableOutboxSubstrate,
    assemble_mission_receipt,
    build_governed_kernel,
    build_mission_capability,
    build_mission_task,
    deliver_verified_outcome,
    seed_ooda_decision,
    verified_outcome_from_kernel_result,
)
from tests.reliability.wp7_integration_harness import (
    WP7SwarmStore,
)
from tests.reliability.wp9_adaptive_intelligence_harness import (
    AdapterRegistry,
    WP9SwarmRuntime,
    build_strategic_plan,
    make_gateway,
)
from tests.verification_support import trusted_authority


ORGANISM_ACTION = "organism_governed_action"
COLONY_ENGINE = "content_intelligence"
COLONY_CAPABILITY = "research.analyze"


# ---------------------------------------------------------------------------
# Ordered stage ledger
# ---------------------------------------------------------------------------


SPINE_STAGES: tuple[str, ...] = (
    "request",
    "admission",
    "decomposition",
    "claims",
    "action",
    "evidence",
    "verification",
    "terminal",
    "ooda",
)


@dataclass
class StageLedger:
    """Record the organism spine in order and refuse skipped/reordered stages.

    The ledger is an assertion aid, not an authority. It makes a passing test
    prove that every stage actually ran, rather than only that the final value
    looked right.
    """

    stages: list[dict[str, Any]] = field(default_factory=list)

    def record(self, stage: str, **detail: Any) -> None:
        if stage not in SPINE_STAGES:
            raise AssertionError(f"unknown_organism_stage:{stage}")
        if self.stages:
            previous = SPINE_STAGES.index(self.stages[-1]["stage"])
            current = SPINE_STAGES.index(stage)
            if current <= previous:
                raise AssertionError(
                    f"organism_stage_out_of_order:{self.stages[-1]['stage']}->{stage}"
                )
        self.stages.append({"stage": stage, **detail})

    @property
    def names(self) -> list[str]:
        return [entry["stage"] for entry in self.stages]

    def require_complete(self) -> None:
        missing = [stage for stage in SPINE_STAGES if stage not in self.names]
        if missing:
            raise AssertionError(f"organism_spine_incomplete:{','.join(missing)}")


# ---------------------------------------------------------------------------
# Colony: real assessment/planner/wave runner with a claim-recording store
# ---------------------------------------------------------------------------


class ClaimRecordingStore(WP7SwarmStore):
    """Durable-shape wave store that records exactly-once agent claims."""

    def __init__(self) -> None:
        super().__init__()
        self.claims: list[str] = []
        self._claimed: set[str] = set()

    async def claim_worker_wave_agent(
        self, *, agent_id: str, **_: Any
    ) -> dict[str, Any]:
        if agent_id in self._claimed:
            return {"claimed": False, "reason": "durable_agent_already_claimed"}
        self._claimed.add(agent_id)
        self.claims.append(agent_id)
        return {"claimed": True, "status": "dispatching"}

    async def finalize_worker_wave(
        self, *, result_summary: Mapping[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        results = list((result_summary or {}).get("results") or [])
        statuses = [str(item.get("status") or "") for item in results]
        if not statuses:
            status = "failed"
        elif any(status in {"outcome_unknown", "timeout"} for status in statuses):
            status = "needs_reconciliation"
        elif all(status == "completed" for status in statuses):
            status = "completed"
        elif any(status == "completed" for status in statuses):
            status = "partial"
        else:
            status = "failed"
        return {"status": status}


class ColonyRuntime(WP9SwarmRuntime):
    """Local wave runtime with deterministic fault injection.

    ``fail_agents`` raises a deterministic runtime rejection (a known
    non-success). ``deny_agents`` raises a workspace authorization denial
    before the adapter boundary. ``crash_agents`` raises an unexpected
    exception that must be preserved as ``outcome_unknown``.
    """

    def __init__(
        self,
        candidates: Sequence[SwarmCandidate],
        *,
        fail_agents: Sequence[str] = (),
        deny_agents: Sequence[str] = (),
        crash_agents: Sequence[str] = (),
        started: Any = None,
        release: Any = None,
        fail_first: bool = False,
    ) -> None:
        super().__init__(candidates)
        self.store = ClaimRecordingStore()
        self.fail_agents = set(fail_agents)
        self.deny_agents = set(deny_agents)
        self.crash_agents = set(crash_agents)
        self.started = started
        self.release = release
        self.fail_first = fail_first
        self._execution_count = 0
        self.executed_agent_ids: list[str] = []

    async def execute_agent(self, **kwargs: Any) -> Any:
        agent_id = str(kwargs.get("agent_id") or "")
        self.executed_agent_ids.append(agent_id)
        self._execution_count += 1
        execution_index = self._execution_count
        if self.started is not None:
            self.started.set()
        if self.release is not None:
            await self.release.wait()
        if "*" in self.deny_agents or agent_id in self.deny_agents:
            raise WorkspaceAuthorizationDenied("workspace_policy_denied")
        if self.fail_first and execution_index == 1:
            raise MissionTransitionRejected("advisory_agent_rejected")
        if "*" in self.fail_agents or agent_id in self.fail_agents:
            raise MissionTransitionRejected("advisory_agent_rejected")
        if "*" in self.crash_agents or agent_id in self.crash_agents:
            raise RuntimeError("adapter_transport_crashed")
        return await super().execute_agent(**kwargs)


@dataclass
class ColonyResult:
    assessment: Any
    plan: Any
    wave: dict[str, Any] | None
    runtime: ColonyRuntime | None
    stopped_reason: str = ""


def colony_assignments(
    plan: Mapping[str, Any],
    *,
    tokens: int = 600,
    roles: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """One specialist per plan step, matching the registered engine scope."""
    roles = dict(roles or {})
    assignments: list[dict[str, Any]] = []
    for index, step in enumerate(plan.get("steps", [])):
        task_id = str(step["step_id"])
        assignments.append(
            {
                "task_id": task_id,
                "engine_id": COLONY_ENGINE,
                "capability": COLONY_CAPABILITY,
                "role": roles.get(task_id, f"Specialist {index + 1}"),
                "priority": 10 - index,
                "estimated_tokens": tokens,
            }
        )
    return assignments


async def run_colony(
    *,
    plan: Mapping[str, Any],
    limits: SwarmLimits,
    gateway: Any | None = None,
    mission_id: str,
    workspace_id: str,
    assignments: Sequence[Mapping[str, Any]] | None = None,
    **runtime_faults: Any,
) -> ColonyResult:
    """Assess, plan and run a bounded advisory colony on real code paths."""
    if gateway is None:
        gateway = make_gateway(
            complexity_score=0.8,
            assignments=assignments or colony_assignments(plan),
        )
    tasks = [
        {
            "task_id": str(step["step_id"]),
            "description": str(step["objective"]),
            "capability": str(step["capability"]),
            "sector": str(step["sector"]),
            "status": "approval_required",
            "depends_on": list(step.get("depends_on") or []),
            "success_criteria": list(step.get("acceptance_criteria") or []),
        }
        for step in plan.get("steps", [])
    ]
    assessment = await assess_swarm_roster(
        gateway=gateway,
        workspace_id=workspace_id,
        mission_id=mission_id,
        idempotency_prefix=f"colony-{mission_id}",
        tasks=tasks,
        adapter_catalogue=[
            {
                "engine_id": COLONY_ENGINE,
                "capabilities": [COLONY_CAPABILITY],
                "authority": "none",
            }
        ],
        existing_agents=None,
    )
    if not assessment.spawn_recommended:
        return ColonyResult(assessment, None, None, None, "no_evidence_gap")

    swarm_plan = plan_swarm(
        complexity_score=assessment.complexity_score,
        task_ids=[task["task_id"] for task in tasks],
        candidates=assessment.candidates,
        registry=AdapterRegistry({COLONY_ENGINE: (COLONY_CAPABILITY,)}),
        limits=limits,
    )
    if not swarm_plan.selected:
        return ColonyResult(assessment, swarm_plan, None, None, "no_candidates_selected")

    runtime = ColonyRuntime(swarm_plan.selected, **runtime_faults)
    wave = await run_spawned_wave(
        runtime,
        mission_id=mission_id,
        workspace_id=workspace_id,
        agent_ids=[candidate.agent_id for candidate in swarm_plan.selected],
        objectives={
            candidate.agent_id: f"{candidate.role} for {candidate.task_id}"
            for candidate in swarm_plan.selected
        },
        idempotency_prefix=f"colony-wave-{mission_id}",
        correlation_id=f"corr-colony-{mission_id}",
    )
    return ColonyResult(assessment, swarm_plan, wave, runtime)


# ---------------------------------------------------------------------------
# Governed action through the canonical DecisionGate + Action Kernel
# ---------------------------------------------------------------------------


@dataclass
class GovernedMission:
    director: Director
    task: Any
    kernel: Any
    outbox: DurableOutboxSubstrate
    decision: Any
    calls: list[int]
    authority: MissionExecutionAuthority
    authority_store: InMemoryMissionAuthorityStore


def mint_director_decision(
    *,
    db: DurableOutboxSubstrate,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    action_type: str = ORGANISM_ACTION,
):
    """Mint the exact Director-bound approval consumed by the kernel."""
    decision_gate.set_supabase(db)
    from services.governed_decision_binding import resolve_or_mint_director_decision

    idempotency_key = f"idem-{task_id}"
    consumption_key = "act_" + hashlib.sha256(
        f"{workspace_id}|{idempotency_key}".encode()
    ).hexdigest()[:24]
    return resolve_or_mint_director_decision(
        decision_gate,
        director_approval_id=f"organism-approval:{mission_id}:{task_id}",
        workspace_id=workspace_id,
        action_name=action_type,
        approved=True,
        approved_by="organism-operator",
        source=DecisionSource.DIRECTOR_AUTO,
        risk_level="high",
        reason="organism_system_proof_approval",
        parameter_digest=decision_gate.canonical_parameter_digest(
            {"mission_id": mission_id, "task_id": task_id}
        ),
        consumption_key=consumption_key,
        correlation_id=f"organism:{mission_id}:{task_id}",
        metadata={
            "mission_id": mission_id,
            "task_id": task_id,
            "tenant_id": f"tenant:{workspace_id}",
            "approval_record_source": "organism_system_proof",
        },
    )


def build_governed_mission(
    *,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    action_type: str = ORGANISM_ACTION,
    handler_result: Mapping[str, Any] | None = None,
) -> GovernedMission:
    """Compose admission, decision, kernel, Director and one task."""
    authority_store = InMemoryMissionAuthorityStore()
    authority_store.register_legacy_admission(
        {
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "task_ids": [task_id],
        }
    )
    authority = MissionExecutionAuthority(authority_store)

    outbox = DurableOutboxSubstrate()
    decision = mint_director_decision(
        db=outbox,
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        action_type=action_type,
    )
    calls: list[int] = []
    kernel = build_governed_kernel(
        gate=decision_gate,
        calls=calls,
        db=outbox,
        action_type=action_type,
        handler_result=dict(handler_result) if handler_result else None,
    )
    director = Director(supabase_client=None)
    director.set_execution_authority(authority)
    director.capabilities[action_type] = build_mission_capability(
        kernel=kernel,
        mission_id=mission_id,
        task_id=task_id,
        action_type=action_type,
    )
    task = build_mission_task(
        task_id=task_id,
        mission_id=mission_id,
        workspace_id=workspace_id,
        decision_id=decision.decision_id,
        idempotency_key=f"idem-{task_id}",
        action_type=action_type,
        correlation_id=f"corr-{task_id}",
    )
    director.tasks[task.id] = task
    return GovernedMission(
        director=director,
        task=task,
        kernel=kernel,
        outbox=outbox,
        decision=decision,
        calls=calls,
        authority=authority,
        authority_store=authority_store,
    )


async def execute_governed_task(mission: GovernedMission) -> Any:
    admission = await mission.authority.require_task(
        task=mission.task, capability=mission.director.capabilities[ORGANISM_ACTION]
    )
    if not admission.allowed:
        raise AssertionError(f"organism_admission_denied:{admission.reason}")
    return await mission.director._execute_async(mission.task.id)


# ---------------------------------------------------------------------------
# Independent verification (WP-04 trust boundary)
# ---------------------------------------------------------------------------


@dataclass
class VerifiedMission:
    authority: VerificationAuthority
    registry: EvidenceRegistry
    verification: Any
    evidence_refs: tuple[str, ...]


def issue_independent_verification(
    *,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    producer_id: str,
    verifier_id: str = "independent-reviewer",
    result: str = "PASS",
) -> VerifiedMission:
    """Producer evidence plus a signed independent PASS over that evidence."""
    authority, _private_key, _public_key = trusted_authority(verifier_id)
    registry = EvidenceRegistry(verification_authority=authority)
    refs = (
        f"evidence:{mission_id}:receipt",
        f"evidence:{mission_id}:outbox",
    )
    for ref in refs:
        registry.add_evidence(
            build_evidence_record(
                evidence_id=ref,
                workspace_id=workspace_id,
                mission_id=mission_id,
                task_id=task_id,
                source="canonical_action_kernel",
                source_type="governed_receipt",
                content={"ref": ref},
                trust_class="verified_primary",
            )
        )
    record = build_verification_record(
        verification_id=f"verification:{mission_id}",
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        verifier_id=verifier_id,
        producer_id=producer_id,
        method="independent_review",
        independent=True,
        evidence_refs=refs,
        checked_evidence_hashes=evidence_hashes_for_refs(refs),
        result=result,
        reason="organism_independent_review",
    )
    from tests.verification_support import issue_with_authority_key

    issued = issue_with_authority_key(authority, record)
    return VerifiedMission(
        authority=authority,
        registry=registry,
        verification=issued,
        evidence_refs=refs,
    )


# ---------------------------------------------------------------------------
# Durable action-outbox lease double (real drainer protocol)
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class LeaseOutboxDB:
    """Deterministic model of the SQL claim/lease/finalize protocol.

    Mirrors migrations 045/047/058: a row is claimable when pending or when a
    ``processing`` lease has expired. A finalize with a stale token is refused.
    """

    def __init__(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        clock: FakeClock | None = None,
        lease_seconds: int = 30,
    ) -> None:
        self.rows = {str(row["intent_id"]): dict(row) for row in rows}
        self.clock = clock or FakeClock()
        self.lease_seconds = lease_seconds
        self._tokens = 0
        self.claim_calls = 0
        # Models the SQL row lock used by ``claim_action_outbox`` so concurrent
        # drainers cannot both observe the same pending row.
        self._lock = threading.Lock()

    def _due(self, row: Mapping[str, Any]) -> bool:
        if row["status"] == "pending":
            return True
        if row["status"] == "processing":
            expires = row.get("lease_expires_at")
            return expires is not None and expires <= self.clock.now
        return False

    def claim(self, worker_id: str, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            self.claim_calls += 1
            claimed: list[dict[str, Any]] = []
            for row in self.rows.values():
                if len(claimed) >= limit:
                    break
                if not self._due(row):
                    continue
                self._tokens += 1
                row["status"] = "processing"
                row["lease_owner"] = worker_id
                row["lease_token"] = f"tok-{self._tokens}"
                row["lease_expires_at"] = self.clock.now + self.lease_seconds
                row["attempts"] = int(row.get("attempts", 0)) + 1
                claimed.append(dict(row))
            return claimed

    def renew(self, intent_id: str, token: str, lease_seconds: int) -> bool:
        row = self.rows[intent_id]
        if (
            row["status"] == "processing"
            and row.get("lease_token") == token
            and row.get("lease_expires_at") is not None
            and row["lease_expires_at"] > self.clock.now
        ):
            row["lease_expires_at"] = self.clock.now + lease_seconds
            return True
        return False

    def finalize(self, intent_id: str, token: str, status: str) -> bool:
        row = self.rows[intent_id]
        if row["status"] == "processing" and row.get("lease_token") == token:
            row["status"] = status
            row["lease_owner"] = None
            row["lease_token"] = None
            row["lease_expires_at"] = None
            return True
        return False

    def row(self, intent_id: str) -> dict[str, Any]:
        return dict(self.rows[intent_id])


class _Result:
    def __init__(self, data: Any) -> None:
        self.data = data

    def execute(self) -> "_Result":
        return self


class RpcOutboxDB:
    """Supabase-shaped adapter over :class:`LeaseOutboxDB` using real RPC names."""

    def __init__(self, lease_db: LeaseOutboxDB) -> None:
        self.lease_db = lease_db

    def rpc(self, name: str, payload: Mapping[str, Any]) -> _Result:
        if name == "claim_action_outbox":
            return _Result(
                self.lease_db.claim(
                    str(payload["p_worker_id"]), int(payload["p_limit"])
                )
            )
        if name == "renew_action_outbox_lease":
            return _Result(
                self.lease_db.renew(
                    str(payload["p_intent_id"]),
                    str(payload["p_lease_token"]),
                    int(payload["p_lease_seconds"]),
                )
            )
        if name == "finalize_action_outbox":
            return _Result(
                self.lease_db.finalize(
                    str(payload["p_intent_id"]),
                    str(payload["p_lease_token"]),
                    str(payload["p_status"]),
                )
            )
        raise AssertionError(f"unexpected_outbox_rpc:{name}")

    def table(self, name: str) -> Any:
        raise AssertionError(f"unexpected_outbox_table:{name}")


def outbox_row(intent_id: str = "act-organism-1", *, workspace_id: str = "ws-organism") -> dict[str, Any]:
    return {
        "intent_id": intent_id,
        "workspace_id": workspace_id,
        "action_type": ORGANISM_ACTION,
        "status": "pending",
        "attempts": 0,
        "lease_token": None,
        "lease_expires_at": None,
    }


def make_worker(
    db: RpcOutboxDB, *, lease_seconds: int = 30, process_row: Any = None
) -> ActionOutboxWorker:
    worker = ActionOutboxWorker(db=db, lease_seconds=lease_seconds)
    if process_row is not None:
        worker.process_row = process_row
    return worker


__all__ = [
    "COLONY_CAPABILITY",
    "COLONY_ENGINE",
    "ClaimRecordingStore",
    "ColonyResult",
    "ColonyRuntime",
    "DurableOutboxSubstrate",
    "FakeClock",
    "GovernedMission",
    "LeaseOutboxDB",
    "MAX_AGENTS_PER_RUN",
    "ORGANISM_ACTION",
    "RpcOutboxDB",
    "SPINE_STAGES",
    "StageLedger",
    "VerifiedMission",
    "assemble_mission_receipt",
    "build_governed_mission",
    "build_mission_task",
    "build_strategic_plan",
    "colony_assignments",
    "deliver_verified_outcome",
    "execute_governed_task",
    "issue_independent_verification",
    "make_gateway",
    "make_worker",
    "outbox_row",
    "run_colony",
    "seed_ooda_decision",
    "verified_outcome_from_kernel_result",
]
