"""Bridge downstream skill inputs that genuinely exist, before planning.

Why this exists
---------------
A Knowledge Base retrieval task followed by a text-drafting task executes as two
waves. The retrieval wave completes and persists its contribution. The drafting
wave then plans alone, and ``SkillComposer`` requires every manifest-required
input that no same-wave producer supplies. ``kdo.skill.content.text_draft``
requires ``topic``, the admitted task payload carries only trusted brand
identity and editorial context (migration 246), and the plan was therefore
blocked with ``required_input_unavailable:topic`` even though the completed
retrieval contribution had already selected that topic.

``wave_advisory.inject_upstream_task_evidence`` cannot fix this: it appends an
evidence block to ``source_material`` *after* planning, so the planner never
sees a topic.

Ordering is not the whole story. The proposal path already maps the objective to
a topic (``scheduled_mission_processor`` sets ``inputs_preview.topic =
objective[:300]`` and ``scheduled_mission_admission`` normalises it), yet the
canonical payload still had none, because the admission RPC
(``migrations/246_director_admission_brand_editorial_context.sql``) rebuilds
``inputs_preview`` from the tenant-scoped brand row and copies only
``brand_id``/``brand_slug``/``brand_name``/``audience``/``voice``. The objective
survives only as ``description`` free text. That is deliberate: an objective is
an instruction, not a subject, so the canonical preview must not carry it as
``topic``.

This module derives only inputs that genuinely exist and carries the provenance
of every value:

* ``upstream_knowledge_base_contribution`` - the ``KB_TOPIC:`` contract line the
  brand Knowledge Base adapter emits, read from a completed/partial upstream
  dependency contribution bound to the exact ``knowledge_base`` /
  ``knowledge.retrieve_brand_material`` specialist;
* ``admitted_task_topic`` - an explicit structured ``topic`` already present on
  the admitted task payload, used only when the dispatch inputs lost it.

It deliberately does not derive a topic from free text. A task ``title``,
``description``, composed objective or the mission's scheduled-post caption is
an instruction, not a subject; promoting one to ``topic`` would fabricate the
exact value the planner is supposed to withhold. Nothing here reaches a network
or a research capability, retries an ``outcome_unknown`` /
``needs_reconciliation`` upstream, grants execution authority or publishes.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

BRIDGE_SCHEMA = "kdo.director.skill-input-bridge.v1"

TOPIC_FIELD = "topic"
TOPIC_MAX_LENGTH = 300

KNOWLEDGE_ENGINE_ID = "knowledge_base"
KNOWLEDGE_CAPABILITY = "knowledge.retrieve_brand_material"
_KB_TOPIC_PREFIX = "KB_TOPIC:"

# Only a specialist that ran to a usable conclusion may seed a downstream input.
# ``outcome_unknown`` and ``needs_reconciliation`` are deliberately absent: an
# uncertain upstream is never a source and never retried from here.
_USABLE_CONTRIBUTION_STATUSES = frozenset({"completed", "partial"})
_UNCERTAIN_AGENT_STATUSES = frozenset(
    {"outcome_unknown", "needs_reconciliation", "failed", "cancelled"}
)
_ADVISORY_AUTHORITY = "none"
_ADVISORY_SIDE_EFFECT = "advisory_only"

SOURCE_UPSTREAM_KB = "upstream_knowledge_base_contribution"
SOURCE_ADMITTED_TASK = "admitted_task_topic"

REASON_SOURCES_DISAGREE = "topic_sources_disagree"
REASON_TOO_LONG = "topic_exceeds_skill_input_limit"
REASON_UNSAFE = "topic_contains_control_characters"
REASON_UPSTREAM_UNCERTAIN = "upstream_contribution_not_completed"
REASON_NOT_ALLOWED_BY_TASK = "dependency_specialist_not_allowed_by_task"
REASON_ADMITTED_TOPIC_DIVERGES = "admitted_topic_differs_from_knowledge_base_selection"

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _state(snapshot: Any) -> Mapping[str, Any]:
    state = getattr(snapshot, "state_snapshot", None)
    return state if isinstance(state, Mapping) else {}


def _depends_on(inputs: Mapping[str, Any]) -> tuple[str, ...]:
    raw = inputs.get("depends_on")
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        return ()
    ordered: list[str] = []
    for item in raw:
        dependency = _text(item)
        if dependency and dependency not in ordered:
            ordered.append(dependency)
    return tuple(ordered)


def _topic_from_summary(summary: Any) -> str:
    """Read the adapter's machine-emitted ``KB_TOPIC:`` line, and nothing else."""
    text = _text(summary)
    if not text:
        return ""
    for line in text.splitlines():
        candidate = line.strip()
        if not candidate.startswith(_KB_TOPIC_PREFIX):
            continue
        value = candidate[len(_KB_TOPIC_PREFIX):].strip()
        if value and not _CONTROL_CHARS.search(value):
            return value
    return ""


