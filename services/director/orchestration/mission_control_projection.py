"""Read-only Phase 7 Mission Control projections.

Every projection is derived from persisted mission state, plan metadata, or
event history. These helpers never mutate state, dispatch work, invoke an
engine, or grant execution authority.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Mapping

_MAX_TASKS = 50
_MAX_ENGINES = 20
_MAX_ITEMS = 20
_MAX_TEXT = 500

_RECOVERY_EVENT_TYPES = frozenset({
    "engine.question.reconciled",
    "mission.needs_reconciliation",
    "task.failed",
    "task.blocked",
    "task.reconciliation.observed",
    "task.recovery.reviewed",
    "worker_wave.reconciliation.requested",
})


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return str(value or "").strip()


def _bounded_text(value: Any, limit: int = _MAX_TEXT) -> str:
    return _text(value)[:limit]


def _safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _progress_view(value: Any, *, status: Any = None) -> dict[str, Any]:
    """Normalize persisted numeric progress and optional richer progress views."""
    progress = _mapping(value)
    percent_value = progress.get("percent") if progress else value
    return {
        "percent": max(0.0, min(100.0, _number(percent_value))),
        "status": _text(progress.get("status")) or _text(status) or "unknown",
        "updated_at": _text(progress.get("updated_at")) or None,
    }


def _engine_status(tasks: list[Mapping[str, Any]]) -> str:
    statuses = {_text(task.get("status")) for task in tasks}
    if statuses & {"failed", "blocked", "cancelled", "ineffective"}:
        return "attention"
    if statuses & {"executing", "running", "started"}:
        return "executing"
    if statuses & {"approval_required", "assigned", "approved", "queued"}:
        return "waiting"
    if tasks and statuses <= {"completed", "verified"}:
        return "complete"
    return "unknown"


def summarize_objective(
    plan: Any,
    *,
    plan_id: str | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """Project the approved plan's objective without exposing provider input."""
    plan = _mapping(plan)
    if not plan:
        return {
            "status": "unavailable",
            "plan_id": _text(plan_id) or None,
            "reason": reason or "plan_not_available",
            "advisory_only": True,
            "execution_authority_granted": False,
        }
    objective = _mapping(plan.get("objective"))
    return {
        "status": "available",
        "plan_id": _text(plan.get("plan_id")) or _text(plan_id) or None,
        "summary": _bounded_text(plan.get("summary")),
        "description": _bounded_text(objective.get("description")),
        "success_criteria": [
            _bounded_text(item, 300)
            for item in (objective.get("success_criteria") or [])[:20]
            if _text(item)
        ],
        "constraints": [
            _bounded_text(item, 300)
            for item in (objective.get("constraints") or [])[:20]
            if _text(item)
        ],
        "revision_version": int(_number(plan.get("revision_version"))),
        "advisory_only": True,
        "execution_authority_granted": False,
    }


