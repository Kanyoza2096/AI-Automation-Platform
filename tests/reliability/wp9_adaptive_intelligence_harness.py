"""WP9 deterministic adaptive-intelligence harness.

Composes the real Director strategic-planning decomposition boundary, the real
model-assisted swarm assessment contract, the real deterministic swarm planner
and the real bounded swarm runner. The model gateway and runtime are local
fakes. No provider, worker, migration or production data is used.
"""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Mapping, Optional, Sequence

from services.director import Director
from services.director.orchestration.director_swarm import assess_swarm_roster
from services.director.orchestration.swarm_planning import (
    SwarmCandidate,
    SwarmLimits,
    SwarmPlan,
    plan_swarm,
)
from services.director.orchestration.worker_loop import run_spawned_wave

from tests.reliability.wp7_integration_harness import WP7SwarmStore


WP9_ENGINE = "content_intelligence"
WP9_CAPABILITY = "research.analyze"


class DeterministicSwarmGateway:
    def __init__(self, data: Mapping[str, Any]) -> None:
        self.data = dict(data)
        self.prompts: list[str] = []

    async def complete_async_structured(self, prompt: str, **_: Any) -> Any:
        self.prompts.append(prompt)
        return SimpleNamespace(
            ok=True,
            data=dict(self.data),
            provider="local-fake",
            model="deterministic-wp9",
            request_id="req-wp9",
        )


def make_gateway(
    *,
    complexity_score: float = 0.65,
    spawn_recommended: bool = True,
    assignments: Sequence[Mapping[str, Any]] = (),
) -> DeterministicSwarmGateway:
    return DeterministicSwarmGateway(
        {
            "complexity_score": complexity_score,
            "rationale": "Bounded specialist collaboration is justified by the task evidence.",
            "spawn_recommended": spawn_recommended,
            "assignments": list(assignments),
        }
    )


class AdapterRegistry:
    def __init__(self, adapters: Mapping[str, Sequence[str]]) -> None:
        self._adapters = {
            engine_id: SimpleNamespace(capabilities=frozenset(capabilities))
            for engine_id, capabilities in adapters.items()
        }

    def get(self, engine_id: str) -> Any:
        return self._adapters[engine_id]


def adapter_catalogue() -> list[dict[str, Any]]:
    return [
        {
            "engine_id": WP9_ENGINE,
            "capabilities": [WP9_CAPABILITY],
            "authority": "none",
        }
    ]


def build_strategic_plan() -> dict[str, Any]:
    """Use the real Director decomposition boundary with a deterministic planner."""

    def planner(**_: Any) -> dict[str, Any]:
        return {
            "summary": "Review the evidence, then recommend a bounded follow-up.",
            "steps": [
                {
                    "step_id": "review",
                    "capability": "review_content_quality",
                    "sector": "content",
                    "objective": "Review the evidence behind the quality gap.",
                    "target": "Current content quality observations",
                    "verification_method": "Compare observations with the stated criteria.",
                    "depends_on": [],
                    "acceptance_criteria": ["A quality review is supported by current evidence."],
                    "deliverables": ["Evidence-linked quality assessment"],
                    "rationale": "Diagnosis precedes any recommendation.",
                },
                {
                    "step_id": "recommend",
                    "capability": "optimize_content_schedule",
                    "sector": "content",
                    "objective": "Recommend a schedule adjustment from the review.",
                    "target": "Brand scheduler configuration",
                    "verification_method": "Trace the recommendation to the review.",
                    "depends_on": ["review"],
                    "acceptance_criteria": ["A recommendation is supported by the review."],
                    "deliverables": ["Schedule recommendation"],
                    "rationale": "The brand scheduler retains execution ownership.",
                },
            ],
        }

    director = Director(supabase_client=None, strategic_planner=planner)
    return director.plan_objective(
        {
            "objective_id": "objective-wp9",
            "title": "Improve content quality",
            "description": "Improve measured quality without bypassing governance.",
            "success_criteria": ["Quality score improves from verified observations."],
            "constraints": ["Do not publish content.", "Do not deploy production changes."],
        }
    )