def _bounded_topic(value: str) -> tuple[str, str]:
    """Return ``(topic, refusal_reason)``; never truncate a real topic."""
    if _CONTROL_CHARS.search(value):
        return "", REASON_UNSAFE
    if len(value) > TOPIC_MAX_LENGTH:
        return "", REASON_TOO_LONG
    return value, ""


@dataclass(frozen=True)
class TopicSource:
    """One place a genuinely present topic was read from."""

    source: str
    task_id: str
    engine_id: str
    capability: str
    contribution_status: str
    value: str

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "task_id": self.task_id,
            "engine_id": self.engine_id,
            "capability": self.capability,
            "contribution_status": self.contribution_status,
            "value_length": len(self.value),
        }


@dataclass(frozen=True)
class BridgedTaskInputs:
    """The derived inputs for one agent, plus why they were or were not derived."""

    agent_id: str
    task_id: str
    values: Mapping[str, str] = field(default_factory=dict)
    sources: tuple[TopicSource, ...] = ()
    reason_codes: tuple[str, ...] = ()

    def to_operator_view(self) -> dict[str, Any]:
        return {
            "agent_id": self.agent_id,
            "task_id": self.task_id,
            "bridged_fields": sorted(self.values),
            "sources": [source.to_operator_view() for source in self.sources],
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True)
class WaveInputBridge:
    """Planning inputs with genuine bridged values merged in, and its provenance."""

    planning_inputs: Mapping[str, Mapping[str, Any]]
    by_agent: Mapping[str, BridgedTaskInputs]

    def values_for(self, agent_id: str) -> Mapping[str, str]:
        bridged = self.by_agent.get(agent_id)
        return bridged.values if bridged is not None else {}

    def to_operator_view(self) -> dict[str, Any]:
        tasks = {
            agent_id: bridged.to_operator_view()
            for agent_id, bridged in sorted(self.by_agent.items())
            if bridged.values or bridged.reason_codes
        }
        return {
            "schema_version": BRIDGE_SCHEMA,
            "bridged_agents": sorted(
                agent_id for agent_id, bridged in self.by_agent.items() if bridged.values
            ),
            "tasks": tasks,
            "authority": "advisory_only",
            "execution_authority_granted": False,
            "publish_permitted": False,
        }


def _allowed_pairs(task_payload: Any) -> set[tuple[str, str]] | None:
    """The downstream task's own specialist grant.

    ``None`` means the caller supplied no admitted payload, so this check cannot
    run. An empty set means the payload declares no allowed specialist, which
    allows none - the same fail-closed reading the runtime uses.
    """
    if not isinstance(task_payload, Mapping):
        return None
    raw = task_payload.get("allowed_specialists")
    if not isinstance(raw, (list, tuple)):
        return set()
    pairs: set[tuple[str, str]] = set()
    for item in list(raw)[:16]:
        if not isinstance(item, Mapping):
            continue
        engine_id = _text(item.get("engine_id"))
        capability = _text(item.get("capability"))
        if engine_id and capability:
            pairs.add((engine_id, capability))
    return pairs


