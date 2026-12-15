"""Durable WP13 organisational intelligence over the Director event journal.

The Director journal is the existing append-only, workspace-scoped persistence
boundary. This adapter records advisory memory and goal outcomes as mission
events; it does not create a parallel memory table or grant execution authority.
A trusted, independently issued EvidenceRegistry is mandatory on every write
and read. API callers must still be authenticated and workspace-authorized.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

from .evidence_verification import EvidenceContractError, EvidenceRegistry
from .orchestration.store import MissionEventWrite
from .organisational_intelligence import (
    GOAL_SCHEMA,
    MEMORY_SCHEMA,
    GoalOutcome,
    MemoryAccessDenied,
    MemoryRecord,
    OrganisationalIntelligenceError,
)

MEMORY_EVENT = "organisational_memory.recorded"
GOAL_EVENT = "organisational_goal.recorded"
ACTOR_ID = "organisational-intelligence"


class MissionEventOrganisationalIntelligenceStore:
    """Persist WP13 records in the immutable Director mission event journal."""

    def __init__(self, mission_store: Any, *, evidence_registry: EvidenceRegistry | None):
        required = ("get_mission", "append_event", "list_workspace_missions", "list_events_page")
        if mission_store is None or any(not callable(getattr(mission_store, name, None)) for name in required):
            raise RuntimeError("wp13_director_mission_store_required")
        self.mission_store = mission_store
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

    async def _mission(self, *, workspace_id: str, mission_id: str, task_id: str) -> dict[str, Any]:
        mission = await self.mission_store.get_mission(
            mission_id=mission_id, scope_type="workspace", workspace_id=workspace_id
        )
        if not isinstance(mission, Mapping):
            raise OrganisationalIntelligenceError("wp13_mission_not_found")
        task_ids = mission.get("task_ids") or []
        if isinstance(task_ids, str):
            try:
                task_ids = json.loads(task_ids)
            except (TypeError, ValueError):
                task_ids = []
        snapshot = mission.get("state_snapshot")
        if isinstance(snapshot, str):
            try:
                snapshot = json.loads(snapshot)
            except (TypeError, ValueError):
                snapshot = None
        if (
            mission.get("scope_type") != "workspace"
            or mission.get("workspace_id") != workspace_id
            or task_id not in task_ids
            or not isinstance(snapshot, Mapping)
            or isinstance(mission.get("version"), bool)
            or not isinstance(mission.get("version"), int)
            or not mission.get("status")
            or not mission.get("phase")
        ):
            raise OrganisationalIntelligenceError("wp13_mission_scope_or_state_invalid")
        return dict(mission)

    @staticmethod
    def _fingerprint(event_type: str, payload: Mapping[str, Any]) -> str:
        canonical = json.dumps(
            {"event_type": event_type, "payload": dict(payload)},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    async def _append(
        self, *, workspace_id: str, mission_id: str, task_id: str,
        event_type: str, idempotency_key: str, correlation_id: str,
        payload: Mapping[str, Any], evidence_refs: tuple[str, ...],
    ) -> dict[str, Any]:
        if len(idempotency_key) > 160 or len(correlation_id) > 128 or len(task_id) > 128:
            raise OrganisationalIntelligenceError("wp13_event_identity_too_long")
        mission = await self._mission(
            workspace_id=workspace_id, mission_id=mission_id, task_id=task_id
        )
        refs = tuple({
            "evidence_ref": ref,
            "workspace_id": workspace_id,
            "mission_id": mission_id,
            "task_id": task_id,
        } for ref in evidence_refs)
        event = MissionEventWrite(
            scope_type="workspace",
            workspace_id=workspace_id,
            mission_id=mission_id,
            expected_version=int(mission["version"]),
            idempotency_key=idempotency_key,
            request_fingerprint=self._fingerprint(event_type, payload),
            event_type=event_type,
            actor_type="director",
            actor_id=ACTOR_ID,
            correlation_id=correlation_id,
            payload=dict(payload),
            state_snapshot=dict(mission["state_snapshot"]),
            evidence_refs=refs,
            task_id=task_id,
            status=str(mission["status"]),
            phase=str(mission["phase"]),
        )
        result = await self.mission_store.append_event(event)
        if not isinstance(result, Mapping) or result.get("error"):
            error = result.get("error") if isinstance(result, Mapping) else "unacknowledged"
            raise OrganisationalIntelligenceError(f"wp13_event_append_failed:{error}")
        return dict(result)

    async def write_memory(self, record: MemoryRecord) -> MemoryRecord:
        if not isinstance(record, MemoryRecord) or not record.verified:
            raise OrganisationalIntelligenceError("memory_write_requires_verified_evidence")
        self._validate_evidence(
            record.evidence_refs, workspace_id=record.workspace_id,
            mission_id=record.mission_id, task_id=record.task_id, record_kind="memory"
        )
        payload = record.to_dict()
        await self._append(
            workspace_id=record.workspace_id,
            mission_id=record.mission_id,
            task_id=record.task_id,
            event_type=MEMORY_EVENT,
            idempotency_key=f"wp13:memory:{record.record_id}",
            correlation_id=f"wp13:{record.record_id}",
            payload=payload,
            evidence_refs=record.evidence_refs,
        )
        return record

    async def record_goal(self, outcome: GoalOutcome) -> GoalOutcome:
        if not isinstance(outcome, GoalOutcome) or not outcome.verified:
            raise OrganisationalIntelligenceError("goal_write_requires_verified_evidence")
        self._validate_evidence(
            outcome.evidence_refs, workspace_id=outcome.workspace_id,
            mission_id=outcome.mission_id, task_id=outcome.task_id, record_kind="goal"
        )
        await self._append(
            workspace_id=outcome.workspace_id,
            mission_id=outcome.mission_id,
            task_id=outcome.task_id,
            event_type=GOAL_EVENT,
            idempotency_key=f"wp13:goal:{outcome.goal_id}",
            correlation_id=f"wp13:{outcome.goal_id}",
            payload=outcome.to_dict(),
            evidence_refs=outcome.evidence_refs,
        )
        return outcome

    async def _workspace_events(self, workspace_id: str):
        offset = 0
        mission_count = 0
        event_count = 0
        while True:
            if mission_count >= 10_000:
                raise OrganisationalIntelligenceError("wp13_workspace_mission_scan_limit_exceeded")
            page = await self.mission_store.list_workspace_missions(
                workspace_id=workspace_id, limit=100, offset=offset
            )
            missions = page.get("missions") if isinstance(page, Mapping) else None
            if not isinstance(missions, list):
                raise OrganisationalIntelligenceError("wp13_workspace_mission_list_unavailable")
            for mission in missions:
                mission_count += 1
                if mission_count > 10_000:
                    raise OrganisationalIntelligenceError("wp13_workspace_mission_scan_limit_exceeded")
                mission_id = str(mission.get("mission_id") or "")
                if not mission_id or mission.get("workspace_id") != workspace_id:
                    continue
                after_sequence = None
                while True:
                    events = await self.mission_store.list_events_page(
                        mission_id=mission_id,
                        scope_type="workspace",
                        workspace_id=workspace_id,
                        after_sequence=after_sequence,
                        limit=500,
                    )
                    if not isinstance(events, list):
                        raise OrganisationalIntelligenceError("wp13_mission_event_read_unavailable")
                    event_count += len(events)
                    if event_count > 5_000:
                        raise OrganisationalIntelligenceError("wp13_event_scan_limit_exceeded")
                    for event in events:
                        if (
                            event.get("workspace_id") == workspace_id
                            and event.get("scope_type") == "workspace"
                            and event.get("mission_id") == mission_id
                        ):
                            yield event
                    if len(events) < 500:
                        break
                    after_sequence = int(events[-1]["sequence_number"])
            if not page.get("has_more"):
                break
            offset = int(page.get("next_offset") or (offset + 100))

    @staticmethod
    def _payload(event: Mapping[str, Any], expected_type: str) -> dict[str, Any] | None:
        if event.get("event_type") != expected_type:
            return None
        payload = event.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                return None
        return dict(payload) if isinstance(payload, Mapping) else None

    def _memory_from_payload(self, payload: Mapping[str, Any]) -> MemoryRecord:
        try:
            record = MemoryRecord(
                record_id=str(payload["record_id"]),
                tenant_id=str(payload["tenant_id"]),
                workspace_id=str(payload["workspace_id"]),
                mission_id=str(payload["mission_id"]),
                task_id=str(payload["task_id"]),
                kind=str(payload["kind"]),
                content=str(payload["content"]),
                content_hash=str(payload["content_hash"]),
                evidence_refs=tuple(payload.get("evidence_refs") or ()),
                verified=payload["verified"],
                created_at=str(payload["created_at"]),
                supersedes=payload.get("supersedes"),
            )
        except Exception as exc:
            raise OrganisationalIntelligenceError("wp13_memory_event_payload_invalid") from exc
        if (
            payload.get("schema_version") != MEMORY_SCHEMA
            or payload.get("verified") is not True
            or payload.get("execution_authority_granted") is not False
        ):
            raise OrganisationalIntelligenceError("wp13_memory_event_contract_invalid")
        self._validate_evidence(
            record.evidence_refs, workspace_id=record.workspace_id,
            mission_id=record.mission_id, task_id=record.task_id, record_kind="memory"
        )
        return record

    def _goal_from_payload(self, payload: Mapping[str, Any]) -> GoalOutcome:
        try:
            outcome = GoalOutcome(
                goal_id=str(payload["goal_id"]),
                tenant_id=str(payload["tenant_id"]),
                workspace_id=str(payload["workspace_id"]),
                mission_id=str(payload["mission_id"]),
                task_id=str(payload["task_id"]),
                metric=str(payload["metric"]),
                target=float(payload["target"]),
                actual=float(payload["actual"]),
                evidence_refs=tuple(payload.get("evidence_refs") or ()),
                verified=payload["verified"],
                recorded_at=str(payload["recorded_at"]),
            )
        except Exception as exc:
            raise OrganisationalIntelligenceError("wp13_goal_event_payload_invalid") from exc
        if (
            payload.get("schema_version") != GOAL_SCHEMA
            or payload.get("verified") is not True
            or payload.get("execution_authority_granted") is not False
            or payload.get("achieved") is not outcome.achieved
        ):
            raise OrganisationalIntelligenceError("wp13_goal_event_contract_invalid")
        self._validate_evidence(
            outcome.evidence_refs, workspace_id=outcome.workspace_id,
            mission_id=outcome.mission_id, task_id=outcome.task_id, record_kind="goal"
        )
        return outcome

    @staticmethod
    def _assert_event_payload_scope(event: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        if (
            payload.get("workspace_id") != event.get("workspace_id")
            or payload.get("mission_id") != event.get("mission_id")
            or payload.get("task_id") != event.get("task_id")
        ):
            raise OrganisationalIntelligenceError("wp13_event_payload_scope_mismatch")

    async def read_memory(
        self, *, record_id: str, tenant_id: str, workspace_id: str
    ) -> MemoryRecord:
        matches = []
        async for event in self._workspace_events(workspace_id):
            payload = self._payload(event, MEMORY_EVENT)
            if payload and payload.get("record_id") == record_id:
                self._assert_event_payload_scope(event, payload)
                record = self._memory_from_payload(payload)
                if record.tenant_id != tenant_id:
                    raise MemoryAccessDenied("memory_cross_workspace_denied")
                matches.append(record)
        if not matches:
            raise OrganisationalIntelligenceError("memory_record_not_found")
        if any(item != matches[0] for item in matches[1:]):
            raise OrganisationalIntelligenceError("wp13_memory_id_conflict")
        return matches[0]

    async def query_memory(
        self, *, tenant_id: str, workspace_id: str, kind: str | None = None
    ) -> tuple[MemoryRecord, ...]:
        records = []
        async for event in self._workspace_events(workspace_id):
            payload = self._payload(event, MEMORY_EVENT)
            if payload:
                self._assert_event_payload_scope(event, payload)
                record = self._memory_from_payload(payload)
                if record.tenant_id == tenant_id and (kind is None or record.kind == kind):
                    records.append(record)
        return tuple(records)

    async def list_goals(
        self, *, tenant_id: str, workspace_id: str
    ) -> tuple[GoalOutcome, ...]:
        outcomes = []
        async for event in self._workspace_events(workspace_id):
            payload = self._payload(event, GOAL_EVENT)
            if payload:
                self._assert_event_payload_scope(event, payload)
                outcome = self._goal_from_payload(payload)
                if outcome.tenant_id == tenant_id:
                    outcomes.append(outcome)
        return tuple(outcomes)


__all__ = ["MissionEventOrganisationalIntelligenceStore"]
