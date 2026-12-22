"""Workspace-scoped skill outcomes and bounded advisory learning signals.

Outcomes are evidence about what a skill plan did. They are not verification:
every signal is ``advisory_only``, ``verified=False`` and
``grants_publish_authority=False``. The existing OODA learner still requires an
independent signed verifier before a signal can become a learning cycle, so an
advisory signal here is deliberately not admissible for that ingest path.
"""
from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from .contracts import (
    STEP_COMPLETED,
    STEP_PARTIAL,
    SkillExecutionRecord,
    SkillOutcome,
    utcnow,
)

logger = logging.getLogger("kdo.director.skills.outcomes")

_VALUE_BY_STATUS = {
    STEP_COMPLETED: 1.0,
    STEP_PARTIAL: 0.5,
}
_ADVISORY_SIGNAL_SCHEMA = "kdo.skill.advisory-outcome-signal.v1"


def _hash_ref(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class SkillOutcomeSignal:
    signal_id: str
    workspace_id: str
    mission_id: str
    plan_id: str
    execution_id: str
    capability: str
    skill_id: str
    skill_version: str
    status: str
    value: float
    evidence_ref_hashes: tuple[str, ...]
    recorded_at: str = field(default_factory=utcnow)
    advisory_only: bool = True
    verified: bool = False
    grants_publish_authority: bool = False
    admissible_for_ooda: bool = False
    schema_version: str = _ADVISORY_SIGNAL_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "signal_id": self.signal_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "plan_id": self.plan_id,
            "execution_id": self.execution_id,
            "capability": self.capability,
            "skill_id": self.skill_id,
            "skill_version": self.skill_version,
            "status": self.status,
            "value": self.value,
            "evidence_ref_hashes": list(self.evidence_ref_hashes),
            "recorded_at": self.recorded_at,
            "advisory_only": self.advisory_only,
            "verified": self.verified,
            "grants_publish_authority": self.grants_publish_authority,
            "admissible_for_ooda": self.admissible_for_ooda,
        }