def _knowledge_contribution_candidates(
    state: Mapping[str, Any],
    dependency_id: str,
    *,
    allowed_pairs: set[tuple[str, str]] | None,
) -> tuple[list[TopicSource], list[str]]:
    """The newest genuine Knowledge Base topic for one dependency task.

    Mirrors ``MissionOrchestrationRuntime._completed_advisory_dependency_contribution``:
    a completed, advisory-only contribution entry cross-checked against the
    persisted agent row and that row's own contribution grant.
    """
    candidates: list[TopicSource] = []
    reasons: list[str] = []
    agents = state.get("agents")
    agents = agents if isinstance(agents, Mapping) else {}
    task_results = state.get("task_results")
    task_results = task_results if isinstance(task_results, Mapping) else {}
    task_result = task_results.get(dependency_id)
    contributions = (
        task_result.get("agent_contributions")
        if isinstance(task_result, Mapping)
        else None
    )

    for entry in reversed(list(contributions or [])[-8:]):
        if not isinstance(entry, Mapping):
            continue
        engine_id = _text(entry.get("engine_id"))
        capability = _text(entry.get("capability"))
        if engine_id != KNOWLEDGE_ENGINE_ID or capability != KNOWLEDGE_CAPABILITY:
            continue
        if allowed_pairs is not None and (engine_id, capability) not in allowed_pairs:
            reasons.append(REASON_NOT_ALLOWED_BY_TASK)
            continue
        agent_id = _text(entry.get("agent_id"))
        agent = agents.get(agent_id) if agent_id else None
        if not isinstance(agent, Mapping):
            continue
        grant = agent.get("contribution")
        if (
            _text(agent.get("task_id")) != dependency_id
            or _text(agent.get("engine_id")) != engine_id
            or _text(agent.get("capability")) != capability
        ):
            continue
        if _text(agent.get("status")).lower() in _UNCERTAIN_AGENT_STATUSES:
            # An uncertain upstream is never a source, and is never retried here.
            reasons.append(REASON_UPSTREAM_UNCERTAIN)
            continue
        status = _text(entry.get("status")).lower()
        if status not in _USABLE_CONTRIBUTION_STATUSES:
            reasons.append(REASON_UPSTREAM_UNCERTAIN)
            continue
        if (
            _text(entry.get("authority")) != _ADVISORY_AUTHORITY
            or _text(entry.get("side_effect_class")) != _ADVISORY_SIDE_EFFECT
        ):
            continue
        if not isinstance(grant, Mapping) or _text(grant.get("status")).lower() != status:
            continue
        if (
            _text(grant.get("authority")) != _ADVISORY_AUTHORITY
            or _text(grant.get("side_effect_class")) != _ADVISORY_SIDE_EFFECT
        ):
            continue
        topic = _topic_from_summary(grant.get("summary") or entry.get("summary"))
        if topic:
            candidates.append(
                TopicSource(
                    source=SOURCE_UPSTREAM_KB,
                    task_id=dependency_id,
                    engine_id=engine_id,
                    capability=capability,
                    contribution_status=status,
                    value=topic,
                )
            )
        break

    # A task promoted to completed/verified carries its own canonical summary.
    task_status = state.get("task_status")
    task_status = task_status if isinstance(task_status, Mapping) else {}
    if isinstance(task_result, Mapping):
        status = _text(task_status.get(dependency_id)).lower()
        engine_id = _text(task_result.get("engine_id"))
        capability = _text(task_result.get("capability"))
        if (
            engine_id == KNOWLEDGE_ENGINE_ID
            and capability == KNOWLEDGE_CAPABILITY
            and status in {"completed", "verified"}
            and (allowed_pairs is None or (engine_id, capability) in allowed_pairs)
        ):
            topic = _topic_from_summary(task_result.get("summary"))
            if topic:
                candidates.append(
                    TopicSource(
                        source=SOURCE_UPSTREAM_KB,
                        task_id=dependency_id,
                        engine_id=engine_id,
                        capability=capability,
                        contribution_status=status,
                        value=topic,
                    )
                )
    return candidates, reasons


def _admitted_task_topic(task_payload: Any) -> str:
    """An explicit structured topic on the admitted payload, never free text."""
    if not isinstance(task_payload, Mapping):
        return ""
    direct = _text(task_payload.get("topic"))
    if direct:
        return direct
    preview = task_payload.get("inputs_preview")
    if isinstance(preview, Mapping):
        return _text(preview.get(TOPIC_FIELD))
    return ""