def tasks_from_plan(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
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


@dataclass(frozen=True)
class AdaptiveResult:
    assessment: Any
    plan: Optional[SwarmPlan]
    wave: Optional[dict[str, Any]]
    stopped_reason: str = ""
    runtime: Optional[WP9SwarmRuntime] = None


class WP9SwarmRuntime:
    """Local runtime for the real run_spawned_wave runner."""

    def __init__(self, candidates: Sequence[SwarmCandidate]) -> None:
        self.candidates = tuple(candidates)
        self.store = WP7SwarmStore()
        self.calls: list[dict[str, Any]] = []
        self.task_ids = sorted({candidate.task_id for candidate in self.candidates})

    def _bounded_input_mapping(self, raw: Mapping[str, Any] | None) -> dict[str, Any]:
        return dict(raw or {})

    async def ensure_task_dependencies_ready(self, **_: Any) -> None:
        return None

    async def load_snapshot(self, *, mission_id: str, workspace_id: str) -> Any:
        agents = {
            candidate.agent_id: {
                "status": "spawned",
                "task_id": candidate.task_id,
                "engine_id": candidate.engine_id,
                "capability": candidate.capability,
                "role": candidate.role,
                "estimated_tokens": candidate.estimated_tokens,
            }
            for candidate in self.candidates
        }
        return SimpleNamespace(
            state_snapshot={"agents": agents},
            task_ids=self.task_ids,
            version=1,
        )

    async def execute_agent(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return SimpleNamespace(
            status="completed",
            summary="Bounded advisory specialist contribution.",
            confidence=0.82,
            evidence=[{"ref": "source:wp9-advisory"}],
            limitations=[],
        )


async def run_adaptive_swarm(
    *,
    gateway: Any,
    plan: Mapping[str, Any],
    limits: SwarmLimits,
    existing_agents: Mapping[str, Any] | None = None,
    mission_id: str = "mission-wp9",
    workspace_id: str = "ws-wp9",
) -> AdaptiveResult:
    tasks = tasks_from_plan(plan)
    assessment = await assess_swarm_roster(
        gateway=gateway,
        workspace_id=workspace_id,
        mission_id=mission_id,
        idempotency_prefix="wave-wp9",
        tasks=tasks,
        adapter_catalogue=adapter_catalogue(),
        existing_agents=existing_agents,
    )
    if not assessment.spawn_recommended:
        return AdaptiveResult(
            assessment=assessment,
            plan=None,
            wave=None,
            stopped_reason="no_evidence_gap",
        )

    registry = AdapterRegistry({WP9_ENGINE: (WP9_CAPABILITY,)})
    swarm_plan = plan_swarm(
        complexity_score=assessment.complexity_score,
        task_ids=[task["task_id"] for task in tasks],
        candidates=assessment.candidates,
        registry=registry,
        limits=limits,
    )
    if not swarm_plan.selected:
        return AdaptiveResult(
            assessment=assessment,
            plan=swarm_plan,
            wave=None,
            stopped_reason="no_candidates_selected",
        )

    runtime = WP9SwarmRuntime(swarm_plan.selected)
    wave = await run_spawned_wave(
        runtime,
        mission_id=mission_id,
        workspace_id=workspace_id,
        agent_ids=[candidate.agent_id for candidate in swarm_plan.selected],
        objectives={
            candidate.agent_id: f"{candidate.role} for {candidate.task_id}"
            for candidate in swarm_plan.selected
        },
        idempotency_prefix="wave-wp9",
        correlation_id="corr-wp9",
    )
    return AdaptiveResult(
        assessment=assessment, plan=swarm_plan, wave=wave, runtime=runtime
    )


__all__ = [
    "AdapterRegistry",
    "AdaptiveResult",
    "DeterministicSwarmGateway",
    "WP9SwarmRuntime",
    "adapter_catalogue",
    "build_strategic_plan",
    "make_gateway",
    "run_adaptive_swarm",
    "tasks_from_plan",
]
