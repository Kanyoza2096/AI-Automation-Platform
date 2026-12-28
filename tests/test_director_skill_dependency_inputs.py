"""Deterministic bridge for downstream skill inputs (topic) before planning.

The production incident these tests pin: a two-task plan (Knowledge Base
retrieval -> text drafting) runs as two waves. The retrieval wave completes and
persists ``KB_TOPIC: <topic>``. The drafting wave then planned alone, could not
find ``topic`` in the admitted ``inputs_preview``, and was blocked with
``required_input_unavailable:topic``.

``wave_advisory.inject_upstream_task_evidence`` cannot help there: it appends to
``source_material`` after planning. These tests prove the pre-planning bridge
carries the genuine topic, refuses to invent one, and stays workspace scoped.
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from services.director.orchestration.colony import run_coordinated_wave
from services.director.orchestration.contracts import MissionTaskContext
from services.director.skills.dependency_inputs import (
    REASON_ADMITTED_TOPIC_DIVERGES,
    REASON_DEPENDENCY_RESULT_MISSING,
    REASON_DEPENDENCY_STATUS,
    REASON_DEPENDENCY_UNAVAILABLE,
    REASON_DOWNSTREAM_NOT_ALLOWED,
    REASON_NOT_ALLOWED_BY_TASK,
    REASON_SOURCES_DISAGREE,
    REASON_TOO_LONG,
    REASON_UPSTREAM_UNCERTAIN,
    SOURCE_ADMITTED_TASK,
    SOURCE_UPSTREAM_KB,
    bridge_downstream_task_inputs,
)
from services.director.skills.service import SkillService
from tests.skill_support import FakeAdapter, FakeAdapterRegistry
from tests.system.colony_integration_harness import (
    DeterministicColonyRuntime,
    InMemoryDurableColonyStore,
)

KB_TOPIC = "The parable of the prodigal son"
KB_SUMMARY = (
    f"KB_TOPIC: {KB_TOPIC}\n"
    "KB_CATEGORY: parables\n"
    "KB_SOURCE_MATERIAL:\n[The Prodigal Son] A father had two sons..."
)


KB_ENGINE = "knowledge_base"
KB_CAPABILITY = "knowledge.retrieve_brand_material"
DRAFT_ENGINE = "content_drafting"
DRAFT_CAPABILITY = "content.draft_text"


def _kb_agent(
    *, status: str = "completed", contribution_status: str = "completed"
) -> dict:
    return {
        "task_id": "task-kb",
        "engine_id": KB_ENGINE,
        "capability": KB_CAPABILITY,
        "status": status,
        "contribution": {
            "status": contribution_status,
            "authority": "none",
            "side_effect_class": "advisory_only",
            "summary": KB_SUMMARY,
            "findings": ["The father runs to meet the son."],
            "recommendations": [],
            "limitations": [],
            "evidence": [{"ref": "kdo-kb:1", "title": "The Prodigal Son", "url": ""}],
        },
    }


def _kb_task_result(
    *, contribution_status: str = "completed", agent_id: str = "agent-kb"
) -> dict:
    """The state machine writes both surfaces in one event; model both."""
    return {
        "task_id": "task-kb",
        "agent_contributions": [
            {
                "agent_id": agent_id,
                "engine_id": KB_ENGINE,
                "capability": KB_CAPABILITY,
                "status": contribution_status,
                "summary": KB_SUMMARY[:500],
                "authority": "none",
                "side_effect_class": "advisory_only",
            }
        ],
    }


def _snapshot(
    *,
    agents: dict | None = None,
    task_results: dict | None = None,
    task_status: dict | None = None,
):
    return SimpleNamespace(
        state_snapshot={
            "agents": agents if agents is not None else {"agent-kb": _kb_agent()},
            "task_status": (
                task_status if task_status is not None else {"task-kb": "completed"}
            ),
            "task_results": (
                task_results
                if task_results is not None
                else {"task-kb": _kb_task_result()}
            ),
        },
        task_ids=["task-kb", "task-draft"],
        version=4,
    )


def _dependency_row(
    *,
    status: str = "planned",
    allowed: tuple[tuple[str, str], ...] | None = None,
    workspace_id: str = "workspace-a",
    mission_id: str = "mission-a",
) -> dict:
    """A canonical ``director_tasks`` row as the scoped store returns it."""
    allowed = allowed if allowed is not None else ((KB_ENGINE, KB_CAPABILITY),)
    return {
        "status": status,
        "workspace_id": workspace_id,
        "mission_id": mission_id,
        "payload": {
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "status": status,
            "engine_id": KB_ENGINE,
            "capability": KB_CAPABILITY,
            "allowed_specialists": [
                {"engine_id": engine_id, "capability": capability}
                for engine_id, capability in allowed
            ],
        },
    }


def _dependency_tasks(**kwargs) -> dict:
    return {"task-kb": _dependency_row(**kwargs)}


def _draft_payload(
    *,
    allowed: tuple[tuple[str, str], ...] | None = None,
    topic: str | None = None,
) -> dict:
    # Production shape: the admission RPC persists only the task's own pair.
    allowed = allowed if allowed is not None else ((DRAFT_ENGINE, DRAFT_CAPABILITY),)
    preview: dict[str, object] = {"brand_id": "brand-a", "brand_name": "GrowthBridge"}
    if topic is not None:
        preview["topic"] = topic
    return {
        "engine_id": DRAFT_ENGINE,
        "capability": DRAFT_CAPABILITY,
        "allowed_specialists": [
            {"engine_id": engine_id, "capability": capability}
            for engine_id, capability in allowed
        ],
        "inputs_preview": preview,
    }


def _draft_inputs(*, depends_on: tuple[str, ...] = ("task-kb",)) -> dict:
    return {
        "agent-draft": {
            "task_id": "task-draft",
            "capability": "content.draft_text",
            "brand_id": "brand-a",
            "brand_name": "GrowthBridge",
            "audience": "small business owners",
            "voice": "warm",
            "depends_on": list(depends_on),
        }
    }


# ---------------------------------------------------------------------------
# Pure bridge
# ---------------------------------------------------------------------------

def test_bridge_carries_topic_from_completed_kb_contribution_with_provenance():
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(),
        task_payloads_by_agent={"agent-draft": _draft_payload()},
        dependency_tasks=_dependency_tasks(),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values["topic"] == KB_TOPIC
    assert bridged.values["topic_source"] == SOURCE_UPSTREAM_KB
    assert bridge.planning_inputs["agent-draft"]["topic"] == KB_TOPIC
    source = bridged.sources[0]
    assert source.task_id == "task-kb"
    assert source.engine_id == KB_ENGINE
    assert source.capability == KB_CAPABILITY
    assert source.contribution_status == "completed"
    view = bridge.to_operator_view()
    assert view["bridged_agents"] == ["agent-draft"]
    assert view["publish_permitted"] is False
    assert view["execution_authority_granted"] is False


def test_bridge_reads_a_completed_canonical_task_result():
    """A completed/verified task uses the canonical task_results surface."""
    task_results = {
        "task-kb": {
            "engine_id": KB_ENGINE,
            "capability": KB_CAPABILITY,
            "summary": KB_SUMMARY,
        }
    }
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(agents={}, task_results=task_results),
        task_payloads_by_agent={"agent-draft": _draft_payload()},
        dependency_tasks=_dependency_tasks(status="completed"),
    )
    assert bridge.by_agent["agent-draft"].values["topic"] == KB_TOPIC


def test_bridge_never_overwrites_an_admitted_topic():
    inputs = _draft_inputs()
    inputs["agent-draft"]["topic"] = "admitted subject"
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=inputs,
        snapshot=_snapshot(),
        dependency_tasks=_dependency_tasks(),
    )
    assert bridge.by_agent["agent-draft"].values == {}
    # The durable admitted input remains untouched, but the conflicting topic
    # is withheld from the derived planner/adapter context.
    assert inputs["agent-draft"]["topic"] == "admitted subject"
    assert "topic" not in bridge.planning_inputs["agent-draft"]


def test_bridge_reports_an_admitted_topic_that_differs_from_the_kb_selection():
    """Never rewrite the admitted value, but never hide the divergence either."""
    inputs = _draft_inputs()
    inputs["agent-draft"]["topic"] = "admitted subject"
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=inputs,
        snapshot=_snapshot(),
        dependency_tasks=_dependency_tasks(),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_ADMITTED_TOPIC_DIVERGES in bridged.reason_codes
    assert [source.source for source in bridged.sources] == [SOURCE_UPSTREAM_KB]
    # Conflicting request and KB subjects cannot reach planning/adapter context.
    assert "topic" not in bridge.planning_inputs["agent-draft"]


def test_bridge_uses_an_explicit_admitted_task_topic_when_inputs_lost_it():
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(depends_on=()),
        snapshot=_snapshot(agents={}),
        task_payloads_by_agent={
            "agent-draft": _draft_payload(topic="stewardship"),
        },
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values["topic"] == "stewardship"
    assert bridged.values["topic_source"] == SOURCE_ADMITTED_TASK


def test_bridge_never_promotes_free_text_to_a_topic():
    """A task description/objective is an instruction, not a subject."""
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(depends_on=()),
        snapshot=_snapshot(agents={}),
        task_payloads_by_agent={
            "agent-draft": {
                "engine_id": DRAFT_ENGINE,
                "capability": DRAFT_CAPABILITY,
                "allowed_specialists": [
                    {"engine_id": DRAFT_ENGINE, "capability": DRAFT_CAPABILITY}
                ],
                "title": "Draft a post about grace",
                "description": "Write a devotional post about the prodigal son.",
                "objective": "Write a devotional post about the prodigal son.",
                "source": "scheduled_post:grace-and-mercy",
                "inputs_preview": {"brand_id": "brand-a"},
            }
        },
    )
    assert bridge.by_agent["agent-draft"].values == {}
    assert bridge.planning_inputs["agent-draft"].get("topic") is None


# --- runtime authorization contract ----------------------------------------


def test_bridge_refuses_an_uncertain_upstream_contribution():
    snapshot = _snapshot(
        agents={"agent-kb": _kb_agent(status="outcome_unknown", contribution_status="failed")},
        task_results={"task-kb": _kb_task_result(contribution_status="failed")},
    )
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=snapshot,
        dependency_tasks=_dependency_tasks(),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_UPSTREAM_UNCERTAIN in bridged.reason_codes


def test_bridge_refuses_a_partial_upstream_contribution():
    """The runtime accepts only ``completed``; ``partial`` is never a source."""
    snapshot = _snapshot(
        agents={"agent-kb": _kb_agent(contribution_status="partial")},
        task_results={"task-kb": _kb_task_result(contribution_status="partial")},
    )
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=snapshot,
        dependency_tasks=_dependency_tasks(),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_UPSTREAM_UNCERTAIN in bridged.reason_codes


def test_bridge_refuses_a_non_advisory_contribution():
    agent = _kb_agent()
    agent["contribution"]["side_effect_class"] = "external_write"
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(agents={"agent-kb": agent}),
        dependency_tasks=_dependency_tasks(),
    )
    assert bridge.by_agent["agent-draft"].values == {}


def test_bridge_requires_the_agent_contribution_grant():
    """A contribution entry alone is not enough; the agent row must grant it."""
    agent = _kb_agent()
    del agent["contribution"]
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(agents={"agent-kb": agent}),
        dependency_tasks=_dependency_tasks(),
    )
    assert bridge.by_agent["agent-draft"].values == {}


def test_bridge_requires_a_completed_agent_row():
    agent = _kb_agent(status="running")
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(agents={"agent-kb": agent}, task_results={}),
        dependency_tasks=_dependency_tasks(),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_UPSTREAM_UNCERTAIN in bridged.reason_codes


def test_bridge_refuses_a_summary_without_a_verified_grant():
    """A ``task_results`` summary alone is not a source for a non-canonical task."""
    snapshot = _snapshot(
        agents={},
        task_results={"task-kb": {"engine_id": KB_ENGINE, "summary": KB_SUMMARY}},
    )
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=snapshot,
        dependency_tasks=_dependency_tasks(status="planned"),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_UPSTREAM_UNCERTAIN in bridged.reason_codes


def test_bridge_fails_closed_without_a_completed_result_for_a_completed_task():
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(agents={}, task_results={}),
        dependency_tasks=_dependency_tasks(status="completed"),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_DEPENDENCY_RESULT_MISSING in bridged.reason_codes


def test_bridge_fails_closed_without_the_dependency_task_payload():
    """No scoped dependency row means no authorization evidence, so no bridge."""
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(),
        dependency_tasks={},
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_DEPENDENCY_UNAVAILABLE in bridged.reason_codes


def test_bridge_fails_closed_for_a_dependency_that_did_not_complete():
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(),
        dependency_tasks=_dependency_tasks(status="outcome_unknown"),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_DEPENDENCY_STATUS in bridged.reason_codes


def test_bridge_requires_the_dependency_payload_to_allow_the_kb_specialist():
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(),
        dependency_tasks=_dependency_tasks(
            allowed=((DRAFT_ENGINE, DRAFT_CAPABILITY),)
        ),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_NOT_ALLOWED_BY_TASK in bridged.reason_codes


def test_bridge_requires_the_downstream_payload_to_allow_its_own_specialist():
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(),
        task_payloads_by_agent={
            "agent-draft": _draft_payload(allowed=((KB_ENGINE, KB_CAPABILITY),))
        },
        dependency_tasks=_dependency_tasks(),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_DOWNSTREAM_NOT_ALLOWED in bridged.reason_codes


def test_bridge_refuses_disagreeing_knowledge_base_topics():
    second_agent = _kb_agent()
    second_agent["task_id"] = "task-kb-2"
    second_agent["contribution"]["summary"] = "KB_TOPIC: A different subject"
    second_result = _kb_task_result(agent_id="agent-kb-2")
    second_result["task_id"] = "task-kb-2"
    second_result["agent_contributions"][0]["summary"] = "KB_TOPIC: A different subject"
    inputs = _draft_inputs(depends_on=("task-kb", "task-kb-2"))
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=inputs,
        snapshot=_snapshot(
            agents={"agent-kb": _kb_agent(), "agent-kb-2": second_agent},
            task_results={"task-kb": _kb_task_result(), "task-kb-2": second_result},
        ),
        dependency_tasks={
            "task-kb": _dependency_row(),
            "task-kb-2": _dependency_row(),
        },
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_SOURCES_DISAGREE in bridged.reason_codes
    assert "topic" not in bridge.planning_inputs["agent-draft"]


def test_bridge_refuses_to_truncate_a_topic_over_the_skill_limit():
    agent = _kb_agent()
    agent["contribution"]["summary"] = "KB_TOPIC: " + "x" * 400
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(agents={"agent-kb": agent}),
        dependency_tasks=_dependency_tasks(),
    )
    bridged = bridge.by_agent["agent-draft"]
    assert bridged.values == {}
    assert REASON_TOO_LONG in bridged.reason_codes


def test_bridge_ignores_a_non_knowledge_engine_contribution():
    agent = _kb_agent()
    agent["engine_id"] = "content_intelligence"
    agent["capability"] = "research.analyze"
    bridge = bridge_downstream_task_inputs(
        inputs_by_agent=_draft_inputs(),
        snapshot=_snapshot(agents={"agent-kb": agent}),
        dependency_tasks=_dependency_tasks(),
    )
    assert bridge.by_agent["agent-draft"].values == {}


# ---------------------------------------------------------------------------
# Reconciliation: why the topic is genuinely absent from the admitted task
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[1]
ADMISSION_RPC = REPO_ROOT / "migrations/246_director_admission_brand_editorial_context.sql"


def _admission_preview_block() -> str:
    sql = ADMISSION_RPC.read_text(encoding="utf-8")
    start = sql.index("v_preview := jsonb_build_object('brand_id', v_brand_id);")
    end = sql.index("v_payload := jsonb_build_object(", start)
    return sql[start:end]


def test_admission_rpc_persists_brand_identity_only_in_inputs_preview():
    """The canonical preview is rebuilt from the brand row, so ``topic`` is lost.

    ``scheduled_mission_processor`` sets ``inputs_preview.topic = objective[:300]``
    and ``scheduled_mission_admission`` normalises it, but the admission RPC
    constructs ``v_preview`` from scratch. That is why the production
    ``inputs_preview`` carried brand_name/audience/voice/brand_id and no topic,
    and why a planning-time bridge is required rather than a reordering alone.
    """
    block = _admission_preview_block()
    for key in ("brand_id", "brand_slug", "brand_name", "audience", "voice"):
        assert f"'{key}'" in block
    for key in ("topic", "brief", "platform", "source_material"):
        assert f"'{key}'" not in block


def test_admission_rpc_keeps_the_objective_only_as_free_text():
    """``description`` survives; it is an instruction, not a subject."""
    sql = ADMISSION_RPC.read_text(encoding="utf-8")
    assert "'description', left(COALESCE(v_task->>'description', ''), 1200)" in sql


def test_proposal_path_maps_the_objective_to_a_proposal_only_topic():
    """Pinned so nobody mistakes the proposal value for an admitted topic."""
    processor = (REPO_ROOT / "services/director/scheduled_mission_processor.py").read_text(
        encoding="utf-8"
    )
    assert '"topic": objective[:300]' in processor
    admission = (REPO_ROOT / "services/director/scheduled_mission_admission.py").read_text(
        encoding="utf-8"
    )
    assert '"topic": 300,' in admission


# ---------------------------------------------------------------------------
# Live colony path
# ---------------------------------------------------------------------------

class _ScopedTaskStore(InMemoryDurableColonyStore):
    """In-memory store with the canonical scoped ``get_workspace_task`` read."""

    def __init__(self) -> None:
        super().__init__()
        self.task_rows: dict[str, dict] = {}

    async def get_workspace_task(self, *, task_id: str, workspace_id: str, mission_id: str):
        row = self.task_rows.get(task_id)
        if row is None:
            return None
        # Mirror the real store: a row outside this workspace/mission is invisible.
        payload = row.get("payload") or {}
        if (
            row.get("workspace_id") != workspace_id
            or row.get("mission_id") != mission_id
            or payload.get("workspace_id") != workspace_id
            or payload.get("mission_id") != mission_id
        ):
            return None
        return dict(row)


class _SkillRuntime(DeterministicColonyRuntime):
    """Real colony runtime with a real adapter registry and recorded invocations."""

    def __init__(self, store, *, adapters, task_results=None, **kwargs):
        super().__init__(store, **kwargs)
        self.adapters = adapters
        self.task_results = dict(task_results or {})
        self.invoked: list[str] = []
        self.received_inputs: dict[str, dict] = {}

    async def load_snapshot(self, *, mission_id: str, workspace_id: str):
        snapshot = await super().load_snapshot(
            mission_id=mission_id, workspace_id=workspace_id
        )
        snapshot.state_snapshot["task_results"] = {
            key: dict(value) for key, value in self.task_results.items()
        }
        return snapshot

    async def execute_agent(self, **kwargs):
        agent_id = str(kwargs["agent_id"])
        row = self.snapshot_agents[agent_id]
        self.invoked.append(agent_id)
        self.received_inputs[agent_id] = dict(kwargs.get("inputs") or {})
        return await self.adapters.invoke(
            str(row["engine_id"]),
            MissionTaskContext(
                task_id=str(row["task_id"]),
                mission_id=self.mission_id,
                workspace_id=self.workspace_id,
                capability=str(row["capability"]),
                objective=str(kwargs.get("objective") or "objective"),
                inputs=dict(kwargs.get("inputs") or {}),
                correlation_id=str(kwargs.get("correlation_id") or "correlation"),
                attempt_id=str(kwargs.get("idempotency_prefix") or "attempt"),
                timeout_seconds=float(kwargs.get("timeout_seconds") or 1.0),
            ),
        )


def _registry() -> FakeAdapterRegistry:
    return FakeAdapterRegistry(
        [
            FakeAdapter("knowledge_base", "knowledge.retrieve_brand_material"),
            FakeAdapter("content_drafting", "content.draft_text"),
            FakeAdapter("content_intelligence", "research.analyze"),
        ]
    )


def _service(registry: FakeAdapterRegistry) -> SkillService:
    # The real builtin manifests: content drafting requires ``topic`` and
    # ``brand_id``, and declares the Knowledge Base retrieval dependency.
    return SkillService(adapter_registry=registry)


def _draft_only_agents() -> dict[str, dict]:
    return {
        "agent-draft": {
            "task_id": "task-draft",
            "engine_id": "content_drafting",
            "capability": "content.draft_text",
            "status": "spawned",
        }
    }


def _runtime(
    store: InMemoryDurableColonyStore,
    *,
    agents: dict[str, dict],
    snapshot_agents: dict[str, dict],
    workspace_id: str = "workspace-a",
    mission_id: str = "mission-a",
    task_results: dict | None = None,
    task_status: dict | None = None,
):
    registry = _registry()
    runtime = _SkillRuntime(
        store,
        adapters=registry,
        mission_id=mission_id,
        workspace_id=workspace_id,
        agents=agents,
        task_status=task_status or {"task-kb": "completed", "task-draft": "planned"},
        task_ids=["task-kb", "task-draft"],
        task_results=(
            task_results if task_results is not None else {"task-kb": _kb_task_result()}
        ),
    )
    runtime.snapshot_agents = {key: dict(value) for key, value in snapshot_agents.items()}
    return runtime, registry


@pytest.mark.asyncio
async def test_draft_wave_plans_after_a_completed_kb_retrieval(monkeypatch):
    """The confirmed production gap: planning must see the retrieved topic."""
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = _ScopedTaskStore()
    store.task_rows["task-kb"] = _dependency_row()
    runtime, registry = _runtime(
        store,
        agents=_draft_only_agents(),
        snapshot_agents={"agent-kb": _kb_agent(), **_draft_only_agents()},
    )

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft the post"},
        inputs_by_agent=_draft_inputs(),
        idempotency_prefix="colony-bridge-01",
        correlation_id="correlation-bridge-01",
        timeout_seconds=60,
        skill_service=_service(registry),
        task_payloads_by_agent={"agent-draft": _draft_payload()},
    )

    assert result["status"] == "completed"
    assert runtime.invoked == ["agent-draft"]
    assert [step["skill_id"] for step in result["skill_plan"]["steps"]] == [
        "kdo.skill.content.text_draft"
    ]
    assert runtime.received_inputs["agent-draft"]["topic"] == KB_TOPIC
    assert (
        runtime.received_inputs["agent-draft"]["topic_source"] == SOURCE_UPSTREAM_KB
    )
    # The retrieved material still reaches the adapter as bounded evidence.
    source_material = runtime.received_inputs["agent-draft"]["source_material"]
    assert "KDO_SKILL_EVIDENCE_JSON" in source_material
    assert len(source_material) <= 2000
    assert result["skill_input_bridge"]["bridged_agents"] == ["agent-draft"]
    assert result["skill_input_bridge"]["publish_permitted"] is False
    assert result["authority"] == "advisory_only"
    assert result["task_approval_or_verification_performed"] is False


@pytest.mark.asyncio
async def test_draft_wave_still_holds_when_no_topic_genuinely_exists(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = _ScopedTaskStore()
    runtime, registry = _runtime(
        store,
        agents=_draft_only_agents(),
        snapshot_agents=_draft_only_agents(),
    )

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft the post"},
        inputs_by_agent=_draft_inputs(),
        idempotency_prefix="colony-bridge-02",
        correlation_id="correlation-bridge-02",
        timeout_seconds=60,
        skill_service=_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert result["requires_operator_attention"] is True
    assert any(
        gap["reason_codes"] == ["required_input_unavailable:topic"]
        for gap in result["skill_wave"]["gaps"]
    )
    assert store.claim_attempts == []
    assert runtime.invoked == []
    assert result["skill_wave"]["publish_permitted"] is False
    assert result["skill_wave"]["automatic_retry_permitted"] is False


@pytest.mark.asyncio
async def test_draft_wave_does_not_bridge_from_an_uncertain_kb_retrieval(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = _ScopedTaskStore()
    store.task_rows["task-kb"] = _dependency_row(status="outcome_unknown")
    uncertain = _kb_agent(status="outcome_unknown", contribution_status="failed")
    runtime, registry = _runtime(
        store,
        agents=_draft_only_agents(),
        snapshot_agents={"agent-kb": uncertain, **_draft_only_agents()},
        task_results={"task-kb": _kb_task_result(contribution_status="failed")},
        task_status={"task-kb": "outcome_unknown", "task-draft": "planned"},
    )

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft the post"},
        inputs_by_agent=_draft_inputs(),
        idempotency_prefix="colony-bridge-03",
        correlation_id="correlation-bridge-03",
        timeout_seconds=60,
        skill_service=_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert store.claim_attempts == []
    assert runtime.invoked == []
    bridged = result["skill_input_bridge"]["tasks"]["agent-draft"]
    assert bridged["bridged_fields"] == []
    # An outcome_unknown dependency task is not completed, so nothing is bridged.
    assert bridged["reason_codes"] == [REASON_DEPENDENCY_STATUS]


@pytest.mark.asyncio
async def test_draft_wave_holds_when_the_dependency_row_cannot_be_read(monkeypatch):
    """No scoped dependency row means no authorization evidence: fail closed."""
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = _ScopedTaskStore()
    runtime, registry = _runtime(
        store,
        agents=_draft_only_agents(),
        snapshot_agents={"agent-kb": _kb_agent(), **_draft_only_agents()},
    )

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft the post"},
        inputs_by_agent=_draft_inputs(),
        idempotency_prefix="colony-bridge-06",
        correlation_id="correlation-bridge-06",
        timeout_seconds=60,
        skill_service=_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert runtime.invoked == []
    assert store.claim_attempts == []
    bridged = result["skill_input_bridge"]["tasks"]["agent-draft"]
    assert bridged["bridged_fields"] == []
    assert bridged["reason_codes"] == [REASON_DEPENDENCY_UNAVAILABLE]


@pytest.mark.asyncio
async def test_draft_wave_holds_when_the_dependency_payload_denies_the_kb_pair(monkeypatch):
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")
    store = _ScopedTaskStore()
    store.task_rows["task-kb"] = _dependency_row(
        allowed=((DRAFT_ENGINE, DRAFT_CAPABILITY),)
    )
    runtime, registry = _runtime(
        store,
        agents=_draft_only_agents(),
        snapshot_agents={"agent-kb": _kb_agent(), **_draft_only_agents()},
    )

    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft the post"},
        inputs_by_agent=_draft_inputs(),
        idempotency_prefix="colony-bridge-07",
        correlation_id="correlation-bridge-07",
        timeout_seconds=60,
        skill_service=_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert runtime.invoked == []
    bridged = result["skill_input_bridge"]["tasks"]["agent-draft"]
    assert bridged["bridged_fields"] == []
    assert bridged["reason_codes"] == [REASON_NOT_ALLOWED_BY_TASK]


@pytest.mark.asyncio
async def test_bridge_does_not_cross_workspace_or_mission_boundaries(monkeypatch):
    """A completed retrieval in another workspace never seeds this mission."""
    monkeypatch.setenv("KDO_DIRECTOR_SKILL_WAVE_INTEGRATION_ENABLED", "true")

    other_store = _ScopedTaskStore()
    other_store.task_rows["task-kb"] = _dependency_row(
        workspace_id="workspace-b", mission_id="mission-b"
    )
    other_runtime, other_registry = _runtime(
        other_store,
        agents=_draft_only_agents(),
        snapshot_agents={"agent-kb": _kb_agent(), **_draft_only_agents()},
        workspace_id="workspace-b",
        mission_id="mission-b",
    )
    other_result = await run_coordinated_wave(
        other_runtime,
        mission_id="mission-b",
        workspace_id="workspace-b",
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft the post"},
        inputs_by_agent=_draft_inputs(),
        idempotency_prefix="colony-bridge-04",
        correlation_id="correlation-bridge-04",
        timeout_seconds=60,
        skill_service=_service(other_registry),
    )
    assert other_result["status"] == "completed"

    # Same task and agent ids, same process, but this workspace's own snapshot
    # has no completed retrieval contribution.
    store = _ScopedTaskStore()
    # The retrieval row lives in workspace-a, but this wave's own mission has no
    # completed contribution, so nothing may be bridged.
    store.task_rows["task-kb"] = _dependency_row()
    runtime, registry = _runtime(
        store,
        agents=_draft_only_agents(),
        snapshot_agents=_draft_only_agents(),
        task_results={},
    )
    result = await run_coordinated_wave(
        runtime,
        mission_id="mission-a",
        workspace_id="workspace-a",
        agent_ids=["agent-draft"],
        objectives={"agent-draft": "draft the post"},
        inputs_by_agent=_draft_inputs(),
        idempotency_prefix="colony-bridge-05",
        correlation_id="correlation-bridge-05",
        timeout_seconds=60,
        skill_service=_service(registry),
    )

    assert result["status"] == "skill_gap_hold"
    assert runtime.invoked == []
    assert store.claim_attempts == []
