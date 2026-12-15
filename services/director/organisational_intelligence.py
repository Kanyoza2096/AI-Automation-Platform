"""Workspace-scoped organisational memory and measurable outcomes.

Memory writes require verified evidence and carry provenance. Reads are
workspace-scoped; a different workspace or tenant is denied. Memory never
mutates policy or grants execution authority.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .evidence_verification import EvidenceContractError, EvidenceRegistry


MEMORY_SCHEMA = "kdo.organisational-memory.v1"
GOAL_SCHEMA = "kdo.organisational-goal.v1"
MEMORY_KINDS = frozenset({"context", "goal", "knowledge", "outcome"})


class OrganisationalIntelligenceError(ValueError):
    pass


class MemoryAccessDenied(PermissionError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _text(value: Any, name: str, *, limit: int = 4000) -> str:
    value = str(value or "").strip()
    if not value:
        raise OrganisationalIntelligenceError(f"{name}_required")
    if len(value) > limit:
        raise OrganisationalIntelligenceError(f"{name}_too_long")
    return value


@dataclass(frozen=True)
class MemoryRecord:
    record_id: str
    tenant_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    kind: str
    content: str
    content_hash: str
    evidence_refs: tuple[str, ...]
    verified: bool
    created_at: str = field(default_factory=_now)
    supersedes: str | None = None
    schema_version: str = MEMORY_SCHEMA

    def __post_init__(self) -> None:
        for name in ("record_id", "tenant_id", "workspace_id", "mission_id", "task_id", "content"):
            _text(getattr(self, name), f"memory_{name}")
        if self.kind not in MEMORY_KINDS:
            raise OrganisationalIntelligenceError("memory_kind_invalid")
        if not isinstance(self.verified, bool):
            raise OrganisationalIntelligenceError("memory_verified_flag_invalid")
        if not self.evidence_refs or not all(
            isinstance(item, str) and item.strip() for item in self.evidence_refs
        ):
            raise OrganisationalIntelligenceError("memory_evidence_refs_invalid")
        expected = "sha256:" + hashlib.sha256(self.content.encode("utf-8")).hexdigest()
        if self.content_hash != expected:
            raise OrganisationalIntelligenceError("memory_content_hash_mismatch")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "record_id": self.record_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "kind": self.kind,
            "content": self.content,
            "content_hash": self.content_hash,
            "evidence_refs": list(self.evidence_refs),
            "verified": self.verified,
            "created_at": self.created_at,
            "supersedes": self.supersedes,
            "execution_authority_granted": False,
        }


@dataclass(frozen=True)
class GoalOutcome:
    goal_id: str
    tenant_id: str
    workspace_id: str
    mission_id: str
    task_id: str
    metric: str
    target: float
    actual: float
    evidence_refs: tuple[str, ...]
    verified: bool
    recorded_at: str = field(default_factory=_now)
    schema_version: str = GOAL_SCHEMA

    def __post_init__(self) -> None:
        for name in ("goal_id", "tenant_id", "workspace_id", "mission_id", "task_id", "metric"):
            _text(getattr(self, name), f"goal_{name}")
        for name in ("target", "actual"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise OrganisationalIntelligenceError(f"goal_{name}_invalid")
        if not isinstance(self.verified, bool):
            raise OrganisationalIntelligenceError("goal_verified_flag_invalid")
        if not self.evidence_refs or not all(
            isinstance(item, str) and item.strip() for item in self.evidence_refs
        ):
            raise OrganisationalIntelligenceError("goal_evidence_refs_invalid")

    @property
    def achieved(self) -> bool:
        return self.verified and self.actual >= self.target

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "goal_id": self.goal_id,
            "tenant_id": self.tenant_id,
            "workspace_id": self.workspace_id,
            "mission_id": self.mission_id,
            "task_id": self.task_id,
            "metric": self.metric,
            "target": self.target,
            "actual": self.actual,
            "achieved": self.achieved,
            "evidence_refs": list(self.evidence_refs),
            "verified": self.verified,
            "recorded_at": self.recorded_at,
            "execution_authority_granted": False,
        }


class OrganisationalIntelligence:
    def __init__(self, *, evidence_registry: EvidenceRegistry | None = None) -> None:
        self._records: dict[str, MemoryRecord] = {}
        self._goals: dict[str, GoalOutcome] = {}
        self._evidence_registry = evidence_registry

    def _validate_evidence(
        self, refs: tuple[str, ...], *, workspace_id: str, mission_id: str, task_id: str, kind: str
    ) -> None:
        if self._evidence_registry is None:
            raise OrganisationalIntelligenceError(
                f"{kind}_verification_authority_unavailable"
            )
        try:
            self._evidence_registry.validate_refs(
                refs, workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
            )
        except EvidenceContractError as exc:
            raise OrganisationalIntelligenceError(
                f"{kind}_evidence_invalid:{exc}"
            ) from exc

    def write(self, record: MemoryRecord) -> MemoryRecord:
        if not isinstance(record, MemoryRecord):
            raise OrganisationalIntelligenceError("memory_record_required")
        if not record.verified:
            raise OrganisationalIntelligenceError("memory_write_requires_verified_evidence")
        self._validate_evidence(
            record.evidence_refs,
            workspace_id=record.workspace_id,
            mission_id=record.mission_id,
            task_id=record.task_id,
            kind="memory",
        )
        existing = self._records.get(record.record_id)
        if existing is not None:
            return existing
        self._records[record.record_id] = record
        return record

    def read(
        self,
        *,
        record_id: str,
        tenant_id: str,
        workspace_id: str,
    ) -> MemoryRecord:
        record = self._records.get(str(record_id))
        if record is None:
            raise OrganisationalIntelligenceError("memory_record_not_found")
        if record.tenant_id != str(tenant_id) or record.workspace_id != str(workspace_id):
            raise MemoryAccessDenied("memory_cross_workspace_denied")
        return record

    def query(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        kind: str | None = None,
    ) -> tuple[MemoryRecord, ...]:
        if kind is not None and kind not in MEMORY_KINDS:
            raise OrganisationalIntelligenceError("memory_kind_invalid")
        return tuple(
            record
            for record in self._records.values()
            if record.tenant_id == str(tenant_id)
            and record.workspace_id == str(workspace_id)
            and (kind is None or record.kind == kind)
        )

    def record_goal(self, outcome: GoalOutcome) -> GoalOutcome:
        if not outcome.verified:
            raise OrganisationalIntelligenceError("goal_write_requires_verified_evidence")
        self._validate_evidence(
            outcome.evidence_refs,
            workspace_id=outcome.workspace_id,
            mission_id=outcome.mission_id,
            task_id=outcome.task_id,
            kind="goal",
        )
        existing = self._goals.get(outcome.goal_id)
        if existing is not None:
            return existing
        self._goals[outcome.goal_id] = outcome
        return outcome

    def goals(
        self, *, tenant_id: str, workspace_id: str
    ) -> tuple[GoalOutcome, ...]:
        return tuple(
            goal
            for goal in self._goals.values()
            if goal.tenant_id == str(tenant_id) and goal.workspace_id == str(workspace_id)
        )


class PersistentOrganisationalIntelligence:
    """Evidence-gated organisational memory backed by the canonical durable store."""

    def __init__(
        self,
        *,
        store: Any,
        evidence_registry: EvidenceRegistry | None,
    ) -> None:
        if store is None:
            raise OrganisationalIntelligenceError("memory_persistence_store_required")
        self._store = store
        self._evidence_registry = evidence_registry

    def _validate_evidence(
        self, refs: tuple[str, ...], *, workspace_id: str, mission_id: str, task_id: str, kind: str
    ) -> None:
        if self._evidence_registry is None:
            raise OrganisationalIntelligenceError(
                f"{kind}_verification_authority_unavailable"
            )
        try:
            self._evidence_registry.validate_refs(
                refs, workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
            )
        except EvidenceContractError as exc:
            raise OrganisationalIntelligenceError(
                f"{kind}_evidence_invalid:{exc}"
            ) from exc

    @staticmethod
    def _memory(payload: Mapping[str, Any]) -> MemoryRecord:
        return MemoryRecord(
            record_id=str(payload.get("record_id") or ""),
            tenant_id=str(payload.get("tenant_id") or ""),
            workspace_id=str(payload.get("workspace_id") or ""),
            mission_id=str(payload.get("mission_id") or ""),
            task_id=str(payload.get("task_id") or ""),
            kind=str(payload.get("kind") or ""),
            content=str(payload.get("content") or ""),
            content_hash=str(payload.get("content_hash") or ""),
            evidence_refs=tuple(str(value) for value in (payload.get("evidence_refs") or ())),
            verified=payload.get("verified") is True,
            created_at=str(payload.get("created_at") or _now()),
            supersedes=payload.get("supersedes"),
            schema_version=str(payload.get("schema_version") or MEMORY_SCHEMA),
        )

    @staticmethod
    def _goal(payload: Mapping[str, Any]) -> GoalOutcome:
        return GoalOutcome(
            goal_id=str(payload.get("goal_id") or ""),
            tenant_id=str(payload.get("tenant_id") or ""),
            workspace_id=str(payload.get("workspace_id") or ""),
            mission_id=str(payload.get("mission_id") or ""),
            task_id=str(payload.get("task_id") or ""),
            metric=str(payload.get("metric") or ""),
            target=payload.get("target"),
            actual=payload.get("actual"),
            evidence_refs=tuple(str(value) for value in (payload.get("evidence_refs") or ())),
            verified=payload.get("verified") is True,
            recorded_at=str(payload.get("recorded_at") or _now()),
            schema_version=str(payload.get("schema_version") or GOAL_SCHEMA),
        )

    async def write(self, record: MemoryRecord) -> MemoryRecord:
        if not isinstance(record, MemoryRecord):
            raise OrganisationalIntelligenceError("memory_record_required")
        if record.verified is not True:
            raise OrganisationalIntelligenceError(
                "memory_write_requires_verified_evidence"
            )
        self._validate_evidence(
            record.evidence_refs,
            workspace_id=record.workspace_id,
            mission_id=record.mission_id,
            task_id=record.task_id,
            kind="memory",
        )
        if record.supersedes:
            prior = await self._store.get_memory(
                record_id=record.supersedes,
                tenant_id=record.tenant_id,
                workspace_id=record.workspace_id,
            )
            if prior is None:
                raise OrganisationalIntelligenceError(
                    "memory_superseded_record_not_found"
                )
        try:
            await self._store.save_memory(record.to_dict())
        except Exception as exc:
            raise OrganisationalIntelligenceError(
                "memory_persistence_unconfirmed"
            ) from exc
        return record

    async def read(
        self, *, record_id: str, tenant_id: str, workspace_id: str
    ) -> MemoryRecord:
        payload = await self._store.get_memory(
            record_id=str(record_id),
            tenant_id=str(tenant_id),
            workspace_id=str(workspace_id),
        )
        if payload is None:
            raise OrganisationalIntelligenceError("memory_record_not_found")
        record = self._memory(payload)
        if record.tenant_id != str(tenant_id) or record.workspace_id != str(workspace_id):
            raise MemoryAccessDenied("memory_cross_workspace_denied")
        return record

    async def query(
        self, *, tenant_id: str, workspace_id: str, kind: str | None = None,
        limit: int = 100,
    ) -> tuple[MemoryRecord, ...]:
        if kind is not None and kind not in MEMORY_KINDS:
            raise OrganisationalIntelligenceError("memory_kind_invalid")
        if not str(tenant_id or "").strip() or not str(workspace_id or "").strip():
            raise OrganisationalIntelligenceError("memory_tenant_workspace_required")
        payloads = await self._store.list_memory(
            tenant_id=str(tenant_id),
            workspace_id=str(workspace_id),
            kind=kind,
            limit=limit,
        )
        records = tuple(self._memory(payload) for payload in payloads)
        if any(
            item.tenant_id != str(tenant_id)
            or item.workspace_id != str(workspace_id)
            for item in records
        ):
            raise MemoryAccessDenied("memory_cross_workspace_denied")
        return records

    async def record_goal(self, outcome: GoalOutcome) -> GoalOutcome:
        if not isinstance(outcome, GoalOutcome):
            raise OrganisationalIntelligenceError("goal_outcome_required")
        if outcome.verified is not True:
            raise OrganisationalIntelligenceError(
                "goal_write_requires_verified_evidence"
            )
        self._validate_evidence(
            outcome.evidence_refs,
            workspace_id=outcome.workspace_id,
            mission_id=outcome.mission_id,
            task_id=outcome.task_id,
            kind="goal",
        )
        try:
            await self._store.save_goal(outcome.to_dict())
        except Exception as exc:
            raise OrganisationalIntelligenceError(
                "goal_persistence_unconfirmed"
            ) from exc
        return outcome

    async def goals(
        self, *, tenant_id: str, workspace_id: str, limit: int = 100
    ) -> tuple[GoalOutcome, ...]:
        if not str(tenant_id or "").strip() or not str(workspace_id or "").strip():
            raise OrganisationalIntelligenceError("goal_tenant_workspace_required")
        payloads = await self._store.list_goals(
            tenant_id=str(tenant_id),
            workspace_id=str(workspace_id),
            limit=limit,
        )
        outcomes = tuple(self._goal(payload) for payload in payloads)
        if any(
            item.tenant_id != str(tenant_id)
            or item.workspace_id != str(workspace_id)
            for item in outcomes
        ):
            raise MemoryAccessDenied("goal_cross_workspace_denied")
        return outcomes


def build_memory_record(
    *,
    record_id: str,
    tenant_id: str,
    workspace_id: str,
    mission_id: str,
    task_id: str,
    kind: str,
    content: str,
    evidence_refs: tuple[str, ...],
    verified: bool,
    supersedes: str | None = None,
) -> MemoryRecord:
    return MemoryRecord(
        record_id=record_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
        mission_id=mission_id,
        task_id=task_id,
        kind=kind,
        content=content,
        content_hash="sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest(),
        evidence_refs=evidence_refs,
        verified=verified,
        supersedes=supersedes,
    )


__all__ = [
    "GoalOutcome",
    "MEMORY_KINDS",
    "MemoryAccessDenied",
    "MemoryRecord",
    "OrganisationalIntelligence",
    "OrganisationalIntelligenceError",
    "PersistentOrganisationalIntelligence",
    "build_memory_record",
]
