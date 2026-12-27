"""Deterministic Director mission state transitions.

LLMs may propose work and contribute evidence; this module owns bounded,
validated state transitions. It contains no model calls or execution tools.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .review_policy import normalize_review_policy, normalize_review_result
from ..evidence_verification import (
    VERIFICATION_PROVENANCE_INDEPENDENT,
    VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY,
    VerificationAuthority,
    VerificationContractError,
    VerificationRecord,
    verification_allows_completion,
)
from .publication_receipt_journal import (
    PublicationReceiptTransitionError,
    guard_publication_receipt_transition,
)
from .publication_receipts import (
    PUBLICATION_RECEIPT_EVENT,
    merge_publication_receipts,
    validate_publication_receipt,
)
from .store import MissionEventWrite, MissionRuntimeStore


def _is_finite_non_negative_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value)) and value >= 0
    except (OverflowError, TypeError, ValueError):
        return False


TERMINAL_STATUSES = {"completed", "partial", "failed", "cancelled"}
MISSION_STATUSES = {
    "admitted", "queued", "running", "awaiting_review", "paused",
    "completed", "partial", "failed", "cancelled", "needs_reconciliation",
}
MISSION_PHASES = {
    "admission", "decomposition", "delegation", "collaboration", "synthesis",
    "review", "execution", "verification", "recovery", "completed",
}


class MissionTransitionRejected(ValueError):
    pass


class MissionRuntimeConflict(RuntimeError):
    pass


@dataclass(frozen=True)
class MissionRuntimeSnapshot:
    mission_id: str
    scope_type: str
    workspace_id: str | None
    version: int
    status: str
    phase: str
    plan_id: str | None = None
    task_ids: Sequence[str] = field(default_factory=tuple)
    state_snapshot: Mapping[str, Any] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "MissionRuntimeSnapshot":
        return cls(
            mission_id=str(row["mission_id"]),
            scope_type=str(row["scope_type"]),
            workspace_id=row.get("workspace_id"),
            version=int(row.get("version") or 0),
            status=str(row["status"]),
            phase=str(row["phase"]),
            plan_id=str(row["plan_id"]) if row.get("plan_id") else None,
            task_ids=tuple(str(value) for value in (row.get("task_ids") or [])),
            state_snapshot=copy.deepcopy(row.get("state_snapshot") or {}),
        )


@dataclass(frozen=True)
class MissionEventCommand:
    event_type: str
    idempotency_key: str
    actor_type: str
    actor_id: str
    correlation_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    recipient_type: str | None = None
    recipient_id: str | None = None
    task_id: str | None = None
    message_id: str | None = None
    thread_id: str | None = None
    round_number: int = 0
    evidence_refs: Sequence[Mapping[str, Any]] = field(default_factory=tuple)
    task_sync: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class MissionTransition:
    event: MissionEventWrite
    next_snapshot: MissionRuntimeSnapshot


class MissionStateMachine:
    """Pure transition validator and durable event command builder."""

    def __init__(
        self,
        *,
        max_reasoning_rounds: int = 3,
        verification_authority: VerificationAuthority | None = None,
    ) -> None:
        if not 1 <= int(max_reasoning_rounds) <= 10:
            raise ValueError("max_reasoning_rounds_out_of_range")
        self.max_reasoning_rounds = int(max_reasoning_rounds)
        self.verification_authority = verification_authority

    @staticmethod
    def initial_state(task_ids: Sequence[str], *, max_tokens: int | None = None,
                      max_provider_calls: int | None = None,
                      max_cost_usd: float | None = None,
                      max_reasoning_rounds: int = 3) -> dict[str, Any]:
        if not 1 <= int(max_reasoning_rounds) <= 10:
            raise ValueError("max_reasoning_rounds_out_of_range")
        if max_cost_usd is not None and not _is_finite_non_negative_number(max_cost_usd):
            raise ValueError("max_cost_usd_must_be_finite_non_negative_number")
        return {
            "task_ids": list(task_ids),
            "task_status": {str(task_id): "approval_required" for task_id in task_ids},
            "task_assignments": {},
            "engine_progress": {},
            "task_results": {},
            "task_reconciliations": {},
            "task_reviews": {},
            "task_revisions": {},
            "task_revision_rounds": {},
            "evidence_refs": [],
            "unresolved_disagreements": [],
            "pending_handoffs": {},
            "pending_questions": {},
            "reconciled_questions": [],
            "agents": {},
            "active_reasoning_round": 0,
            "budget": {
                "max_rounds": int(max_reasoning_rounds),
                "rounds_used": 0,
                "tokens_used": 0,
                "provider_calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "cached_tokens": 0,
                "reasoning_tokens": 0,
                "max_tokens": max_tokens,
                "max_provider_calls": max_provider_calls,
                "cost_usd": 0.0,
                "max_cost_usd": max_cost_usd,
                "exhausted": False,
            },
        }

    @staticmethod
    def _require_text(payload: Mapping[str, Any], key: str) -> str:
        value = str(payload.get(key) or "").strip()
        if not value:
            raise MissionTransitionRejected(f"{key}_required")
        return value

    @staticmethod
    def _require_active(status: str) -> None:
        if status not in {"admitted", "queued", "running"}:
            raise MissionTransitionRejected("mission_not_accepting_work")

    @staticmethod
    def _optional_token_breakdown(
        payload: Mapping[str, Any], usage_tokens: int
    ) -> dict[str, int] | None:
        keys = ("input_tokens", "output_tokens", "cached_tokens", "reasoning_tokens")
        if not any(key in payload for key in keys):
            return None
        if not {"input_tokens", "output_tokens"}.issubset(payload):
            raise MissionTransitionRejected("provider_token_breakdown_incomplete")
        values: dict[str, int] = {}
        for key in keys:
            value = payload.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise MissionTransitionRejected("provider_token_breakdown_invalid")
            values[key] = value
        if values["input_tokens"] + values["output_tokens"] != usage_tokens:
            raise MissionTransitionRejected("provider_token_breakdown_mismatch")
        if values["cached_tokens"] > values["input_tokens"]:
            raise MissionTransitionRejected("provider_cached_tokens_exceed_input")
        if values["reasoning_tokens"] > values["output_tokens"]:
            raise MissionTransitionRejected("provider_reasoning_tokens_exceed_output")
        return values

    @staticmethod
    def _record_evidence_ref(
        state: dict[str, Any],
        *,
        ref: str,
        source_engine: str,
        task_id: str | None,
        context: str,
        source_actor_id: str | None = None,
        source_actor_type: str | None = None,
        asserted_source_engine: str | None = None,
    ) -> None:
        ref = str(ref or "").strip()
        if not ref:
            return
        known = {
            (str(item.get("ref")), item.get("task_id"))
            for item in state["evidence_refs"]
            if isinstance(item, Mapping)
        }
        if (ref, task_id) in known or len(state["evidence_refs"]) >= 50:
            return
        item = {
            "ref": ref[:100],
            "source_engine": str(source_engine or "")[:128],
            "task_id": task_id,
            "context": context,
        }
        if source_actor_id:
            item["source_actor_id"] = str(source_actor_id)[:128]
        if source_actor_type:
            item["source_actor_type"] = str(source_actor_type)[:32]
        if asserted_source_engine:
            item["asserted_source_engine"] = str(asserted_source_engine)[:128]
        state["evidence_refs"].append(item)

    @staticmethod
    def _collaboration_engine_ids(
        state: Mapping[str, Any], task_id: str | None
    ) -> set[str]:
        """Return engines known to have participated in this mission/task."""
        engines: set[str] = set()

        def in_scope(record_task_id: Any) -> bool:
            return task_id is None or record_task_id == task_id

        assignments = state.get("task_assignments")
        if isinstance(assignments, Mapping):
            for assigned_task_id, assignment in assignments.items():
                if in_scope(assigned_task_id) and isinstance(assignment, Mapping):
                    engine_id = str(assignment.get("engine_id") or "").strip()
                    if engine_id:
                        engines.add(engine_id)

        for collection_name in ("pending_questions", "reconciled_questions"):
            collection = state.get(collection_name)
            if isinstance(collection, Mapping):
                values = collection.values()
            elif isinstance(collection, (list, tuple)):
                values = collection
            else:
                values = ()
            for item in values:
                if not isinstance(item, Mapping) or not in_scope(item.get("task_id")):
                    continue
                for key in ("from_engine", "to_engine"):
                    engine_id = str(item.get(key) or "").strip()
                    if engine_id:
                        engines.add(engine_id)

        agents = state.get("agents")
        if isinstance(agents, Mapping):
            for agent in agents.values():
                if not isinstance(agent, Mapping) or not in_scope(agent.get("task_id")):
                    continue
                engine_id = str(agent.get("engine_id") or "").strip()
                if engine_id:
                    engines.add(engine_id)

        results = state.get("task_results")
        if isinstance(results, Mapping):
            for result_task_id, result in results.items():
                if not in_scope(result_task_id) or not isinstance(result, Mapping):
                    continue
                engine_id = str(result.get("engine_id") or "").strip()
                if engine_id:
                    engines.add(engine_id)
                for contribution in result.get("agent_contributions") or []:
                    if not isinstance(contribution, Mapping):
                        continue
                    engine_id = str(contribution.get("engine_id") or "").strip()
                    if engine_id:
                        engines.add(engine_id)
        return engines

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        if isinstance(value, bool):
            return default
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _review_records(state: Mapping[str, Any], task_id: str) -> list[dict[str, Any]]:
        records = state.get("task_reviews")
        if not isinstance(records, Mapping):
            return []
        values = records.get(task_id)
        if not isinstance(values, (list, tuple)):
            return []
        return [dict(item) for item in values if isinstance(item, Mapping)]

    @classmethod
    def _latest_review_record(
        cls, state: Mapping[str, Any], task_id: str
    ) -> dict[str, Any] | None:
        records = cls._review_records(state, task_id)
        return records[-1] if records else None

    @staticmethod
    def _open_challenges_for_task(
        state: Mapping[str, Any], task_id: str
    ) -> list[Mapping[str, Any]]:
        challenges = state.get("collaboration_challenges")
        if not isinstance(challenges, (list, tuple)):
            return []
        return [
            item for item in challenges
            if isinstance(item, Mapping)
            and item.get("task_id") == task_id
            and (str(item.get("status") or "open") == "open")
        ]

    @classmethod
    def _review_verification_error(
        cls,
        state: Mapping[str, Any],
        task_id: str,
        assignment: Mapping[str, Any],
    ) -> str | None:
        """Return a fail-closed reason when the review gate is not satisfied."""
        latest = cls._latest_review_record(state, task_id)
        if latest is None:
            return None
        policy = latest.get("policy") if isinstance(latest.get("policy"), Mapping) else {}
        if not policy.get("require_independent_reviewer"):
            return None
        if latest.get("status") != "passed":
            return "task_independent_review_not_passed"
        reviewer_engine = str(latest.get("reviewer_engine") or "").strip()
        executor_engine = str(assignment.get("engine_id") or "").strip()
        if not reviewer_engine or reviewer_engine == executor_engine:
            return "task_review_not_independent"
        rounds = state.get("task_revision_rounds")
        revision_round = cls._safe_int(rounds.get(task_id, 0)) if isinstance(rounds, Mapping) else 0
        if cls._safe_int(latest.get("round", 0)) <= revision_round:
            return "task_re_review_required_after_revision"
        if not latest.get("evidence_refs"):
            return "task_review_evidence_required"
        return None

    @classmethod
    def _acceptance_error(
        cls,
        state: Mapping[str, Any],
        task_id: str,
        acceptance: Any,
        *,
        required: bool,
    ) -> str | None:
        if acceptance is None:
            return "task_acceptance_evidence_required" if required else None
        if not isinstance(acceptance, Mapping):
            return "task_acceptance_payload_invalid"
        criteria = acceptance.get("criteria")
        if not isinstance(criteria, (list, tuple)) or not 1 <= len(criteria) <= 20:
            return "task_acceptance_criteria_invalid"
        known_refs = {
            str(item.get("ref"))
            for item in (state.get("evidence_refs") or [])
            if isinstance(item, Mapping)
            and str(item.get("ref") or "").strip()
            and item.get("task_id") == task_id
        }
        for item in criteria:
            if not isinstance(item, Mapping):
                return "task_acceptance_criteria_invalid"
            criterion = str(item.get("criterion") or "").strip()
            refs = item.get("evidence_refs")
            if not criterion or item.get("met") is not True:
                return "task_acceptance_criteria_not_met"
            if not isinstance(refs, (list, tuple)) or not refs:
                return "task_acceptance_evidence_required"
            for ref in refs:
                if str(ref or "").strip() not in known_refs:
                    return "task_acceptance_evidence_not_persisted"
        return None

    @staticmethod
    def _status_transition_allowed(current: str, target: str) -> bool:
        if current == target:
            return True
        allowed = {
            "admitted": {"queued", "running", "awaiting_review", "paused", "failed", "cancelled", "needs_reconciliation"},
            "queued": {"running", "paused", "failed", "cancelled", "needs_reconciliation"},
            "running": {"awaiting_review", "paused", "completed", "partial", "failed", "cancelled", "needs_reconciliation"},
            "awaiting_review": {"queued", "running", "paused", "completed", "partial", "failed", "cancelled", "needs_reconciliation"},
            "paused": {"queued", "running", "failed", "cancelled", "needs_reconciliation"},
            "needs_reconciliation": {"queued", "running", "paused", "completed", "partial", "failed", "cancelled"},
        }
        return target in allowed.get(current, set())

    def ensure_budget_available(
        self,
        current: MissionRuntimeSnapshot,
        *,
        estimated_tokens: int = 0,
        estimated_provider_calls: int = 1,
        estimated_cost_usd: float = 0.0,
    ) -> None:
        """Preflight a provider call before dispatch; daily workspace limits still apply."""
        if isinstance(estimated_tokens, bool) or isinstance(estimated_provider_calls, bool) or estimated_tokens < 0 or estimated_provider_calls < 0:
            raise MissionTransitionRejected("provider_estimate_must_be_nonnegative")
        if not _is_finite_non_negative_number(estimated_cost_usd):
            raise MissionTransitionRejected("provider_cost_estimate_must_be_finite_non_negative")
        budget = dict((current.state_snapshot or {}).get("budget") or {})
        if not _is_finite_non_negative_number(budget.get("cost_usd", 0.0)):
            raise MissionTransitionRejected("mission_cost_budget_invalid")
        if budget.get("max_cost_usd") is not None and not _is_finite_non_negative_number(budget.get("max_cost_usd")):
            raise MissionTransitionRejected("mission_cost_budget_invalid")
        if budget.get("exhausted"):
            raise MissionTransitionRejected("mission_budget_exhausted")
        if current.status not in {"admitted", "queued", "running"}:
            raise MissionTransitionRejected("mission_not_accepting_provider_calls")
        max_tokens = budget.get("max_tokens")
        max_calls = budget.get("max_provider_calls")
        max_cost_usd = budget.get("max_cost_usd")
        if max_tokens is not None and int(budget.get("tokens_used", 0)) + estimated_tokens > int(max_tokens):
            raise MissionTransitionRejected("mission_token_budget_would_be_exceeded")
        if max_calls is not None and int(budget.get("provider_calls", 0)) + estimated_provider_calls > int(max_calls):
            raise MissionTransitionRejected("mission_provider_call_budget_would_be_exceeded")
        if max_cost_usd is not None and (
            float(budget.get("cost_usd", 0.0)) + float(estimated_cost_usd)
            > float(max_cost_usd)
        ):
            raise MissionTransitionRejected("mission_cost_budget_would_be_exceeded")

    def prepare(
        self, current: MissionRuntimeSnapshot, command: MissionEventCommand
    ) -> MissionTransition:
        if current.status not in MISSION_STATUSES or current.phase not in MISSION_PHASES:
            raise MissionTransitionRejected("current_mission_state_invalid")
        # A publication receipt is an append-only observation about a governed
        # side effect that happens after advisory finalization. It must be
        # recordable on a terminal mission, but it may never change mission or
        # task authority.
        if current.status in TERMINAL_STATUSES and command.event_type != PUBLICATION_RECEIPT_EVENT:
            raise MissionTransitionRejected("mission_is_terminal")
        if not command.event_type or not command.idempotency_key or not command.correlation_id:
            raise MissionTransitionRejected("event_identity_required")
        if command.actor_type not in {"director", "engine", "operator", "system"}:
            raise MissionTransitionRejected("invalid_event_actor")
        if command.recipient_type is None and command.recipient_id is not None:
            raise MissionTransitionRejected("recipient_id_requires_recipient_type")
        if command.recipient_type is not None and not command.recipient_id:
            raise MissionTransitionRejected("recipient_type_requires_recipient_id")

        state = copy.deepcopy(dict(current.state_snapshot or {}))
        state.setdefault("task_ids", list(current.task_ids))
        state.setdefault("task_status", {})
        state.setdefault("task_assignments", {})
        state.setdefault("engine_progress", {})
        state.setdefault("task_results", {})
        state.setdefault("task_reconciliations", {})
        state.setdefault("task_reviews", {})
        state.setdefault("task_revisions", {})
        state.setdefault("task_revision_rounds", {})
        state.setdefault("evidence_refs", [])
        state.setdefault("unresolved_disagreements", [])
        state.setdefault("pending_handoffs", {})
        state.setdefault("pending_questions", {})
        state.setdefault("reconciled_questions", [])
        if not isinstance(state["reconciled_questions"], list):
            state["reconciled_questions"] = []
        state.setdefault("agents", {})
        state.setdefault("active_reasoning_round", 0)
        budget = state.setdefault("budget", {})
        budget.setdefault("max_rounds", self.max_reasoning_rounds)
        budget.setdefault("rounds_used", 0)
        budget.setdefault("tokens_used", 0)
        budget.setdefault("provider_calls", 0)
        budget.setdefault("max_tokens", None)
        budget.setdefault("max_provider_calls", None)
        budget.setdefault("cost_usd", 0.0)
        budget.setdefault("max_cost_usd", None)
        budget.setdefault("exhausted", False)

        task_ids = set(str(value) for value in current.task_ids)
        state["task_ids"] = sorted(task_ids)
        task_status = {key: value for key, value in dict(state["task_status"]).items() if key in task_ids}
        for task_id in task_ids:
            task_status.setdefault(task_id, "approval_required")
        state["task_status"] = task_status
        assignments = {key: value for key, value in dict(state["task_assignments"]).items() if key in task_ids}
        state["task_assignments"] = assignments
        progress = {key: value for key, value in dict(state["engine_progress"]).items() if key in task_ids}
        state["engine_progress"] = progress
        task_results = {key: value for key, value in dict(state["task_results"]).items() if key in task_ids}
        state["task_results"] = task_results
        task_reconciliations = {
            key: value for key, value in dict(state["task_reconciliations"]).items() if key in task_ids
        }
        state["task_reconciliations"] = task_reconciliations
        for review_key in ("task_reviews", "task_revisions", "task_revision_rounds"):
            records = state.get(review_key)
            if not isinstance(records, Mapping):
                records = {}
            state[review_key] = {
                key: value for key, value in dict(records).items() if key in task_ids
            }
        state["reconciled_questions"] = [
            item
            for item in state["reconciled_questions"]
            if isinstance(item, Mapping)
            and (item.get("task_id") is None or item.get("task_id") in task_ids)
        ][-20:]
        for collaboration_key in (
            "collaboration_challenges",
            "collaboration_disagreements",
            "resolved_disagreements",
        ):
            if collaboration_key not in state:
                continue
            records = state.get(collaboration_key)
            if not isinstance(records, list):
                records = []
            state[collaboration_key] = [
                item
                for item in records
                if isinstance(item, Mapping)
                and (item.get("task_id") is None or item.get("task_id") in task_ids)
            ][-50:]
        unresolved = state["unresolved_disagreements"]
        pending_handoffs = {key: value for key, value in dict(state["pending_handoffs"]).items() if key in task_ids}
        state["pending_handoffs"] = pending_handoffs
        for question in state["pending_questions"].values():
            question_task_id = question.get("task_id")
            if question_task_id is not None and question_task_id not in task_ids:
                raise MissionTransitionRejected("pending_question_task_scope_invalid")
        payload = dict(command.payload or {})
        next_status = current.status
        next_phase = current.phase

        event_type = command.event_type
        event_task_id = command.task_id

        if event_type == "task.assigned":
            self._require_active(current.status)

            task_id = command.task_id or self._require_text(payload, "task_id")
            engine_id = self._require_text(payload, "engine_id")
            capability = self._require_text(payload, "capability")
            if task_id not in task_ids:
                raise MissionTransitionRejected("task_not_in_mission")
            if task_id in assignments or task_status.get(task_id) != "approval_required":
                raise MissionTransitionRejected("task_already_assigned_or_not_approval_required")
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("task_assignment_requires_director_or_system")
            assignments[task_id] = {"engine_id": engine_id, "capability": capability}
            event_task_id = task_id
            next_phase = "delegation"

        elif event_type == "task.approved":
            self._require_active(current.status)
            if command.actor_type not in {"operator", "system"}:
                raise MissionTransitionRejected("task_approval_requires_governed_actor")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in assignments or task_status.get(task_id) != "approval_required":
                raise MissionTransitionRejected("task_not_awaiting_approval")
            task_status[task_id] = "approved"
            event_task_id = task_id
            next_phase = "delegation"

        elif event_type == "task.cancelled":
            if current.status not in {"admitted", "queued", "running", "awaiting_review"}:
                raise MissionTransitionRejected("mission_not_accepting_task_cancellation")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids or task_status.get(task_id) not in {"approval_required", "approved"}:
                raise MissionTransitionRejected("task_not_cancellable_from_current_state")
            if command.actor_type not in {"operator", "system"}:
                raise MissionTransitionRejected("task_cancellation_requires_operator_or_system")
            self._require_text(payload, "reason")
            task_status[task_id] = "cancelled"
            event_task_id = task_id
            next_phase = "review"
            if current.status in {"admitted", "running"}:
                next_status = "awaiting_review"

        elif event_type == "task.started":
            self._require_active(current.status)

            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in assignments or task_status.get(task_id) != "approved":
                raise MissionTransitionRejected("task_approval_required_before_start")
            if command.actor_type not in {"operator", "director", "system"}:
                raise MissionTransitionRejected("task_start_requires_governed_actor")
            assignment = assignments[task_id]
            attempt_id = payload.get("attempt_id")
            if (
                not isinstance(attempt_id, str)
                or not attempt_id.strip()
                or attempt_id != attempt_id.strip()
                or len(attempt_id) > 150
                or payload.get("engine_id") != assignment.get("engine_id")
                or payload.get("capability") != assignment.get("capability")
            ):
                raise MissionTransitionRejected("task_start_attempt_identity_mismatch")
            task_status[task_id] = "executing"
            event_task_id = task_id
            next_status, next_phase = "running", "execution"

        elif event_type == "task.progress":
            task_id = command.task_id or self._require_text(payload, "task_id")
            self._require_active(current.status)
            if task_id not in assignments or task_status.get(task_id) != "executing":
                raise MissionTransitionRejected("task_must_be_executing_before_progress")
            if command.actor_type == "engine" and assignments[task_id].get("engine_id") != command.actor_id:
                raise MissionTransitionRejected("task_progress_engine_assignment_mismatch")
            value = payload.get("progress")
            if not isinstance(value, (int, float)) or not 0 <= value <= 100:
                raise MissionTransitionRejected("task_progress_out_of_range")
            if command.actor_type not in {"engine", "director", "system"}:
                raise MissionTransitionRejected("task_progress_actor_invalid")
            progress[task_id] = float(value)
            event_task_id = task_id

        elif event_type in {"task.completed", "task.failed", "task.blocked"}:
            self._require_active(current.status)
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in assignments:
                raise MissionTransitionRejected("task_must_be_assigned_before_result")
            if event_type in {"task.completed", "task.failed"} and task_status.get(task_id) != "executing":
                raise MissionTransitionRejected("task_must_be_executing_before_result")
            if event_type == "task.blocked" and task_status.get(task_id) not in {"approval_required", "approved", "executing"}:
                raise MissionTransitionRejected("task_cannot_be_blocked_from_current_state")
            if command.actor_type not in {"engine", "director", "system"}:
                raise MissionTransitionRejected("task_result_actor_invalid")
            if command.actor_type == "engine" and assignments[task_id].get("engine_id") != command.actor_id:
                raise MissionTransitionRejected("task_result_engine_assignment_mismatch")
            task_status[task_id] = {
                "task.completed": "completed",
                "task.failed": "failed",
                "task.blocked": "blocked",
            }[event_type]
            event_task_id = task_id
            if event_type == "task.completed":
                def _bounded_strings(key: str, limit: int = 12, width: int = 600) -> list[str]:
                    values = payload.get(key) or []
                    if not isinstance(values, list):
                        return []
                    return [str(value).strip()[:width] for value in values[:limit] if str(value).strip()]

                summary = str(payload.get("summary") or "").strip()
                if not summary:
                    raise MissionTransitionRejected("task_completion_summary_required")
                confidence = payload.get("confidence")
                if confidence is not None and (
                    isinstance(confidence, bool)
                    or not isinstance(confidence, (int, float))
                    or not 0.0 <= float(confidence) <= 1.0
                ):
                    raise MissionTransitionRejected("task_result_confidence_out_of_range")
                task_results[task_id] = {
                    "engine_id": assignments[task_id]["engine_id"],
                    "capability": assignments[task_id]["capability"],
                    "summary": summary[:500],
                    "findings": _bounded_strings("findings", limit=3, width=120),
                    "recommendations": _bounded_strings("recommendations", limit=2, width=120),
                    "limitations": _bounded_strings("limitations", limit=2, width=80),
                    "evidence_refs": [
                        str(item.get("ref"))[:80]
                        for item in state["evidence_refs"]
                        if isinstance(item, Mapping)
                        and item.get("ref")
                        and item.get("task_id") == task_id
                    ][:3],
                    "confidence": float(confidence) if confidence is not None else None,
                    "completed_at": str(payload.get("completed_at") or "")[:64],
                    "execution_attempt_id": str(payload.get("execution_attempt_id") or "")[:150],
                    "source_provider": str(payload.get("source_provider") or "")[:120],
                    "source_model": str(payload.get("source_model") or "")[:160],
                    "agent_contributions": list(
                        (task_results.get(task_id) or {}).get("agent_contributions") or []
                    ),
                }
                next_phase = "synthesis"
            elif event_type in {"task.failed", "task.blocked"}:
                payload.setdefault("reason", "Task did not complete successfully.")
                task_results[task_id] = {
                    "engine_id": assignments[task_id]["engine_id"],
                    "capability": assignments[task_id]["capability"],
                    "status": task_status[task_id],
                    "reason": str(payload.get("reason") or "")[:1000],
                    "agent_contributions": list(
                        (task_results.get(task_id) or {}).get("agent_contributions") or []
                    ),
                }

        elif event_type == "task.verified":
            if current.status not in {"admitted", "queued", "running", "awaiting_review"}:
                raise MissionTransitionRejected("mission_not_accepting_task_verification")
            task_id = command.task_id or self._require_text(payload, "task_id")
            task_state = task_status.get(task_id)
            if task_id not in task_ids or task_state not in {"completed", "review_required"}:
                raise MissionTransitionRejected("task_must_complete_before_verification")
            latest_review = self._latest_review_record(state, task_id)
            review_policy = (
                latest_review.get("policy")
                if isinstance(latest_review, Mapping) and isinstance(latest_review.get("policy"), Mapping)
                else {}
            )
            review_required = bool(review_policy.get("require_independent_reviewer"))
            if task_state == "review_required" and (
                latest_review is None or latest_review.get("status") != "passed"
            ):
                raise MissionTransitionRejected("task_review_not_passed")
            if review_required:
                review_error = self._review_verification_error(
                    state, task_id, assignments.get(task_id) or {}
                )
                if review_error:
                    raise MissionTransitionRejected(review_error)
            if self._open_challenges_for_task(state, task_id):
                raise MissionTransitionRejected("task_has_open_challenge")
            acceptance_required = bool(
                review_required and payload.get("acceptance_required") is True
            )
            acceptance_error = self._acceptance_error(
                state, task_id, payload.get("acceptance"), required=acceptance_required
            )
            if acceptance_error:
                raise MissionTransitionRejected(acceptance_error)
            verification_ref = str(payload.get("verification_ref") or "").strip()
            if not command.evidence_refs and not verification_ref:
                raise MissionTransitionRejected("task_verification_evidence_required")
            if command.actor_type not in {"operator", "director", "system"}:
                raise MissionTransitionRejected("task_verification_requires_trusted_actor")
            actor_id = str(command.actor_id or "").strip()
            if command.actor_type == "operator":
                attested_by = str(payload.get("verification_attested_by") or "").strip()
                if not actor_id or actor_id != attested_by:
                    raise MissionTransitionRejected("task_verification_operator_attestation_invalid")
            if payload.get("verification_provenance") != VERIFICATION_PROVENANCE_INDEPENDENT:
                raise MissionTransitionRejected("task_verification_requires_independent_verifier")
            raw_record = payload.get("verification_record")
            if not isinstance(raw_record, Mapping):
                raise MissionTransitionRejected("task_verification_record_required")
            try:
                record = VerificationRecord.from_mapping(raw_record)
            except VerificationContractError as exc:
                raise MissionTransitionRejected(f"task_verification_record_invalid:{exc}") from exc
            if (
                record.task_id != task_id
                or record.mission_id != current.mission_id
                or (current.workspace_id is not None and record.workspace_id != current.workspace_id)
            ):
                raise MissionTransitionRejected("task_verification_record_identity_mismatch")
            if not verification_allows_completion(record):
                raise MissionTransitionRejected("task_verification_requires_independent_verifier")
            if str(payload.get("verification_verifier_id") or "") != record.verifier_id:
                raise MissionTransitionRejected("task_verification_verifier_mismatch")
            if payload.get("verification_independent") is not True:
                raise MissionTransitionRejected("task_verification_independence_unproven")
            existing_result = task_results.get(task_id)
            existing_result = existing_result if isinstance(existing_result, Mapping) else {}
            producer_id = str(existing_result.get("engine_id") or existing_result.get("agent_id") or "").strip()
            if not producer_id or record.producer_id != producer_id:
                raise MissionTransitionRejected("task_verification_producer_mismatch")
            if actor_id and actor_id == producer_id:
                raise MissionTransitionRejected("task_verification_producer_cannot_verify_own_output")
            if self.verification_authority is None:
                raise MissionTransitionRejected("task_verification_authority_unavailable")
            if not self.verification_authority.completion_allowed(record):
                raise MissionTransitionRejected("task_verification_not_independently_issued")
            acceptance = payload.get("acceptance")
            acceptance_record = None
            if isinstance(acceptance, Mapping):
                acceptance_record = {
                    "criteria": [
                        {
                            "criterion": str(item.get("criterion") or "")[:500],
                            "met": True,
                            "evidence_refs": [
                                str(ref)[:200] for ref in (item.get("evidence_refs") or [])
                                if str(ref).strip()
                            ][:5],
                        }
                        for item in acceptance.get("criteria", [])
                        if isinstance(item, Mapping)
                    ],
                    "source": str(acceptance.get("source") or "canonical_task_success_criteria")[:120],
                }
            task_results[task_id] = {
                **dict(existing_result),
                "verification_provenance": VERIFICATION_PROVENANCE_INDEPENDENT,
                "verification_ref": verification_ref[:500],
                "verification_attested_by": actor_id,
                "verification_verifier_id": record.verifier_id,
                "verification_producer_id": record.producer_id,
                "verification_result": record.result,
                "verification_independent": True,
                "verification_record": record.to_dict(),
                "verified_at": str(payload.get("verified_at") or "")[:64],
                "review": latest_review,
                "acceptance": acceptance_record,
            }
            task_status[task_id] = "verified"
            event_task_id = task_id
            next_phase = "verification"

        elif event_type == "task.review.required":
            self._require_active(current.status)
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("task_review_request_requires_director_or_system")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids or task_status.get(task_id) != "completed":
                raise MissionTransitionRejected("task_must_complete_before_review")
            try:
                policy = normalize_review_policy(payload.get("review_policy"))
            except ValueError as exc:
                raise MissionTransitionRejected(str(exc)) from exc
            if policy.depth != "independent":
                raise MissionTransitionRejected("task_review_policy_not_independent")
            reviewer_ids_raw = payload.get("reviewer_agent_ids")
            if (
                not isinstance(reviewer_ids_raw, (list, tuple))
                or not 1 <= len(reviewer_ids_raw) <= 2
            ):
                raise MissionTransitionRejected("task_review_reviewer_agents_required")
            reviewer_ids = [
                str(value).strip() for value in reviewer_ids_raw if str(value).strip()
            ]
            if len(reviewer_ids) != len(reviewer_ids_raw) or len(set(reviewer_ids)) != len(reviewer_ids):
                raise MissionTransitionRejected("task_review_reviewer_agents_invalid")
            assignment = assignments.get(task_id) or {}
            executor_engine = str(assignment.get("engine_id") or "").strip()
            if not executor_engine:
                raise MissionTransitionRejected("task_review_requires_canonical_assignment")
            for reviewer_id in reviewer_ids:
                reviewer = state["agents"].get(reviewer_id)
                if not isinstance(reviewer, Mapping):
                    raise MissionTransitionRejected("task_review_reviewer_not_persisted")
                if (
                    str(reviewer.get("role") or "").strip().lower() != "reviewer"
                    or str(reviewer.get("task_id") or "") != task_id
                    or not str(reviewer.get("engine_id") or "").strip()
                    or str(reviewer.get("engine_id") or "").strip() == executor_engine
                    or str(reviewer.get("status") or "") not in {"spawned", "running", "completed"}
                ):
                    raise MissionTransitionRejected("task_review_reviewer_not_independent")
            review_round = payload.get("review_round")
            rounds = state.get("task_revision_rounds")
            revision_round = self._safe_int(rounds.get(task_id, 0)) if isinstance(rounds, Mapping) else 0
            if (
                isinstance(review_round, bool)
                or not isinstance(review_round, int)
                or review_round != revision_round + 1
            ):
                raise MissionTransitionRejected("task_review_round_invalid")
            reviews = state.setdefault("task_reviews", {})
            records = reviews.setdefault(task_id, [])
            if records and isinstance(records[-1], Mapping) and records[-1].get("status") == "pending":
                raise MissionTransitionRejected("task_review_already_pending")
            if len(records) >= 6:
                raise MissionTransitionRejected("task_review_round_limit_exceeded")
            records.append({
                "round": review_round,
                "status": "pending",
                "policy": policy.to_dict(),
                "reviewer_agent_ids": reviewer_ids,
                "reviewer_engines": sorted({
                    str((state["agents"].get(reviewer_id) or {}).get("engine_id") or "")
                    for reviewer_id in reviewer_ids
                }),
                "reviewer_wave_id": str(payload.get("reviewer_wave_id") or "")[:128] or None,
                "requested_by": command.actor_id[:128],
                "requested_at": str(payload.get("requested_at") or "")[:64],
                "acceptance_criteria_count": int(payload.get("acceptance_criteria_count") or 0),
                "authority": "none",
                "side_effect_class": "advisory_only",
            })
            task_status[task_id] = "review_required"
            event_task_id = task_id
            next_phase = "review"

        elif event_type == "task.review.recorded":
            self._require_active(current.status)
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids or task_status.get(task_id) != "review_required":
                raise MissionTransitionRejected("task_not_awaiting_review")
            latest = self._latest_review_record(state, task_id)
            if latest is None or latest.get("status") != "pending":
                raise MissionTransitionRejected("task_review_not_pending")
            reviewer_agent_id = self._require_text(payload, "reviewer_agent_id")
            if reviewer_agent_id not in (latest.get("reviewer_agent_ids") or []):
                raise MissionTransitionRejected("task_review_reviewer_not_authorized")
            reviewer = state["agents"].get(reviewer_agent_id)
            if not isinstance(reviewer, Mapping):
                raise MissionTransitionRejected("task_review_reviewer_not_persisted")
            reviewer_engine = str(reviewer.get("engine_id") or "").strip()
            assignment = assignments.get(task_id) or {}
            executor_engine = str(assignment.get("engine_id") or "").strip()
            if (
                str(reviewer.get("role") or "").strip().lower() != "reviewer"
                or str(reviewer.get("task_id") or "") != task_id
                or str(reviewer.get("status") or "") != "completed"
                or not reviewer_engine
                or reviewer_engine == executor_engine
            ):
                raise MissionTransitionRejected("task_review_reviewer_not_independent")
            contribution = reviewer.get("contribution")
            if (
                not isinstance(contribution, Mapping)
                or contribution.get("status") != "completed"
                or contribution.get("authority") != "none"
                or contribution.get("side_effect_class") != "advisory_only"
                or contribution.get("model_independence_verified") is not True
                or contribution.get("execution_provenance")
                != "advisory_adapter_invocation"
                or contribution.get("adapter_invoked") is not True
                or not str(contribution.get("execution_attempt_id") or "").strip()
            ):
                raise MissionTransitionRejected(
                    "task_review_requires_persisted_reviewer_execution"
                )
            task_result = task_results.get(task_id) or {}
            producer_provider = str(task_result.get("source_provider") or "").strip().lower()
            producer_model = str(task_result.get("source_model") or "").strip().lower()
            reviewer_provider = str(contribution.get("source_provider") or "").strip().lower()
            reviewer_model = str(contribution.get("source_model") or "").strip().lower()
            if (
                not producer_provider or not producer_model
                or not reviewer_provider or not reviewer_model
                or (producer_provider == reviewer_provider and producer_model == reviewer_model)
            ):
                raise MissionTransitionRejected("task_review_model_independence_unproven")
            persisted_refs = {
                str(item.get("ref") or "").strip()
                for item in (contribution.get("evidence") or [])
                if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
            }
            evidence_refs: list[str] = []
            for item in command.evidence_refs:
                ref = str(item.get("ref") or "").strip()
                if not ref:
                    continue
                if ref not in persisted_refs:
                    raise MissionTransitionRejected("task_review_evidence_not_persisted_by_reviewer")
                self._record_evidence_ref(
                    state,
                    ref=ref,
                    source_engine=reviewer_engine,
                    source_actor_id=command.actor_id,
                    source_actor_type=command.actor_type,
                    task_id=task_id,
                    context="review",
                )
                if ref[:200] not in evidence_refs:
                    evidence_refs.append(ref[:200])
            if not evidence_refs:
                raise MissionTransitionRejected("task_review_evidence_required")
            verdict = self._require_text(payload, "verdict")
            if verdict not in {"passed", "challenged"}:
                raise MissionTransitionRejected("task_review_verdict_invalid")
            reason_codes_raw = payload.get("reason_codes") or []
            if not isinstance(reason_codes_raw, (list, tuple)) or not 1 <= len(reason_codes_raw) <= 8:
                raise MissionTransitionRejected("task_review_reason_codes_required")
            reason_codes = [
                str(value).strip()[:120] for value in reason_codes_raw if str(value).strip()
            ]
            findings_raw = payload.get("findings") or []
            if not isinstance(findings_raw, (list, tuple)):
                raise MissionTransitionRejected("task_review_findings_invalid")
            findings = [
                str(value).strip()[:1000] for value in findings_raw if str(value).strip()
            ][:5]
            if verdict == "challenged" and not findings:
                raise MissionTransitionRejected("task_review_findings_required")
            if command.actor_type == "engine":
                if command.actor_id != reviewer_engine:
                    raise MissionTransitionRejected("task_review_engine_identity_mismatch")
                review_provenance = "engine_attested"
            elif command.actor_type == "operator":
                attested_by = str(payload.get("review_attested_by") or "").strip()
                if (
                    not attested_by
                    or attested_by != command.actor_id
                    or payload.get("review_provenance") != "operator_attested_review"
                ):
                    raise MissionTransitionRejected("task_review_operator_attestation_invalid")
                review_provenance = "operator_attested_review"
            else:
                raise MissionTransitionRejected("task_review_actor_invalid")
            challenge_id = ""
            if verdict == "challenged":
                challenge_id = self._require_text(payload, "challenge_id")
                challenge = next(
                    (
                        item for item in (state.get("collaboration_challenges") or [])
                        if isinstance(item, Mapping)
                        and item.get("challenge_id") == challenge_id
                    ),
                    None,
                )
                if challenge is None or challenge.get("task_id") != task_id:
                    raise MissionTransitionRejected("task_review_challenge_not_found")
                if (
                    (str(challenge.get("status") or "open") != "open")
                    or (
                        str(challenge.get("reviewer_agent_id") or "") != reviewer_agent_id
                        and str(challenge.get("challenger_actor_id") or "") != reviewer_agent_id
                    )
                ):
                    raise MissionTransitionRejected("task_review_challenge_mismatch")
            reviews = state.setdefault("task_reviews", {})
            records = reviews.setdefault(task_id, [])
            record = records[-1]
            record.update({
                "status": verdict,
                "verdict": verdict,
                "reviewer_agent_id": reviewer_agent_id,
                "reviewer_engine": reviewer_engine,
                "reason_codes": reason_codes,
                "findings": findings,
                "evidence_refs": evidence_refs,
                "challenge_id": challenge_id or None,
                "reviewed_at": str(payload.get("reviewed_at") or "")[:64],
                "review_provenance": review_provenance,
                "review_attested_by": command.actor_id[:128],
                "review_result": normalize_review_result(payload.get("review_result")),
            })
            if verdict == "challenged":
                disagreement_id = f"review:{task_id}:{self._safe_int(record.get('round'))}"
                disagreements = state.setdefault("collaboration_disagreements", [])
                if not any(
                    isinstance(item, Mapping) and item.get("disagreement_id") == disagreement_id
                    for item in disagreements
                ):
                    task_result = task_results.get(task_id)
                    task_result = task_result if isinstance(task_result, Mapping) else {}
                    writer_refs = [
                        str(ref)[:200] for ref in (task_result.get("evidence_refs") or [])
                        if str(ref).strip()
                    ][:5]
                    positions = {
                        executor_engine: {
                            "position": str(task_result.get("summary") or "Original completion.")[:2000],
                            "evidence_refs": writer_refs,
                            "reported_by": executor_engine[:128],
                            "reported_by_type": "engine",
                        },
                        reviewer_engine: {
                            "position": " ".join(findings)[:2000],
                            "evidence_refs": evidence_refs[:5],
                            "reported_by": reviewer_agent_id[:128],
                            "reported_by_type": "reviewer",
                        },
                    }
                    disagreements.append({
                        "disagreement_id": disagreement_id[:128],
                        "summary": (
                            f"Independent reviewer challenged task {task_id}: "
                            + (findings[0] if findings else "review failed")
                        )[:2000],
                        "claim_ids": [],
                        "positions": positions,
                        "task_id": task_id,
                        "detected_by": reviewer_agent_id[:128],
                        "detected_by_type": "engine",
                        "evidence_refs": evidence_refs[:8],
                        "round": self._safe_int(record.get("round")),
                        "recorded_at": str(payload.get("reviewed_at") or "")[:64],
                        "provenance": "structured",
                        "attestation_provenance": "independent_review",
                        "status": "open",
                        "authority": "none",
                        "side_effect_class": "advisory_only",
                    })
                    del disagreements[:-50]
                unresolved_ids = state.setdefault("unresolved_disagreements", [])
                if disagreement_id not in unresolved_ids:
                    if len(unresolved_ids) >= 25:
                        raise MissionTransitionRejected("mission_disagreement_limit_exceeded")
                    unresolved_ids.append(disagreement_id)
            else:
                # A passing independent re-review is authoritative resolution
                # evidence for the review disagreements it supersedes.
                resolved_at = str(payload.get("reviewed_at") or "")[:64]
                resolved = state.setdefault("resolved_disagreements", [])
                unresolved_ids = state.setdefault("unresolved_disagreements", [])
                for item in state.get("collaboration_disagreements") or []:
                    if (
                        not isinstance(item, dict)
                        or item.get("task_id") != task_id
                        or str(item.get("disagreement_id") or "").find("review:") != 0
                        or (str(item.get("status") or "open") != "open")
                    ):
                        continue
                    item["status"] = "resolved"
                    item["resolution"] = (
                        "Independent re-review passed with persisted reviewer evidence."
                    )
                    item["resolved_by"] = reviewer_agent_id[:128]
                    item["resolved_by_type"] = "engine"
                    item["resolved_at"] = resolved_at
                    item["resolution_provenance"] = "independent_review_verified"
                    disagreement_id = str(item.get("disagreement_id"))
                    if disagreement_id in unresolved_ids:
                        unresolved_ids.remove(disagreement_id)
                    resolved.append({
                        "disagreement_id": disagreement_id[:128],
                        "resolution": item["resolution"],
                        "resolved_by": reviewer_agent_id[:128],
                        "resolved_by_type": "engine",
                        "resolved_at": resolved_at,
                        "resolution_provenance": "independent_review_verified",
                        "structured": True,
                        "authority": "none",
                        "side_effect_class": "advisory_only",
                    })
                del resolved[:-25]
                for challenge in state.get("collaboration_challenges") or []:
                    if (
                        isinstance(challenge, dict)
                        and challenge.get("task_id") == task_id
                        and str(challenge.get("status") or "open") == "open"
                        and (
                            str(challenge.get("reviewer_agent_id") or "") == reviewer_agent_id
                            or str(challenge.get("challenger_actor_id") or "") == reviewer_agent_id
                            or (
                                str(challenge.get("reviewer_agent_id") or "").strip()
                                and self._safe_int(challenge.get("round"))
                                < self._safe_int(record.get("round"))
                            )
                        )
                    ):
                        challenge["status"] = "resolved_by_review"
                        challenge["resolved_by"] = reviewer_agent_id[:128]
                        challenge["resolved_at"] = resolved_at
            event_task_id = task_id
            next_phase = "review"

        elif event_type == "task.revision.requested":
            self._require_active(current.status)
            if command.actor_type not in {"director", "operator"}:
                raise MissionTransitionRejected("task_revision_requires_director_or_operator")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids or task_status.get(task_id) != "review_required":
                raise MissionTransitionRejected("task_revision_requires_challenged_review")
            latest = self._latest_review_record(state, task_id)
            if latest is None or latest.get("status") != "challenged":
                raise MissionTransitionRejected("task_revision_requires_challenged_review")
            policy = latest.get("policy") if isinstance(latest.get("policy"), Mapping) else {}
            max_rounds = self._safe_int(policy.get("max_revision_rounds"))
            rounds = state.setdefault("task_revision_rounds", {})
            used = self._safe_int(rounds.get(task_id, 0))
            if max_rounds < 1 or used >= max_rounds:
                raise MissionTransitionRejected("task_revision_limit_exceeded")
            findings = latest.get("findings") or []
            evidence_refs = latest.get("evidence_refs") or []
            if not findings or not evidence_refs:
                raise MissionTransitionRejected("task_revision_actionable_findings_required")
            rounds[task_id] = used + 1
            revisions = state.setdefault("task_revisions", {})
            revisions.setdefault(task_id, []).append({
                "revision_round": used + 1,
                "source_review_round": self._safe_int(latest.get("round")),
                "reviewer_agent_id": str(latest.get("reviewer_agent_id") or "")[:128],
                "reviewer_engine": str(latest.get("reviewer_engine") or "")[:100],
                "findings": list(findings)[:5],
                "evidence_refs": list(evidence_refs)[:5],
                "reason_codes": list(latest.get("reason_codes") or [])[:8],
                "requested_by": command.actor_id[:128],
                "requested_by_type": command.actor_type,
                "requested_at": str(payload.get("requested_at") or "")[:64],
                "idempotency_key": str(payload.get("idempotency_key") or "")[:128],
                "authority": "none",
                "side_effect_class": "advisory_only",
            })
            task_status[task_id] = "revision_requested"
            event_task_id = task_id
            next_phase = "collaboration"


        elif event_type == "task.advisory.verified":
            if current.status not in {"admitted", "queued", "running", "awaiting_review"}:
                raise MissionTransitionRejected("mission_not_accepting_task_verification")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids or task_status.get(task_id) != "approved":
                raise MissionTransitionRejected("task_must_be_approved_before_advisory_verification")
            if command.actor_type != "operator":
                raise MissionTransitionRejected("advisory_verification_requires_operator")
            actor_id = str(command.actor_id or "").strip()
            attested_by = str(payload.get("verification_attested_by") or "").strip()
            verification_ref = str(payload.get("verification_ref") or "").strip()
            if (
                not actor_id
                or actor_id != attested_by
                or payload.get("verification_provenance")
                != VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY
                or not verification_ref
            ):
                raise MissionTransitionRejected(
                    "advisory_verification_operator_attestation_invalid"
                )
            agent_id = self._require_text(payload, "agent_id")
            existing_result = task_results.get(task_id)
            existing_result = existing_result if isinstance(existing_result, Mapping) else {}
            contributions = [
                item
                for item in (existing_result.get("agent_contributions") or [])
                if isinstance(item, Mapping) and item.get("agent_id") == agent_id
            ]
            contribution = contributions[-1] if contributions else None
            if (
                contribution is None
                or contribution.get("status") != "completed"
                or not str(contribution.get("summary") or "").strip()
                or not contribution.get("evidence_refs")
            ):
                raise MissionTransitionRejected("advisory_contribution_not_promotable")
            engine_id = self._require_text(payload, "engine_id")
            capability = self._require_text(payload, "capability")
            if (
                engine_id != contribution.get("engine_id")
                or capability != contribution.get("capability")
            ):
                raise MissionTransitionRejected("advisory_contribution_identity_mismatch")
            assignment = assignments.get(task_id)
            if assignment and (
                assignment.get("engine_id") != engine_id
                or assignment.get("capability") != capability
            ):
                raise MissionTransitionRejected("advisory_contribution_assignment_mismatch")
            raw_record = payload.get("verification_record")
            if not isinstance(raw_record, Mapping):
                raise MissionTransitionRejected("advisory_verification_record_required")
            try:
                record = VerificationRecord.from_mapping(raw_record)
            except VerificationContractError as exc:
                raise MissionTransitionRejected(
                    f"advisory_verification_record_invalid:{exc}"
                ) from exc
            if (
                record.task_id != task_id
                or record.mission_id != current.mission_id
                or (
                    current.workspace_id is not None
                    and record.workspace_id != current.workspace_id
                )
            ):
                raise MissionTransitionRejected(
                    "advisory_verification_record_identity_mismatch"
                )
            if not verification_allows_completion(record):
                raise MissionTransitionRejected(
                    "advisory_verification_requires_independent_verifier"
                )
            if str(payload.get("verification_verifier_id") or "") != record.verifier_id:
                raise MissionTransitionRejected("advisory_verification_verifier_mismatch")
            if payload.get("verification_independent") is not True:
                raise MissionTransitionRejected(
                    "advisory_verification_independence_unproven"
                )
            producer_id = str(
                contribution.get("engine_id") or contribution.get("agent_id") or ""
            ).strip()
            if not producer_id or record.producer_id != producer_id:
                raise MissionTransitionRejected("advisory_verification_producer_mismatch")
            if actor_id == producer_id:
                raise MissionTransitionRejected(
                    "advisory_verification_producer_cannot_verify_own_output"
                )
            if self.verification_authority is None:
                raise MissionTransitionRejected(
                    "advisory_verification_authority_unavailable"
                )
            if not self.verification_authority.completion_allowed(record):
                raise MissionTransitionRejected(
                    "advisory_verification_not_independently_issued"
                )
            task_status[task_id] = "verified"
            task_results[task_id] = {
                "engine_id": engine_id,
                "capability": capability,
                "summary": str(contribution.get("summary") or "")[:500],
                "findings": [],
                "recommendations": [],
                "limitations": [],
                "evidence_refs": [
                    str(item)[:80]
                    for item in (contribution.get("evidence_refs") or [])[:12]
                    if str(item).strip()
                ],
                "confidence": None,
                "completed_at": "",
                "verified_at": str(payload.get("verified_at") or "")[:64],
                "advisory": True,
                "authority": "none",
                "side_effect_class": "advisory_only",
                "verification_provenance": VERIFICATION_PROVENANCE_INDEPENDENT_ADVISORY,
                "verification_ref": verification_ref[:500],
                "verification_attested_by": actor_id,
                "verification_verifier_id": record.verifier_id,
                "verification_producer_id": record.producer_id,
                "verification_result": record.result,
                "verification_independent": True,
                "verification_record": record.to_dict(),
                "agent_contributions": list(existing_result.get("agent_contributions") or []),
            }
            event_task_id = task_id
            next_phase = "verification"

        elif event_type == "task.recovery.reviewed":
            if command.actor_type != "operator":
                raise MissionTransitionRejected("task_recovery_review_requires_operator")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids:
                raise MissionTransitionRejected("task_not_in_mission")
            if task_status.get(task_id) not in {"executing", "failed", "blocked"}:
                raise MissionTransitionRejected("task_not_in_recovery_review_state")
            decision = self._require_text(payload, "decision")
            if decision not in {"hold", "request_reconciliation"}:
                raise MissionTransitionRejected("task_recovery_decision_not_permitted")
            self._require_text(payload, "reason")
            self._require_text(payload, "assessment_classification")
            event_task_id = task_id
            next_phase = "recovery"

        elif event_type == "task.reconciliation.observed":
            if command.actor_type != "system" or command.actor_id != "director_recovery_reconciler":
                raise MissionTransitionRejected("task_reconciliation_requires_trusted_reconciler")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids:
                raise MissionTransitionRejected("task_not_in_mission")
            if task_status.get(task_id) not in {"executing", "failed", "blocked"}:
                raise MissionTransitionRejected("task_not_in_reconciliation_state")
            assignment = assignments.get(task_id) or {}
            if (
                self._require_text(payload, "engine_id") != assignment.get("engine_id")
                or self._require_text(payload, "capability") != assignment.get("capability")
                or not self._require_text(payload, "attempt_id")
            ):
                raise MissionTransitionRejected("task_reconciliation_assignment_mismatch")
            reconciliation_status = self._require_text(payload, "status")
            if reconciliation_status not in {
                "not_started", "running", "completed", "failed_no_side_effects", "unknown"
            }:
                raise MissionTransitionRejected("task_reconciliation_status_invalid")
            authoritative = payload.get("authoritative")
            evidence_ref = str(payload.get("evidence_ref") or "").strip()
            if not isinstance(authoritative, bool):
                raise MissionTransitionRejected("task_reconciliation_authority_invalid")
            if reconciliation_status == "unknown":
                if authoritative:
                    raise MissionTransitionRejected("unknown_reconciliation_cannot_claim_authority")
            elif not authoritative or not evidence_ref:
                raise MissionTransitionRejected("authoritative_reconciliation_evidence_required")
            summary = str(payload.get("summary") or "").strip()
            completed_at = str(payload.get("completed_at") or "").strip()
            if reconciliation_status == "completed" and (not summary or not completed_at):
                raise MissionTransitionRejected("completed_reconciliation_result_required")
            task_reconciliations[task_id] = {
                "attempt_id": str(payload["attempt_id"])[:150],
                "engine_id": str(payload["engine_id"])[:100],
                "capability": str(payload["capability"])[:120],
                "status": reconciliation_status,
                "authoritative": authoritative,
                "evidence_ref": evidence_ref[:2048] or None,
                "summary": summary[:5000] or None,
                "completed_at": completed_at[:64] or None,
            }
            event_task_id = task_id
            next_phase = "recovery"

        elif event_type == "worker_wave.reconciliation.requested":
            if command.actor_type != "operator":
                raise MissionTransitionRejected("worker_wave_reconciliation_requires_operator")
            self._require_text(payload, "wave_id")
            self._require_text(payload, "reason")
            if payload.get("status") not in {"completed", "partial", "failed", "needs_reconciliation"}:
                raise MissionTransitionRejected("worker_wave_reconciliation_status_invalid")
            if payload.get("recovery") not in {
                "outcome_unknown", "not_dispatched_closed", "terminal_closed"
            }:
                raise MissionTransitionRejected("worker_wave_reconciliation_classification_invalid")
            if payload.get("automatic_retry_permitted") is not False:
                raise MissionTransitionRejected("worker_wave_reconciliation_must_forbid_retry")
            counts = payload.get("counts")
            if not isinstance(counts, Mapping):
                raise MissionTransitionRejected("worker_wave_reconciliation_counts_required")
            for key in (
                "total", "completed", "failed", "reserved", "dispatching", "running", "outcome_unknown"
            ):
                value = counts.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 4:
                    raise MissionTransitionRejected("worker_wave_reconciliation_counts_invalid")
            if sum(int(counts[key]) for key in (
                "completed", "failed", "reserved", "dispatching", "running", "outcome_unknown"
            )) != int(counts["total"]):
                raise MissionTransitionRejected("worker_wave_reconciliation_count_mismatch")
            next_phase = "recovery"

        elif event_type == "task.reassigned":
            self._require_active(current.status)
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("task_reassignment_requires_director_or_system")
            task_id = command.task_id or self._require_text(payload, "task_id")
            if task_id not in task_ids:
                raise MissionTransitionRejected("task_not_in_mission")
            if task_status.get(task_id) not in {"approval_required", "approved", "revision_requested"}:
                # Failed/blocked tasks may have crossed an external side-effect
                # boundary. Reassignment is forbidden until an authoritative
                # recovery workflow proves the prior attempt safe to reconsider.
                # A Director-requested revision is an explicit, bounded correction
                # of an already verified-by-review workflow, so it is permitted.
                raise MissionTransitionRejected("task_reassignment_requires_authoritative_recovery")
            engine_id = self._require_text(payload, "engine_id")
            capability = self._require_text(payload, "capability")
            previous = assignments.get(task_id, {})
            attempt = int(previous.get("attempt", 0)) + 1
            assignments[task_id] = {"engine_id": engine_id, "capability": capability, "attempt": attempt}
            task_status[task_id] = "approval_required"
            event_task_id = task_id
            next_phase = "delegation"

        elif event_type == "task.handoff.requested":
            self._require_active(current.status)
            task_id = command.task_id or self._require_text(payload, "task_id")
            to_engine = self._require_text(payload, "to_engine")
            if command.actor_type not in {"engine", "director", "operator"}:
                raise MissionTransitionRejected("handoff_request_actor_invalid")
            if task_id not in assignments or task_status.get(task_id) != "executing":
                raise MissionTransitionRejected("task_must_be_executing_before_handoff")
            source_engine = self._require_text(payload, "from_engine")
            if command.actor_type == "engine" and assignments[task_id].get("engine_id") != command.actor_id:
                raise MissionTransitionRejected("handoff_request_engine_assignment_mismatch")
            if command.actor_type == "operator":
                if not command.actor_id or assignments[task_id].get("engine_id") != source_engine:
                    raise MissionTransitionRejected("handoff_operator_source_engine_mismatch")
            if command.recipient_type != "engine" or command.recipient_id != to_engine:
                raise MissionTransitionRejected("handoff_recipient_mismatch")
            pending_handoffs[task_id] = to_engine
            event_task_id = task_id
            next_phase = "collaboration"

        elif event_type == "task.handoff.accepted":
            self._require_active(current.status)
            task_id = command.task_id or self._require_text(payload, "task_id")
            to_engine = pending_handoffs.get(task_id)
            if not to_engine:
                raise MissionTransitionRejected("handoff_not_pending")
            engine_id = str(payload.get("engine_id") or to_engine)
            if (
                engine_id != to_engine
                or command.actor_type != "operator"
                or not command.actor_id
                or command.recipient_type != "engine"
                or command.recipient_id != to_engine
            ):
                raise MissionTransitionRejected("handoff_recipient_mismatch")
            assignment = dict(assignments[task_id])
            assignment["engine_id"] = engine_id
            assignments[task_id] = assignment
            pending_handoffs.pop(task_id, None)
            task_status[task_id] = "approval_required"
            event_task_id = task_id
            next_phase = "delegation"

        elif event_type == "agent.spawned":
            self._require_active(current.status)
            if command.actor_type != "director":
                raise MissionTransitionRejected("agent_spawn_requires_director")
            agent_id = self._require_text(payload, "agent_id")
            task_id = command.task_id or self._require_text(payload, "task_id")
            engine_id = self._require_text(payload, "engine_id")
            capability = self._require_text(payload, "capability")
            role = self._require_text(payload, "role")
            if len(agent_id) > 128 or len(role) > 120:
                raise MissionTransitionRejected("agent_identity_or_role_too_long")
            if task_id not in task_ids:
                raise MissionTransitionRejected("agent_task_not_in_mission")
            if agent_id in state["agents"]:
                raise MissionTransitionRejected("agent_id_already_exists")
            active_agents = [
                item for item in state["agents"].values()
                if item.get("status") in {"spawned", "running", "outcome_unknown"}
            ]
            if len(state["agents"]) >= 8 or len(active_agents) >= 4:
                raise MissionTransitionRejected("mission_agent_capacity_exceeded")
            task_agents = [item for item in active_agents if item.get("task_id") == task_id]
            if len(task_agents) >= 3:
                raise MissionTransitionRejected("mission_task_agent_capacity_exceeded")
            estimated_tokens = payload.get("estimated_tokens", 1500)
            if (
                isinstance(estimated_tokens, bool)
                or not isinstance(estimated_tokens, int)
                or estimated_tokens < 0
                or estimated_tokens > 12000
            ):
                raise MissionTransitionRejected("agent_token_estimate_invalid")
            existing_estimated_tokens = sum(
                int(item.get("estimated_tokens", 0) or 0)
                for item in state["agents"].values()
            )
            if existing_estimated_tokens + estimated_tokens > 12000:
                raise MissionTransitionRejected("mission_agent_estimated_token_ceiling_exceeded")
            budget_limit = budget.get("max_tokens")
            if budget_limit is not None and (
                int(budget.get("tokens_used", 0))
                + existing_estimated_tokens
                + estimated_tokens > int(budget_limit)
            ):
                raise MissionTransitionRejected("mission_token_budget_would_be_exceeded")
            state["agents"][agent_id] = {
                "agent_id": agent_id,
                "task_id": task_id,
                "engine_id": engine_id,
                "capability": capability,
                "role": role,
                "status": "spawned",
                "estimated_tokens": estimated_tokens,
                "created_by": command.actor_id,
                "created_at": str(payload.get("created_at") or "")[:64],
            }
            event_task_id = task_id
            next_status, next_phase = "running", "delegation"

        elif event_type == "agent.status.changed":
            self._require_active(current.status)
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("agent_status_change_requires_director_or_system")
            agent_id = self._require_text(payload, "agent_id")
            agent = state["agents"].get(agent_id)
            if not agent:
                raise MissionTransitionRejected("agent_not_found")
            target = self._require_text(payload, "status")
            allowed = {
                "spawned": {"running", "failed", "terminated", "outcome_unknown"},
                "running": {"completed", "failed", "terminated", "outcome_unknown"},
            }
            if target not in allowed.get(agent.get("status"), set()):
                raise MissionTransitionRejected("agent_status_transition_invalid")
            if target in {"failed", "terminated", "outcome_unknown"}:
                agent["reason"] = self._require_text(payload, "reason")[:1000]
            agent["status"] = target
            if target in {"completed", "failed", "terminated", "outcome_unknown"}:
                agent["finished_at"] = str(payload.get("finished_at") or "")[:64]
            event_task_id = str(agent["task_id"])
            next_status, next_phase = "running", "collaboration"

        elif event_type == "agent.contribution.recorded":
            self._require_active(current.status)
            if command.actor_type != "engine":
                raise MissionTransitionRejected("agent_contribution_requires_engine_actor")
            agent_id = self._require_text(payload, "agent_id")
            agent = state["agents"].get(agent_id)
            if not agent or agent.get("status") != "running":
                raise MissionTransitionRejected("agent_must_be_running_before_contribution")
            if command.actor_id != agent.get("engine_id"):
                raise MissionTransitionRejected("agent_contribution_engine_identity_mismatch")
            if command.task_id != agent.get("task_id"):
                raise MissionTransitionRejected("agent_contribution_task_identity_mismatch")
            if self._require_text(payload, "capability") != agent.get("capability"):
                raise MissionTransitionRejected("agent_contribution_capability_mismatch")
            contribution_status = self._require_text(payload, "contribution_status")
            if contribution_status not in {"completed", "partial", "unavailable", "failed"}:
                raise MissionTransitionRejected("agent_contribution_status_invalid")
            if payload.get("authority") != "none" or payload.get("side_effect_class") != "advisory_only":
                raise MissionTransitionRejected("agent_contribution_must_remain_advisory_only")
            summary = self._require_text(payload, "summary")
            usage_tokens = payload.get("usage_tokens", 0)
            provider_calls = payload.get("provider_calls", 1)
            if (
                isinstance(usage_tokens, bool) or not isinstance(usage_tokens, int)
                or usage_tokens < 0 or usage_tokens > int(agent.get("estimated_tokens", 0))
            ):
                raise MissionTransitionRejected("agent_actual_usage_exceeds_reserved_tokens")
            if (
                isinstance(provider_calls, bool) or not isinstance(provider_calls, int)
                or provider_calls < 0 or provider_calls > 12
            ):
                raise MissionTransitionRejected("agent_provider_call_usage_invalid")
            token_breakdown = self._optional_token_breakdown(payload, usage_tokens)
            if int(budget.get("tokens_used", 0)) + usage_tokens > int(budget.get("max_tokens") or 10**12):
                raise MissionTransitionRejected("mission_token_budget_would_be_exceeded")
            if int(budget.get("provider_calls", 0)) + provider_calls > int(budget.get("max_provider_calls") or 10**12):
                raise MissionTransitionRejected("mission_provider_call_budget_would_be_exceeded")
            cost_usd = payload.get("cost_usd", 0.0)
            if not _is_finite_non_negative_number(cost_usd):
                raise MissionTransitionRejected("provider_cost_invalid")
            if not _is_finite_non_negative_number(budget.get("cost_usd", 0.0)):
                raise MissionTransitionRejected("mission_cost_budget_invalid")
            if budget.get("max_cost_usd") is not None and not _is_finite_non_negative_number(budget.get("max_cost_usd")):
                raise MissionTransitionRejected("mission_cost_budget_invalid")
            if budget.get("max_cost_usd") is not None and (
                float(budget.get("cost_usd", 0.0)) + float(cost_usd)
                > float(budget["max_cost_usd"])
            ):
                raise MissionTransitionRejected("mission_cost_budget_would_be_exceeded")
            def _agent_texts(key: str, count: int, width: int) -> list[str]:
                values = payload.get(key) or []
                if not isinstance(values, list):
                    return []
                return [str(value).strip()[:width] for value in values[:count] if str(value).strip()]
            agent["contribution"] = {
                "status": contribution_status,
                "summary": summary[:2000],
                "findings": _agent_texts("findings", 8, 500),
                "recommendations": _agent_texts("recommendations", 6, 500),
                "limitations": _agent_texts("limitations", 6, 300),
                "evidence": [
                    {
                        "ref": str(item.get("ref") or "")[:500],
                        "title": str(item.get("title") or "")[:200],
                        "url": str(item.get("url") or "")[:1000],
                        "snippet_sha256": str(item.get("snippet_sha256") or "")[:64],
                    }
                    for item in (payload.get("evidence") or [])[:8]
                    if isinstance(item, Mapping) and item.get("ref")
                ],
                "confidence": float(payload["confidence"]) if payload.get("confidence") is not None else None,
                "usage_tokens": usage_tokens,
                "provider_calls": provider_calls,
                "execution_provenance": str(payload.get("execution_provenance") or "")[:64],
                "adapter_invoked": payload.get("adapter_invoked") is True,
                "execution_attempt_id": str(payload.get("execution_attempt_id") or "")[:120],
                "authority": "none",
                "side_effect_class": "advisory_only",
                "native_side_effect_class": str(payload.get("native_side_effect_class") or "")[:64],
                "source_provider": str(payload.get("source_provider") or "")[:120],
                "source_model": str(payload.get("source_model") or "")[:160],
                "model_independence_verified": payload.get("model_independence_verified") is True,
                "review_result": normalize_review_result(payload.get("review_result")),
                **(token_breakdown or {}),
                "recorded_at": str(payload.get("recorded_at") or "")[:64],
                "authority": "none",
                "side_effect_class": "advisory_only",
            }
            # The shared provider-usage accounting block below charges this event once.
            event_task_id = str(agent["task_id"])
            task_result = task_results.setdefault(event_task_id, {})
            contributions = task_result.setdefault("agent_contributions", [])
            # Match the mission-wide lifetime agent cap. Agents may run in
            # sequential waves, so the per-task active-agent cap is not a
            # valid lifetime contribution limit.
            if len(contributions) >= 8:
                raise MissionTransitionRejected("task_agent_contribution_limit_exceeded")
            contributions.append({
                "agent_id": agent_id,
                "engine_id": command.actor_id,
                "capability": agent.get("capability"),
                "status": contribution_status,
                "summary": summary[:500],
                "evidence_refs": [
                    item["ref"] for item in agent["contribution"]["evidence"]
                ][:3],
                "execution_provenance": agent["contribution"]["execution_provenance"],
                "adapter_invoked": agent["contribution"]["adapter_invoked"],
                "execution_attempt_id": agent["contribution"]["execution_attempt_id"],
                "recorded_at": str(payload.get("recorded_at") or "")[:64],
                "authority": "none",
                "side_effect_class": "advisory_only",
            })
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.question.asked":
            self._require_active(current.status)
            if command.actor_type != "engine":
                raise MissionTransitionRejected("engine_question_requires_engine_actor")
            if command.recipient_type != "engine":
                raise MissionTransitionRejected("engine_question_requires_engine_recipient")
            if not command.message_id:
                raise MissionTransitionRejected("engine_question_requires_message_id")
            round_number = int(command.round_number)
            max_rounds = int(budget.get("max_rounds", self.max_reasoning_rounds))
            if round_number < 1 or round_number > min(max_rounds, self.max_reasoning_rounds):
                raise MissionTransitionRejected("reasoning_round_limit_exceeded")
            if round_number > int(state["active_reasoning_round"]) + 1:
                raise MissionTransitionRejected("reasoning_round_sequence_invalid")
            question_task_id = command.task_id
            if question_task_id is not None:
                if question_task_id not in assignments:
                    raise MissionTransitionRejected("question_task_not_assigned")
                if assignments[question_task_id].get("engine_id") != command.actor_id:
                    raise MissionTransitionRejected("question_engine_assignment_mismatch")
            if command.message_id in state["pending_questions"]:
                raise MissionTransitionRejected("duplicate_question_message_id")
            active_round = int(state["active_reasoning_round"])
            if round_number > active_round:
                if any(int(item.get("round", 0)) == active_round for item in state["pending_questions"].values()):
                    raise MissionTransitionRejected("previous_reasoning_round_has_unanswered_questions")
                state["active_reasoning_round"] = round_number
                budget["rounds_used"] = max(int(budget["rounds_used"]), round_number)
            recipient_capability = str(
                payload.get("recipient_capability")
                or (assignments.get(question_task_id) or {}).get("capability")
                or ""
            ).strip()
            if not recipient_capability:
                raise MissionTransitionRejected("question_recipient_capability_required")
            state["pending_questions"][command.message_id] = {
                "from_engine": command.actor_id,
                "to_engine": command.recipient_id,
                "round": round_number,
                "task_id": question_task_id,
                "recipient_capability": recipient_capability,
            }
            event_task_id = question_task_id
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.answer.dispatching":
            self._require_active(current.status)
            if command.actor_type != "engine":
                raise MissionTransitionRejected("engine_answer_dispatch_requires_engine_actor")
            if not command.message_id or command.round_number < 1:
                raise MissionTransitionRejected("engine_answer_dispatch_message_and_round_required")
            in_reply_to = self._require_text(payload, "in_reply_to")
            question = state["pending_questions"].get(in_reply_to)
            if not question:
                raise MissionTransitionRejected("question_not_pending")
            if (
                command.actor_id != question["to_engine"]
                or command.recipient_type != "engine"
                or command.recipient_id != question["from_engine"]
            ):
                raise MissionTransitionRejected("answer_sender_or_recipient_mismatch")
            if (
                command.round_number != int(question["round"])
                or command.round_number != int(state["active_reasoning_round"])
            ):
                raise MissionTransitionRejected("answer_round_not_open")
            event_task_id = question.get("task_id")
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.answer.received":
            self._require_active(current.status)
            if command.actor_type != "engine":
                raise MissionTransitionRejected("engine_answer_requires_engine_actor")
            if not command.message_id or command.round_number < 1:
                raise MissionTransitionRejected("engine_answer_message_and_round_required")
            in_reply_to = self._require_text(payload, "in_reply_to")
            question = state["pending_questions"].get(in_reply_to)
            if not question:
                raise MissionTransitionRejected("question_not_pending")
            if command.actor_id != question["to_engine"] or command.recipient_type != "engine" or command.recipient_id != question["from_engine"]:
                raise MissionTransitionRejected("answer_sender_or_recipient_mismatch")
            if command.round_number != int(question["round"]) or command.round_number != int(state["active_reasoning_round"]):
                raise MissionTransitionRejected("answer_round_not_open")
            state["pending_questions"].pop(in_reply_to, None)
            event_task_id = question.get("task_id")
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.question.reconciled":
            self._require_active(current.status)
            if command.actor_type != "operator" or not str(command.actor_id or "").strip():
                raise MissionTransitionRejected("question_reconciliation_requires_operator")
            question_message_id = self._require_text(payload, "question_message_id")
            question = state["pending_questions"].get(question_message_id)
            if not question:
                raise MissionTransitionRejected("question_not_pending")
            if command.task_id is not None and command.task_id != question.get("task_id"):
                raise MissionTransitionRejected("question_reconciliation_task_mismatch")
            resolution = self._require_text(payload, "resolution")
            if resolution not in {"answered", "abandoned", "timed_out"}:
                raise MissionTransitionRejected("question_reconciliation_resolution_invalid")
            reason = self._require_text(payload, "reason")
            answer = str(payload.get("answer") or "").strip()
            timeout_at = str(payload.get("timeout_at") or "").strip()
            if resolution == "answered" and not answer:
                raise MissionTransitionRejected("question_reconciliation_answer_required")
            if resolution in {"abandoned", "timed_out"}:
                answer = ""
            if resolution == "timed_out" and not timeout_at:
                raise MissionTransitionRejected("question_reconciliation_timeout_required")
            state["pending_questions"].pop(question_message_id, None)
            reconciled = state["reconciled_questions"]
            reconciled.append({
                "question_message_id": question_message_id,
                "task_id": question.get("task_id"),
                "from_engine": question.get("from_engine"),
                "to_engine": question.get("to_engine"),
                "round": int(question.get("round") or 0),
                "resolution": resolution,
                "answer": answer[:4000],
                "reason": reason[:1000],
                "timeout_at": timeout_at[:64] or None,
                "automatic_retry_permitted": False,
                "operator_id": str(command.actor_id)[:128],
            })
            del reconciled[:-20]
            event_task_id = question.get("task_id")
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.challenge.raised":
            self._require_active(current.status)
            if command.actor_type not in {"engine", "operator"}:
                raise MissionTransitionRejected("engine_challenge_actor_invalid")
            if not str(command.actor_id or "").strip():
                raise MissionTransitionRejected("challenge_actor_identity_required")
            challenge_id = self._require_text(payload, "challenge_id")
            claim_id = self._require_text(payload, "claim_id")
            challenge_text = self._require_text(payload, "challenge")
            if command.task_id is None or command.task_id not in task_ids:
                raise MissionTransitionRejected("challenge_task_required")
            if command.actor_type == "engine":
                assignment_engine = str(
                    (assignments.get(command.task_id) or {}).get("engine_id") or ""
                ).strip()
                reviewer_agent_id = str(payload.get("reviewer_agent_id") or "").strip()
                reviewer_agent = (
                    state["agents"].get(reviewer_agent_id)
                    if reviewer_agent_id else None
                )
                is_independent_reviewer = (
                    assignment_engine != command.actor_id
                    and isinstance(reviewer_agent, Mapping)
                    and str(reviewer_agent.get("role") or "").strip().lower() == "reviewer"
                    and str(reviewer_agent.get("task_id") or "") == command.task_id
                    and str(reviewer_agent.get("engine_id") or "").strip() == command.actor_id
                    and str(reviewer_agent.get("status") or "") in {"running", "completed"}
                )
                if assignment_engine != command.actor_id and not is_independent_reviewer:
                    raise MissionTransitionRejected("challenge_engine_assignment_mismatch")
            else:
                reviewer_agent_id = ""
                is_independent_reviewer = False
            challenges = state.setdefault("collaboration_challenges", [])
            if any(str(item.get("challenge_id") or "") == challenge_id for item in challenges):
                raise MissionTransitionRejected("challenge_id_already_recorded")
            if len(challenges) >= 25:
                raise MissionTransitionRejected("mission_challenge_limit_exceeded")
            if sum(
                1 for item in challenges if item.get("task_id") == command.task_id
            ) >= 5:
                raise MissionTransitionRejected("task_challenge_limit_exceeded")
            if command.actor_type == "engine" and sum(
                1 for item in challenges if item.get("challenger_engine") == command.actor_id
            ) >= 10:
                raise MissionTransitionRejected("engine_challenge_limit_exceeded")
            evidence_refs: list[str] = []
            reviewer_persisted_refs: set[str] = set()
            if is_independent_reviewer:
                contribution = reviewer_agent.get("contribution")
                if (
                    not isinstance(contribution, Mapping)
                    or contribution.get("status") != "completed"
                ):
                    raise MissionTransitionRejected("reviewer_challenge_requires_persisted_execution")
                reviewer_persisted_refs = {
                    str(entry.get("ref") or "").strip()
                    for entry in (contribution.get("evidence") or [])
                    if isinstance(entry, Mapping) and str(entry.get("ref") or "").strip()
                }
            for item in command.evidence_refs:
                ref = str(item.get("ref") or "").strip()
                if not ref:
                    continue
                if is_independent_reviewer and ref not in reviewer_persisted_refs:
                    raise MissionTransitionRejected("reviewer_challenge_evidence_not_persisted")
                self._record_evidence_ref(
                    state,
                    ref=ref,
                    source_engine=command.actor_id if command.actor_type == "engine" else "",
                    source_actor_id=command.actor_id,
                    source_actor_type=command.actor_type,
                    task_id=command.task_id,
                    context="challenge",
                )
                if ref[:200] not in evidence_refs:
                    evidence_refs.append(ref[:200])
            if not evidence_refs:
                raise MissionTransitionRejected("challenge_evidence_required")
            challenges.append({
                "challenge_id": challenge_id[:128],
                "claim_id": claim_id[:128],
                "task_id": command.task_id,
                "challenger_engine": command.actor_id[:128] if command.actor_type == "engine" else None,
                "challenger_actor_id": command.actor_id[:128],
                "challenger_actor_type": command.actor_type,
                "challenge": challenge_text[:2000],
                "evidence_refs": evidence_refs[:5],
                "round": int(command.round_number),
                "recorded_at": str(payload.get("recorded_at") or "")[:64],
                "provenance": (
                    "independent_reviewer_attested"
                    if is_independent_reviewer
                    else "engine_attested" if command.actor_type == "engine"
                    else "operator_attested"
                ),
                "reviewer_agent_id": reviewer_agent_id or None,
                "status": "open",
                "authority": "none",
                "side_effect_class": "advisory_only",
            })
            event_task_id = command.task_id
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.evidence.submitted":
            self._require_active(current.status)
            if command.actor_type != "engine":
                raise MissionTransitionRejected("evidence_submission_requires_engine_actor")
            if not command.evidence_refs:
                raise MissionTransitionRejected("evidence_references_required")
            if command.task_id and command.task_id not in task_ids:
                raise MissionTransitionRejected("evidence_task_not_in_mission")
            if command.task_id and command.actor_type == "engine":
                assignment = assignments.get(command.task_id) or {}
                assigned_engine = assignment.get("engine_id")
                is_pending_collaborator = any(
                    item.get("task_id") == command.task_id and item.get("to_engine") == command.actor_id
                    for item in state["pending_questions"].values()
                    if isinstance(item, Mapping)
                )
                if command.actor_id != assigned_engine and not is_pending_collaborator:
                    raise MissionTransitionRejected("evidence_engine_not_authorized_for_task")
            known = {
                (str(item.get("ref")), item.get("task_id"))
                for item in state["evidence_refs"] if isinstance(item, Mapping)
            }
            for item in command.evidence_refs:
                ref = str(item.get("ref") or "").strip()
                if not ref:
                    raise MissionTransitionRejected("evidence_reference_id_required")
                evidence_key = (ref, command.task_id)
                if evidence_key not in known:
                    if len(state["evidence_refs"]) >= 50:
                        raise MissionTransitionRejected("mission_evidence_reference_limit_exceeded")
                    state["evidence_refs"].append({
                        "ref": ref[:300],
                        "source_engine": command.actor_id[:128],
                        "task_id": command.task_id,
                        "snippet_sha256": str(item.get("snippet_sha256") or "")[:64],
                    })
                    known.add(evidence_key)
            if command.task_id in task_results:
                task_results[command.task_id]["evidence_refs"] = [
                    str(item.get("ref"))[:300]
                    for item in state["evidence_refs"]
                    if isinstance(item, Mapping)
                    and item.get("ref")
                    and item.get("task_id") == command.task_id
                ][:3]
            event_task_id = command.task_id
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.disagreement.detected":
            self._require_active(current.status)
            if command.actor_type not in {"engine", "director", "operator"}:
                raise MissionTransitionRejected("disagreement_detection_actor_invalid")
            if not str(command.actor_id or "").strip():
                raise MissionTransitionRejected("disagreement_detection_actor_identity_required")
            disagreement_id = self._require_text(payload, "disagreement_id")
            summary = self._require_text(payload, "summary")
            if command.task_id is not None and command.task_id not in task_ids:
                raise MissionTransitionRejected("disagreement_task_not_in_mission")
            if command.actor_type == "engine" and command.task_id is not None:
                if assignments.get(command.task_id, {}).get("engine_id") != command.actor_id:
                    raise MissionTransitionRejected("disagreement_engine_assignment_mismatch")
            claim_ids_raw = payload.get("claim_ids") or []
            if not isinstance(claim_ids_raw, (list, tuple)):
                raise MissionTransitionRejected("disagreement_claim_ids_invalid")
            claim_ids = [
                str(item).strip()[:128]
                for item in claim_ids_raw
                if str(item).strip()
            ]
            if len(claim_ids) > 5:
                raise MissionTransitionRejected("disagreement_claim_limit_exceeded")
            positions_raw = payload.get("positions")
            positions: dict[str, dict[str, Any]] = {}
            evidence_refs: list[str] = []
            if positions_raw is not None:
                if not isinstance(positions_raw, Mapping) or not positions_raw:
                    raise MissionTransitionRejected("disagreement_positions_invalid")
                if len(positions_raw) > 4:
                    raise MissionTransitionRejected("disagreement_position_limit_exceeded")
                if len(positions_raw) < 2:
                    raise MissionTransitionRejected("disagreement_requires_multiple_engine_positions")
                if not claim_ids:
                    raise MissionTransitionRejected("disagreement_claim_ids_required")
                if command.actor_type == "engine" and command.task_id is None:
                    raise MissionTransitionRejected("structured_engine_disagreement_task_required")
                known_engines = self._collaboration_engine_ids(state, command.task_id)
                if command.actor_type == "engine" and command.actor_id not in positions_raw:
                    raise MissionTransitionRejected("disagreement_engine_position_required")
                for engine_id, position in positions_raw.items():
                    engine_key = str(engine_id or "").strip()
                    if not engine_key or not isinstance(position, Mapping):
                        raise MissionTransitionRejected("disagreement_position_invalid")
                    if engine_key not in known_engines:
                        raise MissionTransitionRejected("disagreement_position_engine_not_in_scope")
                    position_text = str(position.get("position") or "").strip()
                    if not position_text:
                        raise MissionTransitionRejected("disagreement_position_text_required")
                    refs_raw = position.get("evidence_refs") or []
                    if not isinstance(refs_raw, (list, tuple)):
                        raise MissionTransitionRejected("disagreement_position_evidence_invalid")
                    refs = [
                        str(ref).strip()[:200]
                        for ref in refs_raw
                        if str(ref).strip()
                    ]
                    if not refs:
                        raise MissionTransitionRejected("disagreement_position_evidence_required")
                    if len(refs) > 5:
                        raise MissionTransitionRejected("disagreement_position_evidence_limit_exceeded")
                    for ref in refs:
                        self._record_evidence_ref(
                            state,
                            ref=ref,
                            source_engine=(
                                engine_key
                                if command.actor_type == "engine" and engine_key == command.actor_id
                                else ""
                            ),
                            source_actor_id=command.actor_id,
                            source_actor_type=command.actor_type,
                            asserted_source_engine=engine_key,
                            task_id=command.task_id,
                            context="disagreement_position",
                        )
                        if ref not in evidence_refs:
                            evidence_refs.append(ref)
                    positions[engine_key[:128]] = {
                        "position": position_text[:2000],
                        "evidence_refs": refs,
                        "reported_by": command.actor_id[:128],
                        "reported_by_type": command.actor_type,
                    }
            for item in command.evidence_refs:
                ref = str(item.get("ref") or "").strip()
                if not ref:
                    continue
                self._record_evidence_ref(
                    state,
                    ref=ref,
                    source_engine=command.actor_id if command.actor_type == "engine" else "",
                    source_actor_id=command.actor_id,
                    source_actor_type=command.actor_type,
                    task_id=command.task_id,
                    context="disagreement",
                )
                if ref[:200] not in evidence_refs:
                    evidence_refs.append(ref[:200])
            disagreements = state.setdefault("collaboration_disagreements", [])
            if any(str(item.get("disagreement_id") or "") == disagreement_id for item in disagreements):
                raise MissionTransitionRejected("disagreement_id_already_recorded")
            if disagreement_id not in unresolved:
                if len(unresolved) >= 25:
                    raise MissionTransitionRejected("mission_disagreement_limit_exceeded")
                unresolved.append(disagreement_id)
            if command.task_id is not None and sum(
                1 for item in disagreements if item.get("task_id") == command.task_id
            ) >= 5:
                raise MissionTransitionRejected("task_disagreement_limit_exceeded")
            disagreements.append({
                "disagreement_id": disagreement_id[:128],
                "summary": summary[:2000],
                "claim_ids": claim_ids,
                "positions": positions,
                "task_id": command.task_id,
                "detected_by": command.actor_id[:128],
                "detected_by_type": command.actor_type,
                "evidence_refs": evidence_refs[:8],
                "round": int(command.round_number),
                "recorded_at": str(payload.get("recorded_at") or "")[:64],
                "provenance": "structured" if positions else "legacy_unstructured",
                "attestation_provenance": (
                    f"{command.actor_type}_attested" if positions else "legacy_unstructured"
                ),
                "status": "open",
                "authority": "none",
                "side_effect_class": "advisory_only",
            })
            del disagreements[:-50]
            event_task_id = command.task_id
            next_status, next_phase = "running", "collaboration"

        elif event_type == "engine.disagreement.resolved":
            if command.actor_type not in {"director", "operator"}:
                raise MissionTransitionRejected("disagreement_resolution_requires_director_or_operator")
            if not str(command.actor_id or "").strip():
                raise MissionTransitionRejected("disagreement_resolution_actor_identity_required")
            disagreement_id = self._require_text(payload, "disagreement_id")
            resolution = self._require_text(payload, "resolution")
            if disagreement_id not in unresolved:
                raise MissionTransitionRejected("disagreement_not_open")
            unresolved.remove(disagreement_id)
            resolved_at = str(payload.get("resolved_at") or "")[:64]
            record = next(
                (
                    item
                    for item in (state.get("collaboration_disagreements") or [])
                    if item.get("disagreement_id") == disagreement_id
                ),
                None,
            )
            if record is not None:
                record["status"] = "resolved"
                record["resolution"] = resolution[:4000]
                record["resolved_by"] = command.actor_id[:128]
                record["resolved_by_type"] = command.actor_type
                record["resolved_at"] = resolved_at
                record["resolution_provenance"] = "operator_or_director_attested"
            resolved = state.setdefault("resolved_disagreements", [])
            resolved.append({
                "disagreement_id": disagreement_id[:128],
                "resolution": resolution[:4000],
                "resolved_by": command.actor_id[:128],
                "resolved_by_type": command.actor_type,
                "resolved_at": resolved_at,
                "resolution_provenance": "operator_or_director_attested",
                "structured": record is not None,
                "authority": "none",
                "side_effect_class": "advisory_only",
            })
            del resolved[:-25]
            event_task_id = command.task_id
            next_phase = "synthesis"

        elif event_type == "engine.call.completed":
            self._require_active(current.status)
            if command.actor_type not in {"system", "director"}:
                raise MissionTransitionRejected("provider_usage_requires_system_actor")
            usage = payload.get("usage_tokens", 0)
            calls = payload.get("provider_calls", 1)
            cost_usd = payload.get("cost_usd", 0.0)
            if isinstance(usage, bool) or not isinstance(usage, int) or usage < 0 or isinstance(calls, bool) or not isinstance(calls, int) or calls < 0:
                raise MissionTransitionRejected("provider_usage_invalid")
            if not _is_finite_non_negative_number(cost_usd):
                raise MissionTransitionRejected("provider_cost_invalid")
            if not _is_finite_non_negative_number(budget.get("cost_usd", 0.0)):
                raise MissionTransitionRejected("mission_cost_budget_invalid")
            if budget.get("max_cost_usd") is not None and not _is_finite_non_negative_number(budget.get("max_cost_usd")):
                raise MissionTransitionRejected("mission_cost_budget_invalid")
            token_breakdown = self._optional_token_breakdown(payload, usage)
            if token_breakdown:
                for key, value in token_breakdown.items():
                    budget[key] = int(budget.get(key, 0)) + value
            budget["tokens_used"] = int(budget["tokens_used"]) + usage
            budget["provider_calls"] = int(budget["provider_calls"]) + calls
            budget["cost_usd"] = float(budget.get("cost_usd", 0.0)) + float(cost_usd)
            max_tokens = budget.get("max_tokens")
            max_calls = budget.get("max_provider_calls")
            max_cost_usd = budget.get("max_cost_usd")
            token_or_call_exhausted = (
                (max_tokens is not None and budget["tokens_used"] >= int(max_tokens))
                or (max_calls is not None and budget["provider_calls"] >= int(max_calls))
            )
            cost_exhausted = (
                max_cost_usd is not None
                and float(budget["cost_usd"]) >= float(max_cost_usd)
            )
            if token_or_call_exhausted or cost_exhausted:
                budget["exhausted"] = True
                budget["exhaustion_reason"] = (
                    "mission_cost_ceiling_reached"
                    if cost_exhausted and not token_or_call_exhausted
                    else "mission_resource_ceiling_reached"
                )
                next_status, next_phase = "awaiting_review", "review"

        elif event_type == "mission.awaiting_review":
            if command.actor_type not in {"director", "system"} or current.status not in {"admitted", "running"}:
                raise MissionTransitionRejected("mission_review_transition_not_authorized")
            next_status, next_phase = "awaiting_review", "review"

        elif event_type == "mission.paused":
            if command.actor_type not in {"director", "operator", "system"}:
                raise MissionTransitionRejected("mission_pause_actor_invalid")
            next_status, next_phase = "paused", "recovery"

        elif event_type == "mission.resumed":
            if command.actor_type not in {"operator", "system"}:
                raise MissionTransitionRejected("mission_resume_requires_operator_or_system")
            if current.status not in {"paused", "needs_reconciliation", "awaiting_review"}:
                raise MissionTransitionRejected("mission_not_resumable")
            if budget.get("exhausted"):
                raise MissionTransitionRejected("mission_budget_exhausted")
            next_status, next_phase = "running", "delegation"

        elif event_type == "mission.completed":
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("mission_completion_requires_director_or_system")
            if not task_ids or any(task_status.get(task_id) != "verified" for task_id in task_ids):
                raise MissionTransitionRejected("mission_tasks_not_all_verified")
            if unresolved or pending_handoffs or state["pending_questions"]:
                raise MissionTransitionRejected("mission_has_unresolved_collaboration")
            open_challenges = [
                item for item in (state.get("collaboration_challenges") or [])
                if isinstance(item, Mapping)
                and (str(item.get("status") or "open") == "open")
            ]
            if open_challenges:
                raise MissionTransitionRejected("mission_has_open_challenges")
            if any(
                item.get("status") in {"spawned", "running", "outcome_unknown"}
                for item in state["agents"].values()
            ):
                raise MissionTransitionRejected("mission_has_active_agents")
            next_status, next_phase = "completed", "completed"

        elif event_type == "mission.partial":
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("mission_partial_requires_director_or_system")
            self._require_text(payload, "reason")
            next_status, next_phase = "partial", "review"

        elif event_type == "mission.failed":
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("mission_failure_actor_invalid")
            reason = self._require_text(payload, "reason")
            for agent in state["agents"].values():
                if agent.get("status") in {"spawned", "running"}:
                    agent["status"] = "terminated"
                    agent["reason"] = "Mission failed: " + reason[:900]
            next_status, next_phase = "failed", "recovery"

        elif event_type == "mission.cancelled":
            if command.actor_type not in {"operator", "system"}:
                raise MissionTransitionRejected("mission_cancellation_requires_operator_or_system")
            reason = self._require_text(payload, "reason")
            for agent in state["agents"].values():
                if agent.get("status") in {"spawned", "running", "outcome_unknown"}:
                    agent["status"] = "terminated"
                    agent["reason"] = "Mission cancelled: " + reason[:900]
            next_status, next_phase = "cancelled", "recovery"

        elif event_type == "mission.needs_reconciliation":
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("mission_reconciliation_actor_invalid")
            self._require_text(payload, "reason")
            next_status, next_phase = "needs_reconciliation", "recovery"

        elif event_type == PUBLICATION_RECEIPT_EVENT:
            if command.actor_type not in {"director", "system"}:
                raise MissionTransitionRejected("publication_receipt_actor_invalid")
            if command.task_id is not None:
                raise MissionTransitionRejected("publication_receipt_task_scope_invalid")
            receipt = validate_publication_receipt(
                payload,
                mission_id=current.mission_id,
                workspace_id=current.workspace_id,
            )
            existing_receipts = state.get("publication_receipts")
            if not isinstance(existing_receipts, list):
                existing_receipts = []
            # Never let a stale admission overwrite a settled outcome: a
            # queued re-record after published would erase real evidence.
            try:
                guard_publication_receipt_transition(existing_receipts, receipt)
            except PublicationReceiptTransitionError as exc:
                raise MissionTransitionRejected(str(exc)) from exc
            state["publication_receipts"] = merge_publication_receipts(
                existing_receipts, receipt
            )
            # A publication receipt is evidence about a side effect, not a
            # mission transition and never a task execution or verification.
            next_status, next_phase = current.status, current.phase

        else:
            raise MissionTransitionRejected(f"unsupported_mission_event:{event_type}")

        # Persist provider usage in the same durable event as the engine
        # result. A separate usage event could fail after task completion and
        # leave a completed task with an uncharged mission budget.
        usage_keys = {"usage_tokens", "provider_calls"}
        if usage_keys.intersection(payload) and event_type != "engine.call.completed":
            if event_type not in {
                "task.completed", "task.failed", "task.blocked", "engine.answer.received",
                "agent.contribution.recorded"
            }:
                raise MissionTransitionRejected("provider_usage_event_type_invalid")
            if not usage_keys.issubset(payload):
                raise MissionTransitionRejected("provider_usage_contract_incomplete")
            usage = payload["usage_tokens"]
            calls = payload["provider_calls"]
            cost_usd = payload.get("cost_usd", 0.0)
            if (
                isinstance(usage, bool) or not isinstance(usage, int) or usage < 0
                or isinstance(calls, bool) or not isinstance(calls, int) or not 1 <= calls <= 12
            ):
                raise MissionTransitionRejected("provider_usage_invalid")
            if not _is_finite_non_negative_number(cost_usd):
                raise MissionTransitionRejected("provider_cost_invalid")
            if not _is_finite_non_negative_number(budget.get("cost_usd", 0.0)):
                raise MissionTransitionRejected("mission_cost_budget_invalid")
            if budget.get("max_cost_usd") is not None and not _is_finite_non_negative_number(budget.get("max_cost_usd")):
                raise MissionTransitionRejected("mission_cost_budget_invalid")
            token_breakdown = self._optional_token_breakdown(payload, usage)
            if token_breakdown:
                for key, value in token_breakdown.items():
                    budget[key] = int(budget.get(key, 0)) + value
            budget["tokens_used"] = int(budget["tokens_used"]) + usage
            budget["provider_calls"] = int(budget["provider_calls"]) + calls
            budget["cost_usd"] = float(budget.get("cost_usd", 0.0)) + float(cost_usd)
            max_tokens = budget.get("max_tokens")
            max_calls = budget.get("max_provider_calls")
            max_cost_usd = budget.get("max_cost_usd")
            token_or_call_exhausted = (
                (max_tokens is not None and budget["tokens_used"] >= int(max_tokens))
                or (max_calls is not None and budget["provider_calls"] >= int(max_calls))
            )
            cost_exhausted = (
                max_cost_usd is not None
                and float(budget["cost_usd"]) >= float(max_cost_usd)
            )
            if token_or_call_exhausted or cost_exhausted:
                budget["exhausted"] = True
                budget["exhaustion_reason"] = (
                    "mission_cost_ceiling_reached"
                    if cost_exhausted and not token_or_call_exhausted
                    else "mission_resource_ceiling_reached"
                )
                next_status, next_phase = "awaiting_review", "review"

        if next_status not in MISSION_STATUSES or next_phase not in MISSION_PHASES:
            raise MissionTransitionRejected("mission_transition_target_invalid")
        if not self._status_transition_allowed(current.status, next_status):
            raise MissionTransitionRejected(f"mission_status_transition_invalid:{current.status}->{next_status}")

        canonical = {
            "mission_id": current.mission_id,
            "scope_type": current.scope_type,
            "workspace_id": current.workspace_id,
            "expected_version": current.version,
            "event_type": command.event_type,
            "idempotency_key": command.idempotency_key,
            "actor_type": command.actor_type,
            "actor_id": command.actor_id,
            "recipient_type": command.recipient_type,
            "recipient_id": command.recipient_id,
            "task_id": event_task_id,
            "message_id": command.message_id,
            "thread_id": command.thread_id,
            "round_number": command.round_number,
            "correlation_id": command.correlation_id,
            "payload": payload,
            "evidence_refs": list(command.evidence_refs),
            "task_sync": dict(command.task_sync) if command.task_sync else None,
            "status": next_status,
            "phase": next_phase,
            "state_snapshot": state,
        }
        # A publication receipt is metadata-only and is appended after the
        # state it observes, so its retry fingerprint must bind the receipt
        # identity and payload rather than the now-changed surrounding state.
        fingerprint_material = canonical
        if event_type == PUBLICATION_RECEIPT_EVENT:
            fingerprint_material = {
                key: value for key, value in canonical.items()
                if key not in {"state_snapshot", "expected_version"}
            }
        fingerprint = hashlib.sha256(
            json.dumps(
                fingerprint_material, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()

        event = MissionEventWrite(
            scope_type=current.scope_type,
            workspace_id=current.workspace_id,
            mission_id=current.mission_id,
            expected_version=current.version,
            idempotency_key=command.idempotency_key,
            request_fingerprint=fingerprint,
            event_type=command.event_type,
            actor_type=command.actor_type,
            actor_id=command.actor_id,
            recipient_type=command.recipient_type,
            recipient_id=command.recipient_id,
            task_id=event_task_id,
            message_id=command.message_id,
            thread_id=command.thread_id,
            round_number=command.round_number,
            correlation_id=command.correlation_id,
            payload=payload,
            evidence_refs=tuple(command.evidence_refs),
            status=next_status,
            phase=next_phase,
            state_snapshot=state,
            task_sync=dict(command.task_sync) if command.task_sync else None,
        )
        next_snapshot = MissionRuntimeSnapshot(
            mission_id=current.mission_id,
            scope_type=current.scope_type,
            workspace_id=current.workspace_id,
            version=current.version + 1,
            status=next_status,
            phase=next_phase,
            plan_id=current.plan_id,
            task_ids=tuple(current.task_ids),
            state_snapshot=state,
        )
        return MissionTransition(event=event, next_snapshot=next_snapshot)

    @staticmethod
    def _persisted_event_matches_command(
        event: Mapping[str, Any], command: MissionEventCommand
    ) -> bool:
        """Compare stable caller-supplied identity before accepting an event replay."""
        expected = {
            "event_type": command.event_type,
            "idempotency_key": command.idempotency_key,
            "actor_type": command.actor_type,
            "actor_id": command.actor_id,
            "recipient_type": command.recipient_type,
            "recipient_id": command.recipient_id,
            "task_id": command.task_id,
            "message_id": command.message_id,
            "thread_id": command.thread_id,
            "round_number": command.round_number,
            "correlation_id": command.correlation_id,
            "payload": dict(command.payload or {}),
            "evidence_refs": list(command.evidence_refs or ()),
        }
        for key, value in expected.items():
            actual = event.get(key)
            if key == "payload":
                actual = dict(actual or {})
            elif key == "evidence_refs":
                actual = list(actual or [])
            if actual != value:
                return False
        return True

    async def _load_idempotent_replay(
        self,
        store: MissionRuntimeStore,
        current: MissionRuntimeSnapshot,
        command: MissionEventCommand,
    ) -> MissionRuntimeSnapshot | None:
        # Event lookup is scoped to the canonical mission and task. It must run
        # before transition validation: an exact retry may now violate a
        # one-time invariant (for example, a question message ID is pending).
        lookup = getattr(store, "find_event", None)
        if not command.task_id or not callable(lookup):
            return None
        existing = await lookup(
            mission_id=current.mission_id,
            scope_type=current.scope_type,
            workspace_id=current.workspace_id,
            idempotency_key=command.idempotency_key,
            event_type=command.event_type,
            task_id=command.task_id,
        )
        if not existing:
            return None
        if not self._persisted_event_matches_command(existing, command):
            raise MissionRuntimeConflict("mission_event_idempotency_conflict")
        # A replayed start claim is deliberately not success: callers use that
        # signal to stop before invoking an adapter a second time.
        if command.event_type == "task.started":
            raise MissionRuntimeConflict("task_start_claim_already_committed")
        row = await store.get_mission(
            mission_id=current.mission_id,
            scope_type=current.scope_type,
            workspace_id=current.workspace_id,
        )
        if not row:
            raise MissionRuntimeConflict("mission_state_missing_after_event_replay")
        if (
            row.get("scope_type") != current.scope_type
            or row.get("workspace_id") != current.workspace_id
        ):
            raise MissionRuntimeConflict("mission_scope_mismatch_after_event_replay")
        return MissionRuntimeSnapshot.from_row(row)

    async def commit(
        self,
        store: MissionRuntimeStore,
        current: MissionRuntimeSnapshot,
        command: MissionEventCommand,
    ) -> MissionRuntimeSnapshot:
        snapshot, _ = await self.commit_with_replay(store, current, command)
        return snapshot

    async def commit_with_replay(
        self,
        store: MissionRuntimeStore,
        current: MissionRuntimeSnapshot,
        command: MissionEventCommand,
    ) -> tuple[MissionRuntimeSnapshot, bool]:
        replay = await self._load_idempotent_replay(store, current, command)
        if replay is not None:
            return replay, True
        transition = self.prepare(current, command)
        result = await store.append_event(transition.event)
        if not result:
            raise MissionRuntimeConflict("mission_event_write_not_acknowledged")
        if result.get("error"):
            raise MissionRuntimeConflict(str(result["error"]))
        if result.get("replayed"):
            # A replayed start event proves that the attempt claim already exists.
            # It must never be interpreted as permission to invoke the adapter again.
            if command.event_type == "task.started":
                raise MissionRuntimeConflict("task_start_claim_already_committed")
            row = await store.get_mission(
                mission_id=current.mission_id,
                scope_type=current.scope_type,
                workspace_id=current.workspace_id,
            )
            if not row:
                raise MissionRuntimeConflict("mission_state_missing_after_event_replay")
            return MissionRuntimeSnapshot.from_row(row), True
        if int(result.get("version", -1)) != transition.next_snapshot.version:
            raise MissionRuntimeConflict("mission_version_acknowledgement_mismatch")
        return transition.next_snapshot, False