def summarize_workspace_objective(
    plan_payload: Any,
    *,
    plan_id: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """Project a workspace-native plan without pretending it is a strategic plan."""
    plan = _mapping(plan_payload)
    if not plan:
        return {
            "status": "unavailable",
            "plan_id": _text(plan_id) or None,
            "reason": reason or "workspace_plan_not_available",
            "advisory_only": True,
            "execution_authority_granted": False,
        }
    objective = _bounded_text(plan.get("objective"), 2000)
    expected_outcome = _bounded_text(plan.get("expected_outcome"), 2000)
    tasks = plan.get("tasks") if isinstance(plan.get("tasks"), list) else []
    criteria: list[str] = []
    for task in tasks[:_MAX_TASKS]:
        for item in (_mapping(task).get("acceptance_criteria") or [])[:20]:
            value = _bounded_text(item, 300)
            if value and value not in criteria and len(criteria) < _MAX_ITEMS:
                criteria.append(value)
    return {
        "status": "available",
        "plan_id": _text(plan_id) or None,
        "summary": objective or expected_outcome,
        "description": objective,
        "expected_outcome": expected_outcome or None,
        "task_count": len(tasks),
        "success_criteria": criteria,
        "constraints": [],
        "revision_version": 1,
        "plan_type": "workspace_native",
        "advisory_only": True,
        "execution_authority_granted": False,
    }


def summarize_mission_admission(
    events: Any,
    *,
    plan_id: str | None = None,
) -> dict[str, Any]:
    """Project the actual admission evidence; never infer approval from mission status."""
    rows = events if isinstance(events, (list, tuple)) else []
    for event in rows:
        event = _mapping(event)
        if _text(event.get("event_type")) != "mission.admitted":
            continue
        payload = _mapping(event.get("payload"))
        decision = _text(payload.get("admission_decision"))
        approval_mode = _text(payload.get("approval_mode"))
        if decision == "auto_admit" and approval_mode == "none":
            policy_revision = payload.get("policy_revision")
            workspace_plan_id = _text(payload.get("plan_id")) or None
            return {
                "admission_type": "workspace_policy",
                "decision": decision,
                "approval_mode": approval_mode,
                "policy_revision": policy_revision,
                "workspace_plan_id": workspace_plan_id,
                "requires_human_approval": False,
                "strategic_plan_approval_required": False,
                "mission_admission_approval_required": False,
                "recommendation_to_strategic_plan": "not_applicable_workspace_native_plan",
                "strategic_plan_to_mission_admission": "auto_admitted_by_workspace_policy",
                "approval_endpoint": None,
                "check_endpoint": None,
                "read_only": True,
                "execution_authority_granted": False,
                "external_action_authority_granted": False,
            }
    return {
        "admission_type": "legacy_or_unclassified",
        "decision": "approval_ledger",
        "approval_mode": "legacy_dual_gate" if plan_id else "unknown",
        "requires_human_approval": True,
        "strategic_plan_approval_required": True,
        "mission_admission_approval_required": True,
        "recommendation_to_strategic_plan": "separate_governed_action",
        "strategic_plan_to_mission_admission": "separate_governed_action",
        "approval_endpoint": "/admission/approvals",
        "check_endpoint": "/admission/check",
        "read_only": True,
        "execution_authority_granted": False,
        "external_action_authority_granted": False,
    }


def summarize_consultations(state: Mapping[str, Any] | None) -> dict[str, Any]:
    """Project per-engine consultation progress and follow-up visibility."""
    state = _mapping(state)
    task_status = _mapping(state.get("task_status"))
    assignments = _mapping(state.get("task_assignments"))
    progress_by_task = _mapping(state.get("engine_progress"))
    agents = _mapping(state.get("agents"))
    task_results = _mapping(state.get("task_results"))
    pending_questions = _mapping(state.get("pending_questions"))
    pending_handoffs = _mapping(state.get("pending_handoffs"))
    challenges = state.get("collaboration_challenges") or []
    task_ids = [_text(value) for value in (state.get("task_ids") or []) if _text(value)]
    if not task_ids:
        task_ids = sorted(set(assignments) | set(progress_by_task))
    task_ids = task_ids[:_MAX_TASKS]

    task_engine: dict[str, str] = {}
    for task_id, assignment in assignments.items():
        engine_id = _text(_mapping(assignment).get("engine_id"))
        if engine_id:
            task_engine[_text(task_id)] = engine_id

    agents_by_engine: Counter[str] = Counter()
    contributions_by_engine: Counter[str] = Counter()
    last_contribution: dict[str, str] = {}
    agent_contribution_fallback: list[tuple[str, str, str]] = []
    for agent_id, agent in agents.items():
        agent = _mapping(agent)
        engine_id = _text(agent.get("engine_id"))
        if not engine_id:
            continue
        agents_by_engine[engine_id] += 1
        contribution = _mapping(agent.get("contribution"))
        if contribution:
            task_id = _text(agent.get("task_id"))
            agent_contribution_fallback.append((task_id, _text(agent_id), engine_id))
            recorded_at = _text(contribution.get("recorded_at"))
            if recorded_at and recorded_at > last_contribution.get(engine_id, ""):
                last_contribution[engine_id] = recorded_at

    # Task-result history is the canonical contribution ledger. Agent records
    # retain the latest contribution too, so count those only as a fallback
    # when an older state snapshot has no matching ledger entry.
    recorded_agent_tasks: set[tuple[str, str]] = set()
    for task_id, result in task_results.items():
        result = _mapping(result)
        for contribution in result.get("agent_contributions") or []:
            contribution = _mapping(contribution)
            engine_id = _text(contribution.get("engine_id"))
            if not engine_id:
                continue
            contributions_by_engine[engine_id] += 1
            agent_id = _text(contribution.get("agent_id"))
            if agent_id:
                recorded_agent_tasks.add((_text(task_id), agent_id))
            recorded_at = _text(contribution.get("recorded_at"))
            if recorded_at and recorded_at > last_contribution.get(engine_id, ""):
                last_contribution[engine_id] = recorded_at

    for task_id, agent_id, engine_id in agent_contribution_fallback:
        if (task_id, agent_id) not in recorded_agent_tasks:
            contributions_by_engine[engine_id] += 1

    questions_by_engine: Counter[str] = Counter()
    for question in pending_questions.values():
        engine_id = _text(_mapping(question).get("to_engine"))
        if engine_id:
            questions_by_engine[engine_id] += 1

    challenges_by_engine: Counter[str] = Counter()
    for challenge in challenges:
        challenge = _mapping(challenge)
        if (_text(challenge.get("status")) or "open") != "open":
            continue
        engine_id = _text(challenge.get("challenger_engine"))
        if engine_id:
            challenges_by_engine[engine_id] += 1

    handoffs_by_engine: Counter[str] = Counter()
    for engine_id in pending_handoffs.values():
        engine_id = _text(engine_id)
        if engine_id:
            handoffs_by_engine[engine_id] += 1

    engine_ids = (
        set(task_engine.values())
        | set(agents_by_engine)
        | set(questions_by_engine)
        | set(challenges_by_engine)
        | set(handoffs_by_engine)
    )
    for key in progress_by_task:
        key = _text(key)
        if key and key not in task_ids and key not in task_engine:
            engine_ids.add(key)

    engines: list[dict[str, Any]] = []
    for engine_id in sorted(engine_ids)[:_MAX_ENGINES]:
        engine_tasks: list[dict[str, Any]] = []
        for task_id in task_ids:
            if task_engine.get(task_id) != engine_id:
                continue
            progress_value = progress_by_task.get(task_id)
            if progress_value is None:
                progress_value = progress_by_task.get(engine_id)
            task_state = _text(task_status.get(task_id)) or "unknown"
            engine_tasks.append({
                "task_id": task_id,
                "status": task_state,
                "progress": _progress_view(progress_value, status=task_state),
            })
        engines.append({
            "engine_id": engine_id,
            "status": _engine_status(engine_tasks),
            "task_count": len(engine_tasks),
            "tasks": engine_tasks[:_MAX_ITEMS],
            "agent_count": agents_by_engine.get(engine_id, 0),
            "contribution_count": contributions_by_engine.get(engine_id, 0),
            "pending_question_count": questions_by_engine.get(engine_id, 0),
            "open_challenge_count": challenges_by_engine.get(engine_id, 0),
            "pending_handoff_count": handoffs_by_engine.get(engine_id, 0),
            "last_contribution_at": last_contribution.get(engine_id) or None,
        })

    return {
        "engine_count": len(engines),
        "engines": engines,
        "pending_handoff_count": sum(handoffs_by_engine.values()),
        "read_only": True,
        "advisory_only": True,
        "execution_authority_granted": False,
    }


def summarize_recommendation(state: Mapping[str, Any] | None) -> dict[str, Any]:
    """Consolidate existing advisory recommendations without creating one."""
    state = _mapping(state)
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(
        *,
        task_id: str,
        agent_id: str,
        engine_id: str,
        value: Any,
        recorded_at: str = "",
        confidence: Any = None,
    ) -> None:
        text = _bounded_text(value)
        if not text:
            return
        key = (task_id, agent_id, text)
        if key in seen:
            return
        seen.add(key)
        items.append({
            "task_id": task_id or None,
            "agent_id": agent_id or None,
            "engine_id": engine_id or None,
            "recommendation": text,
            "recorded_at": recorded_at or None,
            "confidence": confidence,
        })

    for agent_id, agent in _mapping(state.get("agents")).items():
        agent = _mapping(agent)
        contribution = _mapping(agent.get("contribution"))
        for value in contribution.get("recommendations") or []:
            add(
                task_id=_text(agent.get("task_id")),
                agent_id=_text(agent_id),
                engine_id=_text(agent.get("engine_id")),
                value=value,
                recorded_at=_text(contribution.get("recorded_at")),
                confidence=contribution.get("confidence"),
            )

    for task_id, result in _mapping(state.get("task_results")).items():
        result = _mapping(result)
        for contribution in result.get("agent_contributions") or []:
            contribution = _mapping(contribution)
            for value in contribution.get("recommendations") or []:
                add(
                    task_id=_text(task_id),
                    agent_id=_text(contribution.get("agent_id")),
                    engine_id=_text(contribution.get("engine_id")),
                    value=value,
                    recorded_at=_text(contribution.get("recorded_at")),
                    confidence=contribution.get("confidence"),
                )

    return {
        "status": "available" if items else "unavailable",
        "count": len(items),
        "items": items[:_MAX_ITEMS],
        "source": "agent_contributions",
        "advisory_only": True,
        "execution_authority_granted": False,
        "admission_required": True,
        "transition": {
            "recommendation_to_strategic_plan": "separate_governed_action",
            "strategic_plan_to_mission_admission": "separate_governed_action",
        },
    }


def summarize_recovery_history(events: Any) -> dict[str, Any]:
    """Project recovery-related timeline events with retry authority removed."""
    projected: list[dict[str, Any]] = []
    for event in events or []:
        event = _mapping(event)
        event_type = _text(event.get("event_type"))
        if event_type not in _RECOVERY_EVENT_TYPES:
            continue
        payload = _mapping(event.get("payload"))
        reason_codes = payload.get("reason_codes") or []
        projected.append({
            "event_id": _text(event.get("event_id")) or _text(event.get("id")) or None,
            "event_type": event_type,
            "sequence_number": event.get("sequence_number"),
            "task_id": _text(event.get("task_id")) or None,
            "actor_type": _text(event.get("actor_type")) or None,
            "actor_id": _text(event.get("actor_id")) or None,
            "recipient_type": _text(event.get("recipient_type")) or None,
            "recipient_id": _text(event.get("recipient_id")) or None,
            "status": _text(event.get("status")) or None,
            "phase": _text(event.get("phase")) or None,
            "occurred_at": _text(event.get("created_at")) or _text(event.get("occurred_at")) or None,
            "reason_codes": [
                _bounded_text(item, 120) for item in reason_codes if _text(item)
            ][:10],
            "reason": _bounded_text(payload.get("reason"), 300) or None,
            "classification": _text(payload.get("classification")) or None,
            "attempt_id": _text(payload.get("attempt_id")) or None,
            "automatic_retry_permitted": False,
        })

    return {
        "count": len(projected),
        "events": projected[-_MAX_ITEMS:],
        "read_only": True,
        "automatic_retry_permitted": False,
        "execution_authority_granted": False,
    }


def summarize_review_lifecycle(state: Mapping[str, Any] | None) -> dict[str, Any]:
    """Project persisted review/revision evidence without inventing reviewers."""
    state = _mapping(state)
    reviews = _mapping(state.get("task_reviews"))
    revisions = _mapping(state.get("task_revisions"))
    rounds = _mapping(state.get("task_revision_rounds"))
    agents = _mapping(state.get("agents"))
    items: list[dict[str, Any]] = []
    independent_count = 0
    passed_count = 0
    challenged_count = 0
    for task_id, records in reviews.items():
        if not isinstance(records, (list, tuple)) or not records:
            continue
        latest = _mapping(records[-1])
        policy = _mapping(latest.get("policy"))
        reviewer_ids = [
            _text(value) for value in (latest.get("reviewer_agent_ids") or [])
            if _text(value)
        ]
        persisted_reviewers = [
            reviewer_id for reviewer_id in reviewer_ids
            if reviewer_id in agents
        ]
        reviewer_executions: list[dict[str, Any]] = []
        for reviewer_id in persisted_reviewers:
            reviewer_agent = _mapping(agents.get(reviewer_id))
            contribution = _mapping(reviewer_agent.get("contribution"))
            reviewer_executions.append({
                "agent_id": reviewer_id,
                "status": _text(reviewer_agent.get("status")) or None,
                "adapter_invoked": contribution.get("adapter_invoked") is True,
                "execution_provenance": _text(contribution.get("execution_provenance")) or None,
                "execution_attempt_id": _text(contribution.get("execution_attempt_id")) or None,
                "evidence_refs": [
                    _text(ref.get("ref")) for ref in (contribution.get("evidence") or [])[:3]
                    if isinstance(ref, Mapping) and _text(ref.get("ref"))
                ],
            })
        if policy.get("require_independent_reviewer"):
            independent_count += 1
        status = _text(latest.get("status")) or "pending"
        if status == "passed":
            passed_count += 1
        elif status == "challenged":
            challenged_count += 1
        items.append({
            "task_id": _text(task_id),
            "review_round": _safe_int(latest.get("round")),
            "status": status,
            "review_depth": _text(policy.get("depth")) or None,
            "require_independent_reviewer": bool(policy.get("require_independent_reviewer")),
            "max_revision_rounds": _safe_int(policy.get("max_revision_rounds")),
            "revision_rounds_used": _safe_int(_mapping(rounds).get(task_id)),
            "reviewer_agent_ids": reviewer_ids,
            "persisted_reviewer_count": len(persisted_reviewers),
            "persisted_adapter_execution_count": sum(
                1 for item in reviewer_executions if item["adapter_invoked"]
            ),
            "reviewer_executions": reviewer_executions[:3],
            "reviewer_engine": _text(latest.get("reviewer_engine")) or None,
            "reviewer_wave_id": _text(latest.get("reviewer_wave_id")) or None,
            "verdict": _text(latest.get("verdict")) or None,
            "review_result": {
                "verdict": _text(_mapping(latest.get("review_result")).get("verdict")) or None,
                "reviewed_result_digest": _text(
                    _mapping(latest.get("review_result")).get("reviewed_result_digest")
                ) or None,
                "review_round": _safe_int(
                    _mapping(latest.get("review_result")).get("review_round")
                ),
            },
            "reason_codes": [
                _text(value) for value in (latest.get("reason_codes") or [])[:8]
                if _text(value)
            ],
            "evidence_refs": [
                _text(value) for value in (latest.get("evidence_refs") or [])[:5]
                if _text(value)
            ],
            "review_provenance": _text(latest.get("review_provenance")) or None,
            "revisions": [
                {
                    "revision_round": _safe_int(_mapping(item).get("revision_round")),
                    "source_review_round": _safe_int(_mapping(item).get("source_review_round")),
                    "findings": [
                        _bounded_text(value, 300)
                        for value in (_mapping(item).get("findings") or [])[:3]
                        if _bounded_text(value, 300)
                    ],
                }
                for item in (revisions.get(task_id) or [])[:3]
                if isinstance(item, Mapping)
            ],
        })
    return {
        "status": "available" if items else "unavailable",
        "task_count": len(items),
        "independent_review_count": independent_count,
        "passed_count": passed_count,
        "challenged_count": challenged_count,
        "revision_count": sum(
            len(value) for value in revisions.values()
            if isinstance(value, (list, tuple))
        ),
        "items": items[:_MAX_TASKS],
        "authority": "none",
        "side_effect_class": "advisory_only",
        "execution_authority_granted": False,
    }


def summarize_task_graph(snapshot: Any, graph: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Combine mission state with the optional canonical task graph."""
    state = _mapping(getattr(snapshot, "state_snapshot", None))
    graph = _mapping(graph)
    graph_nodes = {
        _text(node.get("task_id")): _mapping(node)
        for node in (graph.get("nodes") or [])
        if isinstance(node, Mapping) and _text(node.get("task_id"))
    }
    task_status = _mapping(state.get("task_status"))
    assignments = _mapping(state.get("task_assignments"))
    progress = _mapping(state.get("engine_progress"))
    agents = _mapping(state.get("agents"))
    task_results = _mapping(state.get("task_results"))
    task_ids = [
        _text(value) for value in (state.get("task_ids") or getattr(snapshot, "task_ids", ()))
        if _text(value)
    ]
    if not task_ids:
        task_ids = sorted(graph_nodes)
    total_node_count = len(task_ids)
    nodes_truncated = total_node_count > _MAX_TASKS
    task_ids = task_ids[:_MAX_TASKS]

    nodes: list[dict[str, Any]] = []
    for task_id in task_ids:
        node = graph_nodes.get(task_id, {})
        assignment = _mapping(assignments.get(task_id))
        result = _mapping(task_results.get(task_id))
        nodes.append({
            "task_id": task_id,
            "status": _text(task_status.get(task_id)) or _text(node.get("status")) or "unknown",
            "description": _bounded_text(node.get("description"), 300) or None,
            "capability": _text(assignment.get("capability")) or _text(node.get("capability")) or None,
            "engine_id": _text(assignment.get("engine_id")) or None,
            "progress": _progress_view(
                progress.get(task_id),
                status=task_status.get(task_id) or node.get("status"),
            ),
            "agent_count": sum(
                1 for agent in agents.values()
                if _text(_mapping(agent).get("task_id")) == task_id
            ),
            "contribution_count": len(result.get("agent_contributions") or []),
            "success_criteria": [
                _bounded_text(item, 300)
                for item in (node.get("success_criteria") or [])[:20]
                if _text(item)
            ],
        })

    edges: list[dict[str, Any]] = []
    for edge in graph.get("edges") or []:
        edge = _mapping(edge)
        prerequisite = _text(edge.get("prerequisite"))
        dependent = _text(edge.get("dependent"))
        if prerequisite and dependent:
            edges.append({
                "prerequisite": prerequisite,
                "dependent": dependent,
                "resolved": bool(edge.get("resolved")),
            })

    edges_truncated = len(edges) > _MAX_TASKS
    return {
        "node_count": len(nodes),
        "total_node_count": total_node_count,
        "edge_count": len(edges),
        "nodes": nodes,
        "edges": edges[:_MAX_TASKS],
        "dependencies_available": bool(graph),
        "source": _text(graph.get("storage_scope")) or "mission_state",
        "truncated": bool(graph.get("truncated")) or nodes_truncated or edges_truncated,
        "read_only": True,
        "execution_authority_granted": False,
    }


def summarize_execution_lifecycle(
    state: Mapping[str, Any] | None,
    events: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Separate request, admission, authorization, execution and evidence.

    Missing stages are reported as ``unavailable``. The projection never
    infers progress from a later stage or from a task status string.
    """
    state = _mapping(state)
    events = list(events or [])

    def stage(record: Any, *, fields: tuple[str, ...]) -> dict[str, Any]:
        record = _mapping(record)
        if not record:
            return {"status": "unavailable", "evidence_refs": [], "fabricated": False}
        return {
            "status": _text(record.get("status")) or "recorded",
            "evidence_refs": [
                _bounded_text(item, 200)
                for item in (record.get("evidence_refs") or [])
                if _text(item)
            ][:20],
            **{name: _text(record.get(name)) or None for name in fields},
            "fabricated": False,
        }

    request = state.get("mission_request") or state.get("request")
    admission = state.get("mission_admission") or state.get("admission_record")
    authorization = state.get("authorization") or state.get("decision")
    execution = state.get("execution") or state.get("action_execution")
    evidence = state.get("verified_outcome") or state.get("outcome_evidence")

    return {
        "stages": {
            "request": stage(request, fields=("request_id", "requested_by")),
            "admission": stage(admission, fields=("admission_id", "mission_id")),
            "authorization": stage(
                authorization, fields=("decision_id", "approved", "source")
            ),
            "execution": stage(
                execution, fields=("intent_id", "execution_id", "status")
            ),
            "evidence": stage(
                evidence, fields=("verified", "outcome", "decision_id", "execution_id")
            ),
        },
        "event_count": len(events),
        "progress_is_never_inferred_from_later_stage": True,
        "read_only": True,
        "execution_authority_granted": False,
    }
