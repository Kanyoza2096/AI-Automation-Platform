"""Fail-closed dispatch authorization for routine scheduled advisory missions.

Mission admission proves that a workspace policy pre-authorised converting a
scheduled proposal into planned tasks. It does not grant execution authority.
This module makes the narrower dispatch decision: only the registered Director
workload may run a bounded advisory swarm when the durable admission receipt,
the current workspace policy revision, the canonical plan/task records, the
advisory-only authority contract and the persisted specialist roster all agree.

It never authorises content publishing, task approval or completion, deployment,
the Engineering Worker, manual requests, another workspace, or any external
action. Missing or ambiguous evidence is held, not inferred.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping, Sequence

from .execution_authority import (
    MissionAuthorityDenied,
    MissionExecutionAuthority,
    MissionExecutionOwner,
)
from .scheduled_mission_admission import (
    MissionAdmissionPolicyError,
    build_workspace_mission_plan,
    evaluate_scheduled_mission_admission,
    validate_workspace_admission_policy,
)

ACTION_TYPE = "scheduled_content_research"
PROPOSAL_SCHEMA = "kdo.director.scheduled-content-mission-proposal.v1"

ACTIVE_MISSION_STATUSES = frozenset({"admitted", "queued", "running"})
TERMINAL_MISSION_STATUSES = frozenset(
    {"completed", "partial", "failed", "cancelled"}
)

MAX_AGENTS_PER_MISSION = 8
MAX_CONCURRENT_AGENTS = 4
MAX_AGENTS_PER_TASK = 3
MAX_ESTIMATED_TOKENS = 12000
MAX_TASKS = 6

_ENGINEERING_MARKERS = (
    "engineering_worker",
    "engineering-worker",
    "kdo_engineering",
)
_FORBIDDEN_CAPABILITY_MARKERS = (
    "publish",
    "external_communicat",
    "deploy",
    "destructive",
    "privilege",
    "financial",
    "engineering.",
)
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _hold(reason: str, **details: Any) -> dict[str, Any]:
    return {"decision": "hold", "reason": str(reason), "dispatch": None, **details}


def _skip(reason: str, **details: Any) -> dict[str, Any]:
    return {"decision": "skip", "reason": str(reason), "dispatch": None, **details}


def _text(value: Any, limit: int = 128) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _advisory_contract_ok(
    payload: Mapping[str, Any], *, require_execution_flags: bool = False
) -> bool:
    if payload.get("authority") != "none":
        return False
    if payload.get("advisory_only") is not True:
        return False
    if payload.get("external_actions_authorized") is not False:
        return False
    if require_execution_flags and payload.get("execution_authority_granted") is not False:
        return False
    return True


def _has_prior_handoff(state: Mapping[str, Any]) -> bool:
    """Detect any durable sign that a workload handoff already happened."""
    for key in ("agents", "pending_handoffs", "task_assignments", "engine_progress"):
        value = state.get(key)
        if isinstance(value, Mapping) and value:
            return True
    task_status = state.get("task_status")
    if isinstance(task_status, Mapping) and any(
        str(value).strip().lower() != "planned" for value in task_status.values()
    ):
        return True
    selected = state.get("selected_engines")
    if isinstance(selected, (list, tuple)) and selected:
        return True
    budget = state.get("budget")
    if isinstance(budget, Mapping):
        for key in ("tokens_used", "rounds_used", "provider_calls"):
            value = budget.get(key)
            if _int(value) and value > 0:
                return True
    return state.get("execution_started") is True or state.get("agents_spawned") is True


def _canonical_task_id(workspace_id: str, mission_id: str, proposal_task_id: str) -> str:
    """Reproduce the admission RPC's deterministic canonical task identity."""
    digest = hashlib.md5(
        f"{workspace_id}|{mission_id}|{proposal_task_id}".encode("utf-8")
    ).hexdigest()
    return "task_" + digest


def _is_forbidden_engine(engine_id: str) -> bool:
    value = engine_id.lower()
    return any(marker in value for marker in _ENGINEERING_MARKERS)


def _is_forbidden_capability(capability: str) -> bool:
    value = capability.lower()
    return any(marker in value for marker in _FORBIDDEN_CAPABILITY_MARKERS)


