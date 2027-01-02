"""The one way a native engine introduces work into the Colony.

Any authorized engine may submit a mission here. An engine states intent and
context; it does not pick agents, dictate execution, own colony state or grant
permission. The colony decomposes, matches capabilities, and its agents then
discover and claim the work through the existing board.

Two things this module refuses to blur:

* **Trusted identity versus producer assertion.** The authenticated caller is
  the producer. A payload field claiming a different producer is rejected, not
  overridden - otherwise any engine could speak for any other.
* **Intake versus authority.** A submission records intent. It never confers
  execution or publishing permission; that stays with the Action Kernel.

Durability reuses ``admit_workspace_mission``, which is already atomic and
idempotent at the database. One coupling is documented rather than hidden: the
existing schema requires ``plan_id``, a Director artifact, so the durable adapter
rejects submissions that cannot bind a plan. Removing that FK is a schema change
that needs separate review.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

from .task_board import BoardTask

#: Contract version. A producer that speaks another version is rejected, so a
#: future breaking change cannot silently half-apply.
INTAKE_CONTRACT_VERSION = "mission-intake.v1"

#: Native engines permitted to introduce missions. Adding one is a deliberate
#: act with an owner, not an implicit side effect of deploying a new engine.
TRUSTED_PRODUCERS = frozenset(
    {
        "scheduler",
        "brand_scheduler",
        "kdo_system_testing",
        "engineering_worker",
        "director",
        "colony",
    }
)

PRIORITIES = frozenset({"low", "normal", "high", "critical"})

MAX_IDEMPOTENCY_KEY = 200
MAX_OBJECTIVE = 4000
MAX_EXPECTED_OUTCOME = 4000
MAX_CAPABILITIES = 32
MAX_CAPABILITY_LEN = 120
MAX_REFS = 64
MAX_REF_LEN = 500
MAX_CONSTRAINT_LEN = 500

#: Rejection codes. Every one is reported to the producer; none is silent.
REJECT_VERSION_UNSUPPORTED = "contract_version_unsupported"
REJECT_PAYLOAD_NOT_OBJECT = "payload_must_be_object"
REJECT_PRODUCER_NOT_AUTHORIZED = "producer_not_authorized"
REJECT_PRODUCER_SPOOFED = "producer_identity_asserted_differs_from_caller"
REJECT_WORKSPACE_MISMATCH = "workspace_scope_mismatch"
REJECT_IDEMPOTENCY_MISSING = "idempotency_key_missing_or_too_long"
REJECT_OBJECTIVE_MISSING = "objective_missing_or_too_long"
REJECT_OUTCOME_MISSING = "expected_outcome_missing_or_too_long"
REJECT_CAPABILITY_INVALID = "requested_capabilities_invalid"
REJECT_PRIORITY_INVALID = "priority_invalid"
REJECT_AUTHORIZATION_MISSING = "authorization_reference_missing"
REJECT_REFS_INVALID = "references_invalid"
REJECT_CONSTRAINT_INVALID = "constraints_invalid"
REJECT_PLAN_UNBOUND = "plan_binding_required_by_current_schema"
REJECT_DUPLICATE_CONFLICT = "idempotency_key_reused_with_different_request"
REJECT_CAPABILITIES_UNDECLARED = "capabilities_not_declared_in_workforce"
REJECT_CATALOGUE_UNAVAILABLE = "capability_catalogue_unavailable"


@dataclass(frozen=True)
class IntakeRequest:
    """A validated submission. Construction implies validation already passed."""

    contract_version: str
    workspace_id: str
    produced_by: str
    idempotency_key: str
    objective: str
    expected_outcome: str
    requested_capabilities: tuple[str, ...]
    priority: str = "normal"
    brand_id: str | None = None
    constraints: tuple[str, ...] = ()
    dependency_refs: tuple[str, ...] = ()
    context_refs: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    authorization_ref: str = ""
    plan_id: str | None = None
    correlation_id: str = ""

    @property
    def mission_id(self) -> str:
        """Deterministic: a retry of the same submission lands on one mission."""
        digest = hashlib.sha256(
            f"{self.workspace_id}|{self.idempotency_key}".encode("utf-8")
        ).hexdigest()
        return f"mis_{digest[:24]}"


@dataclass(frozen=True)
class IntakeReceipt:
    accepted: bool
    mission_id: str | None = None
    reason_codes: tuple[str, ...] = ()
    duplicate: bool = False
    correlation_id: str = ""
    produced_by: str = ""
    workspace_id: str = ""
    tasks: tuple[dict[str, Any], ...] = ()
    request_fingerprint: str = ""

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "mission_id": self.mission_id,
            "reason_codes": list(self.reason_codes),
            "duplicate": self.duplicate,
            "correlation_id": self.correlation_id,
            "produced_by": self.produced_by,
            "workspace_id": self.workspace_id,
            "tasks": [dict(item) for item in self.tasks],
            "request_fingerprint": self.request_fingerprint,
            # Intake records intent. It never authorizes anything.
            "grants_execution_authority": False,
            "grants_publish_authority": False,
        }


class ColonyMissionRpcSink:
    """Durable admission through ``stage_colony_mission``.

    Idempotency is the database's, not this object's: the primary key on
    ``(workspace_id, idempotency_key)`` is what serialises concurrent retries,
    and the NULL-safe identity check in the function is what refuses a reused
    key. This adapter holds no state, so a service restart changes nothing.

    The RPC is injected rather than imported so the store stays the only place
    that knows how to reach the database.
    """

    requires_plan_binding = False

    def __init__(self, rpc: Callable[[str, Mapping[str, Any]], Awaitable[Any]]) -> None:
        self._rpc = rpc

    async def admit_workspace_mission(self, **kwargs: Any) -> Mapping[str, Any] | None:
        params = {
            "p_workspace_id": kwargs["workspace_id"],
            "p_idempotency_key": kwargs["idempotency_key"],
            "p_mission_id": kwargs["mission_id"],
            "p_request_fingerprint": kwargs["request_fingerprint"],
            "p_tasks": list(kwargs.get("tasks") or ()),
            "p_origin_engine": kwargs.get("origin_engine") or "unknown",
            "p_contract_version": kwargs.get("contract_version") or INTAKE_CONTRACT_VERSION,
        }
        response = await self._rpc("stage_colony_mission", params)
        payload = getattr(response, "data", response)
        if isinstance(payload, list):
            payload = payload[0] if payload else None
        # The function reports refusals as {'error': ...}; surface them as a
        # refusal instead of pretending admission happened.
        if not payload or (isinstance(payload, Mapping) and payload.get("error")):
            return None
        return payload


class IntakeSink(Protocol):
    """Durable admission. The real implementation is the mission store."""

    def admit_workspace_mission(
        self, **kwargs: Any
    ) -> Awaitable[Mapping[str, Any] | None]: ...


def _bounded_str(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else ""


def _bounded_refs(value: Any) -> tuple[tuple[str, ...], bool]:
    if value in (None, ""):
        return (), True
    if not isinstance(value, (list, tuple)):
        return (), False
    if len(value) > MAX_REFS:
        return (), False
    out: list[str] = []
    for item in value:
        text = _bounded_str(item, MAX_REF_LEN)
        if not text:
            return (), False
        out.append(text)
    return tuple(out), True


def validate_intake_payload(
    payload: Any,
    *,
    trusted_producer_id: str,
    trusted_workspace_id: str,
) -> tuple[IntakeRequest | None, tuple[str, ...]]:
    """Validate a submission. Returns the request, or the reasons it is refused.

    ``trusted_*`` come from the authenticated caller, never from ``payload``.
    """
    reasons: list[str] = []
    if not isinstance(payload, Mapping):
        return None, (REJECT_PAYLOAD_NOT_OBJECT,)

    producer = str(trusted_producer_id or "").strip()
    workspace = str(trusted_workspace_id or "").strip()
    if not producer or producer not in TRUSTED_PRODUCERS:
        reasons.append(REJECT_PRODUCER_NOT_AUTHORIZED)

    asserted = str(payload.get("produced_by") or "").strip()
    if asserted and asserted != producer:
        reasons.append(REJECT_PRODUCER_SPOOFED)

    asserted_workspace = str(payload.get("workspace_id") or "").strip()
    if asserted_workspace and asserted_workspace != workspace:
        reasons.append(REJECT_WORKSPACE_MISMATCH)
    if not workspace:
        reasons.append(REJECT_WORKSPACE_MISMATCH)

    version = str(payload.get("contract_version") or "").strip()
    if version != INTAKE_CONTRACT_VERSION:
        reasons.append(REJECT_VERSION_UNSUPPORTED)

    key = _bounded_str(payload.get("idempotency_key"), MAX_IDEMPOTENCY_KEY)
    if not key:
        reasons.append(REJECT_IDEMPOTENCY_MISSING)

    objective = _bounded_str(payload.get("objective"), MAX_OBJECTIVE)
    if not objective:
        reasons.append(REJECT_OBJECTIVE_MISSING)

    outcome = _bounded_str(payload.get("expected_outcome"), MAX_EXPECTED_OUTCOME)
    if not outcome:
        reasons.append(REJECT_OUTCOME_MISSING)

    raw_caps = payload.get("requested_capabilities")
    capabilities: list[str] = []
    if not isinstance(raw_caps, (list, tuple)) or not raw_caps or len(raw_caps) > MAX_CAPABILITIES:
        reasons.append(REJECT_CAPABILITY_INVALID)
    else:
        for item in raw_caps:
            text = _bounded_str(item, MAX_CAPABILITY_LEN)
            if not text:
                reasons.append(REJECT_CAPABILITY_INVALID)
                break
            if text not in capabilities:
                capabilities.append(text)

    priority = str(payload.get("priority") or "normal").strip().lower()
    if priority not in PRIORITIES:
        reasons.append(REJECT_PRIORITY_INVALID)

    authorization_ref = _bounded_str(payload.get("authorization_ref"), MAX_REF_LEN)
    if not authorization_ref:
        reasons.append(REJECT_AUTHORIZATION_MISSING)

    dependencies, ok = _bounded_refs(payload.get("dependency_refs"))
    if not ok:
        reasons.append(REJECT_REFS_INVALID)
    contexts, ok = _bounded_refs(payload.get("context_refs"))
    if not ok:
        reasons.append(REJECT_REFS_INVALID)
    evidence, ok = _bounded_refs(payload.get("evidence_refs"))
    if not ok:
        reasons.append(REJECT_REFS_INVALID)

    raw_constraints = payload.get("constraints")
    constraints: list[str] = []
    if raw_constraints not in (None, ""):
        if not isinstance(raw_constraints, (list, tuple)) or len(raw_constraints) > MAX_REFS:
            reasons.append(REJECT_CONSTRAINT_INVALID)
        else:
            for item in raw_constraints:
                text = _bounded_str(item, MAX_CONSTRAINT_LEN)
                if not text:
                    reasons.append(REJECT_CONSTRAINT_INVALID)
                    break
                constraints.append(text)

    if reasons:
        return None, tuple(dict.fromkeys(reasons))

    request = IntakeRequest(
        contract_version=version,
        workspace_id=workspace,
        produced_by=producer,
        idempotency_key=key,
        objective=objective,
        expected_outcome=outcome,
        requested_capabilities=tuple(capabilities),
        priority=priority,
        brand_id=_bounded_str(payload.get("brand_id"), MAX_REF_LEN) or None,
        constraints=tuple(constraints),
        dependency_refs=dependencies,
        context_refs=contexts,
        evidence_refs=evidence,
        authorization_ref=authorization_ref,
        plan_id=_bounded_str(payload.get("plan_id"), MAX_REF_LEN) or None,
        correlation_id=_bounded_str(payload.get("correlation_id"), MAX_REF_LEN),
    )
    return request, ()


def request_fingerprint(request: IntakeRequest) -> str:
    """Stable hash of the semantic request, so a changed retry is detectable."""
    canonical = json.dumps(
        {
            "contract_version": request.contract_version,
            "workspace_id": request.workspace_id,
            "produced_by": request.produced_by,
            "objective": request.objective,
            "expected_outcome": request.expected_outcome,
            "requested_capabilities": list(request.requested_capabilities),
            "priority": request.priority,
            "brand_id": request.brand_id,
            "constraints": list(request.constraints),
            "dependency_refs": list(request.dependency_refs),
            "context_refs": list(request.context_refs),
            "evidence_refs": list(request.evidence_refs),
            "authorization_ref": request.authorization_ref,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def plan_intake_work(request: IntakeRequest) -> tuple[BoardTask, ...]:
    """Materialize the *declared capability needs* as claimable work.

    This is not decomposition. Intake says which capabilities the mission needs;
    it does not order them, group them or choose who runs them. Structuring the
    work is the colony's job, and no task here names an agent.
    """
    tasks: list[BoardTask] = []
    for capability in request.requested_capabilities:
        task_id = f"{request.mission_id}:{capability}"[:128]
        tasks.append(
            BoardTask(
                task_id=task_id,
                capability=capability,
                status="available",
                depends_on=(),
                requires_review="review" in capability or capability.endswith("_gate"),
            )
        )
    return tuple(tasks)


def grounding_block(request: IntakeRequest) -> dict[str, Any]:
    """References the worker needs, carried with every task of the mission.

    These are transported, not interpreted. Intake does not claim to enforce
    them: a constraint becomes operational only where a downstream mechanism
    reads it. Carrying them here is what stops them being silently dropped.
    """
    return {
        "constraints": list(request.constraints),
        "context_refs": list(request.context_refs),
        "evidence_refs": list(request.evidence_refs),
        "dependency_refs": list(request.dependency_refs),
        "brand_id": request.brand_id,
        "origin_engine": request.produced_by,
        "intake_contract_version": request.contract_version,
        "enforcement": "transported_only",  # nothing here enforces a constraint
    }


class MissionIntakeService:
    """One entrypoint for every native engine."""

    def __init__(
        self,
        *,
        sink: IntakeSink | None = None,
        capability_catalogue: Sequence[str] | None = None,
    ) -> None:
        self._sink = sink
        self._catalogue: frozenset[str] | None = (
            frozenset(str(item).strip() for item in capability_catalogue if str(item).strip())
            if capability_catalogue is not None
            else None
        )
        self._accepted: dict[tuple[str, str], IntakeReceipt] = {}
        self._lock = asyncio.Lock()

    async def submit(
        self,
        payload: Any,
        *,
        trusted_producer_id: str,
        trusted_workspace_id: str,
        correlation_id: str = "",
    ) -> IntakeReceipt:
        request, reasons = validate_intake_payload(
            payload,
            trusted_producer_id=trusted_producer_id,
            trusted_workspace_id=trusted_workspace_id,
        )
        if request is None:
            return IntakeReceipt(
                accepted=False,
                reason_codes=reasons,
                correlation_id=correlation_id,
                produced_by=str(trusted_producer_id or ""),
                workspace_id=str(trusted_workspace_id or ""),
            )

        # No catalogue means we cannot tell declared capabilities from invented
        # ones, so we refuse. Creating work nobody can claim is worse than a
        # clear rejection the producer can act on.
        if self._catalogue is None:
            return IntakeReceipt(
                accepted=False,
                reason_codes=(REJECT_CATALOGUE_UNAVAILABLE,),
                correlation_id=correlation_id,
                produced_by=request.produced_by,
                workspace_id=request.workspace_id,
            )
        undeclared = tuple(
            capability
            for capability in request.requested_capabilities
            if capability not in self._catalogue
        )
        if undeclared:
            return IntakeReceipt(
                accepted=False,
                reason_codes=(f"{REJECT_CAPABILITIES_UNDECLARED}:{','.join(sorted(undeclared))}",),
                correlation_id=correlation_id,
                produced_by=request.produced_by,
                workspace_id=request.workspace_id,
            )

        fingerprint = request_fingerprint(request)
        identity = (request.workspace_id, request.idempotency_key)

        async with self._lock:
            previous = self._accepted.get(identity)
            if previous is not None:
                if previous.request_fingerprint != fingerprint:
                    return IntakeReceipt(
                        accepted=False,
                        mission_id=previous.mission_id,
                        reason_codes=(REJECT_DUPLICATE_CONFLICT,),
                        correlation_id=correlation_id,
                        produced_by=request.produced_by,
                        workspace_id=request.workspace_id,
                        request_fingerprint=fingerprint,
                    )
                return IntakeReceipt(
                    accepted=True,
                    mission_id=previous.mission_id,
                    duplicate=True,
                    correlation_id=previous.correlation_id or correlation_id,
                    produced_by=previous.produced_by,
                    workspace_id=previous.workspace_id,
                    tasks=previous.tasks,
                    request_fingerprint=previous.request_fingerprint,
                )

            tasks = plan_intake_work(request)
            grounding = grounding_block(request)
            task_rows = [
                {
                    "task_id": item.task_id,
                    "capability": item.capability,
                    "status": item.status,
                    "depends_on": list(item.depends_on),
                    "requires_review": item.requires_review,
                    "grounding": dict(grounding),
                }
                for item in tasks
            ]

            admitted: Any = None
            if self._sink is not None:
                if not request.plan_id and _sink_requires_plan(self._sink):
                    return IntakeReceipt(
                        accepted=False,
                        reason_codes=(REJECT_PLAN_UNBOUND,),
                        correlation_id=correlation_id,
                        produced_by=request.produced_by,
                        workspace_id=request.workspace_id,
                        request_fingerprint=fingerprint,
                    )
                admitted = await self._sink.admit_workspace_mission(
                    workspace_id=request.workspace_id,
                    idempotency_key=request.idempotency_key,
                    plan_id=request.plan_id or "",
                    mission_id=request.mission_id,
                    request_fingerprint=fingerprint,
                    tasks=task_rows,
                    origin_engine=request.produced_by,
                    contract_version=request.contract_version,
                )
                if admitted is None:
                    return IntakeReceipt(
                        accepted=False,
                        mission_id=request.mission_id,
                        reason_codes=("admission_refused_by_store",),
                        correlation_id=correlation_id,
                        produced_by=request.produced_by,
                        workspace_id=request.workspace_id,
                        request_fingerprint=fingerprint,
                    )

            receipt = IntakeReceipt(
                accepted=True,
                mission_id=request.mission_id,
                duplicate=bool(admitted.get("duplicate")) if isinstance(admitted, Mapping) else False,
                correlation_id=request.correlation_id or correlation_id,
                produced_by=request.produced_by,
                workspace_id=request.workspace_id,
                tasks=tuple(task_rows),
                request_fingerprint=fingerprint,
            )
            self._accepted[identity] = receipt
            return receipt

    def tasks_for_mission(self, mission_id: str) -> tuple[dict[str, Any], ...]:
        """Correlation: the board work an accepted mission created."""
        for receipt in self._accepted.values():
            if receipt.mission_id == mission_id:
                return receipt.tasks
        return ()


def _sink_requires_plan(sink: IntakeSink) -> bool:
    """Whether this sink demands a Director plan artifact.

    The mission store does, because ``director_missions.plan_id`` is NOT NULL.
    A future migration can relax that; until it is reviewed, intake tells the
    producer the truth instead of inventing a plan id.
    """
    return bool(getattr(sink, "requires_plan_binding", True))
