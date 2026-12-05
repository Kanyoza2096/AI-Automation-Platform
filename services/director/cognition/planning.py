"""Dependency-aware plan evaluation for Director candidates.

A plan is a dependency-closed set of tasks rooted at an admitted candidate.
The evaluator promotes a low-utility prerequisite when an admitted dependent
needs it, rejects plans whose dependencies are missing or terminal-failed, and
applies a bounded per-cycle capacity. It never executes a task.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..models import Status, Task
from .trace import DecisionCandidate

PLANNING_VERSION = "director-planning-v2.0"

_PLANNABLE_STATUSES = {
    Status.PLANNED.value,
    Status.APPROVAL.value,
    Status.APPROVED.value,
    Status.APPROVED_PENDING_EXECUTION.value,
}
_SUCCESS_TERMINAL = {Status.COMPLETED.value, Status.VERIFIED.value}
_FAILED_TERMINAL = {
    Status.FAILED.value,
    Status.SKIPPED.value,
    Status.CANCELLED.value,
    Status.INEFFECTIVE.value,
    Status.BLOCKED.value,
}
_RISK_SCORE = {"low": 0.0, "medium": 0.33, "high": 0.66, "critical": 1.0}


def _status_value(task: Task) -> str:
    return str(getattr(getattr(task, "status", None), "value", getattr(task, "status", "")) or "")


def _risk_value(task: Task) -> str:
    return str(
        getattr(getattr(task, "risk", None), "value", getattr(task, "risk", "medium"))
        or "medium"
    ).lower()


@dataclass(frozen=True)
class PlanCandidate:
    plan_id: str
    root_task_id: Optional[str]
    task_ids: Tuple[str, ...]
    expected_utility: float
    risk_adjusted_utility: float
    risk_score: float
    confidence: float
    dependency_depth: int
    feasible: bool
    rejection_reason: Optional[str] = None
    rationale: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "root_task_id": self.root_task_id,
            "task_ids": list(self.task_ids),
            "expected_utility": round(float(self.expected_utility), 6),
            "risk_adjusted_utility": round(float(self.risk_adjusted_utility), 6),
            "risk_score": round(float(self.risk_score), 6),
            "confidence": round(float(self.confidence), 6),
            "dependency_depth": int(self.dependency_depth),
            "feasible": bool(self.feasible),
            "rejection_reason": self.rejection_reason,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class PlanReport:
    plans: Tuple[PlanCandidate, ...] = ()
    chosen_plan: Optional[PlanCandidate] = None
    chosen_task_ids: Tuple[str, ...] = ()
    promoted_task_ids: Tuple[str, ...] = ()
    blocked_task_ids: Tuple[str, ...] = ()
    capacity_suppressed_ids: Tuple[str, ...] = ()
    version: str = PLANNING_VERSION

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "plan_count": len(self.plans),
            "plans": [plan.to_dict() for plan in self.plans[:12]],
            "chosen_plan": self.chosen_plan.to_dict() if self.chosen_plan else None,
            "chosen_task_ids": list(self.chosen_task_ids),
            "promoted_task_ids": list(self.promoted_task_ids),
            "blocked_task_ids": list(self.blocked_task_ids),
            "capacity_suppressed_ids": list(self.capacity_suppressed_ids),
        }


class PlanEvaluator:
    def build(
        self,
        candidates: Sequence[DecisionCandidate],
        tasks: Mapping[str, Task],
        *,
        root_candidates: Optional[Sequence[DecisionCandidate]] = None,
        max_actions: int = 12,
        top_k: int = 8,
    ) -> PlanReport:
        by_id = {
            str(candidate.task_id): candidate
            for candidate in candidates
            if candidate.kind == "task" and candidate.task_id
        }
        roots = list(root_candidates) if root_candidates is not None else [
            candidate for candidate in candidates
            if candidate.kind == "task" and candidate.task_id and candidate.eligible
        ]
        roots = [candidate for candidate in roots if candidate.task_id]
        roots.sort(key=lambda candidate: (-candidate.utility_score, candidate.candidate_id))

        closures: Dict[str, Tuple[Tuple[str, ...], int, Optional[str]]] = {}
        for candidate in roots:
            closures[candidate.task_id] = self._closure(
                candidate.task_id, by_id, tasks,
            )

        plans: List[PlanCandidate] = []
        for candidate in roots[:max(1, int(top_k))]:
            task_ids, depth, reason = closures[candidate.task_id]
            plans.append(self._plan(candidate.task_id, task_ids, depth, reason, by_id, tasks))

        chosen_ids: List[str] = []
        blocked: List[str] = []
        for candidate in roots:
            task_ids, _, reason = closures[candidate.task_id]
            if reason:
                blocked.append(candidate.task_id)
                continue
            for task_id in task_ids:
                if task_id not in chosen_ids:
                    chosen_ids.append(task_id)

        chosen_ids.sort(key=lambda task_id: self._order_key(task_id, by_id, tasks))
        capacity_suppressed: List[str] = []
        limit = max(1, int(max_actions))
        if len(chosen_ids) > limit:
            capacity_suppressed = chosen_ids[limit:]
            chosen_ids = chosen_ids[:limit]

        eligible_ids = {candidate.task_id for candidate in roots if candidate.task_id}
        promoted = tuple(task_id for task_id in chosen_ids if task_id not in eligible_ids)
        chosen_plan = self._plan(
            None, tuple(chosen_ids), 0, None, by_id, tasks,
            root_task_id=None,
        ) if chosen_ids else None

        if chosen_plan is not None:
            plans.insert(0, chosen_plan)
        plans.sort(key=lambda plan: (-plan.risk_adjusted_utility, plan.plan_id))
        return PlanReport(
            plans=tuple(plans),
            chosen_plan=chosen_plan,
            chosen_task_ids=tuple(chosen_ids),
            promoted_task_ids=promoted,
            blocked_task_ids=tuple(sorted(blocked)),
            capacity_suppressed_ids=tuple(capacity_suppressed),
        )

    def _closure(
        self,
        root_id: str,
        by_id: Mapping[str, DecisionCandidate],
        tasks: Mapping[str, Task],
    ) -> Tuple[Tuple[str, ...], int, Optional[str]]:
        stack: List[Tuple[str, int]] = [(root_id, 0)]
        visited: Dict[str, int] = {}
        reason: Optional[str] = None
        while stack:
            task_id, depth = stack.pop()
            if task_id in visited:
                visited[task_id] = max(visited[task_id], depth)
                continue
            task = tasks.get(task_id)
            if task is None:
                reason = f"missing_task:{task_id}"
                continue
            status = _status_value(task)
            if task_id != root_id:
                if status in _SUCCESS_TERMINAL:
                    continue
                if status in _FAILED_TERMINAL:
                    reason = f"dependency_terminal:{task_id}"
                    continue
            candidate = by_id.get(task_id)
            if candidate is None:
                reason = f"missing_candidate:{task_id}"
                continue
            if not candidate.eligible and task_id == root_id:
                reason = f"root_ineligible:{task_id}"
                continue
            if not candidate.eligible and status not in _PLANNABLE_STATUSES:
                reason = f"dependency_ineligible:{task_id}"
                continue
            visited[task_id] = depth
            for dependency in getattr(task, "depends_on", None) or []:
                stack.append((str(dependency), depth + 1))
        ordered = tuple(sorted(visited, key=lambda task_id: (visited[task_id], task_id)))
        depth = max(visited.values(), default=0)
        return ordered, depth, reason

    def _plan(
        self,
        root_id: Optional[str],
        task_ids: Sequence[str],
        depth: int,
        reason: Optional[str],
        by_id: Mapping[str, DecisionCandidate],
        tasks: Mapping[str, Task],
        *,
        root_task_id: Optional[str] = "",
    ) -> PlanCandidate:
        candidates = [by_id[task_id] for task_id in task_ids if task_id in by_id]
        utilities = [float(candidate.utility_score) for candidate in candidates]
        expected = sum(utilities)
        risk = max(
            (_RISK_SCORE.get(_risk_value(tasks[task_id]), 0.33)
             for task_id in task_ids if task_id in tasks),
            default=0.0,
        )
        confidence = min(
            (float(candidate.calibrated_confidence) for candidate in candidates),
            default=0.0,
        )
        risk_adjusted = expected - risk * 20.0 - max(0, len(task_ids) - 1) * 0.5
        plan_id = "plan_" + hashlib.sha256(
            "|".join(task_ids).encode("utf-8")
        ).hexdigest()[:16]
        return PlanCandidate(
            plan_id=plan_id,
            root_task_id=root_task_id if root_task_id != "" else root_id,
            task_ids=tuple(task_ids),
            expected_utility=expected,
            risk_adjusted_utility=risk_adjusted,
            risk_score=risk,
            confidence=confidence,
            dependency_depth=depth,
            feasible=reason is None,
            rejection_reason=reason,
            rationale=(
                f"{len(task_ids)} task(s), expected utility {expected:.1f}, "
                f"risk {risk:.2f}, depth {depth}"
            ),
        )

    @staticmethod
    def _order_key(
        task_id: str,
        by_id: Mapping[str, DecisionCandidate],
        tasks: Mapping[str, Task],
    ) -> Tuple[int, float, str]:
        depth = PlanEvaluator._task_depth(task_id, tasks)
        candidate = by_id.get(task_id)
        utility = float(candidate.utility_score) if candidate else 0.0
        return depth, -utility, task_id

    @staticmethod
    def _task_depth(
        task_id: str,
        tasks: Mapping[str, Task],
        seen: set | None = None,
    ) -> int:
        visited = seen if seen is not None else set()
        if task_id in visited:
            return 0
        task = tasks.get(task_id)
        if task is None:
            return 0
        dependencies = [str(item) for item in (getattr(task, "depends_on", None) or [])]
        if not dependencies:
            return 0
        visited.add(task_id)
        return 1 + max(
            (PlanEvaluator._task_depth(dependency, tasks, visited) for dependency in dependencies),
            default=0,
        )


__all__ = [
    "PLANNING_VERSION",
    "PlanCandidate",
    "PlanReport",
    "PlanEvaluator",
]