class _AdmissionSnapshot:
    """Read-only snapshot of the exact mission and receipt already loaded.

    It lets the canonical MissionExecutionAuthority re-check the workspace-native
    admission contract without a second database read or a second registry.
    """

    durable = True

    def __init__(
        self, mission: Mapping[str, Any], admission: Mapping[str, Any]
    ) -> None:
        self.mission = dict(mission)
        self.admission = dict(admission)

    async def get_v2_mission(
        self, *, mission_id: str, workspace_id: str | None
    ) -> Mapping[str, Any] | None:
        if (
            str(self.mission.get("mission_id") or "") == str(mission_id or "")
            and (
                workspace_id is None
                or str(self.mission.get("workspace_id") or "") == str(workspace_id)
            )
        ):
            return dict(self.mission)
        return None

    async def get_legacy_admission(
        self, *, workspace_id: str, mission_id: str
    ) -> Mapping[str, Any] | None:
        return None

    async def get_workspace_admission(
        self, *, workspace_id: str, idempotency_key: str
    ) -> Mapping[str, Any] | None:
        if (
            str(self.admission.get("workspace_id") or "") == str(workspace_id or "")
            and str(self.admission.get("idempotency_key") or "")
            == str(idempotency_key or "")
        ):
            return dict(self.admission)
        return None