def bridge_downstream_task_inputs(
    *,
    inputs_by_agent: Mapping[str, Mapping[str, Any]] | None,
    snapshot: Any,
    task_payloads_by_agent: Mapping[str, Mapping[str, Any]] | None = None,
) -> WaveInputBridge:
    """Merge genuinely present ``topic`` values into the planning inputs.

    The caller keeps the admitted inputs as the durable fingerprint and uses
    ``planning_inputs`` only for skill planning and dispatch context, exactly as
    it already does for peer context and upstream evidence.
    """
    state = _state(snapshot)
    planning: dict[str, Mapping[str, Any]] = {}
    by_agent: dict[str, BridgedTaskInputs] = {}
    for agent_id in sorted(inputs_by_agent or {}):
        inputs = dict(inputs_by_agent.get(agent_id) or {})
        task_id = _text(inputs.get("task_id"))
        payload = (task_payloads_by_agent or {}).get(agent_id)
        allowed_pairs = _allowed_pairs(payload)

        candidates: list[TopicSource] = []
        reasons: list[str] = []
        for dependency_id in _depends_on(inputs):
            found, dependency_reasons = _knowledge_contribution_candidates(
                state, dependency_id, allowed_pairs=allowed_pairs
            )
            candidates.extend(found)
            reasons.extend(dependency_reasons)

        payload_topic = _admitted_task_topic(payload)
        if payload_topic:
            candidates.append(
                TopicSource(
                    source=SOURCE_ADMITTED_TASK,
                    task_id=task_id,
                    engine_id=_text(payload.get("engine_id")),
                    capability=_text(payload.get("capability"))
                    or _text(inputs.get("capability")),
                    contribution_status="admitted",
                    value=payload_topic,
                )
            )

        knowledge_topics = sorted(
            {candidate.value for candidate in candidates if candidate.source == SOURCE_UPSTREAM_KB}
        )
        values: dict[str, str] = {}
        admitted_topic = _text(inputs.get(TOPIC_FIELD))
        if admitted_topic:
            # Never rewrite a value the wave was admitted with. Report a genuine
            # divergence instead: the drafting adapter is fed the Knowledge Base
            # selection at execution time (``_merge_advisory_dependency_context``),
            # so an operator must be able to see that the planner validated a
            # different topic than the adapter will receive.
            if len(knowledge_topics) > 1:
                reasons.append(REASON_SOURCES_DISAGREE)
            elif knowledge_topics and knowledge_topics[0] != admitted_topic:
                reasons.append(REASON_ADMITTED_TOPIC_DIVERGES)
        elif len(knowledge_topics) > 1:
            # Two genuine Knowledge Base selections are an ambiguity, not a choice.
            reasons.append(REASON_SOURCES_DISAGREE)
        else:
            chosen: TopicSource | None = None
            if knowledge_topics:
                chosen = next(
                    candidate
                    for candidate in candidates
                    if candidate.source == SOURCE_UPSTREAM_KB
                    and candidate.value == knowledge_topics[0]
                )
            elif payload_topic:
                chosen = next(
                    candidate
                    for candidate in candidates
                    if candidate.source == SOURCE_ADMITTED_TASK
                )
            if chosen is not None:
                topic, refusal = _bounded_topic(chosen.value)
                if topic:
                    values[TOPIC_FIELD] = topic
                    values[f"{TOPIC_FIELD}_source"] = chosen.source
                elif refusal:
                    reasons.append(refusal)

        merged = dict(inputs)
        merged.update(values)
        planning[agent_id] = merged
        by_agent[agent_id] = BridgedTaskInputs(
            agent_id=agent_id,
            task_id=task_id,
            values=values,
            sources=tuple(candidates),
            reason_codes=tuple(dict.fromkeys(reasons)),
        )
    return WaveInputBridge(planning_inputs=planning, by_agent=by_agent)


__all__ = [
    "BRIDGE_SCHEMA",
    "BridgedTaskInputs",
    "KNOWLEDGE_CAPABILITY",
    "KNOWLEDGE_ENGINE_ID",
    "SOURCE_ADMITTED_TASK",
    "SOURCE_UPSTREAM_KB",
    "TOPIC_FIELD",
    "TOPIC_MAX_LENGTH",
    "TopicSource",
    "WaveInputBridge",
    "bridge_downstream_task_inputs",
]