class SkillOutcomeLedger:
    """Record plan outcomes and expose bounded advisory selection hints."""

    def __init__(
        self,
        *,
        store: Any | None = None,
        limit: int = 2000,
        advisory_sink: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        self.store = store
        self.limit = max(1, int(limit))
        self.advisory_sink = advisory_sink
        self._outcomes: list[SkillOutcome] = []
        self._signals: list[SkillOutcomeSignal] = []

    def record(self, execution: SkillExecutionRecord, *, actor_id: str = "director", persist: bool = True) -> tuple[SkillOutcome, ...]:
        if not isinstance(execution, SkillExecutionRecord):
            raise TypeError("skill_outcome_execution_invalid")
        outcomes: list[SkillOutcome] = []
        for result in execution.step_results:
            if result.status in (STEP_COMPLETED, STEP_PARTIAL):
                value = _VALUE_BY_STATUS[result.status]
            else:
                value = 0.0
            outcome = SkillOutcome(
                outcome_id="skilloutcome:" + hashlib.sha256(
                    f"{execution.execution_id}|{result.step_id}".encode("utf-8")
                ).hexdigest()[:32],
                workspace_id=execution.workspace_id,
                mission_id=execution.mission_id,
                plan_id=execution.plan_id,
                execution_id=execution.execution_id,
                capability=result.capability,
                skill_id=result.skill_id,
                skill_version=result.skill_version,
                status=execution.status,
                value=value,
                evidence_refs=result.evidence_refs,
            )
            outcomes.append(outcome)
            self._outcomes.append(outcome)
            signal = self._signal(outcome)
            self._signals.append(signal)
            if self.advisory_sink is not None:
                try:
                    self.advisory_sink(signal.to_dict())
                except Exception:
                    logger.warning("director_skill_advisory_sink_failed", exc_info=True)
        if len(self._outcomes) > self.limit:
            del self._outcomes[: len(self._outcomes) - self.limit]
        if len(self._signals) > self.limit:
            del self._signals[: len(self._signals) - self.limit]
        if self.store is not None and outcomes and persist:
            persist_outcomes = getattr(self.store, "record_outcomes", None)
            if callable(persist_outcomes):
                try:
                    persist_outcomes([item.to_dict() for item in outcomes], actor_id=actor_id)
                except Exception:
                    logger.warning("director_skill_outcome_persistence_failed", exc_info=True)
        return tuple(outcomes)

    def outcomes(self, workspace_id: str, *, limit: int = 100) -> tuple[SkillOutcome, ...]:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise ValueError("skill_outcome_workspace_required")
        if self.store is not None:
            read = getattr(self.store, "list_outcomes", None)
            if callable(read):
                try:
                    rows = read(workspace, limit=limit)
                    return tuple(_outcome_from_dict(row) for row in rows if isinstance(row, Mapping))
                except Exception:
                    logger.warning("director_skill_outcome_read_failed", exc_info=True)
        return tuple(
            item for item in self._outcomes if item.workspace_id == workspace
        )[-max(1, min(int(limit), self.limit)) :]

    def bounded_signals(self, workspace_id: str, *, limit: int = 100) -> tuple[SkillOutcomeSignal, ...]:
        workspace = str(workspace_id or "").strip()
        if not workspace:
            raise ValueError("skill_outcome_workspace_required")
        return tuple(item for item in self._signals if item.workspace_id == workspace)[-max(1, min(int(limit), self.limit)) :]

    def selection_hint(self, workspace_id: str, capability: str) -> dict[str, Any]:
        """Return an advisory success hint for one capability. Never authority."""
        workspace = str(workspace_id or "").strip()
        target = str(capability or "").strip()
        if not workspace or not target:
            raise ValueError("skill_outcome_scope_required")
        values = [
            item.value for item in self._outcomes
            if item.workspace_id == workspace and item.capability == target
        ]
        if not values:
            return {
                "capability": target,
                "samples": 0,
                "mean_value": 0.0,
                "advisory_only": True,
                "verified": False,
                "grants_publish_authority": False,
            }
        return {
            "capability": target,
            "samples": len(values),
            "mean_value": round(sum(values) / len(values), 6),
            "advisory_only": True,
            "verified": False,
            "grants_publish_authority": False,
        }

    def to_ooda_candidate(self, signal: SkillOutcomeSignal) -> dict[str, Any]:
        """Describe the signal for an OODA consumer without making it admissible.

        ``OODALearner.ingest`` requires an independently verified cycle. This
        candidate states that explicitly so an advisory skill outcome can never
        be mistaken for a verified learning cycle.
        """
        payload = signal.to_dict()
        payload.update(
            {
                "ooda_candidate": True,
                "admissible_for_ooda": False,
                "reason": "advisory_unverified_skill_outcome",
                "requires": "independent signed verifier per WP-04",
            }
        )
        return payload

    def _signal(self, outcome: SkillOutcome) -> SkillOutcomeSignal:
        return SkillOutcomeSignal(
            signal_id="skillsignal:" + hashlib.sha256(outcome.outcome_id.encode("utf-8")).hexdigest()[:32],
            workspace_id=outcome.workspace_id,
            mission_id=outcome.mission_id,
            plan_id=outcome.plan_id,
            execution_id=outcome.execution_id,
            capability=outcome.capability,
            skill_id=outcome.skill_id,
            skill_version=outcome.skill_version,
            status=outcome.status,
            value=outcome.value,
            evidence_ref_hashes=tuple(_hash_ref(ref) for ref in outcome.evidence_refs),
        )


def _outcome_from_dict(row: Mapping[str, Any]) -> SkillOutcome:
    return SkillOutcome(
        outcome_id=str(row.get("outcome_id") or ""),
        workspace_id=str(row.get("workspace_id") or ""),
        mission_id=str(row.get("mission_id") or ""),
        plan_id=str(row.get("plan_id") or ""),
        execution_id=str(row.get("execution_id") or ""),
        capability=str(row.get("capability") or ""),
        skill_id=str(row.get("skill_id") or ""),
        skill_version=str(row.get("skill_version") or ""),
        status=str(row.get("status") or ""),
        value=float(row.get("value") or 0.0),
        evidence_refs=tuple(str(item) for item in row.get("evidence_refs") or ()),
    )


__all__ = ["SkillOutcomeLedger", "SkillOutcomeSignal"]
