"""Durable persistence adapter for WP13 organisational intelligence.

Uses the existing server-side agent_memories table. WP13 records are namespaced
by a reserved Director agent identity and carry tenant/workspace/mission/task
and signed-evidence provenance in integrity-protected metadata. This adapter
requires a privileged server-side database client; it must never be exposed to
browser clients. It grants no execution authority.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from .organisational_intelligence import (
    GoalOutcome,
    MemoryAccessDenied,
    MemoryRecord,
    OrganisationalIntelligenceError,
)
from .evidence_verification import EvidenceContractError, EvidenceRegistry

DIRECTOR_MEMORY_AGENT_ID = "kdo-director-organisational-intelligence"
DIRECTOR_MEMORY_SOURCE = "director.organisation_intelligence"
_RECORD_TYPE_MEMORY = "wp13_memory_record"
_RECORD_TYPE_GOAL = "wp13_goal_outcome"
_KIND_MAP = {
    "context": "decision_context",
    "goal": "fact",
    "knowledge": "fact",
    "outcome": "observation",
}


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return dict(value) if isinstance(value, Mapping) else {}


class SupabaseOrganisationalIntelligenceStore:
    """Workspace-scoped, restart-safe WP13 storage over agent_memories.

    The adapter deliberately uses the existing V71.3 table instead of
    introducing a parallel memory store. All reads and writes are scoped by
    both workspace_id and the reserved Director agent_id; tenant and
    mission/task provenance are verified from integrity-protected metadata.
    """

    def __init__(
        self, db: Any, *, evidence_registry: EvidenceRegistry | None = None
    ) -> None:
        if db is None or not callable(getattr(db, "table", None)):
            raise RuntimeError("wp13_durable_database_client_required")
        self.db = db
        self.evidence_registry = evidence_registry

    def _validate_evidence(
        self, refs: tuple[str, ...], *, workspace_id: str, mission_id: str,
        task_id: str, record_kind: str,
    ) -> None:
        if self.evidence_registry is None:
            raise OrganisationalIntelligenceError(
                f"{record_kind}_verification_authority_unavailable"
            )
        try:
            self.evidence_registry.validate_refs(
                refs, workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
            )
        except EvidenceContractError as exc:
            raise OrganisationalIntelligenceError(
                f"{record_kind}_evidence_invalid:{exc}"
            ) from exc

    @staticmethod
    def _agent_memory(
        *, memory_id: str, workspace_id: str, kind: str, subject: str,
        content: str, created_at: str, supersedes: str | None,
        metadata: Mapping[str, Any],
    ):
        from services.v71_3_agent_memory import AgentMemory, MemoryKind, MemoryStatus

        obj = AgentMemory(
            memory_id=memory_id,
            workspace_id=workspace_id,
            agent_id=DIRECTOR_MEMORY_AGENT_ID,
            kind=MemoryKind(kind),
            subject=subject,
            content=content,
            source=DIRECTOR_MEMORY_SOURCE,
            confidence=1.0,
            created_at=created_at,
            expires_at=None,
            sensitivity="normal",
            status=MemoryStatus.ACTIVE,
            supersedes_memory_id=supersedes,
            metadata=dict(metadata),
            memory_fingerprint="",
        )
        return AgentMemory(
            **{**obj.__dict__, "memory_fingerprint": obj.fingerprint()}
        )

    def _read_row(self, *, memory_id: str, workspace_id: str) -> dict[str, Any] | None:
        response = (
            self.db.table("agent_memories")
            .select("*")
            .eq("memory_id", memory_id)
            .eq("workspace_id", workspace_id)
            .eq("agent_id", DIRECTOR_MEMORY_AGENT_ID)
            .limit(1)
            .execute()
        )
        rows = getattr(response, "data", None) or []
        return dict(rows[0]) if rows else None

    @staticmethod
    def _validate_row(row: Mapping[str, Any], *, workspace_id: str) -> dict[str, Any]:
        from services.v71_3_agent_memory import AgentMemory, MemoryKind, MemoryStatus

        metadata = _json_object(row.get("metadata"))
        try:
            obj = AgentMemory(
                memory_id=str(row["memory_id"]),
                workspace_id=str(row["workspace_id"]),
                agent_id=str(row["agent_id"]),
                kind=MemoryKind(str(row["kind"])),
                subject=str(row["subject"]),
                content=str(row["content"]),
                source=str(row["source"]),
                confidence=float(row.get("confidence", 1.0)),
                created_at=str(row["created_at"]),
                expires_at=row.get("expires_at"),
                sensitivity=str(row.get("sensitivity") or "normal"),
                status=MemoryStatus(str(row["status"])),
                supersedes_memory_id=row.get("supersedes_memory_id"),
                metadata=metadata,
                memory_fingerprint=str(row["memory_fingerprint"]),
            )
        except Exception as exc:
            raise OrganisationalIntelligenceError("wp13_durable_memory_record_invalid") from exc
        if (
            obj.workspace_id != workspace_id
            or obj.agent_id != DIRECTOR_MEMORY_AGENT_ID
            or obj.source != DIRECTOR_MEMORY_SOURCE
            or obj.memory_fingerprint != obj.fingerprint()
        ):
            raise OrganisationalIntelligenceError("wp13_durable_memory_integrity_failed")
        return {"agent_memory": obj, "metadata": metadata}

    def write_memory(self, record: MemoryRecord) -> MemoryRecord:
        if not isinstance(record, MemoryRecord) or not record.verified:
            raise OrganisationalIntelligenceError("memory_write_requires_verified_evidence")
        self._validate_evidence(
            record.evidence_refs, workspace_id=record.workspace_id,
            mission_id=record.mission_id, task_id=record.task_id, record_kind="memory"
        )
        row = self._read_row(memory_id=record.record_id, workspace_id=record.workspace_id)
        if row:
            decoded = self._validate_row(row, workspace_id=record.workspace_id)
            existing = self._memory_from_row(decoded)
            if existing != record:
                raise OrganisationalIntelligenceError("wp13_memory_id_conflict")
            return existing

        metadata = {
            "wp13_record_type": _RECORD_TYPE_MEMORY,
            "schema_version": record.schema_version,
            "record_kind": record.kind,
            "tenant_id": record.tenant_id,
            "mission_id": record.mission_id,
            "task_id": record.task_id,
            "content_hash": record.content_hash,
            "evidence_refs": list(record.evidence_refs),
            "verified": record.verified,
        }
        kind = _KIND_MAP[record.kind]
        agent_memory = self._agent_memory(
            memory_id=record.record_id,
            workspace_id=record.workspace_id,
            kind=kind,
            subject=f"wp13:{record.kind}:{record.record_id}",
            content=record.content,
            created_at=record.created_at,
            supersedes=record.supersedes,
            metadata=metadata,
        )
        payload = {
            **agent_memory.canonical_payload(),
            "memory_fingerprint": agent_memory.memory_fingerprint,
        }
        try:
            self.db.table("agent_memories").insert(payload).execute()
        except Exception:
            # A concurrent idempotent insert may win. Re-read and accept only
            # an exact same immutable record; never overwrite an existing row.
            row = self._read_row(memory_id=record.record_id, workspace_id=record.workspace_id)
            if not row:
                raise OrganisationalIntelligenceError("wp13_durable_memory_write_failed")
            decoded = self._validate_row(row, workspace_id=record.workspace_id)
            existing = self._memory_from_row(decoded)
            if existing != record:
                raise OrganisationalIntelligenceError("wp13_memory_id_conflict")
            return existing
        return record

    def _memory_from_row(self, decoded: Mapping[str, Any]) -> MemoryRecord:
        obj = decoded["agent_memory"]
        metadata = decoded["metadata"]
        if metadata.get("wp13_record_type") != _RECORD_TYPE_MEMORY:
            raise OrganisationalIntelligenceError("wp13_memory_record_type_mismatch")
        if not metadata.get("verified") or not metadata.get("tenant_id"):
            raise OrganisationalIntelligenceError("wp13_memory_provenance_missing")
        content_hash = "sha256:" + hashlib.sha256(obj.content.encode("utf-8")).hexdigest()
        if metadata.get("content_hash") != content_hash:
            raise OrganisationalIntelligenceError("wp13_memory_content_hash_mismatch")
        kind = str(metadata.get("record_kind") or "")
        if kind not in _KIND_MAP or _KIND_MAP[kind] != obj.kind.value:
            raise OrganisationalIntelligenceError("wp13_memory_kind_invalid")
        record = MemoryRecord(
            record_id=obj.memory_id,
            tenant_id=str(metadata["tenant_id"]),
            workspace_id=obj.workspace_id,
            mission_id=str(metadata.get("mission_id") or ""),
            task_id=str(metadata.get("task_id") or ""),
            kind=kind,
            content=obj.content,
            content_hash=content_hash,
            evidence_refs=tuple(metadata.get("evidence_refs") or ()),
            verified=True,
            created_at=obj.created_at,
            supersedes=obj.supersedes_memory_id,
        )
        self._validate_evidence(
            record.evidence_refs, workspace_id=record.workspace_id,
            mission_id=record.mission_id, task_id=record.task_id, record_kind="memory"
        )
        return record

    def read_memory(
        self, *, record_id: str, tenant_id: str, workspace_id: str
    ) -> MemoryRecord:
        row = self._read_row(memory_id=record_id, workspace_id=workspace_id)
        if row is None:
            raise OrganisationalIntelligenceError("memory_record_not_found")
        decoded = self._validate_row(row, workspace_id=workspace_id)
        record = self._memory_from_row(decoded)
        if record.tenant_id != tenant_id or record.workspace_id != workspace_id:
            raise MemoryAccessDenied("memory_cross_workspace_denied")
        return record

    def query_memory(
        self, *, tenant_id: str, workspace_id: str, kind: str | None = None
    ) -> tuple[MemoryRecord, ...]:
        query = (
            self.db.table("agent_memories")
            .select("*")
            .eq("workspace_id", workspace_id)
            .eq("agent_id", DIRECTOR_MEMORY_AGENT_ID)
            .eq("source", DIRECTOR_MEMORY_SOURCE)
        )
        response = query.order("created_at", desc=False).execute()
        records = []
        for raw in getattr(response, "data", None) or []:
            decoded = self._validate_row(raw, workspace_id=workspace_id)
            metadata = decoded["metadata"]
            if metadata.get("wp13_record_type") != _RECORD_TYPE_MEMORY:
                continue
            record = self._memory_from_row(decoded)
            if record.tenant_id != tenant_id:
                continue
            if kind is None or record.kind == kind:
                records.append(record)
        return tuple(records)

    def record_goal(self, outcome: GoalOutcome) -> GoalOutcome:
        if not isinstance(outcome, GoalOutcome) or not outcome.verified:
            raise OrganisationalIntelligenceError("goal_write_requires_verified_evidence")
        self._validate_evidence(
            outcome.evidence_refs, workspace_id=outcome.workspace_id,
            mission_id=outcome.mission_id, task_id=outcome.task_id, record_kind="goal"
        )
        memory_id = f"wp13-goal:{outcome.goal_id}"
        row = self._read_row(memory_id=memory_id, workspace_id=outcome.workspace_id)
        if row:
            decoded = self._validate_row(row, workspace_id=outcome.workspace_id)
            existing = self._goal_from_row(decoded)
            if existing != outcome:
                raise OrganisationalIntelligenceError("wp13_goal_id_conflict")
            return existing
        payload_content = json.dumps(
            {
                "metric": outcome.metric,
                "target": outcome.target,
                "actual": outcome.actual,
                "achieved": outcome.achieved,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        metadata = {
            "wp13_record_type": _RECORD_TYPE_GOAL,
            "schema_version": outcome.schema_version,
            "tenant_id": outcome.tenant_id,
            "goal_id": outcome.goal_id,
            "mission_id": outcome.mission_id,
            "task_id": outcome.task_id,
            "evidence_refs": list(outcome.evidence_refs),
            "verified": outcome.verified,
            "recorded_at": outcome.recorded_at,
            "target": outcome.target,
            "actual": outcome.actual,
            "metric": outcome.metric,
        }
        agent_memory = self._agent_memory(
            memory_id=memory_id,
            workspace_id=outcome.workspace_id,
            kind="observation",
            subject=f"wp13:goal:{outcome.goal_id}",
            content=payload_content,
            created_at=outcome.recorded_at,
            supersedes=None,
            metadata=metadata,
        )
        payload = {
            **agent_memory.canonical_payload(),
            "memory_fingerprint": agent_memory.memory_fingerprint,
        }
        try:
            self.db.table("agent_memories").insert(payload).execute()
        except Exception:
            row = self._read_row(memory_id=memory_id, workspace_id=outcome.workspace_id)
            if not row:
                raise OrganisationalIntelligenceError("wp13_durable_goal_write_failed")
            decoded = self._validate_row(row, workspace_id=outcome.workspace_id)
            existing = self._goal_from_row(decoded)
            if existing != outcome:
                raise OrganisationalIntelligenceError("wp13_goal_id_conflict")
            return existing
        return outcome

    def _goal_from_row(self, decoded: Mapping[str, Any]) -> GoalOutcome:
        metadata = decoded["metadata"]
        if metadata.get("wp13_record_type") != _RECORD_TYPE_GOAL:
            raise OrganisationalIntelligenceError("wp13_goal_record_type_mismatch")
        obj = decoded["agent_memory"]
        try:
            outcome = GoalOutcome(
                goal_id=str(metadata["goal_id"]),
                tenant_id=str(metadata["tenant_id"]),
                workspace_id=obj.workspace_id,
                mission_id=str(metadata["mission_id"]),
                task_id=str(metadata["task_id"]),
                metric=str(metadata["metric"]),
                target=float(metadata["target"]),
                actual=float(metadata["actual"]),
                evidence_refs=tuple(metadata.get("evidence_refs") or ()),
                verified=bool(metadata["verified"]),
                recorded_at=str(metadata["recorded_at"]),
            )
            self._validate_evidence(
                outcome.evidence_refs, workspace_id=outcome.workspace_id,
                mission_id=outcome.mission_id, task_id=outcome.task_id, record_kind="goal"
            )
            return outcome
        except OrganisationalIntelligenceError:
            raise
        except Exception as exc:
            raise OrganisationalIntelligenceError("wp13_goal_record_invalid") from exc

    def list_goals(self, *, tenant_id: str, workspace_id: str) -> tuple[GoalOutcome, ...]:
        response = (
            self.db.table("agent_memories")
            .select("*")
            .eq("workspace_id", workspace_id)
            .eq("agent_id", DIRECTOR_MEMORY_AGENT_ID)
            .eq("source", DIRECTOR_MEMORY_SOURCE)
            .order("created_at", desc=False)
            .execute()
        )
        goals = []
        for raw in getattr(response, "data", None) or []:
            decoded = self._validate_row(raw, workspace_id=workspace_id)
            if decoded["metadata"].get("wp13_record_type") != _RECORD_TYPE_GOAL:
                continue
            outcome = self._goal_from_row(decoded)
            if outcome.tenant_id == tenant_id:
                goals.append(outcome)
        return tuple(goals)


__all__ = ["SupabaseOrganisationalIntelligenceStore"]