async def evaluate_scheduled_dispatch_authority(
    *,
    workspace_id: str,
    mission_id: str,
    proposal: Mapping[str, Any] | None,
    mission: Mapping[str, Any] | None,
    admission: Mapping[str, Any] | None,
    plan: Mapping[str, Any] | None,
    policy_record: Mapping[str, Any] | None,
    task_rows: Sequence[Mapping[str, Any]],
    action_type: str,
    policy_invalid: bool = False,
) -> dict[str, Any]:
    """Return allow/hold/skip for one admitted scheduled advisory mission.

    The decision is deliberately built only from durable receipts and the
    current canonical policy. A global feature flag may still suppress dispatch
    before this function is called; nothing here widens that flag.
    """
    workspace = _text(workspace_id, 128)
    mission_key = _text(mission_id, 128)
    if not workspace or not mission_key:
        return _hold("dispatch_identity_missing")
    if action_type != ACTION_TYPE:
        return _hold("dispatch_action_not_scheduled_content_research")

    if not isinstance(proposal, Mapping):
        return _hold("admitted_proposal_receipt_missing")
    if proposal.get("schema_version") != PROPOSAL_SCHEMA:
        return _hold("proposal_schema_invalid")
    if _text(proposal.get("workspace_id")) != workspace:
        return _hold("proposal_workspace_mismatch")
    if proposal.get("trigger_source") != "scheduled":
        return _hold("proposal_not_scheduled")
    if proposal.get("mission_admitted") is not True:
        return _hold("proposal_mission_not_admitted")
    if proposal.get("execution_started") is not False:
        return _hold("proposal_execution_already_started")
    if proposal.get("agents_spawned") is not False:
        return _hold("proposal_agents_already_spawned")
    if proposal.get("publishing_route") != "existing_action_kernel_only":
        return _hold("proposal_publishing_route_invalid")
    if not _advisory_contract_ok(proposal):
        return _hold("proposal_authority_contract_invalid")
    proposal_id = _text(proposal.get("proposal_id"))
    request_fingerprint = _text(proposal.get("request_fingerprint"), 64)
    if not proposal_id or not _HEX64.fullmatch(request_fingerprint):
        return _hold("proposal_receipt_identity_invalid")

    source_job = proposal.get("source_job")
    if not isinstance(source_job, Mapping):
        return _hold("scheduled_source_job_missing")
    if source_job.get("source_type") != "scheduled_automation_job":
        return _hold("scheduled_source_job_type_invalid")
    if _text(source_job.get("workspace_id")) != workspace:
        return _hold("scheduled_source_job_workspace_mismatch")
    correlation = _text(proposal.get("correlation_id"), 128)
    request_id = _text(proposal.get("request_id"), 128)
    if not correlation or not request_id:
        return _hold("proposal_dispatch_identity_missing")
    if (
        _text(source_job.get("correlation_id"), 190) != correlation
        or _text(source_job.get("request_id"), 190) != request_id
    ):
        return _hold("scheduled_source_job_correlation_mismatch")

    if not isinstance(mission, Mapping):
        return _hold("mission_receipt_missing")
    if (
        _text(mission.get("mission_id")) != mission_key
        or _text(mission.get("workspace_id")) != workspace
        or mission.get("scope_type") != "workspace"
    ):
        return _hold("mission_receipt_identity_mismatch")
    mission_status = _text(mission.get("status"), 32).lower()
    if mission_status in TERMINAL_MISSION_STATUSES:
        return _skip("mission_terminal", mission_status=mission_status)
    if mission_status not in ACTIVE_MISSION_STATUSES:
        return _hold("mission_not_active", mission_status=mission_status or "missing")

    state = mission.get("state_snapshot")
    if not isinstance(state, Mapping):
        return _hold("mission_state_receipt_missing")
    if not _advisory_contract_ok(state):
        return _hold("mission_authority_contract_invalid")
    if _has_prior_handoff(state):
        return _hold("prior_handoff_ambiguous")
    if mission_status == "running":
        return _hold("mission_running_without_handoff_receipt")

    mission_task_ids_raw = mission.get("task_ids")
    if not isinstance(mission_task_ids_raw, list):
        return _hold("mission_task_receipt_invalid")
    mission_task_ids = [str(value).strip() for value in mission_task_ids_raw]
    if (
        not mission_task_ids
        or any(not value for value in mission_task_ids)
        or len(set(mission_task_ids)) != len(mission_task_ids)
    ):
        return _hold("mission_task_receipt_invalid")

    plan_id = _text(mission.get("workspace_plan_id"))
    admission_key = _text(mission.get("workspace_admission_idempotency_key"))
    if not plan_id or not admission_key:
        return _hold("mission_admission_reference_missing")

    if not isinstance(admission, Mapping):
        return _hold("admission_receipt_missing")
    if (
        _text(admission.get("workspace_id")) != workspace
        or _text(admission.get("mission_id")) != mission_key
        or _text(admission.get("idempotency_key")) != admission_key
        or _text(admission.get("plan_id")) != plan_id
        or _text(admission.get("proposal_id")) != proposal_id
    ):
        return _hold("admission_receipt_identity_mismatch")
    if (
        _text(admission.get("request_fingerprint"), 64) != request_fingerprint
        or _text(source_job.get("request_fingerprint"), 64) != request_fingerprint
    ):
        return _hold("admission_receipt_fingerprint_mismatch")
    if admission.get("decision") != "auto_admit":
        return _hold("admission_not_auto_admitted")
    if admission.get("approval_mode") != "none":
        return _hold("admission_approval_required")

    provenance = admission.get("provenance")
    if not isinstance(provenance, Mapping):
        return _hold("admission_provenance_missing")
    if provenance.get("source") != "workspace_policy":
        return _hold("admission_not_workspace_policy")
    if provenance.get("action_type") != ACTION_TYPE:
        return _hold("admission_action_not_scheduled_content_research")
    admission_revision = admission.get("policy_revision")
    if (
        not _int(admission_revision)
        or admission_revision < 1
        or provenance.get("policy_revision") != admission_revision
    ):
        return _hold("admission_policy_revision_invalid")

    admission_task_ids_raw = admission.get("task_ids")
    if not isinstance(admission_task_ids_raw, list):
        return _hold("admission_task_receipt_invalid")
    admission_task_ids = [str(value).strip() for value in admission_task_ids_raw]
    if admission_task_ids != mission_task_ids:
        return _hold("admission_task_receipt_mismatch")

    if policy_invalid:
        return _hold("workspace_admission_policy_invalid")
    if not isinstance(policy_record, Mapping):
        return _hold("workspace_admission_policy_missing")
    try:
        policy = validate_workspace_admission_policy(policy_record.get("policy"))
    except MissionAdmissionPolicyError:
        return _hold("workspace_admission_policy_invalid")
    except Exception:
        return _hold("workspace_admission_policy_invalid")
    revision = policy_record.get("revision")
    if not _int(revision) or revision < 1:
        return _hold("workspace_admission_policy_revision_invalid")
    if revision != admission_revision:
        return _hold("admission_policy_revision_stale")
    if not policy["enabled"]:
        return _hold("workspace_admission_policy_disabled")
    if ACTION_TYPE not in policy["auto_admit_actions"]:
        return _hold("scheduled_content_research_not_pre_authorised")
    if policy["approval_modes"].get(ACTION_TYPE) != "none":
        return _hold("scheduled_content_research_approval_required")
    payload_revision = proposal.get("admission_policy_revision")
    if payload_revision is not None and payload_revision != revision:
        return _hold("admission_policy_revision_stale")

    if not isinstance(plan, Mapping):
        return _hold("workspace_mission_plan_missing")
    if (
        _text(plan.get("workspace_id")) != workspace
        or _text(plan.get("plan_id")) != plan_id
        or _text(plan.get("proposal_id")) != proposal_id
        or _text(plan.get("request_id")) != request_id
        or _text(plan.get("brand_id")) != _text(proposal.get("brand_id"))
        or plan.get("schema_version") != "kdo.director.workspace-mission-plan.v1"
    ):
        return _hold("workspace_mission_plan_identity_mismatch")
    plan_fingerprint = _text(plan.get("plan_fingerprint"), 64)
    plan_payload = plan.get("plan_payload")
    if (
        not _HEX64.fullmatch(plan_fingerprint)
        or not isinstance(plan_payload, Mapping)
        or _text(plan_payload.get("plan_fingerprint"), 64) != plan_fingerprint
        or plan_payload.get("external_actions_authorized") is not False
        or plan_payload.get("execution_started") is not False
        or plan_payload.get("agents_spawned") is not False
    ):
        return _hold("workspace_mission_plan_receipt_invalid")

    pre_admission_view = dict(proposal)
    pre_admission_view.update({
        "status": "review_required",
        "mission_admitted": False,
        "execution_started": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
        "authority": "none",
        "advisory_only": True,
    })
    try:
        current_decision = evaluate_scheduled_mission_admission(
            workspace_id=workspace,
            proposal=pre_admission_view,
            policy=policy,
            action_type=ACTION_TYPE,
        )
        if current_decision.get("decision") != "auto_admit":
            return _hold(
                "current_policy_does_not_authorise_dispatch",
                policy_reason=_text(current_decision.get("reason"), 120),
            )
        expected_plan = build_workspace_mission_plan(
            workspace_id=workspace,
            proposal=pre_admission_view,
            admission_decision=current_decision,
        )
    except MissionAdmissionPolicyError as exc:
        return _hold("proposal_contract_invalid", detail=_text(str(exc), 120))
    except Exception:
        return _hold("proposal_contract_invalid")

    if _text(expected_plan.get("mission_id")) != mission_key:
        return _hold("mission_id_not_bound_to_proposal")
    if _text(expected_plan.get("plan_fingerprint"), 64) != plan_fingerprint:
        return _hold("plan_fingerprint_not_bound_to_proposal")

    plan_tasks = expected_plan.get("tasks")
    if not isinstance(plan_tasks, list) or not 1 <= len(plan_tasks) <= MAX_TASKS:
        return _hold("plan_task_receipt_invalid")
    if len(plan_tasks) != len(mission_task_ids):
        return _hold("canonical_task_receipt_mismatch")
    expected_task_ids = [
        _canonical_task_id(workspace, mission_key, _text(item.get("task_id")))
        for item in plan_tasks
        if isinstance(item, Mapping)
    ]
    if len(expected_task_ids) != len(plan_tasks) or expected_task_ids != mission_task_ids:
        return _hold("canonical_task_receipt_mismatch")

    proposal_to_canonical: dict[str, str] = {}
    task_by_canonical: dict[str, Mapping[str, Any]] = {}
    for item, canonical_id in zip(plan_tasks, expected_task_ids):
        proposal_task_id = _text(item.get("task_id"))
        if not proposal_task_id or proposal_task_id in proposal_to_canonical:
            return _hold("plan_task_receipt_invalid")
        proposal_to_canonical[proposal_task_id] = canonical_id
        task_by_canonical[canonical_id] = item

    task_dependencies: dict[str, list[str]] = {}
    for canonical_id in expected_task_ids:
        plan_task = task_by_canonical[canonical_id]
        raw_dependencies = plan_task.get("depends_on") or []
        if not isinstance(raw_dependencies, list):
            return _hold("plan_dependency_receipt_invalid")
        mapped_dependencies = []
        for dependency in raw_dependencies:
            mapped = proposal_to_canonical.get(_text(dependency))
            if not mapped or mapped == canonical_id:
                return _hold("plan_dependency_receipt_invalid")
            mapped_dependencies.append(mapped)
        task_dependencies[canonical_id] = mapped_dependencies

    rows_by_id: dict[str, Mapping[str, Any]] = {}
    for row in task_rows:
        if not isinstance(row, Mapping):
            return _hold("task_hydration_receipt_invalid")
        row_id = _text(row.get("id"))
        if not row_id or row_id in rows_by_id:
            return _hold("task_hydration_receipt_invalid")
        rows_by_id[row_id] = row
    if set(rows_by_id) != set(expected_task_ids):
        return _hold("task_hydration_receipt_mismatch")

    for canonical_id in expected_task_ids:
        row = rows_by_id[canonical_id]
        plan_task = task_by_canonical[canonical_id]
        if (
            _text(row.get("workspace_id")) != workspace
            or row.get("scope_type") != "workspace"
        ):
            return _hold("task_hydration_scope_mismatch")
        if _text(row.get("status"), 32).lower() != "planned":
            return _hold(
                "task_hydration_not_planned",
                task_status=_text(row.get("status"), 32) or "missing",
            )
        payload = row.get("payload")
        if not isinstance(payload, Mapping):
            return _hold("task_hydration_payload_missing")
        engine_id = _text(plan_task.get("engine_id"), 100)
        capability = _text(plan_task.get("capability"), 120)
        if (
            _text(payload.get("id")) != canonical_id
            or _text(payload.get("workspace_id")) != workspace
            or _text(payload.get("mission_id")) != mission_key
            or _text(payload.get("brand_id")) != _text(proposal.get("brand_id"))
            or _text(payload.get("engine_id"), 100) != engine_id
            or _text(payload.get("capability"), 120) != capability
            or payload.get("estimated_tokens") != plan_task.get("estimated_tokens")
            or payload.get("allowed_specialists")
            != [{"engine_id": engine_id, "capability": capability}]
            or payload.get("depends_on") != task_dependencies[canonical_id]
        ):
            return _hold("task_hydration_payload_mismatch")
        if not _advisory_contract_ok(payload, require_execution_flags=True):
            return _hold("task_authority_contract_invalid")

    snapshot = _AdmissionSnapshot(mission, admission)
    authority = MissionExecutionAuthority(snapshot, require_legacy_admission=True)
    for canonical_id in expected_task_ids:
        try:
            decision = await authority.require_mission(
                mission_id=mission_key,
                workspace_id=workspace,
                task_id=canonical_id,
                mode="advisory",
            )
        except MissionAuthorityDenied as exc:
            return _hold(
                "mission_execution_authority_denied",
                authority_reason=_text(getattr(exc, "reason", ""), 120),
            )
        except Exception:
            return _hold("mission_execution_authority_unavailable")
        if decision.owner != MissionExecutionOwner.MISSION_RUNTIME_V2.value:
            return _hold("mission_execution_authority_owner_invalid")

    policy_pairs = {
        (_text(item.get("engine_id"), 100), _text(item.get("capability"), 120))
        for item in policy["allowed_specialists"]
    }
    for canonical_id in expected_task_ids:
        plan_task = task_by_canonical[canonical_id]
        pair = (
            _text(plan_task.get("engine_id"), 100),
            _text(plan_task.get("capability"), 120),
        )
        if pair not in policy_pairs:
            return _hold("task_capability_outside_policy_allowlist")
        if _is_forbidden_engine(pair[0]) or _is_forbidden_capability(pair[1]):
            return _hold("task_capability_outside_advisory_scope")

    limits = proposal.get("resource_limits")
    if not isinstance(limits, Mapping):
        return _hold("proposal_resource_limits_missing")
    bounded = {}
    for name, cap in (
        ("max_agents_per_mission", MAX_AGENTS_PER_MISSION),
        ("max_concurrent_agents", MAX_CONCURRENT_AGENTS),
        ("max_agents_per_task", MAX_AGENTS_PER_TASK),
        ("max_estimated_tokens", MAX_ESTIMATED_TOKENS),
        ("max_tasks", MAX_TASKS),
    ):
        value = limits.get(name)
        if not _int(value) or not 1 <= value <= cap:
            return _hold("proposal_resource_limit_invalid", limit=name)
        bounded[name] = value
    if len(plan_tasks) > bounded["max_tasks"]:
        return _hold("proposal_task_count_outside_resource_limit")
    estimated_total = sum(
        int(item.get("estimated_tokens") or 0)
        for item in plan_tasks
        if isinstance(item, Mapping)
    )
    if estimated_total > bounded["max_estimated_tokens"]:
        return _hold("proposal_budget_exceeds_resource_limit")
    mission_budget = state.get("budget")
    if not isinstance(mission_budget, Mapping):
        return _hold("mission_budget_receipt_missing")
    mission_max_tokens = mission_budget.get("max_tokens")
    if (
        not _int(mission_max_tokens)
        or mission_max_tokens < 1
        or estimated_total > mission_max_tokens
    ):
        return _hold("mission_budget_receipt_invalid")

    preview = proposal.get("swarm_preview")
    if not isinstance(preview, Mapping):
        return _hold("specialist_roster_missing")
    candidates = preview.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        return _hold("specialist_roster_missing")
    if len(candidates) > bounded["max_agents_per_mission"]:
        return _hold("specialist_roster_exceeds_agent_limit")
    parallel = preview.get("max_parallel_agents")
    if parallel is not None and (
        not _int(parallel)
        or parallel < 1
        or parallel > bounded["max_concurrent_agents"]
    ):
        return _hold("specialist_roster_concurrency_invalid")

    candidate_assignments = []
    seen_agents: set[str] = set()
    per_task_counts = {canonical_id: 0 for canonical_id in expected_task_ids}
    for item in candidates:
        if not isinstance(item, Mapping):
            return _hold("specialist_roster_invalid")
        agent_id = _text(item.get("agent_id"))
        proposal_task_id = _text(item.get("task_id"))
        canonical_id = proposal_to_canonical.get(proposal_task_id)
        engine_id = _text(item.get("engine_id"), 100)
        capability = _text(item.get("capability"), 120)
        role = _text(item.get("role"), 120)
        priority = item.get("priority")
        estimated_tokens = item.get("estimated_tokens")
        if (
            not canonical_id
            or not agent_id
            or not role
            or not _int(priority)
            or not _int(estimated_tokens)
            or not 1 <= estimated_tokens <= 3000
        ):
            return _hold("specialist_roster_invalid")
        plan_task = task_by_canonical[canonical_id]
        if (
            engine_id != _text(plan_task.get("engine_id"), 100)
            or capability != _text(plan_task.get("capability"), 120)
        ):
            return _hold("specialist_roster_task_pair_mismatch")
        if (engine_id, capability) not in policy_pairs:
            return _hold("specialist_roster_outside_policy_allowlist")
        if _is_forbidden_engine(engine_id) or _is_forbidden_capability(capability):
            return _hold("specialist_roster_outside_advisory_scope")
        if agent_id in seen_agents:
            return _hold("specialist_roster_agent_duplicated")
        seen_agents.add(agent_id)
        per_task_counts[canonical_id] += 1
        if per_task_counts[canonical_id] > bounded["max_agents_per_task"]:
            return _hold("specialist_roster_task_agent_limit_exceeded")
        candidate_assignments.append({
            "agent_id": agent_id,
            "task_id": canonical_id,
            "engine_id": engine_id,
            "capability": capability,
            "role": role,
            "priority": int(priority),
            "estimated_tokens": int(estimated_tokens),
        })
    if any(count == 0 for count in per_task_counts.values()):
        return _hold("specialist_roster_task_uncovered")
    if sum(item["estimated_tokens"] for item in candidate_assignments) > bounded["max_estimated_tokens"]:
        return _hold("specialist_roster_budget_exceeded")
    preview_tokens = preview.get("estimated_tokens")
    if preview_tokens is not None and (
        not _int(preview_tokens)
        or preview_tokens < 0
        or preview_tokens > bounded["max_estimated_tokens"]
    ):
        return _hold("specialist_roster_budget_invalid")

    complexity_score = preview.get("complexity_score")
    if complexity_score is not None and (
        isinstance(complexity_score, bool)
        or not isinstance(complexity_score, (int, float))
        or not 0 <= float(complexity_score) <= 1
    ):
        return _hold("specialist_roster_complexity_invalid")

    return {
        "decision": "allow",
        "reason": "scheduled_advisory_dispatch_authorised",
        "policy_revision": revision,
        "dispatch": {
            "mission_id": mission_key,
            "task_ids": list(expected_task_ids),
            "correlation_id": correlation,
            "request_id": request_id,
            "task_dependencies": task_dependencies,
            "candidate_assignments": candidate_assignments,
            "complexity_score": (
                float(complexity_score) if complexity_score is not None else None
            ),
        },
    }


__all__ = [
    "ACTION_TYPE",
    "ACTIVE_MISSION_STATUSES",
    "MAX_AGENTS_PER_MISSION",
    "MAX_CONCURRENT_AGENTS",
    "MAX_AGENTS_PER_TASK",
    "MAX_ESTIMATED_TOKENS",
    "MAX_TASKS",
    "PROPOSAL_SCHEMA",
    "TERMINAL_MISSION_STATUSES",
    "evaluate_scheduled_dispatch_authority",
]
