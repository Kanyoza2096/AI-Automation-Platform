"""Policy evaluation and tenant-scoped mission-plan conversion.

This module is deliberately pure: it evaluates an explicit workspace policy and
normalizes a stored scheduled proposal into a canonical mission-plan envelope.
It never writes to the database, grants execution authority, spawns agents, or
authorizes external actions. Persistence and execution remain separate gates.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from typing import Any, Mapping

SCHEMA_VERSION = "kdo.director.workspace-mission-plan.v1"
_POLICY_VERSION = "kdo.director.mission-admission-policy.v1"
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_ALLOWED_APPROVAL_MODES = {"none", "single", "dual"}
_MAX_TASKS = 6
_MAX_TOKENS = 12000


class MissionAdmissionPolicyError(ValueError):
    """A malformed policy, proposal, or mission-plan contract."""


def _text(value: Any, field: str, limit: int = 128) -> str:
    if not isinstance(value, str):
        raise MissionAdmissionPolicyError(f"{field}_invalid")
    value = value.strip()
    if not value or len(value) > limit:
        raise MissionAdmissionPolicyError(f"{field}_invalid")
    return value


def _fingerprint(value: Any) -> str:
    raw = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        allow_nan=False, default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def validate_workspace_admission_policy(policy: Mapping[str, Any]) -> dict[str, Any]:
    """Validate an explicit tenant policy; missing policy never means auto-admit."""
    if not isinstance(policy, Mapping) or policy.get("schema_version") != _POLICY_VERSION:
        raise MissionAdmissionPolicyError("mission_admission_policy_schema_invalid")
    if set(policy) != {
        "schema_version", "enabled", "auto_admit_actions", "approval_modes",
        "max_estimated_tokens", "max_tasks", "allowed_specialists",
    }:
        raise MissionAdmissionPolicyError("mission_admission_policy_fields_invalid")
    if not isinstance(policy.get("enabled"), bool):
        raise MissionAdmissionPolicyError("mission_admission_policy_enabled_invalid")
    actions = policy.get("auto_admit_actions")
    if not isinstance(actions, list) or len(actions) > 32:
        raise MissionAdmissionPolicyError("mission_admission_policy_actions_invalid")
    normalized_actions = sorted({_text(item, "auto_admit_action", 64) for item in actions})
    modes = policy.get("approval_modes")
    if not isinstance(modes, dict) or len(modes) > 32:
        raise MissionAdmissionPolicyError("mission_admission_policy_modes_invalid")
    normalized_modes: dict[str, str] = {}
    for action, mode in modes.items():
        action_name = _text(action, "approval_action", 64)
        if mode not in _ALLOWED_APPROVAL_MODES:
            raise MissionAdmissionPolicyError("mission_admission_policy_approval_mode_invalid")
        if mode == "none" and action_name not in normalized_actions:
            raise MissionAdmissionPolicyError("mission_admission_policy_auto_action_mode_mismatch")
        if mode == "none" and action_name in {
            "content_publish", "external_communication", "financial_commitment",
            "destructive_change", "privilege_change",
        }:
            raise MissionAdmissionPolicyError("mission_admission_policy_external_action_cannot_auto_admit")
        normalized_modes[action_name] = mode
    budget = policy.get("max_estimated_tokens")
    task_limit = policy.get("max_tasks")
    if isinstance(budget, bool) or not isinstance(budget, int) or not 100 <= budget <= _MAX_TOKENS:
        raise MissionAdmissionPolicyError("mission_admission_policy_budget_invalid")
    if isinstance(task_limit, bool) or not isinstance(task_limit, int) or not 1 <= task_limit <= _MAX_TASKS:
        raise MissionAdmissionPolicyError("mission_admission_policy_task_limit_invalid")
    specialists = policy.get("allowed_specialists")
    if not isinstance(specialists, list) or len(specialists) > 64:
        raise MissionAdmissionPolicyError("mission_admission_policy_specialists_invalid")
    normalized_specialists = []
    seen = set()
    for item in specialists:
        if not isinstance(item, Mapping) or set(item) != {"engine_id", "capability"}:
            raise MissionAdmissionPolicyError("mission_admission_policy_specialist_invalid")
        pair = (
            _text(item.get("engine_id"), "specialist_engine", 100),
            _text(item.get("capability"), "specialist_capability", 120),
        )
        if pair in seen:
            raise MissionAdmissionPolicyError("mission_admission_policy_specialist_duplicate")
        seen.add(pair)
        normalized_specialists.append({"engine_id": pair[0], "capability": pair[1]})
    return {
        "schema_version": _POLICY_VERSION,
        "enabled": policy["enabled"],
        "auto_admit_actions": normalized_actions,
        "approval_modes": normalized_modes,
        "max_estimated_tokens": budget,
        "max_tasks": task_limit,
        "allowed_specialists": normalized_specialists,
    }


def evaluate_scheduled_mission_admission(
    *,
    workspace_id: str,
    proposal: Mapping[str, Any],
    policy: Mapping[str, Any] | None,
    action_type: str = "scheduled_content_research",
) -> dict[str, Any]:
    """Return a fail-closed admission decision; this does not admit or execute."""
    workspace = _text(workspace_id, "workspace_id")
    if not isinstance(proposal, Mapping):
        raise MissionAdmissionPolicyError("scheduled_proposal_invalid")
    if proposal.get("workspace_id") != workspace:
        raise MissionAdmissionPolicyError("scheduled_proposal_workspace_mismatch")
    if proposal.get("schema_version") != "kdo.director.scheduled-content-mission-proposal.v1":
        raise MissionAdmissionPolicyError("scheduled_proposal_schema_invalid")
    if proposal.get("status") != "review_required":
        raise MissionAdmissionPolicyError("scheduled_proposal_not_admissible")
    if proposal.get("advisory_only") is not True or proposal.get("authority") != "none":
        raise MissionAdmissionPolicyError("scheduled_proposal_authority_contract_invalid")
    if proposal.get("mission_admitted") is not False or proposal.get("execution_started") is not False:
        raise MissionAdmissionPolicyError("scheduled_proposal_execution_state_invalid")
    if proposal.get("agents_spawned") is not False or proposal.get("external_actions_authorized") is not False:
        raise MissionAdmissionPolicyError("scheduled_proposal_side_effect_contract_invalid")

    if policy is None:
        return {
            "decision": "blocked",
            "reason": "workspace_admission_policy_missing",
            "approval_mode": "single",
            "automatic_admission": False,
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }
    normalized = validate_workspace_admission_policy(policy)
    if not normalized["enabled"]:
        return {
            "decision": "blocked",
            "reason": "workspace_admission_policy_disabled",
            "approval_mode": "single",
            "automatic_admission": False,
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }

    tasks = proposal.get("tasks")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= normalized["max_tasks"]:
        return {
            "decision": "blocked",
            "reason": "proposal_task_count_outside_policy",
            "approval_mode": "single",
            "automatic_admission": False,
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }
    allowed = {
        (item["engine_id"], item["capability"])
        for item in normalized["allowed_specialists"]
    }
    estimate = 0
    for task in tasks:
        if not isinstance(task, Mapping):
            raise MissionAdmissionPolicyError("scheduled_proposal_task_invalid")
        engine = _text(task.get("engine_id"), "task_engine", 100)
        capability = _text(task.get("capability"), "task_capability", 120)
        pairs = task.get("allowed_specialists")
        if (engine, capability) not in allowed:
            return {
                "decision": "blocked",
                "reason": "task_specialist_not_pre_authorised",
                "approval_mode": "single",
                "automatic_admission": False,
                "execution_authority_granted": False,
                "external_action_authority_granted": False,
            }
        if pairs != [{"engine_id": engine, "capability": capability}]:
            raise MissionAdmissionPolicyError("scheduled_proposal_task_specialist_contract_invalid")
        tokens = task.get("estimated_tokens")
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise MissionAdmissionPolicyError("scheduled_proposal_task_budget_invalid")
        estimate += tokens
    if estimate > normalized["max_estimated_tokens"]:
        return {
            "decision": "blocked",
            "reason": "proposal_budget_exceeds_workspace_policy",
            "approval_mode": "single",
            "automatic_admission": False,
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }

    # Publishing is never covered by mission admission. It remains a separate
    # Action Kernel / Guardian decision even when drafting is pre-authorised.
    if action_type in {"content_publish", "external_communication", "financial_commitment", "destructive_change", "privilege_change"}:
        mode = normalized["approval_modes"].get(action_type, "dual")
        return {
            "decision": "approval_required",
            "reason": "action_requires_separate_governed_authorisation",
            "approval_mode": mode,
            "automatic_admission": False,
            "execution_authority_granted": False,
            "external_action_authority_granted": False,
        }

    mode = normalized["approval_modes"].get(action_type, "single")
    if action_type in normalized["auto_admit_actions"] and mode == "none":
        decision, reason, automatic = "auto_admit", "explicit_workspace_policy_pre_authorises_action", True
    else:
        decision, reason, automatic = "approval_required", "workspace_policy_requires_human_approval", False
    return {
        "decision": decision,
        "reason": reason,
        "approval_mode": mode,
        "automatic_admission": automatic,
        "action_type": action_type,
        "estimated_tokens": estimate,
        "execution_authority_granted": False,
        "external_action_authority_granted": False,
    }


def build_workspace_mission_plan(
    *,
    workspace_id: str,
    proposal: Mapping[str, Any],
    admission_decision: Mapping[str, Any],
) -> dict[str, Any]:
    """Convert proposal data into a deterministic tenant plan envelope, not a DB write."""
    workspace = _text(workspace_id, "workspace_id")
    if proposal.get("workspace_id") != workspace:
        raise MissionAdmissionPolicyError("scheduled_proposal_workspace_mismatch")
    if admission_decision.get("decision") != "auto_admit" or admission_decision.get("automatic_admission") is not True:
        raise MissionAdmissionPolicyError("scheduled_proposal_not_auto_admitted")
    if admission_decision.get("execution_authority_granted") is not False:
        raise MissionAdmissionPolicyError("admission_decision_authority_contract_invalid")
    proposal_id = _text(proposal.get("proposal_id"), "proposal_id")
    request_id = _text(proposal.get("request_id"), "request_id")
    brand_id = _text(proposal.get("brand_id"), "brand_id")
    source_job = proposal.get("source_job")
    if proposal.get("trigger_source") == "scheduled":
        required_source_fields = {
            "source_type", "workspace_id", "brand_id", "automation_job_id",
            "scheduler_job_id", "automation_job_idempotency_key", "idempotency_key",
            "request_id", "correlation_id", "request_fingerprint",
        }
        if not isinstance(source_job, Mapping) or set(source_job) != required_source_fields:
            raise MissionAdmissionPolicyError("scheduled_source_job_correlation_invalid")
        for field in required_source_fields:
            _text(source_job.get(field), f"source_job_{field}", 190)
        if (
            source_job.get("source_type") != "scheduled_automation_job"
            or source_job.get("workspace_id") != workspace
            or source_job.get("brand_id") != brand_id
            or source_job.get("request_id") != request_id
            or source_job.get("correlation_id") != proposal.get("correlation_id")
            or source_job.get("request_fingerprint") != proposal.get("request_fingerprint")
            or source_job.get("idempotency_key") != (
                "scheduled-content:" + str(source_job.get("automation_job_idempotency_key") or "")
            )
            or not re.fullmatch(r"[0-9a-f]{64}", str(source_job.get("request_fingerprint") or ""))
        ):
            raise MissionAdmissionPolicyError("scheduled_source_job_correlation_mismatch")
    elif source_job is not None:
        raise MissionAdmissionPolicyError("manual_proposal_cannot_bind_scheduled_job")

    scheduled_post_source = proposal.get("source_record")
    if scheduled_post_source is not None:
        if trigger_source := str(proposal.get("trigger_source") or "").strip().lower():
            if trigger_source != "scheduled" or not isinstance(source_job, Mapping):
                raise MissionAdmissionPolicyError("scheduled_post_source_requires_scheduled_job")
        if (
            not isinstance(scheduled_post_source, Mapping)
            or set(scheduled_post_source) != {"type", "id", "caption", "scheduled_for"}
            or scheduled_post_source.get("type") != "scheduled_post"
        ):
            raise MissionAdmissionPolicyError("scheduled_post_source_record_invalid")
        source_id = _text(scheduled_post_source.get("id"), "scheduled_post_source_id")
        caption = scheduled_post_source.get("caption")
        timestamp = scheduled_post_source.get("scheduled_for")
        if not isinstance(caption, str) or not caption.strip() or len(caption) > 5000:
            raise MissionAdmissionPolicyError("scheduled_post_source_caption_invalid")
        if not isinstance(timestamp, str) or not timestamp or len(timestamp) > 64:
            raise MissionAdmissionPolicyError("scheduled_post_source_timestamp_invalid")
        try:
            parsed_timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except (TypeError, ValueError) as exc:
            raise MissionAdmissionPolicyError("scheduled_post_source_timestamp_invalid") from exc
        if (
            parsed_timestamp.tzinfo is None
            or parsed_timestamp.astimezone(timezone.utc).isoformat() != timestamp
        ):
            raise MissionAdmissionPolicyError("scheduled_post_source_timestamp_not_canonical")
        scheduled_post_source = {
            "type": "scheduled_post",
            "id": source_id,
            "caption": caption,
            "scheduled_for": timestamp,
        }

    trigger_source = str(proposal.get("trigger_source") or ("scheduled" if isinstance(source_job, Mapping) else "legacy")).strip().lower()
    manual_trigger_receipt = None
    scheduled_slot = None
    if trigger_source == "scheduled":
        raw_slot = proposal.get("scheduled_slot")
        if not isinstance(raw_slot, Mapping) or set(raw_slot) != {"date", "hour", "timezone"}:
            raise MissionAdmissionPolicyError("scheduled_trigger_slot_invalid")
        try:
            date.fromisoformat(str(raw_slot.get("date")))
        except (TypeError, ValueError) as exc:
            raise MissionAdmissionPolicyError("scheduled_trigger_slot_invalid") from exc
        hour = raw_slot.get("hour")
        zone = raw_slot.get("timezone")
        if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23 or not isinstance(zone, str) or not zone.strip() or len(zone) > 100:
            raise MissionAdmissionPolicyError("scheduled_trigger_slot_invalid")
        scheduled_slot = {"date": str(raw_slot["date"]), "hour": hour, "timezone": zone.strip()}
    if trigger_source == "manual":
        manual_fields = {
            "source_type": "authenticated_manual_request",
            "workspace_id": workspace,
            "brand_id": brand_id,
            "request_id": request_id,
            "idempotency_key": _text(proposal.get("idempotency_key"), "manual_idempotency_key", 190),
            "correlation_id": _text(proposal.get("correlation_id"), "manual_correlation_id", 128),
            "request_fingerprint": _text(proposal.get("request_fingerprint"), "manual_request_fingerprint", 64),
            "platform": _text(proposal.get("platform"), "manual_platform", 40).lower(),
        }
        if (not re.fullmatch(r"[0-9a-f]{64}", manual_fields["request_fingerprint"])
            or manual_fields["idempotency_key"] != "manual-content:" + request_id):
            raise MissionAdmissionPolicyError("manual_trigger_receipt_invalid")
        manual_trigger_receipt = manual_fields
    elif trigger_source not in {"scheduled", "legacy"}:
        raise MissionAdmissionPolicyError("mission_trigger_source_invalid")
    tasks = proposal.get("tasks")
    if not isinstance(tasks, list) or not 1 <= len(tasks) <= _MAX_TASKS:
        raise MissionAdmissionPolicyError("scheduled_proposal_tasks_invalid")
    task_ids = []
    normalized_tasks = []
    for task in tasks:
        if not isinstance(task, Mapping):
            raise MissionAdmissionPolicyError("scheduled_proposal_task_invalid")
        task_id = _text(task.get("task_id"), "task_id")
        if task_id in task_ids:
            raise MissionAdmissionPolicyError("scheduled_proposal_task_id_duplicate")
        task_ids.append(task_id)
        raw_preview = task.get("inputs_preview") or {}
        if not isinstance(raw_preview, Mapping):
            raise MissionAdmissionPolicyError("scheduled_proposal_task_inputs_preview_invalid")
        preview_limits = {
            "topic": 300,
            "brief": 3000,
            "brand_name": 200,
            "brand_slug": 120,
            "audience": 800,
            "voice": 500,
            "platform": 40,
            "source_material": 6000,
        }
        normalized_preview = {}
        for key, limit in preview_limits.items():
            value = raw_preview.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or len(value.strip()) > limit:
                raise MissionAdmissionPolicyError("scheduled_proposal_task_inputs_preview_invalid")
            normalized_preview[key] = value.strip()
        normalized_tasks.append({
            "task_id": task_id,
            "title": _text(task.get("title"), "task_title", 160),
            "description": _text(task.get("description"), "task_description", 1200),
            "engine_id": _text(task.get("engine_id"), "task_engine", 100),
            "capability": _text(task.get("capability"), "task_capability", 120),
            "depends_on": list(task.get("depends_on") or []),
            "acceptance_criteria": list(task.get("acceptance_criteria") or []),
            "estimated_tokens": int(task["estimated_tokens"]),
            "allowed_specialists": list(task["allowed_specialists"]),
            "inputs_preview": normalized_preview,
            "workspace_id": workspace,
            "brand_id": brand_id,
        })
    known = set(task_ids)
    graph: dict[str, set[str]] = {}
    for task in normalized_tasks:
        deps = task["depends_on"]
        if (
            not isinstance(deps, list)
            or len(deps) != len(set(deps))
            or any(dep not in known or dep == task["task_id"] for dep in deps)
        ):
            raise MissionAdmissionPolicyError("scheduled_proposal_dependency_invalid")
        graph[task["task_id"]] = set(deps)
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(task_id: str) -> None:
        if task_id in visiting:
            raise MissionAdmissionPolicyError("scheduled_proposal_dependency_cycle")
        if task_id in visited:
            return
        visiting.add(task_id)
        for dependency_id in graph[task_id]:
            visit(dependency_id)
        visiting.remove(task_id)
        visited.add(task_id)

    for task_id in graph:
        visit(task_id)

    mission_id = "mission_" + hashlib.sha256(
        f"{workspace}|scheduled-proposal|{proposal_id}".encode("utf-8")
    ).hexdigest()[:20]
    plan = {
        "schema_version": SCHEMA_VERSION,
        "workspace_id": workspace,
        "mission_id": mission_id,
        "proposal_id": proposal_id,
        "request_id": request_id,
        "brand_id": brand_id,
        "platform": _text(proposal.get("platform"), "mission_platform", 40).lower() if proposal.get("platform") else None,
        "trigger_source": trigger_source,
        **({"correlation_id": str(proposal.get("correlation_id"))} if proposal.get("correlation_id") else {}),
        **({"request_fingerprint": str(proposal.get("request_fingerprint"))} if proposal.get("request_fingerprint") else {}),
        **({"manual_trigger_receipt": manual_trigger_receipt} if manual_trigger_receipt else {}),
        **({"scheduled_slot": scheduled_slot} if scheduled_slot else {}),
        **({"source_job": dict(source_job)} if isinstance(source_job, Mapping) else {}),
        **({"source_record": scheduled_post_source} if isinstance(scheduled_post_source, Mapping) else {}),
        "objective": _text((proposal.get("plan_summary") or {}).get("summary") or proposal.get("summary"), "plan_summary", 2000),
        "tasks": normalized_tasks,
        "admission_decision": dict(admission_decision),
        "status": "admitted_pending_runtime_authority",
        "execution_started": False,
        "agents_spawned": False,
        "external_actions_authorized": False,
    }
    plan["plan_fingerprint"] = _fingerprint(plan)
    return plan


def manual_publication_intent_requested(payload: Mapping[str, Any]) -> bool:
    """Require an explicit, durable intent before a manual content request can publish."""
    return isinstance(payload, Mapping) and payload.get("publication_intent") is True


def workspace_mission_plan_fingerprint(plan: Mapping[str, Any]) -> str:
    """Fingerprint the immutable plan envelope, excluding database-derived task IDs.

    The admission RPC appends canonical_task_ids after the Python plan
    fingerprint is created. The handoff validator checks those IDs separately
    against the canonical mission/task rows.
    """
    if not isinstance(plan, Mapping):
        raise MissionAdmissionPolicyError("workspace_mission_plan_invalid")
    fingerprint_payload = dict(plan)
    fingerprint_payload.pop("plan_fingerprint", None)
    fingerprint_payload.pop("canonical_task_ids", None)
    return _fingerprint(fingerprint_payload)


__all__ = [
    "MissionAdmissionPolicyError",
    "SCHEMA_VERSION",
    "build_workspace_mission_plan",
    "manual_publication_intent_requested",
    "workspace_mission_plan_fingerprint",
    "evaluate_scheduled_mission_admission",
    "validate_workspace_admission_policy",
]
